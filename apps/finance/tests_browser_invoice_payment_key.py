"""Одно действие «Приходный ордер» — один платёж: настоящий браузер (Chromium, Playwright).

Повтор — это перехваченный запрос, отправленный заново без изменений; новое действие —
явное новое открытие счёта. Кнопка «Назад» не используется: браузер может восстановить
старую страницу или загрузить новую, и правильный результат в этих случаях разный.

Одновременные запросы — только на PostgreSQL: живой сервер тестов на SQLite делит одно
соединение между потоками. Пропуск остальных — только без Playwright, Chromium или CDN.
"""
import re
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, tag
from django.urls import reverse

from apps.core import roles
from apps.core.models import SubmitToken
from apps.documents.tests_browser_product_create import PAGE_LOAD, WAIT, BrowserWorld
from apps.sales.models import Invoice

from .models import Account, Payment

POSTGRES = connection.vendor == "postgresql"
ONLY_POSTGRES = "одновременные запросы проверяются только на PostgreSQL"

# Бухгалтер: карточка счёта закрыта — ключ и создание запросами со страницы, которая ему открыта
CREATE_WITHOUT_CARD = """async ([keyUrl, actionUrl]) => {
  const {payment_key} = await (await fetch(keyUrl)).json();
  const csrfmiddlewaretoken = document.querySelector('[name=csrfmiddlewaretoken]').value;
  const answer = await fetch(actionUrl, {method: 'POST',
    body: new URLSearchParams({csrfmiddlewaretoken, payment_key})});
  return new URL(answer.url).pathname;
}"""

SEND_AT_ONCE = """([url, body]) => Promise.all([1, 2, 3].map(() =>
  fetch(url, {method: 'POST', body: new URLSearchParams(body)}).then(r => new URL(r.url).pathname)))"""


@tag("browser")
class CashOrderOncePerActionBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        from apps.catalog.models import Product

        product = Product.objects.create(name="Кабель", unit=self.unit)
        Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party)
        self.invoice.lines.create(product=product, quantity=1, price=900, vat_rate="none")
        self.invoice.post()
        self.invoice_url = reverse("invoice_edit", args=[self.invoice.pk])
        self.action_url = reverse("invoice_to_cash_order", args=[self.invoice.pk])
        self.posts = []

    def open_invoice(self):
        """Новое открытие счёта: страница заново запрошена у сервера."""
        if self.page is None:
            self.open("invoice_edit", self.invoice.pk)
            self.page.on("request", lambda r: self.posts.append(r) if r.method == "POST"
                         and r.url.endswith(self.action_url) else None)
        else:
            self.assertTrue(self.page.goto(self.live_server_url + self.invoice_url).ok)
            self.page.wait_for_load_state("load")
        return self.button().get_attribute("value")

    def button(self):
        return self.page.get_by_role("button", name="Приходный ордер")

    def click(self, locator):
        with self.page.expect_navigation():
            locator.click()
        self.page.wait_for_load_state("load")

    def payments(self):
        return list(Payment.objects.filter(invoice=self.invoice).order_by("pk"))

    def card(self, payment):
        return reverse("payment_edit", args=[payment.pk])

    def path(self):
        return self.page.evaluate("location.pathname")

    def assertDraft(self, payment):
        self.assertEqual((payment.status, payment.amount, payment.account.kind),
                         ("draft", Decimal("900.00"), Account.KIND_CASH))

    def resend(self, request):
        """Тот же запрос ещё раз, байт в байт, с теми же cookies — как повтор после сбоя сети."""
        answer = self.context.request.post(request.url, data=request.post_data,
                                           headers={"Content-Type": request.headers["content-type"]})
        self.assertEqual(answer.status, 200)
        return answer.url.split(self.live_server_url)[1].split("?")[0]

    # ----- сценарии

    def test_same_request_again_creates_one_order(self):
        key = self.open_invoice()
        self.click(self.button())
        payment, = self.payments()
        self.assertDraft(payment)
        self.assertEqual(self.path(), self.card(payment))
        request, = self.posts
        self.assertIn("payment_key=", request.post_data)
        self.assertIn(key.split(":")[0], request.post_data)                 # ключ именно этой страницы
        for _ in range(2):
            self.assertEqual(self.resend(request), self.card(payment))
        self.assertEqual(self.payments(), [payment])
        self.assertDraft(self.payments()[0])
        self.assertNoPageProblems()

    def test_repeat_after_order_posted_does_not_change_it(self):
        self.open_invoice()
        self.click(self.button())
        payment, = self.payments()
        self.click(self.page.locator('button[name=action][value="save_post"]'))
        before = Payment.objects.filter(pk=payment.pk).values().get()
        self.assertEqual(before["status"], "posted")
        self.assertEqual(self.resend(self.posts[0]), self.card(payment))
        self.assertEqual(Payment.objects.filter(invoice=self.invoice).values().get(), before)

    def test_close_returns_to_invoice_and_new_action_creates_second_order(self):
        first_key = self.open_invoice()
        self.click(self.button())
        first, = self.payments()
        self.click(self.page.get_by_role("link", name="Закрыть"))
        self.assertEqual(self.path(), self.invoice_url)                     # исходный счёт
        self.assertNotEqual(self.open_invoice(), first_key)                 # новое открытие — новый ключ
        self.click(self.button())
        self.assertEqual(len(self.payments()), 2)
        second = self.payments()[1]
        self.assertDraft(second)
        self.assertEqual((self.payments()[0], self.path()), (first, self.card(second)))
        self.click(self.page.get_by_role("link", name="Закрыть"))
        self.assertEqual(self.path(), self.invoice_url)
        self.assertNoPageProblems()

    def test_reload_gives_new_action(self):
        first_key = self.open_invoice()
        self.page.reload()
        self.assertNotEqual(self.button().get_attribute("value"), first_key)
        self.click(self.button())
        self.assertEqual(len(self.payments()), 1)

    def test_double_click_creates_one_order(self):
        self.open_invoice()
        with self.page.expect_navigation():
            self.button().dblclick()
        self.page.wait_for_load_state("networkidle")
        payment, = self.payments()
        self.assertDraft(payment)
        self.assertEqual(self.path(), self.card(payment))
        self.assertEqual(len(self.posts), 1)                                # второй клик не пустил скрипт страницы
        self.assertNoPageProblems()

    @skipUnless(POSTGRES, ONLY_POSTGRES)
    def test_double_click_without_page_script_creates_one_order(self):
        """Скрипт защиты кнопок не загрузился — остаётся только серверная защита."""
        blocked = []
        self.context.route("**/js/submit-once.js*", lambda route: (blocked.append(route.request.url), route.abort()))
        self.open_invoice()
        self.assertEqual(len(blocked), 1)
        with self.page.expect_navigation():
            self.button().dblclick()
        self.page.wait_for_url(re.compile(r"/money/payments/\d+/"))
        self.page.wait_for_load_state("networkidle")
        payment, = self.payments()
        self.assertDraft(payment)
        self.assertEqual(self.path(), self.card(payment))
        self.assertEqual(SubmitToken.objects.filter(token__startswith="invoice-payment:").count(), 1)

    @skipUnless(POSTGRES, ONLY_POSTGRES)
    def test_same_request_three_times_at_once_creates_one_order(self):
        key = self.open_invoice()
        csrf = self.page.locator("#doc-action [name=csrfmiddlewaretoken]").get_attribute("value")
        body = {"csrfmiddlewaretoken": csrf, "payment_key": key}
        paths = self.page.evaluate(SEND_AT_ONCE, [self.action_url, body])
        payment, = self.payments()
        self.assertDraft(payment)
        self.assertEqual(paths, [self.card(payment)] * 3)
        self.assertEqual(len(self.posts), 3)

    def test_accountant_creates_order_without_invoice_card(self):
        """Права бухгалтера как до защиты: карточка счёта закрыта, действие разрешено."""
        user = get_user_model().objects.create_user("acc", password="pass12345")
        user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ACCOUNTANT)[0])
        client = Client()
        client.force_login(user)
        context = self.browser.new_context(locale="ru-RU")
        self.addCleanup(context.close)
        context.add_cookies([{"name": "sessionid", "value": client.cookies["sessionid"].value,
                              "url": self.live_server_url}])
        context.set_default_timeout(WAIT)
        context.set_default_navigation_timeout(PAGE_LOAD)
        page = context.new_page()
        self.assertEqual(page.goto(self.live_server_url + self.invoice_url).status, 403)
        self.assertTrue(page.goto(self.live_server_url + reverse("payment_list")).ok)
        urls = [reverse("invoice_cash_order_key", args=[self.invoice.pk]), self.action_url]
        first = page.evaluate(CREATE_WITHOUT_CARD, urls)
        second = page.evaluate(CREATE_WITHOUT_CARD, urls)                   # новый ключ — новое действие
        self.assertEqual([first, second], [self.card(p) for p in self.payments()])
        for payment in self.payments():
            self.assertDraft(payment)
        self.assertEqual(page.goto(self.live_server_url + self.invoice_url).status, 403)
