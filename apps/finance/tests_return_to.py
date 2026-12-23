"""Возврат из платежа в документ, откуда начат сценарий (этап 1 очереди после CRM-1).

Сценарий владельца: счёт → «Приходный ордер» (или «Входящий платёж») →
сохранить / сохранить и провести → «Закрыть» → тот же счёт с актуальной
оплатой. Раньше «Закрыть» всегда вёл в общий список платежей.

Место возврата живёт в адресе карточки (параметр back), у каждой вкладки
своё; сессия, история браузера и Referer не используются. Сервер принимает
только ссылки из явного списка и проверяет права; иначе — список платежей.
"""
import re
from decimal import Decimal
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

from .models import Account, Payment
from .testing import key_from_card, key_from_money, send_key

User = get_user_model()
CLOSE = re.compile(r'<a href="([^"]*)"[^>]*>Закрыть</a>')


def close_url(response):
    found = CLOSE.findall(response.content.decode())
    assert len(found) == 1, f"кнопок «Закрыть»: {len(found)}"
    return found[0].replace("&amp;", "&")


class ReturnBase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.other = Counterparty.objects.create(name="Другой", partner_type=Counterparty.TYPE_CUSTOMER)
        self.product = Product.objects.create(name="Товар", unit=Unit.objects.create(name="шт"))
        self.cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH,
                                           is_default=True)
        self.invoice_a = self.make_invoice(1000)
        self.invoice_b = self.make_invoice(500, customer=self.other)
        self.manager = self.person("manager", roles.ROLE_MANAGER)
        self.accountant = self.person("accountant", roles.ROLE_ACCOUNTANT)
        self.client.force_login(self.manager)

    def make_invoice(self, amount, customer=None):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=customer or self.customer)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def person(self, username, role):
        user = User.objects.create_user(username, password="x")
        user.groups.add(Group.objects.get(name=role))
        return user

    def order_from(self, invoice, client=None, url_name="invoice_to_cash_order", key=key_from_card):
        """Кнопка «Приходный ордер» в карточке счёта: ответ и созданный платёж.
        key — откуда берётся ключ действия (бухгалтеру карточка закрыта — key_from_money)."""
        kind = Account.KIND_CASH if url_name == "invoice_to_cash_order" else Account.KIND_BANK
        client = client or self.client
        response = send_key(client, invoice, key(client, invoice, kind), kind)
        payment = Payment.objects.filter(invoice=invoice).latest("pk")
        return response, payment

    def form_data(self, payment, **changes):
        values = {
            "date": payment.date.isoformat(), "number": payment.number, "time": payment.time.strftime("%H:%M"),
            "organization": payment.organization_id, "account": payment.account_id,
            "counterparty": payment.counterparty_id, "invoice": payment.invoice_id or "",
            "amount": str(payment.amount), "settlement_purpose": payment.settlement_purpose,
            "purpose": payment.purpose, "action": "save",
        }
        values.update(changes)
        return values

    def invoice_url(self, invoice):
        return reverse("invoice_edit", args=[invoice.pk])


class FromInvoiceTests(ReturnBase):
    def test_close_after_creating_order_returns_to_invoice(self):
        response, payment = self.order_from(self.invoice_a)
        card = self.client.get(response["Location"])
        self.assertEqual(close_url(card), self.invoice_url(self.invoice_a))

    def test_bank_payment_from_invoice_also_returns(self):
        response, _ = self.order_from(self.invoice_a, url_name="invoice_to_payment")
        self.assertEqual(close_url(self.client.get(response["Location"])), self.invoice_url(self.invoice_a))

    def test_save_and_save_post_keep_return_and_invoice_shows_payment(self):
        response, payment = self.order_from(self.invoice_a)
        card_url = response["Location"]
        saved = self.client.post(card_url, self.form_data(payment, amount="400"))
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(close_url(self.client.get(saved["Location"])), self.invoice_url(self.invoice_a))
        posted = self.client.post(saved["Location"], self.form_data(payment, amount="400", action="save_post"))
        self.assertEqual(posted.status_code, 302)
        close = close_url(self.client.get(posted["Location"]))
        self.assertEqual(close, self.invoice_url(self.invoice_a))
        invoice_page = self.client.get(close)
        self.assertContains(invoice_page, "Поступило <b>400,00 ₽</b>", html=False)
        self.assertContains(invoice_page, ">Оплачен частично</span>", html=False)

    def test_validation_error_keeps_return(self):
        response, payment = self.order_from(self.invoice_a)
        bad = self.client.post(response["Location"], self.form_data(payment, amount=""))
        self.assertEqual(bad.status_code, 200)                   # форма с ошибкой
        self.assertTrue(bad.context["form"].errors)
        self.assertEqual(close_url(bad), self.invoice_url(self.invoice_a))

    def test_saving_error_keeps_return(self):
        """Ошибка записи (платёж не своей организации кассы) — откат, место возврата прежнее."""
        response, payment = self.order_from(self.invoice_a)
        other_org = Organization.objects.create(name="Чужая")
        other_cash = Account.objects.create(organization=other_org, name="Чужая касса", kind=Account.KIND_CASH)
        bad = self.client.post(response["Location"], self.form_data(payment, account=other_cash.pk,
                                                                     action="save_post"))
        self.assertEqual(bad.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual((payment.account, payment.status), (self.cash, "draft"))
        self.assertEqual(close_url(bad), self.invoice_url(self.invoice_a))

    def test_post_unpost_buttons_keep_return(self):
        response, payment = self.order_from(self.invoice_a)
        card = self.client.get(response["Location"])
        post_action = re.search(r'formaction="([^"]*/post/[^"]*)"', card.content.decode()).group(1)
        posted = self.client.post(post_action.replace("&amp;", "&"))
        self.assertEqual(close_url(self.client.get(posted["Location"])), self.invoice_url(self.invoice_a))
        card = self.client.get(posted["Location"])
        unpost_action = re.search(r'formaction="([^"]*/unpost/[^"]*)"', card.content.decode()).group(1)
        unposted = self.client.post(unpost_action.replace("&amp;", "&"))
        self.assertEqual(close_url(self.client.get(unposted["Location"])), self.invoice_url(self.invoice_a))

    def test_posting_error_keeps_return(self):
        response, payment = self.order_from(self.invoice_a)
        Payment.objects.filter(pk=payment.pk).update(amount=Decimal("0"))       # провести нулевой нельзя
        card = self.client.get(response["Location"])
        post_action = re.search(r'formaction="([^"]*/post/[^"]*)"', card.content.decode()).group(1)
        refused = self.client.post(post_action.replace("&amp;", "&"))
        page = self.client.get(refused["Location"])
        self.assertContains(page, "не проведён")
        self.assertEqual(close_url(page), self.invoice_url(self.invoice_a))

    def test_delete_returns_to_invoice(self):
        response, payment = self.order_from(self.invoice_a)
        card = self.client.get(response["Location"])
        delete_action = re.search(r'formaction="([^"]*/delete/[^"]*)"', card.content.decode()).group(1)
        deleted = self.client.post(delete_action.replace("&amp;", "&"))
        self.assertEqual(deleted["Location"], self.invoice_url(self.invoice_a))
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())


class TabsAndLaterOpeningTests(ReturnBase):
    def test_two_tabs_keep_their_own_return(self):
        first, pay_a = self.order_from(self.invoice_a)
        second, pay_b = self.order_from(self.invoice_b)
        # вкладки сохраняют вперемешку — каждая возвращается в свой счёт
        saved_b = self.client.post(second["Location"], self.form_data(pay_b, action="save_post"))
        saved_a = self.client.post(first["Location"], self.form_data(pay_a))
        self.assertEqual(close_url(self.client.get(saved_a["Location"])), self.invoice_url(self.invoice_a))
        self.assertEqual(close_url(self.client.get(saved_b["Location"])), self.invoice_url(self.invoice_b))

    def test_later_ordinary_opening_returns_to_list(self):
        _, payment = self.order_from(self.invoice_a)
        card = self.client.get(reverse("payment_edit", args=[payment.pk]))
        self.assertEqual(close_url(card), reverse("payment_list"))

    def test_from_own_list_returns_to_same_list(self):
        _, payment = self.order_from(self.invoice_a)
        listing = self.client.get(reverse("payment_list"), {"status": "draft", "per_page": "25"})
        link = re.search(r'data-url="([^"]*)"', listing.content.decode()).group(1).replace("&amp;", "&")
        self.assertTrue(link.startswith(reverse("payment_edit", args=[payment.pk])))
        close = urlsplit(close_url(self.client.get(link)))
        self.assertEqual(close.path, reverse("payment_list"))
        # прежний размер 25 — ближайший из 20 / 50 / 100; возврат — к строке платежа
        self.assertEqual(parse_qs(close.query), {"status": ["draft"], "per_page": ["50"]})
        self.assertEqual(close.fragment, f"row-{payment.pk}")

    def test_repeated_submit_still_creates_one_payment(self):
        url = reverse("payment_create_in") + "?back=list"
        data = {"date": "2026-11-20", "number": "", "time": "10:00", "organization": self.org.pk,
                "account": self.cash.pk, "counterparty": self.customer.pk, "invoice": "", "amount": "10",
                "settlement_purpose": Payment.PURPOSE_UNALLOCATED, "purpose": "", "action": "save",
                "submit_token": "same-token"}
        first = self.client.post(url, data)
        second = self.client.post(url, data)
        self.assertEqual(Payment.objects.filter(amount=Decimal("10")).count(), 1)
        self.assertEqual(second["Location"], first["Location"])
        payment = Payment.objects.get(amount=Decimal("10"))
        self.assertEqual(close_url(self.client.get(first["Location"])), reverse("payment_list") + f"#row-{payment.pk}")


    def test_long_filters_do_not_break_creation(self):
        """Адрес в записи токена ограничен 512 знаками (PostgreSQL отклоняет длиннее)."""
        url = reverse("payment_create_in") + "?" + urlencode({"back": "list?" + urlencode({"q": "Ы" * 100})})
        data = {"date": "2026-11-20", "number": "", "time": "10:00", "organization": self.org.pk,
                "account": self.cash.pk, "counterparty": self.customer.pk, "invoice": "", "amount": "10",
                "settlement_purpose": Payment.PURPOSE_UNALLOCATED, "purpose": "", "action": "save",
                "submit_token": "long-return"}
        first, second = self.client.post(url, data), self.client.post(url, data)
        payment = Payment.objects.get(amount=Decimal("10"))
        self.assertGreater(len(first["Location"]), 512)
        self.assertEqual(second["Location"], reverse("payment_edit", args=[payment.pk]))
        self.assertIn(quote("Ы" * 100), close_url(self.client.get(first["Location"])))


class SafetyTests(ReturnBase):
    def card(self, payment, back):
        return self.client.get(reverse("payment_edit", args=[payment.pk]), {"back": back})

    def test_foreign_or_malformed_return_falls_back_to_list(self):
        _, payment = self.order_from(self.invoice_a)
        for back in ("https://evil.example/", "//evil.example", "/admin/", "javascript:alert(1)",
                     "invoice:abc", "invoice:", "invoice:999999", "shipment:1", "payment:1", "list/../admin",
                     "invoice:²", "invoice:١", "invoice:" + "9" * 40, "list?" + "q=x&" * 1000,
                     f"invoice:{self.invoice_a.pk}/../../admin", "list?next=//evil.example&q=x"):
            close = close_url(self.card(payment, back))
            self.assertTrue(close.startswith(reverse("payment_list")) or close == self.invoice_url(self.invoice_a),
                            (back, close))
            self.assertNotIn("evil", close, back)
            self.assertFalse(close.startswith("//") or "://" in close, back)

    def test_no_access_to_invoice_falls_back_to_list(self):
        """Бухгалтер может провести ордер, но карточка счёта ему закрыта — возврат в платежи."""
        self.client.force_login(self.accountant)
        response, payment = self.order_from(self.invoice_a, key=key_from_money)
        self.assertEqual(close_url(self.client.get(response["Location"])), reverse("payment_list"))
        self.assertEqual(close_url(self.card(payment, f"invoice:{self.invoice_a.pk}")), reverse("payment_list"))

    def test_return_context_never_changes_payment(self):
        response, payment = self.order_from(self.invoice_a)
        card_url = reverse("payment_edit", args=[payment.pk]) + f"?back=invoice:{self.invoice_b.pk}"
        self.client.post(card_url, self.form_data(payment, back=f"invoice:{self.invoice_b.pk}"))
        payment.refresh_from_db()
        self.assertEqual((payment.invoice, payment.organization, payment.counterparty, payment.amount),
                         (self.invoice_a, self.org, self.customer, Decimal("1000.00")))
        self.invoice_b.refresh_from_db()
        self.assertEqual(self.invoice_b.paid_amount, Decimal("0"))
