"""Возврат покупателю в настоящем браузере (Chromium, Playwright): выбор исходных оплат, ошибки без потери
ввода, смена клиента и назначения, старые возвраты, телефон.

REFUND_SCREENSHOTS=<папка> — сохранить снимки экранов. Условия запуска — как у остальных браузерных
тестов (tag browser).
"""
import os
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection, models
from django.test import tag
from django.urls import reverse

from apps.core import roles
from apps.sales.models import Invoice

from . import refunds
from .models import LegacyRefund, Payment, RefundAllocationEvent
from .tests_browser_payment_counterparty import CUSTOMER, PaymentPageWorld
from .tests_refund_allocation import mark_old_refunds

D = Decimal
REFUND = "customer_refund"


@tag("browser")
class RefundBrowserTests(PaymentPageWorld):
    def setUp(self):
        super().setUp()
        self.product = self.make_product()
        self.first = self.paid(100, invoice=self.make_invoice(100))
        self.second = self.paid(50)
        self.foreign = self.paid(70, party=self.both)

    def make_product(self):
        from apps.catalog.models import Product

        return Product.objects.create(name="Товар", unit=self.unit)

    def make_invoice(self, amount):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def paid(self, amount, party=None, invoice=None):
        return Payment.objects.create(kind="incoming", organization=self.org, account=self.account,
                                      counterparty=party or self.customer, invoice=invoice, amount=amount,
                                      settlement_purpose="customer_payment", status="posted")

    def refund(self, amount, *rows, post=True):
        payment = Payment(kind="outgoing", organization=self.org, account=self.account, counterparty=self.customer,
                          amount=amount, settlement_purpose=REFUND, status="posted" if post else "draft")
        payment.plan_refund(rows)
        payment.save()
        return payment

    def shot(self, name):
        folder = os.environ.get("REFUND_SCREENSHOTS")
        if folder:
            self.page.screenshot(path=os.path.join(folder, f"{name}.png"), full_page=True)

    # ----- страница

    def new(self, amount, client=CUSTOMER):
        self.open("payment_create_out")
        self.purpose(REFUND)
        self.client_is(client)
        self.page.fill("[name=amount]", amount)

    def client_is(self, name):
        with self.page.expect_response(lambda r: "refunds/sources" in r.url):
            self.search(name)
            self.choose(name)
        self.page.wait_for_load_state("networkidle")

    def rows(self):
        return self.page.locator("#refund-list .refund-row:not(.d-none)")

    def add(self, payment, amount=None):
        self.page.locator("#refund-add").click()
        row = self.rows().last
        row.locator(".refund-source").select_option(str(payment.pk))
        if amount is not None:
            row.locator(".refund-amount").fill(amount)
        return row

    def amounts(self):
        return [self.rows().nth(i).locator(".refund-amount").input_value() for i in range(self.rows().count())]

    def sum_text(self):
        return self.page.locator("#refund-sum").inner_text().replace("\xa0", " ")

    def saved(self):
        return Payment.objects.filter(settlement_purpose=REFUND).get()

    def press(self, name):
        with self.page.expect_navigation():
            self.page.locator(f'button[formaction*="/{name}/"]').click()

    # ----- сценарии

    def test_simple_refund_one_payment(self):
        self.new("40")
        self.assertEqual(self.rows().count(), 0)                    # программа сама ничего не выбирает
        self.assertEqual(self.page.locator("#refund-sources").count(), 1)
        row = self.add(self.first)
        self.expect(row.locator(".refund-amount")).to_have_value("40.00")
        option = row.locator(".refund-source option:checked").inner_text().replace("\xa0", " ")
        for text in (f"№ {self.first.number}", "100,00", "возвращено 0,00", "доступно 100,00", str(self.first.invoice)):
            self.assertIn(text, option)
        info = row.locator(".refund-info").inner_text().replace("\xa0", " ")
        self.assertEqual(info, option)                              # полностью видно и там, где список обрезает
        self.assertEqual(self.sum_text(), "Распределено 40,00 из 40,00")
        self.shot("refund-01-simple")
        self.save()
        refund = self.saved()
        self.assertEqual((refund.status, refunds.current_rows(refund.pk)), ("posted", {self.first.pk: D("40.00")}))
        self.expect(self.page.locator("#refund-status")).to_have_text("Распределён полностью")
        self.shot("refund-02-posted")
        self.assertEqual(self.account.balance, D("180"))            # 100 + 50 + 70 − 40, один раз
        self.assertNoErrors()
        self.assertEqual(self.dialogs, [])

    def test_several_payments_with_explicit_sums(self):
        self.new("120")
        self.add(self.first)
        self.expect(self.rows().nth(0).locator(".refund-amount")).to_have_value("100.00")    # не больше доступного
        self.assertEqual(self.sum_text(), "Распределено 100,00 из 120,00, осталось 20,00")
        self.add(self.second)
        self.expect(self.rows().nth(1).locator(".refund-amount")).to_have_value("20.00")     # не больше остатка
        self.page.locator("#refund-add").click()                    # лишняя пустая строка не мешает
        self.save()
        self.assertEqual(refunds.current_rows(self.saved().pk), {self.first.pk: D("100.00"), self.second.pk: D("20.00")})
        self.assertNoErrors()

    def test_sum_typed_by_the_user_is_not_replaced(self):
        self.new("40")
        self.page.locator("#refund-add").click()
        row = self.rows().last
        row.locator(".refund-amount").fill("15.5")
        row.locator(".refund-source").select_option(str(self.first.pk))
        self.assertEqual(self.amounts(), ["15.5"])
        self.assertEqual(self.sum_text(), "Распределено 15,50 из 40,00, осталось 24,50")
        self.page.fill("[name=amount]", "10")
        self.assertEqual((self.amounts(), self.sum_text()), (["15.5"], "Распределено 15,50 из 10,00, лишнее 5,50"))

    def test_error_keeps_input_and_can_be_fixed(self):
        self.new("130")
        self.add(self.first, "130")
        self.page.fill("[name=purpose]", "Возврат по заявлению")
        self.save()
        self.expect(self.page.locator(".refund-error")).to_contain_text("доступно к возврату 100,00, указано 130,00")
        self.assertEqual((self.amounts(), self.page.locator("[name=purpose]").input_value()),
                         (["130"], "Возврат по заявлению"))
        self.expect(self.rows().nth(0).locator(".refund-source")).to_have_value(str(self.first.pk))
        self.shot("refund-03-error")
        self.assertFalse(Payment.objects.filter(settlement_purpose=REFUND).exists())
        self.rows().nth(0).locator(".refund-amount").fill("100")
        self.add(self.second)
        self.expect(self.rows().nth(1).locator(".refund-amount")).to_have_value("30.00")
        self.save()
        self.assertEqual(self.saved().status, "posted")
        self.assertNoErrors()

    def test_incomplete_allocation_is_saved_as_a_draft_and_not_posted(self):
        self.new("120")
        self.add(self.first)
        self.save()
        self.expect(self.page.locator(".refund-error")).to_contain_text("указано 100,00 из 120,00")
        self.assertEqual(self.amounts(), ["100.00"])
        self.save("save")
        self.assertEqual(self.saved().status, "draft")
        self.expect(self.page.locator("#refund-status")).to_have_text("Черновик: распределён не полностью")

    def test_client_changed_after_choice(self):
        self.new("40")
        self.add(self.first)
        self.client_is(self.both.name)
        self.expect(self.page.locator("#refund-mismatch")).to_contain_text("отмеченные оплаты им не подходят")
        self.expect(self.rows().nth(0).locator(".refund-source.is-invalid")).to_have_value(str(self.first.pk))
        self.assertEqual(self.amounts(), ["40.00"])                 # введённое не пропало
        self.shot("refund-04-client-changed")
        self.save("save")
        self.expect(self.page.locator(".refund-error")).to_contain_text("от другого клиента")
        self.assertEqual(self.amounts(), ["40.00"])
        self.assertFalse(Payment.objects.filter(settlement_purpose=REFUND).exists())
        self.rows().nth(0).locator(".refund-source").select_option(str(self.foreign.pk))
        self.expect(self.page.locator("#refund-mismatch")).to_be_hidden()
        self.save("save")
        refund = self.saved()
        self.assertEqual((refund.counterparty, refunds.current_rows(refund.pk)),
                         (self.both, {self.foreign.pk: D("40.00")}))
        self.assertNoErrors()

    def test_purpose_changed_after_choice(self):
        self.new("40", client=self.both.name)
        self.add(self.foreign)
        self.purpose("supplier_payment")
        self.settle()
        self.expect(self.page.locator("#refund-rows")).to_be_visible()
        self.expect(self.page.locator("#refund-mismatch")).to_contain_text("Назначение изменено")
        self.save("save")
        self.expect(self.page.locator(".refund-error")).to_contain_text("Уберите строки")
        self.rows().nth(0).locator(".refund-del").click()
        self.expect(self.page.locator("#refund-rows")).to_be_hidden()
        self.save("save")
        payment = Payment.objects.get(kind="outgoing")
        self.assertEqual((payment.settlement_purpose, refunds.current_rows(payment.pk)), ("supplier_payment", {}))
        self.assertNoErrors()

    def test_section_is_only_for_customer_refunds(self):
        self.open("payment_create_out")
        for purpose, visible in (("", False), ("supplier_payment", False), ("unallocated", False), (REFUND, True)):
            self.purpose(purpose)
            self.settle()
            self.assertEqual(self.page.locator("#refund-rows").is_visible(), visible, purpose)
        self.open("payment_create_in")
        self.assertEqual(self.page.locator("#refund-rows").count(), 0)

    def test_unpost_and_repost(self):
        refund = self.refund(60, (self.first, 60))
        rival = self.refund(40, (self.first, 40), post=False)
        self.open("payment_edit", refund.pk)
        self.press("unpost")
        self.open("payment_edit", rival.pk)
        self.press("post")
        self.open("payment_edit", refund.pk)
        self.press("post")
        self.assertEqual(Payment.objects.get(pk=refund.pk).status, "posted")
        third = Payment(kind="outgoing", organization=self.org, account=self.account, counterparty=self.customer, amount=1,
                        settlement_purpose=REFUND)
        third.save()
        self.open("payment_edit", third.pk)
        self.assertEqual(self.page.locator("#refund-template").count(), 1)
        self.page.locator("#refund-add").click()
        options = self.rows().last.locator(".refund-source option").all_inner_texts()
        self.assertFalse([text for text in options if f"№ {self.first.number} " in text])   # исчерпана — не предлагается

    def test_reallocation_of_the_posted_refund_and_history(self):
        refund = self.refund(40, (self.first, 40))
        self.open("payment_edit", refund.pk)
        balance = self.account.balance
        self.rows().nth(0).locator(".refund-source").select_option(str(self.second.pk))
        self.save("save")
        self.assertEqual((refunds.current_rows(refund.pk), self.account.balance), ({self.second.pk: D("40.00")}, balance))
        self.page.locator("#refund-history summary").click()
        history = self.page.locator("#refund-history").inner_text()
        for text in (str(self.first), str(self.second), "Изменено распределение", "Было", "Стало"):
            self.assertIn(text, history)
        self.assertEqual(RefundAllocationEvent.objects.filter(refund_ref=refund.pk).order_by("-pk")[0].actor, self.user)
        self.shot("refund-05-history")
        self.assertNoErrors()

    def test_source_payment_explains_refusals(self):
        self.refund(40, (self.first, 40))
        self.open("payment_edit", self.first.pk)
        self.expect(self.page.locator("#payment-refunded")).to_contain_text("Возвращено 40,00 из 100,00")
        self.shot("refund-06-source")
        self.press("unpost")
        self.expect(self.page.locator(".alert-danger").first).to_contain_text("оформлен возврат")
        self.page.fill("[name=amount]", "39")
        self.save("save")
        self.expect(self.page.locator("body")).to_contain_text("уже возвращено 40,00")
        self.assertEqual(Payment.objects.get(pk=self.first.pk).amount, 100)

    def test_old_refund_from_the_list(self):
        old = Payment.objects.create(kind="outgoing", organization=self.org, account=self.account,
                                     counterparty=self.customer, amount=120, settlement_purpose=REFUND)
        models.QuerySet.update(Payment.objects.filter(pk=old.pk), status="posted")
        from django.apps import apps
        mark_old_refunds(apps, mock.Mock(connection=connection))
        balance = self.account.balance
        self.open("payment_list")
        self.page.goto(self.page.url + "?refund=old")
        self.expect(self.page.locator("table tbody tr")).to_have_count(1)
        self.expect(self.page.locator("table tbody")).to_contain_text("без исходной оплаты")
        self.shot("refund-07-list-old")
        self.open("payment_edit", old.pk)
        self.expect(self.page.locator("#refund-status")).to_have_text("Старый возврат: исходная оплата не указана")
        self.add(self.first)
        self.save("save")
        self.expect(self.page.locator("#refund-status")).to_have_text("Старый возврат: исходная оплата указана частично")
        self.shot("refund-08-old-partial")
        self.add(self.second)
        self.expect(self.rows().nth(1).locator(".refund-amount")).to_have_value("20.00")
        self.save("save")
        self.expect(self.page.locator("#refund-status")).to_have_text("Распределён полностью")
        self.assertFalse(LegacyRefund.objects.get(payment=old).active)
        self.assertEqual(self.account.balance, balance)
        self.assertNoErrors()

    def test_double_click_creates_one_refund(self):
        self.new("40")
        self.add(self.first)
        self.page.locator("button[name=action][value=save_post]").dblclick()
        self.page.locator("#refund-status").wait_for()
        self.assertEqual(Payment.objects.filter(settlement_purpose=REFUND).count(), 1)
        self.assertEqual(refunds.payment_money([self.first])[self.first.pk].left, 60)

    def test_stale_page(self):
        refund = self.refund(40, (self.first, 40))
        self.open("payment_edit", refund.pk)
        refunds.allocate(refund.pk, [(self.second.pk, 40)])
        self.rows().nth(0).locator(".refund-amount").fill("30")
        self.page.fill("[name=amount]", "30")
        self.save("save")
        self.expect(self.page.locator(".refund-error")).to_contain_text("Распределение изменили")
        self.assertEqual(refunds.current_rows(refund.pk), {self.second.pk: D("40.00")})

    def test_accountant_sees_payments_but_not_the_invoice_number(self):
        self.user.groups.set([Group.objects.get_or_create(name=roles.ROLE_ACCOUNTANT)[0]])
        self.new("40")
        row = self.add(self.first)
        option = row.locator(".refund-source option:checked").inner_text()
        self.assertIn("есть счёт", option)
        self.assertNotIn(str(self.first.invoice), self.page.locator("#refund-rows").inner_text())
        self.save()
        self.assertEqual(self.saved().status, "posted")
        self.assertTrue(get_user_model().objects.get(pk=self.user.pk).has_role(roles.ROLE_ACCOUNTANT))

    def test_phone(self):
        refund = self.refund(120, (self.first, 100), (self.second, 20))
        self.open("payment_edit", refund.pk)
        self.page.set_viewport_size({"width": 375, "height": 812})
        width = self.page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        self.assertLessEqual(width[0], width[1])
        self.page.locator("#refund-add").click()
        self.shot("refund-09-phone")
        self.page.goto(self.live_server_url + reverse("payment_refund_history"))
        width = self.page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        self.assertLessEqual(width[0], width[1])
        self.assertNoErrors()
