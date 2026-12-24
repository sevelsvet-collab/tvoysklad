"""Экраны заказов и прямые запросы: роли, подмена полей, повтор формы, список и отборы,
удаление связанных объектов, сведения для исполнителя без права на заказы."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.messages import get_messages
from django.db import connection
from django.db.models import QuerySet
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core.models import SubmitToken
from apps.finance import debt
from apps.finance.models import Payment
from apps.partners.models import Counterparty
from apps.sales.models import Invoice
from apps.tasks import services as task_services
from apps.tasks.models import Notification, Task, TaskEvent

from . import services
from .models import Order, OrderEvent, OrderInvoice
from .testing import OrderWorld, money_state


def order_state():
    return (list(Order.objects.order_by("pk").values()), OrderEvent.objects.count(),
            list(OrderInvoice.objects.values_list("order", "invoice")),
            Task.objects.count(), TaskEvent.objects.count())


class ViewsBase(OrderWorld, TestCase):
    def setUp(self):
        self.make_orders()

    def as_user(self, user):
        client = Client()
        client.force_login(user)
        return client

    def form(self, token="t1", lines=(), **values):
        data = {"title": "Касса и ФН", "customer": self.client_a.pk, "organization": self.org.pk,
                "responsible": self.manager.pk, "description": "", "desired_date": "", "next_action": "",
                "next_action_date": "", "condition": "", "condition_owner": "", "condition_due": "",
                "lines-TOTAL_FORMS": len(lines), "lines-INITIAL_FORMS": 0}
        if token is not None:
            data["submit_token"] = token
        for index, (product, quantity, price) in enumerate(lines):
            data.update({f"lines-{index}-product": product, f"lines-{index}-quantity": quantity,
                         f"lines-{index}-price": price})
        data.update(values)
        return {name: value for name, value in data.items() if value is not None}

    def edit_form(self, order, lines=(), **values):
        data = self.form(token=None, lines=lines, version=order.version, title=order.title,
                         customer=order.customer_id, **values)
        del data["responsible"]
        return data

    def texts(self, response):
        return " | ".join(str(m) for m in get_messages(response.wsgi_request))


class CreateViewTests(ViewsBase):
    def test_create_with_lines_unknown_price_and_empty_row(self):
        response = self.as_user(self.manager).post(reverse("order_create"), self.form(
            lines=[(self.product.pk, "2", ""), (self.product.pk, "1.5", "0"), ("", "1", "")],
            condition="Открыть счёт в банке", desired_date="2026-12-31", next_action="Позвонить",
            next_action_date="2026-12-01"))
        order = Order.objects.get()
        self.assertRedirects(response, reverse("order_detail", args=[order.pk]))
        self.assertEqual((order.author, order.responsible, order.customer, order.condition_owner),
                         (self.manager, self.manager, self.client_a, self.manager))
        self.assertEqual(list(order.lines.values_list("quantity", "price")),
                         [(Decimal("2.000"), None), (Decimal("1.500"), Decimal("0.00"))])
        page = self.as_user(self.manager).get(reverse("order_detail", args=[order.pk])).content.decode()
        self.assertIn("цена не согласована", page)
        self.assertIn("Открыть счёт в банке", page)

    def test_repeat_of_the_same_form_creates_one_order(self):
        client = self.as_user(self.manager)
        data = self.form(token="повтор")
        first = client.post(reverse("order_create"), data)
        second = client.post(reverse("order_create"), data)
        self.assertEqual(first["Location"], second["Location"])
        data["title"] = "Ответ потерялся, форму поправили"
        self.assertEqual(client.post(reverse("order_create"), data)["Location"], first["Location"])
        self.assertEqual((Order.objects.count(), OrderEvent.objects.count()), (1, 1))

    def test_without_token_nothing_is_created_and_the_new_form_works(self):
        client = self.as_user(self.manager)
        response = client.post(reverse("order_create"), self.form(token=None))
        self.assertEqual((response.status_code, Order.objects.count()), (200, 0))
        self.assertContains(response, "нет ключа отправки")
        client.post(reverse("order_create"), self.form(token=response.context["submit_token"]))
        self.assertEqual(Order.objects.count(), 1)

    def test_error_keeps_token_and_input(self):
        client = self.as_user(self.manager)
        response = client.post(reverse("order_create"), self.form(
            token="один", title=" ", description="Введённое", lines=[(self.product.pk, "2", "10")]))
        self.assertEqual(Order.objects.count(), 0)
        self.assertContains(response, 'name="submit_token" value="один"')
        self.assertContains(response, "Введённое")
        self.assertContains(response, "data-unsaved")
        self.assertContains(response, 'value="Кабель"')
        self.assertFalse(SubmitToken.objects.filter(token="один").exists())
        client.post(reverse("order_create"), self.form(token="один"))
        self.assertEqual(Order.objects.count(), 1)

    def test_bad_lines_are_explained_and_write_nothing(self):
        for line, text in (((self.product.pk, "", ""), "Обязательное поле"), (("", "1", "5"), "Выберите товар"),
                           ((10 ** 9, "1", ""), "Товар не найден"), ((self.product.pk, "0", ""), "больше нуля"),
                           ((self.product.pk, "1", "-1"), "отрицательной"), ((self.product.pk, "abc", ""), "Введите число"),
                           ((self.product.pk, "1", "1.234"), "2")):
            response = self.as_user(self.manager).post(reverse("order_create"), self.form(lines=[line]))
            self.assertContains(response, text, msg_prefix=str(line))
            self.assertEqual(Order.objects.count(), 0)

    def test_archived_product_is_refused_in_a_new_order(self):
        self.product.is_active = False
        self.product.save()
        response = self.as_user(self.manager).post(reverse("order_create"), self.form(
            lines=[(self.product.pk, "1", "")]))
        self.assertContains(response, "в архиве")
        order = self.new_order(lines=[(self.product, Decimal("1"), None)])     # прежняя строка правке не мешает
        self.as_user(self.manager).post(reverse("order_edit", args=[order.pk]), self.edit_form(
            order, lines=[(self.product.pk, "1", "")], description="Правка"))
        order.refresh_from_db()
        self.assertEqual(order.description, "Правка")

    def test_removed_row_and_broken_removed_row(self):
        data = self.form(lines=[(self.product.pk, "1", "5"), (self.product.pk, "мусор", "x")])
        data["lines-1-DELETE"] = "on"
        self.as_user(self.manager).post(reverse("order_create"), data)
        self.assertEqual(Order.objects.get().lines.count(), 1)

    def test_broken_management_form_is_not_500(self):
        for values in ({"lines-TOTAL_FORMS": "мусор"}, {"lines-TOTAL_FORMS": None}, {"lines-INITIAL_FORMS": "x"},
                       {"lines-TOTAL_FORMS": "100000"}, {"customer": "абв"}, {"customer": str(10 ** 30)},
                       {"organization": "0"}, {"desired_date": "31.12.2026"}, {"title": "a\x00b"}):
            response = self.as_user(self.manager).post(reverse("order_create"), self.form(**values))
            self.assertEqual(response.status_code, 200, values)
            self.assertEqual(Order.objects.count(), 0, values)

    def test_prefilled_client(self):
        client = self.as_user(self.manager)
        response = client.get(reverse("order_create") + f"?customer={self.client_a.pk}")
        self.assertContains(response, f'name="customer" id="id_customer"\n         value="{self.client_a.pk}"')
        self.assertContains(response, 'value="Клиент А"')
        for bad in ("abc", "999999999999", "9" * 40, "-1", "²"):
            self.assertEqual(client.get(reverse("order_create"), {"customer": bad}).status_code, 200, bad)
        self.assertEqual(Order.objects.count(), 0)

    def test_forged_fields_are_refused_whole(self):
        for name, value in (("author", self.admin.pk), ("status", "in_progress"), ("number", "1"), ("paid", "1"),
                            ("work_started_at", "2026-01-01"), ("condition_done_at", "2026-01-01")):
            response = self.as_user(self.manager).post(reverse("order_create"), self.form(**{name: value}))
            self.assertEqual((response.status_code, Order.objects.count()), (400, 0), name)


class EditViewTests(ViewsBase):
    def test_edit_keeps_responsible_and_is_protected_from_stale_form(self):
        order = self.new_order(lines=[(self.product, Decimal("1"), None)])
        client = self.as_user(self.manager)
        page = client.get(reverse("order_edit", args=[order.pk]))
        self.assertNotIn("responsible", page.context["form"].fields)
        self.assertContains(page, 'name="lines-INITIAL_FORMS" value="1"')
        stale = self.edit_form(order, description="Первая")
        client.post(reverse("order_edit", args=[order.pk]), stale)
        order.refresh_from_db()
        self.assertEqual((order.description, order.lines.count()), ("Первая", 0))
        response = self.as_user(self.admin).post(reverse("order_edit", args=[order.pk]),
                                                 {**stale, "description": "Вторая"})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Открыть актуальную версию", status_code=409)
        order.refresh_from_db()
        self.assertEqual(order.description, "Первая")

    def test_responsible_cannot_be_posted_with_the_edit_form(self):
        order = self.new_order()
        for name in ("responsible", "status", "author"):
            response = self.as_user(self.manager).post(reverse("order_edit", args=[order.pk]),
                                                       {**self.edit_form(order), name: "1"})
            self.assertEqual(response.status_code, 400, name)

    def test_foreign_manager_and_closed_order(self):
        order = self.new_order()
        for method in ("get", "post"):
            response = getattr(self.as_user(self.manager2), method)(reverse("order_edit", args=[order.pk]),
                                                                    self.edit_form(order, description="x"))
            self.assertEqual(response.status_code, 403)
        services.transition(self.manager, order.pk, "cancel", "Отказ")
        order.refresh_from_db()
        self.assertRedirects(self.as_user(self.manager).get(reverse("order_edit", args=[order.pk])),
                             reverse("order_detail", args=[order.pk]))
        response = self.as_user(self.manager).post(reverse("order_edit", args=[order.pk]),
                                                   self.edit_form(order, description="x"))
        self.assertContains(response, "сначала возобновите")
        order.refresh_from_db()
        self.assertEqual(order.description, "")

    def test_changing_the_client_of_a_linked_order_is_explained(self):
        order = self.linked_order()
        order.refresh_from_db()
        response = self.as_user(self.manager).post(reverse("order_edit", args=[order.pk]), {
            **self.edit_form(order), "customer": self.client_b.pk})
        self.assertContains(response, "нельзя менять")
        order.refresh_from_db()
        self.assertEqual(order.customer, self.client_a)


class RoleTests(ViewsBase):
    def urls(self, order):
        one = lambda name, *args: reverse(name, args=[order.pk, *args])  # noqa: E731
        return [
            ("get", reverse("order_list"), {}), ("get", reverse("order_create"), {}),
            ("post", reverse("order_create"), self.form()), ("get", one("order_detail"), {}),
            ("get", one("order_edit"), {}), ("post", one("order_edit"), self.edit_form(order, description="x")),
            *[("post", one("order_action", name), {"text": "x"}) for name in services.TRANSITIONS],
            ("post", one("order_responsible"), {"responsible": self.manager2.pk, "reason": "x"}),
            ("post", one("order_invoice_link"), {"invoice": self.new_invoice().pk}),
            ("post", one("order_invoice_unlink"), {"invoice": order.invoice.pk}),
            ("post", one("order_condition"), {"done": "1"}), ("post", one("order_comment"), {"text": "x"}),
            ("post", one("order_read"), {}),
            ("get", reverse("task_create") + f"?order={order.pk}", {}),
            ("post", reverse("task_create"), {"title": "x", "assignee": self.keeper.pk, "priority": "normal",
                                              "order_pk": order.pk, "is_work": "1"}),
        ]

    def test_closed_roles_get_403_everywhere_and_nothing_changes(self):
        order = self.linked_order(paid=10, condition="Счёт в банке")
        order.refresh_from_db()
        urls = self.urls(order)
        before, money = order_state(), money_state()
        for user in (self.keeper, self.accountant, self.nobody):
            client = self.as_user(user)
            for method, url, data in urls:
                self.assertEqual(getattr(client, method)(url, data).status_code, 403, (user.username, method, url))
        self.assertEqual((order_state(), money_state()), (before, money))

    def test_anonymous_goes_to_login(self):
        order = self.linked_order()
        order.refresh_from_db()
        before = order_state()
        for method, url, data in self.urls(order):
            response = getattr(Client(), method)(url, data)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn("login", response["Location"])
        self.assertEqual(order_state()[1:4], before[1:4])

    def test_actions_are_post_only(self):
        order = self.linked_order(paid=10)
        order.refresh_from_db()
        before = order_state()
        for method, url, data in self.urls(order):
            if method == "post" and url != reverse("order_create") and "edit" not in url and "tasks" not in url:
                self.assertEqual(self.as_user(self.manager).get(url).status_code, 405, url)
        self.assertEqual(order_state(), before)

    def test_opening_pages_changes_nothing(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        before, notices = order_state(), list(Notification.objects.values("pk", "read_at"))
        for url in (reverse("order_list"), reverse("order_detail", args=[order.pk]),
                    reverse("order_edit", args=[order.pk]), reverse("task_detail", args=[work.pk])):
            self.assertEqual(self.as_user(self.manager).get(url).status_code, 200, url)
        self.assertEqual(self.as_user(self.keeper).get(reverse("task_detail", args=[work.pk])).status_code, 200)
        self.assertEqual((order_state(), list(Notification.objects.values("pk", "read_at"))), (before, notices))

    def test_foreign_manager_direct_requests(self):
        order = self.linked_order(paid=10, condition="Счёт в банке")
        order.refresh_from_db()
        client = self.as_user(self.manager2)
        allowed = ("comment", "read", "order_create", "tasks")
        before = order_state()
        for method, url, data in self.urls(order)[4:]:
            if method == "post" and not any(part in url for part in allowed):
                self.assertEqual(client.post(url, data).status_code, 403, url)
        self.assertEqual(order_state()[:1] + order_state()[2:4], before[:1] + before[2:4])
        page = client.get(reverse("order_detail", args=[order.pk])).content.decode()
        for hidden in ("data-action=", "Отвязать", "Связать счёт", "Сменить ответственного",
                       reverse("order_edit", args=[order.pk])):
            self.assertNotIn(hidden, page)

    def test_missing_order_is_404(self):
        client = self.as_user(self.manager)
        for name in ("order_detail", "order_edit"):
            self.assertEqual(client.get(reverse(name, args=[10 ** 9])).status_code, 404)
        for name, data in (("order_responsible", {"responsible": self.manager2.pk, "reason": "x"}),
                           ("order_responsible", {}), ("order_invoice_link", {"invoice": "1"}),
                           ("order_condition", {"done": "1"}), ("order_comment", {"text": "x"}), ("order_read", {})):
            self.assertEqual(client.post(reverse(name, args=[10 ** 9]), data).status_code, 404, name)
        order = self.new_order()
        self.assertEqual(client.post(reverse("order_action", args=[order.pk, "pay"])).status_code, 404)
        self.assertEqual(client.post(reverse("order_action", args=[10 ** 9, "start"])).status_code, 404)

    def test_bad_ids_in_direct_requests(self):
        order = self.new_order()
        before = order_state()
        for value in ("", "abc", "-1", "9" * 40, "1.5", "²", "１"):
            for name, field in (("order_invoice_link", "invoice"), ("order_invoice_unlink", "invoice")):
                response = self.as_user(self.manager).post(reverse(name, args=[order.pk]), {field: value})
                self.assertEqual(response.status_code, 302, (name, value))
        self.assertEqual(order_state(), before)

    def test_menu_shows_orders_only_to_those_who_may_open_them(self):
        """Вкладка — в разделе «Продажи»; пункт раздела ведёт на сам раздел (apps/core/sections.py)."""
        url, section = reverse("order_list"), reverse("section_home", args=["sales"])
        for user, shown in ((self.admin, True), (self.manager, True), (self.keeper, False), (self.accountant, False)):
            client = self.as_user(user)
            outside = client.get(reverse("task_mine")).content.decode()
            inside = client.get(section, follow=True)
            with self.subTest(user=user.username):
                self.assertNotIn(f'href="{url}"', outside)
                self.assertEqual(f'href="{url}"' in inside.content.decode(), shown)
                self.assertEqual(f'href="{section}"' in outside, inside.status_code == 200)


class StartTests(ViewsBase):
    """Начало работ: карточка заказа, карточка задачи, прямые запросы."""

    def start(self, order, user=None):
        return self.as_user(user or self.manager).post(reverse("order_action", args=[order.pk, "start"]), {
            "paid": "1", "force": "1", "confirmed": "1000"})       # поля запроса оплатой не являются

    def test_order_card(self):
        order = self.linked_order()
        response = self.start(order)
        self.assertIn("нет предоплаты", self.texts(response))
        self.assertEqual(self.status(order), Order.NEW)
        page = self.as_user(self.manager).get(reverse("order_detail", args=[order.pk]))
        self.assertContains(page, "Предоплаты нет: нужна проведённая оплата по счёту заказа")
        self.pay(order.invoice, "0.01")
        self.start(order)
        self.assertEqual(self.status(order), Order.IN_PROGRESS)

    def test_task_card_and_direct_requests_by_every_path(self):
        order = self.linked_order()
        client = self.as_user(self.keeper)
        act = lambda task, name, text="x": client.post(  # noqa: E731
            reverse("task_action", args=[task.pk, name]), {"text": text})
        new, waiting = self.order_task(order, checklist=["Прошить"]), self.order_task(order)
        act(waiting, "wait", "Жду оплату")
        cancelled = self.order_task(order)
        self.as_user(self.manager).post(reverse("task_action", args=[cancelled.pk, "cancel"]), {"text": "x"})
        self.assertIn("оплата заказа не подтверждена", self.texts(act(new, "start")))
        self.assertIn("оплата заказа не подтверждена", self.texts(act(waiting, "unwait")))
        self.assertIn("нельзя", self.texts(self.as_user(self.manager).post(
            reverse("task_action", args=[cancelled.pk, "reopen"]), {"text": "x"})))
        for name in ("submit", "complete"):
            act(new, name)
        client.post(reverse("task_check", args=[new.pk, new.checklist.get().pk]), {"done": "1"})
        self.assertFalse(new.checklist.get().is_done)
        self.assertEqual(set(Task.objects.filter(order=order).values_list("status", flat=True)),
                         {Task.NEW, Task.WAITING, Task.CANCELLED})
        self.assertEqual(self.status(order), Order.NEW)
        self.assertFalse(TaskEvent.objects.filter(action=TaskEvent.STARTED).exists())
        self.pay(order.invoice, 1)
        act(waiting, "unwait")
        act(new, "start")
        self.assertEqual((Task.objects.get(pk=new.pk).status, self.status(order)),
                         (Task.IN_PROGRESS, Order.IN_PROGRESS))

    def test_payment_operations_through_screens_are_seen_at_once(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        accountant, keeper = self.as_user(self.accountant), self.as_user(self.keeper)
        start = lambda: keeper.post(reverse("task_action", args=[work.pk, "start"]))  # noqa: E731
        accountant.post(reverse("payment_unpost", args=[order.paid_by.pk]))
        start()
        self.assertEqual(Task.objects.get(pk=work.pk).status, Task.NEW)
        accountant.post(reverse("payment_post", args=[order.paid_by.pk]))
        start()
        self.assertEqual(Task.objects.get(pk=work.pk).status, Task.IN_PROGRESS)

    def test_lost_payment_is_shown_to_the_responsible(self):
        order = self.linked_order(paid=10)
        self.start(order)
        client = self.as_user(self.manager)
        self.assertNotContains(client.get(reverse("order_detail", args=[order.pk])), 'id="payment-lost"')
        self.assertNotContains(client.get(reverse("order_list")), 'id="lost-payment"')
        order.paid_by.unpost()
        page = client.get(reverse("order_detail", args=[order.pk]))
        self.assertContains(page, 'id="payment-lost"')
        self.assertContains(page, "Выполненное и история не отменяются")
        self.assertContains(client.get(reverse("order_list")), 'id="lost-payment"')
        self.assertContains(client.get(reverse("order_list") + "?attention=payment"), order.title)
        self.assertEqual(self.status(order), Order.IN_PROGRESS)

    def test_money_block_on_the_card(self):
        order = self.linked_order(paid=100)
        self.refund(30, (order.paid_by, 30))
        page = self.as_user(self.manager).get(reverse("order_detail", args=[order.pk]))
        self.assertContains(page, "Поступило <b>100,00 ₽</b>, возвращено <b>30,00 ₽</b>")
        self.assertContains(page, ">70,00 ₽</b>")
        self.assertContains(page, "оплата подтверждена")
        self.assertContains(page, "поступило 100,00 ₽ · возвращено 30,00 ₽")
        self.assertContains(page, "Требуется сверка")         # счёт: возврат денег не равен новому долгу
        self.assertNotContains(page, "оплачено 100,00")       # прежнее «Оплачено» в заказе не показывается
        for removed in ("К заказам не относится", "Отнести возврат", "под вопросом", "refunds/link"):
            self.assertNotContains(page, removed)

    def test_no_prepayment_and_old_refund_are_different_messages(self):
        empty = self.linked_order()
        page = self.as_user(self.manager).get(reverse("order_detail", args=[empty.pk]))
        self.assertContains(page, 'id="money-no-prepayment"')
        self.assertContains(page, "предоплаты нет")
        self.assertNotContains(page, 'id="money-old-refunds"')
        paid = self.linked_order(paid=100)
        self.old_refund(25)
        page = self.as_user(self.manager).get(reverse("order_detail", args=[paid.pk]))
        self.assertContains(page, 'id="money-old-refunds"')
        self.assertContains(page, "требуется разбор старого возврата")
        self.assertContains(page, "25,00 ₽ без указанной исходной оплаты")
        self.assertContains(page, "не вносите её задним числом")
        self.assertContains(page, reverse("payment_list") + "?refund=old")
        self.assertNotContains(page, 'id="money-no-prepayment"')
        self.assertContains(self.as_user(self.manager).get(reverse("order_list")), "разбор старого возврата")

    def test_damaged_data_are_shown(self):
        order = self.linked_order(paid=100)
        self.refund(100, (order.paid_by, 100))
        from django.db import models as db_models
        db_models.QuerySet.update(Payment.objects.filter(pk=order.paid_by.pk), amount=Decimal("60"))
        page = self.as_user(self.manager).get(reverse("order_detail", args=[order.pk]))
        self.assertContains(page, 'id="money-broken"')
        self.assertContains(page, "−40,00") if False else self.assertContains(page, "-40,00")
        self.assertIn("данные оплаты повреждены", self.texts(self.as_user(self.manager).post(
            reverse("order_action", args=[order.pk, "start"]))))

    def test_invoice_card_shows_received_refunded_left(self):
        order = self.linked_order(paid=100)
        self.refund(30, (order.paid_by, 30))
        page = self.as_user(self.manager).get(reverse("invoice_edit", args=[order.invoice.pk]))
        self.assertContains(page, "Поступило <b>100,00 ₽</b> · возвращено денег <b>30,00 ₽</b> · осталось оплатить "
                                  '<b id="invoice-left">не определено</b>')
        self.assertContains(page, 'id="invoice-review"')
        self.assertContains(page, debt.HINTS[debt.REFUND])
        self.assertNotContains(page, debt.HINTS[debt.OLD_REFUND])
        self.old_refund(5)
        page = self.as_user(self.manager).get(reverse("invoice_edit", args=[order.invoice.pk]))
        self.assertContains(page, debt.HINTS[debt.OLD_REFUND])


class TransitionViewTests(ViewsBase):
    def test_cancel_and_complete_warn_about_unfinished_tasks(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order, work=False)
        client = self.as_user(self.manager)
        act = lambda name, text="": client.post(  # noqa: E731
            reverse("order_action", args=[order.pk, name]), {"text": text})
        self.assertIn("причину отмены", self.texts(act("cancel")))
        self.assertEqual(self.status(order), Order.NEW)
        self.assertIn("Незавершённых задач по заказу: 1", self.texts(act("cancel", "Отказ")))
        self.assertEqual(Task.objects.get(pk=work.pk).status, Task.NEW)
        self.assertContains(client.get(reverse("order_detail", args=[order.pk])), 'id="unfinished-tasks"')
        act("reopen", "Вернулись")
        act("start")
        self.assertIn("Незавершённых задач по заказу: 1", self.texts(act("complete")))
        self.assertEqual((self.status(order), Task.objects.get(pk=work.pk).status), (Order.DONE, Task.NEW))

    def test_repeat_and_stale_page(self):
        order = self.linked_order(paid=10)
        client = self.as_user(self.manager)
        start = reverse("order_action", args=[order.pk, "start"])
        client.post(start)
        self.assertIn("Уже выполнено", self.texts(client.post(start)))
        self.assertIn("недоступно", self.texts(client.post(reverse("order_action", args=[order.pk, "agree"]))))
        self.assertEqual(OrderEvent.objects.filter(order=order, action=OrderEvent.STARTED).count(), 1)

    def test_comment_repeat_and_escaping(self):
        order = self.new_order(title="<b>Заказ</b>", description="<script>alert(1)</script>")
        client = self.as_user(self.manager)
        data = {"text": "<img src=x onerror=alert(1)>", "submit_token": "c1"}
        for _ in range(2):
            client.post(reverse("order_comment", args=[order.pk]), data)
        self.assertEqual(OrderEvent.objects.filter(order=order, action=OrderEvent.COMMENTED).count(), 1)
        page = client.get(reverse("order_detail", args=[order.pk])).content.decode()
        for raw in ("<script>alert(1)", "<img src=x", "<b>Заказ</b>"):
            self.assertNotIn(raw, page)
        self.assertIn("&lt;img src=x", page)

    def test_responsible_change(self):
        order = self.new_order()
        client = self.as_user(self.manager)
        url = reverse("order_responsible", args=[order.pk])
        for data in ({}, {"responsible": self.manager2.pk}, {"responsible": self.keeper.pk, "reason": "x"},
                     {"responsible": self.manager2.pk, "reason": "   "}):
            client.post(url, data)
            order.refresh_from_db()
            self.assertEqual(order.responsible, self.manager, data)
        client.post(url, {"responsible": self.manager2.pk, "reason": "Отпуск"})
        order.refresh_from_db()
        self.assertEqual(order.responsible, self.manager2)
        page = client.get(reverse("order_detail", args=[order.pk]))
        self.assertContains(page, "Сменён ответственный")
        self.assertContains(page, "Отпуск")

    def test_condition_button(self):
        order = self.new_order(condition="Счёт в банке", condition_owner=self.manager2)
        owner = self.as_user(self.manager2)
        owner.post(reverse("order_condition", args=[order.pk]), {"done": "1"})
        order.refresh_from_db()
        self.assertEqual(order.condition_done_by, self.manager2)
        self.assertContains(owner.get(reverse("order_detail", args=[order.pk])), "Снять отметку")
        owner.post(reverse("order_condition", args=[order.pk]), {"done": "0"})
        order.refresh_from_db()
        self.assertIsNone(order.condition_done_at)

    def test_notifications_open_the_order(self):
        order = self.new_order(self.admin, responsible=self.manager)
        client = self.as_user(self.manager)
        page = client.get(reverse("task_notifications"))
        self.assertContains(page, order.title)
        notice = Notification.objects.get(order_event__order=order, recipient=self.manager)
        response = client.post(reverse("notification_open", args=[notice.pk]))
        self.assertRedirects(response, reverse("order_detail", args=[order.pk]))
        notice.refresh_from_db()
        self.assertIsNotNone(notice.read_at)

    def test_unread_is_marked_only_by_the_button(self):
        order = self.new_order(self.admin, responsible=self.manager)
        client = self.as_user(self.manager)
        self.assertContains(client.get(reverse("order_detail", args=[order.pk])), "Новых уведомлений по заказу: 1")
        self.as_user(self.manager2).post(reverse("order_read", args=[order.pk]))        # чужие не трогает
        self.assertTrue(Notification.objects.filter(read_at__isnull=True).exists())
        client.post(reverse("order_read", args=[order.pk]))
        self.assertFalse(Notification.objects.filter(read_at__isnull=True).exists())

    def test_long_history_is_paged(self):
        order = self.new_order()
        for number in range(55):
            services.add_comment(self.manager, order.pk, f"Запись {number:02}")
        client = self.as_user(self.manager)
        last = client.get(reverse("order_detail", args=[order.pk]))
        self.assertContains(last, "Запись 54")
        self.assertNotContains(last, "Запись 01")
        self.assertContains(client.get(reverse("order_detail", args=[order.pk]) + "?history=1"), "Запись 01")
        for bad in ("0", "-5", "abc", "999"):
            self.assertEqual(client.get(reverse("order_detail", args=[order.pk]), {"history": bad}).status_code, 200)


class ListTests(ViewsBase):
    def shown(self, query="", user=None):
        response = self.as_user(user or self.manager).get(reverse("order_list") + query)
        self.assertEqual(response.status_code, 200)
        return {order.title for order in response.context["orders"]}

    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        self.o1 = self.new_order(title="Первый", next_action="Позвонить", next_action_date=today,
                                 desired_date=today + timedelta(days=5))
        self.o2 = self.new_order(self.manager2, title="Второй", customer=self.client_b, responsible=self.manager2,
                                 condition="Счёт в банке", condition_due=today - timedelta(days=1))
        self.o3 = self.new_order(title="Третий", next_action="Отправить КП", next_action_date=today + timedelta(days=3))
        services.transition(self.manager, self.o3.pk, "cancel", "Отказ")

    def test_states_responsible_client_and_dates(self):
        today = timezone.localdate()
        self.assertEqual(self.shown(), {"Первый", "Второй"})
        self.assertEqual(self.shown("?show=all"), {"Первый", "Второй", "Третий"})
        self.assertEqual(self.shown("?show=closed"), {"Третий"})
        self.assertEqual(self.shown("?show=all&status=cancelled"), {"Третий"})
        self.assertEqual(self.shown("?mine=1"), {"Первый"})
        self.assertEqual(self.shown(f"?responsible={self.manager2.pk}"), {"Второй"})
        self.assertEqual(self.shown("?customer=Клиент Б"), {"Второй"})
        self.assertEqual(self.shown("?attention=next"), {"Первый"})
        self.assertEqual(self.shown("?attention=condition"), {"Второй"})
        self.assertEqual(self.shown("?attention=condition_due"), {"Второй"})
        self.assertEqual(self.shown("?attention=payment"), set())
        self.assertEqual(self.shown(f"?desired_from={today + timedelta(days=5):%Y-%m-%d}"), {"Первый"})
        self.assertEqual(self.shown(f"?next_to={today:%Y-%m-%d}"), {"Первый"})

    def test_search(self):
        for query, expected in ((self.o1.number, "Первый"), ("Перв", "Первый"), ("Клиент Б", "Второй")):
            self.assertIn(expected, self.shown(f"?q={query}"))
        self.assertEqual(self.shown("?q=нет такого"), set())

    def test_problem_responsible(self):
        self.manager2.groups.clear()
        self.assertEqual(self.shown("?attention=responsible"), {"Второй"})

    def test_queries_do_not_grow_with_the_list(self):
        def count():
            client = self.as_user(self.manager)
            client.get(reverse("order_list"))
            with CaptureQueriesContext(connection) as queries:
                client.get(reverse("order_list"))
            return len(queries)

        def started():
            order = self.linked_order(paid=10)
            services.transition(self.manager, order.pk, "start")

        started()
        before = count()
        for _ in range(5):
            started()
        self.assertLessEqual(count(), before)

    def test_payment_badges(self):
        self.linked_order(paid=10, title="Оплаченный")
        page = self.as_user(self.manager).get(reverse("order_list")).content.decode()
        self.assertEqual(page.count(">подтверждена<"), 1)


class ExecutorTests(ViewsBase):
    """Исполнитель без права на заказы: задача открыта, сведения заказа — нет."""

    SECRETS = ("Клиент А", "Секретная потребность", "Секретное название", "777")

    def setUp(self):
        super().setUp()
        self.order = self.new_order(title="Секретное название", description="Секретная потребность",
                                    condition="Секретное условие")
        self.inv = self.new_invoice(amount=777)
        services.link_invoice(self.manager, self.order.pk, self.inv.pk)
        self.work = self.order_task(self.order, title="Настроить кассу")

    def pages(self):
        client = self.as_user(self.keeper)
        return {url: client.get(url).content.decode() for url in (
            reverse("task_detail", args=[self.work.pk]), reverse("task_mine"), reverse("task_notifications"),
            reverse("task_mine") + "?q=Секретное")}

    def test_sees_number_kind_and_payment_flag_only(self):
        for state in ("не подтверждена", "подтверждена"):
            for url, page in self.pages().items():
                for secret in (*self.SECRETS, "Секретное условие", reverse("order_detail", args=[self.order.pk])):
                    if secret == "Секретное название" and "?q=" in url:
                        continue
                    self.assertNotIn(secret, page, url)
            card = self.pages()[reverse("task_detail", args=[self.work.pk])]
            self.assertIn(f"№ {self.order.number}", card)
            self.assertIn("выполнение работ", card)
            self.assertIn(f"оплата {state}", card)
            self.pay(self.inv, 777)

    def test_order_and_invoice_cards_stay_closed(self):
        client = self.as_user(self.keeper)
        for url in (reverse("order_detail", args=[self.order.pk]), reverse("order_list"),
                    reverse("invoice_edit", args=[self.inv.pk])):
            self.assertEqual(client.get(url).status_code, 403, url)

    def test_manager_sees_the_link_to_the_order(self):
        page = self.as_user(self.manager).get(reverse("task_detail", args=[self.work.pk])).content.decode()
        self.assertIn(reverse("order_detail", args=[self.order.pk]), page)

    def test_foreign_tasks_are_counted_but_not_shown_on_the_order_card(self):
        page = self.as_user(self.manager2).get(reverse("order_detail", args=[self.order.pk])).content.decode()
        self.assertNotIn("Настроить кассу", page)
        self.assertIn("Ещё задач: 1", page)


class TaskFormTests(ViewsBase):
    def post(self, order, user=None, **values):
        data = {"title": "Настроить кассу", "assignee": self.keeper.pk, "priority": "normal", "order_pk": order.pk,
                "is_work": "1", "submit_token": "task1", **values}
        return self.as_user(user or self.manager).post(reverse("task_create"), data)

    def test_task_from_the_order_card(self):
        order = self.new_order()
        page = self.as_user(self.manager).get(reverse("task_create") + f"?order={order.pk}")
        self.assertContains(page, f'name="order_pk" value="{order.pk}"')
        self.assertContains(page, "Выполнение работ — начинается после оплаты заказа")
        self.post(order)
        task = Task.objects.get(order=order)
        self.assertEqual((task.is_work, task.status, task.creator, task.assignee),
                         (True, Task.NEW, self.manager, self.keeper))
        self.post(order)                                    # повтор той же формы
        self.assertEqual(Task.objects.filter(order=order).count(), 1)
        self.post(order, is_work="0", submit_token="task2")
        self.assertEqual(Task.objects.filter(order=order, is_work=False).count(), 1)
        self.assertEqual(self.status(order), Order.NEW)

    def test_bad_order_in_the_address_and_in_the_form(self):
        client = self.as_user(self.manager)
        for bad in ("abc", "9" * 40, "-1", "²", str(10 ** 9)):
            self.assertEqual(client.get(reverse("task_create"), {"order": bad}).status_code, 404, bad)
        before = Task.objects.count()
        for bad in (str(10 ** 9), "abc", "0", "9" * 40):
            self.assertIn(client.post(reverse("task_create"), {
                "title": "x", "assignee": self.keeper.pk, "priority": "normal", "order_pk": bad,
                "is_work": "1"}).status_code, (200, 404), bad)
        self.assertEqual(Task.objects.count(), before)

    def test_closed_order_and_link_together_with_order(self):
        order = self.new_order()
        self.assertContains(self.post(order, link_type="invoice", link_pk=self.invoice.pk), "не связывается")
        services.transition(self.manager, order.pk, "cancel", "Отказ")
        self.assertContains(self.post(order), "сначала возобновите")
        self.assertFalse(Task.objects.filter(order=order).exists())

    def test_order_and_kind_cannot_be_changed_by_edit(self):
        order, other = self.new_order(), self.new_order()
        work = self.order_task(order)
        for name, value in (("order", other.pk), ("order_id", other.pk), ("order_pk", other.pk), ("is_work", "0")):
            response = self.as_user(self.manager).post(reverse("task_edit", args=[work.pk]), {
                "title": "x", "priority": "normal", "version": work.version, name: value})
            self.assertEqual(response.status_code, 400, name)
        work.refresh_from_db()
        self.assertEqual((work.order, work.is_work), (order, True))

    def test_review_list_of_the_responsible_has_others_work_only(self):
        order = self.linked_order(paid=10, actor=self.admin, responsible=self.manager2)
        own = self.order_task(order, self.manager2, actor=self.manager, requires_review=True, title="Своя работа")
        other = self.order_task(order, self.keeper, actor=self.manager, requires_review=True, title="Чужая работа")
        for task, user in ((own, self.manager2), (other, self.keeper)):
            task_services.transition(user, task.pk, "start")
            task_services.transition(user, task.pk, "submit", "Готово")
        page = self.as_user(self.manager2).get(reverse("task_review"))
        self.assertContains(page, "Чужая работа")
        self.assertNotContains(page, "Своя работа")
        page = self.as_user(self.manager).get(reverse("task_review"))       # постановщик видит обе
        self.assertContains(page, "Своя работа")
        self.assertContains(page, "Чужая работа")

    def test_lists_show_order_tasks_and_review_for_the_responsible(self):
        order = self.linked_order(paid=10, responsible=self.manager2)
        work = self.order_task(order, requires_review=True)
        task_services.transition(self.keeper, work.pk, "start")
        task_services.transition(self.keeper, work.pk, "submit", "Готово")
        page = self.as_user(self.manager2).get(reverse("task_review"))
        self.assertContains(page, "Настроить кассу")
        self.assertContains(page, f"Заказ № {order.number}")


class LinkedCardsTests(ViewsBase):
    def test_invoice_card_shows_the_order_to_those_who_may_open_it(self):
        order = self.linked_order(title="Заказ со счётом")
        url = reverse("invoice_edit", args=[order.invoice.pk])
        for user, shown in ((self.manager, True), (self.admin, True), (self.accountant, False)):
            page = self.as_user(user).get(url)
            self.assertEqual("Заказ со счётом" in page.content.decode(), shown, user.username)
        self.assertNotContains(self.as_user(self.manager).get(reverse("invoice_create")), 'id="invoice-order"')

    def test_customer_card_offers_an_order(self):
        link = reverse("order_create") + f"?customer={self.client_a.pk}"
        url = reverse("counterparty_edit", args=[self.client_a.pk])
        self.assertNotContains(self.as_user(self.manager).get(url), 'id="client-orders"')
        order = self.new_order()
        self.assertContains(self.as_user(self.manager).get(url), link)
        self.assertContains(self.as_user(self.manager).get(url), reverse("order_detail", args=[order.pk]))
        self.assertNotContains(self.as_user(self.accountant).get(url), link)
        self.assertNotContains(self.as_user(self.manager).get(
            reverse("counterparty_edit", args=[self.supplier.pk])), reverse("order_create"))

    def test_invoice_form_refuses_another_client_of_a_linked_invoice(self):
        from apps.sales.tests_invoice_copy import PageForm

        order = self.linked_order()
        client = self.as_user(self.manager)
        url = reverse("invoice_edit", args=[order.invoice.pk])
        self.as_user(self.manager).post(reverse("invoice_unpost", args=[order.invoice.pk]))
        data = PageForm(client.get(url).content.decode()).values
        data.update(customer=self.client_b.pk, action="save")
        response = client.post(url, data)
        self.assertContains(response, f"связан с заказом № {order.number}")
        order.invoice.refresh_from_db()
        self.assertEqual(order.invoice.customer, self.client_a)

    def test_copy_of_a_linked_invoice_is_not_linked(self):
        order = self.linked_order(paid=10, title="Исходный заказ")
        page = self.as_user(self.manager).get(reverse("invoice_copy", args=[order.invoice.pk]))
        self.assertContains(page, 'id="copy-note"')
        self.assertNotContains(page, 'id="invoice-order"')
        self.assertNotContains(page, "Исходный заказ")


class DeletionTests(ViewsBase):
    """Удаление связанных объектов: понятный отказ, без 500 и потери связей."""

    def setUp(self):
        super().setUp()
        self.order = self.linked_order(paid=10, lines=[(self.product, Decimal("1"), None)])
        self.back = self.refund(5, (self.order.paid_by, 5))
        self.work = self.order_task(self.order)

    def assertKept(self, response, *objects):
        self.assertIn(response.status_code, (200, 302))
        self.assertIn("заказ", (self.texts(response) + response.content.decode()).lower())
        for obj in objects:
            self.assertTrue(type(obj).objects.filter(pk=obj.pk).exists(), obj)
        self.assertEqual(self.order.invoice_links.count(), 1)

    def test_invoice_by_card_bulk_and_admin(self):
        client, invoice = self.as_user(self.manager), self.order.invoice
        self.assertKept(client.post(reverse("invoice_delete", args=[invoice.pk])), invoice)
        self.assertKept(client.post(reverse("invoice_bulk_delete"), {"ids": [invoice.pk]}), invoice)
        QuerySet(Invoice).filter(pk=invoice.pk).update(status="draft")       # мимо правила: счёт оплачен
        self.as_user(self.boss).post(reverse("admin:sales_invoice_delete", args=[invoice.pk]), {"post": "yes"})
        self.assertTrue(Invoice.objects.filter(pk=invoice.pk).exists())

    def test_refunded_payment_by_card_and_bulk(self):
        """Оплату заказа, по которой оформлен возврат, не удаляют ни карточкой, ни списком — правило финансов."""
        client, paid = self.as_user(self.accountant), self.order.paid_by
        for response in (client.post(reverse("payment_delete", args=[paid.pk])),
                         client.post(reverse("payment_bulk_delete"), {"ids": [paid.pk]})):
            self.assertIn("оформлен возврат", self.texts(response))
        self.assertTrue(Payment.objects.filter(pk=paid.pk, status="posted").exists())
        client.post(reverse("payment_delete", args=[self.back.pk]))            # сам возврат — как прежде
        self.assertFalse(Payment.objects.filter(pk=self.back.pk).exists())

    def test_incoming_payment_is_deleted_as_before(self):
        paid = self.pay(self.order.invoice, 10)
        self.as_user(self.accountant).post(reverse("payment_delete", args=[paid.pk]))
        self.assertFalse(Payment.objects.filter(pk=paid.pk).exists())

    def test_customer_and_product(self):
        boss = self.as_user(self.boss)
        boss.post(reverse("admin:partners_counterparty_delete", args=[self.client_a.pk]), {"post": "yes"})
        self.assertTrue(Counterparty.objects.filter(pk=self.client_a.pk).exists())
        response = self.as_user(self.manager).post(reverse("product_bulk", args=["delete"]), {"ids": [self.product.pk]})
        self.assertIn(response.status_code, (200, 302))
        self.product.refresh_from_db()
        self.assertEqual(self.order.lines.count(), 1)

    def test_user_with_orders_is_not_deleted(self):
        url = reverse("admin:core_user_delete", args=[self.manager2.pk])
        self.new_order(responsible=self.manager2)           # ни автор, ни исполнитель — только ответственный
        self.assertContains(self.as_user(self.boss).get(url), "защищённых")
        self.as_user(self.boss).post(url, {"post": "yes"})
        self.manager2.refresh_from_db()

    def test_detached_invoice_can_be_deleted(self):
        Payment.objects.get(pk=self.back.pk).delete()           # возврат и оплата держат счёт сами по себе
        Payment.objects.get(pk=self.order.paid_by.pk).delete()
        services.unlink_invoice(self.manager, self.order.pk, self.order.invoice.pk)
        self.as_user(self.manager).post(reverse("invoice_delete", args=[self.order.invoice.pk]))
        self.assertFalse(Invoice.objects.filter(pk=self.order.invoice.pk).exists())
