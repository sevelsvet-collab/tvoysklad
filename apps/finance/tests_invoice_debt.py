"""Остаток по счёту после платежей, возвратов денег и возвратов товара — один во всех местах (apps/finance/debt.py).

Каждый сценарий сравнивается везде, где виден остаток: расчёт, QR-код печатной формы, кнопки «Входящий платёж» и
«Приходный ордер», список счетов, карточка счёта, карточка заказа, просроченные счета. Документы создаются и
проводятся настоящими методами программы, данные вымышленные.
"""
import re
from datetime import timedelta
from decimal import Decimal
from itertools import product
from unittest import mock

from django.contrib.auth.models import Group
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core import roles
from apps.core.constants import DOC_POSTED
from apps.core.models import User
from apps.documents import qr
from apps.documents.tests_counterparty_picker import form_data
from apps.orders.models import Order, OrderInvoice
from apps.reports import services as reports
from apps.sales.models import CustomerReturn, Invoice

from . import debt as debts
from . import refunds
from .models import Account, Payment
from .testing import key_from_money, press_payment, send_key
from .tests_refund_allocation import RefundWorld
from .tests_settlements import NO_SIDE, PURCHASES, SALES, THEY_OWE, UNALLOCATED, WE_OWE

D = Decimal
BANK = dict(full_name="ООО «Вымышленная организация»", inn="7700000019", kpp="770001001", bank_name="АО «Придуманный банк»",
            bik="044525019", bank_account="40702810000000000019", corr_account="30101810000000000019")


def make_user(name, role):
    user = User.objects.create_user(name, password="x")
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


def plain(html):
    return re.sub(r"[\s\xa0]+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


class DebtWorld(RefundWorld):
    """Счёт на 1000 ₽ с прошедшим сроком оплаты, связанный с заказом."""

    TOTAL = 1000

    def setUp(self):
        super().setUp()
        for org in (self.org_a, self.org_b):
            for name, value in BANK.items():
                setattr(org, name, value)
            org.save()
        self.manager = make_user("debt-manager", roles.ROLE_MANAGER)
        self.client.force_login(self.manager)
        self.doc = self.overdue_invoice(self.TOTAL)
        self.order = self.make_order(self.doc)

    def overdue_invoice(self, amount, cp=None, org=None):
        invoice = self.invoice(cp or self.cp, amount, org=org)
        invoice.due_date = timezone.localdate() - timedelta(days=30)
        invoice.save()
        return invoice

    def make_order(self, invoice):
        order = Order.objects.create(number=f"З-{invoice.pk}", author=self.manager, responsible=self.manager,
                                     organization=invoice.organization, customer=invoice.customer, title="Вымышленный заказ")
        OrderInvoice.objects.create(order=order, invoice=invoice, added_by=self.manager)
        return order

    def cancel_order(self):
        Order.objects.filter(pk=self.order.pk).update(status=Order.CANCELLED, cancelled_at=timezone.now())

    def pay(self, *args, **extra):
        """Два смысла: self.pay(сумма) — оплата счёта; остальное — как в общих данных."""
        if len(args) == 1:
            return self.paid(args[0], invoice=extra.pop("invoice", self.doc), **extra)
        return super().pay(*args, **extra)

    def ship_invoice(self, amount=None, invoice=None):
        invoice = invoice or self.doc
        return self.ship(invoice.customer, amount or self.TOTAL, invoice=invoice, org=invoice.organization)

    def goods_back(self, shipment, amount, post=True):
        """Возврат товара по отгрузке: часть единственной строки на сумму amount."""
        line = shipment.lines.get()
        doc = CustomerReturn.objects.create(organization=shipment.organization, warehouse=self.wh,
                                            customer=shipment.customer, shipment=shipment)
        doc.lines.create(product=line.product, quantity=D(str(amount)) / line.price, price=line.price, vat_rate="none")
        if post:
            doc.post()
        return doc

    # ---------- где виден остаток

    def fresh_invoice(self, invoice=None):
        return Invoice.objects.get(pk=(invoice or self.doc).pk)

    def debt(self, invoice=None):
        invoice = self.fresh_invoice(invoice)
        return debts.invoice_debt([invoice])[invoice.pk]

    def qr_amount(self, invoice):
        """Сумма QR-кода печатной формы и её текст; None — кода нет."""
        payloads = []

        def spy(payload, *args, **kwargs):
            payloads.append(payload)
            return "data:image/png;base64,QR"
        with mock.patch.object(qr, "qr_data_uri", spy):
            html = self.client.get(reverse("print_invoice_payment_qr", args=[invoice.pk]), {"fmt": "html"}).content.decode()
        self.printed = plain(html.split("<body>")[1])
        if not payloads:
            return None
        return D(re.search(r"\|Sum=(\d+)\|", payloads[0]).group(1)) / 100

    def button_amount(self, invoice, account_kind=Account.KIND_BANK):
        """Какую сумму подставляет кнопка; None — платёж не создан. Созданный черновик откатывается."""
        with transaction.atomic():
            known = set(Payment.objects.values_list("pk", flat=True))
            response = press_payment(self.client, invoice, account_kind)
            self.button_texts = [str(m) for m in response.wsgi_request._messages._queued_messages]
            made = Payment.objects.exclude(pk__in=known)
            amount = made.get().amount if made else None
            transaction.set_rollback(True)
        return amount

    def card(self, invoice):
        """Карточка счёта: состояние, остаток, кнопки платежа, пояснение для сотрудника."""
        page = self.client.get(reverse("invoice_edit", args=[invoice.pk])).content.decode()
        self.card_text = plain(page)
        left = plain(re.search(r'<b id="invoice-left">(.*?)</b>', page)[1])
        off = [" disabled" in tag for tag in re.findall(r'<button[^>]*name="payment_key"[^>]*>', page)]
        self.assertEqual(len(off), 2)
        self.assertEqual(off[0], off[1])
        self.hints = re.findall(r"<li>(.*?)</li>", page.split('id="invoice-review"')[1].split("</ul>")[0]) \
            if 'id="invoice-review"' in page else []
        return {"состояние": plain(re.search(r'id="invoice-state"[^>]*>(.*?)</span>', page)[1]), "осталось": left,
                "платёж доступен": not off[0]}

    def order_row(self, invoice):
        """Строка счёта в карточке заказа; None — счёт с заказом не связан."""
        link = OrderInvoice.objects.filter(invoice=invoice).first()
        if link is None:
            return None
        page = self.client.get(reverse("order_detail", args=[link.order_id])).content.decode()
        row = page.split('id="order-invoices"')[1].split("</ul>")[0]
        return plain(row).split("·")[-1].removesuffix("Отвязать").strip()       # соседняя кнопка

    def seen(self, invoice=None):
        """{место: остаток}. None — сумма не предложена."""
        invoice = invoice or self.doc
        self.row = next(row for row in self.client.get(reverse("invoice_list")).context["invoices"]
                        if row.pk == invoice.pk)
        late, unclear = ({item.pk: item for item in found} for found in reports.past_due())
        main = self.client.get(reverse("dashboard")).context
        self.assertEqual(([item.pk for item in main["overdue"]], [item.pk for item in main["overdue_unclear"]]),
                         (list(late), list(unclear)))
        self.unclear = invoice.pk in unclear
        return {
            "QR": self.qr_amount(invoice),
            "входящий платёж": self.button_amount(invoice),
            "приходный ордер": self.button_amount(invoice, Account.KIND_CASH),
            "список": self.row.row_unpaid or None,
            "просрочен": late[invoice.pk].row_debt.left if invoice.pk in late else None,
        }

    def assertLeft(self, amount, invoice=None):
        """Подтверждённая задолженность amount: одинаковая сумма везде, счёт с прошедшим сроком — просрочен."""
        invoice, value = invoice or self.doc, D(str(amount))
        self.assertEqual(self.seen(invoice), dict.fromkeys(
            ("QR", "входящий платёж", "приходный ордер", "список", "просрочен"), value))
        written = f"{value:,.2f}".replace(",", " ").replace(".", ",")
        self.assertRegex(self.printed, f"(Осталось оплатить|Всего к оплате): {written}")
        debt = self.debt(invoice)
        self.assertEqual(self.card(invoice), {"состояние": debt.title, "осталось": f"{written} ₽", "платёж доступен": True})
        self.assertEqual((self.hints, self.unclear), ([], False))
        self.assertIn(self.order_row(invoice), (None, f"к оплате {written} ₽"))

    def assertNoSum(self, state, invoice):
        """Ни QR-кода, ни суммы в платёж, ни просрочки."""
        self.assertEqual(self.seen(invoice), dict.fromkeys(
            ("QR", "входящий платёж", "приходный ордер", "список", "просрочен")))
        self.assertEqual(self.debt(invoice).state, state, self.debt(invoice))
        self.assertEqual((self.row.payment_status, self.row.row_debt.title), (state, debts.TITLES[state]))

    def assertClosed(self, state, invoice=None):
        """Задолженности нет."""
        invoice = invoice or self.doc
        self.assertNoSum(state, invoice)
        self.assertIn("Осталось оплатить: 0,00", self.printed)
        self.assertEqual("Оплата по счёту не требуется" in self.printed, state == debts.CLOSED)
        self.assertEqual(self.card(invoice), {"состояние": debts.TITLES[state], "осталось": "0,00 ₽", "платёж доступен": False})
        self.assertIn("неоплаченного остатка нет", self.button_texts[0])
        self.assertEqual((self.hints, self.unclear), ([], False))
        self.assertIn(self.order_row(invoice), (None, debts.TITLES[state].lower()))

    def assertReview(self, *reasons, invoice=None):
        """«Требуется сверка»: сотрудник видит причины, покупатель — первоначальный счёт без догадок."""
        invoice = invoice or self.doc
        self.assertNoSum(debts.UNKNOWN, invoice)
        debt = self.debt(invoice)
        self.assertLessEqual(set(reasons), set(debt.reasons))
        self.assertIn(f"Всего к оплате: {invoice.total:,.2f}".replace(",", " ").replace(".", ","), self.printed)
        for word in ("Оплачено", "Осталось", "Переплата", "сверк", "QR", *debt.hints):
            self.assertNotIn(word.lower(), self.printed.lower())
        self.assertEqual(self.card(invoice), {"состояние": "Требуется сверка", "осталось": "не определено",
                                              "платёж доступен": False})
        self.assertEqual(self.hints, debt.hints)
        self.assertEqual(len(debt.hints), len(debt.reasons))
        self.assertTrue(self.unclear)
        self.assertIn("требуется сверка", self.button_texts[0])
        self.assertIn(self.order_row(invoice), (None, "Требуется сверка"))


class PaidScenarios(DebtWorld, TestCase):
    """Оплата без возвратов."""

    def test_not_paid(self):
        self.assertLeft(1000)

    def test_partly_paid(self):
        self.pay(400)
        self.assertLeft(600)

    def test_several_payments(self):
        for amount in ("333.33", "333.33", "333.33"):
            self.pay(D(amount))
        self.assertLeft("0.01")

    def test_fully_paid(self):
        self.pay(400)
        self.pay(600)
        self.assertClosed(debts.PAID)

    def test_overpaid(self):
        self.pay(1200)
        self.assertClosed(debts.OVERPAID)

    def test_unposted_payment_returns_the_debt(self):
        paid = self.pay(1000)
        self.assertClosed(debts.PAID)
        self.fresh(paid).unpost()
        self.assertLeft(1000)

    def test_draft_payment_does_not_count(self):
        self.pay(400, post=False)
        self.assertLeft(1000)


class MoneyRefundScenarios(DebtWorld, TestCase):
    """Возврат денег сам по себе новой задолженности не создаёт."""

    def test_overpayment_returned(self):
        paid = self.pay(1200)
        self.refund(200, (paid, 200))
        self.assertClosed(debts.PAID)

    def test_part_of_the_overpayment_returned(self):
        paid = self.pay(1200)
        self.refund(50, (paid, 50))
        self.assertClosed(debts.OVERPAID)

    def test_part_of_the_money_returned(self):
        paid = self.pay(1000)
        self.refund(300, (paid, 300))
        self.assertReview(debts.REFUND)

    def test_all_money_returned(self):
        paid = self.pay(1000)
        self.refund(1000, (paid, 1000))
        self.assertReview(debts.REFUND)

    def test_prepayment_returned(self):
        paid = self.pay(400)
        self.refund(400, (paid, 400))
        self.assertReview(debts.REFUND)

    def test_more_than_the_overpayment_returned(self):
        paid = self.pay(1200)
        self.refund(500, (paid, 500))
        self.assertReview(debts.REFUND)

    def test_paid_again_after_a_refund(self):
        """Повторная оплата пришла — счёт оплачен, неясности больше нет."""
        paid = self.pay(1000)
        self.refund(1000, (paid, 1000))
        self.pay(1000)
        self.assertClosed(debts.PAID)

    def test_unposted_refund(self):
        paid = self.pay(400)
        refund = self.refund(100, (paid, 100))
        self.assertReview(debts.REFUND)
        self.fresh(refund).unpost()
        self.assertLeft(600)
        self.fresh(refund).post()
        self.assertReview(debts.REFUND)

    def test_draft_refund_does_not_count(self):
        paid = self.pay(400)
        self.refund(100, (paid, 100), post=False)
        self.assertLeft(600)

    def test_several_payments_and_refunds(self):
        first, second = self.pay(700), self.pay(700)
        self.refund(100, (first, 100))
        self.refund(300, (first, 100), (second, 200))
        self.assertClosed(debts.PAID)                           # осталось ровно 1000

    def test_refund_by_another_invoice(self):
        second = self.overdue_invoice(500)
        paid = self.pay(500, invoice=second)
        self.pay(400)
        self.refund(100, (paid, 100))
        self.assertLeft(600)
        self.assertReview(debts.REFUND, invoice=second)


class GoodsReturnScenarios(DebtWorld, TestCase):
    """Возврат товара по отгрузкам счёта уменьшает обязательство покупателя."""

    def test_part_returned_with_money(self):
        paid, shipment = self.pay(1000), self.ship_invoice()
        self.goods_back(shipment, 300)
        self.refund(300, (paid, 300))
        self.assertClosed(debts.CLOSED)

    def test_everything_returned_with_money(self):
        paid, shipment = self.pay(1000), self.ship_invoice()
        self.goods_back(shipment, 1000)
        self.refund(1000, (paid, 1000))
        self.assertClosed(debts.CLOSED)

    def test_money_is_returned_in_parts(self):
        paid, shipment = self.pay(1000), self.ship_invoice()
        self.goods_back(shipment, 500)
        for amount in (200, 300):
            self.refund(amount, (paid, amount))
            self.assertClosed(debts.OVERPAID if amount == 200 else debts.CLOSED)

    def test_more_money_than_goods(self):
        paid, shipment = self.pay(1000), self.ship_invoice()
        self.goods_back(shipment, 300)
        self.refund(400, (paid, 400))
        self.assertReview(debts.REFUND)

    def test_goods_without_money(self):
        """Отгрузили на 1000, вернули на 300, не платили — должны 700, а не 1000."""
        shipment = self.ship_invoice()
        self.goods_back(shipment, 300)
        self.assertLeft(700)
        self.pay(200)
        self.assertLeft(500)
        self.pay(500)
        self.assertClosed(debts.CLOSED)

    def test_unpaid_goods_all_returned(self):
        self.goods_back(self.ship_invoice(), 1000)
        self.assertClosed(debts.CLOSED)

    def test_paid_goods_returned_and_money_is_still_ours(self):
        self.pay(1000)
        self.goods_back(self.ship_invoice(), 300)
        self.assertClosed(debts.OVERPAID)

    def test_replacement_is_shipped_by_the_same_invoice(self):
        """Вернули на 300 и получили замену на 300: обязательство снова 1000."""
        self.goods_back(self.ship_invoice(), 300)
        self.ship_invoice(300)
        self.assertLeft(1000)

    def test_draft_goods_return_does_not_count(self):
        self.goods_back(self.ship_invoice(), 300, post=False)
        self.assertLeft(1000)

    def test_unposted_goods_return(self):
        back = self.goods_back(self.ship_invoice(), 300)
        self.assertLeft(700)
        CustomerReturn.objects.get(pk=back.pk).unpost()
        self.assertLeft(1000)

    def test_goods_of_another_shipment_do_not_count(self):
        other = self.ship(self.cp, 1000)                     # отгрузка без счёта
        self.goods_back(other, 300)
        self.ship_invoice()
        self.assertLeft(1000)


class CancelledDealScenarios(DebtWorld, TestCase):
    """Отмена сделки известна только у счёта, связанного с заказом."""

    def test_nothing_was_paid(self):
        self.cancel_order()
        self.assertClosed(debts.CLOSED)

    def test_prepayment_returned(self):
        paid = self.pay(1000)
        self.refund(1000, (paid, 1000))
        self.cancel_order()
        self.assertClosed(debts.CLOSED)

    def test_money_is_not_returned_yet(self):
        self.pay(400)
        self.cancel_order()
        self.assertReview(debts.CANCELLED)

    def test_goods_are_still_at_the_buyer(self):
        self.ship_invoice()
        self.cancel_order()
        self.assertReview(debts.CANCELLED)

    def test_resumed_order(self):
        self.cancel_order()
        Order.objects.filter(pk=self.order.pk).update(status=Order.AGREEMENT, cancelled_at=None)
        self.assertLeft(1000)


class UncertainScenarios(DebtWorld, TestCase):
    """Связи со счётом нет — сумму не угадываем."""

    def test_old_refund_without_source(self):
        self.pay(400)
        self.old_refund(300)
        self.assertReview(debts.OLD_REFUND)

    def test_old_refund_does_not_touch_an_invoice_without_money(self):
        """По счёту ничего не поступало — вернуть его деньги нельзя, сумма известна."""
        self.old_refund(300)
        self.pay_out(self.cp, 50, UNALLOCATED)
        self.assertLeft(1000)

    def test_outgoing_payment_without_purpose(self):
        self.pay(400)
        self.pay_out(self.cp, 300, UNALLOCATED)
        self.assertReview(debts.NO_PURPOSE)

    def test_goods_return_without_shipment(self):
        self.ship_invoice()
        self.customer_return(self.cp, 300)
        self.assertReview(debts.LOOSE_RETURN)

    def test_goods_return_without_shipment_does_not_touch_an_unshipped_invoice(self):
        self.customer_return(self.cp, 300)
        self.assertLeft(1000)

    def test_part_returned_before_everything_is_shipped(self):
        """Счёт отгружен на 600, вернули на 100: будет ли замена, неизвестно — должны 900 или 1000."""
        self.goods_back(self.ship_invoice(600), 100)
        self.assertReview(debts.PART_SHIPPED)

    def test_draft_shipment_is_not_shipped_goods(self):
        """Вторая половина ещё в черновике: счёт отгружен не полностью."""
        self.goods_back(self.ship_invoice(500), 100)
        self.ship_invoice(500).unpost()
        self.assertReview(debts.PART_SHIPPED)

    def test_correction_in_favour_of_the_buyer(self):
        """Корректировка «мы должны» могла закрыть этот счёт, но со счётом она не связана."""
        for side in (SALES, NO_SIDE):
            with self.subTest(side=side):
                correction = self.correct(self.cp, WE_OWE, 100, side)
                self.assertReview(debts.CORRECTION)
                correction.unpost()
                self.assertLeft(1000)

    def test_other_corrections_do_not_matter(self):
        self.correct(self.cp, THEY_OWE, 100, SALES)
        self.correct(self.cp, THEY_OWE, 100, NO_SIDE)
        self.correct(self.cp, WE_OWE, 100, PURCHASES)
        self.correct(self.other, WE_OWE, 100, SALES)
        self.correct(self.cp, WE_OWE, 100, SALES, org=self.org_b)
        self.assertLeft(1000)

    def test_paid_invoice_is_not_doubted_because_of_a_correction(self):
        self.pay(1000)
        self.correct(self.cp, WE_OWE, 100, SALES)
        self.customer_return(self.cp, 300)
        self.assertClosed(debts.PAID)

    def test_payment_of_another_customer(self):
        paid = self.paid(400, cp=self.other)
        QuerySet(Payment).filter(pk=paid.pk).update(invoice=self.doc)       # сейчас программа такую связь не даст
        self.assertReview(debts.FOREIGN)


class SeparationTests(DebtWorld, TestCase):
    def test_organizations_and_customers_are_separate(self):
        """Возвраты, корректировки и товар другой организации или покупателя счёт не меняют."""
        same_customer = self.overdue_invoice(1000, org=self.org_b)
        same_org = self.overdue_invoice(1000, cp=self.other)
        paid = self.pay(1000)
        self.goods_back(self.ship_invoice(), 300)
        self.refund(400, (paid, 400))
        self.old_refund(100)
        self.customer_return(self.cp, 50)
        for invoice in (same_customer, same_org):
            self.pay(400, invoice=invoice, cp=invoice.customer, org=invoice.organization)
            self.assertLeft(600, invoice)
        self.assertReview(debts.OLD_REFUND)

    def test_facts_are_not_mixed_in_a_common_calculation(self):
        """Список считает все счета сразу: корректировка и товар одного — не довод для другого."""
        other_org, other_customer = self.overdue_invoice(1000, org=self.org_b), self.overdue_invoice(1000, cp=self.other)
        for invoice in (self.doc, other_org, other_customer):
            self.ship_invoice(invoice=invoice)
        self.correct(self.cp, WE_OWE, 100, SALES, org=self.org_b)
        self.customer_return(self.other, 100)
        found = debts.invoice_debt(Invoice.objects.all())
        self.assertEqual({pk: debt.reasons for pk, debt in found.items()}, {
            self.doc.pk: (), other_org.pk: (debts.CORRECTION,), other_customer.pk: (debts.LOOSE_RETURN,)})


class ReviewTests(DebtWorld, TestCase):
    """«Требуется сверка»: что можно сделать и кто что видит."""

    def setUp(self):
        super().setUp()
        self.first = self.pay(1000)
        self.refund(300, (self.first, 300))

    def manual_url(self):
        page = self.client.get(reverse("invoice_edit", args=[self.doc.pk])).content.decode()
        return re.search(r'<a class="alert-link" href="([^"]+)">создайте входящий платёж вручную', page)[1].replace("&amp;", "&")

    def test_payment_by_hand_is_possible_and_the_sum_is_not_suggested(self):
        page = self.client.get(self.manual_url())
        form = page.context["form"]
        self.assertEqual({name: form.initial.get(name) for name in ("invoice", "counterparty", "organization", "amount")},
                         {"invoice": self.doc, "counterparty": self.cp, "organization": self.org_a, "amount": None})
        self.assertContains(page, "Сумма не подставлена")
        self.assertIn(reverse("invoice_edit", args=[self.doc.pk]), page.context["close_url"])
        data = {name: getattr(value, "pk", value) for name, value in form.initial.items() if value not in (None, "")}
        response = self.client.post(self.manual_url(), data | {"amount": "300", "action": "save_post",
                                                               "date": timezone.localdate().isoformat()})
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors)
        made = Payment.objects.latest("pk")
        self.assertEqual((made.invoice, made.amount, made.is_posted), (self.doc, D("300.00"), True))
        self.assertClosed(debts.PAID)               # покупатель заплатил снова — неясности нет

    def test_address_with_a_wrong_invoice_opens_an_ordinary_form(self):
        draft = self.invoice(self.cp, 100)
        QuerySet(Invoice).filter(pk=draft.pk).update(status=Invoice.STATUS_DRAFT)
        for value in ("", "x", "0", "999999", str(draft.pk)):
            page = self.client.get(reverse("payment_create_in"), {"invoice": value})
            self.assertEqual((page.status_code, page.context["source_invoice"]), (200, None), value)
        self.assertIsNone(self.client.get(reverse("payment_create_out"), {"invoice": self.doc.pk}).context["source_invoice"])

    def test_roles(self):
        """Бухгалтер: отказ виден в платежах — карточка счёта ему закрыта. Кладовщик: ни платежа, ни причин."""
        self.client.force_login(make_user("debt-accountant", roles.ROLE_ACCOUNTANT))
        response = press_payment(self.client, self.doc)
        key = key_from_money(self.client, self.doc)
        self.assertRedirects(response, reverse("payment_list"), fetch_redirect_response=False)
        self.assertContains(self.client.get(response["Location"]), "требуется сверка")
        self.assertEqual(self.client.get(reverse("invoice_edit", args=[self.doc.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("payment_create_in"), {"invoice": self.doc.pk}).status_code, 200)
        self.client.force_login(make_user("debt-keeper", roles.ROLE_STOREKEEPER))
        for url in (reverse("invoice_edit", args=[self.doc.pk]), reverse("invoice_list"), reverse("payment_list"),
                    reverse("payment_create_in") + f"?invoice={self.doc.pk}"):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 403, url)
            self.assertNotIn(self.doc.number, page.content.decode())
        self.assertEqual(send_key(self.client, self.doc, key).status_code, 403)
        self.assertEqual(Payment.objects.filter(kind=Payment.KIND_IN).count(), 1)

    def test_list_marks_the_invoice(self):
        page = self.client.get(reverse("invoice_list"))
        self.assertContains(page, ">Требуется сверка</span>")
        self.assertContains(page, "возвращено 300,00")
        self.assertContains(page, "не определено")
        self.assertContains(self.client.get(reverse("dashboard")), 'id="overdue-unclear"')

    def test_number_of_queries_does_not_depend_on_the_number_of_invoices(self):
        self.ship_invoice()                             # строки отгрузок читаются, только если отгрузки есть
        self.client.get(reverse("invoice_list"))        # первое открытие один раз запоминает вкладку раздела
        with CaptureQueriesContext(connection) as one:
            self.client.get(reverse("invoice_list"))
        for index in range(6):
            invoice = self.overdue_invoice(100 + index)
            self.pay(50, invoice=invoice)
            self.ship_invoice(100 + index, invoice=invoice)
        with CaptureQueriesContext(connection) as many:
            self.client.get(reverse("invoice_list"))
        self.assertEqual(len(many), len(one))

    def test_rejected_form_shows_the_stored_state(self):
        """Форма с ошибкой и другим покупателем: состояние расчётов и QR-код — по записанному счёту."""
        invoice = self.overdue_invoice(1000)
        self.pay(400, invoice=invoice)
        url = reverse("invoice_edit", args=[invoice.pk])
        data = form_data(self.client.get(url).content.decode())
        for changes in ({"date": "не дата"}, {"date": "не дата", "customer": self.other.pk}):
            page = self.client.post(url, data | changes)
            self.assertEqual((page.status_code, page.context["debt"].state, page.context["debt"].left, page.context["qr"]["left"]),
                             (200, debts.PARTIAL, D(600), D(600)))
        self.assertEqual(self.fresh_invoice(invoice).customer, self.cp)

    def test_nothing_is_written(self):
        """Расчёт и показ состояния ничего не меняют: ни счёт, ни платежи."""
        before = [list(model.objects.order_by("pk").values()) for model in (Invoice, Payment)]
        self.seen()
        self.card(self.doc)
        self.assertEqual([list(model.objects.order_by("pk").values()) for model in (Invoice, Payment)], before)


class RuleTests(DebtWorld, TestCase):
    """Свойства правила, которые не зависят от сценария."""

    def money(self, received, refunded=0, unresolved=0, unclassified=0):
        return refunds.Money(D(received), D(refunded), D(unresolved), D(unclassified))

    def test_never_negative_and_never_more_than_the_invoice(self):
        """Перебор: остаток не отрицательный, не больше суммы счёта и указан только при подтверждённом долге."""
        for received, refunded, shipped, returned in product((0, 400, 1000, 1500), (0, 300, 1000), (0, 600, 1000, 1300),
                                                             (0, 300, 1000)):
            if refunded > received or returned > shipped:
                continue
            for flags in product((False, True), repeat=3):
                facts = debts.Facts(shipped=D(shipped), returned=D(returned), loose_return=flags[0], correction=flags[1],
                                    cancelled=flags[2])
                debt = debts.assess(D(1000), self.money(received, refunded), facts)
                with self.subTest(received=received, refunded=refunded, shipped=shipped, returned=returned, flags=flags):
                    self.assertTrue(0 <= debt.left <= 1000)
                    self.assertEqual(debt.left > 0, debt.owed)
                    self.assertEqual(bool(debt.reasons), debt.unknown)
                    self.assertFalse(debt.owed and (refunded or any(flags[1:]) or flags[0] and shipped))
                    if debt.state not in (debts.UNKNOWN, debts.FREE):       # двойного учёта нет: всё сходится
                        self.assertEqual(debt.total - debt.credited - (0 if debt.returned else debt.total - debt.due)
                                         - debt.paid, debt.left - debt.over)

    def test_buyer_never_owes_more_than_the_invoice(self):
        """Отгружено больше счёта: после возврата части у покупателя осталось дороже суммы счёта."""
        debt = debts.assess(D(1000), self.money(0), debts.Facts(shipped=D(1500), returned=D(200)))
        self.assertEqual((debt.state, debt.due, debt.left), (debts.NOT_PAID, 1000, 1000))

    def test_more_refunded_than_received_is_named(self):
        """Повреждённые данные называются своим именем, а не обычным возвратом."""
        for total in (1000, 100):
            debt = debts.assess(D(total), self.money(300, 400))
            self.assertEqual((debt.state, debt.reasons), (debts.UNKNOWN, (debts.OVER_REFUND,)))

    def test_every_reason_has_a_hint(self):
        reasons = {value for name, value in vars(debts).items()
                   if name.isupper() and isinstance(value, str) and value != DOC_POSTED} - set(debts.TITLES)
        self.assertEqual(reasons, set(debts.HINTS))
