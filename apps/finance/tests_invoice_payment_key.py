"""Одно действие «Приходный ордер» / «Входящий платёж» по счёту — один платёж.

Повтор того же запроса (двойной клик, повторная отправка после сбоя сети,
одновременная обработка двумя процессами) не создаёт второй черновик, а ведёт
к уже созданному. Новое действие — с новым ключом — создаёт ещё один платёж:
частичные оплаты и несколько платежей по счёту работают как раньше. Дубли не
угадываются по сумме, контрагенту или времени.

Доступность действия роли доказывают только ключи, полученные её собственным
запросом (testing.key_from_card, key_from_money). payment_keys.issue — в
низкоуровневых проверках, где доступ как раз запрещён.
"""
import threading
import time
from decimal import Decimal
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.core import signing
from django.db import connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles, submit_once
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import DocumentNumber, Organization, SubmitToken, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

from . import payment_keys
from .models import Account, Payment
from .testing import ACTION, KEY, key_from_card, key_from_money, send_key

User = get_user_model()
POSTGRES = connection.vendor == "postgresql"
CASH, BANK = Account.KIND_CASH, Account.KIND_BANK
D = Decimal


class KeyWorld:
    with_accounts = True

    def make_world(self):
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.customer = Counterparty.objects.create(name="Секретный Покупатель",
                                                    partner_type=Counterparty.TYPE_CUSTOMER)
        self.product = Product.objects.create(name="Товар", unit=Unit.objects.create(name="шт"))
        if self.with_accounts:
            for kind, name in ((CASH, "Касса"), (BANK, "Р/с")):
                Account.objects.create(organization=self.org, name=name, kind=kind, is_default=True)
        self.invoice = self.make_invoice(1000)
        self.other_invoice = self.make_invoice(700)
        self.groups = {name: Group.objects.get_or_create(name=name)[0] for name in roles.ALL_ROLES}
        self.people = {}
        for name, role in (("admin", roles.ROLE_ADMIN), ("manager", roles.ROLE_MANAGER),
                           ("manager2", roles.ROLE_MANAGER), ("accountant", roles.ROLE_ACCOUNTANT),
                           ("keeper", roles.ROLE_STOREKEEPER), ("norole", None)):
            user = self.people[name] = User.objects.create_user(name, password="x")
            if role:
                user.groups.add(self.groups[role])
        self.people["root"] = User.objects.create_superuser("root", password="x")

    def make_invoice(self, amount):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def as_user(self, name, **kwargs):
        client = Client(**kwargs)
        if name:
            client.force_login(self.people[name])
        return client

    def payments(self, invoice=None):
        return Payment.objects.filter(invoice=invoice or self.invoice).order_by("pk")

    def pay(self, amount):
        """Посторонний проведённый платёж по счёту (не через кнопку)."""
        payment = Payment.objects.create(
            kind=Payment.KIND_IN, organization=self.org, account=Account.objects.get(kind=BANK, organization=self.org),
            counterparty=self.customer, invoice=self.invoice, amount=D(amount),
            settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT)
        payment.post()
        return payment

    def assertOrder(self, payment, kind, amount="1000.00"):
        """Черновик, заполненный по счёту, — как до защиты."""
        self.assertEqual(
            (payment.kind, payment.status, payment.account.kind, payment.organization, payment.counterparty,
             payment.invoice, payment.amount, payment.settlement_purpose, payment.purpose),
            (Payment.KIND_IN, "draft", kind, self.org, self.customer, self.invoice, D(amount),
             Payment.PURPOSE_CUSTOMER_PAYMENT,
             f"Оплата по счёту № {self.invoice.number} от {self.invoice.date:%d.%m.%Y}"))


def texts(response):
    return " ".join(str(m) for m in get_messages(response.wsgi_request))


def path_of(response):
    return response["Location"].split("?")[0]


class RepeatTests(KeyWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.client = self.as_user("manager")

    def test_repeat_of_same_request_creates_one_payment(self):
        for kind in (CASH, BANK):
            key = key_from_card(self.client, self.invoice, kind)
            answers = [send_key(self.client, self.invoice, key, kind) for _ in range(3)]
            payment = self.payments().get(account__kind=kind)
            self.assertOrder(payment, kind)
            self.assertEqual({a["Location"] for a in answers}, {answers[0]["Location"]})
            self.assertEqual(path_of(answers[0]), reverse("payment_edit", args=[payment.pk]))
            self.assertIn("уже создан", texts(answers[1]))

    def test_repeat_does_not_change_created_or_posted_payment(self):
        key = key_from_card(self.client, self.invoice, CASH)
        send_key(self.client, self.invoice, key, CASH)
        payment = self.payments().get()
        Payment.objects.filter(pk=payment.pk).update(amount=D("400"), purpose="Изменено вручную")
        payment.refresh_from_db()
        payment.post()
        before = Payment.objects.filter(pk=payment.pk).values().get()
        send_key(self.client, self.invoice, key, CASH)
        self.assertEqual(Payment.objects.filter(pk=payment.pk).values().get(), before)
        self.assertEqual(self.payments().count(), 1)

    def test_new_action_after_return_creates_another_payment(self):
        """Частичная оплата: ордер на 400, «Закрыть», новое действие — ордер на остаток 600."""
        key = key_from_card(self.client, self.invoice, CASH)
        card = self.client.get(send_key(self.client, self.invoice, key, CASH)["Location"])
        self.assertContains(card, f'href="{reverse("invoice_edit", args=[self.invoice.pk])}"')     # «Закрыть»
        first = self.payments().get()
        Payment.objects.filter(pk=first.pk).update(amount=D("400"))
        first.refresh_from_db()
        first.post()
        new_key = key_from_card(self.client, self.invoice, CASH)
        self.assertNotEqual(new_key, key)
        send_key(self.client, self.invoice, new_key, CASH)
        second = self.payments().exclude(pk=first.pk).get()
        self.assertOrder(second, CASH, "600.00")
        second.post()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid_amount, D("1000.00"))

    def test_two_tabs_are_independent_actions(self):
        tab_one, tab_two = (key_from_card(self.client, self.invoice, CASH) for _ in range(2))
        for key in (tab_one, tab_two, tab_one, tab_two):
            send_key(self.client, self.invoice, key, CASH)
        self.assertEqual(list(self.payments().values_list("status", "amount")), [("draft", D("1000.00"))] * 2)


class KeyCheckTests(KeyWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.client = self.as_user("manager")

    def assertRefused(self, response, text):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("invoice_edit", args=[self.invoice.pk]))
        self.assertIn(text, texts(response))
        self.assertFalse(Payment.objects.exists())

    def test_missing_key(self):
        self.assertRefused(self.client.post(reverse("invoice_to_cash_order", args=[self.invoice.pk])),
                           "обновите страницу счёта")

    def test_garbage_key(self):
        for key in ("x", "abc:def:ghi", "' or 1=1 --", "a" * 5000):
            self.assertRefused(send_key(self.client, self.invoice, key, CASH), "обновите страницу счёта")

    def test_key_of_other_invoice(self):
        self.assertRefused(send_key(self.client, self.invoice, key_from_card(self.client, self.other_invoice, CASH),
                                    CASH), "другого")

    def test_key_of_other_operation(self):
        self.assertRefused(send_key(self.client, self.invoice, key_from_card(self.client, self.invoice, BANK), CASH),
                           "другого")

    def test_key_of_other_user(self):
        key = key_from_card(self.client, self.invoice, CASH)
        for name in ("manager2", "admin", "root"):
            self.assertRefused(send_key(self.as_user(name), self.invoice, key, CASH), "другого")

    def test_stale_key(self):
        key = key_from_card(self.client, self.invoice, CASH)
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 25 * 3600):
            self.assertRefused(send_key(self.client, self.invoice, key, CASH), "устарел")

    def test_repeat_after_payment_deleted_does_not_create_new(self):
        key = key_from_card(self.client, self.invoice, CASH)
        send_key(self.client, self.invoice, key, CASH)
        Payment.objects.get().delete()
        self.assertRefused(send_key(self.client, self.invoice, key, CASH), "удалён")

    def test_csrf_still_required(self):
        key = key_from_card(self.client, self.invoice, CASH)
        strict = self.as_user("manager", enforce_csrf_checks=True)
        self.assertEqual(send_key(strict, self.invoice, key, CASH).status_code, 403)
        self.assertFalse(Payment.objects.exists())


class RolePathTests(KeyWorld, TestCase):
    """Кто и каким собственным путём получает ключ и создаёт платёж."""

    def setUp(self):
        self.make_world()

    def test_accountant_creates_payment_without_invoice_card(self):
        """Как до защиты: карточка счёта бухгалтеру закрыта, действие — разрешено. Весь путь —
        его собственными запросами, с включённой проверкой CSRF."""
        client = self.as_user("accountant", enforce_csrf_checks=True)
        for name in ("invoice_edit", "print_invoice_payment"):
            self.assertEqual(client.get(reverse(name, args=[self.invoice.pk])).status_code, 403, name)
        self.assertEqual(client.get(reverse("invoice_list")).status_code, 403)
        client.get(reverse("payment_list"))                                  # страница, которая ему открыта
        csrf = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value}
        for kind in (CASH, BANK):
            key = key_from_money(client, self.invoice, kind)
            self.assertEqual(send_key(client, self.invoice, key, kind).status_code, 403)     # без CSRF
            self.assertFalse(self.payments().filter(account__kind=kind).exists())
            answers = [send_key(client, self.invoice, key, kind, **csrf) for _ in range(2)]
            payment = self.payments().get(account__kind=kind)
            self.assertOrder(payment, kind)
            self.assertEqual({path_of(a) for a in answers}, {reverse("payment_edit", args=[payment.pk])})
            self.assertIn("уже создан", texts(answers[1]))
            card = client.get(answers[0]["Location"])
            self.assertContains(card, f'href="{reverse("payment_list")}"')   # «Закрыть»: счёт ему закрыт
            self.assertNotContains(card, f'href="{reverse("invoice_edit", args=[self.invoice.pk])}" class="btn')

    def test_accountant_new_key_creates_second_payment(self):
        client = self.as_user("accountant")
        for _ in range(2):
            send_key(client, self.invoice, key_from_money(client, self.invoice, CASH), CASH)
        self.assertEqual(self.payments().count(), 2)

    def test_key_is_given_exactly_to_those_allowed_the_action(self):
        """Выдача ключа не шире и не уже самого действия; результат — по базе."""
        for name in (*self.people, None):
            for kind in (CASH, BANK):
                with self.subTest(who=name or "гость", kind=kind):
                    client = self.as_user(name)
                    answer = client.get(reverse(KEY[kind], args=[self.invoice.pk]))
                    key = answer.json()["payment_key"] if answer.status_code == 200 else (
                        payment_keys.issue(self.people[name], self.invoice, kind) if name else "x")
                    sent = send_key(client, self.invoice, key, kind)
                    created = self.payments().count()
                    if name in ("admin", "manager", "manager2", "accountant", "root"):
                        self.assertEqual((answer.status_code, sent.status_code, created), (200, 302, 1))
                        self.payments().get().delete()
                    elif name:
                        self.assertEqual((answer.status_code, sent.status_code, created), (403, 403, 0))
                    else:
                        for response in (answer, sent):
                            self.assertEqual(response.status_code, 302)
                            self.assertIn(reverse("login"), response["Location"])
                        self.assertEqual(created, 0)

    def test_key_reveals_nothing_about_invoice(self):
        client = self.as_user("accountant")
        for kind in (CASH, BANK):
            answer = client.get(reverse(KEY[kind], args=[self.invoice.pk]))
            self.assertEqual(list(answer.json()), ["payment_key"])
            self.assertEqual(set(signing.loads(answer.json()["payment_key"], salt=payment_keys.SALT)),
                             {"u", "i", "op", "n"})                          # id, операция и случайное число
            self.assertIn("no-store", answer["Cache-Control"])
            self.assertEqual(answer["Content-Type"], "application/json")

    def test_key_does_not_tell_forbidden_role_whether_invoice_exists(self):
        for name in ("keeper", "norole"):
            client = self.as_user(name)
            for pk in (self.invoice.pk, 999999):
                self.assertEqual(client.get(reverse(KEY[CASH], args=[pk])).status_code, 403)
        # разрешённой роли несуществующий счёт отвечает так же, как само действие
        client = self.as_user("accountant")
        for url_name in (KEY[CASH], ACTION[CASH]):
            method = client.get if url_name == KEY[CASH] else client.post
            self.assertEqual(method(reverse(url_name, args=[999999])).status_code, 404)

    def test_getting_key_changes_nothing(self):
        client = self.as_user("accountant")
        for kind in (CASH, BANK):
            for _ in range(3):
                key_from_money(client, self.invoice, kind)
            self.assertEqual(client.post(reverse(KEY[kind], args=[self.invoice.pk])).status_code, 405)
        self.assertFalse(Payment.objects.exists() or SubmitToken.objects.exists())

    def test_key_is_required_for_every_role(self):
        for name in ("admin", "manager", "accountant", "root"):
            for kind in (CASH, BANK):
                response = self.as_user(name).post(reverse(ACTION[kind], args=[self.invoice.pk]))
                self.assertEqual(response.status_code, 302, name)
                target = reverse("payment_list") if name == "accountant" else reverse("invoice_edit",
                                                                                     args=[self.invoice.pk])
                self.assertEqual(response["Location"], target, name)         # туда, куда пользователя пустят
        self.assertFalse(Payment.objects.exists() or SubmitToken.objects.exists())

    def test_rights_are_checked_on_every_request(self):
        client = self.as_user("accountant")
        key = key_from_money(client, self.invoice, CASH)
        send_key(client, self.invoice, key, CASH)
        unused = key_from_money(client, self.invoice, CASH)
        self.people["accountant"].groups.set([self.groups[roles.ROLE_STOREKEEPER]])          # роль снята
        self.assertEqual(client.get(reverse(KEY[CASH], args=[self.invoice.pk])).status_code, 403)
        for old in (key, unused):
            self.assertEqual(send_key(client, self.invoice, old, CASH).status_code, 403)
        self.assertEqual(self.payments().count(), 1)
        self.people["accountant"].groups.set([self.groups[roles.ROLE_ACCOUNTANT]])
        self.assertIn("уже создан", texts(send_key(client, self.invoice, key, CASH)))
        self.assertEqual(self.payments().count(), 1)


class RollbackTests(KeyWorld, TransactionTestCase):
    """Отказ не оставляет ни платежа, ни занятого ключа; тот же ключ потом создаёт ровно один.
    TransactionTestCase — настоящие транзакции, без обёртки теста."""

    with_accounts = False           # кассу заводит сама операция: откатиться должна и она

    def setUp(self):
        self.make_world()
        self.client = self.as_user("manager", raise_request_exception=False)

    def assertOnePayment(self, key, kind):
        first = send_key(self.client, self.invoice, key, kind)
        again = send_key(self.client, self.invoice, key, kind)
        payment = self.payments().get()
        self.assertOrder(payment, kind)
        self.assertEqual([path_of(first), path_of(again)], [reverse("payment_edit", args=[payment.pk])] * 2)
        self.assertEqual(SubmitToken.objects.count(), 1)

    def test_unexpected_error_leaves_nothing_and_key_is_usable(self):
        key = key_from_card(self.client, self.invoice, CASH)
        numbers = list(DocumentNumber.objects.order_by("pk").values())
        seen = []

        def failing(token, url):
            # к этому моменту и ключ занят, и касса с платежом записаны — откатываться есть чему
            seen.append((SubmitToken.objects.filter(token=token).count(), Payment.objects.count(),
                         Account.objects.count()))
            raise RuntimeError("сбой перед завершением операции")

        with mock.patch.object(submit_once, "remember_token", failing):
            self.assertEqual(send_key(self.client, self.invoice, key, CASH).status_code, 500)
        self.assertEqual(seen, [(1, 1, 1)])
        self.assertEqual((SubmitToken.objects.count(), Payment.objects.count(), Account.objects.count()), (0, 0, 0))
        self.assertEqual(list(DocumentNumber.objects.order_by("pk").values()), numbers)
        self.assertOnePayment(key, CASH)

    def test_error_while_creating_payment_leaves_nothing(self):
        key = key_from_card(self.client, self.invoice, BANK)
        with mock.patch.object(Payment, "save", side_effect=RuntimeError("сбой записи платежа")):
            self.assertEqual(send_key(self.client, self.invoice, key, BANK).status_code, 500)
        self.assertEqual((SubmitToken.objects.count(), Payment.objects.count(), Account.objects.count()), (0, 0, 0))
        self.assertOnePayment(key, BANK)

    def test_refusal_for_paid_invoice_does_not_spend_key(self):
        key = key_from_card(self.client, self.invoice, CASH)
        Account.objects.create(organization=self.org, name="Р/с", kind=BANK, is_default=True)
        full = self.pay("1000")
        self.assertIn("оплачен полностью", texts(send_key(self.client, self.invoice, key, CASH)))
        self.assertFalse(SubmitToken.objects.exists())
        self.assertEqual(list(self.payments()), [full])
        full.delete()
        self.assertOnePayment(key, CASH)


@skipUnless(POSTGRES, "одновременные запросы проверяются только на PostgreSQL")
class ConcurrentPressTests(KeyWorld, ConcurrencyMixin, TransactionTestCase):
    """Отдельные соединения; порядок задаёт тест (события), а ожидание второго запроса
    подтверждает pg_stat_activity — именно на вставке ключа действия."""

    def setUp(self):
        self.make_world()
        self.one, self.two = (self.as_user("manager", raise_request_exception=False) for _ in range(2))
        self.answers = {}

    def _lock_waiters(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid() "
                "AND query LIKE 'INSERT INTO \"core_submittoken\"%%'")
            return cursor.fetchone()[0]

    def press(self, index, client, key):
        self.answers[index] = send_key(client, self.invoice, key, CASH)

    def assertOneOrder(self, amount="1000.00"):
        payment = self.payments().get(status="draft")
        self.assertOrder(payment, CASH, amount)
        token = SubmitToken.objects.get()
        self.assertEqual(token.url.split("?")[0], reverse("payment_edit", args=[payment.pk]))
        return payment

    def test_second_waits_and_gets_first_payment(self):
        key = key_from_card(self.one, self.invoice, CASH)
        results = self.run_overlapping(lambda: self.press(0, self.one, key), lambda: self.press(1, self.two, key),
                                       pause_on=(submit_once, "remember_token"))
        self.assertEqual(results, [None, None])
        self.assertOneOrder()
        self.assertEqual(self.answers[0]["Location"], self.answers[1]["Location"])
        self.assertIn("уже создан", texts(self.answers[1]))

    def rolled_back_first(self, key, while_waiting=None):
        """Первый запрос занял ключ и остановлен; второй доказанно ждёт его; затем первый падает
        перед завершением — его транзакция откатывается и блокировка освобождается."""
        original, started = submit_once.remember_token, []

        def fails_in_first(token, url):
            if threading.current_thread().name == "op-0":
                started.append(Payment.objects.filter(invoice=self.invoice, status="draft").count())
                raise RuntimeError("сбой первого запроса")
            return original(token, url)

        with mock.patch.object(submit_once, "remember_token", fails_in_first):
            results = self.run_overlapping(lambda: self.press(0, self.one, key),
                                           lambda: self.press(1, self.two, key),
                                           pause_on=(Account, "ensure_default"), while_waiting=while_waiting)
        self.assertEqual(results, [None, None])
        self.assertEqual(started, [1])                              # первый действительно создавал платёж
        self.assertEqual(self.answers[0].status_code, 500)          # и откатился
        self.assertEqual(self.answers[1].status_code, 302)

    def test_first_rolls_back_second_creates_exactly_one(self):
        key = key_from_card(self.one, self.invoice, CASH)
        self.rolled_back_first(key)
        payment = self.assertOneOrder()
        self.assertEqual(path_of(self.answers[1]), reverse("payment_edit", args=[payment.pk]))
        self.assertIn("Создан приходный ордер", texts(self.answers[1]))
        self.press(2, self.one, key)                                # и третий повтор — к тому же платежу
        self.assertEqual(path_of(self.answers[2]), path_of(self.answers[1]))
        self.assertOneOrder()

    def test_waiting_request_uses_amount_left_after_waiting(self):
        """Пока второй ждал ключ, по счёту провели другой платёж на 400: остаток — 600, не 1000."""
        key = key_from_card(self.one, self.invoice, CASH)

        def other_payment():
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '10s'")
                self.pay("400")

        self.rolled_back_first(key, while_waiting=other_payment)
        self.assertOneOrder("600.00")

    def test_three_repeats_at_once_create_one(self):
        """Без точки остановки: на коде без защиты каждый запрос создаёт свой черновик."""
        clients = [self.as_user("manager") for _ in range(3)]
        key = key_from_card(clients[0], self.invoice, CASH)
        results = self.run_together(*[lambda c=client, i=i: self.press(i, c, key)
                                      for i, client in enumerate(clients)])
        self.assertEqual(results, [None] * 3)
        self.assertOneOrder()
        self.assertEqual(len({answer["Location"] for answer in self.answers.values()}), 1)

    def test_independent_actions_at_once_create_two(self):
        keys = [key_from_card(self.one, self.invoice, CASH), key_from_card(self.two, self.invoice, CASH)]
        results = self.run_together(lambda: self.press(0, self.one, keys[0]), lambda: self.press(1, self.two, keys[1]))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.payments().count(), 2)
        self.assertEqual(SubmitToken.objects.count(), 2)

    def test_manager_and_accountant_at_once_create_two(self):
        """Разные пользователи — разные действия, в том числе по разным путям получения ключа."""
        accountant = self.as_user("accountant")
        keys = [key_from_card(self.one, self.invoice, CASH), key_from_money(accountant, self.invoice, CASH)]
        results = self.run_together(lambda: self.press(0, self.one, keys[0]),
                                    lambda: self.press(1, accountant, keys[1]))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.payments().count(), 2)
