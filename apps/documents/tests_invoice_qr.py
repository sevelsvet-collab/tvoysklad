"""QR-код печатного счёта — на фактический остаток (РЕШ-03, VAT-P2-5; правило — apps/finance/debt.py).

Платежи, возвраты и отмена проведения — настоящими методами программы. Картинка QR-кода расшифровывается
независимо от кода, который её строит (pyzbar; нет библиотеки — проверка пропускается, строка QR проверена и без неё).
"""
import base64
import re
from decimal import Decimal
from io import BytesIO
from unittest import mock, skipUnless

from django.contrib.auth.models import Group
from django.core import mail
from django.db import connection
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core import roles
from apps.core.models import User
from apps.finance import debt as debts
from apps.finance.models import Payment
from apps.finance.tests_refund_allocation import RefundWorld
from apps.finance.tests_settlements import CUSTOMER_PAYMENT, UNALLOCATED
from apps.sales.models import Invoice

from . import qr

try:
    from pyzbar import pyzbar
except (ImportError, OSError):              # нет библиотеки или её системной части
    pyzbar = None

D = Decimal
BANK = dict(full_name="ООО «Вымышленная организация»", inn="7700000019", kpp="770001001", bank_name="АО «Придуманный банк»",
            bik="044525019", bank_account="40702810000000000019", corr_account="30101810000000000019")


class InvoiceQrBase(RefundWorld, TestCase):
    def setUp(self):
        super().setUp()
        for name, value in BANK.items():
            setattr(self.org_a, name, value)
        self.org_a.save()
        user = User.objects.create_user("manager", password="x")
        user.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))
        self.client.force_login(user)
        self.doc = self.invoice(self.cp, 1000)

    def pay_invoice(self, amount, invoice=None, **extra):
        return self.paid(amount, invoice=invoice or self.doc, **extra)

    def debt(self, invoice=None):
        invoice = Invoice.objects.get(pk=(invoice or self.doc).pk)
        return debts.invoice_debt([invoice])[invoice.pk]

    def page(self, name="print_invoice_payment_qr", invoice=None):
        """(текст печатной формы одной строкой, строка QR-кода или None)."""
        payloads = []

        def spy(payload, *args, **kwargs):
            payloads.append(payload)
            return "data:image/png;base64,QR"
        with mock.patch.object(qr, "qr_data_uri", spy):
            html = self.client.get(reverse(name, args=[(invoice or self.doc).pk]), {"fmt": "html"}).content.decode()
        self.assertEqual(len(payloads), html.count("base64,QR"))
        text = re.sub(r"<[^>]+>", " ", html.split("<body>")[1])
        return re.sub(r"[\s\xa0]+", " ", text), payloads[0] if payloads else None

    def assertQr(self, amount, invoice=None):
        text, payload = self.page(invoice=invoice)
        self.assertIsNotNone(payload, text)
        self.assertIn(f"|Sum={int(D(str(amount)) * 100)}|", payload)
        self.assertIn("Оплата по QR", text)
        return text

    def assertNoQr(self, invoice=None):
        text, payload = self.page(invoice=invoice)
        self.assertIsNone(payload)
        self.assertNotIn("QR", text)                # ни кода, ни обещания его отсканировать
        return text

    def card(self):
        html = self.client.get(reverse("invoice_edit", args=[self.doc.pk])).content.decode()
        found = re.search(r'<div id="invoice-qr"([^>]*)>(.*?)</div>', html, re.S)
        return re.sub(r"[\s\xa0]+", " ", re.sub(r"<[^>]+>", "", found.group(2))).strip(), "warning" in found.group(1)


class InvoiceQrTests(InvoiceQrBase):
    def test_unpaid_is_the_full_amount(self):
        text = self.assertQr(1000)
        self.assertIn("Всего к оплате: 1 000,00", text)
        self.assertNotIn("Осталось оплатить", text)
        self.assertEqual(self.card(), ("QR-код в счёте: 1 000,00 ₽", False))

    def test_partial_payment_is_the_remainder(self):
        self.pay_invoice(400)
        text = self.assertQr(600)
        for part in ("Итого: 1 000,00", "Сумма счёта: 1 000,00", "Оплачено: 400,00", "Осталось оплатить: 600,00",
                     "QR-код — на оставшуюся сумму: 600,00 руб.", "на сумму 1 000,00 руб.", "Одна тысяча рублей"):
            self.assertIn(part, text)
        self.assertNotIn("Всего к оплате", text)
        self.assertEqual(self.card(), ("QR-код в счёте: 600,00 ₽ — остаток", False))

    def test_several_payments_to_the_kopeck(self):
        for amount in ("333.33", "333.33", "333.33"):
            self.pay_invoice(D(amount))
        self.assertIn("Осталось оплатить: 0,01", self.assertQr("0.01"))

    def test_fully_paid(self):
        self.pay_invoice(400)
        self.pay_invoice(600)
        text = self.assertNoQr()
        self.assertIn("г. Оплачено", text)                              # отметка у заголовка
        self.assertIn("Осталось оплатить: 0,00", text)
        self.assertNotIn("Переплата", text)
        self.assertEqual(self.card(), ("В счёте не будет QR-кода: счёт оплачен полностью.", False))

    def test_overpaid(self):
        self.pay_invoice(1200)
        text = self.assertNoQr()
        for part in ("Сумма счёта: 1 000,00", "Оплачено: 1 200,00", "Переплата: 200,00", "Осталось оплатить: 0,00"):
            self.assertIn(part, text)
        self.assertEqual(self.card(), ("В счёте не будет QR-кода: счёт переплачен.", False))

    def test_free_invoice(self):
        """Старый выставленный счёт с нулевой суммой: платить нечего, предупреждать не о чем."""
        self.doc.lines.update(price=0)
        text = self.assertNoQr()
        self.assertIn("Всего к оплате: 0,00", text)
        self.assertEqual(self.debt().state, debts.FREE)
        self.assertEqual(self.card(), ("В счёте не будет QR-кода: сумма счёта — ноль.", False))

    def test_drafts_do_not_count(self):
        self.pay_invoice(400, post=False)
        text = self.assertQr(1000)
        self.assertNotIn("Оплачено", text)

    def test_unposting_returns_the_debt(self):
        paid = self.pay_invoice(1000)
        self.assertNoQr()
        self.fresh(paid).unpost()
        self.assertQr(1000)
        self.fresh(paid).post()
        self.assertNoQr()

    def test_refund_is_not_a_new_debt(self):
        """Решение владельца 23.12.2026: возврат денег сам по себе долга не создаёт. За что вернули и ждать ли новую
        оплату, в базе не записано — QR-кода нет ни на возвращённую сумму, ни на полную."""
        for amount in (300, 1000):
            paid = self.pay_invoice(1000)
            refund = self.refund(amount, (paid, amount))
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.paid_amount, D("1000.00"))        # прежний показатель не меняется
            text = self.assertNoQr()
            self.assertIn("Всего к оплате: 1 000,00", text)             # первоначальный счёт, без догадок
            self.assertNotIn("Оплачено", text)
            self.assertEqual((self.debt().state, self.debt().reasons), (debts.UNKNOWN, (debts.REFUND,)))
            self.fresh(refund).unpost()
            self.assertIn("Оплачено", self.assertNoQr())                # возврат отменили — счёт снова оплачен
            self.fresh(refund).delete()
            self.fresh(paid).unpost()

    def test_refund_together_with_the_goods_closes_the_invoice(self):
        paid = self.pay_invoice(1000)
        shipment = self.ship(self.cp, 1000, invoice=self.doc)
        back = self.customer_return(self.cp, 1000)
        QuerySet(type(back)).filter(pk=back.pk).update(shipment=shipment)
        self.refund(1000, (paid, 1000))
        text = self.assertNoQr()
        for part in ("Возвращено товара на сумму: 1 000,00", "Осталось оплатить: 0,00", "Оплата по счёту не требуется"):
            self.assertIn(part, text)
        self.assertEqual(self.card(), ("В счёте не будет QR-кода: задолженности по счёту нет.", False))

    def test_draft_refund_does_not_count(self):
        paid = self.pay_invoice(1000)
        self.refund(300, (paid, 300), post=False)
        self.assertNoQr()

    def test_refund_of_another_invoice_does_not_count(self):
        second = self.invoice(self.cp, 500)
        paid = self.pay_invoice(500, second)
        self.pay_invoice(400)
        self.refund(100, (paid, 100))
        self.assertQr(600)
        self.assertNoQr(second)

    def test_same_print_twice(self):
        self.pay_invoice(400)
        self.assertEqual(self.page(), self.page())
        self.pay_invoice(100)
        self.assertQr(500)                          # повторная печать — на новый остаток

    def test_rounding_of_lines(self):
        """0,5 × 99,97 = 49,98 в счёте: оплата 49,98 — полная."""
        self.doc.lines.update(quantity=D("0.5"), price=D("99.97"))
        self.assertQr("49.98")
        self.pay_invoice(D("49.98"))
        self.assertNoQr()

    def test_no_queries_per_invoice(self):
        invoices = [self.doc, *(self.invoice(self.cp, 100) for _ in range(3))]
        for invoice in invoices:
            self.pay_invoice(10, invoice)
        found = list(Invoice.objects.prefetch_related("lines"))
        with CaptureQueriesContext(connection) as one:
            debts.invoice_debt(found[:1])
        with self.assertNumQueries(len(one)):
            result = debts.invoice_debt(found)
        self.assertEqual({debt.state for debt in result.values()}, {debts.PARTIAL})
        self.assertEqual(debts.invoice_debt([]), {})


class UnknownDebtTests(InvoiceQrBase):
    """Сумму нельзя назвать точно: QR с предположительной суммой не печатается, сотрудник видит причину."""

    def assertUnknown(self, reason):
        text = self.assertNoQr()
        self.assertIn("Всего к оплате: 1 000,00", text)          # первоначальный счёт, без догадок об оплате
        for word in ("Оплачено", "Осталось оплатить", "Переплата"):
            self.assertNotIn(word, text)
        debt = self.debt()
        self.assertEqual((debt.state, debt.reasons, debt.left), (debts.UNKNOWN, (reason,), 0))
        note, warn = self.card()
        self.assertTrue(warn)
        self.assertEqual(note, "В счёте не будет QR-кода: требуется сверка расчётов.")
        card = self.client.get(reverse("invoice_edit", args=[self.doc.pk]))
        self.assertContains(card, f"<li>{debts.HINTS[reason]}</li>", html=True)     # причина — над документом
        self.assertNotIn(debts.HINTS[reason], text)                                 # но не в печатной форме
        self.assertNotIn("сверк", text.lower())

    def test_refund_without_its_payment(self):
        self.pay_invoice(1000)
        self.old_refund(300)
        self.assertUnknown(debts.OLD_REFUND)

    def test_outgoing_payment_without_purpose(self):
        self.pay_invoice(1000)
        self.pay_out(self.cp, 300, UNALLOCATED)
        self.assertUnknown(debts.NO_PURPOSE)

    def test_payment_of_another_customer(self):
        paid = self.paid(400, cp=self.other)
        QuerySet(Payment).filter(pk=paid.pk).update(invoice=self.doc)      # сейчас программа такую связь не даст
        self.assertUnknown(debts.FOREIGN)

    def test_payment_of_another_organization(self):
        paid = self.pay_in(self.cp, 400, CUSTOMER_PAYMENT, org=self.org_b)
        QuerySet(Payment).filter(pk=paid.pk).update(invoice=self.doc)
        self.assertUnknown(debts.FOREIGN)

    def test_refund_of_another_customer_or_organization_does_not_hide_the_debt(self):
        self.pay_invoice(400)
        self.old_refund(300, cp=self.other)
        self.pay_out(self.cp, 50, UNALLOCATED, org=self.org_b)
        self.assertQr(600)


class BankDetailsTests(InvoiceQrBase):
    def test_no_bank_details(self):
        self.org_a.bik = self.org_a.bank_account = ""
        self.org_a.save()
        self.pay_invoice(400)
        text = self.assertNoQr()
        self.assertIn("Осталось оплатить: 600,00", text)             # сведения об оплате от QR не зависят
        self.assertEqual(self.card(), (
            "В счёте не будет QR-кода: в карточке организации не заполнены: расчётный счёт, БИК.", True))

    def test_labels_cover_every_required_field(self):
        empty = type(self.org_a)(name="")
        self.assertEqual(len(qr.missing_bank_details(empty)), len(qr.REQUIRED_KEYS))
        self.assertEqual(qr.missing_bank_details(self.org_a), [])


class PlainInvoiceTests(InvoiceQrBase):
    def test_form_without_qr_is_the_original_invoice(self):
        """Счёт без QR от оплаты не зависит: это первоначальный документ."""
        before = self.page("print_invoice_payment")
        self.pay_invoice(400)
        self.assertEqual(self.page("print_invoice_payment"), before)
        self.pay_invoice(600)
        self.assertEqual(self.page("print_invoice_payment"), before)
        self.assertIn("Всего к оплате: 1 000,00", before[0])

    def test_file_name_does_not_promise_a_missing_code(self):
        def name():
            response = self.client.get(reverse("print_invoice_payment_qr", args=[self.doc.pk]), {"fmt": "html"})
            return re.search(r"<title>(.*?)</title>", response.content.decode()).group(1)
        self.assertIn("с QR-кодом", name())
        self.pay_invoice(1000)
        self.assertNotIn("QR", name())


class EmailTests(InvoiceQrBase):
    def modal(self):
        html = self.client.get(reverse("send_invoice_email_qr", args=[self.doc.pk])).content.decode()
        return re.sub(r"[\s\xa0]+", " ", html)

    def test_remainder_in_the_window(self):
        self.pay_invoice(400)
        html = self.modal()
        self.assertIn("с QR-кодом на 600,00 ₽ (остаток)", html)
        self.assertIn("Документ с QR-кодом для оплаты во вложении", html)
        self.assertNotIn("email-no-qr", html)

    def test_paid_invoice_warns_and_does_not_promise(self):
        self.pay_invoice(1000)
        html = self.modal()
        self.assertIn("В счёте не будет QR-кода: счёт оплачен полностью.", html)
        self.assertIn("PDF-файл счёта без QR-кода", html)
        self.assertNotIn("Документ с QR-кодом", html)

    def test_warning_stays_after_a_mistake_in_the_address(self):
        self.pay_invoice(1000)
        response = self.client.post(reverse("send_invoice_email_qr", args=[self.doc.pk]),
                                    {"to_email": "нет", "subject": "Счёт", "message": "Текст"})
        self.assertContains(response, "счёт оплачен полностью")
        self.assertEqual(mail.outbox, [])


@skipUnless(pyzbar, "нет библиотеки pyzbar")
class DecodedQrTests(InvoiceQrBase):
    """Что увидит приложение банка: картинка из печатной формы, прочитанная посторонней библиотекой."""

    def decoded(self):
        from PIL import Image

        html = self.client.get(reverse("print_invoice_payment_qr", args=[self.doc.pk]), {"fmt": "html"}).content.decode()
        found = re.findall(r'src="data:image/png;base64,([^"]+)"', html)
        self.assertEqual(len(found), 1)
        codes = pyzbar.decode(Image.open(BytesIO(base64.b64decode(found[0]))))
        self.assertEqual(len(codes), 1)
        return dict(part.split("=", 1) for part in codes[0].data.decode("utf-8").split("|")[1:])

    def test_remainder(self):
        self.pay_invoice(D("400.10"))
        fields = self.decoded()
        self.assertEqual(fields["Sum"], "59990")
        self.assertEqual((fields["PersonalAcc"], fields["BIC"], fields["CorrespAcc"], fields["PayeeINN"]),
                         (BANK["bank_account"], BANK["bik"], BANK["corr_account"], BANK["inn"]))
        self.assertEqual(fields["Purpose"], f"Оплата по счёту № {self.doc.number} от {self.doc.date:%d.%m.%Y}")
