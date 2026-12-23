"""Одновременные операции с заказом — только PostgreSQL, отдельные соединения.

run_overlapping доказывает пересечение: первая операция останавливается, уже держа свои
блокировки, вторая встаёт в ожидание (видно по pg_stat_activity), затем первая продолжается.
Точки остановки: payment.for_order — начало работ прочитало оплату, но ещё ничего не записало;
finance.lock_invoices — операция с платежом держит кассы и счета, но ещё не записала.
"""
from unittest import skipUnless

from django.contrib.messages import get_messages
from django.db import IntegrityError, connection
from django.db.models import ProtectedError
from django.test import Client, TransactionTestCase
from django.urls import reverse

from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import Organization
from apps.finance import refunds
from apps.finance import refunds as finance_refunds
from apps.finance import services as finance
from apps.finance.services import PaymentError
from apps.finance.models import Account, Payment
from apps.sales.models import Invoice
from apps.tasks import services as task_services
from apps.tasks.models import Task, TaskEvent
from apps.tasks.services import TaskError, TaskForbidden, TaskNotFound, TaskStateError

from . import payment, services
from .models import Order, OrderEvent, OrderInvoice
from .services import OrderConflict, OrderError, OrderForbidden, OrderPaymentError, OrderStateError
from .testing import OrderWorld

POSTGRES = connection.vendor == "postgresql"
READ_PAYMENT = (payment, "for_order")
MONEY_LOCKED = (finance, "lock_invoices")
TOUCH = (services, "_touch")


@skipUnless(POSTGRES, "блокировки строк проверяются только на PostgreSQL")
class ConcurrentBase(OrderWorld, ConcurrencyMixin, TransactionTestCase):
    def setUp(self):
        self.make_orders()

    def start(self, order, actor=None):
        return lambda: services.transition(actor or self.manager, order.pk, "start")

    def take(self, task, actor=None):
        return lambda: task_services.transition(actor or self.keeper, task.pk, "start")

    def started(self, order):
        return OrderEvent.objects.filter(order=order, action=OrderEvent.STARTED).count()

    def state(self, task):
        return Task.objects.get(pk=task.pk).status


class StartAgainstMoneyTests(ConcurrentBase):
    """Между проверкой оплаты и записью начала работ оплата измениться не может."""

    def money_changes(self, order):
        """(название, операция, отнимает ли оплату): все пути изменения оплаты заказа."""
        other = self.new_invoice()

        def fresh():
            return Payment.objects.get(pk=order.paid_by.pk)

        def move():
            payment_row = fresh()
            payment_row.invoice = other
            payment_row.save()

        return [
            ("снятие с проведения", lambda: fresh().unpost()),
            ("удаление", lambda: fresh().delete()),
            ("перенос на другой счёт", move),
            ("массовое снятие", lambda: Payment.objects.filter(pk=order.paid_by.pk).update(status="draft")),
        ]

    def test_start_first_money_change_waits(self):
        for index in range(4):
            order = self.linked_order(paid=10)
            title, change = self.money_changes(order)[index]
            with self.subTest(title):
                results = self.run_overlapping(self.start(order), change, pause_on=READ_PAYMENT)
                self.assertEqual(results, [None, None])
                self.assertEqual((self.status(order), self.started(order)), (Order.IN_PROGRESS, 1))
                self.assertFalse(payment.for_order(order).ok)       # оплату сняли после начала — история прежняя

    def test_money_change_first_start_waits_and_is_refused(self):
        for index in range(4):
            order = self.linked_order(paid=10)
            title, change = self.money_changes(order)[index]
            with self.subTest(title):
                results = self.run_overlapping(change, self.start(order), pause_on=MONEY_LOCKED)
                self.assertIsNone(results[0])
                self.assertIsInstance(results[1], OrderPaymentError)
                self.assertEqual((self.status(order), self.started(order)), (Order.NEW, 0))

    def test_posting_first_start_waits_and_succeeds(self):
        order = self.linked_order()
        draft = self.pay(order.invoice, 10, post=False)
        results = self.run_overlapping(lambda: Payment.objects.get(pk=draft.pk).post(), self.start(order),
                                       pause_on=MONEY_LOCKED)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.status(order), Order.IN_PROGRESS)

    def test_refund_first_start_waits_and_is_refused(self):
        order = self.linked_order(paid=10)
        refund = self.refund(10, (order.paid_by, 10), post=False)
        results = self.run_overlapping(lambda: Payment.objects.get(pk=refund.pk).post(), self.start(order),
                                       pause_on=MONEY_LOCKED)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderPaymentError)
        self.assertEqual(self.started(order), 0)

    def test_start_first_refund_waits(self):
        """Возврат держит исходную оплату — её держит и начало работ."""
        order = self.linked_order(paid=10)
        refund = self.refund(10, (order.paid_by, 10), post=False)
        results = self.run_overlapping(self.start(order), lambda: Payment.objects.get(pk=refund.pk).post(),
                                       pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.status(order), payment.for_order(order).ok), (Order.IN_PROGRESS, False))

    def test_old_payment_from_the_account_of_another_organization(self):
        """Старый платёж с чужой кассой (такие снимают с проведения): его задерживает строка счёта."""
        order = self.linked_order(paid=10)
        org2 = Organization.objects.create(name="Вторая")
        foreign = Account.objects.create(organization=org2, name="Чужая касса")
        with connection.cursor() as cursor:
            cursor.execute("UPDATE finance_payment SET account_id = %s WHERE id = %s", [foreign.pk, order.paid_by.pk])
        unpost = lambda: Payment.objects.get(pk=order.paid_by.pk).unpost()  # noqa: E731
        results = self.run_overlapping(self.start(order), unpost, pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.started(order), 1)

    def test_task_start_first_unposting_waits(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(self.take(work), lambda: Payment.objects.get(pk=order.paid_by.pk).unpost(),
                                       pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.state(work), self.status(order)), (Task.IN_PROGRESS, Order.IN_PROGRESS))

    def test_unposting_first_task_start_is_refused(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(lambda: Payment.objects.get(pk=order.paid_by.pk).unpost(), self.take(work),
                                       pause_on=MONEY_LOCKED)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskStateError)
        self.assertEqual((self.state(work), self.status(order), self.started(order)), (Task.NEW, Order.NEW, 0))
        self.assertFalse(TaskEvent.objects.filter(task=work, action=TaskEvent.STARTED).exists())

    def test_storm_has_no_deadlocks(self):
        """Старты, проведения, возвраты и отнесение возвратов одновременно: ни взаимной
        блокировки, ни ошибок сверх обычных отказов."""
        for round_number in range(4):
            order = self.linked_order(paid=10)
            first, second = self.order_task(order), self.order_task(order, self.manager2)
            refund = self.refund(1, post=False)
            old = self.old_refund(1) if round_number % 2 else None

            def repost():
                row = Payment.objects.get(pk=order.paid_by.pk)
                row.unpost()
                row.post()

            results = self.run_together(
                self.take(first), self.take(second, self.manager2), self.start(order), repost,
                lambda: Payment.objects.get(pk=refund.pk).post(),
                lambda: refunds.allocate(refund.pk, [(order.paid_by.pk, 1)]) and None,
                lambda: old and refunds.allocate(old.pk, [(order.paid_by.pk, 1)]) and None,
                lambda: services.add_comment(self.manager, order.pk, "Параллельно"),
            )
            for result in results:
                self.assertTrue(result is None or isinstance(result, (TaskStateError, OrderPaymentError, PaymentError)),
                                repr(result))
            self.assertEqual(finance_refunds.problems(), [])
            taken = Task.objects.filter(order=order, status=Task.IN_PROGRESS).count()
            self.assertEqual(self.status(order) == Order.IN_PROGRESS, self.started(order) == 1)
            if taken:
                self.assertEqual(self.started(order), 1)


class StartTests(ConcurrentBase):
    def test_two_starts_give_one_event(self):
        order = self.linked_order(paid=10)
        results = self.run_overlapping(self.start(order), self.start(order, self.admin), pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.started(order), 1)

    def test_two_tasks_taken_at_once_start_the_order_once(self):
        order = self.linked_order(paid=10)
        first, second = self.order_task(order), self.order_task(order, self.manager2)
        results = self.run_overlapping(self.take(first), self.take(second, self.manager2), pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.state(first), self.state(second), self.started(order)),
                         (Task.IN_PROGRESS, Task.IN_PROGRESS, 1))

    def test_one_task_is_taken_by_one_employee(self):
        """Двое нажали «Взять в работу»: второй — не исполнитель и задачу не перехватывает."""
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(self.take(work), self.take(work, self.admin), pause_on=READ_PAYMENT)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskForbidden)
        self.assertEqual([e.author for e in TaskEvent.objects.filter(task=work, action=TaskEvent.STARTED)],
                         [self.keeper])

    def test_double_click_of_the_executor(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(self.take(work), self.take(work), pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual(TaskEvent.objects.filter(task=work, action=TaskEvent.STARTED).count(), 1)

    def test_reassignment_first_old_executor_cannot_take(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(
            lambda: task_services.reassign(self.manager, work.pk, work.version, self.manager2, "Отпуск"),
            self.take(work), pause_on=(task_services, "_touch"))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskNotFound)
        self.assertEqual((self.state(work), self.started(order)), (Task.NEW, 0))

    def test_cancel_first_then_task_start_is_refused(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(lambda: services.transition(self.manager, order.pk, "cancel", "Отказ"),
                                       self.take(work), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskStateError)
        self.assertEqual((self.status(order), self.state(work)), (Order.CANCELLED, Task.NEW))

    def test_task_start_first_then_cancel_keeps_the_task(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        results = self.run_overlapping(
            self.take(work), lambda: services.transition(self.manager, order.pk, "cancel", "Отказ"),
            pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.status(order), self.state(work)), (Order.CANCELLED, Task.IN_PROGRESS))

    def test_responsible_changed_first_old_one_cannot_start(self):
        order = self.linked_order(paid=10)
        results = self.run_overlapping(
            lambda: services.set_responsible(self.manager, order.pk, self.manager2, "Отпуск"), self.start(order),
            pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderForbidden)
        self.assertEqual(self.status(order), Order.NEW)


class ReviewTests(ConcurrentBase):
    """Постановщик и ответственный за заказ проверяют и передают одну задачу одновременно."""

    def setUp(self):
        super().setUp()
        self.order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)
        self.task = self.order_task(self.order, self.keeper, actor=self.manager, requires_review=True)

    def submitted(self):
        task_services.transition(self.keeper, self.task.pk, "start")
        task_services.transition(self.keeper, self.task.pk, "submit", "Готово")

    def test_two_reviewers_accept_at_once(self):
        self.submitted()
        results = self.run_overlapping(lambda: task_services.transition(self.manager, self.task.pk, "accept"),
                                       lambda: task_services.transition(self.manager2, self.task.pk, "accept"),
                                       pause_on=(task_services, "_touch"))
        self.assertEqual(results, [None, None])
        self.assertEqual(TaskEvent.objects.filter(task=self.task, action=TaskEvent.ACCEPTED).count(), 1)

    def test_accept_against_return(self):
        self.submitted()
        results = self.run_overlapping(lambda: task_services.transition(self.manager2, self.task.pk, "return", "Ещё"),
                                       lambda: task_services.transition(self.manager, self.task.pk, "accept"),
                                       pause_on=(task_services, "_touch"))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskStateError)
        self.assertEqual(Task.objects.get(pk=self.task.pk).status, Task.IN_PROGRESS)

    def test_two_handovers_from_one_page(self):
        version = Task.objects.get(pk=self.task.pk).version
        results = self.run_overlapping(
            lambda: task_services.reassign(self.manager, self.task.pk, version, self.manager2, "Сам"),
            lambda: task_services.reassign(self.manager2, self.task.pk, version, self.admin, "Админу"),
            pause_on=(task_services, "_touch"))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], task_services.TaskConflict)
        self.assertEqual(Task.objects.get(pk=self.task.pk).assignee, self.manager2)
        self.assertEqual(TaskEvent.objects.filter(task=self.task, action=TaskEvent.REASSIGNED).count(), 1)


class CompletionTests(ConcurrentBase):
    def setUp(self):
        super().setUp()
        self.order = self.linked_order(paid=10)
        services.transition(self.manager, self.order.pk, "start")

    def complete(self):
        services.transition(self.manager, self.order.pk, "complete")

    def test_new_work_task_waits_for_completion_and_is_refused(self):
        results = self.run_overlapping(self.complete, lambda: self.order_task(self.order), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskError)
        self.assertFalse(Task.objects.filter(order=self.order).exists())

    def test_completion_waits_for_new_work_task_and_is_refused(self):
        results = self.run_overlapping(lambda: self.order_task(self.order), self.complete,
                                       pause_on=(task_services, "_notify"))
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderStateError)
        self.assertEqual(self.status(self.order), Order.IN_PROGRESS)

    def test_reopened_task_against_completion(self):
        work = self.order_task(self.order)
        task_services.transition(self.keeper, work.pk, "start")
        task_services.transition(self.keeper, work.pk, "complete", "Готово")
        reopen = lambda: task_services.transition(self.manager, work.pk, "reopen", "Доделать")  # noqa: E731
        results = self.run_overlapping(reopen, self.complete, pause_on=READ_PAYMENT)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderStateError)
        self.assertEqual((self.status(self.order), self.state(work)), (Order.IN_PROGRESS, Task.IN_PROGRESS))
        task_services.transition(self.keeper, work.pk, "complete", "Доделал")
        results = self.run_overlapping(self.complete, reopen, pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], TaskStateError)
        self.assertEqual((self.status(self.order), self.state(work)), (Order.DONE, Task.DONE))


class LinkTests(ConcurrentBase):
    def link(self, order, invoice):
        return lambda: services.link_invoice(self.admin, order.pk, invoice.pk)

    def test_one_invoice_two_orders(self):
        first, second, invoice = self.new_order(), self.new_order(), self.new_invoice()
        results = self.run_overlapping(self.link(first, invoice), self.link(second, invoice), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderError)
        self.assertEqual(OrderInvoice.objects.get(invoice=invoice).order, first)

    def test_old_refund_allocated_first_then_start(self):
        """Разбор старого возврата одновременно с началом: начало ждёт и видит итог разбора."""
        order = self.linked_order(paid=100)
        old = self.old_refund(30)
        results = self.run_overlapping(lambda: refunds.allocate(old.pk, [(order.paid_by.pk, 30)]) and None,
                                       self.start(order), pause_on=MONEY_LOCKED)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.status(order), payment.for_order(order).left), (Order.IN_PROGRESS, 70))

    def test_start_first_then_old_refund_allocation(self):
        order = self.linked_order(paid=100)
        old = self.old_refund(30)
        results = self.run_overlapping(self.start(order),
                                       lambda: refunds.allocate(old.pk, [(order.paid_by.pk, 30)]) and None,
                                       pause_on=READ_PAYMENT)
        self.assertIsInstance(results[0], OrderPaymentError)        # прочитал неразобранный возврат
        self.assertIsNone(results[1])
        self.assertEqual(self.status(order), Order.NEW)
        self.start(order)()

    def test_refund_of_the_second_order_does_not_wait_for_the_first(self):
        """Возвраты по оплате другого заказа того же клиента: начало первого ждёт только свои оплаты и кассы."""
        first, second = self.linked_order(paid=100), self.linked_order(paid=100)
        refund = self.refund(100, (second.paid_by, 100), post=False)
        results = self.run_overlapping(self.start(first), lambda: Payment.objects.get(pk=refund.pk).post(),
                                       pause_on=READ_PAYMENT)
        self.assertEqual(results, [None, None])
        both = payment.for_orders([first, second])
        self.assertEqual((both[first.pk].left, both[second.pk].left), (100, 0))

    def change_client(self, invoice):
        def change():
            row = Invoice.objects.get(pk=invoice.pk)
            row.customer = self.client_b
            row.save()
        return change

    def test_link_first_then_client_of_the_invoice(self):
        order, invoice = self.new_order(), self.new_invoice()
        results = self.run_overlapping(self.link(order, invoice), self.change_client(invoice), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIn("связан с заказом", str(results[1]))
        invoice.refresh_from_db()
        self.assertEqual(invoice.customer, self.client_a)

    def test_client_of_the_invoice_first_then_link(self):
        order, invoice = self.new_order(), self.new_invoice()
        results = self.run_overlapping(self.change_client(invoice), self.link(order, invoice),
                                       pause_on=(Invoice, "_linked_order_error"))
        self.assertIsNone(results[0])
        self.assertIn("должны совпадать", results[1].message)
        self.assertFalse(OrderInvoice.objects.exists())

    def test_parties_of_the_order_first_then_link(self):
        order, invoice = self.new_order(), self.new_invoice()
        results = self.run_overlapping(
            lambda: services.update_order(self.manager, order.pk, 1, self.data(customer=self.client_b)),
            self.link(order, invoice), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIn("должны совпадать", results[1].message)

    def test_link_first_then_parties_of_the_order(self):
        order, invoice = self.new_order(), self.new_invoice()
        results = self.run_overlapping(
            self.link(order, invoice),
            lambda: services.update_order(self.manager, order.pk, 1, self.data(customer=self.client_b)),
            pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderConflict)
        order.refresh_from_db()
        self.assertEqual(order.customer, self.client_a)

    def test_invoice_delete_waits_for_link_and_is_refused(self):
        """Удаление из карточки и отмеченных: понятный отказ (связь появилась уже после его проверок), не 500."""
        client = Client()
        client.force_login(self.manager)
        for name, data in (("invoice_delete", {}), ("invoice_bulk_delete", {"ids": "pk"})):
            order, invoice = self.new_order(), self.new_invoice()
            url = reverse(name, args=[] if data else [invoice.pk])
            data = {key: [invoice.pk] for key in data}
            responses = []
            with self.subTest(name):
                results = self.run_overlapping(self.link(order, invoice),
                                               lambda: responses.append(client.post(url, data)), pause_on=TOUCH)
                self.assertEqual(results, [None, None])
                self.assertEqual(responses[0].status_code, 302)
                self.assertRegex(" ".join(str(m) for m in get_messages(responses[0].wsgi_request)),
                                 "Удаление сч(ёта|етов) невозможно")
                self.assertEqual(OrderInvoice.objects.get(invoice=invoice).order, order)
                self.assertTrue(invoice.lines.exists())

    def test_unlink_waits_for_start_and_is_refused(self):
        order = self.linked_order(paid=10)
        results = self.run_overlapping(
            self.start(order), lambda: services.unlink_invoice(self.manager, order.pk, order.invoice.pk),
            pause_on=READ_PAYMENT)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderStateError)
        self.assertTrue(order.invoice_links.exists())

    def test_start_waits_for_unlink_and_is_refused(self):
        order = self.linked_order(paid=10)
        results = self.run_overlapping(
            lambda: services.unlink_invoice(self.manager, order.pk, order.invoice.pk), self.start(order),
            pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderPaymentError)


class FormTests(ConcurrentBase):
    def test_two_stale_edits(self):
        order = self.new_order()
        results = self.run_overlapping(
            lambda: services.update_order(self.manager, order.pk, 1, self.data(title="Первая")),
            lambda: services.update_order(self.admin, order.pk, 1, self.data(title="Вторая")), pause_on=TOUCH)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], OrderConflict)
        order.refresh_from_db()
        self.assertEqual((order.title, order.version), ("Первая", 2))

    def same_form(self, url, data):
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(self.manager)
        responses = {}

        def post(index):
            responses[index] = clients[index].post(url, data)

        return post, responses

    def test_same_form_creates_one_order(self):
        post, responses = self.same_form(reverse("order_create"), {
            "title": "Один заказ", "customer": self.client_a.pk, "organization": self.org.pk,
            "responsible": self.manager.pk, "lines-TOTAL_FORMS": 0, "lines-INITIAL_FORMS": 0, "submit_token": "same"})
        results = self.run_overlapping(lambda: post(0), lambda: post(1), pause_on=(services, "_write_lines"))
        self.assertEqual(results, [None, None])
        order = Order.objects.get()
        url = reverse("order_detail", args=[order.pk])
        self.assertEqual([responses[0]["Location"], responses[1]["Location"]], [url, url])
        self.assertEqual(OrderEvent.objects.filter(action=OrderEvent.CREATED).count(), 1)

    def test_same_form_creates_one_order_task(self):
        order = self.new_order()
        post, responses = self.same_form(reverse("task_create"), {
            "title": "Одна задача", "assignee": self.keeper.pk, "priority": "normal", "order_pk": order.pk,
            "is_work": "1", "submit_token": "same"})
        results = self.run_overlapping(lambda: post(0), lambda: post(1), pause_on=(task_services, "_notify"))
        self.assertEqual(results, [None, None])
        task = Task.objects.get(order=order)
        url = reverse("task_detail", args=[task.pk])
        self.assertEqual([responses[0]["Location"], responses[1]["Location"]], [url, url])

    def test_parallel_orders_get_different_numbers(self):
        results = self.run_together(*[lambda: self.new_order() for _ in range(4)])
        self.assertEqual(results, [None] * 4)
        self.assertEqual(Order.objects.values("number").distinct().count(), 4)

    def test_condition_marked_twice_gives_one_event(self):
        order = self.new_order(condition="Счёт в банке")
        mark = lambda: services.mark_condition(self.manager, order.pk, True)  # noqa: E731
        results = self.run_overlapping(mark, mark, pause_on=TOUCH)
        self.assertEqual(results, [None, None])
        self.assertEqual(OrderEvent.objects.filter(order=order, action=OrderEvent.CONDITION_DONE).count(), 1)
