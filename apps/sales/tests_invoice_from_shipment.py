"""Счёт из отгрузки: «Создать → Счёт» в карточке отгрузки (apps/sales/invoice_from_shipment.py,
views.shipment_to_invoice).

Кнопка нажимается так, как это делает браузер: её адрес (formaction) берётся из страницы
карточки — вместе с местом возврата. Прямые запросы без кнопки — только там, где
проверяется отказ.
"""
import re
import threading
from datetime import date
from decimal import Decimal
from unittest import mock, skipUnless
from urllib.parse import parse_qs, quote, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import DatabaseError, connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Product, Unit
from apps.core import based_on, roles
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import DocumentNumber, Organization, Warehouse
from apps.finance import settlements
from apps.finance.models import Account, Payment
from apps.orders import payment as order_payment
from apps.orders import services as order_services
from apps.orders.models import OrderInvoice
from apps.partners.models import Counterparty
from apps.purchases.models import Receipt
from apps.tasks.testing import accounting_state

from . import invoice_from_shipment, invoice_links
from .models import Invoice, InvoiceLine, Shipment, ShipmentLine
from .tests_invoice_copy import PageForm, close_url, html, texts

User = get_user_model()
POSTGRES = connection.vendor == "postgresql"
MENU = 'id="shipment-create-menu"'


class World:
    """Отгрузка во второй организации и со второго склада: значения по умолчанию не должны
    незаметно заменить перенесённые. Цены строк не совпадают с карточками товаров."""

    def make_world(self):
        Organization.objects.create(name="По умолчанию", is_default=True)
        Warehouse.objects.create(name="Главный", is_default=True)
        self.org = Organization.objects.create(name="Вторая")
        self.org_free = Organization.objects.create(name="Без НДС", vat_payer=False)
        self.wh = Warehouse.objects.create(name="Магазин")
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.supplier = Counterparty.objects.create(name="Поставщик", partner_type=Counterparty.TYPE_SUPPLIER)
        unit = Unit.objects.create(name="шт")
        self.cable = Product.objects.create(name="Кабель", unit=unit, sale_price=500)
        self.work = Product.objects.create(name="Монтаж", unit=unit, item_type=Product.TYPE_SERVICE, sale_price=700)
        self.phone = Product.objects.create(name="Телефон", unit=unit, track_serials=True, sale_price=900)
        self.gift = Product.objects.create(name="Подарок", unit=unit, sale_price=50)
        self.groups = {name: Group.objects.get_or_create(name=name)[0] for name in roles.ALL_ROLES}
        self.people = {}
        for name, role in (("manager", roles.ROLE_MANAGER), ("second", roles.ROLE_MANAGER),
                           ("admin", roles.ROLE_ADMIN), ("accountant", roles.ROLE_ACCOUNTANT),
                           ("keeper", roles.ROLE_STOREKEEPER), ("nobody", None)):
            user = self.people[name] = User.objects.create(username=name)       # вход — force_login
            if role:
                user.groups.add(self.groups[role])
        self.people["root"] = User.objects.create(username="root", is_superuser=True)
        self.client = self.as_user("manager")

    def as_user(self, name, **kwargs):
        client = Client(**kwargs)
        client.force_login(self.people[name])
        return client

    def stock_in(self):
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.supplier,
                                         date=date(2026, 1, 10))
        receipt.lines.create(product=self.phone, quantity=2, price=50, vat_rate="20", serial_numbers="SN-1\nSN-2")
        receipt.lines.create(product=self.cable, quantity=10, price=40, vat_rate="20")
        receipt.lines.create(product=self.gift, quantity=5, price=1, vat_rate="20")
        receipt.post()

    def make_shipment(self, lines=True, **fields):
        shipment = Shipment.objects.create(**{"organization": self.org, "warehouse": self.wh,
                                              "customer": self.customer, "date": date(2026, 2, 1),
                                              "comment": "Выдано водителю", **fields})
        if lines:
            # товар, услуга, скидка с тремя знаками, нулевая цена, повтор товара; разные ставки НДС
            shipment.lines.create(product=self.phone, quantity=2, price="111.11", vat_rate="10",
                                  serial_numbers="SN-1\nSN-2")
            shipment.lines.create(product=self.work, quantity="1.5", price="200.00", vat_rate="none")
            shipment.lines.create(product=self.cable, quantity=3, price="100.00", discount="33.333", vat_rate="20")
            shipment.lines.create(product=self.gift, quantity=1, price="0.00", vat_rate="0")
            shipment.lines.create(product=self.cable, quantity=1, price="450.00", vat_rate="20")
        return shipment

    @staticmethod
    def post_as_before(shipment):
        """Отгрузка, проведённая до запрета нулевой стоимости: бесплатная строка («Подарок») в ней есть."""
        with mock.patch.object(Shipment, "FORBID_FREE_LINES", False):
            shipment.post()

    ROWS = [("phone", "2.000", "111.11", "0.000", "10", "SN-1\nSN-2"),
            ("work", "1.500", "200.00", "0.000", "none", ""),
            ("cable", "3.000", "100.00", "33.333", "20", ""),
            ("gift", "1.000", "0.00", "0.000", "0", ""),
            ("cable", "1.000", "450.00", "0.000", "20", "")]

    def expected_rows(self, vat=None):
        return [(str(getattr(self, name).pk), q, p, d, vat or v, s) for name, q, p, d, v, s in self.ROWS]

    @staticmethod
    def rows_of(invoice):
        return [tuple(str(v) for v in row) for row in invoice.lines.order_by("pk").values_list(
            "product_id", "quantity", "price", "discount", "vat_rate", "serial_numbers")]

    # ----- действия пользователя

    def card(self, shipment, client=None, query=""):
        response = (client or self.client).get(reverse("shipment_edit", args=[shipment.pk]) + query)
        assert response.status_code == 200, response.status_code
        return response

    def create_action(self, shipment, client=None, query=""):
        """Адрес пункта «Создать → Счёт» в карточке отгрузки."""
        found = re.findall(r'formaction="([^"]*/invoice/[^"]*)"[^>]*>(?:<i[^>]*></i>)?Счёт</button>',
                           html(self.card(shipment, client, query)))
        assert len(found) == 1, f"пунктов «Счёт»: {len(found)}"
        return found[0].replace("&amp;", "&")

    def press(self, shipment, client=None, query=""):
        """Нажать «Создать → Счёт» в карточке: ответ на нажатие."""
        client = client or self.client
        return client.post(self.create_action(shipment, client, query))

    def open_link(self, shipment, client=None, query=""):
        """Ссылка «Открыть счёт: …» в меню «Создать» карточки отгрузки."""
        found = re.findall(r'<a class="dropdown-item" href="([^"]*)"[^>]*>(?:<i[^>]*></i>)?Открыть счёт: ([^<]*)</a>',
                           html(self.card(shipment, client, query)))
        assert len(found) == 1, f"ссылок «Открыть счёт»: {len(found)}"
        return found[0][0].replace("&amp;", "&"), found[0][1]

    # ----- проверки

    def invoices(self):
        return list(Invoice.objects.order_by("pk"))

    def state(self, without_link=False):
        """Всё учётное, кроме счетов и счётчика номеров. without_link — у отгрузок без связи со счётом
        и полей основания ТОРГ-12: их меняет создание счёта, они проверяются отдельно (printed_basis)."""
        state = accounting_state()
        for label in ("sales.Invoice", "sales.InvoiceLine", "core.DocumentNumber"):
            state.pop(label)
        if without_link:
            for row in state["sales.Shipment"]:
                for name in ("invoice_id", "torg12_basis", "torg12_basis_blank"):
                    row.pop(name)
        return state

    def printed_basis(self, shipment, client=None):
        """Поле «Основание» печатной формы ТОРГ-12 (HTML той же печати, что и PDF), None — пустое. Само поле с
        местом для заполнения от руки есть в бланке всегда; в пустом нет и номера с датой в блоке кодов."""
        page = (client or self.client).get(reverse("print_shipment_torg12", args=[shipment.pk]), {"fmt": "html"})
        assert page.status_code == 200, page.status_code
        text = html(page)
        cells = [re.search(rf'<td[^>]*class="[^"]*{name}"[^>]*>(.*?)</td>', text, re.S).group(1)
                 for name in ("t12-basis", "t12-basis-number", "t12-basis-date")]
        assert cells[0] or not any(cells), f"основания нет, а в блоке кодов — {cells[1:]}"
        return cells[0] or None

    def basis_fields(self, shipment):
        return Shipment.objects.filter(pk=shipment.pk).values_list("torg12_basis", "torg12_basis_blank").get()

    def invoice_numbers(self):
        return list(DocumentNumber.objects.filter(doc_type="invoice").order_by("pk").values())


class CreateTestCase(World, TestCase):
    def setUp(self):
        self.make_world()


class FieldsTests(CreateTestCase):
    def test_every_model_field_is_decided(self):
        """Новое поле отгрузки, счёта или их строк не попадёт в счёт и не потеряется незаметно."""
        m = invoice_from_shipment
        for model, names in ((Shipment, m.HEADER_COPIED + m.HEADER_SKIPPED),
                             (ShipmentLine, m.LINE_COPIED + m.LINE_SKIPPED),
                             (Invoice, m.HEADER_COPIED + m.INVOICE_DEFAULTS),
                             (InvoiceLine, m.LINE_COPIED + ("id", "invoice"))):
            with self.subTest(model=model.__name__):
                self.assertEqual(sorted(names), sorted(f.name for f in model._meta.concrete_fields))

    def test_draft_with_shipment_data_and_new_number(self):
        Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)   # № 00001 занят
        shipment = self.make_shipment()
        response = self.press(shipment)
        invoice = Invoice.objects.latest("pk")
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
        self.assertEqual((invoice.organization, invoice.warehouse, invoice.customer),
                         (self.org, self.wh, self.customer))
        self.assertEqual((invoice.number, invoice.date, invoice.status, invoice.paid_amount),
                         ("00002", timezone.localdate(), "draft", 0))
        self.assertEqual((invoice.contract, invoice.due_date, invoice.comment), (None, None, ""))
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual(invoice.total, shipment.total)
        self.assertEqual(invoice.vat_total, sum(line.vat_total for line in shipment.lines.all()))
        shipment.refresh_from_db()
        self.assertEqual(shipment.invoice, invoice)
        self.assertIn(f"Создан счёт № 00002 от {timezone.localdate():%d.%m.%Y} — черновик", texts(response))

    def test_prices_are_from_document_not_catalog(self):
        shipment = self.make_shipment()
        Product.objects.update(sale_price=1)
        self.press(shipment)
        self.assertEqual(self.rows_of(Invoice.objects.get()), self.expected_rows())

    def test_line_order_is_document_order(self):
        """Порядок строк — порядок документа (по id строки), не по товару и не по сумме."""
        shipment = self.make_shipment(lines=False)
        for product, price in ((self.work, 9), (self.cable, 1), (self.phone, 5), (self.cable, 3)):
            shipment.lines.create(product=product, quantity=1, price=price, vat_rate="none")
        self.press(shipment)
        self.assertEqual(list(Invoice.objects.get().lines.order_by("pk").values_list("product_id", "price")),
                         list(shipment.lines.order_by("pk").values_list("product_id", "price")))

    def test_created_invoice_form_shows_the_same_rows_and_saves_unchanged(self):
        """Обычная форма счёта открывает черновик со всеми строками и сохраняет его без правок."""
        shipment = self.make_shipment()
        location = self.press(shipment)["Location"]
        page = self.client.get(location)
        form = PageForm(html(page))
        self.assertEqual([row[0] for row in form.rows()], [r[0] for r in self.expected_rows()])
        response = self.client.post(location, {**form.values, "action": "save"})
        self.assertEqual(response.status_code, 302, texts(response))
        invoice = Invoice.objects.get()
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual(invoice.status, "draft")


class SourceStatesTests(CreateTestCase):
    def test_posted_shipment_changes_only_by_link(self):
        self.stock_in()
        shipment = self.make_shipment()
        self.post_as_before(shipment)
        cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=cash, counterparty=self.customer,
                               amount=100, settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT).post()
        before, debts = self.state(without_link=True), settlements.totals(settlements.settlement_pairs())
        self.press(shipment)
        self.assertEqual(self.state(without_link=True), before)     # строки, проведение, остатки, движения, платежи
        self.assertIsNone(self.printed_basis(shipment))             # основание печатается как до операции
        self.assertEqual(settlements.totals(settlements.settlement_pairs()), debts)
        shipment.refresh_from_db()
        invoice = Invoice.objects.get()
        self.assertEqual((shipment.status, shipment.invoice), ("posted", invoice))
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual(invoice.shipped_amount, shipment.total)        # «Отгружено» счёта — эта отгрузка

    def test_draft_shipment_stays_draft(self):
        shipment = self.make_shipment()
        before = self.state(without_link=True)
        self.press(shipment)
        self.assertEqual(self.state(without_link=True), before)
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, "draft")
        self.assertEqual(Invoice.objects.get().shipped_amount, 0)        # черновик отгрузки не «отгружен»

    def test_issuing_invoice_does_not_change_debts(self):
        """Счёт выставлен: меняются только справочные «выставлено» и «отгружено по счёту», не долги."""
        self.stock_in()
        shipment = self.make_shipment()
        shipment.lines.filter(product=self.gift).update(price="5.00")       # выставить можно только платные строки
        shipment.post()
        before = settlements.totals(settlements.settlement_pairs())
        self.press(shipment)
        Invoice.objects.get().post()
        after = settlements.totals(settlements.settlement_pairs())
        self.assertEqual(after, before)
        pair, = [p for p in settlements.settlement_pairs() if p.counterparty == self.customer]
        self.assertEqual((pair.invoiced, pair.invoice_shipped), (shipment.total, shipment.total))

    def test_old_shipment_with_free_line_gives_draft_that_cannot_be_issued(self):
        """Отгрузка проведена до запрета нулевой стоимости. Черновик счёта создаётся — с предупреждением;
        выставить его нельзя ни одной кнопкой, пока цена не исправлена. Номер при отказе не меняется."""
        self.stock_in()
        shipment = self.make_shipment()
        self.post_as_before(shipment)
        response = self.press(shipment)
        invoice = Invoice.objects.get()
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertIn("Нулевая стоимость: строка 4 «Подарок»", texts(response))
        self.assertIn("Перед выставлением укажите цену", texts(response))
        url, state = response["Location"], self.state()
        refused = self.client.post(reverse("invoice_post", args=[invoice.pk]))
        self.assertIn("С такими строками нельзя выставить счёт: строка 4 «Подарок»", texts(refused))
        data = PageForm(html(self.client.get(url))).values
        page = self.client.post(url, {**data, "action": "save_post"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Цена 0 ₽ — укажите цену")
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.number, self.state()), ("draft", "00001", state))
        self.assertEqual(self.client.post(url, {**data, "lines-3-price": "5", "action": "save_post"}).status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.number), ("issued", "00001"))



class Torg12BasisTests(CreateTestCase):
    """Создание счёта не меняет печатаемое основание ТОРГ-12 отгрузки (по печатной форме, а не по полю)."""

    def test_no_basis_stays_no_basis(self):
        """До исправления: после создания счёта печаталось «Счёт № … от …» новой, более поздней даты."""
        self.stock_in()
        shipment = self.make_shipment()
        self.post_as_before(shipment)
        self.assertIsNone(self.printed_basis(shipment))
        response = self.press(shipment)
        shipment.refresh_from_db()
        self.assertIsNotNone(shipment.invoice)                      # связь работает
        self.assertIsNone(self.printed_basis(shipment))             # поле «Основание» по-прежнему пустое
        self.assertEqual((shipment.torg12_basis_mode, self.basis_fields(shipment)), ("blank", (None, True)))
        self.assertIn("Основание в ТОРГ-12 отгрузки не изменилось: поле «Основание» остаётся пустым", texts(response))
        self.assertContains(self.card(shipment), "задано: не печатать")
        self.assertEqual(shipment.status, "posted")

    def test_manual_basis_is_kept_exactly(self):
        text = "Договор поставки № 12/П\nот 01.11.2026"
        shipment = self.make_shipment(torg12_basis=text)
        before = self.printed_basis(shipment)
        self.assertEqual(before, "Договор поставки № 12/П<br>от 01.11.2026")
        response = self.press(shipment)
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).invoice, Invoice.objects.get())   # счёт создан и связан
        self.assertEqual(self.printed_basis(shipment), before)
        self.assertEqual(self.basis_fields(shipment), (text, False))
        self.assertNotIn("Основание в ТОРГ-12", texts(response))       # ничего не менялось — сообщать нечего

    def test_blank_basis_stays_blank(self):
        shipment = self.make_shipment(torg12_basis_blank=True)
        self.press(shipment)
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).invoice, Invoice.objects.get())
        self.assertIsNone(self.printed_basis(shipment))
        self.assertEqual(self.basis_fields(shipment), (None, True))

    def test_later_number_and_date_of_invoice_do_not_change_basis(self):
        shipment = self.make_shipment()
        location = self.press(shipment)["Location"]
        data = PageForm(html(self.client.get(location))).values
        data.update({"number": "777", "date": "2026-12-31"})
        self.assertEqual(self.client.post(location, {**data, "action": "save"}).status_code, 302)
        self.assertEqual(Invoice.objects.get().number, "777")
        self.assertIsNone(self.printed_basis(shipment))

    def test_repeat_does_not_recompute_basis(self):
        shipment = self.make_shipment()
        action = self.create_action(shipment)
        self.client.post(action)
        # пользователь затем выбрал автоматическое основание — теперь печатается счёт
        self.client.post(reverse("shipment_edit", args=[shipment.pk]),
                         {"form_name": "torg12_basis", "action": "torg12_basis_auto"})
        invoice = Invoice.objects.get()
        self.assertEqual(self.printed_basis(shipment), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        repeat = self.client.post(action)                           # повтор того же запроса
        self.assertIn("Новый счёт не создан", texts(repeat))
        self.assertEqual(self.printed_basis(shipment), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        self.assertEqual(self.basis_fields(shipment), (None, False))

    def test_refused_deletion_of_invoice_keeps_saved_basis(self):
        """Счёт держит отгрузка: удаление отклоняется (invoice_links), закреплённое основание — прежнее."""
        shipment = self.make_shipment()
        location = self.press(shipment)["Location"]
        invoice = Invoice.objects.get()
        self.client.post(reverse("invoice_delete", args=[invoice.pk]) + "?" + urlsplit(location).query)
        shipment.refresh_from_db()
        self.assertEqual(shipment.invoice, invoice)
        self.assertEqual(self.basis_fields(shipment), (None, True))
        self.assertIsNone(self.printed_basis(shipment))

    def test_basis_can_be_edited_after_creation(self):
        shipment = self.make_shipment()
        self.press(shipment)
        card = reverse("shipment_edit", args=[shipment.pk])
        self.client.post(card, {"form_name": "torg12_basis", "action": "torg12_basis",
                                "basis-mode": "manual", "basis-text": "Договор № 9"})
        self.assertEqual(self.printed_basis(shipment), "Договор № 9")
        self.client.post(card, {"form_name": "torg12_basis", "action": "torg12_basis", "basis-mode": "blank",
                                "basis-text": "Договор № 9"})
        self.assertEqual((self.printed_basis(shipment), self.basis_fields(shipment)), (None, (None, True)))
        self.client.post(card, {"form_name": "torg12_basis", "action": "torg12_basis_auto"})
        invoice = Invoice.objects.get()
        self.assertEqual(self.printed_basis(shipment), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")

    def test_shipment_from_invoice_keeps_automatic_basis(self):
        """Обычная отгрузка из счёта, как и раньше, печатает свой счёт автоматически."""
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.cable, quantity=1, price=10, vat_rate="20")
        self.client.post(reverse("invoice_to_shipment", args=[invoice.pk]))
        shipment = Shipment.objects.get(invoice=invoice)
        self.assertEqual(self.basis_fields(shipment), (None, False))
        self.assertEqual(self.printed_basis(shipment), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))    # «Открыть счёт» — ничего не меняет
        self.assertEqual(self.printed_basis(shipment), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        self.assertEqual(self.basis_fields(shipment), (None, False))

    def test_refusal_leaves_basis_automatic(self):
        shipment = self.make_shipment()
        ShipmentLine.objects.filter(shipment=shipment, product=self.work).update(vat_rate="18")
        self.press(shipment)
        self.assertEqual((self.invoices(), self.basis_fields(shipment)), ([], (None, False)))


class ReferenceProblemsTests(CreateTestCase):
    def assertRefused(self, shipment, text):
        before, numbers = self.state(), self.invoice_numbers()
        response = self.press(shipment)
        self.assertEqual(response["Location"], reverse("shipment_edit", args=[shipment.pk]))
        self.assertIn(text, texts(response))
        self.assertEqual((self.invoices(), self.state(), self.invoice_numbers()), ([], before, numbers))

    def test_archived_customer_is_refused(self):
        shipment = self.make_shipment()
        self.customer.is_active = False
        self.customer.save()
        self.assertRefused(shipment, "Покупатель «Покупатель» в архиве — счёт не создан")

    def test_customer_no_longer_marked_as_customer_is_refused(self):
        shipment = self.make_shipment()
        Counterparty.objects.filter(pk=self.customer.pk).update(partner_type=Counterparty.TYPE_SUPPLIER)
        self.assertRefused(shipment, "больше не отмечен как покупатель — счёт не создан")

    def test_empty_shipment_is_refused(self):
        self.assertRefused(self.make_shipment(lines=False), "В отгрузке нет позиций — счёт не создан")

    def test_archived_products_organization_and_warehouse_are_kept_with_notices(self):
        shipment = self.make_shipment()
        Product.objects.filter(pk__in=[self.cable.pk, self.work.pk]).update(is_active=False)
        Organization.objects.filter(pk=self.org.pk).update(is_active=False)
        Warehouse.objects.filter(pk=self.wh.pk).update(is_active=False)
        response = self.press(shipment)
        invoice = Invoice.objects.get()
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual((invoice.organization, invoice.warehouse), (self.org, self.wh))
        notices = texts(response)
        self.assertIn("Товары в архиве: «Монтаж», «Кабель» — перенесены в счёт", notices)
        self.assertIn("Организация «Вторая» в архиве", notices)
        self.assertIn("Склад «Магазин» в архиве", notices)
        # обычная форма счёта такие значения принимает: черновик сохраняется без замены
        page = self.client.get(response["Location"])
        saved = self.client.post(response["Location"], {**PageForm(html(page)).values, "action": "save"})
        self.assertEqual(saved.status_code, 302, texts(saved))
        self.assertEqual(self.rows_of(Invoice.objects.get()), self.expected_rows())

    def test_historical_vat_of_organization_that_stopped_charging_vat_is_kept(self):
        """Отгрузку оформили со ставками 10%, 20%, 0%, потом организация перестала выставлять НДС. Ставки
        переносятся как есть, с предупреждением. Прежде был отказ: сохранение счёта переводило такие строки
        в «Без НДС». Теперь сохранённая строка ставку не теряет (line_rules.apply_vat) — причины отказа нет."""
        for change in ({"vat_payer": False}, {"vat_payer": True, "default_vat_rate": "none"}):
            with self.subTest(change=change):
                Organization.objects.filter(pk=self.org.pk).update(vat_payer=True, default_vat_rate="20")
                shipment = self.make_shipment()
                Organization.objects.filter(pk=self.org.pk).update(**change)
                lines = list(ShipmentLine.objects.filter(shipment=shipment).order_by("pk").values())
                response = self.press(shipment)
                invoice = Shipment.objects.get(pk=shipment.pk).invoice
                self.assertEqual(self.rows_of(invoice), self.expected_rows())
                self.assertEqual((invoice.total, invoice.vat_total),
                                 (shipment.total, sum(line.vat_total for line in shipment.lines.all())))
                self.assertIn("Ставки НДС перенесены из документа-основания (20%, 10%, 0%), а организация «Вторая» "
                              "НДС сейчас не выставляет. Программа их не меняла", texts(response))
                self.assertEqual(list(ShipmentLine.objects.filter(shipment=shipment).order_by("pk").values()), lines)

    def test_historical_vat_survives_next_saves_and_new_line_gets_no_vat(self):
        shipment = self.make_shipment()
        Organization.objects.filter(pk=self.org.pk).update(vat_payer=False)
        location = self.press(shipment)["Location"]
        invoice = Invoice.objects.get()
        data = PageForm(html(self.client.get(location))).values
        saved = self.client.post(location, {**data, "comment": "Проверен", "action": "save"})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertNotIn("заменена на «Без НДС»", texts(saved))
        # добавленная вручную строка — новая продажа: НДС организация сейчас не выставляет
        data = PageForm(html(self.client.get(location))).values
        count = int(data["lines-TOTAL_FORMS"])
        data.update({"lines-TOTAL_FORMS": count + 1, f"lines-{count}-product": self.work.pk, f"lines-{count}-quantity": 1,
                     f"lines-{count}-price": 10, f"lines-{count}-discount": 0, f"lines-{count}-vat_rate": "20"})
        saved = self.client.post(location, {**data, "action": "save"})
        self.assertEqual(saved.status_code, 302)
        self.assertIn(f"Ставка НДС в строках {count + 1} заменена на «Без НДС»", texts(saved))
        self.assertEqual(self.rows_of(invoice)[:-1], self.expected_rows())
        self.assertEqual(self.rows_of(invoice)[-1][4], "none")

    def test_without_vat_lines_of_such_organization_are_copied(self):
        shipment = self.make_shipment(organization=self.org_free, lines=False)
        shipment.lines.create(product=self.cable, quantity=2, price="150.50", discount="5", vat_rate="none")
        shipment.lines.create(product=self.work, quantity=1, price="0.00", vat_rate="none")
        location = self.press(shipment)["Location"]
        invoice = Invoice.objects.get()
        rows = [(str(self.cable.pk), "2.000", "150.50", "5.000", "none", ""), (str(self.work.pk), "1.000", "0.00",
                                                                                "0.000", "none", "")]
        self.assertEqual(self.rows_of(invoice), rows)
        data = PageForm(html(self.client.get(location))).values          # следующее открытие и сохранение
        self.assertEqual(self.client.post(location, {**data, "action": "save"}).status_code, 302)
        self.assertEqual(self.rows_of(invoice), rows)

    def test_current_rates_are_copied_and_kept_on_save(self):
        """Плательщик НДС: 10%, «Без НДС», 20%, 0% — как в отгрузке, и после открытия и сохранения счёта."""
        shipment = self.make_shipment()
        location = self.press(shipment)["Location"]
        invoice = Invoice.objects.get()
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual((invoice.total, invoice.vat_total),
                         (shipment.total, sum(line.vat_total for line in shipment.lines.all())))
        data = PageForm(html(self.client.get(location))).values
        self.assertEqual(self.client.post(location, {**data, "action": "save"}).status_code, 302)
        self.assertEqual(self.rows_of(invoice), self.expected_rows())

    def test_rate_unknown_to_invoice_is_refused(self):
        shipment = self.make_shipment()
        ShipmentLine.objects.filter(shipment=shipment, product=self.work).update(vat_rate="18")
        self.assertRefused(shipment, "ставки НДС, которых нет среди ставок счёта: 18 — счёт не создан")

    def test_no_notices_for_clean_source(self):
        response = self.press(self.make_shipment())
        self.assertNotIn("архиве", texts(response))
        self.assertNotIn("НДС", texts(response))


class ExistingLinkTests(CreateTestCase):
    def test_shipment_from_invoice_opens_that_invoice(self):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.cable, quantity=1, price=10, vat_rate="20")
        self.client.post(reverse("invoice_to_shipment", args=[invoice.pk]))       # существующий сценарий
        shipment = Shipment.objects.get(invoice=invoice)
        card = html(self.card(shipment))
        self.assertNotIn("/invoice/", card)                                      # пункта «Счёт» нет
        url, label = self.open_link(shipment)
        self.assertEqual(label, f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        self.assertEqual(urlsplit(url).path, reverse("invoice_edit", args=[invoice.pk]))
        # устаревшая страница карточки (пункт «Счёт» был виден): нажатие ведёт в связанный счёт
        before = self.state()
        response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
        self.assertIn("Отгрузка уже связана со счётом", texts(response))
        self.assertIn("Новый счёт не создан", texts(response))
        self.assertEqual((self.invoices(), self.state()), ([invoice], before))

    def test_existing_link_wins_over_later_reference_problems(self):
        """Связанный счёт открывается, даже если покупатель с тех пор в архиве или строки удалены:
        проверки нового счёта к существующему не относятся."""
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        archived, empty = self.make_shipment(invoice=invoice), self.make_shipment(lines=False, invoice=invoice)
        vat = self.make_shipment(invoice=invoice, organization=self.org_free)      # ставки НДС у неплательщика
        Counterparty.objects.filter(pk=self.customer.pk).update(is_active=False)
        for shipment in (archived, empty, vat):
            with self.subTest(shipment=shipment.pk):
                response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
                self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
                self.assertNotIn("не создан:", texts(response))
                self.assertIn("Отгрузка уже связана со счётом", texts(response))
        self.assertEqual(self.invoices(), [invoice])

    def test_several_shipments_of_one_invoice(self):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        first, second = self.make_shipment(invoice=invoice), self.make_shipment(invoice=invoice)
        third = self.make_shipment()
        for shipment in (first, second):
            self.assertEqual(urlsplit(self.open_link(shipment)[0]).path, reverse("invoice_edit", args=[invoice.pk]))
            self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
        self.assertEqual(self.invoices(), [invoice])
        self.press(third)                                   # отдельная отгрузка — свой счёт
        third.refresh_from_db()
        self.assertNotEqual(third.invoice, invoice)
        self.assertEqual(list(invoice.shipments.order_by("pk")), [first, second])
        self.assertEqual(list(third.invoice.shipments.all()), [third])

    def test_repeat_of_the_same_request_creates_one(self):
        shipment = self.make_shipment()
        action = self.create_action(shipment)
        first, again = self.client.post(action), self.client.post(action)
        invoice, = self.invoices()
        self.assertEqual(first["Location"], again["Location"])
        self.assertIn("Новый счёт не создан — открыт существующий", texts(again))
        self.assertEqual(self.rows_of(invoice), self.expected_rows())

    def test_menu_shows_open_after_creation(self):
        shipment = self.make_shipment()
        self.press(shipment)
        invoice = Invoice.objects.get()
        self.assertEqual(self.open_link(shipment)[1], f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")


class LaterChangesTests(CreateTestCase):
    def test_editing_invoice_keeps_link_and_shipment(self):
        shipment = self.make_shipment()
        location = self.press(shipment)["Location"]
        before = self.state()
        data = PageForm(html(self.client.get(location))).values
        data.update({"lines-0-price": "1.00", "lines-1-quantity": "9", "comment": "Изменён"})
        self.assertEqual(self.client.post(location, {**data, "action": "save"}).status_code, 302)
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.comment, invoice.lines.order_by("pk")[0].price), ("Изменён", Decimal("1.00")))
        shipment.refresh_from_db()
        self.assertEqual(shipment.invoice, invoice)
        self.assertEqual(self.state(), before)                       # строки отгрузки не меняются вслед за счётом

    def test_invoice_linked_to_shipment_is_not_deleted(self):
        """До БУХ-А удаление счёта молча снимало связь и разрешало второй счёт. Теперь счёт со связанной отгрузкой
        не удаляется (invoice_links), ничего не меняется, повторное «Создать → Счёт» ведёт в тот же счёт."""
        shipment = self.make_shipment()
        action = self.create_action(shipment)
        location = self.client.post(action)["Location"]
        invoice, before = Invoice.objects.get(), self.state()
        response = self.client.post(reverse("invoice_delete", args=[invoice.pk]) + "?" + urlsplit(location).query)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
        self.assertIn("Удаление счёта невозможно", texts(response))
        self.assertIn(reverse("shipment_edit", args=[shipment.pk]), texts(response))        # ссылка на отгрузку
        with self.assertRaises(invoice_links.InvoiceInUse):
            Invoice.objects.filter(pk=invoice.pk).delete()
        self.assertEqual((self.invoices(), self.state()), ([invoice], before))
        self.assertEqual(urlsplit(self.client.post(action)["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
        self.assertEqual(self.invoices(), [invoice])

    def test_invoice_is_deleted_after_its_draft_shipment_and_number_is_not_reused(self):
        shipment = self.make_shipment()
        self.press(shipment)
        invoice = Invoice.objects.get()
        self.client.post(reverse("shipment_delete", args=[shipment.pk]))
        self.client.post(reverse("invoice_delete", args=[invoice.pk]))
        self.assertEqual(self.invoices(), [])
        self.press(self.make_shipment())
        self.assertEqual(Invoice.objects.get().number, "00002")


class OrderTests(CreateTestCase):
    """Заказ покупателя связан со счетами отдельно (OrderInvoice): новый счёт к заказу не привязывается."""

    def setUp(self):
        super().setUp()
        self.order = order_services.create_order(self.people["admin"], order_services.OrderData(
            organization=self.org, customer=self.customer, title="Касса", responsible=self.people["manager"]))

    def test_shipment_of_order_invoice_opens_it(self):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.cable, quantity=1, price=10, vat_rate="20")
        order_services.link_invoice(self.people["admin"], self.order.pk, invoice.pk)
        shipment = self.make_shipment(invoice=invoice)
        links, paid = list(OrderInvoice.objects.values()), order_payment.for_order(self.order)
        response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[invoice.pk]))
        self.assertEqual((self.invoices(), list(OrderInvoice.objects.values())), ([invoice], links))
        self.assertEqual(order_payment.for_order(self.order), paid)

    def test_new_invoice_is_not_attached_to_order(self):
        other = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        other.lines.create(product=self.cable, quantity=1, price=10, vat_rate="20")
        order_services.link_invoice(self.people["admin"], self.order.pk, other.pk)
        links, paid = list(OrderInvoice.objects.values()), order_payment.for_order(self.order)
        self.press(self.make_shipment())
        new = Invoice.objects.latest("pk")
        self.assertNotEqual(new, other)
        self.assertEqual(list(OrderInvoice.objects.values()), links)
        self.assertEqual(order_payment.for_order(self.order), paid)


class RightsTests(CreateTestCase):
    """Создают те, кто видит отгрузку и создаёт счета: менеджер, администратор, суперпользователь."""

    def test_menu_and_action_exactly_for_those_who_see_shipment_and_create_invoices(self):
        shipment = self.make_shipment()
        url = reverse("shipment_to_invoice", args=[shipment.pk])
        for name in self.people:
            with self.subTest(user=name):
                client = self.as_user(name)
                card = client.get(reverse("shipment_edit", args=[shipment.pk]))
                before = self.state()
                if name in ("manager", "second", "admin", "root"):
                    self.assertContains(card, MENU)
                    self.assertEqual(client.post(url).status_code, 302)
                    Shipment.objects.filter(pk=shipment.pk).update(invoice=None, torg12_basis_blank=False)
                    Invoice.objects.get().delete()
                    continue
                if name == "keeper":
                    self.assertEqual(card.status_code, 200)              # отгрузку видит, меню нет
                    self.assertNotContains(card, MENU)
                    self.assertNotIn("/invoice/", html(card))
                else:
                    self.assertEqual(card.status_code, 403)
                response = client.post(url)
                self.assertEqual(response.status_code, 403)
                self.assertEqual((self.invoices(), self.state()), ([], before))

    def test_refused_user_learns_nothing_about_linked_invoice(self):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                         number="SECRET-77")
        shipment = self.make_shipment(invoice=invoice)
        for name in ("keeper", "accountant", "nobody"):
            with self.subTest(user=name):
                response = self.as_user(name).post(reverse("shipment_to_invoice", args=[shipment.pk]))
                self.assertEqual(response.status_code, 403)
                self.assertNotIn("SECRET-77", html(response))
                self.assertNotIn(str(invoice.pk), response.get("Location", ""))
        self.assertEqual(self.invoices(), [invoice])

    def test_linked_invoice_closed_to_user_is_not_opened_and_not_duplicated(self):
        """Защита на случай прав на уровне документа: счёт не открылся бы — не ведём в него и не
        создаём второй (сейчас роли общие: кто создаёт счета, открывает любой счёт)."""
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                         number="SECRET-77")
        shipment = self.make_shipment(invoice=invoice)
        with mock.patch("apps.sales.views.return_to.card_opens", return_value=False):
            response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
        self.assertEqual(urlsplit(response["Location"]).path, reverse("shipment_edit", args=[shipment.pk]))
        self.assertEqual(texts(response), "Отгрузка уже связана со счётом. Новый счёт не создан")
        self.assertEqual(self.invoices(), [invoice])

    def test_guest_is_sent_to_login(self):
        shipment = self.make_shipment()
        client = Client()
        response = client.post(reverse("shipment_to_invoice", args=[shipment.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assertEqual(self.invoices(), [])

    def test_only_post_with_csrf(self):
        shipment = self.make_shipment()
        url = reverse("shipment_to_invoice", args=[shipment.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        client = self.as_user("manager", enforce_csrf_checks=True)
        self.assertEqual(client.post(url).status_code, 403)
        self.assertEqual(self.invoices(), [])

    def test_role_taken_away_while_card_is_open(self):
        shipment = self.make_shipment()
        action = self.create_action(shipment)
        self.people["manager"].groups.set([self.groups[roles.ROLE_STOREKEEPER]])
        self.assertEqual(self.client.post(action).status_code, 403)
        self.assertEqual(self.invoices(), [])

    def test_link_changed_again_during_request(self):
        """Связь или основание изменились во время запроса, а связанного счёта нет — ничего не создано."""
        shipment = self.make_shipment()
        action = self.create_action(shipment)
        with mock.patch.object(invoice_from_shipment, "create", return_value=invoice_from_shipment.Result(None, False, [])):
            response = self.client.post(action)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("shipment_edit", args=[shipment.pk]))
        self.assertIn("отгрузка только что изменилась (связь со счётом или основание ТОРГ-12)", texts(response))
        self.assertEqual(self.invoices(), [])

    def test_missing_shipment(self):
        shipment = self.make_shipment()
        action = self.create_action(shipment, query="?back=" + quote("list?status=draft"))
        shipment.delete()
        response = self.client.post(action)
        self.assertEqual(response["Location"].split("#")[0], reverse("shipment_list") + "?status=draft")
        self.assertIn("отгрузка не найдена", texts(response))
        self.assertEqual(self.invoices(), [])


class ReturnTests(CreateTestCase):
    """«Закрыть» созданного счёта — в отгрузку, её «Закрыть» — туда, куда вела до создания счёта."""

    BACK = "?back=" + quote("list?partner=Пок&status=draft&page=2")

    def test_list_to_shipment_to_invoice_and_back(self):
        shipment = self.make_shipment()
        list_url = close_url(self.card(shipment, query=self.BACK))
        self.assertEqual(urlsplit(list_url).path, reverse("shipment_list"))
        self.assertEqual(parse_qs(urlsplit(list_url).query), {"partner": ["Пок"], "status": ["draft"], "page": ["2"]})
        response = self.press(shipment, query=self.BACK)
        invoice_page = self.client.get(response["Location"])
        card_url = close_url(invoice_page)
        self.assertEqual(urlsplit(card_url).path, reverse("shipment_edit", args=[shipment.pk]))
        self.assertEqual(close_url(self.client.get(card_url)), list_url)
        # «Открыть счёт» из меню ведёт по той же цепочке
        url, _ = self.open_link(shipment, query=self.BACK)
        self.assertEqual(close_url(self.client.get(url)), card_url)

    def test_refusal_keeps_return(self):
        shipment = self.make_shipment(lines=False)
        list_url = close_url(self.card(shipment, query=self.BACK))
        response = self.press(shipment, query=self.BACK)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("shipment_edit", args=[shipment.pk]))
        self.assertEqual(close_url(self.client.get(response["Location"])), list_url)


class RollbackTests(World, TransactionTestCase):
    """Ошибка на любом шаге: ни счёта, ни строк, ни номера, ни связи; отгрузка как была."""

    def setUp(self):
        self.make_world()
        self.client = self.as_user("manager", raise_request_exception=False)

    def assertNothingWritten(self, before, numbers):
        """Ни счёта, ни строк, ни номера; связь и основание ТОРГ-12 отгрузки — как были."""
        self.assertEqual((self.invoices(), self.state(), self.invoice_numbers()), ([], before, numbers))
        self.assertIsNone(Shipment.objects.get(pk=self.shipment.pk).invoice_id)

    def test_database_error_on_a_line_or_on_link(self):
        self.stock_in()
        self.shipment = self.make_shipment()
        self.post_as_before(self.shipment)
        action = self.create_action(self.shipment)
        before, numbers = self.state(), self.invoice_numbers()
        original, saved = InvoiceLine.save, []

        def third_line_fails(line, *args, **kwargs):
            saved.append((Invoice.objects.count(), InvoiceLine.objects.count()))
            if len(saved) == 3:
                raise DatabaseError("сбой на третьей строке")
            return original(line, *args, **kwargs)

        with mock.patch.object(InvoiceLine, "save", third_line_fails):
            response = self.client.post(action)
        self.assertEqual(saved[-1], (1, 2))                         # откатывать было что
        self.assertEqual(response["Location"], reverse("shipment_edit", args=[self.shipment.pk]))
        self.assertIn("Счёт не создан: не удалось записать данные", texts(response))
        self.assertNothingWritten(before, numbers)

        with mock.patch("apps.sales.models.PostableQuerySet.update", side_effect=DatabaseError("сбой связи")):
            response = self.client.post(action)
        self.assertIn("Счёт не создан: не удалось записать данные", texts(response))
        self.assertNothingWritten(before, numbers)

        self.assertEqual((self.basis_fields(self.shipment), self.printed_basis(self.shipment)), ((None, False), None))
        self.client.post(action)                                    # после сбоев — один счёт с первым номером
        invoice, = self.invoices()
        self.assertEqual((invoice.number, self.rows_of(invoice)), ("00001", self.expected_rows()))
        self.assertEqual((self.basis_fields(self.shipment), self.printed_basis(self.shipment)), ((None, True), None))

    def test_unexpected_error_is_500_and_leaves_nothing(self):
        self.shipment = self.make_shipment()
        action = self.create_action(self.shipment)
        before, numbers = self.state(), self.invoice_numbers()
        with mock.patch.object(invoice_from_shipment, "notices_after", side_effect=RuntimeError("сбой")):
            self.assertEqual(self.client.post(action).status_code, 500)
        self.assertNothingWritten(before, numbers)

    def test_link_appeared_between_read_and_write(self):
        """Без блокировки строки (SQLite) связь может появиться после чтения отгрузки: прочитана
        отгрузка без связи, а другой запрос уже записал свою. Свой счёт откатывается, ответ — тот счёт."""
        self.shipment = self.make_shipment()
        stale = Shipment.objects.select_related("organization", "warehouse", "customer").get(pk=self.shipment.pk)
        action = self.create_action(self.shipment)
        other = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        Shipment.objects.filter(pk=self.shipment.pk).update(invoice=other)      # «другой запрос» успел раньше
        numbers = self.invoice_numbers()
        with mock.patch.object(invoice_from_shipment, "locked_shipment", return_value=stale):
            response = self.client.post(action)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("invoice_edit", args=[other.pk]))
        self.assertIn("Новый счёт не создан", texts(response))
        self.assertEqual(self.invoices(), [other])
        self.assertEqual(self.invoice_numbers(), numbers)


    def test_basis_changed_between_read_and_write(self):
        """Без блокировки строки (SQLite) основание могли задать после чтения отгрузки: счёт не создаётся,
        заданное основание не затирается."""
        self.shipment = self.make_shipment()
        stale = Shipment.objects.select_related("organization", "warehouse", "customer").get(pk=self.shipment.pk)
        action = self.create_action(self.shipment)
        Shipment.objects.filter(pk=self.shipment.pk).update(torg12_basis="Договор № 1")   # «другой запрос»
        before, numbers = self.state(), self.invoice_numbers()
        with mock.patch.object(invoice_from_shipment, "locked_shipment", return_value=stale):
            response = self.client.post(action)
        self.assertIn("отгрузка только что изменилась", texts(response))
        self.assertNothingWritten(before, numbers)
        self.assertEqual(self.printed_basis(self.shipment), "Договор № 1")


@skipUnless(POSTGRES, "одновременные запросы проверяются только на PostgreSQL")
class ConcurrentTests(World, ConcurrencyMixin, TransactionTestCase):
    """Отдельные соединения. Второй запрос ждёт именно блокировку строки отгрузки (pg_stat_activity),
    до номера и счёта не доходит. Без этой блокировки результат был бы тем же за счёт условной
    записи связи (RollbackTests.test_link_appeared_between_read_and_write), но второй запрос
    создавал бы и откатывал лишний счёт."""

    def setUp(self):
        self.make_world()
        self.shipment = self.make_shipment()
        self.action = self.create_action(self.shipment)
        self.answers = {}

    def _lock_waiters(self):
        """Запросы, ждущие блокировку на чтении строки отгрузки. Обычное чтение в PostgreSQL блокировок
        строк не ждёт — значит, это чтение FOR UPDATE. Конец запроса («FOR UPDATE OF …») в pg_stat_activity
        не виден: текст (около 2,6 КБ с полями организации, склада и покупателя) длиннее
        track_activity_query_size (1 КБ по умолчанию) и обрезан."""
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid() "
                "AND query LIKE %s", ['SELECT "sales_shipment"."id"%'])
            return cursor.fetchone()[0]

    def send(self, index, client, action=None):
        self.answers[index] = client.post(action or self.action)

    def assertOneInvoice(self):
        invoice, = self.invoices()
        self.assertEqual(self.rows_of(invoice), self.expected_rows())
        self.assertEqual(Shipment.objects.get(pk=self.shipment.pk).invoice_id, invoice.pk)
        # основание закреплено один раз и печатается как до операции
        self.assertEqual((self.basis_fields(self.shipment), self.printed_basis(self.shipment)), ((None, True), None))
        return invoice

    def test_second_waits_for_lock_and_gets_first_invoice(self):
        one, two = (self.as_user(name, raise_request_exception=False) for name in ("manager", "second"))
        results = self.run_overlapping(lambda: self.send(0, one), lambda: self.send(1, two),
                                       pause_on=(invoice_from_shipment, "create_based_on"))
        self.assertEqual(results, [None, None])
        invoice = self.assertOneInvoice()
        self.assertEqual([urlsplit(self.answers[i]["Location"]).path for i in (0, 1)],
                         [reverse("invoice_edit", args=[invoice.pk])] * 2)
        self.assertIn("Новый счёт не создан — открыт существующий", texts(self.answers[1]))

    def test_first_fails_second_creates_exactly_one(self):
        one, two = (self.as_user("manager", raise_request_exception=False) for _ in range(2))
        original, started = invoice_from_shipment.notices_after, []

        def fails_in_first(*args):
            if threading.current_thread().name == "op-0":
                started.append((Invoice.objects.count(), InvoiceLine.objects.count()))
                raise RuntimeError("сбой первого запроса")
            return original(*args)

        with mock.patch.object(invoice_from_shipment, "notices_after", fails_in_first):
            results = self.run_overlapping(lambda: self.send(0, one), lambda: self.send(1, two),
                                           pause_on=(invoice_from_shipment, "create_based_on"))
        self.assertEqual(results, [None, None])
        self.assertEqual(started, [(1, 5)])                                 # первый действительно всё записал
        self.assertEqual([self.answers[i].status_code for i in (0, 1)], [500, 302])
        self.assertEqual(self.assertOneInvoice().number, "00001")           # номер первого не потерян

    def test_many_presses_at_once_create_one(self):
        clients = [self.as_user(name) for name in ("manager", "manager", "second", "admin")]
        results = self.run_together(*[lambda c=c, i=i: self.send(i, c) for i, c in enumerate(clients)])
        self.assertEqual(results, [None] * 4)
        self.assertOneInvoice()
        self.assertEqual(len({a["Location"] for a in self.answers.values()}), 1)

    def test_different_shipments_at_once_create_own_invoices(self):
        other = self.make_shipment()
        second_action = self.create_action(other)
        one, two = self.as_user("manager"), self.as_user("second")
        results = self.run_together(lambda: self.send(0, one), lambda: self.send(1, two, second_action))
        self.assertEqual(results, [None, None])
        invoices = self.invoices()
        self.assertEqual(len({i.number for i in invoices}), 2)
        self.assertEqual(sorted(Shipment.objects.values_list("invoice_id", flat=True)), [i.pk for i in invoices])
