"""Одновременные операции с распределением возвратов — только PostgreSQL, отдельные соединения.

run_overlapping доказывает пересечение: первая операция останавливается, уже держа блокировки
(точка — services.lock_invoices: взяты платежи, кассы и счета, но ничего не записано), вторая
встаёт в ожидание (видно по pg_stat_activity), затем первая продолжается.
"""
from decimal import Decimal
from unittest import skipUnless

from django.db import IntegrityError, connection
from django.db.models import ProtectedError
from django.test import Client, TransactionTestCase
from django.urls import reverse

from apps.core.concurrency_testing import ConcurrencyMixin

from . import refunds, services
from .models import Account, LegacyRefund, Payment, RefundAllocation, RefundAllocationEvent
from .refunds import RefundError
from .services import PaymentError
from .tests_refund_allocation import RefundWorld
from .tests_settlements import CUSTOMER_REFUND, UNALLOCATED

POSTGRES = connection.vendor == "postgresql"
LOCKED = (services, "lock_invoices")
D = Decimal


@skipUnless(POSTGRES, "блокировки строк проверяются только на PostgreSQL")
class ConcurrentBase(RefundWorld, ConcurrencyMixin, TransactionTestCase):
    def post(self, refund):
        return lambda: Payment.objects.get(pk=refund.pk).post()

    def overlap(self, first, second, pause_on=LOCKED):
        return self.run_overlapping(first, second, pause_on=pause_on)

    def assertConsistent(self):
        self.assertEqual(refunds.problems(), [])
        self.assertEqual(services.paid_amount_differences(), [])


class DifferentAccountsTests(ConcurrentBase):
    """Оплата и возвраты — по разным кассам одной организации: общей кассы, которая выстроила бы
    операции в очередь, нет. Превышение останавливает только блокировка исходной оплаты."""

    def setUp(self):
        super().setUp()
        self.cash = [Account.objects.create(organization=self.org_a, name=f"Касса {n}", kind=Account.KIND_CASH)
                     for n in (1, 2)]
        self.source = self.paid(100)

    def cash_refund(self, index, amount=60, post=False):
        payment = Payment(kind="outgoing", organization=self.org_a, account=self.cash[index], counterparty=self.cp,
                          amount=amount, settlement_purpose=CUSTOMER_REFUND, status="posted" if post else "draft")
        payment.plan_refund([(self.source, amount)])
        payment.save()
        return payment

    def test_two_drafts_are_posted(self):
        first, second = self.cash_refund(0), self.cash_refund(1)
        results = self.overlap(self.post(first), self.post(second))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual(self.left(self.source), 40)
        self.assertConsistent()

    def test_two_new_posted_refunds(self):
        results = self.overlap(lambda: self.cash_refund(0, post=True) and None,
                               lambda: self.cash_refund(1, post=True) and None)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual(self.left(self.source), 40)
        self.assertConsistent()

    def test_bulk_posting_and_bulk_update(self):
        first, second = self.cash_refund(0), self.cash_refund(1)

        def bulk_update():
            payment = Payment.objects.get(pk=second.pk)
            payment.status = "posted"
            Payment.objects.bulk_update([payment], ["status"])

        results = self.overlap(lambda: Payment.objects.filter(pk=first.pk).update(status="posted") and None, bulk_update)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual(self.left(self.source), 40)

    def test_posting_against_smaller_source(self):
        def smaller():
            payment = Payment.objects.get(pk=self.source.pk)
            payment.amount = D("80")
            payment.save()

        rival = self.cash_refund(1, amount=30, post=True)
        draft = self.cash_refund(0)
        for first, second in ((self.post(draft), smaller), (smaller, self.post(draft))):
            results = self.overlap(first, second)
            self.assertIsNone(results[0])
            self.assertIsInstance(results[1], RefundError)
            self.assertConsistent()
            Payment.objects.get(pk=draft.pk).unpost()
        self.assertEqual(self.fresh(rival).status, "posted")

    def test_posting_against_unposting_and_delete_of_the_source(self):
        for change in (lambda: Payment.objects.get(pk=self.source.pk).unpost(),
                       lambda: Payment.objects.get(pk=self.source.pk).delete() and None):
            results = self.overlap(lambda: self.cash_refund(0, post=True) and None, change)
            self.assertIsNone(results[0])
            self.assertIsInstance(results[1], (RefundError, ProtectedError))
            Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).delete()
            results = self.overlap(change, lambda: self.cash_refund(0, post=True) and None)
            self.assertIsNone(results[0])
            self.assertIsInstance(results[1], RefundError)
            self.assertFalse(RefundAllocation.objects.exists())
            self.source = self.paid(100)


class CapacityTests(ConcurrentBase):
    def test_two_refunds_of_one_payment(self):
        paid = self.paid(100)
        first, second = (self.refund(60, (paid, 60), post=False) for _ in range(2))
        results = self.overlap(self.post(first), self.post(second))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertIn("доступно к возврату 40,00", str(results[1]))
        self.assertEqual((self.left(paid), self.fresh(second).status), (40, "draft"))
        self.assertConsistent()

    def test_two_new_posted_refunds_created_at_once(self):
        paid = self.paid(100)
        create = lambda: self.refund(60, (paid, 60))  # noqa: E731
        results = self.overlap(create, create)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual((self.left(paid), Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).count()), (40, 1))

    def test_bulk_posting_against_single(self):
        paid = self.paid(100)
        first, second = (self.refund(60, (paid, 60), post=False) for _ in range(2))
        results = self.overlap(lambda: Payment.objects.filter(pk=first.pk).update(status="posted") and None,
                               self.post(second))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual(self.left(paid), 40)

    def test_old_refund_is_allocated_while_a_new_one_is_posted(self):
        paid, old = self.paid(100), self.old_refund(60)
        new = self.refund(60, (paid, 60), post=False)
        results = self.overlap(lambda: refunds.allocate(old.pk, [(paid.pk, 60)]) and None, self.post(new))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual(self.left(paid), 40)
        self.assertConsistent()

    def test_two_old_refunds_of_one_payment(self):
        paid = self.paid(100)
        first, second = self.old_refund(60), self.old_refund(60)
        results = self.overlap(lambda: refunds.allocate(first.pk, [(paid.pk, 60)]) and None,
                               lambda: refunds.allocate(second.pk, [(paid.pk, 60)]) and None)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertTrue(LegacyRefund.objects.get(payment=second).active)
        self.assertConsistent()

    def test_unposting_frees_the_money_for_the_waiting_one(self):
        paid = self.paid(100)
        first = self.refund(60, (paid, 60), post=False)
        second = self.refund(60, (paid, 60))
        results = self.overlap(lambda: Payment.objects.get(pk=second.pk).unpost(), self.post(first))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.left(paid), 40)
        self.assertConsistent()


class SourceTests(ConcurrentBase):
    """Проведение возврата одновременно с изменением исходной оплаты — в обоих порядках."""

    def changes(self, paid):
        def save(**values):
            payment = Payment.objects.get(pk=paid.pk)
            for name, value in values.items():
                setattr(payment, name, value)
            payment.save()

        return (
            ("сумма меньше", lambda: save(amount=D("59"))),
            ("другой клиент", lambda: save(counterparty=self.other, invoice=None)),
            ("другое назначение", lambda: save(settlement_purpose=UNALLOCATED, invoice=None)),
            ("снятие с проведения", lambda: Payment.objects.get(pk=paid.pk).unpost()),
            ("массовое снятие", lambda: Payment.objects.filter(pk=paid.pk).update(status="draft") and None),
            ("удаление", lambda: Payment.objects.get(pk=paid.pk).delete() and None),
        )

    def test_refund_first_change_waits_and_is_refused(self):
        """Возврат создаётся проведённым: строки появляются в той же транзакции."""
        for index in range(6):
            paid = self.paid(100)
            title, change = self.changes(paid)[index]
            with self.subTest(title):
                results = self.overlap(lambda: self.refund(60, (paid, 60)) and None, change)
                self.assertIsNone(results[0])
                self.assertIsInstance(results[1], (RefundError, ProtectedError))
                self.assertEqual((self.fresh(paid).status, self.left(paid)), ("posted", 40))
                self.assertConsistent()

    def test_change_first_refund_waits_and_is_refused(self):
        for index in range(6):
            paid = self.paid(100)
            title, change = self.changes(paid)[index]
            with self.subTest(title):
                results = self.overlap(change, lambda: self.refund(60, (paid, 60)) and None)
                self.assertIsNone(results[0])
                self.assertIsInstance(results[1], RefundError)
                self.assertFalse(Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).exists())
                self.assertFalse(RefundAllocation.objects.exists())

    def test_draft_posting_against_amount(self):
        paid, other = self.paid(100), self.paid(100)
        draft = self.refund(60, (paid, 60), post=False)
        rival = self.refund(30, (paid, 30))

        def smaller():
            payment = Payment.objects.get(pk=paid.pk)
            payment.amount = D("80")
            payment.save()

        results = self.overlap(self.post(draft), smaller)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        Payment.objects.get(pk=draft.pk).unpost()
        results = self.overlap(smaller, self.post(draft))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertEqual((self.left(paid), self.left(other), self.fresh(rival).status), (50, 100, "posted"))
        self.assertConsistent()

    def test_invoice_change(self):
        first, second = self.invoice(self.cp, 100), self.invoice(self.cp, 100)

        def move(paid):
            def run():
                payment = Payment.objects.get(pk=paid.pk)
                payment.invoice = second
                payment.save()
            return run

        paid = self.paid(100, invoice=first)
        results = self.overlap(lambda: self.refund(60, (paid, 60)) and None, move(paid))
        self.assertIsNone(results[0])
        self.assertIn("другую покупку", str(results[1]))
        paid = self.paid(100, invoice=first)
        results = self.overlap(move(paid), lambda: self.refund(60, (paid, 60)) and None)
        self.assertEqual(results, [None, None])
        self.assertEqual(RefundAllocation.objects.get(source=paid).source_invoice, second)      # уже новый счёт
        self.assertConsistent()

    def test_invoice_delete(self):
        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        results = self.overlap(lambda: self.refund(60, (paid, 60)) and None, lambda: invoice.delete() and None)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], (ProtectedError, IntegrityError))
        self.assertEqual(self.fresh(paid).invoice_id, invoice.pk)
        self.assertConsistent()

    def test_invoice_delete_on_screens_is_a_message_not_an_error(self):
        client = Client()
        from django.contrib.auth import get_user_model
        client.force_login(get_user_model().objects.create_superuser("boss", password="pass12345"))
        for bulk in (False, True):
            invoice = self.invoice(self.cp, 100)
            paid = self.paid(100, invoice=invoice)
            url = reverse("invoice_bulk_delete") if bulk else reverse("invoice_delete", args=[invoice.pk])
            responses = []
            results = self.overlap(lambda: self.refund(60, (paid, 60)) and None,
                                   lambda: responses.append(client.post(url, {"ids": [invoice.pk]})))
            self.assertEqual(results, [None, None])
            self.assertEqual(responses[0].status_code, 302)
            self.assertEqual(self.fresh(paid).invoice_id, invoice.pk)


class EditTests(ConcurrentBase):
    def test_two_edits_of_one_allocation(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(60, (first, 60))
        seen = refunds.rows_token(self.rows(refund))
        results = self.overlap(
            lambda: refunds.allocate(refund.pk, [(second.pk, 60)], expected=seen) and None,
            lambda: refunds.allocate(refund.pk, [(first.pk, 30), (second.pk, 30)], expected=seen) and None)
        self.assertIsNone(results[0])
        self.assertIn("изменили", str(results[1]))
        self.assertEqual(self.rows(refund), {second.pk: D("60.00")})
        self.assertConsistent()

    def test_posting_waits_for_reallocation_and_locks_the_new_source(self):
        """Пока проведение ждало, исходную оплату сменили: блокировки берутся заново полным набором,
        и остаток проверяется по новой оплате."""
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(60, (first, 60), post=False)
        self.refund(50, (second, 50))
        results = self.overlap(lambda: refunds.allocate(refund.pk, [(second.pk, 50), (first.pk, 10)]) and None,
                               self.post(refund))
        self.assertEqual(results, [None, None])
        self.assertEqual((self.left(first), self.left(second)), (90, 0))
        self.assertConsistent()

    def test_relocking_takes_the_whole_set(self):
        first, second, third = self.paid(100), self.paid(100), self.paid(100)
        refund = self.refund(60, (third, 60), post=False)
        taken = []
        original = services._lock

        def spy(model, ids):
            result = original(model, ids)
            if model is Payment:
                taken.append(result)
            return result

        def post():
            from unittest import mock
            with mock.patch.object(services, "_lock", spy):
                Payment.objects.get(pk=refund.pk).post()

        results = self.overlap(lambda: refunds.allocate(refund.pk, [(first.pk, 30), (second.pk, 30)]) and None, post)
        self.assertEqual(results, [None, None])
        self.assertIn(sorted([third.pk, refund.pk]), taken)
        self.assertIn(sorted([first.pk, second.pk, refund.pk]), taken)

    def test_allocation_against_delete_of_the_refund(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60), post=False)
        results = self.overlap(lambda: refunds.allocate(refund.pk, [(paid.pk, 30)]) and None,
                               lambda: Payment.objects.get(pk=refund.pk).delete() and None)
        self.assertEqual(results, [None, None])
        event = RefundAllocationEvent.objects.get(refund_ref=refund.pk, action="deleted")
        self.assertEqual(event.before[0]["amount"], "30.00")        # в истории — последнее распределение
        refund = self.refund(60, (paid, 60), post=False)
        results = self.overlap(lambda: Payment.objects.get(pk=refund.pk).delete() and None,
                               lambda: refunds.allocate(refund.pk, [(paid.pk, 30)]) and None)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], RefundError)
        self.assertFalse(RefundAllocation.objects.exists())

    def test_same_form_creates_one_refund(self):
        from django.contrib.auth import get_user_model

        paid = self.paid(100)
        user = get_user_model().objects.create_superuser("boss", password="pass12345")
        clients, responses = [Client(), Client()], {}
        for client in clients:
            client.force_login(user)
        data = {"date": "2026-12-01", "number": "", "time": "10:00", "organization": self.org_a.pk,
                "account": self.bank[self.org_a.pk].pk, "counterparty": self.cp.pk, "amount": "40",
                "settlement_purpose": CUSTOMER_REFUND, "purpose": "", "action": "save_post", "submit_token": "same",
                "refund-TOTAL_FORMS": 1, "refund-INITIAL_FORMS": 0, "refund-0-source": paid.pk, "refund-0-amount": "40"}

        def send(index):
            responses[index] = clients[index].post(reverse("payment_create_out"), data)

        results = self.overlap(lambda: send(0), lambda: send(1))
        self.assertEqual(results, [None, None])
        refund = Payment.objects.get(settlement_purpose=CUSTOMER_REFUND)
        url = reverse("payment_edit", args=[refund.pk])
        self.assertEqual([responses[0]["Location"], responses[1]["Location"]], [url, url])
        self.assertEqual(self.left(paid), 60)


class DeadlockTests(ConcurrentBase):
    def test_crossed_sources(self):
        """Возвраты по одним и тем же оплатам в обратном порядке строк и созданные до оплат и после."""
        for _ in range(4):
            early = self.refund(40, post=False)             # id возврата меньше id оплат
            s1, s2 = self.paid(100), self.paid(100)
            late = self.refund(40, (s2, 20), (s1, 20), post=False)
            refunds.allocate(early.pk, [(s1.pk, 20), (s2.pk, 20)])

            def bulk():
                Payment.objects.filter(pk__in=[early.pk, late.pk, s1.pk, s2.pk]).update(purpose="Пакет")

            def edit(source):
                def run():
                    payment = Payment.objects.get(pk=source.pk)
                    payment.amount += 1
                    payment.save()
                return run

            results = self.run_together(
                self.post(early), self.post(late), bulk, edit(s1), edit(s2),
                lambda: refunds.allocate(late.pk, [(s1.pk, 30), (s2.pk, 10)]) and None,
                lambda: Payment.objects.get(pk=early.pk).unpost(),
            )
            for result in results:
                self.assertTrue(result is None or isinstance(result, PaymentError), repr(result))
            self.assertConsistent()

    def test_refunds_with_cash_corrections_and_invoices(self):
        """Вместе с прежними финансовыми операциями: проведение оплат счёта, корректировка кассы."""
        from .models import AccountCorrection

        for _ in range(4):
            invoice = self.invoice(self.cp, 1000)
            paid = self.paid(100, invoice=invoice)
            draft = self.paid(50, invoice=invoice, post=False)
            refund = self.refund(60, (paid, 60), post=False)
            correction = AccountCorrection.objects.create(organization=self.org_a, account=self.bank[self.org_a.pk],
                                                          actual_balance=100)
            results = self.run_together(
                self.post(refund), self.post(draft),
                lambda: AccountCorrection.objects.get(pk=correction.pk).post(),
                lambda: Payment.objects.get(pk=draft.pk).unpost(),
                lambda: services.recompute_invoices([invoice.pk]) and None,
                lambda: invoice.save(),
            )
            self.assertEqual([r for r in results if r is not None], [])
            self.assertConsistent()
