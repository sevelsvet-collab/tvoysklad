"""Заказ покупателя: модель, права, оплата, состояния, задачи — вызовами операций services.

Экраны и прямые запросы — tests_views.py, гонки — tests_concurrency.py, браузер — tests_browser.py.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, models, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from apps.core.models import Organization
from apps.finance import refunds
from apps.finance.models import Account, AccountCorrection, Payment, SettlementCorrection
from apps.finance.refunds import RefundError
from apps.partners.models import Counterparty
from apps.sales.models import Invoice
from apps.tasks import services as task_services
from apps.tasks.access import Viewer
from apps.tasks.models import Notification, Task, TaskEvent, TaskIntegrityError
from apps.tasks.services import TaskError, TaskForbidden, TaskNotFound, TaskStateError

from . import access, payment, services
from .models import Order, OrderEvent, OrderIntegrityError, OrderInvoice, OrderLine, lines_total
from .services import OrderConflict, OrderError, OrderForbidden, OrderPaymentError, OrderStateError
from .testing import OrderWorld, money_state


class OrderTestCase(OrderWorld, TestCase):
    def setUp(self):
        self.make_orders()

    def events(self, order, action):
        return list(OrderEvent.objects.filter(order=order, action=action))

    def start(self, order, actor=None):
        return services.transition(actor or self.manager, order.pk, "start")

    def task_do(self, actor, task, name, text=""):
        return task_services.transition(actor, task.pk, name, text)

    def task_status(self, task):
        return Task.objects.get(pk=task.pk).status

    def assertCannotStart(self, order, fragment="", actor=None):
        state = (self.status(order), OrderEvent.objects.count(), money_state())
        with self.assertRaises(OrderPaymentError) as caught:
            self.start(order, actor)
        self.assertIn(fragment, caught.exception.message)
        self.assertEqual((self.status(order), OrderEvent.objects.count(), money_state()), state)
        return caught.exception.message


class ProcessTests(OrderTestCase):
    """Процессы владельца от начала до конца."""

    def test_process_a_needs_prepayment_then_work_and_review(self):
        money = money_state()
        order = self.new_order(title="Касса с ФН", description="Розница, одна точка", responsible=self.manager)
        talk = self.order_task(order, self.manager2, work=False, title="Уточнить модель кассы")
        self.assertEqual(money_state(), money)                  # заказ и задача учёт не трогают
        self.task_do(self.manager2, talk, "start")              # подготовка оплаты не ждёт
        self.task_do(self.manager2, talk, "complete", "Модель согласована")
        services.transition(self.manager, order.pk, "agree")
        services.transition(self.manager, order.pk, "ready")    # «Готов к работе» оплату не заменяет
        work = self.order_task(order, self.keeper, requires_review=True, title="Зарегистрировать кассу")
        with self.assertRaises(TaskStateError) as caught:
            self.task_do(self.keeper, work, "start")
        self.assertIn("оплата заказа не подтверждена", str(caught.exception))
        self.assertEqual((self.task_status(work), self.status(order)), (Task.NEW, Order.READY))

        invoice = self.new_invoice(self.client_a, 30000)
        services.link_invoice(self.manager, order.pk, invoice.pk)
        self.pay(invoice, "5000")                               # частичная предоплата
        self.task_do(self.keeper, work, "start")
        self.assertEqual((self.task_status(work), self.status(order)), (Task.IN_PROGRESS, Order.IN_PROGRESS))
        self.task_do(self.keeper, work, "submit", "Касса зарегистрирована")
        self.task_do(self.manager, work, "accept")
        self.assertEqual(self.status(order), Order.IN_PROGRESS)     # завершение задачи заказ не завершает
        services.transition(self.manager, order.pk, "complete")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.DONE)
        invoice.refresh_from_db()
        self.assertEqual((invoice.paid_amount, invoice.payment_status), (Decimal("5000.00"), "partial"))
        started = self.events(order, OrderEvent.STARTED)
        self.assertEqual([(e.author, e.task) for e in started], [(self.keeper, work)])

    def test_process_b_bank_reminder_never_blocks(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        order = self.linked_order(paid=1, condition="Клиент открывает счёт в банке", condition_owner=self.manager2,
                                  condition_due=yesterday)
        self.assertTrue(order.condition_open and order.condition_overdue)
        work = self.order_task(order)
        self.task_do(self.keeper, work, "start")
        self.task_do(self.keeper, work, "complete", "Готово")
        services.transition(self.manager, order.pk, "complete")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.DONE)
        self.assertTrue(order.condition_open)                   # невыполненное остаётся видно
        services.mark_condition(self.manager2, order.pk, True)  # отметить можно и после завершения
        order.refresh_from_db()
        self.assertEqual((order.condition_open, order.condition_done_by), (False, self.manager2))


class CreateTests(OrderTestCase):
    def test_author_responsible_number_event_and_notice(self):
        order = self.new_order(self.admin, responsible=self.manager)
        self.assertEqual((order.author, order.responsible, order.status), (self.admin, self.manager, Order.NEW))
        self.assertTrue(order.number)
        self.assertEqual(order.date, timezone.localdate())
        event, = self.events(order, OrderEvent.CREATED)
        self.assertEqual((event.author, event.new_user), (self.admin, self.manager))
        self.assertEqual(list(Notification.objects.filter(order_event=event).values_list("recipient", flat=True)),
                         [self.manager.pk])
        other = self.new_order(self.admin, responsible=self.manager)
        self.assertNotEqual(other.number, order.number)

    def test_author_of_own_order_gets_no_notice(self):
        self.new_order(self.manager, responsible=self.manager)
        self.assertFalse(Notification.objects.filter(order_event__isnull=False).exists())

    def test_without_lines_and_with_unknown_price(self):
        empty = self.new_order()
        self.assertEqual(empty.lines.count(), 0)
        order = self.new_order(lines=[(self.product, Decimal("2"), None), (self.product, Decimal("1.5"), Decimal("10")),
                                      (self.product, Decimal("3"), Decimal("0"))])
        lines = list(order.lines.all())
        self.assertEqual([line.price for line in lines], [None, Decimal("10.00"), Decimal("0.00")])
        self.assertEqual([line.total for line in lines], [None, Decimal("15.00"), Decimal("0.00")])
        self.assertEqual(lines_total(lines), (Decimal("15.00"), True))
        self.assertEqual(lines_total(lines[1:]), (Decimal("15.00"), False))     # ноль — согласованная цена

    def test_preliminary_total_changes_no_money_and_no_stock(self):
        before = money_state()
        order = self.new_order(lines=[(self.product, Decimal("5"), Decimal("1000"))])
        services.transition(self.manager, order.pk, "ready")
        services.update_order(self.manager, order.pk, order.version + 1,
                              self.data(lines=[(self.product, Decimal("6"), None)]))
        self.assertEqual(money_state(), before)
        self.assertFalse(payment.for_order(order).ok)

    def test_bad_values_refused(self):
        bad = (
            dict(title="   "), dict(title="я" * 201), dict(customer=None), dict(organization=None),
            dict(customer=self.supplier), dict(responsible=None), dict(responsible=self.keeper),
            dict(responsible=self.accountant), dict(next_action_date=timezone.localdate()),
            dict(condition="Банк", condition_owner=self.keeper),
            dict(lines=[(self.product, Decimal("0"), None)]), dict(lines=[(self.product, Decimal("1"), Decimal("-1"))]),
            dict(lines=[(self.product, Decimal("1"), None)] * 101),
        )
        for values in bad:
            with self.assertRaises(OrderError, msg=values):
                self.new_order(**values)
        self.client_b.is_active = False
        self.client_b.save()
        with self.assertRaises(OrderError):
            self.new_order(customer=self.client_b)
        closed = Organization.objects.create(name="Закрытая", is_active=False)
        with self.assertRaises(OrderError):
            self.new_order(organization=closed)
        self.manager2.is_active = False
        self.manager2.save()
        with self.assertRaises(OrderError):
            self.new_order(responsible=self.manager2)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(OrderEvent.objects.exists())

    def test_condition_owner_defaults_to_responsible(self):
        order = self.new_order(self.admin, responsible=self.manager, condition="Счёт в банке")
        self.assertEqual(order.condition_owner, self.manager)
        self.assertEqual(self.new_order(condition="").condition_owner, None)

    def test_author_order_and_history_are_protected(self):
        order = self.new_order()
        order.author = self.admin
        with self.assertRaises(OrderIntegrityError):
            order.save()
        with self.assertRaises(OrderIntegrityError):
            Order.objects.filter(pk=order.pk).update(author=self.admin)
        with self.assertRaises(OrderIntegrityError):
            order.delete()
        with self.assertRaises(OrderIntegrityError):
            Order.objects.all().delete()
        event = self.events(order, OrderEvent.CREATED)[0]
        event.text = "переписано"
        with self.assertRaises(TaskIntegrityError):
            event.save()
        with self.assertRaises(TaskIntegrityError):
            event.delete()
        with self.assertRaises(TaskIntegrityError):
            OrderEvent.objects.all().delete()
        with self.assertRaises(TaskIntegrityError):
            OrderEvent.objects.update(text="переписано")

    def test_database_constraints(self):
        order = self.new_order()
        for values in (dict(quantity=Decimal("0"), price=None), dict(quantity=Decimal("1"), price=Decimal("-1"))):
            with self.assertRaises(IntegrityError), transaction.atomic():
                OrderLine.objects.create(order=order, product=self.product, **values)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=order.pk).update(status="paid")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.filter(pk=order.pk).update(condition="", condition_due=timezone.localdate())
        invoice = self.new_invoice()
        OrderInvoice.objects.create(order=order, invoice=invoice, added_by=self.manager)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OrderInvoice.objects.create(order=self.new_order(), invoice=invoice, added_by=self.manager)


class RightsTests(OrderTestCase):
    def test_only_admin_and_manager_open_orders(self):
        for user, expected in ((self.admin, True), (self.boss, True), (self.manager, True), (self.manager2, True),
                               (self.keeper, False), (self.accountant, False), (self.nobody, False)):
            self.assertEqual(access.can_open(Viewer(user)), expected, user.username)

    def test_closed_roles_cannot_do_anything(self):
        order = self.linked_order(paid=10)
        calls = (
            lambda user: services.create_order(user, self.data()),
            lambda user: services.update_order(user, order.pk, order.version, self.data(title="Взлом")),
            lambda user: services.set_responsible(user, order.pk, self.manager2, "x"),
            lambda user: services.transition(user, order.pk, "start"),
            lambda user: services.link_invoice(user, order.pk, order.invoice.pk),
            lambda user: services.unlink_invoice(user, order.pk, order.invoice.pk),
            lambda user: services.mark_condition(user, order.pk, True),
            lambda user: services.add_comment(user, order.pk, "x"),
        )
        before = (list(Order.objects.values()), OrderEvent.objects.count())
        for user in (self.keeper, self.accountant, self.nobody):
            for number, call in enumerate(calls):
                with self.assertRaises(OrderForbidden, msg=f"{user.username}: {number}"):
                    call(user)
        self.assertEqual((list(Order.objects.values()), OrderEvent.objects.count()), before)

    def test_other_manager_reads_and_comments_but_does_not_manage(self):
        order = self.linked_order(paid=10)
        other = self.new_invoice()
        for call in (
            lambda: services.update_order(self.manager2, order.pk, order.version, self.data(title="Чужой")),
            lambda: services.set_responsible(self.manager2, order.pk, self.manager2, "Забираю"),
            lambda: services.transition(self.manager2, order.pk, "start"),
            lambda: services.transition(self.manager2, order.pk, "cancel", "x"),
            lambda: services.link_invoice(self.manager2, order.pk, other.pk),
            lambda: services.unlink_invoice(self.manager2, order.pk, order.invoice.pk),
        ):
            with self.assertRaises(OrderForbidden):
                call()
        services.add_comment(self.manager2, order.pk, "Клиент звонил")
        self.assertEqual(self.status(order), Order.NEW)

    def test_lost_role_closes_order_even_for_author_and_responsible(self):
        order = self.linked_order(paid=10)
        self.manager.groups.clear()
        manager = type(self.manager).objects.get(pk=self.manager.pk)
        with self.assertRaises(OrderForbidden):
            self.start(order, manager)
        self.assertFalse(access.is_order_staff(manager))
        self.start(order, self.admin)

    def test_responsible_change_is_recorded_and_moves_the_rights(self):
        order = self.linked_order(paid=10)
        with self.assertRaises(OrderError):
            services.set_responsible(self.manager, order.pk, self.manager2, "  ")
        with self.assertRaises(OrderError):
            services.set_responsible(self.manager, order.pk, self.keeper, "x")
        services.set_responsible(self.manager, order.pk, self.manager2, "Отпуск")
        event, = self.events(order, OrderEvent.RESPONSIBLE)
        self.assertEqual((event.author, event.old_user, event.new_user, event.text),
                         (self.manager, self.manager, self.manager2, "Отпуск"))
        self.assertEqual(set(Notification.objects.filter(order_event=event).values_list("recipient", flat=True)),
                         {self.manager2.pk})
        with self.assertRaises(OrderForbidden):
            self.start(order, self.manager)
        self.start(order, self.manager2)
        order.refresh_from_db()
        self.assertEqual((order.author, order.responsible), (self.manager, self.manager2))
        self.assertEqual(services.set_responsible(self.admin, order.pk, self.manager2, ""), (order, False))

    def test_notice_about_order_is_visible_only_while_orders_are_open(self):
        order = self.new_order(self.admin, responsible=self.manager2)
        self.assertEqual(task_services.visible_notifications(Viewer(self.manager2)).count(), 1)
        self.manager2.groups.set([self.groups["Кладовщик"]])
        user = type(self.manager2).objects.get(pk=self.manager2.pk)
        self.assertEqual(task_services.visible_notifications(Viewer(user)).count(), 0)
        self.assertEqual(Notification.objects.filter(order_event__order=order).count(), 1)


class EditTests(OrderTestCase):
    def test_stale_form_is_refused_and_unchanged_form_writes_nothing(self):
        order = self.new_order()
        services.update_order(self.manager, order.pk, 1, self.data(title="Первая"))
        with self.assertRaises(OrderConflict):
            services.update_order(self.admin, order.pk, 1, self.data(title="Вторая"))
        order.refresh_from_db()
        self.assertEqual((order.title, order.version), ("Первая", 2))
        events = OrderEvent.objects.count()
        self.assertEqual(services.update_order(self.manager, order.pk, 2, self.data(title="Первая"))[1], False)
        self.assertEqual(OrderEvent.objects.count(), events)

    def test_every_change_is_in_history(self):
        today = timezone.localdate()
        order = self.new_order(lines=[(self.product, Decimal("1"), None)])
        services.update_order(self.manager, order.pk, 1, self.data(
            title="Новое название", desired_date=today, next_action="Позвонить", next_action_date=today,
            customer=self.client_b, condition="Счёт в банке", lines=[(self.product, Decimal("2"), Decimal("7"))]))
        self.assertEqual({e.field for e in self.events(order, OrderEvent.EDITED)},
                         {"Название", "Желаемый срок", "Следующее действие", "Дата следующего действия"})
        parties, = self.events(order, OrderEvent.PARTIES)
        self.assertIn("Клиент А", parties.old_value)
        self.assertIn("Клиент Б", parties.new_value)
        lines, = self.events(order, OrderEvent.LINES)
        self.assertIn("цена не согласована", lines.old_value)
        self.assertIn("по 7.00", lines.new_value)
        condition, = self.events(order, OrderEvent.CONDITION)
        self.assertEqual((condition.new_value, condition.new_user), ("Счёт в банке", self.manager))

    def test_parties_are_fixed_by_links_and_by_started_work(self):
        order = self.linked_order()
        with self.assertRaises(OrderError):
            services.update_order(self.manager, order.pk, 2, self.data(customer=self.client_b))
        services.unlink_invoice(self.manager, order.pk, order.invoice.pk)
        order.refresh_from_db()
        services.update_order(self.manager, order.pk, order.version, self.data(customer=self.client_b))
        started = self.linked_order(paid=10)
        self.start(started)
        started.refresh_from_db()
        with self.assertRaises(OrderError):
            services.update_order(self.manager, started.pk, started.version, self.data(customer=self.client_b))
        started.refresh_from_db()
        self.assertEqual(started.customer, self.client_a)

    def test_archived_parties_of_existing_order_do_not_prevent_editing(self):
        order = self.new_order()
        Counterparty.objects.filter(pk=self.client_a.pk).update(is_active=False)
        self.assertTrue(services.update_order(self.manager, order.pk, 1, self.data(title="Правка"))[1])

    def test_closed_order_is_not_edited(self):
        order = self.new_order()
        services.transition(self.manager, order.pk, "cancel", "Передумали")
        order.refresh_from_db()
        with self.assertRaises(OrderStateError):
            services.update_order(self.manager, order.pk, order.version, self.data(title="Правка"))


class ConditionTests(OrderTestCase):
    def make(self, **values):
        return self.new_order(condition="Открыть счёт", condition_owner=self.manager2, **values)

    def test_who_marks_and_history(self):
        order = self.make()
        for user in (self.manager2, self.manager, self.admin):
            services.mark_condition(user, order.pk, True)
            order.refresh_from_db()
            self.assertEqual(order.condition_done_by, user)
            self.assertIsNotNone(order.condition_done_at)
            self.assertEqual(services.mark_condition(user, order.pk, True)[1], False)      # повтор — без второй записи
            services.mark_condition(user, order.pk, False)
            order.refresh_from_db()
            self.assertEqual((order.condition_done_at, order.condition_done_by), (None, None))
        self.assertEqual([e.author for e in self.events(order, OrderEvent.CONDITION_DONE)],
                         [self.manager2, self.manager, self.admin])
        self.assertEqual(len(self.events(order, OrderEvent.CONDITION_UNDONE)), 3)

    def test_stranger_cannot_mark(self):
        order = self.new_order(self.admin, responsible=self.admin, condition="Открыть счёт")
        with self.assertRaises(OrderForbidden):
            services.mark_condition(self.manager, order.pk, True)
        with self.assertRaises(OrderStateError):
            services.mark_condition(self.manager, self.new_order().pk, True)

    def test_new_text_is_not_done(self):
        order = self.make()
        services.mark_condition(self.manager, order.pk, True)
        order.refresh_from_db()
        services.update_order(self.manager, order.pk, order.version,
                              self.data(condition="Открыть счёт", condition_owner=self.manager))
        order.refresh_from_db()
        self.assertFalse(order.condition_open)                  # сменился только ответственный
        services.update_order(self.manager, order.pk, order.version, self.data(condition="Подписать договор"))
        order.refresh_from_db()
        self.assertTrue(order.condition_open)
        services.update_order(self.manager, order.pk, order.version, self.data(condition=""))
        order.refresh_from_db()
        self.assertEqual((order.condition, order.condition_owner, order.condition_due), ("", None, None))

    def test_owner_is_notified_once(self):
        order = self.make()
        self.assertEqual(Notification.objects.filter(order_event__order=order, recipient=self.manager2).count(), 1)
        services.update_order(self.manager, order.pk, 1, self.data(
            condition="Открыть счёт", condition_owner=self.manager2, condition_due=timezone.localdate()))
        self.assertEqual(Notification.objects.filter(order_event__order=order, recipient=self.manager2).count(), 1)


class PaymentTests(OrderTestCase):
    """Оплата заказа: поступило − явно распределённые возвраты = осталось; старые возвраты пары блокируют."""

    def test_any_positive_posted_payment_is_enough(self):
        order = self.linked_order()
        self.assertCannotStart(order, "нет предоплаты")
        self.pay(order.invoice, "0.01")
        self.start(order)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.IN_PROGRESS)
        self.assertIsNotNone(order.work_started_at)

    def test_draft_is_not_payment(self):
        order = self.linked_order()
        draft = self.pay(order.invoice, 100, post=False)
        self.assertCannotStart(order, "нет предоплаты")
        draft.post()
        self.start(order)

    def test_corrections_and_manual_fields_are_not_payment(self):
        order = self.linked_order()
        SettlementCorrection.objects.create(
            organization=self.org, counterparty=self.client_a, direction=SettlementCorrection.DIR_WE_OWE,
            side=SettlementCorrection.SIDE_SALES, amount=500).post()
        AccountCorrection.objects.create(organization=self.org, account=self.account,
                                         actual_balance=Decimal("9999")).post()
        self.assertCannotStart(order)
        Invoice.objects.filter(pk=order.invoice.pk).update(paid_amount=100)     # «Оплачено» — не источник
        self.assertCannotStart(order)

    def test_order_without_invoice_and_foreign_payment(self):
        order = self.new_order()
        self.assertCannotStart(order)
        self.pay(None, 1000, customer=self.client_a)            # деньги клиента без счёта заказа
        self.assertCannotStart(order)
        self.pay(self.new_invoice(), 50)                        # счёт клиента, не связанный с заказом
        self.assertCannotStart(order)

    def test_unposted_and_deleted_payment(self):
        order = self.linked_order(paid=10)
        order.paid_by.unpost()
        self.assertCannotStart(order, "нет предоплаты")
        order.paid_by.post()
        order.paid_by.delete()
        self.assertCannotStart(order, "нет предоплаты")

    def test_payment_moved_to_another_invoice_of_the_client(self):
        order = self.linked_order(paid=10)
        other = self.new_invoice()
        order.paid_by.invoice = other
        order.paid_by.save()
        self.assertCannotStart(order)
        second = self.new_order()
        services.link_invoice(self.manager, second.pk, other.pk)
        self.start(second)

    def test_several_invoices_and_payments_are_summed_once(self):
        order = self.linked_order(paid=10)
        self.pay(order.invoice, 15)
        second = self.new_invoice()
        services.link_invoice(self.manager, order.pk, second.pk)
        self.pay(second, 7)
        paid = payment.for_order(order)
        self.assertEqual((paid.received, paid.refunded, paid.left, paid.old_refunds, paid.problems),
                         (Decimal("32.00"), 0, Decimal("32.00"), 0, ()))

    def test_one_payment_opens_only_one_order(self):
        order, other = self.linked_order(paid=10), self.new_order()
        with self.assertRaises(OrderError) as caught:
            services.link_invoice(self.manager, other.pk, order.invoice.pk)
        self.assertIn(f"№ {order.number}", caught.exception.message)
        self.start(order)
        self.assertCannotStart(other)
        self.assertEqual(payment.for_orders([order, other])[other.pk].received, 0)

    def test_paid_invoice_cannot_open_two_orders_in_turn(self):
        order, other = self.linked_order(paid=10), self.new_order()
        self.start(order)
        with self.assertRaises(OrderStateError):
            services.unlink_invoice(self.manager, order.pk, order.invoice.pk)
        services.transition(self.manager, order.pk, "cancel", "Обход")
        with self.assertRaises(OrderStateError):
            services.unlink_invoice(self.manager, order.pk, order.invoice.pk)
        services.transition(self.manager, order.pk, "reopen", "Обход")
        with self.assertRaises(OrderStateError):
            services.unlink_invoice(self.manager, order.pk, order.invoice.pk)
        self.assertCannotStart(other)
        fresh = self.linked_order(paid=10)                      # работы не начинались — отвязать можно
        self.assertTrue(services.unlink_invoice(self.manager, fresh.pk, fresh.invoice.pk)[1])
        services.link_invoice(self.manager, other.pk, fresh.invoice.pk)
        self.start(other)
        self.assertCannotStart(fresh)

    # ----- возвраты: только явные распределения

    def test_two_orders_of_one_client_refund_reduces_only_its_order(self):
        first, second = self.linked_order(paid=100), self.linked_order(paid=100)
        self.refund(40, (first.paid_by, 40))
        both = payment.for_orders([first, second])
        self.assertEqual((both[first.pk].received, both[first.pk].refunded, both[first.pk].left), (100, 40, 60))
        self.assertEqual((both[second.pk].refunded, both[second.pk].left), (0, 100))
        self.start(first)
        self.start(second)
        self.refund(60, (first.paid_by, 60))
        self.assertEqual(payment.for_order(first).left, 0)
        self.assertEqual(payment.for_order(second).left, 100)

    def test_fully_refunded_order_cannot_start(self):
        order = self.linked_order(paid=100)
        self.refund(100, (order.paid_by, 100))
        self.assertCannotStart(order, "оплата по заказу возвращена клиенту")

    def test_one_refund_of_payments_of_two_orders(self):
        first, second = self.linked_order(paid=100), self.linked_order(paid=100)
        self.refund(150, (first.paid_by, 100), (second.paid_by, 50))
        both = payment.for_orders([first, second])
        self.assertEqual((both[first.pk].left, both[second.pk].left), (0, 50))
        self.assertCannotStart(first, "возвращена")
        self.start(second)

    def test_draft_refund_is_not_money(self):
        order = self.linked_order(paid=100)
        refund = self.refund(100, (order.paid_by, 100), post=False)
        self.assertEqual(payment.for_order(order).left, 100)
        refund.post()
        self.assertCannotStart(order, "возвращена")
        Payment.objects.get(pk=refund.pk).unpost()
        self.start(order)

    def test_refund_of_another_purchase_does_not_touch_the_order(self):
        order = self.linked_order(paid=100)
        plain = self.pay(None, 500)                            # продажа без заказа
        self.refund(500, (plain, 500))
        self.assertEqual(payment.for_order(order).left, 100)
        self.start(order)

    def test_old_refund_blocks_the_pair_until_it_is_allocated(self):
        order, other = self.linked_order(paid=100), self.linked_order(paid=100, customer=self.client_b)
        plain = self.pay(None, 500)
        old = self.old_refund(80)
        self.assertCannotStart(order, "старый возврат без указанной исходной оплаты")
        found = payment.for_order(order)
        self.assertEqual((found.received, found.refunded, found.left, found.old_refunds, found.reason),
                         (100, 0, 100, 80, "old_refunds"))
        self.start(other)                                       # другой клиент не блокируется
        refunds.allocate(old.pk, [(plain.pk, 30)])
        self.assertEqual(payment.for_order(order).old_refunds, 50)        # частично — неопределённость остаётся
        self.assertCannotStart(order, "старый возврат")
        refunds.allocate(old.pk, [(plain.pk, 30), (order.paid_by.pk, 50)])
        found = payment.for_order(order)
        self.assertEqual((found.old_refunds, found.refunded, found.left, found.ok), (0, 50, 50, True))
        self.start(order)

    def test_old_refund_allocated_to_the_whole_order_payment(self):
        order = self.linked_order(paid=100)
        old = self.old_refund(100)
        refunds.allocate(old.pk, [(order.paid_by.pk, 100)])
        self.assertCannotStart(order, "возвращена")

    def test_old_refund_of_another_organization_does_not_block(self):
        order = self.linked_order(paid=100)
        org2 = Organization.objects.create(name="Вторая")
        account2 = Account.objects.create(organization=org2, name="Касса 2")
        self.old_refund(100, organization=org2, account=account2)
        self.start(order)

    def test_old_draft_refund_is_not_a_blocker(self):
        order = self.linked_order(paid=100)
        self.refund(100, post=False)
        self.start(order)

    def test_date_of_the_old_refund_does_not_matter(self):
        order = self.linked_order(paid=100)
        self.old_refund(10, date=timezone.localdate() - timedelta(days=400))
        self.assertCannotStart(order, "старый возврат")

    def test_unposted_old_refund_does_not_block_and_cannot_be_reposted_changed(self):
        order = self.linked_order(paid=100)
        old = self.old_refund(10)
        Payment.objects.get(pk=old.pk).unpost()
        self.start(order)
        changed = Payment.objects.get(pk=old.pk)
        changed.amount = Decimal("5")
        changed.save()
        with self.assertRaises(RefundError):                   # отметка закрыта: только с распределением
            Payment.objects.get(pk=old.pk).post()

    def test_posted_refund_without_rows_written_past_the_program_blocks(self):
        order = self.linked_order(paid=100)
        draft = self.refund(40, post=False)
        models.QuerySet.update(Payment.objects.filter(pk=draft.pk), status="posted")       # прежний код
        self.assertCannotStart(order, "старый возврат")

    def test_refund_after_start_warns_but_rolls_nothing_back(self):
        order = self.linked_order(paid=100)
        work, later = self.order_task(order), self.order_task(order, self.manager2, title="Обучение")
        self.task_do(self.keeper, work, "start")
        history = list(OrderEvent.objects.values()), list(TaskEvent.objects.values())
        self.refund(100, (order.paid_by, 100))
        self.assertEqual((list(OrderEvent.objects.values()), list(TaskEvent.objects.values())), history)
        self.assertEqual((self.status(order), self.task_status(work)), (Order.IN_PROGRESS, Task.IN_PROGRESS))
        with self.assertRaises(TaskStateError):
            self.task_do(self.manager2, later, "start")
        self.task_do(self.keeper, work, "complete", "Доделал начатое")

    def test_damaged_data_are_shown_not_hidden(self):
        order = self.linked_order(paid=100)
        self.refund(100, (order.paid_by, 100))
        models.QuerySet.update(Payment.objects.filter(pk=order.paid_by.pk), amount=Decimal("60"))
        found = payment.for_order(order)
        self.assertEqual((found.left, found.reason, found.ok), (-40, "broken", False))
        self.assertIn("возвращено больше, чем поступило", found.problem)
        self.assertCannotStart(order, "данные оплаты повреждены")

    def test_invoice_of_another_client_written_past_the_program(self):
        order = self.linked_order(paid=100)
        Invoice.objects.filter(pk=order.invoice.pk).update(customer=self.client_b)
        found = payment.for_order(order)
        self.assertEqual(found.reason, "broken")
        self.assertIn("другие организация или клиент", found.problem)

    def test_financial_rules_do_not_depend_on_orders(self):
        """Снятие с проведения и удаление оплаты работающего заказа — по правилам финансов."""
        order = self.linked_order(paid=10)
        self.start(order)
        order.paid_by.unpost()
        order.paid_by.post()
        order.paid_by.delete()
        self.assertEqual(self.status(order), Order.IN_PROGRESS)

    def test_list_and_card_agree_for_many_orders(self):
        first = self.linked_order(paid=10)
        second = self.linked_order(paid=20, customer=self.client_b)
        third = self.new_order()
        self.refund(5, (first.paid_by, 5))
        self.old_refund(3, customer=self.client_b)
        together = payment.for_orders([first, second, third])
        for order in (first, second, third):
            self.assertEqual(together[order.pk], payment.for_order(order))
        with self.assertNumQueries(5):
            payment.for_orders([first, second, third])
        self.assertEqual(payment.for_orders([]), {})


class InvoiceLinkTests(OrderTestCase):
    def test_parties_must_match(self):
        order = self.new_order()
        org2 = Organization.objects.create(name="Вторая")
        for invoice in (self.new_invoice(self.client_b), self.new_invoice(organization=org2)):
            with self.assertRaises(OrderError):
                services.link_invoice(self.manager, order.pk, invoice.pk)
        with self.assertRaises(OrderError):
            services.link_invoice(self.manager, order.pk, 10 ** 9)
        self.assertFalse(OrderInvoice.objects.exists())

    def test_repeat_is_not_an_error_and_writes_one_event(self):
        order = self.linked_order()
        self.assertEqual(services.link_invoice(self.manager, order.pk, order.invoice.pk)[1], False)
        self.assertEqual(len(self.events(order, OrderEvent.INVOICE_LINKED)), 1)
        services.unlink_invoice(self.manager, order.pk, order.invoice.pk)
        self.assertEqual(services.unlink_invoice(self.manager, order.pk, order.invoice.pk)[1], False)
        self.assertEqual(len(self.events(order, OrderEvent.INVOICE_UNLINKED)), 1)

    def test_linked_invoice_keeps_client_and_organization(self):
        order = self.linked_order()
        org2 = Organization.objects.create(name="Вторая")
        for name, value in (("customer", self.client_b), ("organization", org2)):
            invoice = Invoice.objects.get(pk=order.invoice.pk)
            setattr(invoice, name, value)
            with self.assertRaises(Exception) as caught:
                invoice.save()
            self.assertIn("связан с заказом", str(caught.exception))
        invoice = Invoice.objects.get(pk=order.invoice.pk)
        invoice.comment = "Остальное меняется как прежде"
        invoice.save()
        services.unlink_invoice(self.manager, order.pk, invoice.pk)
        invoice.customer = self.client_b
        invoice.save()

    def test_closed_order_links_nothing(self):
        order = self.linked_order()
        services.transition(self.manager, order.pk, "cancel", "Отказ")
        for call in (lambda: services.link_invoice(self.manager, order.pk, self.new_invoice().pk),
                     lambda: services.unlink_invoice(self.manager, order.pk, order.invoice.pk)):
            with self.assertRaises(OrderStateError):
                call()

    def test_protected_from_deletion(self):
        order = self.linked_order(paid=10, lines=[(self.product, Decimal("1"), None)])
        refund = self.refund(5, (order.paid_by, 5))
        with self.assertRaises(ProtectedError):
            order.invoice.delete()
        for obj in (self.client_a, order.paid_by, self.product, self.manager):
            with self.assertRaises(ProtectedError):
                type(obj).objects.get(pk=obj.pk).delete()
        Payment.objects.get(pk=refund.pk).delete()              # сам возврат удаляется, как прежде
        order.refresh_from_db()
        self.assertEqual(order.invoice_links.count(), 1)


class StateTests(OrderTestCase):
    def test_transition_table(self):
        allowed = {
            Order.NEW: {"agree", "ready", "start", "cancel"},
            Order.AGREEMENT: {"ready", "start", "cancel"},
            Order.READY: {"agree", "start", "cancel"},
            Order.IN_PROGRESS: {"complete", "cancel"},
            Order.DONE: {"reopen"},
            Order.CANCELLED: {"reopen"},
        }
        for status, names in allowed.items():
            order = self.linked_order(paid=10)
            Order.objects.filter(pk=order.pk).update(status=status)
            order.refresh_from_db()
            self.assertEqual(set(services.allowed_transitions(Viewer(self.manager), order)), names, status)
            self.assertEqual(services.allowed_transitions(Viewer(self.manager2), order), [])
            for name in set(services.TRANSITIONS) - names:
                if services.TRANSITIONS[name].target == status:
                    continue                                    # повтор уже выполненного — не ошибка
                with self.assertRaises(OrderStateError, msg=(status, name)):
                    services.transition(self.manager, order.pk, name, "x")
                self.assertEqual(self.status(order), status)

    def test_ready_does_not_replace_payment_check(self):
        order = self.linked_order()
        services.transition(self.manager, order.pk, "ready")
        self.assertCannotStart(order)

    def test_repeat_gives_no_second_event(self):
        order = self.linked_order(paid=10)
        self.assertTrue(self.start(order)[1])
        self.assertFalse(self.start(order)[1])
        self.assertEqual(len(self.events(order, OrderEvent.STARTED)), 1)

    def test_cancel_needs_reason_and_keeps_tasks(self):
        order = self.linked_order(paid=10)
        work, prepare = self.order_task(order), self.order_task(order, self.manager2, work=False)
        self.task_do(self.keeper, work, "start")
        with self.assertRaises(OrderError):
            services.transition(self.manager, order.pk, "cancel", "   ")
        services.transition(self.manager, order.pk, "cancel", "Клиент передумал")
        order.refresh_from_db()
        self.assertEqual((order.status, order.status_reason), (Order.CANCELLED, "Клиент передумал"))
        self.assertEqual((self.task_status(work), self.task_status(prepare)), (Task.IN_PROGRESS, Task.NEW))
        self.task_do(self.manager2, prepare, "start")           # подготовительную можно довести до конца

    def test_work_of_closed_order_cannot_start(self):
        order = self.linked_order(paid=10)
        work, other = self.order_task(order), self.order_task(order, self.manager2)
        services.transition(self.manager, order.pk, "cancel", "Отказ")
        with self.assertRaises(TaskStateError):
            self.task_do(self.keeper, work, "start")
        services.transition(self.manager, order.pk, "reopen", "Вернулись")
        self.assertEqual(self.status(order), Order.AGREEMENT)
        self.task_do(self.keeper, work, "start")
        self.task_do(self.keeper, work, "complete", "Готово")
        self.task_do(self.manager, other, "cancel", "Не нужна")
        services.transition(self.manager, order.pk, "complete")
        with self.assertRaises(TaskStateError):
            self.task_do(self.manager, work, "reopen", "Доделать")

    def test_complete_waits_for_work_but_not_for_preparation(self):
        order = self.linked_order(paid=10)
        work, _ = self.order_task(order), self.order_task(order, self.manager2, work=False)
        self.task_do(self.keeper, work, "start")
        with self.assertRaises(OrderStateError):
            services.transition(self.manager, order.pk, "complete")
        self.task_do(self.keeper, work, "complete", "Готово")
        services.transition(self.manager, order.pk, "complete")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.DONE)
        self.assertIsNotNone(order.completed_at)

    def test_start_after_reopen_checks_payment_again(self):
        order = self.linked_order(paid=10)
        self.start(order)
        services.transition(self.manager, order.pk, "complete")
        order.paid_by.unpost()
        services.transition(self.manager, order.pk, "reopen", "Доработка")
        self.assertCannotStart(order)
        order.paid_by.post()
        self.start(order)
        self.assertEqual(len(self.events(order, OrderEvent.STARTED)), 2)

    def test_unknown_action_and_missing_order(self):
        with self.assertRaises(OrderError):
            services.transition(self.manager, self.new_order().pk, "pay")
        with self.assertRaises(services.OrderNotFound):
            services.transition(self.manager, 10 ** 9, "start")


class OrderTaskTests(OrderTestCase):
    """Задачи заказа: кто ставит, видит, начинает; обходы проверки оплаты."""

    def test_only_order_staff_create_order_tasks(self):
        order = self.new_order()
        for user in (self.keeper, self.accountant):
            with self.assertRaises(TaskForbidden):
                self.order_task(order, user, actor=user)
        self.order_task(order, self.keeper, actor=self.manager2)
        with self.assertRaises(TaskError):
            task_services.create_task(self.manager, task_services.NewTask(
                title="x", assignee=self.keeper, order_id=10 ** 9))
        with self.assertRaises(TaskError):
            task_services.create_task(self.manager, task_services.NewTask(
                title="x", assignee=self.keeper, is_work=True))
        with self.assertRaises(TaskError):
            task_services.create_task(self.manager, task_services.NewTask(
                title="x", assignee=self.keeper, order_id=order.pk, link_code="invoice", link_id=self.invoice.pk))

    def test_no_new_task_in_closed_order(self):
        order = self.new_order()
        services.transition(self.manager, order.pk, "cancel", "Отказ")
        with self.assertRaises(TaskError):
            self.order_task(order)

    def test_creating_and_viewing_starts_nothing(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        self.assertEqual((self.status(order), self.task_status(work)), (Order.NEW, Task.NEW))
        order.refresh_from_db()
        self.assertIsNone(order.work_started_at)

    def test_author_responsible_assignee_and_taker_are_different_facts(self):
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)
        work = self.order_task(order, self.keeper, actor=self.manager)
        self.task_do(self.keeper, work, "start")
        taken = TaskEvent.objects.get(task=work, action=TaskEvent.STARTED)
        self.assertEqual((order.author, order.responsible, work.creator, work.assignee, taken.author),
                         (self.admin, self.manager2, self.manager, self.keeper, self.keeper))

    def test_second_employee_cannot_take_the_task(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        self.task_do(self.keeper, work, "start")
        self.assertFalse(self.task_do(self.keeper, work, "start")[1])       # повтор — без второго события
        for user in (self.manager, self.admin):                             # видят, но не исполнители
            with self.assertRaises(TaskForbidden):
                self.task_do(user, work, "start")
        for user in (self.manager2, self.accountant, self.nobody):
            with self.assertRaises((TaskNotFound, TaskForbidden)):
                self.task_do(user, work, "start")
        self.assertEqual(TaskEvent.objects.filter(task=work, action=TaskEvent.STARTED).count(), 1)

    def test_handover_is_recorded_and_start_is_checked_again(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        self.task_do(self.keeper, work, "start")
        work.refresh_from_db()
        task_services.reassign(self.manager, work.pk, work.version, self.manager2, "Заболел")
        event = TaskEvent.objects.get(task=work, action=TaskEvent.REASSIGNED)
        self.assertEqual((event.author, event.old_user, event.new_user, event.text),
                         (self.manager, self.keeper, self.manager2, "Заболел"))
        with self.assertRaises(TaskNotFound):
            self.task_do(self.keeper, work, "start")
        order.paid_by.unpost()
        with self.assertRaises(TaskStateError):
            self.task_do(self.manager2, work, "start")
        order.paid_by.post()
        self.task_do(self.manager2, work, "start")
        self.assertEqual([e.author for e in TaskEvent.objects.filter(task=work, action=TaskEvent.STARTED)],
                         [self.keeper, self.manager2])

    def test_preparation_does_not_wait_for_payment(self):
        order = self.new_order()
        call = self.order_task(order, work=False, title="Позвонить клиенту", checklist=["Узнать ИНН"])
        self.task_do(self.keeper, call, "wait", "Не берёт трубку")
        self.task_do(self.keeper, call, "unwait")
        task_services.set_item_done(self.keeper, call.pk, call.checklist.get().pk, True)
        self.task_do(self.keeper, call, "complete", "Дозвонился")
        self.task_do(self.manager, call, "reopen", "Перезвонить")
        self.assertEqual(self.status(order), Order.NEW)         # подготовка работы по заказу не начинает

    def test_bypass_through_waiting(self):
        work = self.order_task(self.linked_order())
        self.task_do(self.keeper, work, "wait", "Жду оплату")
        with self.assertRaises(TaskStateError):
            self.task_do(self.keeper, work, "unwait")
        self.assertEqual(self.task_status(work), Task.WAITING)

    def test_bypass_through_reopening(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        self.task_do(self.keeper, work, "start")
        self.task_do(self.keeper, work, "complete", "Готово")
        order.paid_by.unpost()
        with self.assertRaises(TaskStateError):
            self.task_do(self.manager, work, "reopen", "Ещё раз")
        self.assertEqual(self.task_status(work), Task.DONE)
        fresh = self.order_task(order)
        self.task_do(self.manager, fresh, "cancel", "Отмена")
        with self.assertRaises(TaskStateError):
            self.task_do(self.manager, fresh, "reopen", "Вернуть")

    def test_bypass_through_checklist(self):
        work = self.order_task(self.linked_order(), checklist=["Прошить", "Проверить"])
        item = work.checklist.first()
        with self.assertRaises(TaskStateError):
            task_services.set_item_done(self.keeper, work.pk, item.pk, True)
        self.task_do(self.keeper, work, "wait", "Жду оплату")
        with self.assertRaises(TaskStateError):
            task_services.set_item_done(self.keeper, work.pk, item.pk, True)
        item.refresh_from_db()
        self.assertFalse(item.is_done)

    def test_rework_is_not_a_new_start(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order, requires_review=True)
        self.task_do(self.keeper, work, "start")
        self.task_do(self.keeper, work, "submit", "Готово")
        order.paid_by.unpost()
        self.task_do(self.manager, work, "return", "Переделать")
        self.task_do(self.keeper, work, "submit", "Переделал")
        self.task_do(self.manager, work, "accept")
        self.assertEqual(self.task_status(work), Task.DONE)

    def test_order_and_kind_of_task_are_fixed(self):
        order, other = self.new_order(), self.new_order()
        work = self.order_task(order)
        work.is_work = False
        with self.assertRaises(Exception):
            work.save()
        work = Task.objects.get(pk=work.pk)
        work.order = other
        with self.assertRaises(Exception):
            work.save()
        for values in (dict(is_work=False), dict(order=other), dict(order_id=other.pk)):
            with self.assertRaises(Exception):
                Task.objects.filter(pk=work.pk).update(**values)
        work = Task.objects.get(pk=work.pk)
        self.assertEqual((work.order, work.is_work), (order, True))

    def test_visibility_of_order_tasks(self):
        order = self.new_order(self.admin, responsible=self.manager2)
        task = self.order_task(order, self.keeper, actor=self.manager)
        seen = {user.username: (Viewer(user).can_view(task), Viewer(user).can_manage(task),
                                Task.objects.filter(Viewer(user).visible_q()).filter(pk=task.pk).exists())
                for user in (self.admin, self.boss, self.manager, self.manager2, self.keeper, self.accountant,
                             self.nobody)}
        self.assertEqual(seen, {
            "admin1": (True, True, True), "boss1": (True, True, True),
            "manager1": (True, True, True),                     # постановщик
            "manager2": (True, False, True),                    # ответственный: видит, но содержание не меняет
            "keeper1": (True, False, True),                     # исполнитель
            "accountant1": (False, False, False), "nobody1": (False, False, False),
        })
        responsible = Viewer(self.manager2)
        self.assertEqual((responsible.can_reassign(task), responsible.can_review(task)), (True, True))
        executor = Viewer(self.keeper)
        self.assertEqual((executor.can_reassign(task), executor.can_review(task)), (False, False))

    def test_responsible_rights_one_by_one(self):
        """Ответственный: просмотр, комментарий, смена исполнителя, проверка чужого результата.
        Не может: менять содержание, проверку, чек-лист, отменять и возобновлять."""
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)
        task = self.order_task(order, self.keeper, actor=self.manager, requires_review=True, checklist=["Пункт"])
        task_services.add_comment(self.manager2, task.pk, "Уточнение")
        changes = task_services.TaskChanges(title="Иначе", description="", due_at=None, priority="normal",
                                            requires_review=True)
        for call in (lambda: task_services.update_task(self.manager2, task.pk, task.version, changes),
                     lambda: self.task_do(self.manager2, task, "cancel", "x")):
            with self.assertRaises(TaskForbidden):
                call()
        task_services.reassign(self.manager2, task.pk, task.version, self.manager, "Отпуск")
        event = TaskEvent.objects.get(task=task, action=TaskEvent.REASSIGNED)
        self.assertEqual((event.author, event.text, event.old_user, event.new_user),
                         (self.manager2, "Отпуск", self.keeper, self.manager))
        task.refresh_from_db()
        self.assertFalse(task.requires_review)                  # исполнитель стал постановщиком — правило CRM-1
        task_services.reassign(self.manager2, task.pk, task.version, self.keeper, "Вернулся")
        task.refresh_from_db()
        changes.requires_review = True
        task_services.update_task(self.manager, task.pk, task.version, task_services.TaskChanges(
            title=task.title, description="", due_at=None, priority="normal", requires_review=True))
        self.task_do(self.keeper, task, "start")
        task_services.set_item_done(self.keeper, task.pk, task.checklist.get().pk, True)
        self.task_do(self.keeper, task, "submit", "Готово")
        self.task_do(self.manager2, task, "return", "Доделать")
        self.task_do(self.keeper, task, "submit", "Доделал")
        self.task_do(self.manager2, task, "accept")
        with self.assertRaises(TaskForbidden):
            self.task_do(self.manager2, task, "reopen", "x")
        self.assertEqual(self.task_status(task), Task.DONE)

    def test_one_person_is_creator_responsible_and_assignee(self):
        """Своя задача в своём заказе: проверки нет (правило CRM-1), принимать нечего."""
        order = self.linked_order(paid=10, responsible=self.manager)
        task = self.order_task(order, self.manager, actor=self.manager, requires_review=True)
        self.assertFalse(task.requires_review)
        self.task_do(self.manager, task, "start")
        self.task_do(self.manager, task, "complete", "Сделал")
        self.assertEqual(self.task_status(task), Task.DONE)

    def test_responsible_and_assignee_cannot_accept_through_any_route(self):
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)
        task = self.order_task(order, self.manager2, actor=self.manager, requires_review=True)
        self.task_do(self.manager2, task, "start")
        self.task_do(self.manager2, task, "submit", "Готово")
        self.assertNotIn("accept", task_services.allowed_transitions(Viewer(self.manager2), Task.objects.get(pk=task.pk)))
        for name in ("accept", "return"):
            with self.assertRaises(TaskForbidden):
                self.task_do(self.manager2, task, name, "x")
        self.assertEqual(self.task_status(task), Task.REVIEW)

    def test_admin_executor_exception_of_crm1_is_kept(self):
        """Администратор-исполнитель принимает свой результат — так было в CRM-1, не расширено."""
        order = self.linked_order(paid=10, responsible=self.manager2)
        task = self.order_task(order, self.admin, actor=self.manager, requires_review=True)
        self.task_do(self.admin, task, "start")
        self.task_do(self.admin, task, "submit", "Готово")
        self.task_do(self.admin, task, "accept")
        self.assertEqual(self.task_status(task), Task.DONE)

    def test_creator_keeps_the_task_after_role_change_responsible_does_not(self):
        """Постановщик остаётся постановщиком, как в CRM-1; права ответственного — пока открыты заказы."""
        order = self.new_order(self.admin, responsible=self.manager2)
        task = self.order_task(order, self.keeper, actor=self.manager)
        for user in (self.manager, self.manager2):
            user.groups.set([self.groups["Кладовщик"]])
        creator = Viewer(type(self.manager).objects.get(pk=self.manager.pk))
        self.assertTrue(creator.can_view(task) and creator.can_manage(task))
        self.assertTrue(Task.objects.filter(creator.visible_q(), pk=task.pk).exists())
        former = Viewer(type(self.manager2).objects.get(pk=self.manager2.pk))
        self.assertFalse(former.can_view(task) or former.can_reassign(task) or former.can_review(task))
        with self.assertRaises(TaskNotFound):
            self.task_do(former.user, task, "cancel", "x")

    def test_responsible_accepts_result_after_handover_of_the_order(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order, requires_review=True)
        self.task_do(self.keeper, work, "start")
        self.task_do(self.keeper, work, "submit", "Готово")
        services.set_responsible(self.admin, order.pk, self.manager2, "Увольнение")
        self.manager.is_active = False                  # постановщик уволен — работу принимает ответственный
        self.manager.save()
        self.task_do(self.manager2, work, "accept")
        self.assertEqual(self.task_status(work), Task.DONE)

    def test_assignee_with_lost_order_rights_still_executes(self):
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.admin)
        work = self.order_task(order, self.manager2, actor=self.admin)
        self.manager2.groups.set([self.groups["Бухгалтер"]])
        user = type(self.manager2).objects.get(pk=self.manager2.pk)
        self.task_do(user, work, "start")
        self.assertFalse(access.can_open(Viewer(user)))

    def test_refusal_tells_executor_nothing_about_money(self):
        order = self.linked_order(paid=70)
        self.old_refund(70)
        work = self.order_task(order)
        with self.assertRaises(TaskStateError) as caught:
            self.task_do(self.keeper, work, "start")
        text = str(caught.exception)
        for secret in ("70", "возврат", "исходящ", "Клиент А", str(order.invoice.number)):
            self.assertNotIn(secret, text)
        mine = self.order_task(order, self.manager2)
        with self.assertRaises(TaskStateError) as caught:       # исполнителю с доступом к заказам — причина
            self.task_do(self.manager2, mine, "start")
        self.assertIn("старый возврат", str(caught.exception))

    def test_created_task_tells_lead(self):
        order = self.new_order(self.admin, responsible=self.manager2)
        task = self.order_task(order, self.keeper, actor=self.manager)
        event = TaskEvent.objects.get(task=task, action=TaskEvent.CREATED)
        self.assertEqual(set(event.notifications.values_list("recipient", flat=True)),
                         {self.keeper.pk, self.manager2.pk})


class Crm1CompatibilityTests(OrderTestCase):
    """Задачи без заказа работают как до этапа."""

    def test_plain_task_is_not_affected(self):
        task = self.new_task(self.manager, self.keeper, "Обычная", link="shipment", requires_review=True,
                             checklist=["Собрать"])
        self.assertEqual((task.order, task.is_work), (None, False))
        self.assertFalse(Viewer(self.manager2).can_view(task))
        task_services.set_item_done(self.keeper, task.pk, task.checklist.get().pk, True)    # и до «Взять в работу»
        self.task_do(self.keeper, task, "wait", "x")
        self.task_do(self.keeper, task, "unwait")
        self.task_do(self.keeper, task, "submit", "Готово")
        self.task_do(self.manager, task, "accept")
        self.task_do(self.manager, task, "reopen", "x")
        self.assertFalse(OrderEvent.objects.exists())

    def test_creator_without_order_rights_keeps_plain_task(self):
        task = self.new_task(self.keeper, self.keeper, "Своя")
        self.assertTrue(Viewer(self.keeper).can_manage(task))
        self.assertTrue(Task.objects.filter(Viewer(self.keeper).visible_q(), pk=task.pk).exists())

    def test_row_written_by_the_previous_version_gets_defaults(self):
        """Строка задачи без новых полей (так пишет прежняя версия программы) — «без заказа»."""
        from django.db import connection

        task = self.new_task(self.manager, self.keeper, "Обычная")
        table = Task._meta.db_table
        columns = [f.column for f in Task._meta.concrete_fields if f.column not in ("id", "order_id", "is_work")]
        listed = ", ".join(f'"{name}"' for name in columns)
        with connection.cursor() as cursor:
            cursor.execute(f'INSERT INTO "{table}" ({listed}) SELECT {listed} FROM "{table}" WHERE id = %s', [task.pk])
        copy = Task.objects.exclude(pk=task.pk).get(title="Обычная")
        self.assertEqual((copy.order_id, copy.is_work), (None, False))

    def test_notifications_have_exactly_one_subject(self):
        order = self.new_order(self.admin, responsible=self.manager)
        event = OrderEvent.objects.get(order=order)
        for values in (dict(), dict(order_event=event, task=self.new_task(self.manager, self.keeper))):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Notification.objects.create(recipient=self.admin, **values)
