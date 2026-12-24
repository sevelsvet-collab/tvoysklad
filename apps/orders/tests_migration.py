"""Миграции заказов: откат отказывает до удаления данных; промежуточная тестовая схема первой версии
CRM-2.1 не обновляется молча."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from apps.tasks.models import Notification

from .models import Order, OrderEvent
from .testing import OrderWorld

FIRST_CRM = [("orders", "0001_initial")]         # схема первой версии CRM-2.1: с таблицей OrderRefund


def migrate(*targets):
    MigrationExecutor(connection).migrate(list(targets))


def migrate_to_last():
    """Обычное обновление, как manage.py migrate: последние миграции всех приложений."""
    migrate(*MigrationExecutor(connection).loader.graph.leaf_nodes())


def applied():
    return set(MigrationExecutor(connection).loader.applied_migrations)


class MigrationTests(OrderWorld, TransactionTestCase):
    def setUp(self):
        self.make_orders()
        self.addCleanup(self.restore)

    def restore(self):
        migrate_to_last()                           # данные очистит TransactionTestCase

    def tables(self):
        return {name for name in connection.introspection.table_names() if name.startswith("orders_")}

    def snapshot(self):
        with connection.cursor() as cursor:
            result = {}
            for table in sorted(self.tables()) + ["tasks_task", "tasks_notification"]:
                cursor.execute(f"SELECT * FROM {table} ORDER BY 1")
                result[table] = cursor.fetchall()
            return result

    def assertRefused(self, *targets, fragment=""):
        before, state = self.snapshot(), applied()
        with self.assertRaises(RuntimeError) as caught:
            migrate(*targets)
        self.assertIn("ничего не изменено", str(caught.exception))
        self.assertIn(fragment, str(caught.exception))
        self.assertEqual((self.snapshot(), applied()), (before, state), targets)

    def test_orders_without_notifications_block_every_rollback(self):
        """Автор сам ответственный — уведомлений нет: прежде откат проходил и молча удалял заказы."""
        order = self.new_order(self.manager, responsible=self.manager)
        self.assertFalse(Notification.objects.exists())
        for targets in ([("orders", None)], [("orders", "0001_initial")], [("finance", "0006_account_correction_input_mode")],
                        [("orders", None), ("tasks", "0001_initial")]):
            self.assertRefused(*targets, fragment="заказов — 1")
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_with_notifications_and_tasks(self):
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager)
        self.order_task(order, self.keeper)
        self.assertTrue(Notification.objects.filter(order_event__isnull=False).exists())
        self.assertRefused(("tasks", "0001_initial"), fragment="задач заказов — 1")
        self.assertRefused(("tasks", "0001_initial"), fragment="уведомлений по заказам")
        self.assertRefused(("orders", None), fragment="уведомлений по заказам")

    def test_history_alone_blocks(self):
        order = self.new_order(self.manager, responsible=self.manager)
        Order._base_manager.filter(pk=order.pk).update()        # заказ остаётся; история — тоже данные
        self.assertTrue(OrderEvent.objects.exists())
        self.assertRefused(("orders", None), fragment="записей истории заказов")

    def test_finance_rollback_is_refused_by_orders_first(self):
        paid = self.linked_order(paid=10)
        self.refund(5, (paid.paid_by, 5))
        self.assertRefused(("finance", "0006_account_correction_input_mode"), fragment="заказов")

    def test_finance_rollback_without_orders_is_refused_whole(self):
        """Заказов нет, распределение есть: план отката финансов не откатывает и orders.0002."""
        paid = self.pay(None, 10)
        self.refund(5, (paid, 5))
        self.assertFalse(Order.objects.exists())
        self.assertRefused(("finance", "0006_account_correction_input_mode"), fragment="строк распределения — 1")

    def test_rollback_without_crm_data_works_and_forward_again(self):
        self.assertFalse(Order.objects.exists())
        migrate(("orders", None), ("tasks", "0001_initial"))
        self.assertEqual(self.tables(), set())
        migrate_to_last()
        self.assertEqual(self.tables(), {"orders_order", "orders_orderline", "orders_orderinvoice", "orders_orderevent"})

    def test_intermediate_schema_with_old_refund_decisions(self):
        """Тестовая база первой версии CRM-2.1 с решением «к заказам не относится»: обновление отказывает."""
        migrate(("tasks", "0001_initial"), *FIRST_CRM)
        self.assertIn("orders_orderrefund", self.tables())
        old = MigrationExecutor(connection).loader.project_state(FIRST_CRM).apps
        Order0 = old.get_model("orders", "Order")
        order = Order0._base_manager.create(
            number="1", author_id=self.manager.pk, organization_id=self.org.pk, customer_id=self.client_a.pk,
            title="Старый", responsible_id=self.manager.pk)
        refund = self.refund(5, post=False)
        old.get_model("orders", "OrderRefund")._base_manager.create(order_id=order.pk, payment_id=refund.pk,
                                                                     unrelated=True, added_by_id=self.manager.pk)
        with self.assertRaises(RuntimeError) as caught:
            migrate_to_last()
        self.assertIn("решений об отнесении возвратов", str(caught.exception))
        self.assertIn("orders_orderrefund", self.tables())
        old.get_model("orders", "OrderRefund")._base_manager.all().delete()
        migrate_to_last()
        self.assertNotIn("orders_orderrefund", self.tables())
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())
