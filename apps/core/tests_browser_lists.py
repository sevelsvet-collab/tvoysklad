"""Выбор строк списка и предупреждение о несохранённых изменениях — в настоящем браузере.

Отметка строки — не правка данных: переход по меню и закрытие страницы ничего не
спрашивают. Настоящие формы спрашивают, как и раньше. Пропуск — только без
Playwright, Chromium или CDN (tag browser).
"""
from django.contrib.auth.models import Group
from django.test import tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.core import roles
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.finance.models import Account, Payment
from apps.inventory.models import StockAdjustment, Transfer
from apps.partners.models import Contract, Counterparty
from apps.purchases.models import Receipt, SupplierReturn
from apps.sales.models import CustomerReturn, Invoice, Shipment

LISTS = ("invoice_list", "shipment_list", "customer_return_list", "receipt_list", "supplier_return_list",
         "transfer_list", "adjustment_list_income", "payment_list", "counterparty_list", "contract_list",
         "product_list")


@tag("browser")
class ListSelectionBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0])
        doc = dict(organization=self.org, warehouse=self.wh)
        self.product = Product.objects.create(name="Кабель", unit=self.unit, sale_price=10)
        self.other = Product.objects.create(name="Лампа", unit=self.unit, sale_price=20)
        for _ in range(2):
            Invoice.objects.create(customer=self.party, **doc).lines.create(
                product=self.product, quantity=1, price=10, vat_rate="none")
            Shipment.objects.create(customer=self.party, **doc)
            CustomerReturn.objects.create(customer=self.party, **doc)
            Receipt.objects.create(supplier=self.party, **doc)
            SupplierReturn.objects.create(supplier=self.party, **doc)
            Transfer.objects.create(organization=self.org, warehouse_from=self.wh, warehouse_to=self.wh)
            StockAdjustment.objects.create(kind=StockAdjustment.KIND_INCOME, **doc)
            Counterparty.objects.create(name="Ещё один", partner_type=Counterparty.TYPE_CUSTOMER)
            Contract.objects.create(counterparty=self.party, organization=self.org)
        cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        for _ in range(2):
            Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=cash, counterparty=self.party,
                                   amount=5, settlement_purpose=Payment.PURPOSE_UNALLOCATED)
        self.invoice = Invoice.objects.order_by("pk").first()

    # ----- помощники

    def asks(self):
        """Спросит ли страница при уходе: окно браузера (beforeunload) и своё окно по ссылке меню."""
        return self.page.evaluate("""() => {
          const leave = new Event('beforeunload', {cancelable: true});
          window.dispatchEvent(leave);
          return leave.defaultPrevented;
        }""")

    def menu_link(self):
        return self.page.locator("nav.topbar-nav a", has_text="Показатели")

    def leave_by_menu(self):
        """Переход по меню без вопросов."""
        with self.page.expect_navigation():
            self.menu_link().click()
        self.page.wait_for_load_state("load")
        self.assertEqual(self.page.evaluate("location.pathname"), reverse("dashboard"))

    def assertAsks(self):
        self.assertTrue(self.asks())
        before = self.page.url
        self.menu_link().click()
        self.page.locator("#unsavedModal.show").wait_for()
        self.assertEqual(self.page.url, before)

    def open_invoice(self):
        self.open("invoice_edit", self.invoice.pk)
        self.assertFalse(self.asks())

    # ----- списки: вопросов нет

    def test_selecting_rows_never_asks(self):
        for name in LISTS:
            with self.subTest(list=name):
                self.open(name)
                checks = self.page.locator(".list-check")
                self.assertGreaterEqual(checks.count(), 2, name)
                checks.nth(0).check()
                self.assertFalse(self.asks(), f"{name}: одна строка")
                checks.nth(1).check()
                checks.nth(0).uncheck()
                self.assertFalse(self.asks(), f"{name}: несколько строк")
                everything = self.page.locator("[data-list-select-all]")
                everything.check()
                self.assertEqual(self.page.locator(".list-bulk-count").first.inner_text(), str(checks.count()))
                self.assertFalse(self.asks(), f"{name}: «Выбрать все»")
                everything.uncheck()
                everything.check()
                self.leave_by_menu()
                self.assertNoPageProblems()

    def test_closing_page_with_selected_rows_never_asks(self):
        self.open("invoice_list")
        self.page.locator("[data-list-select-all]").check()
        self.page.goto(self.live_server_url + reverse("dashboard"))     # уход без ссылки — окно браузера
        self.assertEqual(self.page.evaluate("location.pathname"), reverse("dashboard"))
        self.open("invoice_list")
        self.page.locator(".list-check").first.check()
        self.page.close(run_before_unload=True)
        self.page = None
        self.assertEqual(self.dialogs, [])

    def test_row_click_and_filter_work_with_selected_rows(self):
        self.open("invoice_list")
        self.page.locator(".list-check").nth(1).check()
        with self.page.expect_navigation():
            self.page.locator("tr[data-url] td").nth(1).click()
        self.assertIn("/sales/invoices/", self.page.url)
        self.open("invoice_list")
        self.page.locator(".list-check").first.check()
        self.page.locator(".list-search").fill("Контр")
        with self.page.expect_navigation():
            self.page.locator(".list-search").press("Enter")
        self.assertIn("q=", self.page.url)
        self.assertNoPageProblems()

    def test_bulk_actions_still_work(self):
        self.open("shipment_list")
        self.page.locator("[data-list-select-all]").check()
        self.page.locator(".list-bulk-menu").click()
        self.page.locator(".dropdown-item", has_text="Удалить").click()
        self.page.locator("#confirmModal.show .confirm-ok").wait_for()
        self.assertEqual(Shipment.objects.count(), 2)                   # без подтверждения ничего не удалено
        with self.page.expect_navigation():
            self.page.locator("#confirmModal .confirm-ok").click()
        self.assertEqual(Shipment.objects.count(), 0)
        self.assertNoPageProblems()

    # ----- настоящие формы: вопрос остаётся

    def test_changed_field_asks(self):
        for field, change in (("comment", lambda f: f.fill("Правка")), ("due_date", lambda f: f.fill("2026-12-31")),
                              ("warehouse", lambda f: f.select_option(index=1))):
            with self.subTest(field=field):
                self.open_invoice()
                change(self.page.locator(f"[name={field}]"))
                self.assertAsks()

    def test_changed_line_asks(self):
        self.open_invoice()
        self.row(0).locator(".line-qty").fill("5")
        self.assertAsks()

    def test_added_line_asks(self):
        self.open_invoice()
        self.row(1).locator(".line-product-text").click()
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Лампа").click()
        self.assertAsks()

    def test_deleted_line_asks(self):
        self.open_invoice()
        self.row(0).locator(".line-del").click()
        self.assertAsks()

    def test_choice_from_hints_asks(self):
        self.open_invoice()
        box = self.page.locator(".ac .ac-input").first
        box.fill("Ещё")
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Ещё один").first.click()
        self.assertAsks()

    def test_entered_data_after_error_asks(self):
        self.open_invoice()
        self.page.locator("[name=number]").fill(Invoice.objects.exclude(pk=self.invoice.pk).first().number)
        self.number_preview_settled()
        with self.page.expect_navigation():
            self.page.locator('button[name=action][value="save"]').click()
        self.assertAsks()

    def test_checkbox_of_real_form_asks(self):
        """Флажок формы меняет сохраняемые данные: исключены не все флажки, а только выбор строк."""
        self.open("product_edit", self.product.pk)
        self.assertFalse(self.asks())
        self.page.locator("input[type=checkbox][name=track_serials]").click()
        self.assertTrue(self.asks())
        self.open("account_edit", Account.objects.get().pk)
        self.page.locator("input[type=checkbox][name=is_active]").click()
        self.assertAsks()

    def test_saved_form_does_not_ask(self):
        self.open_invoice()
        self.page.locator("[name=comment]").fill("Правка")
        with self.page.expect_navigation():
            self.page.locator('button[name=action][value="save"]').click()
        self.assertFalse(self.asks())
        self.leave_by_menu()
        self.assertNoPageProblems()
