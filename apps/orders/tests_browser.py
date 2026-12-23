"""Заказ в настоящем браузере (Chromium, Playwright): оба процесса владельца от формы до завершения
под разными сотрудниками, исполнитель — с телефона (375 px).

TASKS_SCREENSHOTS=<папка> — сохранить снимки экранов шагов. Пропуск — только без Playwright,
Chromium или CDN Bootstrap (как у остальных браузерных тестов, tag browser).
"""
from datetime import timedelta
from decimal import Decimal

from django.test import tag
from django.urls import reverse
from django.utils import timezone

from apps.documents.tests_browser_product_create import BrowserWorld
from apps.partners.models import Counterparty
from apps.tasks import services as task_services
from apps.tasks import tests_browser as task_screens
from apps.tasks.models import Task

from . import payment, services
from .models import Order, OrderEvent
from .testing import OrderWorld, money_state

MENU = ".ac-menu:not(.d-none)"
PHONE = task_screens.PHONE


class Screens(OrderWorld):
    """Шаги на экранах; вход под сотрудниками и снимки — те же, что у задач."""

    as_user = task_screens.TaskBrowserTests.as_user
    go = task_screens.TaskBrowserTests.go
    shot = task_screens.TaskBrowserTests.shot
    press = task_screens.TaskBrowserTests.press
    act_with_text = task_screens.TaskBrowserTests.act_with_text
    assertNoHorizontalScroll = task_screens.TaskBrowserTests.assertNoHorizontalScroll

    def choose(self, field, text, create=False):
        """Живой поиск: ввести и выбрать первую строку либо создать."""
        field.click()
        field.fill(text)
        if create:
            self.page.locator(f"{MENU} .ac-create").click()
        else:
            self.page.locator(f"{MENU} .ac-item", has_text=text).first.click()
        self.page.wait_for_function("field => field.closest('.ac').querySelector('.ac-value').value",
                                    arg=field.element_handle())

    def rows(self):
        return self.page.locator(".order-line:not(.d-none)")

    def submit(self):
        self.page.locator("#order-form button[type=submit]").click()
        self.page.wait_for_load_state("load")

    def status_text(self):
        return self.page.locator(".order-card .badge").first.inner_text()

    def text(self, selector="body"):
        return self.page.locator(selector).first.inner_text().replace(" ", " ")


@tag("browser")
class OrderBrowserTests(Screens, BrowserWorld):
    def setUp(self):
        self.make_orders()
        self.contexts = {}
        self.js_errors, self.dialogs = [], []
        self.page = None

    def tearDown(self):
        for context in self.contexts.values():
            context.close()

    def test_process_a_from_form_to_completion(self):
        # 1. Менеджер: новый заказ, позиция без согласованной цены
        self.as_user(self.manager)
        page = self.go("order_create")
        page.locator("[name=title]").fill("Касса с фискальным накопителем")
        page.locator("textarea[name=description]").fill("Розничная точка, нужна регистрация в ФНС")
        self.choose(page.locator(".ac-input").first, "Клиент А")
        page.locator(".order-line-add").click()
        self.choose(self.rows().nth(0).locator(".ac-input"), "Кабель")
        self.assertEqual(self.rows().nth(0).locator(".order-line-price").input_value(), "")    # цена не подставлена
        self.assertIn("без согласованной цены: 1", self.text(".order-total-note"))
        page.locator(".order-line-add").click()
        self.choose(self.rows().nth(1).locator(".ac-input"), "Кабель")
        self.rows().nth(1).locator(".order-line-qty").fill("1.5")
        self.rows().nth(1).locator(".order-line-price").fill("1000.01")
        self.assertEqual(self.text(".order-total"), "1 500,02")
        page.locator(".order-line-add").click()                 # лишняя пустая строка не сохраняется
        page.locator("[name=next_action]").fill("Согласовать модель кассы")
        page.locator("[name=next_action_date]").fill(timezone.localdate().isoformat())
        self.shot("order-01-form")
        money = money_state()
        self.submit()
        order = Order.objects.get()
        self.assertEqual((order.author, order.responsible, order.customer), (self.manager, self.manager, self.client_a))
        self.assertEqual(list(order.lines.values_list("quantity", "price")),
                         [(Decimal("1.000"), None), (Decimal("1.500"), Decimal("1000.01"))])
        self.assertIn("цена не согласована", self.text("#order-lines"))
        self.assertEqual(money_state(), money)

        # 2. Без оплаты работа не начинается; подготовить и поручить — можно
        self.press("start")
        self.assertIn("нет предоплаты", self.text(".alert-danger"))
        self.assertEqual(self.status_text(), "Новый")
        self.press("agree")
        page.locator("#order-tasks a.btn").click()
        page.wait_for_load_state("load")
        page.locator("[name=title]").fill("Зарегистрировать кассу")
        page.locator("[name=assignee]").select_option(str(self.keeper.pk))
        page.locator("[name=is_work]").select_option("1")
        self.shot("order-01b-task-form")
        page.locator("button[type=submit].btn-primary").click()
        page.wait_for_load_state("load")
        work = Task.objects.get(order=order)
        self.assertTrue(work.is_work and work.requires_review)

        # 3. Исполнитель с телефона видит задачу, но не клиента; начать нельзя
        self.as_user(self.keeper, viewport=PHONE)
        page = self.go("task_detail", work.pk)
        self.assertNoHorizontalScroll()
        self.assertEqual(self.text("#task-order-paid"), "оплата не подтверждена")
        self.assertNotIn("Клиент А", page.content())
        self.assertNotIn("Касса с фискальным", page.content())
        self.press("start")
        self.assertIn("оплата заказа не подтверждена", self.text())
        self.shot("order-02-phone-refused")
        work.refresh_from_db()
        self.assertEqual(work.status, Task.NEW)

        # 4. Счёт связан, бухгалтер провёл частичную оплату
        invoice = self.new_invoice(amount=1500)
        self.as_user(self.manager)
        page = self.go("order_detail", order.pk)
        page.locator("#order-invoices select[name=invoice]").select_option(str(invoice.pk))
        page.locator("#order-invoices button", has_text="Связать счёт").click()
        page.wait_for_load_state("load")
        self.assertIn("получено за вычетом возвратов 0,00 ₽", self.text("#order-money"))
        self.assertIn("Предоплаты нет", self.text("#order-money"))
        self.pay(invoice, "0.5")
        page = self.go("order_detail", order.pk)
        self.assertEqual(self.text("#order-paid"), "оплата подтверждена")
        self.shot("order-03-paid")

        # 5. Исполнитель берёт в работу и сдаёт; заказ сам перешёл «В работе»
        self.as_user(self.keeper, viewport=PHONE)
        page = self.go("task_detail", work.pk)
        self.assertEqual(self.text("#task-order-paid"), "оплата подтверждена")
        self.press("start")
        self.act_with_text("submit", "Касса зарегистрирована")
        self.shot("order-04-phone-submitted")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.IN_PROGRESS)

        # 6. Менеджер принимает результат и завершает заказ
        self.as_user(self.manager)
        page = self.go("task_detail", work.pk)
        self.press("accept")
        page = self.go("order_detail", order.pk)
        self.assertEqual(self.status_text(), "В работе")
        self.assertIn("взял в работу Кирилл Кладовщиков", self.text("#order-tasks"))
        self.press("complete")
        self.assertEqual(self.status_text(), "Завершён")
        feed = self.text("#feed")
        for text in ("Заказ создан", "Связан счёт", "Начата работа", "Взята в работу задача", "Заказ завершён"):
            self.assertIn(text, feed)
        self.shot("order-05-done")
        self.assertNoPageProblems()

    def test_process_b_new_client_and_bank_reminder(self):
        # 1. Клиента ещё нет — создаётся из формы; условие необязательное
        self.as_user(self.manager)
        page = self.go("order_create")
        page.locator("[name=title]").fill("Касса новому клиенту")
        self.choose(page.locator(".ac-input").first, "ИП Новый", create=True)
        page.locator("[name=condition]").fill("Клиент открывает счёт в банке")
        page.locator("[name=condition_due]").fill((timezone.localdate() - timedelta(days=1)).isoformat())
        self.submit()
        order = Order.objects.get()
        client = Counterparty.objects.get(name="ИП Новый")
        self.assertEqual((order.customer, client.partner_type, order.condition_owner),
                         (client, Counterparty.TYPE_CUSTOMER, self.manager))
        self.assertIn("срок прошёл", self.text("#order-condition"))
        self.go("order_list")
        self.assertIn("Клиент открывает счёт в банке", self.text(".task-table"))
        self.shot("order-06-list-reminder")

        # 2. Условие не выполнено — работа начинается и завершается
        invoice = self.new_invoice(client, 500)
        services.link_invoice(self.manager, order.pk, invoice.pk)
        self.pay(invoice, 100)
        page = self.go("order_detail", order.pk)
        self.press("start")
        self.assertEqual(self.status_text(), "В работе")
        self.press("complete")
        self.assertEqual(self.status_text(), "Завершён")
        self.assertIn("условие не выполнено", self.text(".order-card"))
        self.shot("order-07-done-with-reminder")

        # 3. Отметка и её снятие — в истории
        for _ in range(2):
            page.locator("#order-condition button").click()
            page.wait_for_load_state("load")
        self.assertEqual([e.author for e in OrderEvent.objects.filter(
            action__in=(OrderEvent.CONDITION_DONE, OrderEvent.CONDITION_UNDONE))], [self.manager, self.manager])
        self.assertNoPageProblems()

    def test_form_keeps_input_after_error_and_removes_rows(self):
        self.as_user(self.manager)
        page = self.go("order_create")
        self.choose(page.locator(".ac-input").first, "Клиент А")
        for _ in range(2):
            page.locator(".order-line-add").click()
        for index, price in ((0, "10"), (1, "20")):
            self.choose(self.rows().nth(index).locator(".ac-input"), "Кабель")
            self.rows().nth(index).locator(".order-line-price").fill(price)
        self.submit()                                           # название не заполнено
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(self.rows().count(), 2)
        self.assertEqual(page.locator(".ac-input").first.input_value(), "Клиент А")
        self.assertEqual([self.rows().nth(i).locator(".order-line-price").input_value() for i in range(2)], ["10", "20"])
        self.rows().nth(0).locator(".order-line-del").click()
        self.assertEqual(self.rows().count(), 1)
        self.assertEqual(self.text(".order-total"), "20,00")
        page.locator("[name=title]").fill("Со второй попытки")
        self.submit()
        order = Order.objects.get()
        self.assertEqual(list(order.lines.values_list("price", flat=True)), [Decimal("20.00")])
        # правка: прежняя строка показана, удаляется, добавляется новая
        page = self.go("order_edit", order.pk)
        self.assertEqual((self.rows().count(), self.rows().nth(0).locator(".order-line-price").input_value()),
                         (1, "20.00"))
        self.rows().nth(0).locator(".order-line-del").click()
        page.locator(".order-line-add").click()
        self.choose(self.rows().nth(0).locator(".ac-input"), "Кабель")
        self.submit()
        self.assertEqual(list(order.lines.values_list("price", flat=True)), [None])
        self.assertNoPageProblems()

    def test_double_click_creates_one_order(self):
        self.as_user(self.manager)
        page = self.go("order_create")
        page.locator("[name=title]").fill("Один раз")
        self.choose(page.locator(".ac-input").first, "Клиент А")
        page.locator("#order-form button[type=submit]").dblclick()
        page.locator(".order-card").wait_for()
        self.assertEqual(Order.objects.count(), 1)

    def test_refund_after_start_warns_the_responsible(self):
        order = self.linked_order(paid=100)
        services.transition(self.manager, order.pk, "start")
        self.refund(100, (order.paid_by, 100))                  # возврат указал оплату этого заказа
        self.as_user(self.manager)
        page = self.go("order_list")
        self.assertTrue(page.locator("#lost-payment").is_visible())
        page = self.go("order_detail", order.pk)
        self.assertTrue(page.locator("#payment-lost").is_visible())
        self.assertIn("возвращена клиенту", self.text("#payment-lost"))
        self.assertIn("получено за вычетом возвратов 0,00 ₽", self.text("#order-money"))
        self.assertEqual(page.get_by_text("Отнести возврат").count(), 0)
        self.shot("order-08-refund")
        self.assertEqual(self.status_text(), "В работе")
        self.assertFalse(payment.for_order(order).ok)
        self.assertNoPageProblems()

    def test_old_refund_blocks_with_its_own_explanation(self):
        order = self.linked_order(paid=100, title="Касса постоянному клиенту")
        work = self.order_task(order)
        self.old_refund(40)
        self.as_user(self.manager)
        page = self.go("order_detail", order.pk)
        self.assertIn("требуется разбор старого возврата", self.text("#order-paid"))
        warning = self.text("#money-old-refunds")
        for text in ("40,00 ₽ без указанной исходной оплаты", "не вносите её задним числом", "сверка исторических"):
            self.assertIn(text, warning)
        self.assertEqual(page.locator("#money-no-prepayment").count(), 0)
        self.shot("order-10-old-refund")
        self.press("start")
        self.assertIn("требуется разбор", self.text(".alert-danger"))
        self.as_user(self.keeper, viewport=PHONE)
        page = self.go("task_detail", work.pk)
        self.assertNoHorizontalScroll()
        self.press("start")
        body = self.text()
        self.assertIn("оплата заказа не подтверждена", body)
        for secret in ("возврат", "40,00", "Клиент А", "Касса постоянному"):
            self.assertNotIn(secret, body)
        self.shot("order-11-phone-old-refund")
        self.assertNoPageProblems()

    def test_stale_page_of_the_former_executor(self):
        order = self.linked_order(paid=10)
        work = self.order_task(order)
        self.as_user(self.keeper)
        self.go("task_detail", work.pk)
        work.refresh_from_db()
        task_services.reassign(self.manager, work.pk, work.version, self.manager2, "Отпуск")
        self.press("start")                                     # страница открыта до передачи
        work.refresh_from_db()
        self.assertEqual((work.assignee, work.status), (self.manager2, Task.NEW))
        self.assertEqual(order.events.filter(action=OrderEvent.STARTED).count(), 0)

    def test_phone_screens_have_no_horizontal_scroll(self):
        order = self.linked_order(paid=10, title="Очень длинное название заказа покупателя " * 4,
                                  condition="Длинное условие " * 10, lines=[(self.product, Decimal("2"), None)],
                                  next_action="Позвонить и согласовать " * 4, next_action_date=timezone.localdate())
        self.order_task(order, title="Длинная задача по заказу " * 5)
        self.as_user(self.manager, viewport=PHONE)
        for name, args in (("order_list", ()), ("order_detail", (order.pk,)), ("order_edit", (order.pk,)),
                           ("order_create", ())):
            page = self.go(name, *args)
            self.assertIn(reverse(name, args=args), page.url)
            self.shot(f"order-09-phone-{name}")
            self.assertNoHorizontalScroll()
        self.assertNoPageProblems()
