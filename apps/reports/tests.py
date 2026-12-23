from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import Organization, Warehouse
from apps.finance.models import Account, Payment
from apps.finance.tests_refund_allocation import RefundWorld
from apps.partners.models import Counterparty
from apps.purchases.models import Receipt
from apps.sales.models import Invoice, Shipment

from . import services

User = get_user_model()


class SalesReportServiceTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(name="шт")
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.supplier = Counterparty.objects.create(name="Поставщик", partner_type=Counterparty.TYPE_SUPPLIER)
        self.customer = Counterparty.objects.create(name="Клиент", partner_type=Counterparty.TYPE_CUSTOMER)
        self.product = Product.objects.create(name="Товар", unit=self.unit)
        # приёмка 10×100, отгрузка 6×150 → выручка 900, себестоимость 600, прибыль 300
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.supplier)
        receipt.lines.create(product=self.product, quantity=10, price=100)
        receipt.post()
        self.shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        self.shipment.lines.create(product=self.product, quantity=6, price=150, vat_rate="none")
        self.shipment.post()

    def test_sales_summary(self):
        s = services.sales_summary()
        self.assertEqual(s["revenue"], Decimal("900.00"))
        self.assertEqual(s["cost"], Decimal("600.00"))
        self.assertEqual(s["profit"], Decimal("300.00"))
        self.assertEqual(s["count"], 1)

    def test_top_products(self):
        rows = services.top_products()
        self.assertEqual(rows[0]["product"], "Товар")              # строки включают и возвраты — ключ «product»
        self.assertEqual(rows[0]["revenue"], Decimal("900.00"))
        self.assertEqual(rows[0]["profit"], Decimal("300.00"))

    def test_top_customers(self):
        rows = services.top_customers()
        self.assertEqual(rows[0]["customer"], "Клиент")            # строки включают и возвраты — ключ «customer»
        self.assertEqual(rows[0]["revenue"], Decimal("900.00"))

    def test_draft_shipment_excluded(self):
        draft = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        draft.lines.create(product=self.product, quantity=1, price=999, vat_rate="none")
        # черновик не проведён → не учитывается
        self.assertEqual(services.sales_summary()["revenue"], Decimal("900.00"))

    def test_sales_by_month_length(self):
        rows = services.sales_by_month(6)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[-1]["value"], Decimal("900.00"))  # текущий месяц


class CashflowReportServiceTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.account = Account.objects.create(organization=self.org, name="Р/с", is_default=True)
        self.cp = Counterparty.objects.create(name="Контрагент", partner_type=Counterparty.TYPE_BOTH)
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=self.account,
                               counterparty=self.cp, amount=1000, status="posted")
        Payment.objects.create(kind=Payment.KIND_OUT, organization=self.org, account=self.account,
                               counterparty=self.cp, amount=300, status="posted")
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=self.account,
                               counterparty=self.cp, amount=500, status="draft")  # черновик не учитывается

    def test_cashflow_summary(self):
        s = services.cashflow_summary()
        self.assertEqual(s["income"], Decimal("1000.00"))
        self.assertEqual(s["outcome"], Decimal("300.00"))
        self.assertEqual(s["net"], Decimal("700.00"))

    def test_cashflow_by_account(self):
        rows = services.cashflow_by_account()
        self.assertEqual(rows[0]["account__name"], "Р/с")
        self.assertEqual(rows[0]["income"], Decimal("1000.00"))


class OverdueTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(name="шт")
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.customer = Counterparty.objects.create(name="Клиент", partner_type=Counterparty.TYPE_CUSTOMER)
        self.product = Product.objects.create(name="Товар", unit=self.unit)

    def _invoice(self, due_offset_days, paid=0):
        inv = Invoice.objects.create(
            organization=self.org, warehouse=self.wh, customer=self.customer,
            status=Invoice.STATUS_ISSUED, paid_amount=Decimal(paid),
            due_date=timezone.localdate() + timedelta(days=due_offset_days),
        )
        inv.lines.create(product=self.product, quantity=1, price=1000, vat_rate="none")
        return inv

    def test_overdue_detected(self):
        overdue = self._invoice(-5)          # срок прошёл, не оплачен
        self._invoice(-5, paid=1000)         # просрочен, но оплачен → не в списке
        self._invoice(5)                     # срок в будущем → не в списке
        result = list(services.overdue_invoices())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].pk, overdue.pk)
        self.assertEqual(result[0].calc_total, Decimal("1000.00"))

    def _lines(self, *lines, paid=0):
        inv = self._invoice(-5, paid)
        inv.lines.all().delete()
        for quantity, price, discount in lines:
            inv.lines.create(product=self.product, quantity=Decimal(quantity), price=Decimal(price),
                             discount=Decimal(discount), vat_rate="none")
        return Invoice.objects.get(pk=inv.pk)

    def assertOverdue(self, invoice, expected):
        found = {inv.pk: inv.calc_total for inv in services.overdue_invoices()}
        self.assertEqual(invoice.pk in found, expected)
        if expected:
            self.assertEqual(found[invoice.pk], invoice.total)      # та же сумма, что в самом счёте

    def test_total_is_rounded_like_the_invoice(self):
        """Аудит P2-2: 0,5 × 99,97 = 49,985 — в счёте 49,98. Оплачен 49,98 — не просрочен."""
        paid = self._lines(("0.5", "99.97", 0), paid="49.98")
        self.assertEqual(paid.total, Decimal("49.98"))
        self.assertOverdue(paid, False)
        self.assertOverdue(self._lines(("0.5", "99.97", 0), paid="49.97"), True)

    def test_many_fractional_lines_and_discounts(self):
        lines = [("0.333", "100.01", 0)] * 7 + [("1.5", "33.33", "7.5"), ("3", "0.07", "33.333")]
        total = self._lines(*lines).total
        self.assertOverdue(self._lines(*lines, paid=total), False)
        self.assertOverdue(self._lines(*lines, paid=total - Decimal("0.01")), True)
        self.assertOverdue(self._lines(*lines, paid=total + 5), False)                    # переплата

    def test_rounded_total_may_be_bigger_than_the_exact_one(self):
        """Три строки по 1,006 — в счёте 3,03, точная сумма 3,018: долг в копейку виден."""
        lines = [("0.503", "2", 0)] * 3
        self.assertEqual(self._lines(*lines).total, Decimal("3.03"))
        self.assertOverdue(self._lines(*lines, paid="3.02"), True)
        self.assertOverdue(self._lines(*lines, paid="3.03"), False)

    def test_free_and_draft_invoices_are_not_overdue(self):
        self.assertOverdue(self._lines(("1", "0", 0)), False)
        draft = self._lines(("1", "100", 0))
        Invoice.objects.filter(pk=draft.pk).update(status=Invoice.STATUS_DRAFT)
        self.assertOverdue(draft, False)

    def test_limit_takes_the_oldest(self):
        days = [-3, -9, -1, -5]
        found = {day: self._invoice(day).pk for day in days}
        paid = self._invoice(-20, paid=1000)
        with mock.patch.object(services, "OVERDUE_CHUNK", 1):
            self.assertEqual([inv.pk for inv in services.overdue_invoices(limit=2)], [found[-9], found[-5]])
            self.assertEqual([inv.pk for inv in services.overdue_invoices()], [found[day] for day in sorted(days)])
        self.assertNotIn(paid.pk, [inv.pk for inv in services.overdue_invoices()])

    def test_one_page_of_invoices_is_not_a_query_each(self):
        self._invoice(-1)
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(len(services.overdue_invoices()), 1)
        for day in range(2, 7):
            self._invoice(-day)
            self._invoice(-day, paid=1000)
        with self.assertNumQueries(len(one)):
            self.assertEqual(len(services.overdue_invoices()), 6)

    def test_paid_invoices_cost_nothing_more(self):
        """Оплаченные счета без возвратов отсеиваются до подробного расчёта."""
        for day in range(1, 6):
            self._invoice(-day, paid=1000)
        with self.assertNumQueries(3):
            self.assertEqual(services.past_due(), ([], []))


class OverdueRefundTests(RefundWorld, TestCase):
    def test_refund_does_not_make_a_paid_invoice_overdue(self):
        """Возврат денег обычно идёт вместе с возвратом товара — требовать оплату снова не за что."""
        invoice = self.invoice(self.cp, 1000)
        QuerySet(Invoice).filter(pk=invoice.pk).update(due_date=timezone.localdate() - timedelta(days=5))
        self.assertEqual([inv.pk for inv in services.overdue_invoices()], [invoice.pk])
        paid = self.paid(1000, invoice=invoice)
        self.assertEqual(services.overdue_invoices(), [])
        self.refund(300, (paid, 300))
        late, unclear = services.past_due()
        self.assertEqual((late, [inv.pk for inv in unclear]), ([], [invoice.pk]))       # ждать ли оплату, неизвестно


class ReportViewsTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.user = User.objects.create_user("m", password="pass12345")
        self.user.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))
        self.client.login(username="m", password="pass12345")

    def test_sales_report_page(self):
        resp = self.client.get(reverse("report_sales"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Продажи и прибыль")

    def test_cashflow_report_page(self):
        resp = self.client.get(reverse("report_cashflow"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Движение денежных средств")

    def test_dashboard_page(self):
        resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Показатели")
