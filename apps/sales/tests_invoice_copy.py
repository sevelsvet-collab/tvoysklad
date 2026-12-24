"""Копирование счёта покупателю (apps/sales/invoice_copy.py, views.InvoiceCopyView).

Форма заполняется и отправляется так, как это делает браузер: адрес «Копировать»
берётся из страницы, поля — из разметки формы (PageForm), затем меняются и
отправляются. Ключ формы сам себе тест подписывает только там, где проверяется
отказ: доступность действия пользователю это не доказывает.
"""
import re
import threading
import time
from datetime import date, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from unittest import mock, skipUnless
from urllib.parse import parse_qs, quote, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.core import signing
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Product, Unit
from apps.core import numbering, return_to, roles, submit_once
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import DocumentNumber, Organization, SubmitToken, Warehouse
from apps.finance.models import Account, Payment
from apps.finance.testing import key_from_card, send_key
from apps.partners.models import Contract, Counterparty
from apps.tasks.models import Task

from . import invoice_copy
from .forms import InvoiceCopyForm
from .models import Invoice, InvoiceLine, Shipment, ShipmentLine

User = get_user_model()
POSTGRES = connection.vendor == "postgresql"
KEY = submit_once.FIELD


class PageForm(HTMLParser):
    """Поля формы документа из разметки — то, что отправил бы браузер."""

    def __init__(self, html):
        super().__init__()
        self.values, self.buttons = {}, []
        self._depth = self._template = 0
        self._select = self._textarea = None
        self._inside = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "template":
            self._template += 1
        if tag == "form":
            self._inside = attrs.get("id") == "doc-form"
        if self._template or not (self._inside or attrs.get("form") == "doc-form" or tag == "option"):
            return
        name = attrs.get("name")
        if tag == "input" and name and not (attrs.get("type") == "checkbox" and "checked" not in attrs):
            self.values[name] = attrs.get("value", "on" if attrs.get("type") == "checkbox" else "")
        elif tag == "select" and name:
            self._select, self.values[name] = name, ""
        elif tag == "option" and self._select and "selected" in attrs:
            self.values[self._select] = attrs.get("value", "")
        elif tag == "textarea" and name:
            self._textarea, self.values[name] = name, ""
        elif tag == "button" and name == "action":
            self.buttons.append(attrs.get("value"))

    def handle_endtag(self, tag):
        if tag == "template":
            self._template -= 1
        elif tag == "form":
            self._inside = False
        elif tag == "select":
            self._select = None
        elif tag == "textarea":
            if self._textarea:      # первый перевод строки после <textarea> браузер отбрасывает
                self.values[self._textarea] = re.sub(r"\A\r?\n", "", self.values[self._textarea])
            self._textarea = None

    def handle_data(self, data):
        if self._textarea and not self._template:
            self.values[self._textarea] += data

    def rows(self):
        """Строки документа: [(товар, количество, цена, скидка, НДС)], без удалённых."""
        count = int(self.values["lines-TOTAL_FORMS"])
        fields = ("product", "quantity", "price", "discount", "vat_rate")
        return [tuple(self.values[f"lines-{i}-{f}"] for f in fields) for i in range(count)
                if f"lines-{i}-DELETE" not in self.values]


def html(response):
    return response.content.decode()


def texts(response):
    return " | ".join(str(m) for m in get_messages(response.wsgi_request))


def close_url(response):
    found = re.findall(r'<a href="([^"]*)"[^>]*>Закрыть</a>', html(response))
    assert len(found) == 1, f"кнопок «Закрыть»: {len(found)}"
    return found[0].replace("&amp;", "&")


class CopyWorld:
    """Исходный счёт во второй организации и со вторым склада: значения по умолчанию
    не должны незаметно заменить скопированные."""

    def make_world(self):
        Organization.objects.create(name="По умолчанию", is_default=True)
        Warehouse.objects.create(name="Главный", is_default=True)
        self.org = Organization.objects.create(name="Вторая")
        self.org_free = Organization.objects.create(name="Без НДС", vat_payer=False)
        self.wh = Warehouse.objects.create(name="Магазин")
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.other = Counterparty.objects.create(name="Другой", partner_type=Counterparty.TYPE_BOTH)
        unit = Unit.objects.create(name="шт")
        self.cable = Product.objects.create(name="Кабель", unit=unit, sale_price=500)
        self.work = Product.objects.create(name="Монтаж", unit=unit, item_type=Product.TYPE_SERVICE, sale_price=700)
        self.phone = Product.objects.create(name="Телефон", unit=unit, track_serials=True, sale_price=900)
        self.contract = Contract.objects.create(counterparty=self.customer, organization=self.org)
        self.source = self.make_invoice(comment="Доставка до двери\nвторой строкой", contract=self.contract,
                                        due_date=date(2026, 3, 1), date=date(2026, 2, 1), number="SRC-7")
        self.groups = {name: Group.objects.get_or_create(name=name)[0] for name in roles.ALL_ROLES}
        self.people = {}
        for name, role in (("manager", roles.ROLE_MANAGER), ("second", roles.ROLE_MANAGER),
                           ("admin", roles.ROLE_ADMIN), ("accountant", roles.ROLE_ACCOUNTANT),
                           ("keeper", roles.ROLE_STOREKEEPER), ("nobody", None)):
            user = self.people[name] = User.objects.create(username=name)       # вход — force_login, пароль не нужен
            if role:
                user.groups.add(self.groups[role])
        self.people["root"] = User.objects.create(username="root", is_superuser=True)
        self.client = self.as_user("manager")

    def make_invoice(self, lines=True, **fields):
        invoice = Invoice.objects.create(**{"organization": self.org, "warehouse": self.wh,
                                            "customer": self.customer, **fields})
        if lines:
            # цены и НДС — не из карточек товаров; услуга между товарами; скидка с тремя знаками
            invoice.lines.create(product=self.phone, quantity=2, price="111.11", vat_rate="10",
                                 serial_numbers="SN-1\nSN-2")
            invoice.lines.create(product=self.work, quantity="1.5", price="200.00", vat_rate="none")
            invoice.lines.create(product=self.cable, quantity=3, price="100.00", discount="33.333", vat_rate="20")
        return invoice

    ROWS = [("phone", "2.000", "111.11", "0.000", "10"), ("work", "1.500", "200.00", "0.000", "none"),
            ("cable", "3.000", "100.00", "33.333", "20")]

    def expected_rows(self):
        return [(str(getattr(self, name).pk), *rest) for name, *rest in self.ROWS]

    def as_user(self, name, **kwargs):
        client = Client(**kwargs)
        client.force_login(self.people[name])
        return client

    # ----- действия пользователя

    def copy_link(self, invoice=None, client=None):
        """Адрес кнопки «Копировать» в карточке счёта."""
        card = (client or self.client).get(reverse("invoice_edit", args=[(invoice or self.source).pk]))
        found = re.findall(r'<a href="([^"]*/copy/[^"]*)"[^>]*>(?:<i[^>]*></i>)?Копировать</a>', html(card))
        assert len(found) == 1, f"кнопок «Копировать»: {len(found)}"
        return found[0].replace("&amp;", "&")

    def list_copy(self, ids, query="", client=None):
        """Кнопка «Копировать» в списке счетов: ответ на её нажатие."""
        client = client or self.client
        page = client.get(reverse("invoice_list") + query)
        action = re.search(r'formaction="([^"]*/invoices/copy/[^"]*)"', html(page)).group(1).replace("&amp;", "&")
        return client.post(action, {"ids": ids})

    def open_copy(self, invoice=None, client=None):
        """Открыть форму копии из карточки: (адрес, поля формы)."""
        client = client or self.client
        url = self.copy_link(invoice, client)
        page = client.get(url)
        assert page.status_code == 200, page.status_code
        return url, PageForm(html(page)).values

    def save(self, url, data, client=None, **changes):
        return (client or self.client).post(url, {**data, "action": "save", **changes})

    # ----- проверки

    def copies(self):
        return list(Invoice.objects.exclude(pk=self.source.pk).order_by("pk"))

    def rows_of(self, invoice):
        return [tuple(str(v) for v in row) for row in
                invoice.lines.order_by("pk").values_list("product_id", "quantity", "price", "discount", "vat_rate")]

    WATCHED = (Invoice, InvoiceLine, DocumentNumber, SubmitToken, Shipment, ShipmentLine, Payment, Task,
               Counterparty, Product, Organization, Warehouse, Contract)

    def snapshot(self):
        return {model.__name__: list(model.objects.order_by("pk").values()) for model in self.WATCHED}

    def source_state(self):
        return (Invoice.objects.filter(pk=self.source.pk).values().get(),
                list(InvoiceLine.objects.filter(invoice=self.source).order_by("pk").values()))

    def assertOneCopy(self):
        copy, = self.copies()
        self.assertEqual(self.rows_of(copy), self.expected_rows())
        self.assertEqual(SubmitToken.objects.filter(token__startswith="invoice-copy:").count(), 1)
        return copy


class CopyTestCase(CopyWorld, TestCase):
    def setUp(self):
        self.make_world()


class EntryTests(CopyTestCase):
    def test_card_and_list_open_the_same_filled_form(self):
        from_card = self.client.get(self.copy_link())
        response = self.list_copy([self.source.pk])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_copy", args=[self.source.pk]))
        from_list = self.client.get(response["Location"])
        self.assertTemplateUsed(from_list, "sales/invoice_form.html")       # существующая форма создания
        forms = [PageForm(html(page)) for page in (from_card, from_list)]
        for form in forms:
            values = form.values
            self.assertEqual(form.rows(), self.expected_rows())
            self.assertEqual((values["organization"], values["warehouse"], values["customer"], values["comment"]),
                             (str(self.org.pk), str(self.wh.pk), str(self.customer.pk),
                              "Доставка до двери\nвторой строкой"))
            self.assertEqual(form.buttons, ["save"])                        # без «Сохранить и выставить»
        self.assertEqual(sorted(forms[0].values), sorted(forms[1].values))
        self.assertNotEqual(forms[0].values[KEY], forms[1].values[KEY])     # каждое открытие — свой ключ
        self.assertContains(from_card, 'value="Покупатель"')                # название покупателя
        self.assertContains(from_card, "Копия: Счёт № SRC-7 от 01.02.2026")

    def test_list_needs_exactly_one_row(self):
        second = self.make_invoice()
        before = self.snapshot()
        query = "?status=draft&q=Покупатель&page=1"
        for ids, said in (([], "отмечено: 0"), ([self.source.pk, second.pk], "отмечено: 2"),
                          (["abc"], "не найден"), (["²"], "не найден"), ([""], "не найден"),
                          ([10 ** 30], "не найден"), ([second.pk + 1000], "не найден")):
            with self.subTest(ids=ids):
                response = self.list_copy(ids, query)
                self.assertIn(said, texts(response))
                url = urlsplit(response["Location"])
                # список передаёт своё полное состояние: размер страницы есть всегда, первая страница — без номера
                self.assertEqual((url.path, parse_qs(url.query)),
                                 (reverse("invoice_list"), {"status": ["draft"], "q": ["Покупатель"], "per_page": ["20"]}))
        self.assertEqual(self.client.get(reverse("invoice_copy_selected")).status_code, 405)
        self.assertEqual(self.snapshot(), before)

    def test_list_button_is_for_one_row_only(self):
        page = html(self.client.get(reverse("invoice_list")))
        button = re.search(r"<button[^>]*/invoices/copy/[^>]*>", page).group(0)
        self.assertIn("list-bulk-single", button)
        self.assertIn(" disabled", button)
        self.assertIn('form="bulk-form"', button)
        self.assertEqual(page.count("list-bulk-single"), 1)                 # «Удалить» — для любого числа строк

    def test_copy_button_only_in_saved_card(self):
        for url in (reverse("invoice_create"), self.copy_link()):
            self.assertNotIn("Копировать</a>", html(self.client.get(url)))

    def test_other_document_lists_have_no_copy(self):
        for name in ("shipment_list", "customer_return_list", "receipt_list", "payment_list"):
            self.assertNotIn("Копировать", html(self.client.get(reverse(name))), name)


class NothingBeforeSaveTests(CopyTestCase):
    def test_opening_and_closing_writes_nothing(self):
        before = self.snapshot()
        for opened in (self.client.get(self.copy_link()),
                       self.client.get(self.list_copy([self.source.pk], "?status=draft")["Location"])):
            self.assertEqual(opened.status_code, 200)
            self.assertEqual(self.client.get(close_url(opened)).status_code, 200)
        self.assertEqual(self.client.head(self.copy_link()).status_code, 200)
        self.assertEqual(self.snapshot(), before)

    def test_opened_forms_do_not_spend_numbers(self):
        self.save(*self.open_copy())
        for _ in range(3):
            self.open_copy()
        self.save(*self.open_copy())
        first, second = self.copies()
        self.assertEqual(int(second.number), int(first.number) + 1)


class FieldsTests(CopyTestCase):
    def test_every_model_field_is_decided(self):
        """Новое поле счёта или строки не попадёт в копию и не потеряется незаметно."""
        for model, copied, skipped in ((Invoice, invoice_copy.HEADER_COPIED, invoice_copy.HEADER_SKIPPED),
                                       (InvoiceLine, invoice_copy.LINE_COPIED, invoice_copy.LINE_SKIPPED)):
            self.assertEqual(sorted(copied + skipped), sorted(f.name for f in model._meta.concrete_fields))

    def make_busy(self):
        """Источник, у которого есть всё, что переносить нельзя."""
        shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                           invoice=self.source)
        shipment.lines.create(product=self.work, quantity=1, price=200, vat_rate="none")
        shipment.post()
        cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=cash, counterparty=self.customer,
                               invoice=self.source, amount=100,
                               settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT).post()
        Task.objects.create(title="Позвонить", creator=self.people["second"], assignee=self.people["second"],
                            link_type="invoice", invoice=self.source)
        self.source.post()
        self.source.refresh_from_db()
        self.assertEqual((self.source.status, self.source.paid_amount), ("issued", Decimal("100.00")))

    def test_copy_takes_business_data_and_nothing_else(self):
        self.make_busy()
        Invoice.objects.filter(pk=self.source.pk).update(created_at=timezone.now() - timedelta(days=300))
        self.source.refresh_from_db()
        before, others = self.source_state(), (Shipment.objects.count(), Payment.objects.count(), Task.objects.count())
        response = self.save(*self.open_copy())
        copy = self.assertOneCopy()
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[copy.pk]))
        # перенесено
        self.assertEqual((copy.organization, copy.warehouse, copy.customer), (self.org, self.wh, self.customer))
        self.assertEqual(copy.comment.replace("\r\n", "\n"), self.source.comment)
        # своё
        self.assertEqual(copy.date, timezone.localdate())
        now = timezone.localtime()
        minutes = abs((now.hour * 60 + now.minute) - (copy.time.hour * 60 + copy.time.minute))
        self.assertLessEqual(min(minutes, 1440 - minutes), 2)
        self.assertGreater(copy.created_at, timezone.now() - timedelta(minutes=5))
        self.assertTrue(copy.number and copy.number != self.source.number)
        # не перенесено
        self.assertEqual((copy.status, copy.paid_amount, copy.contract, copy.due_date),
                         ("draft", Decimal("0"), None, None))
        self.assertEqual(set(copy.lines.values_list("serial_numbers", flat=True)), {""})
        self.assertFalse(copy.shipments.exists() or copy.payments.exists())
        self.assertFalse(Task.objects.filter(invoice=copy).exists())
        self.assertEqual((copy.shipped_amount, copy.payment_status, copy.related_docs), (0, "not_paid", []))
        # исходный и связанное с ним не изменились
        self.assertEqual(self.source_state(), before)
        self.assertEqual((Shipment.objects.count(), Payment.objects.count(), Task.objects.count()), others)

    def test_form_shows_no_old_number_date_or_conditions(self):
        _, values = self.open_copy()
        # номер — следующий свободный, а не исходного счёта (INT-02.1)
        self.assertEqual((values["number"], values["date"], values["due_date"], values["contract"]),
                         (numbering.preview_next("invoice", self.source.organization_id, timezone.localdate().year),
                          timezone.localdate().isoformat(), "", ""))
        self.assertNotEqual(values["number"], self.source.number)
        self.assertEqual([values[f"lines-{i}-serial_numbers"] for i in range(3)], [""] * 3)
        self.assertEqual([values[f"lines-{i}-id"] for i in range(3)], [""] * 3)     # строки новые, не исходные
        self.assertEqual((values["lines-TOTAL_FORMS"], values["lines-INITIAL_FORMS"]), ("3", "0"))

    def test_prices_are_from_source_not_catalog(self):
        Product.objects.update(sale_price=9999, purchase_price=8888, vat_rate="20")
        self.save(*self.open_copy())
        self.assertOneCopy()

    def test_totals_are_calculated_by_standard_rules(self):
        self.save(*self.open_copy())
        copy = self.assertOneCopy()
        # 2×111.11 + 1.5×200 + 3×100×(1−33.333 %) = 222.22 + 300.00 + 200.00
        self.assertEqual((copy.total, copy.vat_total), (Decimal("722.22"), Decimal("53.53")))
        self.assertEqual((copy.total, copy.vat_total), (self.source.total, self.source.vat_total))
        self.assertContains(self.client.get(reverse("invoice_edit", args=[copy.pk])), 'value="33.333"')

    def test_line_order_is_document_order(self):
        # обновление первой строки в PostgreSQL переставляет её в конец выборки без сортировки
        line = self.source.lines.order_by("pk").first()
        InvoiceLine.objects.filter(pk=line.pk).update(price="111.11")
        _, values = self.open_copy()
        self.assertEqual(values["lines-0-product"], str(self.phone.pk))

    def test_sources_of_any_status(self):
        draft = self.make_invoice()
        issued = self.make_invoice()
        issued.post()
        self.make_busy()                                                    # выставлен, отгружен, оплачен частично
        Invoice.objects.filter(pk=self.source.pk).update(paid_amount=self.source.total)
        empty = self.make_invoice(lines=False)
        for source in (draft, issued, self.source, empty):
            with self.subTest(source=source):
                known = set(Invoice.objects.values_list("pk", flat=True))
                self.save(*self.open_copy(source))
                copy = Invoice.objects.exclude(pk__in=known).get()
                self.assertEqual((copy.status, copy.paid_amount), ("draft", 0))
                self.assertEqual(self.rows_of(copy), [] if source == empty else self.expected_rows())

    def test_copy_of_copy(self):
        self.save(*self.open_copy())
        first = self.assertOneCopy()
        self.save(*self.open_copy(first))
        self.assertEqual(self.rows_of(self.copies()[1]), self.expected_rows())

    def test_rows_are_never_cut_off(self):
        """Формсет Django по умолчанию показывает не больше 1000 дополнительных строк."""
        InvoiceLine.objects.bulk_create([InvoiceLine(invoice=self.source, product=self.cable) for _ in range(1010)])
        view = self.client.get(self.copy_link()).context["view"]
        self.assertEqual(len(view.get_formset().forms), 1013)

    def test_too_many_rows_for_form_are_refused_not_cut(self):
        """Ограничение любой формы документа (число полей запроса): отказ целиком, без части строк."""
        InvoiceLine.objects.bulk_create([InvoiceLine(invoice=self.source, product=self.cable) for _ in range(200)])
        url, data = self.open_copy()
        self.assertEqual(self.save(url, data).status_code, 400)
        self.assertEqual(self.copies(), [])


class EditingTests(CopyTestCase):
    def test_everything_can_be_changed_and_source_stays(self):
        before = self.source_state()
        url, data = self.open_copy()
        extra = {f"lines-3-{k}": v for k, v in {"id": "", "product": self.cable.pk, "quantity": "7", "price": "1.50",
                                                "discount": "0", "vat_rate": "20", "serial_numbers": ""}.items()}
        changes = {"organization": self.org_free.pk, "warehouse": Warehouse.get_default().pk,
                   "customer": self.other.pk, "comment": "Своё", "number": "", "due_date": "2026-12-31",
                   "lines-0-quantity": "5", "lines-0-price": "10.00", "lines-1-product": self.cable.pk,
                   "lines-2-DELETE": "on", "lines-TOTAL_FORMS": "4", **extra}
        self.save(url, data, **changes)
        copy, = self.copies()
        self.assertEqual((copy.organization, copy.warehouse, copy.customer, copy.comment, copy.due_date),
                         (self.org_free, Warehouse.get_default(), self.other, "Своё", date(2026, 12, 31)))
        cable = str(self.cable.pk)
        self.assertEqual(self.rows_of(copy), [          # организация не выставляет НДС — существующее правило
            (str(self.phone.pk), "5.000", "10.00", "0.000", "none"), (cable, "1.500", "200.00", "0.000", "none"),
            (cable, "7.000", "1.50", "0.000", "none")])
        self.assertEqual(copy.total, Decimal("360.50"))
        self.assertEqual(self.source_state(), before)

    def test_changing_copy_later_does_not_touch_source(self):
        before = self.source_state()
        response = self.save(*self.open_copy())
        card = self.client.get(response["Location"])
        values = PageForm(html(card)).values
        self.client.post(response["Location"], {**values, "lines-0-price": "1.00", "lines-1-DELETE": "on",
                                                "comment": "Иначе", "action": "save"})
        copy, = self.copies()
        self.assertEqual(copy.comment, "Иначе")
        self.assertEqual([row[2] for row in self.rows_of(copy)], ["1.00", "100.00"])
        copy.delete()
        self.assertEqual(self.source_state(), before)

    def test_first_save_is_always_draft(self):
        """Даже если форму отправили кнопкой «Сохранить и выставить»: скрытого проведения нет."""
        url, data = self.open_copy()
        response = self.save(url, data, action="save_post")
        copy = self.assertOneCopy()
        self.assertEqual(copy.status, "draft")
        # дальше — обычные действия документа
        card = html(self.client.get(response["Location"]))
        post_url = re.search(r'formaction="([^"]*/post/[^"]*)"', card).group(1).replace("&amp;", "&")
        self.client.post(post_url)
        copy.refresh_from_db()
        self.assertEqual(copy.status, "issued")

    def test_manual_number(self):
        url, data = self.open_copy()
        self.save(url, data, number="K-1")
        self.assertEqual(self.copies()[0].number, "K-1")


class ValidationTests(CopyTestCase):
    def test_errors_keep_everything_entered_and_create_nothing(self):
        taken = self.make_invoice(lines=False, number="55")
        before = self.snapshot()
        url, data = self.open_copy()
        for changes, said in (({"number": "55"}, "Номер 55 уже используется в счёте от "), ({"customer": ""}, "Обязательное поле"),
                              ({"date": "вчера"}, "Дата:"), ({"lines-1-quantity": "много"}, "Количество: "),
                              ({"organization": ""}, "Обязательное поле"), ({"warehouse": ""}, "Обязательное поле")):
            with self.subTest(changes=changes):
                response = self.save(url, data, comment="Набрал", **{"lines-0-price": "77.00", **changes})
                self.assertContains(response, said)
                values = PageForm(html(response)).values
                self.assertEqual((values["comment"], values["lines-0-price"]), ("Набрал", "77.00"))
                self.assertEqual(values[KEY], data[KEY])                    # та же форма — тот же ключ
                self.assertEqual(close_url(response), reverse("invoice_edit", args=[self.source.pk]))
                self.assertContains(response, 'id="doc-form" data-unsaved')
                self.assertEqual(PageForm(html(response)).buttons, ["save"])
                self.assertEqual(self.snapshot(), before)
        taken.delete()

    def test_fixed_form_creates_one_copy(self):
        self.make_invoice(lines=False, number="55")
        url, data = self.open_copy()
        bad = self.save(url, data, number="55")
        fixed = self.save(url, PageForm(html(bad)).values, number="56")
        copy = Invoice.objects.get(number="56")
        self.assertEqual(self.rows_of(copy), self.expected_rows())
        self.assertEqual(close_url(self.client.get(fixed["Location"])), reverse("invoice_edit", args=[self.source.pk]))

    def test_deleted_row_stays_deleted_after_error(self):
        url, data = self.open_copy()
        bad = self.save(url, data, **{"customer": "", "lines-1-DELETE": "on", "lines-1-quantity": "много"})
        self.assertNotContains(bad, 'id="lines-error"')                     # ошибки удалённой строки не мешают
        self.assertNotContains(bad, "Количество: ")
        form = PageForm(html(bad))
        self.assertEqual([row[0] for row in form.rows()], [str(self.phone.pk), str(self.cable.pk)])
        self.assertEqual(html(bad).count('class="line-row d-none"'), 1)     # не показывается как живая
        self.save(url, form.values, customer=self.customer.pk)
        self.assertEqual(len(self.rows_of(self.copies()[0])), 2)


class ReferenceProblemsTests(CopyTestCase):
    """Недействующие справочники: не восстанавливаются, не подменяются и не пропускаются молча."""

    def archive(self, obj, **fields):
        type(obj).objects.filter(pk=obj.pk).update(**(fields or {"is_active": False}))

    def cases(self):
        return [("organization", self.org, {}, "Организация «Вторая» в архиве",
                 "Организация в архиве или удалена", Organization.get_default()),
                ("warehouse", self.wh, {}, "Склад «Магазин» в архиве", "Склад в архиве или удалён",
                 Warehouse.get_default()),
                ("customer", self.customer, {}, "Покупатель «Покупатель» в архиве", "Контрагент в архиве", self.other),
                ("customer", self.customer, {"partner_type": Counterparty.TYPE_SUPPLIER},
                 "больше не отмечен как покупатель", "не отмечен как покупатель", self.other)]

    def test_header_values_must_be_replaced(self):
        for field, obj, how, notice, refusal, replacement in self.cases():
            with self.subTest(field=field, how=how):
                Invoice.objects.exclude(pk=self.source.pk).delete()
                self.archive(obj, **how)
                before = self.source_state()
                url = self.copy_link()
                page = self.client.get(url)
                self.assertContains(page, notice)
                values = PageForm(html(page)).values
                self.assertEqual(values[field], "")                         # не подставлено ни старое, ни «по умолчанию»
                refused = self.save(url, values, **{field: obj.pk})         # старое значение не принимается и напрямую
                self.assertContains(refused, refusal)
                self.assertContains(self.save(url, values), "Обязательное поле")
                self.assertEqual(self.copies(), [])
                self.save(url, values, **{field: replacement.pk})
                copy, = self.copies()
                self.assertEqual(getattr(copy, field), replacement)
                self.assertEqual(len(self.rows_of(copy)), 3)
                obj.refresh_from_db()
                self.assertEqual(obj.is_active, bool(how))                  # из архива не вернули
                self.assertEqual(self.source_state(), before)
                self.archive(obj, is_active=True, **({"partner_type": Counterparty.TYPE_CUSTOMER} if how else {}))

    def test_archived_product_is_shown_and_refused_until_replaced(self):
        self.archive(self.work)
        url = self.copy_link()
        page = self.client.get(url)
        self.assertContains(page, "Строка 2: товар «Монтаж» в архиве — замените его или удалите строку")
        form = PageForm(html(page))
        self.assertEqual(form.rows(), self.expected_rows())                 # строка на месте, не пропущена
        refused = self.save(url, form.values)
        self.assertContains(refused, "Строка не сохранена: товар «Монтаж» в архиве")
        self.assertContains(refused, 'id="lines-error"')
        self.assertEqual(PageForm(html(refused)).rows(), self.expected_rows())
        self.assertContains(refused, "Монтаж</a>")                          # название товара в строке осталось
        self.assertEqual(self.copies(), [])
        self.save(url, PageForm(html(refused)).values, **{"lines-1-product": self.cable.pk})
        copy, = self.copies()
        self.assertEqual([row[0] for row in self.rows_of(copy)],
                         [str(self.phone.pk), str(self.cable.pk), str(self.cable.pk)])
        self.work.refresh_from_db()
        self.assertFalse(self.work.is_active)

    def test_row_with_archived_product_can_be_deleted(self):
        self.archive(self.work)
        url, data = self.open_copy()
        self.save(url, data, **{"lines-1-DELETE": "on"})
        self.assertEqual(len(self.rows_of(self.copies()[0])), 2)

    def test_archived_or_deleted_while_form_is_open(self):
        url, data = self.open_copy()
        self.archive(self.work)
        self.assertContains(self.save(url, data), "товар «Монтаж» в архиве")
        self.archive(self.work, is_active=True)
        gone = Product.objects.create(name="Временный", unit=self.work.unit)
        changes = {"lines-1-product": gone.pk}
        gone.delete()
        self.assertContains(self.save(url, data, **changes), "Товар: ")     # удалённый товар — ошибка, не пропуск
        self.archive(self.customer)
        self.assertContains(self.save(url, data), "Контрагент в архиве")
        self.assertEqual(self.copies(), [])

    def test_organization_without_vat_is_announced(self):
        self.archive(self.org, vat_payer=False)
        page = self.client.get(self.copy_link())
        self.assertContains(page, "ставки в строках станут «Без НДС»")
        self.save(self.copy_link(), PageForm(html(page)).values)
        copy, = self.copies()
        self.assertEqual({row[4] for row in self.rows_of(copy)}, {"none"})
        self.assertEqual(copy.total, self.source.total)

    def test_no_notices_for_clean_source(self):
        self.assertNotContains(self.client.get(self.copy_link()), "copy-problems")


class RightsTests(CopyTestCase):
    ALLOWED = {"manager", "admin", "root"}

    def test_copy_is_exactly_for_those_who_read_source_and_create_invoices(self):
        form_url = reverse("invoice_copy", args=[self.source.pk])
        selected = reverse("invoice_copy_selected")
        _, data = self.open_copy()
        for name in self.people:
            with self.subTest(user=name):
                client = self.as_user(name)
                own = {**data, KEY: invoice_copy.issue_key(self.people[name], self.source.pk)}   # ключ верен у всех
                before = self.snapshot()
                statuses = (client.get(form_url).status_code, client.post(selected, {"ids": [self.source.pk]}).status_code)
                if name in self.ALLOWED | {"second"}:
                    self.assertEqual(statuses, (200, 302))
                    self.assertEqual(self.save(form_url, own, client).status_code, 302)
                    self.assertOneCopyAndDrop()
                else:
                    self.assertEqual(statuses, (403, 403))
                    self.assertEqual(self.save(form_url, own, client).status_code, 403)
                    for page in ("invoice_list", "invoice_create"):         # страниц с кнопкой роль не видит
                        self.assertEqual(client.get(reverse(page)).status_code, 403)
                    self.assertEqual(client.get(reverse("invoice_edit", args=[self.source.pk])).status_code, 403)
                    self.assertEqual(self.snapshot(), before)

    def assertOneCopyAndDrop(self):
        self.assertOneCopy().delete()
        SubmitToken.objects.all().delete()

    def test_guest_is_sent_to_login_even_with_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.get(reverse("login"))
        token = client.cookies["csrftoken"].value
        _, data = self.open_copy()
        form_url = reverse("invoice_copy", args=[self.source.pk])
        before = self.snapshot()
        for response in (client.get(form_url),
                         client.post(form_url, {**data, "csrfmiddlewaretoken": token}),
                         client.post(reverse("invoice_copy_selected"),
                                     {"ids": [self.source.pk], "csrfmiddlewaretoken": token})):
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response["Location"])
        self.assertEqual(self.snapshot(), before)

    def test_csrf_is_required(self):
        client = self.as_user("manager", enforce_csrf_checks=True)
        url = reverse("invoice_copy", args=[self.source.pk])
        data = PageForm(html(client.get(url))).values
        without = {k: v for k, v in data.items() if k != "csrfmiddlewaretoken"}
        self.assertEqual(self.save(url, without, client).status_code, 403)
        self.assertEqual(self.copies(), [])
        self.assertEqual(self.save(url, data, client).status_code, 302)     # настоящая форма проходит

    def test_role_taken_away_while_form_is_open(self):
        url, data = self.open_copy()
        self.people["manager"].groups.set([self.groups[roles.ROLE_ACCOUNTANT]])
        self.assertEqual(self.save(url, data).status_code, 403)
        self.assertEqual(self.copies(), [])

    def test_missing_source(self):
        before = self.snapshot()
        for pk in (self.source.pk + 1000, 10 ** 30):
            response = self.client.get(reverse("invoice_copy", args=[pk]) + "?back=list%3Fstatus%3Ddraft")
            self.assertEqual(response["Location"], reverse("invoice_list") + "?status=draft")
            self.assertIn("не найден", texts(response))
        self.assertEqual(self.snapshot(), before)

    def test_source_deleted_while_form_is_open(self):
        url, data = self.open_copy()
        self.source.delete()
        response = self.save(url, data, comment="Не потерять")
        self.assertContains(response, "исходный счёт удалён")
        self.assertEqual(PageForm(html(response)).values["comment"], "Не потерять")
        self.assertEqual(close_url(response), reverse("invoice_list"))
        self.assertFalse(Invoice.objects.exists())

    def test_source_cannot_be_swapped(self):
        """Ключ формы одного счёта не подходит к адресу другого."""
        other = self.make_invoice(lines=False)
        url, data = self.open_copy()
        before = self.snapshot()
        response = self.save(reverse("invoice_copy", args=[other.pk]), data)
        self.assertContains(response, "для копии другого счёта")
        self.assertEqual(self.snapshot(), before)

    def test_posted_row_ids_of_source_do_not_change_source(self):
        """Подставлены id строк исходного счёта: исходные строки не перепривязываются."""
        before = self.source_state()
        url, data = self.open_copy()
        ids = list(self.source.lines.order_by("pk").values_list("pk", flat=True))
        self.save(url, data, **{"lines-INITIAL_FORMS": "3", **{f"lines-{i}-id": pk for i, pk in enumerate(ids)}})
        self.assertEqual(self.source_state(), before)

    def test_service_fields_cannot_be_posted(self):
        url, data = self.open_copy()
        self.save(url, data, status="issued", paid_amount="500", pk=self.source.pk, id=self.source.pk,
                  contract="", created_at="2020-01-01")
        copy = self.assertOneCopy()
        self.assertEqual((copy.status, copy.paid_amount), ("draft", 0))

    def test_put_is_not_accepted(self):
        self.assertEqual(self.client.put(reverse("invoice_copy", args=[self.source.pk])).status_code, 405)


class ReturnTests(CopyTestCase):
    def card(self, invoice):
        return reverse("invoice_edit", args=[invoice.pk])

    def test_from_card_back_to_source_through_error_save_and_actions(self):
        url, data = self.open_copy()
        self.assertEqual(close_url(self.client.get(url)), self.card(self.source))
        bad = self.save(url, data, customer="")
        self.assertEqual(close_url(bad), self.card(self.source))
        location = self.save(url, data)["Location"]
        copy, = self.copies()
        page = self.client.get(location)
        self.assertEqual(close_url(page), self.card(self.source))
        location = self.client.post(location, {**PageForm(html(page)).values, "action": "save"})["Location"]
        for action in ("post", "unpost"):
            page = html(self.client.get(location))
            found = re.search(rf'formaction="([^"]*/{copy.pk}/{action}/[^"]*)"', page).group(1).replace("&amp;", "&")
            location = self.client.post(found)["Location"]
            self.assertEqual(close_url(self.client.get(location)), self.card(self.source), action)
        delete = re.search(r'formaction="([^"]*/delete/[^"]*)"', html(self.client.get(location))).group(1)
        self.assertEqual(self.client.post(delete.replace("&amp;", "&"))["Location"], self.card(self.source))

    def test_from_list_back_to_same_filters_and_page(self):
        for _ in range(24):
            self.make_invoice(lines=False)
        params = {"q": "Покупатель", "status": "draft", "per_page": "20", "page": "2", "partner": "Покуп",
                  "date_from": "2026-01-01"}
        query = "?" + "&".join(f"{k}={quote(v)}" for k, v in params.items())
        opened = self.list_copy([self.source.pk], query)["Location"]
        page = self.client.get(opened)
        data = PageForm(html(page)).values
        bad = self.save(opened, data, customer="")
        known = set(Invoice.objects.values_list("pk", flat=True))
        saved = self.save(opened, data)["Location"]
        copy = Invoice.objects.exclude(pk__in=known).get()
        self.assertEqual(urlsplit(saved).path, self.card(copy))
        for response in (page, bad, self.client.get(saved)):
            close = urlsplit(close_url(response))
            self.assertEqual((close.path, parse_qs(close.query)),
                             (reverse("invoice_list"), {k: [v] for k, v in params.items()}))
        self.assertEqual(self.client.get(close_url(page)).context["page_obj"].number, 2)

    def test_long_cyrillic_filters_are_kept_whole(self):
        long = "Общество с ограниченной ответственностью «Ромашка»"
        opened = self.list_copy([self.source.pk], f"?partner={quote(long)}&q={quote(long)}&page=1")["Location"]
        close = parse_qs(urlsplit(close_url(self.client.get(opened))).query)
        self.assertEqual(close, {"partner": [long], "q": [long], "per_page": ["20"]})   # первая страница — без номера
        # не помещаются в адрес — хранятся на сервере целиком, в адресе только ссылка на них
        huge = "ы" * 190
        opened = self.list_copy([self.source.pk], f"?partner={quote(huge)}&q={quote(huge)}")["Location"]
        self.assertRegex(parse_qs(urlsplit(opened).query)["back"][0], r"^list~[A-Za-z0-9_-]{16,32}$")
        close = urlsplit(close_url(self.client.get(opened)))
        self.assertEqual((close.path, parse_qs(close.query)),
                         (reverse("invoice_list"), {"partner": [huge], "q": [huge], "per_page": ["20"]}))
        # те же фильтры прямо в адресе карточки длиннее предела адреса — просто список, без обрезанных
        direct = (reverse("invoice_copy", args=[self.source.pk]) + "?back="
                  + quote(f"list?q={quote(huge)}&partner={quote(huge)}"))
        self.assertEqual(close_url(self.client.get(direct)), reverse("invoice_list"))

    def test_foreign_and_wrong_return_is_not_accepted(self):
        for back in ("https://evil.example/", "//evil.example", "/admin/", "javascript:alert(1)", "invoice:abc",
                     "invoice:²", "invoice:", f"invoice:{self.source.pk + 999}", "payment:1", "list/../admin",
                     "list?next=//evil.example", "invoice:" + "9" * 30, ""):
            with self.subTest(back=back):
                for url in (reverse("invoice_copy", args=[self.source.pk]), self.card(self.source)):
                    response = self.client.get(url, {"back": back})
                    # «list?next=…» — это просто «список» (чужой параметр отброшен): из карточки — к её строке
                    row = f"#row-{self.source.pk}" if back.startswith("list?") and url == self.card(self.source) else ""
                    self.assertEqual(close_url(response), reverse("invoice_list") + row)

    def test_return_is_kept_out_of_created_invoice(self):
        """Место возврата — только навигация: чужой счёт в back ничего в копии не меняет."""
        other = self.make_invoice(lines=False, customer=self.other)
        url = reverse("invoice_copy", args=[self.source.pk]) + f"?back=invoice:{other.pk}"
        self.save(url, PageForm(html(self.client.get(url))).values)
        copy = Invoice.objects.exclude(pk__in=[self.source.pk, other.pk]).get()
        self.assertEqual((copy.customer, self.rows_of(copy)), (self.customer, self.expected_rows()))

    def test_card_never_closes_into_itself(self):
        page = self.client.get(self.card(self.source), {"back": f"invoice:{self.source.pk}"})
        self.assertEqual(close_url(page), reverse("invoice_list"))

    def test_deleted_source_closes_into_list(self):
        location = self.save(*self.open_copy())["Location"]
        self.source.delete()
        self.assertEqual(close_url(self.client.get(location)), reverse("invoice_list"))

    def test_ordinary_invoices_close_into_list_as_before(self):
        for url in (reverse("invoice_create"), self.card(self.source)):
            self.assertEqual(close_url(self.client.get(url)), reverse("invoice_list"))
        for name in ("invoice_post", "invoice_unpost"):
            self.assertEqual(self.client.post(reverse(name, args=[self.source.pk]))["Location"],
                             self.card(self.source))
        self.assertEqual(self.client.post(reverse("invoice_delete", args=[self.source.pk]))["Location"],
                         reverse("invoice_list"))

    def test_refused_delete_keeps_return(self):
        location = self.save(*self.open_copy())["Location"]
        copy, = self.copies()
        Task.objects.create(title="Позвонить", creator=self.people["second"], assignee=self.people["second"],
                            link_type="invoice", invoice=copy)
        delete = re.search(r'formaction="([^"]*/delete/[^"]*)"', html(self.client.get(location))).group(1)
        response = self.client.post(delete.replace("&amp;", "&"))
        self.assertIn("Удаление счёта невозможно", texts(response))
        self.assertEqual(close_url(self.client.get(response["Location"])), self.card(self.source))


class RepeatTests(CopyTestCase):
    def test_same_submission_again_creates_one_invoice(self):
        url, data = self.open_copy()
        answers = [self.save(url, data) for _ in range(3)]
        copy = self.assertOneCopy()
        self.assertEqual({a["Location"] for a in answers}, {answers[0]["Location"]})
        self.assertEqual(urlsplit(answers[0]["Location"]).path, reverse("invoice_edit", args=[copy.pk]))
        self.assertIn("Эта копия уже сохранена", texts(answers[2]))
        self.assertEqual(close_url(self.client.get(answers[2]["Location"])),
                         reverse("invoice_edit", args=[self.source.pk]))

    def test_repeat_never_overwrites_later_changes(self):
        url, data = self.open_copy()
        self.save(url, data)
        copy, = self.copies()
        Invoice.objects.filter(pk=copy.pk).update(comment="Исправлено", customer=self.other)
        copy.lines.filter(product=self.phone).update(price="5.00")
        copy.lines.filter(product=self.work).delete()
        copy.refresh_from_db()
        copy.post()
        before = self.snapshot()
        # и точный повтор, и повтор с другими данными, и повтор с ошибкой в полях
        for changes in ({}, {"comment": "Старая форма", "lines-0-price": "1.00"}, {"customer": ""}, {"date": "x"}):
            response = self.save(url, data, **changes)
            self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[copy.pk]))
        self.assertEqual(self.snapshot(), before)

    def test_repeat_with_manual_number_is_not_an_error(self):
        url, data = self.open_copy()
        first = self.save(url, data, number="900")
        second = self.save(url, data, number="900")         # для проверки полей номер уже «занят»
        self.assertEqual(second["Location"], first["Location"])
        self.assertOneCopy()

    def test_new_opening_creates_another_copy(self):
        for _ in range(3):
            self.save(*self.open_copy())
        copies = self.copies()
        self.assertEqual(len({c.number for c in copies}), 3)
        self.assertEqual([self.rows_of(c) for c in copies], [self.expected_rows()] * 3)

    def test_two_tabs_are_independent(self):
        (url, first), (_, second) = self.open_copy(), self.open_copy()
        self.save(url, second)
        self.save(url, first)
        self.save(url, second)
        self.assertEqual(len(self.copies()), 2)

    def test_repeat_after_copy_deleted_creates_nothing(self):
        url, data = self.open_copy()
        self.save(url, data)
        self.copies()[0].delete()
        response = self.save(url, data)
        self.assertIn("уже удалена — новая не создана", texts(response))
        self.assertEqual(response["Location"], reverse("invoice_edit", args=[self.source.pk]))
        self.assertEqual(self.copies(), [])

    def test_repeat_after_source_deleted_returns_copy(self):
        url, data = self.open_copy()
        self.save(url, data)
        copy, = self.copies()
        self.source.delete()
        response = self.save(url, data)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[copy.pk]))
        self.assertEqual(Invoice.objects.count(), 1)

    def test_lost_answer_then_edited_form_is_still_one_copy(self):
        """Ответ потерялся; форму поправили с ошибкой, исправили и отправили снова."""
        url, data = self.open_copy()
        bad = self.save(url, data, customer="")             # ошибка до первого сохранения
        fixed = PageForm(html(bad)).values
        self.save(url, data)                                # прежняя отправка той же формы всё же прошла
        self.save(url, fixed, customer=self.customer.pk)
        self.assertOneCopy()

    def test_refused_keys(self):
        url, data = self.open_copy()
        forged = signing.dumps({"u": self.people["manager"].pk, "i": self.source.pk, "n": "0" * 32}, salt="другой")
        short = signing.dumps({"u": self.people["manager"].pk, "i": self.source.pk, "n": "0"}, salt=invoice_copy.SALT)
        listed = signing.dumps([1, 2], salt=invoice_copy.SALT)
        _, foreign = self.open_copy(client=self.as_user("second"))
        cases = {"нет ключа": None, "пустой": "", "мусор": "abc", "испорчен": data[KEY][:-1] + "_",
                 "длинный": "x" * 5000, "чужая подпись": forged, "без числа": short, "не словарь": listed,
                 "другого пользователя": foreign[KEY], "обычный токен формы": submit_once.new_token(),
                 "ключ платежа": key_from_card(self.client, self.source)}
        before = self.snapshot()
        for name, key in cases.items():
            with self.subTest(key=name):
                body = {k: v for k, v in data.items() if k != KEY}
                response = self.save(url, body if key is None else {**body, KEY: key}, comment="Набрал")
                self.assertContains(response, "Счёт не сохранён")
                values = PageForm(html(response)).values
                self.assertEqual(values["comment"], "Набрал")                       # введённое не потеряно
                self.assertNotIn(values[KEY], ("", key, data[KEY]))                 # и выдан новый ключ
                self.assertEqual(self.snapshot(), before)
        self.save(url, values)                              # осознанное «Сохранить» с новым ключом работает
        self.assertEqual(len(self.copies()), 1)

    def test_stale_form_asks_to_save_again(self):
        url, data = self.open_copy()
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 25 * 3600):
            response = self.save(url, data)
        self.assertContains(response, "больше суток назад")
        self.assertEqual(self.copies(), [])
        self.save(url, PageForm(html(response)).values)
        self.assertOneCopy()

    def test_stale_repeat_of_saved_form_returns_copy(self):
        url, data = self.open_copy()
        first = self.save(url, data)
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 25 * 3600):
            again = self.save(url, data)
        self.assertEqual(again["Location"], first["Location"])
        self.assertOneCopy()

    def test_long_return_does_not_break_saving(self):
        """Адрес в записи о ключе ограничен 512 знаками — место возврата в неё не пишется."""
        text = quote("Очень длинное название покупателя для отбора " * 2)
        url = self.list_copy([self.source.pk], f"?q={text}&partner={text}")["Location"]
        data = PageForm(html(self.client.get(url))).values
        first, second = self.save(url, data), self.save(url, data)
        self.assertGreater(len(first["Location"]), 512)
        self.assertEqual(first["Location"], second["Location"])
        self.assertLess(len(SubmitToken.objects.get().url), 100)

    def test_ordinary_creation_is_unchanged(self):
        """Обычная форма создания: свой токен, «Сохранить и выставить» на месте."""
        page = self.client.get(reverse("invoice_create"))
        form = PageForm(html(page))
        self.assertEqual(form.buttons, ["save", "save_post"])
        data = {**form.values, "customer": self.customer.pk, "action": "save_post", "lines-TOTAL_FORMS": 1,
                "lines-0-product": self.work.pk, "lines-0-quantity": "1", "lines-0-price": "700",
                "lines-0-discount": "0", "lines-0-vat_rate": "none"}         # пустой счёт не выставить
        first = self.client.post(reverse("invoice_create"), data)
        second = self.client.post(reverse("invoice_create"), data)
        self.assertEqual(first["Location"], second["Location"])
        created, = self.copies()
        self.assertEqual(created.status, "issued")


class PaymentsStillWorkTests(CopyTestCase):
    """Возврат из ордера и защита создания ордеров — для исходного счёта и для копии."""

    def test_order_from_copy_and_from_source(self):
        Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        location = self.save(*self.open_copy())["Location"]
        copy, = self.copies()
        for invoice, card in ((copy, location), (self.source, reverse("invoice_edit", args=[self.source.pk]))):
            # кнопка несёт место возврата счёта (?back=…), если оно есть
            key = re.search(r'/cash/[^"]*" name="payment_key" value="([^"]+)"', html(self.client.get(card))).group(1)
            answers = [send_key(self.client, invoice, key, Account.KIND_CASH) for _ in range(2)]
            payment = Payment.objects.get(invoice=invoice)
            self.assertEqual((payment.amount, payment.status, payment.counterparty),
                             (Decimal("722.22"), "draft", self.customer))
            self.assertEqual(answers[0]["Location"], answers[1]["Location"])
            self.assertEqual(close_url(self.client.get(answers[0]["Location"])),
                             reverse("invoice_edit", args=[invoice.pk]))


class RollbackTests(CopyWorld, TransactionTestCase):
    """Ошибка при сохранении: ни счёта, ни строк, ни номера, ни занятого ключа; повтор создаёт одну копию."""

    def setUp(self):
        self.make_world()
        self.client = self.as_user("manager", raise_request_exception=False)

    def test_failures_leave_nothing_and_key_is_usable(self):
        url, data = self.open_copy()
        before, seen = self.snapshot(), []

        def failing(token, target):
            seen.append((Invoice.objects.count(), InvoiceLine.objects.count(), SubmitToken.objects.count()))
            raise RuntimeError("сбой перед завершением")

        with mock.patch.object(submit_once, "remember_token", failing):
            self.assertEqual(self.save(url, data).status_code, 500)
        self.assertEqual(seen, [(2, 6, 1)])                                 # откатываться было чему
        self.assertEqual(self.snapshot(), before)

        original = InvoiceLine.save
        saved = []

        def second_line_fails(line, *args, **kwargs):
            saved.append(line)
            if len(saved) == 2:
                raise RuntimeError("сбой на второй строке")
            return original(line, *args, **kwargs)

        with mock.patch.object(InvoiceLine, "save", second_line_fails):
            self.assertEqual(self.save(url, data).status_code, 500)
        self.assertEqual(self.snapshot(), before)

        first, again = self.save(url, data), self.save(url, data)
        self.assertEqual(first["Location"], again["Location"])
        self.assertOneCopy()


@skipUnless(POSTGRES, "одновременные запросы проверяются только на PostgreSQL")
class ConcurrentSaveTests(CopyWorld, ConcurrencyMixin, TransactionTestCase):
    """Отдельные соединения; ожидание второго запроса подтверждает pg_stat_activity —
    именно на вставке ключа формы."""

    def setUp(self):
        self.make_world()
        self.one, self.two = (self.as_user("manager", raise_request_exception=False) for _ in range(2))
        self.answers = {}

    def _lock_waiters(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid() "
                "AND query LIKE 'INSERT INTO \"core_submittoken\"%%'")
            return cursor.fetchone()[0]

    def send(self, index, client, url, data, **changes):
        self.answers[index] = self.save(url, data, client, **changes)

    def test_second_waits_and_gets_first_copy(self):
        url, data = self.open_copy(client=self.one)
        results = self.run_overlapping(lambda: self.send(0, self.one, url, data),
                                       lambda: self.send(1, self.two, url, data),
                                       pause_on=(submit_once, "remember_token"))
        self.assertEqual(results, [None, None])
        copy = self.assertOneCopy()
        self.assertEqual(self.answers[0]["Location"], self.answers[1]["Location"])
        self.assertEqual(urlsplit(self.answers[1]["Location"]).path, reverse("invoice_edit", args=[copy.pk]))
        self.assertIn("Эта копия уже сохранена", texts(self.answers[1]))

    def test_first_rolls_back_second_creates_exactly_one(self):
        url, data = self.open_copy(client=self.one)
        original, started = submit_once.remember_token, []

        def fails_in_first(token, target):
            if threading.current_thread().name == "op-0":
                started.append((Invoice.objects.count(), InvoiceLine.objects.count()))
                raise RuntimeError("сбой первого запроса")
            return original(token, target)

        with mock.patch.object(submit_once, "remember_token", fails_in_first):
            results = self.run_overlapping(lambda: self.send(0, self.one, url, data),
                                           lambda: self.send(1, self.two, url, data),
                                           pause_on=(InvoiceLine, "save"))
        self.assertEqual(results, [None, None])
        self.assertEqual(started, [(2, 6)])                                 # первый действительно всё записал
        self.assertEqual([self.answers[i].status_code for i in (0, 1)], [500, 302])
        copy = self.assertOneCopy()
        self.assertEqual(copy.number, "00001")                              # номер первого не потерян
        self.send(2, self.one, url, data)
        self.assertEqual(self.answers[2]["Location"], self.answers[1]["Location"])
        self.assertOneCopy()

    def test_three_repeats_at_once_create_one(self):
        clients = [self.as_user("manager") for _ in range(3)]
        url, data = self.open_copy(client=clients[0])
        results = self.run_together(*[lambda c=c, i=i: self.send(i, c, url, data) for i, c in enumerate(clients)])
        self.assertEqual(results, [None] * 3)
        self.assertOneCopy()
        self.assertEqual(len({a["Location"] for a in self.answers.values()}), 1)

    def test_repeat_finished_during_field_check_is_not_an_error(self):
        """Введён номер вручную. Второй запрос ещё не видел ключ занятым, но к проверке номера
        первый уже завершился: номер «занят» самой копией. Ответ — копия, а не ошибка."""
        url, data = self.open_copy(client=self.one)
        started, proceed = threading.Event(), threading.Event()
        clean = InvoiceCopyForm.clean

        def paused_clean(form):
            if threading.current_thread().name == "op-0":
                started.set()
                proceed.wait(timeout=20)
            return clean(form)

        def late():
            self.send(0, self.one, url, data, number="777")

        with mock.patch.object(InvoiceCopyForm, "clean", paused_clean):
            results = [None]
            thread = self._start(late, 0, results)
            self.assertTrue(started.wait(timeout=20))
            self.send(1, self.two, url, data, number="777")     # этот завершается целиком
            proceed.set()
            self._join([thread])
        self.assertEqual(results, [None])
        self.assertOneCopy()
        self.assertEqual(self.answers[0].status_code, 302)
        self.assertEqual(self.answers[0]["Location"], self.answers[1]["Location"])

    def test_independent_openings_at_once_create_two(self):
        (url, first), (_, second) = self.open_copy(client=self.one), self.open_copy(client=self.two)
        results = self.run_together(lambda: self.send(0, self.one, url, first),
                                    lambda: self.send(1, self.two, url, second))
        self.assertEqual(results, [None, None])
        copies = self.copies()
        self.assertEqual(len({c.number for c in copies}), 2)
        self.assertEqual([self.rows_of(c) for c in copies], [self.expected_rows()] * 2)

    def test_different_users_at_once_create_two(self):
        second = self.as_user("second")
        (url, mine), (_, theirs) = self.open_copy(client=self.one), self.open_copy(client=second)
        results = self.run_together(lambda: self.send(0, self.one, url, mine),
                                    lambda: self.send(1, second, url, theirs))
        self.assertEqual(results, [None, None])
        self.assertEqual(len(self.copies()), 2)
