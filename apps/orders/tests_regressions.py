"""Регрессия: обходы первой версии CRM-2.1, найденные при проверке 01.12.2026, и их закрытие.

В итоговой модели принадлежность денег определяется только распределением возврата по исходной
оплате (apps/finance/refunds.py): возврат → оплата → её счёт → заказ. Решений «под вопросом»,
«К заказам не относится» и прямого отнесения возврата к заказу нет — ни в операциях, ни в адресах.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import models
from django.test import Client, TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.core.models import Organization
from apps.finance.models import Account, Payment
from apps.finance.refunds import RefundError
from apps.tasks import services as task_services
from apps.tasks.models import Task
from apps.tasks.services import TaskForbidden, TaskStateError

from . import payment, services
from .models import Order
from .services import OrderPaymentError
from .testing import OrderWorld

D = Decimal


class RegressionBase(OrderWorld, TestCase):
    def setUp(self):
        self.make_orders()

    def ok(self, order):
        return payment.for_order(Order.objects.get(pk=order.pk)).ok

    def start(self, order, actor=None):
        return services.transition(actor or self.manager, order.pk, "start")

    def post_as(self, user, url, data=None):
        client = Client()
        client.force_login(user)
        return client.post(url, data or {})


class RemovedHeuristicsTests(RegressionBase):
    def test_no_refund_decisions_in_operations_routes_and_models(self):
        for name in ("link_refund", "unlink_refund", "refund_choices"):
            self.assertFalse(hasattr(services, name), name)
        for name in ("order_refund_link", "order_refund_unlink"):
            with self.assertRaises(NoReverseMatch):
                reverse(name, args=[1])
        from django.apps import apps

        self.assertNotIn("orderrefund", {model._meta.model_name for model in apps.get_app_config("orders").get_models()})
        for path in ("refunds/link/", "refunds/unlink/"):
            response = self.post_as(self.admin, f"/orders/{self.new_order().pk}/{path}",
                                    {"payment": 1, "unrelated": "1"})
            self.assertEqual(response.status_code, 404, path)

    def test_empty_order_does_not_unblock_another(self):
        """Обход 1: из пустого заказа того же клиента отмечали возврат «к заказам не относится»."""
        order = self.linked_order(paid=100, responsible=self.manager)
        self.old_refund(100)
        self.assertFalse(self.ok(order))
        dummy = self.new_order(self.manager2, responsible=self.manager2, title="Пустой заказ")
        page = Client()
        page.force_login(self.manager2)
        self.assertNotContains(page.get(reverse("order_detail", args=[dummy.pk])), "К заказам не относится")
        self.assertFalse(self.ok(order))
        with self.assertRaises(OrderPaymentError):
            self.start(order)

    def test_refund_cannot_be_attached_to_another_order(self):
        """Обход 2: возврат относили к любому заказу, в том числе без поступлений."""
        first, second = self.linked_order(paid=100), self.linked_order(paid=100)
        self.refund(100, (second.paid_by, 100))
        self.assertTrue(self.ok(first))                 # возврат по оплате второго первый не затрагивает
        self.assertFalse(self.ok(second))
        empty = self.new_order()
        self.assertEqual(payment.for_order(empty).received, 0)
        self.assertEqual(payment.for_order(empty).refunded, 0)

    def test_refund_amount_cannot_change_after_allocation(self):
        """Обход 3: отметка переживала изменение суммы возврата."""
        order = self.linked_order(paid=100)
        refund = self.refund(30, (order.paid_by, 30))
        refund.amount = D("5000")
        with self.assertRaises(RefundError):
            refund.save()
        self.assertEqual(payment.for_order(order).left, 70)

    def test_date_does_not_remove_an_old_refund(self):
        """Обход 4: возврат, датированный раньше первой оплаты, переставал учитываться."""
        order = self.linked_order(paid=100)
        old = self.old_refund(100, date=timezone.localdate() - timedelta(days=30))
        self.assertFalse(self.ok(order))
        self.assertTrue(payment.for_order(order).old_refunds)
        old.date = timezone.localdate() - timedelta(days=60)
        with self.assertRaises(RefundError):            # старый возврат без распределения не переписывается
            old.save()
        later = self.linked_order(paid=100)             # новые оплаты позже возврата тоже заблокированы
        self.assertFalse(self.ok(later))

    def test_other_client_or_organization_money_is_not_counted(self):
        """Обход 5: оплата чужого клиента по счёту заказа засчитывалась."""
        order = self.linked_order()
        stray = self.pay(order.invoice, 100)
        models.QuerySet.update(Payment.objects.filter(pk=stray.pk), counterparty=self.client_b)
        found = payment.for_order(order)
        self.assertEqual((found.received, found.ok), (0, False))
        self.assertTrue(found.problems)
        org2 = Organization.objects.create(name="Вторая")
        account2 = Account.objects.create(organization=org2, name="Касса 2")
        models.QuerySet.update(Payment.objects.filter(pk=stray.pk), counterparty=self.client_a, organization=org2,
                               account=account2)
        found = payment.for_order(order)
        self.assertEqual((found.received, found.ok), (0, False))
        self.assertTrue(found.problems)
        with self.assertRaises(OrderPaymentError):
            self.start(order)

    def test_negative_rest_is_a_problem_not_zero(self):
        order = self.linked_order(paid=100)
        self.refund(100, (order.paid_by, 100))
        models.QuerySet.update(Payment.objects.filter(pk=order.paid_by.pk), amount=D("60"))    # в обход программы
        found = payment.for_order(order)
        self.assertEqual((found.received, found.refunded, found.left, found.ok), (60, 100, -40, False))
        self.assertTrue(found.problems)


class OwnResultTests(RegressionBase):
    """Обход 6: ответственный за заказ принимал свой результат и снимал чужое требование проверки."""

    def setUp(self):
        super().setUp()
        self.order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)

    def submitted(self, assignee):
        task = self.order_task(self.order, assignee, actor=self.manager, requires_review=True)
        task_services.transition(assignee, task.pk, "start")
        task_services.transition(assignee, task.pk, "submit", "Готово")
        return task

    def test_responsible_cannot_accept_own_result(self):
        task = self.submitted(self.manager2)
        for name in ("accept", "return"):
            with self.assertRaises(TaskForbidden):
                task_services.transition(self.manager2, task.pk, name, "x")
            response = self.post_as(self.manager2, reverse("task_action", args=[task.pk, name]), {"text": "x"})
            self.assertIn(response.status_code, (302, 403))
        self.assertEqual(Task.objects.get(pk=task.pk).status, Task.REVIEW)
        task_services.transition(self.manager, task.pk, "accept")     # постановщик принимает

    def test_responsible_cannot_remove_creators_review(self):
        task = self.order_task(self.order, self.keeper, actor=self.manager, requires_review=True)
        changes = task_services.TaskChanges(title=task.title, description="", due_at=None, priority="normal",
                                            requires_review=False)
        with self.assertRaises(TaskForbidden):
            task_services.update_task(self.manager2, task.pk, task.version, changes)
        self.assertTrue(Task.objects.get(pk=task.pk).requires_review)

    def test_taking_the_task_over_does_not_drop_the_review(self):
        task = self.order_task(self.order, self.keeper, actor=self.manager, requires_review=True)
        task_services.reassign(self.manager2, task.pk, task.version, self.manager2, "Сделаю сам")
        task_services.transition(self.manager2, task.pk, "start")
        with self.assertRaises(TaskStateError):         # «Завершить» без проверки недоступно
            task_services.transition(self.manager2, task.pk, "complete", "Готово")
        task_services.transition(self.manager2, task.pk, "submit", "Готово")
        with self.assertRaises(TaskForbidden):
            task_services.transition(self.manager2, task.pk, "accept")
        task_services.transition(self.manager, task.pk, "accept")
