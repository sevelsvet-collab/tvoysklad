"""Удаление и возврат счёта одновременно с появлением платежа или отгрузки — только PostgreSQL.

Каждая пара операций проверяется в обоих порядках: первая останавливается, уже держа строку счёта, вторая
доказанно ждёт (apps/core/concurrency_testing.py). Итог — один из двух: либо счёт удалён и документа нет,
либо счёт и документ на месте и связаны.
"""
from unittest import skipUnless

from django.db import connection
from django.db.models import ProtectedError
from django.test import Client, TransactionTestCase
from django.urls import reverse

from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import User
from apps.finance import payment_keys, services
from apps.finance.models import Account, Payment
from apps.finance.services import PaymentError
from apps.inventory.services import StockError
from apps.reports.accounting.testing import Data

from . import invoice_links
from .models import Invoice, InvoiceLine, Shipment

INVOICE_LOCK = (invoice_links, "lock")
PAYMENT_LOCK = (services, "lock_invoices")


@skipUnless(connection.vendor == "postgresql", "блокировки строк проверяются только на PostgreSQL")
class InvoiceLinksRaces(ConcurrencyMixin, TransactionTestCase):
    def setUp(self):
        self.data = Data()
        self.data.org.allow_negative_stock = True
        self.data.org.save()
        self.account = self.data.account()
        self.boss = User.objects.create_superuser("race-boss", password="pass12345")
        self.invoice = self.data.invoice((self.data.service, 2, 100))

    # ---------- операции

    def delete(self):
        Invoice.objects.get(pk=self.invoice.pk).delete()

    def unpost(self):
        Invoice.objects.get(pk=self.invoice.pk).unpost()

    def pay(self, status="draft"):
        Payment.objects.create(kind="incoming", organization=self.data.org, account=self.account,
                               counterparty=self.data.customer, invoice=self.invoice, amount=50, status=status)

    def ship(self):
        Shipment.objects.create(organization=self.data.org, warehouse=self.data.warehouse,
                                customer=self.data.customer, invoice=self.invoice)

    def link_in_bulk(self):
        """Готовая отгрузка связывается со счётом массовой записью."""
        Shipment.objects.filter(invoice=None).update(invoice=self.invoice)

    def assertLinkedOrGone(self, documents):
        """Документов с потерянной связью нет."""
        if Invoice.objects.filter(pk=self.invoice.pk).exists():
            self.assertEqual(InvoiceLine.objects.filter(invoice=self.invoice).count(), 1)
        linked = sum(model.objects.filter(invoice=self.invoice.pk).count() for model in (Payment, Shipment))
        self.assertEqual(linked, documents)
        self.assertEqual(services.paid_amount_differences(), [])

    # ---------- удаление

    def test_document_first_then_delete_is_refused(self):
        for create, pause in ((self.pay, PAYMENT_LOCK), (self.ship, INVOICE_LOCK)):
            with self.subTest(create=create.__name__):
                Payment.objects.all().delete()
                created, deleted = self.run_overlapping(create, self.delete, pause_on=pause)
                self.assertIsNone(created)
                self.assertIsInstance(deleted, ProtectedError)
                self.assertLinkedOrGone(documents=1)

    def test_delete_first_then_document_is_refused(self):
        for create in (self.pay, self.ship):
            with self.subTest(create=create.__name__):
                self.invoice = self.data.invoice((self.data.service, 2, 100))
                deleted, created = self.run_overlapping(self.delete, create, pause_on=INVOICE_LOCK)
                self.assertIsNone(deleted)
                self.assertIsInstance(created, (PaymentError, StockError))
                self.assertIn("удалён другим пользователем", str(created))
                self.assertFalse(Invoice.objects.filter(pk=self.invoice.pk).exists())
                self.assertEqual((Payment.objects.count(), Shipment.objects.count()), (0, 0))

    def test_bulk_link_is_not_lost(self):
        self.data.shipment((self.data.service, 1, 100), posted=False)
        linked, deleted = self.run_overlapping(self.link_in_bulk, self.delete, pause_on=INVOICE_LOCK)
        self.assertIsNone(linked)
        self.assertIsInstance(deleted, ProtectedError)
        self.assertLinkedOrGone(documents=1)

    def test_two_deletes_of_one_invoice(self):
        self.assertEqual(self.run_overlapping(self.delete, self.delete, pause_on=INVOICE_LOCK)[0], None)
        self.assertFalse(Invoice.objects.filter(pk=self.invoice.pk).exists())

    def test_bulk_deletes_in_opposite_order_do_not_lock_each_other(self):
        for _ in range(5):
            ids = [self.data.invoice((self.data.service, 1, 1)).pk for _ in range(6)]
            results = self.run_together(
                lambda: Invoice.objects.filter(pk__in=ids).order_by("pk").delete() and None,
                lambda: Invoice.objects.filter(pk__in=ids).order_by("-pk").delete() and None)
            self.assertEqual(results, [None, None])
            self.assertFalse(Invoice.objects.filter(pk__in=ids).exists())

    # ---------- возврат в черновики

    def test_posting_against_unposting(self):
        """Проведение документа и возврат счёта: второй видит результат первого."""
        payment = self.data.payment(50, self.invoice, posted=False)
        shipment = self.data.shipment((self.data.service, 1, 100), invoice=self.invoice, posted=False)
        for model, pk, pause in ((Payment, payment.pk, PAYMENT_LOCK), (Shipment, shipment.pk, INVOICE_LOCK)):
            with self.subTest(model=model.__name__):
                def post(model=model, pk=pk):
                    model.objects.get(pk=pk).post()

                posted, unposted = self.run_overlapping(post, self.unpost, pause_on=pause)
                self.assertIsNone(posted)
                self.assertIsInstance(unposted, invoice_links.InvoiceRefused)
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.status, "issued")
                model.objects.get(pk=pk).unpost()
                # наоборот: счёт уже вернулся в черновики — документ проводится, связь цела
                self.assertEqual(self.run_overlapping(self.unpost, post, pause_on=INVOICE_LOCK), [None, None])
                self.invoice.refresh_from_db()
                self.assertEqual((self.invoice.status, model.objects.get(pk=pk).status), ("draft", "posted"))
                model.objects.get(pk=pk).unpost()
                self.invoice.post()
        self.assertLinkedOrGone(documents=2)

    # ---------- кнопки: ответ — сообщение, а не ошибка 500

    def press(self, name, **data):
        def run():
            client = Client()
            client.force_login(self.boss)
            self.responses[name] = client.post(reverse(name, args=[self.invoice.pk]), data)
        return run

    def test_buttons_answer_with_a_message(self):
        for name in ("invoice_to_shipment", "invoice_to_payment", "invoice_to_cash_order"):
            for delete_first in (True, False):
                with self.subTest(name, delete_first=delete_first):
                    self.responses = {}
                    self.invoice = self.data.invoice((self.data.service, 2, 100))
                    kind = Account.KIND_CASH if name == "invoice_to_cash_order" else Account.KIND_BANK
                    create = self.press(name, payment_key=payment_keys.issue(self.boss, self.invoice, kind))
                    delete = self.press("invoice_delete")
                    pause = INVOICE_LOCK if delete_first or name == "invoice_to_shipment" else PAYMENT_LOCK
                    order = (delete, create) if delete_first else (create, delete)
                    self.assertEqual(self.run_overlapping(*order, pause_on=pause), [None, None])
                    self.assertEqual({r.status_code for r in self.responses.values()}, {302})
                    self.assertEqual(Invoice.objects.filter(pk=self.invoice.pk).exists(), not delete_first)
                    self.assertLinkedOrGone(documents=0 if delete_first else 1)
                    lost = [model.objects.filter(invoice=None).count() for model in (Payment, Shipment)]
                    self.assertEqual(lost, [0, 0])
