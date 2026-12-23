"""Распределение возвратов покупателям по исходным оплатам — правила модели и операций.

Экраны и прямые запросы — tests_refund_views.py, гонки — tests_refund_concurrency.py, миграции —
tests_refund_migration.py, браузер — tests_browser_refund.py.
"""
import importlib
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.apps import apps as registry
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, connection, models, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from apps.core import actor
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

from . import refunds, services, settlements
from .models import (
    Account, AccountCorrection, FixedRecordError, LegacyRefund, Payment, RefundAllocation, RefundAllocationEvent,
)
from .refunds import RefundError
from .services import PaymentError
from .tests_settlements import CUSTOMER_PAYMENT, CUSTOMER_REFUND, SUPPLIER_PAYMENT, UNALLOCATED, World

D = Decimal
DRAFT, POSTED = "draft", "posted"
mark_old_refunds = importlib.import_module("apps.finance.migrations.0008_mark_old_refunds").mark_old_refunds


def money_state():
    """Всё, что не должно меняться от распределения: платежи, корректировки, счета, расчёты, остатки."""
    return {
        "payments": list(Payment._base_manager.order_by("pk").values()),
        "corrections": list(AccountCorrection._base_manager.order_by("pk").values()),
        "invoices": list(Invoice._base_manager.order_by("pk").values()),
        "balances": {account.pk: account.balance for account in Account.objects.all()},
        "pairs": [(p.organization.pk, p.counterparty.pk, p.sales, p.purchases, p.difference, p.customer_paid,
                   p.customer_refunded) for p in settlements.settlement_pairs()],
    }


class RefundWorld(World):
    def setUp(self):
        self.make_world()
        self.cp, self.other = self.party("Клиент"), self.party("Другой клиент")

    def paid(self, amount=100, cp=None, **extra):
        return self.pay_in(cp or self.cp, amount, CUSTOMER_PAYMENT, **extra)

    def refund(self, amount, *sources, cp=None, **extra):
        """Возврат; sources — (оплата, сумма)."""
        return self.pay_out(cp or self.cp, amount, CUSTOMER_REFUND, sources=list(sources), **extra)

    def old_refund(self, amount=100, cp=None, mark=True, **extra):
        """Возврат, проведённый прежней версией программы (без исходной оплаты) до миграции."""
        payment = self.refund(amount, cp=cp, post=False, **extra)
        models.QuerySet.update(Payment.objects.filter(pk=payment.pk), status=POSTED)
        if mark:
            marker = mock.Mock(connection=connection)
            mark_old_refunds(registry, marker)
        return Payment.objects.get(pk=payment.pk)

    def rows(self, payment):
        return refunds.current_rows(payment.pk)

    def fresh(self, payment):
        return Payment.objects.get(pk=payment.pk)

    def change(self, payment, **values):
        payment = self.fresh(payment)
        for name, value in values.items():
            setattr(payment, name, value)
        payment.save()
        return payment

    def left(self, payment):
        return refunds.payment_money([self.fresh(payment)])[payment.pk].left

    def events(self, payment, *actions):
        rows = RefundAllocationEvent.objects.filter(refund_ref=payment.pk)
        return list(rows.filter(action__in=actions) if actions else rows)


class RefundTestCase(RefundWorld, TestCase):
    def assertRefused(self, call, fragment="", field=None):
        """Отказ RefundError без единого изменения в базе."""
        before = (money_state(), list(RefundAllocation.objects.order_by("pk").values()),
                  RefundAllocationEvent.objects.count(), list(LegacyRefund.objects.order_by("pk").values()))
        with self.assertRaises(RefundError) as caught:
            with transaction.atomic():
                call()
        self.assertIn(fragment, str(caught.exception))
        if field is not None:
            self.assertIn(field, caught.exception.errors)
        self.assertEqual((money_state(), list(RefundAllocation.objects.order_by("pk").values()),
                          RefundAllocationEvent.objects.count(), list(LegacyRefund.objects.order_by("pk").values())),
                         before)
        return str(caught.exception)


class AllocationTests(RefundTestCase):
    def test_full_refund(self):
        paid = self.paid(100)
        refund = self.refund(100, (paid, 100))
        self.assertEqual((refund.status, self.rows(refund), self.left(paid)), (POSTED, {paid.pk: D("100.00")}, 0))
        self.assertTrue(refunds.status_of(refund).full)

    def test_partial_refund_reduces_only_its_payment(self):
        first, second = self.paid(100), self.paid(100)
        self.refund(40, (first, 40))
        self.assertEqual((self.left(first), self.left(second)), (D("60.00"), D("100.00")))

    def test_several_refunds_of_one_payment(self):
        paid = self.paid(100)
        for amount in (30, 30, 40):
            self.refund(amount, (paid, amount))
        self.assertEqual(self.left(paid), 0)
        self.assertRefused(lambda: self.refund(1, (paid, 1)), "доступно к возврату 0,00")

    def test_one_refund_of_several_payments(self):
        first, second = self.paid(100), self.paid(50)
        refund = self.refund(120, (first, 100), (second, 20))
        self.assertEqual(self.rows(refund), {first.pk: D("100.00"), second.pk: D("20.00")})
        self.assertEqual((self.left(first), self.left(second)), (0, D("30.00")))

    def test_two_purchases_are_independent(self):
        """Два будущих заказа — два счёта: возврат по одному не уменьшает остаток другого."""
        first, second = self.invoice(self.cp, 100), self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=first)
        self.paid(100, invoice=second)
        self.refund(70, (paid, 70))
        money = refunds.invoice_money([first, second])
        self.assertEqual((money[first.pk].received, money[first.pk].refunded, money[first.pk].left), (100, 70, 30))
        self.assertEqual((money[second.pk].received, money[second.pk].refunded, money[second.pk].left), (100, 0, 100))
        self.assertFalse(money[first.pk].uncertain or money[second.pk].uncertain)

    def test_allocation_creates_no_second_movement(self):
        paid = self.paid(100, invoice=self.invoice(self.cp, 100))
        refund = self.refund(40, post=False)
        before = money_state()
        refunds.allocate(refund.pk, [(paid.pk, "40")])
        self.assertEqual(money_state(), before)
        balance = self.bank[self.org_a.pk].balance
        self.fresh(refund).post()
        self.assertEqual(self.bank[self.org_a.pk].balance, balance - 40)        # один раз — самим платежом
        item = self.pair(self.cp)
        self.assertEqual((item.customer_paid, item.customer_refunded, item.sales), (100, 40, -60))

    def test_paid_amount_of_the_invoice_is_not_changed(self):
        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        self.refund(40, (paid, 40))
        invoice.refresh_from_db()
        self.assertEqual((invoice.paid_amount, invoice.payment_status_display), (D("100.00"), "Требуется сверка"))
        self.assertEqual(services.paid_amount_differences(), [])

    def test_new_posted_refund_must_be_allocated_fully(self):
        paid = self.paid(100)
        for rows in ((), ((paid, 99),), ((paid, "99.99"),)):
            self.assertRefused(lambda: self.refund(100, *rows), "распределён не полностью", refunds.ROWS)
        draft = self.refund(100, post=False)
        self.assertRefused(lambda: self.fresh(draft).post(), "распределён не полностью")
        self.assertRefused(lambda: Payment.objects.filter(pk=draft.pk).update(status=POSTED), "распределён не полностью")

        def bulk():
            stale = self.fresh(draft)
            stale.status = POSTED
            Payment.objects.bulk_update([stale], ["status"])

        self.assertRefused(bulk, "распределён не полностью")
        self.assertRefused(lambda: Payment.objects.bulk_create([Payment(
            kind="outgoing", organization=self.org_a, account=self.bank[self.org_a.pk], counterparty=self.cp, amount=5,
            settlement_purpose=CUSTOMER_REFUND, status=POSTED)]), "распределён не полностью")

    def test_more_than_the_refund(self):
        paid = self.paid(500)
        for post in (True, False):
            self.assertRefused(lambda: self.refund(100, (paid, 101), post=post), "больше суммы возврата")

    def test_more_than_the_payment(self):
        paid, second = self.paid(100), self.paid(100)
        self.assertRefused(lambda: self.refund(101, (paid, 101)), "доступно к возврату 100,00")
        self.refund(60, (paid, 60))
        for post in (True, False):
            self.assertRefused(lambda: self.refund(41, (paid, 41), post=post), "доступно к возврату 40,00")
        self.assertRefused(lambda: self.refund(141, (paid, 41), (second, 100)), "доступно к возврату 40,00")
        self.refund(40, (paid, 40))

    def test_unsuitable_sources(self):
        foreign = self.paid(100, cp=self.other)
        other_org = self.paid(100, org=self.org_b)
        draft = self.paid(100, post=False)
        unallocated = self.pay_in(self.cp, 100, UNALLOCATED)
        supplier_back = self.pay_in(self.cp, 100, "supplier_refund")
        outgoing = self.pay_out(self.cp, 100, SUPPLIER_PAYMENT)
        for source, text in ((foreign, "от другого клиента"), (other_org, "другой нашей организации"),
                             (draft, "не проведён"), (unallocated, "Оплата от покупателя"),
                             (supplier_back, "Оплата от покупателя"), (outgoing, "Оплата от покупателя")):
            for post in (True, False):
                self.assertRefused(lambda: self.refund(50, (source, 50), post=post), text, refunds.ROWS)

    def test_bad_rows(self):
        paid = self.paid(100)
        self.assertRefused(lambda: self.refund(50, (paid, 20), (paid, 30)), "дважды")
        self.assertRefused(lambda: self.refund(50, (paid, 50), (paid, 0)), "дважды")
        for amount in (0, -50):
            self.assertRefused(lambda: self.refund(50, (paid, amount), post=False), "больше нуля")
        self.assertRefused(lambda: self.refund(50, (paid, "49.999")), "копейки")
        self.assertRefused(lambda: refunds.allocate(self.refund_draft().pk, [(10 ** 12, 5)]), "не найдена")
        self.assertRefused(lambda: refunds.allocate(10 ** 12, [(paid.pk, 5)]), "не найден")

    def refund_draft(self):
        if not hasattr(self, "_draft"):
            self._draft = self.refund(50, post=False)
        return self._draft

    def test_refund_cannot_be_its_own_source(self):
        draft = self.refund(50, post=False)
        self.assertRefused(lambda: refunds.allocate(draft.pk, [(draft.pk, 50)]))

    def test_rows_belong_only_to_customer_refund(self):
        paid = self.paid(100)
        for kind, purpose in (("outgoing", SUPPLIER_PAYMENT), ("outgoing", UNALLOCATED), ("incoming", CUSTOMER_PAYMENT)):
            self.assertRefused(lambda: self.pay(self.cp, kind, 50, purpose, sources=[(paid, 50)]), "Возврат покупателю")
            stored = self.pay(self.cp, kind, 50, purpose)
            self.assertRefused(lambda: refunds.allocate(stored.pk, [(paid.pk, 50)]), "Возврат покупателю")
        draft = self.refund(50, (paid, 50), post=False)
        for purpose in (SUPPLIER_PAYMENT, UNALLOCATED):
            self.assertRefused(lambda: self.change(draft, settlement_purpose=purpose), "Уберите строки")
            self.assertRefused(lambda: Payment.objects.filter(pk=draft.pk).update(settlement_purpose=purpose))

    def test_direct_link_of_the_refund_to_an_invoice_is_refused(self):
        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        with self.assertRaises(PaymentError):
            self.refund(50, (paid, 50), invoice=invoice)
        refund = self.refund(50, (paid, 50))
        with self.assertRaises(PaymentError):
            Payment.objects.filter(pk=refund.pk).update(invoice=invoice)

    def test_cash_refund_of_a_bank_payment_of_the_same_organization(self):
        cash = Account.objects.create(organization=self.org_a, name="Касса", kind=Account.KIND_CASH)
        paid = self.paid(100)
        refund = Payment(kind="outgoing", organization=self.org_a, account=cash, counterparty=self.cp, amount=30,
                         settlement_purpose=CUSTOMER_REFUND, status=POSTED)
        refund.plan_refund([(paid, 30)])
        refund.save()
        self.assertEqual((cash.balance, self.left(paid)), (D("-30"), D("70.00")))

    def test_return_of_goods_and_refund_of_money_do_not_create_each_other(self):
        paid = self.paid(100)
        self.ship(self.cp, 100)
        self.customer_return(self.cp, 40)
        self.assertFalse(Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).exists())
        self.refund(40, (paid, 40))
        self.assertEqual(self.pair(self.cp).sales_goods, 2)

    def test_database_constraints(self):
        paid, refund = self.paid(100), self.refund(50, post=False)
        for values in (dict(amount=0), dict(amount=-1)):
            with self.assertRaises(IntegrityError), transaction.atomic():
                RefundAllocation.objects.create(refund=refund, source=paid, **values)
        with self.assertRaises(IntegrityError), transaction.atomic():
            RefundAllocation.objects.create(refund=refund, source=refund, amount=1)
        RefundAllocation.objects.create(refund=refund, source=paid, amount=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            RefundAllocation.objects.create(refund=refund, source=paid, amount=2)


class LifecycleTests(RefundTestCase):
    """Черновик, проведение, отмена, повторное проведение, правка, удаление возврата."""

    def test_draft_reserves_nothing_and_availability_is_checked_again_when_posting(self):
        paid = self.paid(100)
        first = self.refund(80, (paid, 80), post=False)
        second = self.refund(80, (paid, 80), post=False)
        self.assertEqual(self.left(paid), 100)
        self.fresh(first).post()
        self.assertEqual(self.left(paid), 20)
        self.assertRefused(lambda: self.fresh(second).post(), "доступно к возврату 20,00")
        self.fresh(first).unpost()
        self.fresh(second).post()
        self.assertEqual(self.left(paid), 20)

    def test_draft_may_be_incomplete(self):
        paid = self.paid(100)
        draft = self.refund(80, (paid, 30), post=False)
        status = refunds.status_of(draft)
        self.assertEqual((status.allocated, status.rest, status.full), (30, 50, False))
        self.change(draft, purpose="Комментарий")
        self.assertRefused(lambda: self.fresh(draft).post(), "указано 30,00 из 80,00")
        refunds.allocate(draft.pk, [(paid.pk, 80)])
        self.fresh(draft).post()

    def test_unpost_keeps_rows_and_frees_money_repost_checks_again(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        self.fresh(refund).unpost()
        self.assertEqual((self.left(paid), self.rows(refund)), (100, {paid.pk: D("60.00")}))
        rival = self.refund(50, (paid, 50))
        self.assertRefused(lambda: self.fresh(refund).post(), "доступно к возврату 50,00")
        self.fresh(rival).delete()
        self.fresh(refund).post()
        self.assertEqual(self.left(paid), 40)

    def test_repeated_posting_changes_nothing(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        before = money_state()
        self.fresh(refund).post()
        self.fresh(refund).post()
        self.assertEqual((money_state(), self.left(paid)), (before, 40))

    def test_amount_of_the_refund_changes_only_with_rows(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        for amount in (50, 70):
            self.assertRefused(lambda: self.change(refund, amount=D(amount)))
            self.assertRefused(lambda: Payment.objects.filter(pk=refund.pk).update(amount=D(amount)))
        payment = self.fresh(refund)
        payment.amount = D("70")
        payment.plan_refund([(paid, 70)])
        payment.save()
        self.assertEqual((self.fresh(refund).amount, self.left(paid)), (70, 30))

    def test_failed_save_with_rows_changes_nothing(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))

        def save():
            payment = self.fresh(refund)
            payment.amount = D("120")
            payment.plan_refund([(paid, 120)])
            payment.save()

        self.assertRefused(save, "доступно к возврату 100,00")

    def test_plan_is_used_once(self):
        paid = self.paid(100)
        payment = self.fresh(self.refund(60, (paid, 60), post=False))
        payment.plan_refund([])
        payment.save()
        refunds.allocate(payment.pk, [(paid.pk, 60)])
        payment.save()                          # второй раз прежний план не применяется
        self.assertEqual(self.rows(payment), {paid.pk: D("60.00")})

    def test_client_and_organization_of_the_refund(self):
        paid = self.paid(100)
        for post in (True, False):
            refund = self.refund(30, (paid, 30), post=post)
            self.assertRefused(lambda: self.change(refund, counterparty=self.other), "от другого клиента")
            self.assertRefused(lambda: self.change(refund, organization=self.org_b, account=self.bank[self.org_b.pk]),
                               "другой нашей организации")
        theirs = self.paid(100, cp=self.other)
        payment = self.fresh(refund)
        payment.counterparty = self.other
        payment.plan_refund([(theirs, 30)])
        payment.save()
        self.assertEqual(self.rows(refund), {theirs.pk: D("30.00")})

    def test_reallocation_of_a_posted_refund(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(60, (first, 60))
        before = money_state()
        refunds.allocate(refund.pk, [(second.pk, 60)])
        self.assertEqual((self.left(first), self.left(second), money_state()), (100, 40, before))
        for rows in ([], [(second.pk, 59)], [(second.pk, 61)], [(first.pk, 30)]):
            self.assertRefused(lambda: refunds.allocate(refund.pk, rows))

    def test_delete_refund_frees_the_payment(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        self.fresh(refund).delete()
        self.assertEqual((self.left(paid), RefundAllocation.objects.count()), (100, 0))
        second = self.refund(60, (paid, 60))
        Payment.objects.filter(pk=second.pk).delete()
        self.assertEqual((self.left(paid), RefundAllocation.objects.count()), (100, 0))

    def test_stale_page_does_not_overwrite(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(60, (first, 60), post=False)
        seen = refunds.rows_token(self.rows(refund))
        refunds.allocate(refund.pk, [(second.pk, 60)], expected=seen)
        self.assertRefused(lambda: refunds.allocate(refund.pk, [(first.pk, 50)], expected=seen), "изменили")
        self.assertFalse(refunds.allocate(refund.pk, [(second.pk, 60)], expected=seen))     # повтор того же — не ошибка

    def test_unpost_is_always_possible_even_when_rows_became_wrong(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        models.QuerySet.update(Payment.objects.filter(pk=paid.pk), status=DRAFT)      # прежний код или прямая правка
        self.fresh(refund).unpost()
        self.assertEqual(self.fresh(refund).status, DRAFT)
        refund = self.fresh(refund)
        models.QuerySet.update(Payment.objects.filter(pk=refund.pk), status=POSTED)
        self.assertEqual(Payment.objects.filter(pk=refund.pk).update(status=DRAFT), 1)
        models.QuerySet.update(Payment.objects.filter(pk=refund.pk), status=POSTED)
        refund = self.fresh(refund)
        refund.status = DRAFT
        Payment.objects.bulk_update([refund], ["status"])
        self.assertEqual(self.fresh(refund).status, DRAFT)


class SourceChangeTests(RefundTestCase):
    """Исходная оплата: изменение не делает распределение недействительным."""

    def setUp(self):
        super().setUp()
        self.invoice_a, self.invoice_b = self.invoice(self.cp, 100), self.invoice(self.cp, 100)
        self.paid_doc = self.paid(100, invoice=self.invoice_a)

    def each_state(self):
        """Возврат проведён — и только черновик: правила для оплаты одинаковы."""
        for post in (True, False):
            refund = self.refund(60, (self.paid_doc, 60), post=post)
            with self.subTest("проведён" if post else "черновик"):
                yield refund
            Payment.objects.filter(pk=refund.pk).delete()

    def refused_everywhere(self, field, fragment="", **values):
        self.assertRefused(lambda: self.change(self.paid_doc, **values), fragment, field)
        self.assertRefused(lambda: Payment.objects.filter(pk=self.paid_doc.pk).update(**values), fragment, field)

        def bulk():
            stale = self.fresh(self.paid_doc)
            for name, value in values.items():
                setattr(stale, name, value)
            Payment.objects.bulk_update([stale], list(values))

        self.assertRefused(bulk, fragment, field)

    def test_amount(self):
        for refund in self.each_state():
            self.refused_everywhere("amount", "", amount=D("59.99"))
            self.change(self.paid_doc, amount=D("60"))
            self.change(self.paid_doc, amount=D("100"))

    def test_amount_is_compared_with_all_refunds(self):
        self.refund(60, (self.paid_doc, 60))
        self.refund(30, (self.paid_doc, 30))
        self.refused_everywhere("amount", "уже возвращено 90,00", amount=D("89.99"))
        self.change(self.paid_doc, amount=D("90"))

    def test_client_organization_purpose_kind(self):
        for refund in self.each_state():
            self.refused_everywhere("invoice", "", invoice=None)
            free = self.paid(100)
            refunds.allocate(refund.pk, [(free.pk, 60)])
            self.paid_doc, keep = free, self.paid_doc
            self.refused_everywhere("counterparty", "", counterparty=self.other)
            self.refused_everywhere("organization", "", organization=self.org_b, account=self.bank[self.org_b.pk])
            self.refused_everywhere("settlement_purpose", "", settlement_purpose=UNALLOCATED)
            self.refused_everywhere("settlement_purpose", "", kind="outgoing", settlement_purpose=SUPPLIER_PAYMENT)
            self.paid_doc = keep

    def test_invoice_link(self):
        for refund in self.each_state():
            self.refused_everywhere("invoice", "другую покупку", invoice=self.invoice_b)
            self.refused_everywhere("invoice", "другую покупку", invoice=None)

    def test_first_invoice_is_remembered_and_then_fixed(self):
        for post in (True, False):
            paid = self.paid(100)
            refund = self.refund(60, (paid, 60), post=post)
            self.change(paid, invoice=self.invoice_a)
            row = RefundAllocation.objects.get(refund=refund)
            self.assertEqual(row.source_invoice, self.invoice_a)
            self.assertEqual(len(self.events(refund, RefundAllocationEvent.INVOICE_SET)), 1)
            self.assertRefused(lambda: self.change(paid, invoice=self.invoice_b), "другую покупку")
            self.assertRefused(lambda: self.change(paid, invoice=None), "другую покупку")

    def test_unpost_and_delete(self):
        for refund in self.each_state():
            self.assertRefused(lambda: self.fresh(self.paid_doc).unpost(), "оформлен возврат")
            self.assertRefused(lambda: Payment.objects.filter(pk=self.paid_doc.pk).update(status=DRAFT), "оформлен возврат")

            def bulk():
                stale = self.fresh(self.paid_doc)
                stale.status = DRAFT
                Payment.objects.bulk_update([stale], ["status"])

            self.assertRefused(bulk, "оформлен возврат")
            before = money_state()
            for call in (lambda: self.fresh(self.paid_doc).delete(),
                         lambda: Payment.objects.filter(pk=self.paid_doc.pk).delete()):
                with self.assertRaises(ProtectedError), transaction.atomic():
                    call()
            self.assertEqual(money_state(), before)

    def test_after_removal_from_allocation_everything_is_allowed_again(self):
        refund = self.refund(60, (self.paid_doc, 60), post=False)
        refunds.allocate(refund.pk, [])
        self.change(self.paid_doc, invoice=None)
        self.change(self.paid_doc, amount=D("10"))
        self.fresh(self.paid_doc).unpost()
        self.fresh(self.paid_doc).delete()

    def test_returned_fields_do_not_revive_anything(self):
        """Отказ действует и для черновика: недействительной строка не становится — оживать нечему."""
        refund = self.refund(60, (self.paid_doc, 60), post=False)
        for values in (dict(status=DRAFT), dict(amount=D("10")), dict(invoice=self.invoice_b)):
            self.assertRefused(lambda: Payment.objects.filter(pk=self.paid_doc.pk).update(**values))
        self.assertEqual(refunds.problems(), [])
        self.fresh(refund).post()

    def test_harmless_changes_are_allowed(self):
        second = Account.objects.create(organization=self.org_a, name="Второй счёт")
        self.refund(60, (self.paid_doc, 60))
        self.change(self.paid_doc, account=second, date=timezone.localdate() - timedelta(days=3), purpose="Другой текст",
                    amount=D("150"))
        self.assertEqual(self.left(self.paid_doc), 90)

    def test_consistent_change_of_both_in_one_operation(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        Payment.objects.filter(pk__in=[paid.pk, refund.pk]).update(counterparty=self.other)
        self.assertEqual((self.fresh(paid).counterparty, self.fresh(refund).counterparty), (self.other, self.other))
        self.assertEqual(refunds.problems(), [])

    def test_invoice_with_refunded_payment_is_not_deleted(self):
        for refund in self.each_state():
            for call in (lambda: self.invoice_a.delete(), lambda: Invoice.objects.filter(pk=self.invoice_a.pk).delete()):
                with self.assertRaises(ProtectedError), transaction.atomic():
                    call()
        self.assertEqual(self.fresh(self.paid_doc).invoice, self.invoice_a)
        self.invoice_b.delete()

    def test_damage_done_by_the_previous_code_can_be_repaired(self):
        """Прежний код снял оплату и уменьшил её: исправить можно, провести неверное — нельзя."""
        refund = self.refund(60, (self.paid_doc, 60))
        models.QuerySet.update(Payment.objects.filter(pk=self.paid_doc.pk), status=DRAFT, amount=D("5"))
        self.assertRefused(lambda: self.fresh(self.paid_doc).post(), "уже возвращено 60,00")
        self.assertRefused(lambda: self.change(self.paid_doc, amount=D("59")), "уже возвращено 60,00")
        self.assertRefused(lambda: self.change(self.paid_doc, amount=D("100"), settlement_purpose=UNALLOCATED,
                                               invoice=None))
        self.change(self.paid_doc, amount=D("100"))
        self.fresh(self.paid_doc).post()
        self.assertEqual((refunds.problems(), self.fresh(refund).status), ([], POSTED))
        self.assertRefused(lambda: self.fresh(self.paid_doc).unpost(), "оформлен возврат")

    def test_payment_without_refunds_lives_by_old_rules(self):
        free = self.paid(100)
        self.change(free, amount=D("5"), counterparty=self.other, settlement_purpose=UNALLOCATED)
        self.fresh(free).unpost()
        self.fresh(free).delete()


class OldRefundTests(RefundTestCase):
    """Возвраты, проведённые до распределения."""

    def test_migration_marks_only_old_posted_refunds_and_changes_nothing(self):
        old = self.old_refund(100, mark=False)
        draft = self.refund(50, post=False)
        paid = self.paid(10)
        supplier, unallocated = self.pay_out(self.cp, 5, SUPPLIER_PAYMENT), self.pay_out(self.cp, 5, UNALLOCATED)
        before = money_state()
        for _ in range(2):                      # повтор второй отметки не ставит
            mark_old_refunds(registry, mock.Mock(connection=connection))
        self.assertEqual(money_state(), before)
        self.assertEqual(list(LegacyRefund.objects.values_list("payment_id", "amount", "closed_at")),
                         [(old.pk, D("100.00"), None)])
        self.assertFalse(RefundAllocation.objects.exists() or RefundAllocationEvent.objects.exists())
        for payment in (draft, paid, supplier, unallocated):
            self.assertFalse(LegacyRefund.objects.filter(payment=payment).exists())

    def test_status_and_uncertainty(self):
        paid = self.paid(100, invoice=self.invoice(self.cp, 100))
        old = self.old_refund(30)
        status = refunds.status_of(old)
        self.assertTrue(status.legacy)
        self.assertEqual(status.text, "Старый возврат: исходная оплата не указана")
        money = refunds.payment_money([paid])[paid.pk]
        self.assertEqual((money.received, money.refunded, money.left, money.unresolved, money.uncertain),
                         (100, 0, 100, 30, True))
        self.assertFalse(refunds.payment_money([self.paid(5, cp=self.other)]).popitem()[1].uncertain)
        self.assertFalse(refunds.payment_money([self.paid(5, org=self.org_b)]).popitem()[1].uncertain)

    def test_allocation_does_not_post_money_again(self):
        paid, old = self.paid(100), self.old_refund(100)
        AccountCorrection.objects.create(organization=self.org_a, account=self.bank[self.org_a.pk],
                                         actual_balance=500, status=POSTED)
        before = money_state()
        with mock.patch.object(Payment, "save", side_effect=AssertionError("платёж не сохраняется")), \
                mock.patch.object(services, "recalculate_accounts", side_effect=AssertionError("кассы не пересчитываются")), \
                mock.patch.object(services, "recompute_invoices", side_effect=AssertionError("счета не пересчитываются")):
            refunds.allocate(old.pk, [(paid.pk, 100)])
        self.assertEqual(money_state(), before)
        mark = LegacyRefund.objects.get(payment=old)
        self.assertEqual((mark.active, mark.closed_reason), (False, LegacyRefund.ALLOCATED))
        self.assertEqual(self.left(paid), 0)
        self.assertFalse(refunds.payment_money([paid])[paid.pk].uncertain)

    def test_partial_allocation_keeps_the_rest_unknown(self):
        paid, old = self.paid(100), self.old_refund(100)
        refunds.allocate(old.pk, [(paid.pk, 40)])
        status = refunds.status_of(old)
        self.assertEqual((status.legacy, status.allocated, status.text),
                         (True, 40, "Старый возврат: исходная оплата указана частично"))
        money = refunds.payment_money([paid])[paid.pk]
        self.assertEqual((money.left, money.unresolved), (60, 60))
        refunds.allocate(old.pk, [])            # пока отметка действует, известное можно уточнять
        self.assertEqual(refunds.payment_money([paid])[paid.pk].unresolved, 100)

    def test_after_full_allocation_it_is_an_ordinary_refund(self):
        paid, old = self.paid(200), self.old_refund(100)
        refunds.allocate(old.pk, [(paid.pk, 100)])
        for rows in ([], [(paid.pk, 99)]):
            self.assertRefused(lambda: refunds.allocate(old.pk, rows), "не полностью")
        self.fresh(old).unpost()
        refunds.allocate(old.pk, [])
        self.assertRefused(lambda: self.fresh(old).post(), "не полностью")

    def test_capacity_counts_old_refunds_too(self):
        paid, old = self.paid(100), self.old_refund(70)
        refunds.allocate(old.pk, [(paid.pk, 70)])
        self.assertRefused(lambda: self.refund(31, (paid, 31)), "доступно к возврату 30,00")
        second = self.old_refund(50)
        self.assertRefused(lambda: refunds.allocate(second.pk, [(paid.pk, 31)]), "доступно к возврату 30,00")

    def test_comment_time_and_number_may_change(self):
        old = self.old_refund(100)
        self.change(old, purpose="Уточнили комментарий", number="777", time=timezone.localtime().time())
        self.assertTrue(LegacyRefund.objects.get(payment=old).active)

    def test_unpost_and_repost_without_changes(self):
        old = self.old_refund(100)
        self.fresh(old).unpost()
        self.fresh(old).post()
        self.assertTrue(LegacyRefund.objects.get(payment=old).active)
        self.assertEqual([e.action for e in self.events(old)], ["unposted", "posted"])

    def changed_values(self):
        return (dict(amount=D("101")), dict(amount=D("99")), dict(counterparty=self.other),
                dict(organization=self.org_b, account=self.bank[self.org_b.pk]),
                dict(account=Account.objects.create(organization=self.org_a, name="Ещё счёт")),
                dict(date=timezone.localdate() - timedelta(days=1)))

    def test_posted_old_refund_is_not_rewritten_without_allocation(self):
        old = self.old_refund(100)
        for values in self.changed_values():
            self.assertRefused(lambda: self.change(old, **values), "старый возврат без исходной оплаты")
            self.assertRefused(lambda: Payment.objects.filter(pk=old.pk).update(**values))
        self.assertTrue(LegacyRefund.objects.get(payment=old).active)

    def test_new_refund_cannot_be_posted_under_the_old_mark(self):
        """Снять старый, переписать под новый возврат и провести без распределения нельзя; возврат
        прежних значений отметку не оживляет."""
        for values in self.changed_values():
            old = self.old_refund(100)
            stored = {name: getattr(old, name) for name in values}
            self.fresh(old).unpost()
            self.change(old, **values)
            mark = LegacyRefund.objects.get(payment=old)
            self.assertEqual((mark.active, mark.closed_reason), (False, LegacyRefund.CHANGED))
            self.assertEqual(len(self.events(old, RefundAllocationEvent.LEGACY_CLOSED)), 1)
            self.assertRefused(lambda: self.fresh(old).post())
            self.change(old, **stored)
            self.assertRefused(lambda: self.fresh(old).post())

    def test_purpose_change_closes_the_mark(self):
        old = self.old_refund(100)
        self.change(old, settlement_purpose=UNALLOCATED)        # назначение уточнили: это был не возврат
        self.assertFalse(LegacyRefund.objects.get(payment=old).active)
        self.assertRefused(lambda: self.change(old, settlement_purpose=CUSTOMER_REFUND), "исходной оплаты")

    def test_change_together_with_full_allocation(self):
        old, paid = self.old_refund(100), self.paid(500)
        payment = self.fresh(old)
        payment.amount = D("120")
        payment.plan_refund([(paid, 120)])
        payment.save()
        self.assertEqual((self.fresh(old).amount, self.left(paid)), (120, 380))
        self.assertFalse(LegacyRefund.objects.get(payment=old).active)

    def test_mark_is_created_only_by_the_migration(self):
        refund = self.refund(50, post=False)
        values = dict(payment=refund, organization_ref=1, counterparty_ref=1, account_ref=1, amount=50,
                      date=timezone.localdate())
        for call in (lambda: LegacyRefund.objects.create(**values), lambda: LegacyRefund(**values).save(),
                     lambda: LegacyRefund.objects.bulk_create([LegacyRefund(**values)]),
                     lambda: LegacyRefund.objects.update(closed_at=None),
                     lambda: LegacyRefund.objects.all().delete()):
            with self.assertRaises(FixedRecordError):
                call()
        old = self.old_refund(10)
        mark = LegacyRefund.objects.get(payment=old)
        mark.closed_at = None
        with self.assertRaises(FixedRecordError):
            mark.save()

    def test_old_refund_can_be_deleted_and_stays_in_history(self):
        old = self.old_refund(100)
        self.fresh(old).delete()
        event, = self.events(old, RefundAllocationEvent.DELETED)
        self.assertIn("Старый возврат", event.text)
        self.assertEqual(event.refund_amount, 100)
        self.assertFalse(LegacyRefund.objects.exists())

    def test_posted_by_the_previous_code_after_the_update_is_not_old(self):
        """Прежний код на новой схеме провёл возврат: отметки нет — это нарушение, а не «старый возврат»."""
        sneaked = self.old_refund(100, mark=False)
        self.assertFalse(refunds.status_of(sneaked).legacy)
        self.assertEqual([payment.pk for payment, _ in refunds.problems()], [sneaked.pk])
        self.assertRefused(lambda: self.change(sneaked, purpose="x"), "не полностью")


class HistoryTests(RefundTestCase):
    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.user = User.objects.create_user("buh", password="pass12345", first_name="Белла", last_name="Счётная")
        token = actor._request.set(mock.Mock(user=self.user))
        self.addCleanup(actor._request.reset, token)

    def test_who_when_before_and_after(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(60, (first, 60), post=False)
        refunds.allocate(refund.pk, [(first.pk, 20), (second.pk, 40)])
        self.fresh(refund).post()
        self.fresh(refund).unpost()
        created, changed, posted, unposted = self.events(refund)
        self.assertEqual([e.action for e in (created, changed, posted, unposted)],
                         ["changed", "changed", "posted", "unposted"])
        self.assertEqual({(e.actor, e.actor_name) for e in (created, changed, posted, unposted)},
                         {(self.user, "Белла Счётная")})
        self.assertEqual((created.before, [row["amount"] for row in created.after]), ([], ["60.00"]))
        self.assertEqual([(row["source"], row["amount"], row["label"]) for row in changed.before],
                         [(first.pk, "60.00", str(first))])
        self.assertEqual([(row["source"], row["amount"]) for row in changed.after],
                         [(first.pk, "20.00"), (second.pk, "40.00")])
        self.assertLess(timezone.now() - changed.created_at, timedelta(minutes=1))

    def test_no_event_without_change(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        count = RefundAllocationEvent.objects.count()
        self.change(refund, purpose="x")
        refunds.allocate(refund.pk, [(paid.pk, 60)])
        self.assertEqual(RefundAllocationEvent.objects.count(), count)

    def test_deleted_payment_stays_in_history(self):
        paid = self.paid(100)
        for delete in (lambda p: self.fresh(p).delete(), lambda p: Payment.objects.filter(pk=p.pk).delete()):
            refund = self.refund(60, (paid, 60))
            label = str(refund)
            delete(refund)
            event, = self.events(refund, RefundAllocationEvent.DELETED)
            self.assertEqual((event.refund_label, event.refund_amount, event.actor, event.before[0]["source"],
                              event.before[0]["amount"], event.refund_posted),
                             (label, 60, self.user, paid.pk, "60.00", True))
        self.fresh(paid).delete()
        self.assertEqual(RefundAllocationEvent.objects.filter(action=RefundAllocationEvent.DELETED).count(), 2)

    def test_history_is_append_only_and_survives_the_user(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        event = self.events(refund)[0]
        event.text = "переписано"
        for call in (event.save, event.delete, RefundAllocationEvent.objects.all().delete,
                     lambda: RefundAllocationEvent.objects.update(text="x")):
            with self.assertRaises(FixedRecordError):
                call()
        self.user.delete()
        event = RefundAllocationEvent.objects.get(pk=event.pk)
        self.assertEqual((event.actor, event.actor_name), (None, "Белла Счётная"))

    def test_outside_a_request(self):
        token = actor._request.set(None)
        self.addCleanup(actor._request.reset, token)
        refund = self.refund(60, (self.paid(100), 60))
        self.assertEqual((self.events(refund)[0].actor, self.events(refund)[0].actor_name), (None, ""))


class MoneyTests(RefundTestCase):
    def test_only_posted_customer_payments_of_the_same_parties(self):
        invoice = self.invoice(self.cp, 1000)
        paid = self.paid(100, invoice=invoice)
        self.paid(50, invoice=invoice, post=False)
        stray = self.paid(70, invoice=invoice)
        models.QuerySet.update(Payment.objects.filter(pk=stray.pk), counterparty=self.other)    # в обход программы
        draft = self.paid(30, post=False)
        money = refunds.invoice_money([invoice])[invoice.pk]
        self.assertEqual((money.received, money.refunded, money.left), (100, 0, 100))
        one = refunds.payment_money([paid, draft, self.fresh(stray)])
        self.assertEqual((one[paid.pk].received, one[draft.pk].received, one[stray.pk].received), (100, 0, 70))

    def test_unclassified_outgoing_is_reported_separately(self):
        paid = self.paid(100)
        self.pay_out(self.cp, 40, UNALLOCATED)
        self.pay_out(self.cp, 5, SUPPLIER_PAYMENT)
        money = refunds.payment_money([paid])[paid.pk]
        self.assertEqual((money.left, money.unresolved, money.uncertain, money.unclassified_out), (100, 0, False, 40))

    def test_several_invoices_and_empty_input(self):
        first, second = self.invoice(self.cp, 100), self.invoice(self.other, 100)
        a1, a2 = self.paid(40, invoice=first), self.paid(60, invoice=first)
        self.paid(100, cp=self.other, invoice=second)
        self.refund(50, (a1, 10), (a2, 40))
        self.old_refund(7, cp=self.other)
        money = refunds.invoice_money([first, second])
        self.assertEqual((money[first.pk].left, money[first.pk].unresolved), (50, 0))
        self.assertEqual((money[second.pk].left, money[second.pk].unresolved), (100, 7))
        self.assertEqual((refunds.invoice_money([]), refunds.payment_money([])), ({}, {}))

    def test_candidates(self):
        invoice = self.invoice(self.cp, 100)
        first, second = self.paid(100, invoice=invoice), self.paid(50)
        self.paid(10, post=False), self.paid(10, cp=self.other), self.paid(10, org=self.org_b)
        self.pay_in(self.cp, 10, UNALLOCATED)
        refund = self.refund(50, (second, 50))
        self.refund(30, (first, 30))
        rows = {row["id"]: row for row in refunds.candidates(self.org_a.pk, self.cp.pk)}
        self.assertEqual(set(rows), {first.pk})             # исчерпанная оплата не предлагается
        self.assertEqual((rows[first.pk]["refunded"], rows[first.pk]["available"], rows[first.pk]["invoice"]),
                         ("30.00", "70.00", "есть счёт"))
        self.assertIn(invoice.number, refunds.candidates(self.org_a.pk, self.cp.pk, show_invoice=True)[0]["invoice"])
        mine = {row["id"]: row["available"] for row in refunds.candidates(self.org_a.pk, self.cp.pk, refund.pk)}
        self.assertEqual(mine, {first.pk: "70.00", second.pk: "50.00"})     # своя строка доступность не уменьшает


class CheckCommandTests(RefundTestCase):
    def run_check(self):
        out = StringIO()
        before = (money_state(), list(RefundAllocation.objects.values()), list(LegacyRefund.objects.values()),
                  RefundAllocationEvent.objects.count())
        call_command("check_payments", stdout=out)
        self.assertEqual((money_state(), list(RefundAllocation.objects.values()), list(LegacyRefund.objects.values()),
                          RefundAllocationEvent.objects.count()), before)
        return out.getvalue()

    def test_clean(self):
        paid = self.paid(100)
        self.refund(60, (paid, 60))
        self.refund(10, post=False)                             # нераспределённый черновик — не нарушение
        text = self.run_check()
        self.assertIn("Расхождений нет", text)
        self.assertNotIn("исходной оплаты", text)

    def test_old_refunds_are_listed_but_are_not_errors(self):
        old, partial = self.old_refund(100), self.old_refund(70)
        refunds.allocate(partial.pk, [(self.paid(500).pk, 20)])
        text = self.run_check()
        self.assertIn("Старые возвраты покупателям без полной исходной оплаты: 2", text)
        self.assertIn(f"(id {old.pk})", text)
        self.assertIn("исходная оплата указана на 20.00", text)
        self.assertIn("Расхождений нет", text)

    def test_every_violation_is_found(self):
        def broken(make):
            sid = transaction.savepoint()
            make()
            text = self.run_check()
            transaction.savepoint_rollback(sid)
            return text

        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        raw = lambda payment, **values: models.QuerySet.update(  # noqa: E731
            Payment.objects.filter(pk=payment.pk), **values)
        row = lambda **values: RefundAllocation.objects.filter(refund=refund).update(**values)  # noqa: E731
        cases = (
            (lambda: row(amount=59), "распределено 59.00 из 60.00"),
            (lambda: row(amount=61), "больше суммы возврата"),
            (lambda: raw(paid, amount=59), "больше суммы оплаты"),
            (lambda: raw(paid, counterparty=self.other), "другого контрагента"),
            (lambda: raw(paid, organization=self.org_b), "другой организации"),
            (lambda: raw(paid, settlement_purpose=UNALLOCATED), "не «Оплата от покупателя»"),
            (lambda: raw(paid, status=DRAFT), "не проведена"),
            (lambda: raw(paid, invoice=self.invoice(self.cp, 5)), "сменился счёт"),
            (lambda: raw(refund, settlement_purpose=UNALLOCATED), "не «Возврат покупателю»"),
            (lambda: RefundAllocation.objects.filter(refund=refund).delete(), "распределено 0.00 из 60.00"),
        )
        for make, text in cases:
            report = broken(make)
            self.assertIn(text, report)
            self.assertIn("Распределение возвратов покупателям неверно", report)
            self.assertNotIn("Расхождений нет", report)
        self.assertIn("Расхождений нет", self.run_check())

    def test_fix_keys_do_not_touch_allocation(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        old = self.old_refund(5)
        RefundAllocation.objects.filter(refund=refund).update(amount=59)
        rows = list(RefundAllocation.objects.values())
        call_command("check_payments", "--fix-paid-amount", "--fix-corrections", "--i-have-a-backup", stdout=StringIO())
        self.assertEqual(list(RefundAllocation.objects.values()), rows)
        self.assertTrue(LegacyRefund.objects.get(payment=old).active)


class PartnerTypeTests(RefundTestCase):
    def test_archived_client_can_still_be_refunded_in_existing_document(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60), post=False)
        Counterparty.objects.filter(pk=self.cp.pk).update(is_active=False)
        self.fresh(refund).post()
        self.assertEqual(self.left(paid), 40)
