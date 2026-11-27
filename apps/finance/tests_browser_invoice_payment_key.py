"""Одно нажатие «Приходный ордер» — один платёж: настоящий браузер (Chromium, Playwright).

Счёт → «Приходный ордер» → тот же запрос ещё дважды (как при повторной
отправке после сбоя сети) → то же нажатие на той же странице →
«Закрыть» → счёт → новое нажатие → второй отдельный ордер → «Закрыть» → счёт.
Пропуск — только без Playwright, Chromium или CDN Bootstrap (tag browser).
"""
from decimal import Decimal

from django.test import tag
from django.urls import reverse

from apps.documents.tests_browser_product_create import BrowserWorld
from apps.sales.models import Invoice

from .models import Account, Payment

REPEAT_SAME_REQUEST = """async ([url, key]) => {
  const csrf = document.querySelector('#doc-action [name=csrfmiddlewaretoken]').value;
  const send = () => {
    const body = new URLSearchParams({csrfmiddlewaretoken: csrf, payment_key: key});
    return fetch(url, {method: 'POST', body, credentials: 'same-origin'}).then(r => new URL(r.url).pathname);
  };
  // по очереди: живой сервер тестов на SQLite делит одно соединение между потоками,
  // одновременные запросы проверяются на PostgreSQL (tests_invoice_payment_key.ConcurrentPressTests)
  const first = await send();
  const second = await send();
  return [first, second];
}"""


@tag("browser")
class CashOrderOncePerPressBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        from apps.catalog.models import Product

        product = Product.objects.create(name="Кабель", unit=self.unit)
        Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party)
        self.invoice.lines.create(product=product, quantity=1, price=900, vat_rate="none")
        self.invoice.post()

    def click_and_wait(self, locator):
        with self.page.expect_navigation():
            locator.click()
        self.page.wait_for_load_state("load")

    def cash_button(self):
        return self.page.get_by_role("button", name="Приходный ордер")

    def payments(self):
        return Payment.objects.filter(invoice=self.invoice).order_by("pk")

    def test_one_press_one_order_then_new_press_second_order(self):
        self.open("invoice_edit", self.invoice.pk)
        page = self.page
        invoice_url = self.live_server_url + reverse("invoice_edit", args=[self.invoice.pk])
        key = self.cash_button().get_attribute("value")
        self.assertTrue(key)

        # 1. нажатие
        self.click_and_wait(self.cash_button())
        first = self.payments().get()
        card_url = page.url
        self.assertIn(reverse("payment_edit", args=[first.pk]), card_url)

        # 2. тот же запрос ещё дважды — с той же страницы счёта, с тем же ключом
        self.page.go_back()
        self.page.wait_for_load_state("load")
        if self.cash_button().get_attribute("value") == key:          # страница из кэша браузера
            paths = page.evaluate(REPEAT_SAME_REQUEST,
                                  [reverse("invoice_to_cash_order", args=[self.invoice.pk]), key])
            self.assertEqual(set(paths), {reverse("payment_edit", args=[first.pk])})
            # 3. то же нажатие на той же странице — открывается уже созданный ордер
            self.click_and_wait(self.cash_button())
            self.assertIn(reverse("payment_edit", args=[first.pk]), page.url)
            self.assertIn("уже создан", page.locator(".alert").first.inner_text())
        else:                                                         # страница загружена заново
            paths = page.evaluate(REPEAT_SAME_REQUEST,
                                  [reverse("invoice_to_cash_order", args=[self.invoice.pk]), key])
            self.assertEqual(set(paths), {reverse("payment_edit", args=[first.pk])})
            self.goto_card(first)
        self.assertEqual(self.payments().count(), 1)
        first.refresh_from_db()
        self.assertEqual((first.status, first.amount), ("draft", Decimal("900.00")))

        # 4. «Закрыть» — в исходный счёт; там новое нажатие — второй отдельный ордер
        self.click_and_wait(page.get_by_role("link", name="Закрыть"))
        self.assertEqual(page.url, invoice_url)
        self.assertNotEqual(self.cash_button().get_attribute("value"), key)        # новый ключ
        self.click_and_wait(self.cash_button())
        self.assertEqual(self.payments().count(), 2)
        second = self.payments().last()
        self.assertIn(reverse("payment_edit", args=[second.pk]), page.url)
        self.click_and_wait(page.get_by_role("link", name="Закрыть"))
        self.assertEqual(page.url, invoice_url)
        self.assertNoPageProblems()

    def goto_card(self, payment):
        response = self.page.goto(self.live_server_url + reverse("payment_edit", args=[payment.pk])
                                  + f"?back=invoice:{self.invoice.pk}")
        self.assertTrue(response.ok)
        self.page.wait_for_load_state("load")

    def test_double_click_creates_one_order(self):
        self.open("invoice_edit", self.invoice.pk)
        with self.page.expect_navigation():
            self.cash_button().dblclick()
        self.page.wait_for_load_state("load")
        self.assertEqual(self.payments().count(), 1)
        self.assertNoPageProblems()
