"""Корректировка остатка: два связанных поля — в настоящем браузере (Chromium, Playwright).

Вводится фактический остаток или сумма со знаком, второе поле считается сразу;
введённое сохраняется при смене кассы, даты и времени, после ошибки и после
сохранения. Пропуск — только без Playwright, Chromium или CDN (tag browser).
"""
import datetime
import random
import re
from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import tag
from django.urls import reverse

from apps.core import roles
from apps.documents.tests_browser_product_create import BrowserWorld

from .models import Account, AccountCorrection, Payment

D = Decimal
BALANCE = re.compile(r"/money/corrections/account/balance/")


@tag("browser")
class CorrectionBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0])
        self.cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH,
                                           opening_balance=10000, is_default=True)
        self.other = Account.objects.create(organization=self.org, name="Магазин", kind=Account.KIND_CASH,
                                            opening_balance="500.10")

    # ----- действия

    def open_new(self):
        self.open("cash_correction_create")

    def field(self, name):
        return self.page.locator(f"[name={name}]")

    def click(self, locator):
        with self.page.expect_navigation():
            locator.click()
        self.page.wait_for_load_state("load")

    def save(self, action="save"):
        self.click(self.page.locator(f'button[name=action][value="{action}"]'))

    def choose(self, account):
        self.field("account").select_option(str(account.pk))

    def wait_base(self, text):
        self.page.wait_for_function("t => document.getElementById('calc-base').textContent.replace(/\\s/g, '') === t",
                                    arg=text)

    def pay(self, amount, account=None):
        Payment.objects.create(kind=Payment.KIND_IN if amount > 0 else Payment.KIND_OUT, organization=self.org,
                               account=account or self.cash, counterparty=self.party, amount=abs(amount),
                               date=datetime.date(2020, 1, 1), time=datetime.time(10), status="posted",
                               settlement_purpose=Payment.PURPOSE_UNALLOCATED)

    # ----- проверки

    def shown(self):
        """(учётный, фактический, сумма, режим)."""
        return (re.sub(r"\s", "", self.page.locator("#calc-base").inner_text()),
                self.field("actual_balance").input_value(), self.field("amount").input_value(),
                self.field("input_mode").input_value())

    def last(self):
        return AccountCorrection.objects.order_by("pk").last()

    def triple(self):
        c = self.last()
        return (c.input_mode, c.balance_before, c.actual_balance, c.amount, c.status)

    def balance(self, account=None):
        return Account.objects.get(pk=(account or self.cash).pk).balance

    def asks(self):
        return self.page.evaluate("""() => {
          const leave = new Event('beforeunload', {cancelable: true});
          window.dispatchEvent(leave);
          return leave.defaultPrevented;
        }""")

    # ----- оба направления

    def test_new_form(self):
        self.open_new()
        self.assertEqual(self.shown(), ("10000,00", "", "", "actual"))
        self.assertEqual(self.page.locator("#calc-base").evaluate("e => e.tagName"), "OUTPUT")      # только чтение
        self.assertIn("Плюс — увеличить остаток, минус — уменьшить", self.page.locator("#doc-form").inner_text())
        self.assertFalse(self.asks())
        self.assertFalse(AccountCorrection.objects.exists())
        self.assertNoPageProblems()

    def test_examples_both_ways(self):
        self.open_new()
        for field, value, expected in (("amount", "-1500", ("8500.00", "-1500")), ("amount", "2000", ("12000.00", "2000")),
                                       ("actual_balance", "9000", ("9000", "-1000.00")),
                                       ("amount", "0", ("10000.00", "0")), ("actual_balance", "0", ("0", "-10000.00")),
                                       ("actual_balance", "-250.5", ("-250.5", "-10250.50")),
                                       ("amount", "-10000.01", ("-0.01", "-10000.01"))):
            self.field(field).fill(value)
            base, actual, amount, mode = self.shown()
            self.assertEqual((base, actual, amount), ("10000,00", *expected), (field, value))
            self.assertEqual(mode, "amount" if field == "amount" else "actual")
        self.assertNoPageProblems()

    def test_typed_by_keys_with_sign(self):
        self.open_new()
        self.field("amount").press_sequentially("-1500.25")
        self.assertEqual(self.shown()[1:], ("8499.75", "-1500.25", "amount"))
        for _ in range(3):
            self.field("amount").press("Backspace")
        self.assertEqual(self.shown()[1:], ("8500.00", "-1500", "amount"))

    def test_fractions_without_binary_errors(self):
        """Случайные суммы: показанное в браузере равно точному десятичному результату."""
        Account.objects.filter(pk=self.cash.pk).update(opening_balance="0.10")
        self.open_new()
        rnd = random.Random(20261129)
        samples = ["0.20", "0.07", "-0.01", "0.3", "1.1", "4.35", "-0.10"]
        samples += [str(rnd.randrange(-10 ** digits, 10 ** digits)) for digits in range(1, 13)]
        samples += [str(D(rnd.randrange(-10 ** digits, 10 ** digits)).scaleb(-2)) for digits in range(2, 15)]
        for value in samples:
            self.field("amount").fill(value)
            self.assertEqual(D(self.field("actual_balance").input_value()), D("0.10") + D(value), value)
            self.field("actual_balance").fill(value)
            self.assertEqual(D(self.field("amount").input_value()), D(value) - D("0.10"), value)
        self.assertNoPageProblems()

    def test_last_changed_field_decides(self):
        self.open_new()
        self.field("amount").fill("-1500")
        self.field("actual_balance").fill("9000")
        self.assertEqual(self.shown()[1:], ("9000", "-1000.00", "actual"))
        self.field("amount").fill("-700.50")
        self.assertEqual(self.shown()[1:], ("9299.50", "-700.50", "amount"))
        self.save()
        self.assertEqual(self.triple(), ("amount", D("10000"), D("9299.50"), D("-700.50"), "draft"))
        self.assertNoPageProblems()

    def test_cleared_field_is_not_zero(self):
        self.open_new()
        for entered, computed in (("amount", "actual_balance"), ("actual_balance", "amount")):
            self.field(entered).fill("500")
            self.assertNotEqual(self.field(computed).input_value(), "")
            self.field(entered).fill("")
            self.assertEqual((self.field(entered).input_value(), self.field(computed).input_value()), ("", ""))
            self.page.locator('button[name=action][value="save"]').click()      # обязательное поле не пускает браузер
            self.page.wait_for_timeout(200)
            self.assertFalse(AccountCorrection.objects.exists())
            self.assertTrue(self.field(entered).evaluate("e => e.validity.valueMissing"))
            self.assertFalse(self.field(computed).evaluate("e => e.required"))
        self.assertIn("/cash/new/", self.page.url)

    def test_unfinished_or_wrong_input_gives_no_result(self):
        self.open_new()
        for keys in ("-", "1.234"):
            self.field("amount").fill("")
            self.field("amount").press_sequentially(keys)
            self.assertEqual(self.field("actual_balance").input_value(), "", keys)
        self.page.locator('button[name=action][value="save"]').click()
        self.page.wait_for_timeout(200)
        self.assertFalse(AccountCorrection.objects.exists())                    # три знака не пускает браузер

    # ----- касса, дата, время

    def test_other_cash_keeps_entered_value(self):
        self.open_new()
        self.field("amount").fill("-100.05")
        self.choose(self.other)
        self.wait_base("500,10")
        self.assertEqual(self.shown()[1:], ("400.05", "-100.05", "amount"))
        self.choose(self.cash)
        self.wait_base("10000,00")
        self.assertEqual(self.shown()[1:], ("9899.95", "-100.05", "amount"))
        self.field("actual_balance").fill("450")
        self.choose(self.other)
        self.wait_base("500,10")
        self.assertEqual(self.shown()[1:], ("450", "-50.10", "actual"))
        self.save("save_post")
        self.assertEqual(self.triple(), ("actual", D("500.10"), D("450"), D("-50.10"), "posted"))
        self.assertEqual((self.balance(), self.balance(self.other)), (D("10000"), D("450")))
        self.assertNoPageProblems()

    def test_no_cash_chosen(self):
        self.open_new()
        self.field("amount").fill("5")
        self.field("account").select_option("")
        self.wait_base("—")
        self.assertEqual(self.shown()[1:], ("", "5", "amount"))
        self.choose(self.other)
        self.wait_base("500,10")
        self.assertEqual(self.shown()[1:], ("505.10", "5", "amount"))

    def test_date_and_time_change_base(self):
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=self.cash, counterparty=self.party,
                               amount=700, date=datetime.date(2026, 10, 14), time=datetime.time(12), status="posted",
                               settlement_purpose=Payment.PURPOSE_UNALLOCATED)
        self.open_new()
        self.field("amount").fill("-100")
        self.field("date").fill("2026-10-14")
        self.field("time").fill("11:00")
        self.field("time").dispatch_event("change")
        self.wait_base("10000,00")
        self.assertEqual(self.shown()[1:], ("9900.00", "-100", "amount"))
        self.field("time").fill("13:00")
        self.wait_base("10700,00")
        self.assertEqual(self.shown()[1:], ("10600.00", "-100", "amount"))
        self.field("date").fill("2026-10-13")
        self.wait_base("10000,00")
        self.save()
        self.assertEqual(self.triple(), ("amount", D("10000"), D("9900"), D("-100"), "draft"))

    def test_organization_does_not_change_values(self):
        self.open_new()
        self.field("amount").fill("-100")
        self.field("organization").select_option(label="Без НДС")
        self.assertEqual(self.shown(), ("10000,00", "9900.00", "-100", "amount"))

    def hold_balance(self):
        """Ответы об остатке задерживаются; abort() не действует — проверяется номер запроса."""
        self.context.add_init_script("AbortController.prototype.abort = function () {};")
        held = []
        self.context.route(BALANCE, lambda route: held.append(route))
        self.addCleanup(self.context.unroute_all, behavior="ignoreErrors")
        return held

    def wait_held(self, held, count):
        for _ in range(50):
            if len(held) >= count:
                return
            self.page.wait_for_timeout(50)
        self.fail(f"запросов остатка: {len(held)}, ждали {count}")

    def test_late_answer_for_previous_cash_is_ignored(self):
        held = self.hold_balance()
        self.open_new()
        self.field("amount").fill("-100")
        self.choose(self.other)                             # запрос 1 — «Магазин»
        self.wait_held(held, 1)
        self.assertEqual(self.shown(), ("считается…", "", "-100", "amount"))     # остаток прежней кассы не показан
        self.choose(self.cash)                              # запрос 2 — «Касса»
        self.wait_held(held, 2)
        held[1].continue_()
        self.wait_base("10000,00")
        held[0].continue_()                                 # ответ для «Магазина» пришёл последним
        self.page.wait_for_timeout(400)
        self.assertEqual(self.shown(), ("10000,00", "9900.00", "-100", "amount"))
        self.assertNoPageProblems()

    def test_late_answer_arriving_first_is_ignored_too(self):
        held = self.hold_balance()
        self.open_new()
        self.field("actual_balance").fill("300")
        self.choose(self.other)
        self.wait_held(held, 1)
        self.choose(self.cash)
        self.wait_held(held, 2)
        held[0].continue_()
        self.page.wait_for_timeout(400)
        self.assertEqual(self.shown(), ("считается…", "300", "", "actual"))
        held[1].continue_()
        self.wait_base("10000,00")
        self.assertEqual(self.shown()[1:], ("300", "-9700.00", "actual"))

    def test_value_typed_while_waiting(self):
        held = self.hold_balance()
        self.open_new()
        self.field("amount").fill("-100")
        self.choose(self.other)
        self.wait_held(held, 1)
        self.field("actual_balance").fill("250.05")         # пользователь передумал, пока шёл запрос
        held[0].continue_()
        self.wait_base("500,10")
        self.assertEqual(self.shown()[1:], ("250.05", "-250.05", "actual"))

    def test_balance_request_failure_leaves_decision_to_server(self):
        self.context.route(BALANCE, lambda route: route.fulfill(status=500, body=""))
        self.open_new()
        self.field("amount").fill("-100")
        self.choose(self.other)
        self.page.wait_for_function("document.getElementById('calc-base').textContent.includes('не удалось')")
        self.assertEqual(self.shown()[1:], ("", "-100", "amount"))
        self.save("save_post")
        self.assertEqual(self.triple(), ("amount", D("500.10"), D("400.10"), D("-100"), "posted"))

    def test_saved_before_balance_arrived(self):
        held = self.hold_balance()
        self.open_new()
        self.field("amount").fill("-100")
        self.choose(self.other)
        self.wait_held(held, 1)
        self.save()
        self.assertEqual(self.triple(), ("amount", D("500.10"), D("400.10"), D("-100"), "draft"))

    # ----- жизнь документа

    def test_save_reopen_post_unpost(self):
        self.open_new()
        self.field("amount").fill("-1500.50")
        self.save()
        self.assertEqual(self.shown(), ("10000,00", "8499.50", "-1500.50", "amount"))
        self.assertIn("Введена сумма корректировки: она не меняется", self.page.locator("main").inner_text())
        self.assertFalse(self.asks())                                           # открытие и расчёт — не правка
        self.click(self.page.locator('button[formaction*="/post/"]'))
        self.assertEqual((self.triple()[4], self.balance()), ("posted", D("8499.50")))
        self.assertEqual(self.shown(), ("10000,00", "8499.50", "-1500.50", "amount"))   # своё движение не учтено
        self.field("amount").fill("-500")
        self.assertEqual(self.shown()[1], "9500.00")
        self.choose(self.other)
        self.wait_base("500,10")
        self.choose(self.cash)
        self.wait_base("10000,00")                                              # и после пересчёта по запросу — без неё
        self.save()
        self.assertEqual((self.triple(), self.balance()),
                         (("amount", D("10000"), D("9500"), D("-500"), "posted"), D("9500")))
        self.click(self.page.locator('button[formaction*="/unpost/"]'))
        self.assertEqual((self.triple()[4], self.balance()), ("draft", D("10000")))
        self.assertEqual(self.shown(), ("10000,00", "9500.00", "-500.00", "amount"))
        self.assertNoPageProblems()

    def test_balance_changed_after_opening(self):
        self.open_new()
        self.field("amount").fill("-1500")
        self.pay(-3000)                                                         # пока форма открыта
        self.assertEqual(self.shown()[1], "8500.00")
        self.save("save_post")
        self.assertEqual(self.triple(), ("amount", D("7000"), D("5500"), D("-1500"), "posted"))
        self.open_new()
        self.field("actual_balance").fill("9000")
        self.pay(1000)
        self.save("save_post")
        self.assertEqual(self.triple(), ("actual", D("6500"), D("9000"), D("2500"), "posted"))
        self.assertEqual(self.balance(), D("9000"))

    def test_old_document_opens_in_actual_mode(self):
        old = AccountCorrection(organization=self.org, account=self.cash, actual_balance=9000)
        old.save()
        self.open("account_correction_edit", old.pk)
        self.assertEqual(self.shown(), ("10000,00", "9000.00", "-1000.00", "actual"))
        self.pay(1000)
        self.save("save_post")
        self.assertEqual(self.triple(), ("actual", D("11000"), D("9000"), D("-2000"), "posted"))

    def test_server_error_keeps_entered_value_and_mode(self):
        taken = AccountCorrection(organization=self.org, account=self.cash, actual_balance=10000, number="77")
        taken.save()
        self.open_new()
        self.field("amount").fill("-1500")
        self.field("number").fill("77")
        self.choose(self.other)
        self.wait_base("500,10")
        self.save()
        self.assertIn("Номер 77 уже есть", self.page.locator("main").inner_text())
        self.assertEqual(self.shown(), ("500,10", "-999.90", "-1500", "amount"))
        self.assertTrue(self.asks())                                            # введённое ещё не сохранено
        self.assertEqual(AccountCorrection.objects.count(), 1)
        self.field("number").fill("78")
        self.save()
        self.assertEqual(self.triple(), ("amount", D("500.10"), D("-999.90"), D("-1500"), "draft"))

    def test_changed_field_asks_before_leaving(self):
        for name in ("amount", "actual_balance"):
            self.open_new()
            self.assertFalse(self.asks())
            self.field(name).fill("5")
            self.assertTrue(self.asks())
            self.page.get_by_role("link", name="Закрыть").click()
            self.page.locator("#unsavedModal.show").wait_for()

    def test_double_click_creates_one(self):
        self.open_new()
        self.field("amount").fill("-1500")
        with self.page.expect_navigation():
            self.page.locator('button[name=action][value="save_post"]').dblclick()
        self.page.wait_for_load_state("networkidle")
        self.assertEqual((AccountCorrection.objects.count(), self.balance()), (1, D("8500")))

    def test_bank_account_form(self):
        Account.objects.create(organization=self.org, name="Р/с", kind=Account.KIND_BANK, opening_balance="20.30",
                               is_default=True)
        self.open("bank_correction_create")
        self.field("amount").fill("-0.10")
        self.assertEqual(self.shown(), ("20,30", "20.20", "-0.10", "amount"))
        self.assertIn(reverse("bank_correction_create"), self.page.url)
        self.save("save_post")
        self.assertEqual(self.triple(), ("amount", D("20.30"), D("20.20"), D("-0.10"), "posted"))
        self.assertNoPageProblems()
