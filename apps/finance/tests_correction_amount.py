"""Корректировка денежного остатка: вводится фактический остаток или сумма корректировки.

Форма заполняется из разметки страницы и отправляется, как это делает браузер.
Введённое значение постоянно, второе вычисляет сервер — при сохранении, проведении
и изменении более ранних документов (services.correction_result).
"""
import datetime
import json
import threading
from decimal import Decimal
from io import StringIO
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core import roles
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import Organization, SubmitToken
from apps.sales.tests_invoice_copy import PageForm

from . import services
from .forms import AccountCorrectionForm
from .models import Account, AccountCorrection, Payment, SettlementCorrection
from .services import PaymentError
from .tests_correction_history import DAY, Book, at

D = Decimal
POSTGRES = connection.vendor == "postgresql"
ACTUAL, AMOUNT = AccountCorrection.MODE_ACTUAL, AccountCorrection.MODE_AMOUNT


def html(response):
    return response.content.decode()


def texts(response):
    return " | ".join(str(m) for m in get_messages(response.wsgi_request))


class Desk(Book):
    """Касса с учётным остатком 10 000 и работа с формой корректировки."""

    def open_desk(self, opening="10000"):
        self.setup_book(opening)
        self.people = {}
        for name, role in (("admin", roles.ROLE_ADMIN), ("manager", roles.ROLE_MANAGER),
                           ("accountant", roles.ROLE_ACCOUNTANT), ("keeper", roles.ROLE_STOREKEEPER), ("nobody", None)):
            user = self.people[name] = get_user_model().objects.create(username=name)
            if role:
                user.groups.add(Group.objects.get_or_create(name=role)[0])
        self.client = self.as_user("accountant")

    def as_user(self, name, **kwargs):
        client = Client(**kwargs)
        client.force_login(self.people[name])
        return client

    def url(self, correction=None):
        return (reverse("account_correction_edit", args=[correction.pk]) if correction
                else reverse("cash_correction_create"))

    def page(self, correction=None):
        response = self.client.get(self.url(correction))
        assert response.status_code == 200, response.status_code
        return response

    def values(self, correction=None):
        return PageForm(html(self.page(correction))).values

    def send(self, correction=None, values=None, client=None, **changes):
        data = {**(values or self.values(correction)), "action": "save", **changes}
        return (client or self.client).post(self.url(correction), data)

    def by_amount(self, amount, **kwargs):
        return self.send(**{"input_mode": AMOUNT, "amount": amount, "actual_balance": "", "date": "2026-10-14",
                            "time": "18:00", **kwargs})

    def by_actual(self, actual, **kwargs):
        return self.send(**{"input_mode": ACTUAL, "actual_balance": actual, "amount": "", "date": "2026-10-14",
                            "time": "18:00", **kwargs})

    def last(self):
        return AccountCorrection.objects.order_by("pk").last()

    def triple(self, correction=None):
        c = AccountCorrection.objects.get(pk=(correction or self.last()).pk)
        return (c.balance_before, c.actual_balance, c.amount)

    def assertTriple(self, before, actual, amount, correction=None):
        self.assertEqual(self.triple(correction), (D(before), D(actual), D(amount)))
        self.assertEqual(services.correction_history_differences(), [])

    def assertNothingCreated(self):
        self.assertFalse(AccountCorrection.objects.exists())
        self.assertEqual(self.balance(), D("10000.00"))


class DeskTestCase(Desk, TestCase):
    def setUp(self):
        self.open_desk()


class TwoFieldsTests(DeskTestCase):
    def test_new_form_shows_base_and_empty_fields(self):
        response = self.page()
        values = PageForm(html(response)).values
        self.assertEqual((values["input_mode"], values["actual_balance"], values["amount"]), (ACTUAL, "", ""))
        self.assertContains(response, 'data-base="10000.00"')
        self.assertContains(response, "Плюс — увеличить остаток, минус — уменьшить.")
        self.assertContains(response, 'id="calc-base"')
        self.assertNotIn("balance_before", values)                          # учётный остаток не поле ввода
        for page in (response, self.by_amount(""), self.page(self.count("К", "18:00", 1, post=False))):
            self.assertNotRegex(html(page), r"\{[#%{]|[#%}]\}")               # разметка шаблона не видна на странице

    def test_examples(self):
        for send, value, actual, amount in ((self.by_amount, "-1500", "8500", "-1500"),
                                            (self.by_amount, "2000", "12000", "2000"),
                                            (self.by_amount, "+2000", "12000", "2000"),
                                            (self.by_actual, "9000", "9000", "-1000")):
            with self.subTest(value=value):
                AccountCorrection.objects.all().delete()
                self.assertEqual(send(value).status_code, 302)
                self.assertTriple("10000", actual, amount)
                self.assertEqual(self.last().input_mode, AMOUNT if send == self.by_amount else ACTUAL)
                self.assertEqual(self.balance(), D("10000"))                # черновик на деньги не влияет
                self.last().post()
                self.assertTriple("10000", actual, amount)
                self.assertEqual(self.balance(), D(actual))

    def test_save_and_post_by_one_button(self):
        self.by_amount("-1500", action="save_post")
        self.assertEqual((self.last().status, self.balance()), ("posted", D("8500")))

    def test_fractions_are_exact(self):
        Account.objects.filter(pk=self.cash.pk).update(opening_balance=D("0.10"))
        for amount, actual in (("0.20", "0.30"), ("-0.07", "0.03"), ("0.01", "0.11"), ("1.1", "1.20"), (".5", "0.60"),
                               ("-0.1", "0.00"), ("1234567.89", "1234567.99")):
            AccountCorrection.objects.all().delete()
            self.by_amount(amount)
            self.assertTriple("0.10", actual, amount)
        for actual, amount in (("0.30", "0.20"), ("0.03", "-0.07"), ("1.15", "1.05")):
            AccountCorrection.objects.all().delete()
            self.by_actual(actual)
            self.assertTriple("0.10", actual, amount)

    def test_zero_is_a_value(self):
        self.by_amount("0", action="save_post")                             # нулевую и раньше можно было провести
        self.assertTriple("10000", "10000", "0")
        self.assertEqual((self.last().status, self.balance()), ("posted", D("10000")))
        AccountCorrection.objects.all().delete()
        self.by_actual("0", action="save_post")
        self.assertTriple("10000", "0", "-10000")
        self.assertEqual(self.balance(), D("0"))
        values = self.values(self.last())
        self.assertEqual((values["actual_balance"], values["amount"]), ("0.00", "-10000.00"))

    def test_empty_is_not_zero(self):
        """Введённое поле очищено: ошибка. Ни ноль, ни второе поле вместо него не берутся."""
        for mode, other in ((ACTUAL, "amount"), (AMOUNT, "actual_balance")):
            entered = AccountCorrectionForm.INPUTS[mode]
            for empty, message in (("", "Обязательное поле."), ("   ", "Введите число.")):
                response = self.send(input_mode=mode, **{entered: empty, other: "7000"})
                self.assertEqual(response.context["form"].errors, {entered: [message]})
                self.assertIn(f'<div class="text-danger small">{message}</div>', html(response))
                self.assertNothingCreated()
            response = self.send(values={k: v for k, v in self.values().items() if k != entered},
                                 input_mode=mode, **{other: "7000"})
            self.assertEqual(list(response.context["form"].errors), [entered])
            self.assertNothingCreated()

    def test_wrong_numbers_have_usual_messages(self):
        for mode, entered in AccountCorrectionForm.INPUTS.items():
            for value, message in (("abc", "Введите число."), ("1,5", "Введите число."), ("--5", "Введите число."),
                                   ("NaN", "Введите число."), ("Infinity", "Введите число."),
                                   ("1 500", "Введите число."),
                                   ("1.234", "Убедитесь, что вы ввели не более 2 цифр"),
                                   ("12345678901234.00", "Убедитесь, что вы ввели не более")):
                response = self.send(input_mode=mode, **{entered: value})
                self.assertContains(response, message, msg_prefix=f"{entered}={value}")
                self.assertEqual(list(response.context["form"].errors), [entered])
                self.assertEqual(PageForm(html(response)).values[entered], value)      # введённое не потеряно
                self.assertNothingCreated()

    def test_negative_actual_balance_is_allowed_as_before(self):
        self.by_actual("-250.50", action="save_post")
        self.assertTriple("10000", "-250.50", "-10250.50")
        AccountCorrection.objects.all().delete()
        self.by_amount("-10250.50", action="save_post")
        self.assertTriple("10000", "-250.50", "-10250.50")
        self.assertEqual(self.balance(), D("-250.50"))

    def test_computed_value_must_fit(self):
        response = self.by_amount("9999999999999.99")
        self.assertContains(response, "слишком большим числом")
        self.assertEqual(list(response.context["form"].errors), ["amount"])
        response = self.by_actual("-9999999999999.99")
        self.assertEqual(list(response.context["form"].errors), ["actual_balance"])
        self.assertNothingCreated()
        self.by_amount("9999999989999.99")                                  # ровно предел
        self.assertTriple("10000", "9999999999999.99", "9999999989999.99")


class ServerDecidesTests(DeskTestCase):
    def test_computed_field_and_base_of_request_are_ignored(self):
        self.by_amount("-1500", actual_balance="999999", balance_before="5", base="5")
        self.assertTriple("10000", "8500", "-1500")
        AccountCorrection.objects.all().delete()
        self.by_actual("9000", amount="777", balance_before="5")
        self.assertTriple("10000", "9000", "-1000")

    def test_garbage_in_computed_field_does_not_matter(self):
        for garbage in ("abc", "1.2345", "9" * 40, "NaN", ""):
            AccountCorrection.objects.all().delete()
            self.assertEqual(self.by_amount("-1500", actual_balance=garbage).status_code, 302)
            self.assertTriple("10000", "8500", "-1500")
            AccountCorrection.objects.all().delete()
            self.assertEqual(self.by_actual("9000", amount=garbage).status_code, 302)
            self.assertTriple("10000", "9000", "-1000")

    def test_mode_is_required_and_checked(self):
        data = {k: v for k, v in self.values().items() if k != "input_mode"}
        for mode in (None, "", "both", "ACTUAL", "actual ", "amount,actual", "0"):
            body = {**data, "actual_balance": "9000", "amount": "-1500"}
            response = self.send(values=body if mode is None else {**body, "input_mode": mode})
            self.assertContains(response, "Не указано, что введено", msg_prefix=str(mode))
            self.assertEqual(list(response.context["form"].errors), ["input_mode"])
            values = PageForm(html(response)).values
            self.assertEqual((values["actual_balance"], values["amount"]), ("9000", "-1500"))
            self.assertNothingCreated()

    def test_service_fields_cannot_be_posted(self):
        self.by_amount("-1500", status="posted", balance_before="1", created_at="2020-01-01")
        self.assertEqual((self.last().status, self.balance()), ("draft", D("10000")))

    def test_foreign_cash_is_refused_in_both_modes(self):
        foreign = Account.objects.create(organization=Organization.objects.create(name="Б"), name="Чужая",
                                         kind=Account.KIND_CASH)
        for send, value in ((self.by_amount, "-1500"), (self.by_actual, "9000")):
            response = send(value, account=foreign.pk)
            self.assertContains(response, "принадлежит организации")
            self.assertNothingCreated()

    def test_error_keeps_mode_value_and_return_to_work(self):
        response = self.by_amount("-1500", account="")
        values = PageForm(html(response)).values
        self.assertEqual((values["input_mode"], values["amount"]), (AMOUNT, "-1500"))
        self.assertContains(response, 'data-base=""')
        self.assertContains(response, "data-unsaved")
        self.assertNothingCreated()
        fixed = self.client.post(self.url(), {**values, "account": self.cash.pk, "action": "save"})
        self.assertEqual(fixed.status_code, 302)
        self.assertTriple("10000", "8500", "-1500")

    def test_repeated_submission_creates_one(self):
        values = self.values()
        answers = [self.by_amount("-1500", values=values, action="save_post") for _ in range(3)]
        self.assertEqual(AccountCorrection.objects.count(), 1)
        self.assertEqual({a["Location"] for a in answers}, {self.url(self.last())})
        self.assertEqual(self.balance(), D("8500"))

    def test_error_does_not_spend_the_form(self):
        """Форма с ошибкой ничего не создала: исправленная с той же страницы (кнопка «Назад»,
        тот же токен) сохраняется. Было: молча возвращалась пустая форма, как при повторе."""
        values = self.values()
        self.assertEqual(self.by_amount("", values=values).status_code, 200)
        self.assertFalse(SubmitToken.objects.exists())
        self.by_amount("-1500", values=values)
        self.assertTriple("10000", "8500", "-1500")
        url = reverse("settlement_correction_create")
        data = {**PageForm(html(self.client.get(url))).values, "counterparty": self.customer.pk, "side": "sales",
                "direction": "they_owe", "amount": "", "action": "save"}
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.client.post(url, {**data, "amount": "5"})
        self.assertEqual(SettlementCorrection.objects.get().amount, D("5"))

    def test_rights_are_as_before(self):
        values = self.values()
        for name in ("keeper", "nobody"):
            response = self.send(values=values, client=self.as_user(name), input_mode=AMOUNT, amount="-1500")
            self.assertEqual(response.status_code, 403)
        self.assertNothingCreated()
        for name in ("admin", "manager", "accountant"):
            AccountCorrection.objects.all().delete()
            SubmitToken.objects.all().delete()
            self.assertEqual(self.by_amount("-1500", values=values, client=self.as_user(name)).status_code, 302)

    def test_opening_form_writes_nothing(self):
        self.by_amount("-1500", action="save_post")
        before = self.state()
        with CaptureQueriesContext(connection) as queries:
            self.page()
            self.page(self.last())
            self.client.get(reverse("account_balance_before"),
                            {"account": self.cash.pk, "date": "2026-10-14", "time": "18:00"})
        self.assertFalse([q for q in queries.captured_queries
                          if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))])
        self.assertEqual(self.state(), before)


class IntentTests(DeskTestCase):
    """Введённое остаётся введённым: остаток изменился до сохранения, до проведения и после него."""

    def test_balance_changed_between_opening_and_saving(self):
        values = self.values()
        self.pay("П", "17:00", -3000)                                       # пока форма открыта
        self.by_actual("9000", values=values, action="save_post")
        self.assertTriple("7000", "9000", "2000")                           # конечный остаток — как задан
        self.assertEqual(self.balance(), D("9000"))
        self.last().delete()
        values = self.values()
        self.pay("П2", "17:30", 500)
        self.by_amount("-1500", values=values, action="save_post")
        self.assertTriple("7500", "6000", "-1500")                          # изменение — как задано
        self.assertEqual(self.balance(), D("6000"))

    def test_balance_changed_between_saving_and_posting(self):
        self.by_amount("-1500")
        by_amount = self.last()
        self.by_actual("9000", time="19:00")
        by_actual = self.last()
        self.pay("П", "17:00", -3000)
        self.assertTriple("7000", "5500", "-1500", by_amount)               # черновик уточнился, сумма прежняя
        self.assertTriple("7000", "9000", "2000", by_actual)
        for correction in (by_amount, by_actual):
            self.client.post(reverse("account_correction_post", args=[correction.pk]))
        self.assertTriple("7000", "5500", "-1500", by_amount)
        self.assertTriple("5500", "9000", "3500", by_actual)
        self.assertEqual(self.balance(), D("9000"))

    def test_earlier_history_changed_after_posting(self):
        self.by_amount("-1500", action="save_post")
        correction = self.last()
        payment = self.pay("П", "17:00", 1000)                              # задним числом
        self.assertTriple("11000", "9500", "-1500", correction)
        self.assertEqual(self.balance(), D("9500"))
        Payment.objects.get(pk=payment.pk).unpost()
        self.assertTriple("10000", "8500", "-1500", correction)
        cash = Account.objects.get(pk=self.cash.pk)
        cash.opening_balance = D("20000")
        cash.save()
        self.assertTriple("20000", "18500", "-1500", correction)
        self.pay("П19", "19:00", 30)                                        # после корректировки
        self.assertTriple("20000", "18500", "-1500", correction)
        self.assertEqual(self.balance(), D("18530"))

    def test_posted_actual_mode_still_fixes_the_fact(self):
        self.by_actual("9000", action="save_post")
        self.pay("П", "17:00", 1000)
        self.assertTriple("11000", "9000", "-2000")
        self.assertEqual(self.balance(), D("9000"))

    def test_chain_of_both_kinds(self):
        self.by_actual("9000", time="10:00", action="save_post")
        first = self.last()
        self.by_amount("-1500", time="12:00", action="save_post")
        second = self.last()
        self.by_actual("7000", time="14:00", action="save_post")
        third = self.last()
        self.by_amount("250", time="16:00", action="save_post")
        fourth = self.last()
        self.assertEqual([self.triple(c) for c in (first, second, third, fourth)],
                         [(D(a), D(b), D(c)) for a, b, c in ((10000, 9000, -1000), (9000, 7500, -1500),
                                                             (7500, 7000, -500), (7000, 7250, 250))])
        self.pay("П11", "11:00", 100)
        self.assertTriple("9100", "7600", "-1500", second)
        self.assertTriple("7600", "7000", "-600", third)                    # факт на 14:00 прежний
        self.assertTriple("7000", "7250", "250", fourth)
        self.assertEqual(self.balance(), D("7250"))

    def test_unpost_repost_and_comment_keep_entered_value(self):
        self.by_amount("-1500", action="save_post")
        correction = self.last()
        before = self.state()
        self.client.post(reverse("account_correction_post", args=[correction.pk]))     # повторное проведение
        self.assertEqual(self.state(), before)
        self.send(correction, comment="только комментарий")
        self.assertEqual((self.last().comment, self.last().status), ("только комментарий", "posted"))
        self.assertTriple("10000", "8500", "-1500")
        self.client.post(reverse("account_correction_unpost", args=[correction.pk]))
        self.assertEqual(self.balance(), D("10000"))
        self.assertTriple("10000", "8500", "-1500")
        self.pay("П", "17:00", 1000)
        self.assertTriple("11000", "9500", "-1500")
        self.client.post(reverse("account_correction_post", args=[correction.pk]))
        self.assertTriple("11000", "9500", "-1500")
        self.client.post(reverse("account_correction_delete", args=[correction.pk]))
        self.assertEqual(self.balance(), D("11000"))

    def test_saved_and_reopened(self):
        self.by_amount("-1500.50")
        values = self.values(self.last())
        self.assertEqual((values["input_mode"], values["amount"], values["actual_balance"]),
                         (AMOUNT, "-1500.50", "8499.50"))
        self.assertContains(self.page(self.last()), "Введена сумма корректировки: она не меняется")
        self.send(self.last())                                              # сохранено без правок
        self.assertTriple("10000", "8499.50", "-1500.50")
        self.assertEqual(self.last().input_mode, AMOUNT)
        AccountCorrection.objects.all().delete()
        self.by_actual("9000")
        values = self.values(self.last())
        self.assertEqual((values["input_mode"], values["amount"], values["actual_balance"]),
                         (ACTUAL, "-1000.00", "9000.00"))
        self.assertContains(self.page(self.last()), "Введён фактический остаток: он не меняется")

    def test_mode_can_be_changed_by_editing(self):
        self.by_amount("-1500", action="save_post")
        self.send(self.last(), input_mode=ACTUAL, actual_balance="9000")
        self.assertTriple("10000", "9000", "-1000")
        self.pay("П", "17:00", 1000)
        self.assertTriple("11000", "9000", "-2000")
        self.send(self.last(), input_mode=AMOUNT, amount="500")
        self.assertTriple("11000", "11500", "500")
        Payment.objects.all().delete()
        self.assertTriple("10000", "10500", "500")

    def test_later_documents_are_untouched(self):
        self.pay("П19", "19:00", 30)
        self.by_amount("-1500", action="save_post")
        self.assertTriple("10000", "8500", "-1500")                         # платёж позже — в учётный не входит
        self.assertEqual(self.balance(), D("8530"))


class EditingPostedTests(DeskTestCase):
    """Правка проведённой корректировки не учитывает её собственное движение дважды."""

    def setUp(self):
        super().setUp()
        self.by_amount("-1500", action="save_post")
        self.correction = self.last()

    def test_form_shows_base_without_own_movement(self):
        page = self.page(self.correction)
        self.assertContains(page, 'data-base="10000.00"')
        self.assertContains(page, f'data-correction="{self.correction.pk}"')

    def test_amount_changed(self):
        self.send(self.correction, input_mode=AMOUNT, amount="-500")
        self.assertTriple("10000", "9500", "-500")
        self.assertEqual((self.balance(), self.last().status), (D("9500"), "posted"))

    def test_moved_later_and_earlier(self):
        self.pay("П19", "19:00", 30)
        self.send(self.correction, time="20:00")
        self.assertTriple("10030", "8530", "-1500")
        self.send(self.correction, time="09:00")
        self.assertTriple("10000", "8500", "-1500")
        self.send(self.correction, date="2026-10-20")
        self.assertTriple("10030", "8530", "-1500")
        self.assertEqual(self.balance(), D("8530"))

    def test_moved_to_other_cash(self):
        other = self.new_cash("Вторая", "400")
        self.pay("П", "17:00", 100, cash=other)
        self.send(self.correction, account=other.pk)
        self.assertTriple("500", "-1000", "-1500")
        self.assertEqual((self.balance(), self.balance(other)), (D("10000"), D("-1000")))
        self.send(self.correction, account=self.cash.pk, input_mode=ACTUAL, actual_balance="9000")
        self.assertTriple("10000", "9000", "-1000")
        self.assertEqual((self.balance(), self.balance(other)), (D("9000"), D("500")))

    def test_failed_edit_changes_nothing(self):
        before = self.state()
        for changes in ({"amount": ""}, {"amount": "x"}, {"account": ""}, {"input_mode": "x"}, {"date": "x"}):
            self.assertEqual(self.send(self.correction, **changes).status_code, 200)
        self.assertEqual(self.state(), before)

    def test_bank_account_form_works_too(self):
        bank = Account.objects.create(organization=self.org, name="Р/с", kind=Account.KIND_BANK, opening_balance=500)
        values = PageForm(html(self.client.get(reverse("bank_correction_create")))).values
        self.client.post(reverse("bank_correction_create"),
                         {**values, "input_mode": AMOUNT, "amount": "-100.10", "action": "save_post"})
        self.assertEqual(self.balance(bank), D("399.90"))


class OldDocumentsTests(DeskTestCase):
    def test_existing_code_path_is_actual_mode(self):
        """Создание без режима (прежние вызовы модели) — «фактический остаток»."""
        correction = self.count("К", "18:00", 9000)
        self.assertEqual(self.fresh("К").input_mode, ACTUAL)
        self.assertTriple("10000", "9000", "-1000", correction)
        values = self.values(correction)
        self.assertEqual((values["input_mode"], values["actual_balance"]), (ACTUAL, "9000.00"))

    def test_row_written_without_the_column(self):
        """Прежняя версия программы после отката кода пишет строку без input_mode."""
        self.count("К", "18:00", 9000)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO finance_accountcorrection (number, date, time, organization_id, account_id, "
                "balance_before, actual_balance, amount, comment, status, created_at) "
                "SELECT 'СТ-1', date, '20:00', organization_id, account_id, 9000, 8000, -1000, '', 'posted', created_at "
                "FROM finance_accountcorrection")
        old = AccountCorrection.objects.get(number="СТ-1")
        self.assertEqual(old.input_mode, ACTUAL)
        self.assertEqual(services.correction_history_differences(), [])
        self.pay("П", "19:00", 500)
        self.assertTriple("9500", "8000", "-1500", old)

    def test_unknown_mode_is_rejected_by_database(self):
        self.count("К", "18:00", 9000)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AccountCorrection._base_manager.update(input_mode="other")

    def test_modes_of_model_and_services_are_the_same(self):
        self.assertEqual((ACTUAL, AMOUNT), (services.MODE_ACTUAL, services.MODE_AMOUNT))
        self.assertEqual(set(AccountCorrectionForm.INPUTS), {ACTUAL, AMOUNT})

    def test_settlement_correction_is_separate(self):
        """Корректировка взаиморасчётов к денежной не относится и остаток кассы не меняет."""
        self.by_amount("-1500", action="save_post")
        before = self.state()
        SettlementCorrection.objects.create(organization=self.org, counterparty=self.customer, amount=D("77")).post()
        self.assertEqual(self.state(), before)
        self.assertNotIn("input_mode", {f.name for f in SettlementCorrection._meta.fields})


class MassAndDiagnosticsTests(DeskTestCase):
    def setUp(self):
        super().setUp()
        self.by_amount("-1500", action="save_post")
        self.correction = self.last()

    def test_bulk_paths_follow_the_mode(self):
        rows = AccountCorrection.objects.filter(pk=self.correction.pk)
        rows.update(amount=D("-500"))
        self.assertTriple("10000", "9500", "-500")
        rows.update(actual_balance=D("1"))                                  # вычисляемое: введена сумма
        self.assertTriple("10000", "9500", "-500")
        rows.update(input_mode=ACTUAL, actual_balance=D("9000"))
        self.assertTriple("10000", "9000", "-1000")
        correction = self.last()
        correction.input_mode, correction.amount = AMOUNT, D("700")
        AccountCorrection.objects.bulk_update([correction], ["input_mode", "amount"])
        self.assertTriple("10000", "10700", "700")
        AccountCorrection.objects.bulk_create([AccountCorrection(
            organization=self.org, account=self.cash, input_mode=AMOUNT, amount=D("-200"), date=DAY, time=at("20:00"),
            status="posted", number="М-1")])
        self.assertTriple("10700", "10500", "-200", AccountCorrection.objects.get(number="М-1"))
        self.assertEqual(self.balance(), D("10500"))

    def test_model_save_recalc_and_partial_save(self):
        correction = AccountCorrection.objects.get(pk=self.correction.pk)
        correction.amount = D("100")
        correction.recalc()
        self.assertEqual((correction.balance_before, correction.actual_balance), (D("10000"), D("10100")))
        correction.save()
        self.assertEqual(correction.actual_balance, D("10100"))
        self.assertTriple("10000", "10100", "100")
        correction.comment = "x"
        correction.amount = D("999")                                        # в памяти, не записывается
        correction.save(update_fields=["comment"])
        self.assertTriple("10000", "10100", "100")

    def check(self, *args):
        out = StringIO()
        call_command("check_payments", *args, stdout=out)
        return out.getvalue()

    def test_check_payments_keeps_entered_amount(self):
        self.assertIn("Расхождений нет", self.check())
        AccountCorrection._base_manager.filter(pk=self.correction.pk).update(
            balance_before=D("1"), actual_balance=D("2"))
        output = self.check()
        self.assertIn("введена сумма -1500.00", output)
        self.assertIn("по правилу — расчётный 10000.00, разница -1500.00, факт 8500.00 вместо 2.00", output)
        self.check("--fix-corrections", "--i-have-a-backup")
        self.assertTriple("10000", "8500", "-1500")
        self.assertIn("Расхождений нет", self.check())


class BalanceEndpointTests(DeskTestCase):
    def ask(self, client=None, **params):
        return (client or self.client).get(reverse("account_balance_before"),
                                           {"account": self.cash.pk, "date": "2026-10-14", "time": "18:00", **params})

    def value(self, **params):
        response = self.ask(**params)
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)["balance"]

    def test_balance_on_moment(self):
        self.pay("П17", "17:00", "30.50")
        self.pay("П19", "19:00", "-1000")
        self.pay("Ч", "12:00", 5, post=False)
        other = self.new_cash("Вторая", "400")
        self.assertEqual(self.value(), "10030.50")
        self.assertEqual(self.value(time="17:00"), "10030.50")              # документ введён позже платежа
        self.assertEqual(self.value(time="16:59"), "10000.00")
        self.assertEqual(self.value(time="20:00"), "9030.50")
        self.assertEqual(self.value(date="2026-10-13"), "10000.00")
        self.assertEqual(self.value(account=other.pk), "400.00")
        self.assertEqual(self.ask()["Cache-Control"], "max-age=0, no-cache, no-store, must-revalidate, private")

    def test_own_movement_is_excluded_wherever_it_is_moved(self):
        self.by_amount("-1500", action="save_post")
        self.pay("П19", "19:00", 30)
        pk = self.last().pk
        self.assertEqual(self.value(time="20:00"), "8530.00")
        self.assertEqual(self.value(time="20:00", correction=pk), "10030.00")
        self.assertEqual(self.value(time="18:00", correction=pk), "10000.00")

    def test_shown_base_is_what_gets_saved(self):
        """То, что показано, и то, что запишется, — одно и то же, в том числе в пределах минуты."""
        for second, amount in ((0, 1), (20, 10), (59, 100)):
            Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=self.cash, amount=D(amount),
                                   counterparty=self.customer, date=DAY, time=datetime.time(18, 0, second),
                                   status="posted")
        for hhmm in ("17:59", "18:00", "18:01"):
            shown = self.value(time=hhmm)
            self.by_amount("-5", time=hhmm)
            self.assertEqual(f"{self.last().balance_before:f}", shown, hhmm)
            reopened = self.page(self.last())
            self.assertContains(reopened, f'data-base="{shown}"')
            self.assertEqual(self.value(time=hhmm, correction=self.last().pk), shown)
            self.last().delete()
        # у сохранённого документа с секундами неизменённое время — с секундами
        correction = self.count("К", "18:00", 500, post=False)
        AccountCorrection.objects.filter(pk=correction.pk).update(time=datetime.time(18, 0, 30))
        self.assertEqual(self.value(time="18:00", correction=correction.pk), "10011.00")
        self.send(correction)
        self.assertEqual(self.last().balance_before, D("10011"))

    def test_new_form_shows_base_of_its_own_minute(self):
        """Поле времени отправит часы и минуты: платёж этой же минуты в учётный остаток не войдёт — ни
        в показанный, ни в записанный."""
        now = timezone.localtime().replace(hour=12, minute=34, second=56, microsecond=0)
        for second, amount in ((0, 1), (30, 10), (56, 100)):
            Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=self.cash, amount=D(amount),
                                   counterparty=self.customer, date=now.date(), time=datetime.time(12, 34, second),
                                   status="posted")
        with mock.patch("django.utils.timezone.localtime", return_value=now):
            page = self.page()
            values = PageForm(html(page)).values
            self.assertEqual((values["date"], values["time"]), (f"{now:%Y-%m-%d}", "12:34"))
            self.assertContains(page, 'data-base="10001.00"')
            self.send(values=values, input_mode=AMOUNT, amount="-1")
        self.assertTriple("10001", "10000", "-1")

    def test_bad_requests(self):
        for params in ({"account": ""}, {"account": "²"}, {"account": "abc"}, {"account": "9" * 40},
                       {"account": self.cash.pk + 99}, {"date": ""}, {"date": "14.10.2026"}, {"date": "2026-13-01"},
                       {"time": "25:00"}, {"time": "x"}, {"correction": "²"}, {"correction": "99999"}):
            response = self.ask(**params)
            self.assertEqual(response.status_code, 400, params)
            self.assertEqual(list(json.loads(response.content)), ["error"])

    def test_rights(self):
        for name in ("admin", "manager", "accountant"):
            self.assertEqual(self.ask(self.as_user(name)).status_code, 200)
        for name in ("keeper", "nobody"):
            self.assertEqual(self.ask(self.as_user(name)).status_code, 403)
        self.assertIn(reverse("login"), self.ask(Client())["Location"])
        self.assertEqual(self.client.post(reverse("account_balance_before")).status_code, 405)


class MigrationTests(TransactionTestCase):
    """Старые корректировки после миграции — «фактический остаток», числа не меняются; откат возможен."""

    BEFORE, AFTER = [("finance", "0005_settlement_constraints")], [("finance", "0006_account_correction_input_mode")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def rows(self, apps):
        fields = ("number", "status", "balance_before", "actual_balance", "amount", "date", "time")
        return list(apps.get_model("finance", "AccountCorrection").objects.order_by("pk").values_list(*fields))

    def test_old_rows(self):
        old = self.migrate(self.BEFORE)
        org = old.get_model("core", "Organization").objects.create(name="Орг")
        cash = old.get_model("finance", "Account").objects.create(organization=org, name="Касса", kind="cash",
                                                                  opening_balance=D("50"))
        model = old.get_model("finance", "AccountCorrection")
        for number, status, values in (("1", "posted", (50, 500, 450)), ("2", "draft", (500, 0, -500)),
                                       ("3", "posted", (500, -10, -510))):
            before, actual, amount = values
            model.objects.create(organization=org, account=cash, number=number, status=status, balance_before=D(before),
                                 actual_balance=D(actual), amount=D(amount), date=DAY, time=at(f"1{number}:00"))
        written = self.rows(old)
        new = self.migrate(self.AFTER)
        self.assertEqual(self.rows(new), written)
        self.assertEqual(set(new.get_model("finance", "AccountCorrection").objects.values_list("input_mode", flat=True)),
                         {ACTUAL})
        self.assertEqual(services.correction_history_differences(), [])     # пересчёт старых не нужен
        services.fix_correction_history([cash.pk])
        self.assertEqual(self.rows(new), written)
        self.assertEqual(self.rows(self.migrate(self.BEFORE)), written)     # обратная миграция


@skipUnless(POSTGRES, "блокировки строк проверяются только на PostgreSQL")
class ConcurrentCorrectionTests(Desk, ConcurrencyMixin, TransactionTestCase):
    """Отдельные соединения; порядок задают события и доказанное ожидание блокировки."""

    def setUp(self):
        self.open_desk()

    def assertConsistent(self):
        self.assertEqual(services.correction_history_differences(), [])

    def both_orders(self, first, second):
        return ((first, second), (second, first))

    def test_payment_against_posting_amount(self):
        for payment_first in (True, False):
            with self.subTest(payment_first=payment_first):
                cash = self.new_cash(f"Касса {payment_first}", "10000")
                draft = AccountCorrection.objects.create(organization=self.org, account=cash, input_mode=AMOUNT,
                                                         amount=D("-1500"), date=DAY, time=at("18:00"))

                def post():
                    AccountCorrection.objects.get(pk=draft.pk).post()

                def pay():
                    self.pay("П", "17:00", 3000, cash=cash)

                operations = (pay, post) if payment_first else (post, pay)
                results = self.run_overlapping(*operations, pause_on=(services, "recalculate_accounts"))
                self.assertEqual(results, [None, None])
                self.assertTriple("13000", "11500", "-1500", draft)
                self.assertEqual(self.balance(cash), D("11500"))

    def test_payment_while_form_is_being_saved(self):
        """Остаток изменился, пока сохранялась форма: введённое — как введено, в обоих режимах."""
        for mode, field, value, expected in ((AMOUNT, "amount", "-1500", ("13000", "11500", "-1500")),
                                             (ACTUAL, "actual_balance", "9000", ("13000", "9000", "-4000"))):
            with self.subTest(mode=mode):
                cash = self.new_cash(f"Касса {mode}", "10000")
                values = self.values()
                checked, proceed = threading.Event(), threading.Event()
                original = AccountCorrectionForm.save

                def paused(form, commit=True):
                    checked.set()                       # предварительный расчёт уже сделан — по 10 000
                    proceed.wait(timeout=20)
                    return original(form, commit)

                answer = {}

                def save():
                    answer["response"] = self.send(values=values, account=cash.pk, date="2026-10-14", time="18:00",
                                                   action="save_post", **{"input_mode": mode, field: value})

                with mock.patch.object(AccountCorrectionForm, "save", paused):
                    results = [None]
                    thread = self._start(save, 0, results)
                    self.assertTrue(checked.wait(timeout=20))
                    self.pay("П", "17:00", 3000, cash=cash)
                    proceed.set()
                    self._join([thread])
                self.assertEqual((results, answer["response"].status_code), ([None], 302))
                self.assertTriple(*expected, correction=AccountCorrection.objects.get(account=cash))

    def test_opening_balance_against_amount(self):
        for opening_first in (True, False):
            cash = self.new_cash(f"Касса {opening_first}", "10000")
            draft = AccountCorrection.objects.create(organization=self.org, account=cash, input_mode=AMOUNT,
                                                     amount=D("-1500"), date=DAY, time=at("18:00"))

            def change():
                account = Account.objects.get(pk=cash.pk)
                account.opening_balance = D("20000")
                account.save()

            def post():
                AccountCorrection.objects.get(pk=draft.pk).post()

            operations = (change, post) if opening_first else (post, change)
            results = self.run_overlapping(*operations, pause_on=(services, "recalculate_accounts"))
            self.assertEqual(results, [None, None])
            self.assertTriple("20000", "18500", "-1500", draft)
            self.assertEqual(self.balance(cash), D("18500"))

    def test_two_amounts_at_once_both_count(self):
        """Две суммы одной кассы: ни одна не потеряна (при хранении только факта терялась бы)."""
        for _ in range(3):
            AccountCorrection.objects.all().delete()
            forms = [self.values(), self.values()]
            clients = [self.as_user("accountant"), self.as_user("manager")]
            results = self.run_together(*[
                lambda v=v, c=c, t=t: self.by_amount(t, values=v, client=c, action="save_post")
                for v, c, t in zip(forms, clients, ("-1500", "-700"), strict=True)])
            self.assertEqual(results, [None, None])
            self.assertEqual(self.balance(), D("7800"))
            self.assertEqual(sorted(AccountCorrection.objects.values_list("amount", flat=True)), [D("-1500"), D("-700")])
            self.assertConsistent()

    def test_cash_is_locked_even_without_number_counter(self):
        """Создание без нумератора (bulk_create): вторую операцию держит блокировка самой кассы —
        иначе её учётный остаток не учёл бы первую."""
        def create(amount, hhmm):
            AccountCorrection.objects.bulk_create([AccountCorrection(
                organization=self.org, account=self.cash, input_mode=AMOUNT, amount=D(amount), date=DAY,
                time=at(hhmm), status="posted", number=f"М-{hhmm}")])

        results = self.run_overlapping(lambda: create("-1500", "12:00"), lambda: create("-700", "18:00"),
                                       pause_on=(services, "recalculate_accounts"))
        self.assertEqual(results, [None, None])
        self.assertTriple("8500", "7800", "-700", AccountCorrection.objects.get(number="М-18:00"))
        self.assertEqual(self.balance(), D("7800"))

    def test_amount_and_actual_at_once(self):
        for _ in range(3):
            AccountCorrection.objects.all().delete()
            forms = [self.values(), self.values()]
            results = self.run_together(
                lambda: self.by_amount("-1500", values=forms[0], client=self.as_user("manager"), time="12:00",
                                       action="save_post"),
                lambda: self.by_actual("9000", values=forms[1], client=self.as_user("admin"), time="18:00",
                                       action="save_post"))
            self.assertEqual(results, [None, None])
            self.assertEqual(self.balance(), D("9000"))
            self.assertConsistent()

    def test_same_form_sent_twice_at_once_creates_one(self):
        values = self.values()
        clients = [self.as_user("accountant") for _ in range(3)]
        answers = {}

        def send(i, client):
            answers[i] = self.by_amount("-1500", values=values, client=client, action="save_post")

        results = self.run_together(*[lambda i=i, c=c: send(i, c) for i, c in enumerate(clients)])
        self.assertEqual(results, [None] * 3)
        self.assertEqual((AccountCorrection.objects.count(), self.balance()), (1, D("8500")))
        self.assertEqual({a["Location"] for a in answers.values()}, {self.url(self.last())})

    def edit_during(self, correction, action):
        """Форма корректировки загружена и проверяется; тем временем выполняется action; затем форма пишет."""
        values = self.values(correction)
        loaded, proceed = threading.Event(), threading.Event()
        original, answer = AccountCorrectionForm.clean, {}

        def paused(form):
            loaded.set()
            proceed.wait(timeout=20)
            return original(form)

        def edit():
            answer["response"] = self.send(correction, values=values, comment="правка")

        with mock.patch.object(AccountCorrectionForm, "clean", paused):
            results = [None]
            thread = self._start(edit, 0, results)
            self.assertTrue(loaded.wait(timeout=20))
            action(AccountCorrection.objects.get(pk=correction.pk))
            proceed.set()
            self._join([thread])
        self.assertEqual(results, [None])
        return answer["response"]

    def test_edit_does_not_cancel_simultaneous_posting_or_unposting(self):
        """Было: форма записывала и статус, прочитанный до проведения, — проведение терялось."""
        for mode, field, value in ((AMOUNT, "amount", D("-1500")), (ACTUAL, "actual_balance", D("8500"))):
            AccountCorrection.objects.all().delete()
            draft = AccountCorrection.objects.create(organization=self.org, account=self.cash, input_mode=mode,
                                                     date=DAY, time=at("18:00"), **{field: value})
            self.edit_during(draft, lambda c: c.post())
            self.assertEqual((self.last().status, self.last().comment, self.balance()),
                             ("posted", "правка", D("8500")))
            self.edit_during(draft, lambda c: c.unpost())
            self.assertEqual((self.last().status, self.balance()), ("draft", D("10000")))
            self.assertConsistent()

    def test_edit_does_not_resurrect_deleted_correction(self):
        draft = AccountCorrection.objects.create(organization=self.org, account=self.cash, input_mode=AMOUNT,
                                                 amount=D("-1500"), date=DAY, time=at("18:00"))
        response = self.edit_during(draft, lambda c: c.delete())
        self.assertContains(response, "удалил другой пользователь")
        self.assertFalse(AccountCorrection.objects.exists())

    def test_posting_deleted_correction_is_a_clear_refusal(self):
        draft = AccountCorrection.objects.create(organization=self.org, account=self.cash, input_mode=AMOUNT,
                                                 amount=D("-1500"), date=DAY, time=at("18:00"))
        for operation in ("post", "unpost"):
            stale = AccountCorrection.objects.get(pk=draft.pk)
            with transaction.atomic():
                AccountCorrection.objects.get(pk=draft.pk).delete()
                with self.assertRaisesMessage(PaymentError, "удалил другой пользователь"):
                    with transaction.atomic():
                        getattr(stale, operation)()
                transaction.set_rollback(True)
        self.assertTrue(AccountCorrection.objects.filter(pk=draft.pk).exists())
