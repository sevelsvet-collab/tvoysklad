"""Миграции распределения возвратов на данных прежней схемы: обновление ничего не меняет, откат
возможен только пока распределения нет."""
from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from . import refunds
from .models import LegacyRefund, Payment, RefundAllocation, RefundAllocationEvent
from .tests_refund_allocation import RefundWorld, money_state

BEFORE = [("finance", "0006_account_correction_input_mode")]
SCHEMA = [("finance", "0007_refund_allocation")]
LAST = [("finance", "0008_mark_old_refunds")]
TABLES = ("finance_refundallocation", "finance_refundallocationevent", "finance_legacyrefund")


def migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


class MigrationTests(RefundWorld, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.back_to_last)

    def back_to_last(self):
        RefundAllocation.objects.all().delete()
        # все последние миграции: откат финансов откатывает и зависящие от них миграции заказов
        migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def old_schema_refunds(self):
        """Данные прежней версии: схема 0006, возвраты записаны моделью того времени."""
        paid, draft = self.paid(100), self.refund(50, post=False)
        migrate(BEFORE)
        OldPayment = MigrationExecutor(connection).loader.project_state(BEFORE).apps.get_model("finance", "Payment")
        values = dict(kind="outgoing", organization_id=self.org_a.pk, account_id=self.bank[self.org_a.pk].pk,
                      counterparty_id=self.cp.pk, settlement_purpose="customer_refund")
        old = [OldPayment.objects.create(number=f"90{n}", amount=Decimal(n * 10), status="posted", **values).pk
               for n in (1, 2)]
        return paid, draft, old

    def tables(self):
        return {name for name in connection.introspection.table_names() if name in TABLES}

    def rows(self, table):
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT * FROM {table} ORDER BY id")
            return cursor.fetchall()

    def test_update_keeps_everything_and_marks_old_refunds(self):
        paid, draft, old = self.old_schema_refunds()
        self.assertEqual(self.tables(), set())
        names = ("finance_payment", "finance_account", "finance_accountcorrection", "sales_invoice",
                 "core_documentnumber", "finance_settlementcorrection")
        before = {name: self.rows(name) for name in names}
        migrate(LAST)
        self.assertEqual({name: self.rows(name) for name in names}, before)
        self.assertEqual(self.tables(), set(TABLES))
        self.assertEqual(sorted(LegacyRefund.objects.values_list("payment_id", "amount")),
                         [(old[0], Decimal("10.00")), (old[1], Decimal("20.00"))])
        self.assertFalse(RefundAllocation.objects.exists() or RefundAllocationEvent.objects.exists())
        self.assertTrue(refunds.status_of(Payment.objects.get(pk=old[0])).legacy)
        self.assertFalse(refunds.status_of(Payment.objects.get(pk=draft.pk)).legacy)
        self.assertEqual(refunds.payment_money([paid])[paid.pk].unresolved, 30)
        money = money_state()
        refunds.allocate(old[0], [(paid.pk, 10)])
        self.assertEqual(money_state(), money)

    def test_rollback_without_allocation_loses_nothing(self):
        _, _, old = self.old_schema_refunds()
        migrate(LAST)
        before = self.rows("finance_payment")
        migrate(BEFORE)
        self.assertEqual((self.tables(), self.rows("finance_payment")), (set(), before))
        migrate(LAST)
        self.assertEqual(set(LegacyRefund.objects.values_list("payment_id", flat=True)), set(old))

    def assertRollbackRefused(self, fragment):
        tables = {name: self.rows(name) for name in (*TABLES, "finance_payment")}
        for target in (SCHEMA, BEFORE):
            with self.assertRaises(RuntimeError) as caught:
                migrate(target)
            self.assertIn("ничего не изменено", str(caught.exception))
            self.assertIn(fragment, str(caught.exception))
            self.assertEqual({name: self.rows(name) for name in tables}, tables)
            applied = MigrationExecutor(connection).loader.applied_migrations
            self.assertIn(LAST[0], applied)

    def test_rollback_with_allocation_is_refused(self):
        paid = self.paid(100)
        self.refund(40, (paid, 40))
        self.assertRollbackRefused("строк распределения — 1")

    def test_rollback_with_history_only_is_refused(self):
        paid = self.paid(100)
        self.refund(40, (paid, 40)).delete()
        self.assertFalse(RefundAllocation.objects.exists())
        self.assertRollbackRefused("записей истории — 2")

    def test_rollback_with_closed_mark_is_refused(self):
        _, _, old = self.old_schema_refunds()
        migrate(LAST)
        LegacyRefund.objects.get(payment_id=old[0]).close(LegacyRefund.CHANGED)
        self.assertRollbackRefused("закрытых отметок старых возвратов — 1")

    def test_second_step_is_guarded_too(self):
        """Если отметки уже сняты (0008 отменена), удаление таблиц 0007 проверяет распределение само."""
        paid = self.paid(100)
        migrate(SCHEMA)
        refund = self.refund(40, (paid, 40))
        with self.assertRaises(RuntimeError):
            migrate(BEFORE)
        self.assertEqual((self.tables(), refunds.current_rows(refund.pk)), (set(TABLES), {paid.pk: Decimal("40.00")}))
