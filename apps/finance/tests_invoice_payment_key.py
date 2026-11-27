"""Одно нажатие «Приходный ордер» / «Входящий платёж» в счёте — один платёж.

Повтор того же действия (двойной клик, повторная отправка после сбоя сети,
одновременная обработка двумя процессами) не создаёт второй черновик, а ведёт
к уже созданному. Новое осознанное нажатие — с новым ключом страницы счёта —
создаёт ещё один платёж: частичные оплаты и несколько платежей по счёту
работают как раньше. Дубли не угадываются по сумме, контрагенту или времени.

Ключ берётся со страницы счёта, как в браузере: тесты не зависят от того,
как он устроен внутри.
"""
import re
from decimal import Decimal
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles, submit_once
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

from .models import Account, Payment

User = get_user_model()
POSTGRES = connection.vendor == "postgresql"
URLS = {"cash": "invoice_to_cash_order", "bank": "invoice_to_payment"}
CLOSE = re.compile(r'<a href="([^"]*)"[^>]*>Закрыть</a>')


class KeyWorld:
    def make_world(self):
        self.org = Organization.objects.create(name="Орг", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.product = Product.objects.create(name="Товар", unit=Unit.objects.create(name="шт"))
        self.cash = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH,
                                           is_default=True)
        self.bank = Account.objects.create(organization=self.org, name="Р/с", kind=Account.KIND_BANK,
                                           is_default=True)
        self.invoice = self.make_invoice(1000)
        self.other_invoice = self.make_invoice(700)
        groups = {name: Group.objects.get_or_create(name=name)[0] for name in roles.ALL_ROLES}
        self.manager = self.person("manager", groups[roles.ROLE_MANAGER])
        self.manager2 = self.person("manager2", groups[roles.ROLE_MANAGER])
        self.admin = self.person("admin", groups[roles.ROLE_ADMIN])
        self.keeper = self.person("keeper", groups[roles.ROLE_STOREKEEPER])
        self.groups = groups

    def make_invoice(self, amount):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def person(self, username, group):
        user = User.objects.create_user(username, password="x")
        user.groups.add(group)
        return user

    def client_for(self, user):
        client = Client()
        client.force_login(user)
        return client

    def key_from_page(self, client, invoice, kind="cash"):
        """Ключ кнопки со страницы счёта (как его отправит браузер); пусто — кнопка без ключа."""
        page = client.get(reverse("invoice_edit", args=[invoice.pk])).content.decode()
        action = reverse(URLS[kind], args=[invoice.pk])
        button = re.search(r'<button[^>]*formaction="' + re.escape(action) + r'"[^>]*>', page)
        assert button, f"нет кнопки {kind}"
        value = re.search(r'name="payment_key" value="([^"]*)"', button.group(0))
        return value.group(1) if value else ""

    def press(self, client, invoice, key, kind="cash"):
        return client.post(reverse(URLS[kind], args=[invoice.pk]), {"payment_key": key})

    def payments(self, invoice=None):
        return Payment.objects.filter(invoice=invoice or self.invoice)


def texts(response):
    return " ".join(str(m) for m in get_messages(response.wsgi_request))


class RepeatTests(KeyWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.client = self.client_for(self.manager)

    def test_repeat_of_same_press_creates_one_payment(self):
        for kind in ("cash", "bank"):
            key = self.key_from_page(self.client, self.invoice, kind)
            first = self.press(self.client, self.invoice, key, kind)
            second = self.press(self.client, self.invoice, key, kind)
            third = self.press(self.client, self.invoice, key, kind)
            account = self.cash if kind == "cash" else self.bank
            created = self.payments().filter(account=account)
            self.assertEqual(created.count(), 1, kind)
            self.assertEqual(second["Location"], first["Location"], kind)
            self.assertEqual(third["Location"], first["Location"], kind)
            self.assertIn("уже создан", texts(second), kind)
            payment = created.get()
            self.assertEqual((payment.status, payment.amount), ("draft", Decimal("1000.00")), kind)

    def test_repeat_does_not_change_created_or_posted_payment(self):
        key = self.key_from_page(self.client, self.invoice)
        self.press(self.client, self.invoice, key)
        payment = self.payments().get()
        Payment.objects.filter(pk=payment.pk).update(amount=Decimal("400"), purpose="Изменено вручную")
        payment.refresh_from_db()
        payment.post()
        before = Payment.objects.filter(pk=payment.pk).values().get()
        self.press(self.client, self.invoice, key)
        self.assertEqual(Payment.objects.filter(pk=payment.pk).values().get(), before)
        self.assertEqual(self.payments().count(), 1)

    def test_new_press_after_return_creates_another_payment(self):
        """Частичная оплата: ордер на 400, возврат в счёт, новое нажатие — ордер на остаток 600."""
        key = self.key_from_page(self.client, self.invoice)
        card = self.client.get(self.press(self.client, self.invoice, key)["Location"])
        first = self.payments().get()
        Payment.objects.filter(pk=first.pk).update(amount=Decimal("400"))
        first.refresh_from_db()
        first.post()
        close = CLOSE.search(card.content.decode()).group(1).replace("&amp;", "&")
        self.assertEqual(close, reverse("invoice_edit", args=[self.invoice.pk]))     # «Закрыть» — в счёт
        new_key = self.key_from_page(self.client, self.invoice)                      # страница счёта заново
        self.assertNotEqual(new_key, key)
        self.press(self.client, self.invoice, new_key)
        second = self.payments().exclude(pk=first.pk).get()
        self.assertEqual((second.amount, second.status), (Decimal("600.00"), "draft"))
        second.post()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.paid_amount, Decimal("1000.00"))

    def test_two_tabs_are_independent_actions(self):
        tab_one = self.key_from_page(self.client, self.invoice)
        tab_two = self.key_from_page(self.client, self.invoice)
        for key in (tab_one, tab_two, tab_one, tab_two):
            self.press(self.client, self.invoice, key)
        self.assertEqual(self.payments().count(), 2)
        self.assertEqual(set(self.payments().values_list("status", flat=True)), {"draft"})

    def test_same_amount_and_counterparty_are_not_duplicates(self):
        """Два отдельных нажатия с одинаковой суммой и контрагентом — два платежа."""
        for _ in range(2):
            self.press(self.client, self.invoice, self.key_from_page(self.client, self.invoice))
        self.assertEqual(self.payments().count(), 2)


class KeyCheckTests(KeyWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.client = self.client_for(self.manager)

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
            self.assertRefused(self.press(self.client, self.invoice, key), "обновите страницу счёта")

    def test_key_of_other_invoice(self):
        key = self.key_from_page(self.client, self.other_invoice)
        self.assertRefused(self.press(self.client, self.invoice, key), "другого")

    def test_key_of_other_operation(self):
        key = self.key_from_page(self.client, self.invoice, "bank")
        self.assertRefused(self.press(self.client, self.invoice, key, "cash"), "другого")

    def test_key_of_other_user(self):
        key = self.key_from_page(self.client, self.invoice)
        for user in (self.manager2, self.admin):
            self.assertRefused(self.press(self.client_for(user), self.invoice, key), "другого")

    def test_stale_key(self):
        key = self.key_from_page(self.client, self.invoice)
        import time

        later = time.time() + 25 * 3600
        with mock.patch("django.core.signing.time.time", return_value=later):
            self.assertRefused(self.press(self.client, self.invoice, key), "устарел")

    def test_repeat_after_payment_deleted_does_not_create_new(self):
        key = self.key_from_page(self.client, self.invoice)
        self.press(self.client, self.invoice, key)
        Payment.objects.get().delete()
        response = self.press(self.client, self.invoice, key)
        self.assertRefused(response, "удалён")

    def test_rights_checked_on_every_request(self):
        key = self.key_from_page(self.client, self.invoice)
        self.press(self.client, self.invoice, key)
        payment = Payment.objects.get()
        self.manager.groups.set([self.groups[roles.ROLE_STOREKEEPER]])          # роль снята
        self.assertEqual(self.press(self.client, self.invoice, key).status_code, 403)
        keeper = self.client_for(self.keeper)
        self.assertEqual(self.press(keeper, self.invoice, key).status_code, 403)
        guest = self.press(Client(), self.invoice, key)
        self.assertIn(reverse("login"), guest["Location"])
        self.assertEqual(list(Payment.objects.values_list("pk", flat=True)), [payment.pk])

    def test_csrf_still_required(self):
        key = self.key_from_page(self.client, self.invoice)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.manager)
        self.assertEqual(self.press(strict, self.invoice, key).status_code, 403)
        self.assertFalse(Payment.objects.exists())

    def test_fully_paid_invoice_creates_nothing(self):
        key = self.key_from_page(self.client, self.invoice)
        self.press(self.client, self.invoice, key)
        Payment.objects.get().post()
        response = self.press(self.client, self.invoice, self.key_from_page(self.client, self.invoice))
        self.assertIn("оплачен полностью", texts(response))
        self.assertEqual(Payment.objects.count(), 1)


@skipUnless(POSTGRES, "одновременные запросы проверяются только на PostgreSQL")
class ConcurrentPressTests(KeyWorld, ConcurrencyMixin, TransactionTestCase):
    def setUp(self):
        self.make_world()

    def test_same_press_twice_at_once_creates_one_payment(self):
        one, two = self.client_for(self.manager), self.client_for(self.manager)
        key = self.key_from_page(one, self.invoice)
        responses = {}

        def press(index, client):
            responses[index] = self.press(client, self.invoice, key)

        results = self.run_overlapping(lambda: press(0, one), lambda: press(1, two),
                                       pause_on=(submit_once, "remember_token"))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.payments().count(), 1)
        self.assertEqual(responses[1]["Location"], responses[0]["Location"])

    def test_same_press_three_times_at_once_creates_one_payment(self):
        """Без точки остановки: три одновременных повтора одного нажатия — один платёж.
        На коде без защиты каждый запрос создаёт свой черновик."""
        clients = [self.client_for(self.manager) for _ in range(3)]
        key = self.key_from_page(clients[0], self.invoice)
        results = self.run_together(*[lambda client=client: self.press(client, self.invoice, key)
                                      for client in clients])
        self.assertEqual(results, [None, None, None])
        self.assertEqual(self.payments().count(), 1)

    def test_independent_presses_at_once_create_two(self):
        one, two = self.client_for(self.manager), self.client_for(self.manager)
        keys = [self.key_from_page(one, self.invoice), self.key_from_page(two, self.invoice)]
        results = self.run_together(lambda: self.press(one, self.invoice, keys[0]),
                                    lambda: self.press(two, self.invoice, keys[1]))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.payments().count(), 2)
