"""Возврат из платежа в исходный счёт — в настоящем браузере (Chromium, Playwright).

Счёт → «Приходный ордер» → «Сохранить и провести» → «Закрыть» → тот же счёт
с актуальной оплатой; то же после ошибки заполнения; две вкладки с разными
счетами; карточка, открытая из списка, закрывается в список с фильтром.
Пропуск — только без Playwright, Chromium или CDN Bootstrap (tag browser).
"""
import re
from decimal import Decimal

from django.test import tag
from django.urls import reverse

from apps.documents.tests_browser_product_create import BrowserWorld
from apps.sales.models import Invoice

from .models import Account, Payment


def digits(text):
    return re.sub(r"\s", "", text)


@tag("browser")
class ReturnToInvoiceBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        from apps.catalog.models import Product

        self.product = Product.objects.create(name="Кабель", unit=self.unit)
        Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        self.invoice_a = self.make_invoice(1200)
        self.invoice_b = self.make_invoice(300)

    def make_invoice(self, amount):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def goto(self, page, url):
        response = page.goto(self.live_server_url + url)
        self.assertTrue(response.ok, f"{url}: HTTP {response.status}")
        page.wait_for_load_state("load")

    def new_tab(self):
        page = self.context.new_page()
        page.on("pageerror", lambda exc: self.js_errors.append(f"{exc.name}: {exc.message}"))
        page.on("dialog", self._on_dialog)
        return page

    def click_and_wait(self, page, locator):
        with page.expect_navigation():
            locator.click()
        page.wait_for_load_state("load")

    def order_from_invoice(self, page, invoice):
        self.goto(page, reverse("invoice_edit", args=[invoice.pk]))
        self.click_and_wait(page, page.get_by_role("button", name="Приходный ордер"))
        self.assertIn("/money/payments/", page.url)
        return Payment.objects.filter(invoice=invoice).latest("pk")

    def save(self, page, action):
        self.click_and_wait(page, page.locator(f'button[name=action][value="{action}"]'))

    def close(self, page):
        self.click_and_wait(page, page.get_by_role("link", name="Закрыть"))

    def assertOnInvoice(self, page, invoice, received, state):
        self.assertEqual(page.url, self.live_server_url + reverse("invoice_edit", args=[invoice.pk]))
        self.assertEqual(page.locator("#invoice-state").inner_text(), state)
        self.assertIn(f"Поступило{received}₽", digits(page.locator("#invoice-money").inner_text()))

    def test_save_post_and_close_returns_to_invoice_with_payment(self):
        self.open("invoice_edit", self.invoice_a.pk)
        page = self.page
        self.order_from_invoice(page, self.invoice_a)
        self.save(page, "save_post")
        self.assertIn("проведён", page.locator(".alert").first.inner_text())
        self.close(page)
        self.assertOnInvoice(page, self.invoice_a, "1200,00", "Оплачен")
        self.invoice_a.refresh_from_db()
        self.assertEqual(self.invoice_a.paid_amount, Decimal("1200.00"))
        self.assertNoPageProblems()

    def test_validation_error_then_fix_keeps_return(self):
        self.open("invoice_edit", self.invoice_b.pk)
        page = self.page
        payment = self.order_from_invoice(page, self.invoice_b)
        # пустую сумму не пропускает сам браузер (required); ошибка сервера — проведение нулевого платежа
        page.locator("[name=amount]").fill("0")
        self.save(page, "save_post")
        self.assertIn("/money/payments/", page.url)
        self.assertTrue(page.locator(".text-danger, .alert-danger").first.is_visible())
        payment.refresh_from_db()
        self.assertEqual((payment.amount, payment.status), (Decimal("300.00"), "draft"))   # отказ без изменений
        page.locator("[name=amount]").fill("100")
        self.save(page, "save_post")
        payment.refresh_from_db()
        self.assertEqual((payment.amount, payment.status), (Decimal("100.00"), "posted"))
        self.close(page)
        self.assertOnInvoice(page, self.invoice_b, "100,00", "Оплачен частично")
        self.assertNoPageProblems()

    def test_two_tabs_return_to_their_own_invoices(self):
        self.open("invoice_edit", self.invoice_a.pk)
        first, second = self.page, self.new_tab()
        self.order_from_invoice(first, self.invoice_a)
        self.order_from_invoice(second, self.invoice_b)
        self.save(first, "save")
        self.save(second, "save_post")
        self.close(first)
        self.close(second)
        self.assertOnInvoice(first, self.invoice_a, "0,00", "Не оплачен")
        self.assertOnInvoice(second, self.invoice_b, "300,00", "Оплачен")
        self.assertNoPageProblems()

    def test_opened_from_list_closes_to_same_list(self):
        self.open("invoice_edit", self.invoice_a.pk)
        page = self.page
        payment = self.order_from_invoice(page, self.invoice_a)
        self.goto(page, reverse("payment_list") + "?status=draft")
        self.click_and_wait(page, page.locator(f'tr[data-url^="{reverse("payment_edit", args=[payment.pk])}"] td')
                            .nth(1))
        self.close(page)
        # список с тем же фильтром (и размером страницы) — к строке платежа
        self.assertEqual(page.url, self.live_server_url + reverse("payment_list")
                         + f"?status=draft&per_page=20#row-{payment.pk}")
        self.assertNoPageProblems()
