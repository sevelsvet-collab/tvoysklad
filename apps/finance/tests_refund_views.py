"""Карточка возврата покупателю и прямые запросы: строки исходных оплат, права, повторы, старые возвраты,
админка и массовые действия."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.db import models
from django.test import Client
from django.urls import reverse

from apps.core import roles

from . import refunds
from .models import LegacyRefund, Payment, RefundAllocation, RefundAllocationEvent
from .tests_refund_allocation import RefundTestCase, money_state
from .tests_settlements import CUSTOMER_REFUND, SUPPLIER_PAYMENT, UNALLOCATED

D = Decimal
User = get_user_model()


class ViewsBase(RefundTestCase):
    def setUp(self):
        super().setUp()
        self.users = {}
        for name, role in (("admin", roles.ROLE_ADMIN), ("accountant", roles.ROLE_ACCOUNTANT),
                           ("manager", roles.ROLE_MANAGER), ("keeper", roles.ROLE_STOREKEEPER)):
            user = User.objects.create_user(name, password="pass12345", first_name=name)
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            self.users[name] = user
        self.users["nobody"] = User.objects.create_user("nobody", password="pass12345")
        self.users["boss"] = User.objects.create_superuser("boss", password="pass12345")
        self.client = self.as_user("accountant")

    def as_user(self, name):
        client = Client()
        client.force_login(self.users[name])
        return client

    def data(self, payment=None, rows=(), seen=None, **values):
        payment = payment or Payment(amount=100, settlement_purpose=CUSTOMER_REFUND, purpose="")
        data = {
            "date": f"{payment.date:%Y-%m-%d}", "number": payment.number, "time": f"{payment.time:%H:%M}",
            "organization": payment.organization_id or self.org_a.pk,
            "account": payment.account_id or self.bank[self.org_a.pk].pk,
            "counterparty": payment.counterparty_id or self.cp.pk, "amount": f"{payment.amount}",
            "settlement_purpose": payment.settlement_purpose, "purpose": payment.purpose, "action": "save",
            "refund-TOTAL_FORMS": len(rows), "refund-INITIAL_FORMS": 0,
            "refund_seen": refunds.rows_token(self.rows(payment)) if payment.pk else "" if seen is None else seen,
        }
        if seen is not None:
            data["refund_seen"] = seen
        for index, (source, amount) in enumerate(rows):
            data[f"refund-{index}-source"] = getattr(source, "pk", source)
            data[f"refund-{index}-amount"] = amount
        data.update(values)
        return {name: value for name, value in data.items() if value is not None}

    def create(self, rows=(), client=None, **values):
        return (client or self.client).post(reverse("payment_create_out"), self.data(rows=rows, **values))

    def edit(self, payment, rows=(), client=None, **values):
        payment = self.fresh(payment)
        return (client or self.client).post(reverse("payment_edit", args=[payment.pk]),
                                            self.data(payment, rows, **values))

    def texts(self, response):
        return " | ".join(str(m) for m in get_messages(response.wsgi_request))

    def state(self):
        return (money_state(), list(RefundAllocation.objects.order_by("pk").values()),
                list(LegacyRefund.objects.order_by("pk").values()), RefundAllocationEvent.objects.count())


class CreateTests(ViewsBase):
    def test_create_and_post_with_one_source(self):
        paid = self.paid(100)
        response = self.create([(paid, "40")], amount="40", action="save_post")
        refund = Payment.objects.get(settlement_purpose=CUSTOMER_REFUND)
        self.assertRedirects(response, reverse("payment_edit", args=[refund.pk]))
        self.assertEqual((refund.status, self.rows(refund), self.left(paid)), ("posted", {paid.pk: D("40.00")}, 60))
        event = self.events(refund)[0]
        self.assertEqual((event.actor, event.actor_name), (self.users["accountant"], "accountant"))

    def test_several_sources_and_empty_row(self):
        first, second = self.paid(100), self.paid(50)
        self.create([(first, "100"), ("", ""), (second, "20")], amount="120", action="save_post")
        refund = Payment.objects.get(settlement_purpose=CUSTOMER_REFUND)
        self.assertEqual(self.rows(refund), {first.pk: D("100.00"), second.pk: D("20.00")})

    def test_every_money_role_and_nobody_else(self):
        paid = self.paid(100)
        for name in ("admin", "accountant", "manager", "boss"):
            self.assertEqual(self.create([(paid, "10")], self.as_user(name), amount="10").status_code, 302, name)
        before = self.state()
        for name in ("keeper", "nobody"):
            self.assertEqual(self.create([(paid, "10")], self.as_user(name), amount="10").status_code, 403, name)
            self.assertEqual(self.as_user(name).get(reverse("payment_refund_history")).status_code, 403)
            self.assertEqual(self.as_user(name).get(reverse("payment_refund_sources"), {
                "organization": self.org_a.pk, "counterparty": self.cp.pk}).status_code, 403)
        for url in (reverse("payment_create_out"), reverse("payment_refund_history"), reverse("payment_refund_sources")):
            self.assertIn("login", Client().get(url)["Location"])
        self.assertEqual(self.state(), before)

    def test_errors_keep_everything_entered(self):
        paid, foreign = self.paid(100), self.paid(100, cp=self.other)
        cases = (
            ([(paid, "40")], dict(amount="50", action="save_post"), "указано 40,00 из 50,00"),
            ([(paid, "101")], dict(amount="101"), "доступно к возврату 100,00"),
            ([(foreign, "40")], dict(amount="40"), "от другого клиента"),
            ([(paid, "60")], dict(amount="50"), "больше суммы возврата"),
            ([(paid, "40")], dict(amount="40", settlement_purpose=SUPPLIER_PAYMENT), "Уберите строки"),
            ([(paid, "20"), (paid, "20")], dict(amount="40"), "дважды"),
            ([("", "40")], dict(amount="40"), "Выберите исходную оплату"),
            ([(paid, "")], dict(amount="40"), "Укажите возвращаемую сумму"),
            ([(paid, "0")], dict(amount="40"), "больше нуля"),
            ([(paid, "-5")], dict(amount="40"), "больше нуля"),
            ([(paid, "1.234")], dict(amount="40"), "2"),
            ([(paid, "abc")], dict(amount="40"), "Введите число"),
            ([("abc", "40")], dict(amount="40"), "Выберите исходную оплату из списка"),
            ([(10 ** 12, "40")], dict(amount="40"), "не найдена"),
        )
        before = self.state()
        for rows, values, text in cases:
            response = self.create(rows, purpose="Введённый комментарий", **values)
            self.assertEqual(response.status_code, 200, text)
            self.assertContains(response, text)
            self.assertContains(response, "Введённый комментарий")
            self.assertContains(response, f'name="refund-TOTAL_FORMS" value="{len(rows)}"')
            for index, (source, amount) in enumerate(rows):
                self.assertContains(response, f'name="refund-{index}-amount" value="{amount}"')
            self.assertNotIn("refund-rows d-none", response.content.decode())
            self.assertEqual(self.state(), before, text)

    def test_chosen_source_stays_selected_after_error_even_if_foreign(self):
        foreign = self.paid(100, cp=self.other)
        page = self.create([(foreign, "40")], amount="40").content.decode()
        self.assertIn(f'<option value="{foreign.pk}" selected>Выбранная оплата не подходит', page)
        self.assertNotIn(self.other.name, page.split('id="refund-rows"')[1].split('id="refund-template"')[0])

    def test_repeat_of_the_form_creates_one_refund(self):
        paid = self.paid(100)
        data = dict(amount="40", submit_token="same", action="save_post")
        first, second = self.create([(paid, "40")], **data), self.create([(paid, "40")], **data)
        self.assertEqual(first["Location"], second["Location"])
        self.assertEqual((Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).count(), self.left(paid),
                          RefundAllocationEvent.objects.filter(action="changed").count()), (1, 60, 1))

    def test_failed_form_does_not_spend_the_token(self):
        paid = self.paid(100)
        self.create([(paid, "101")], amount="101", submit_token="once")
        self.assertEqual(self.create([(paid, "40")], amount="40", submit_token="once").status_code, 302)
        self.assertEqual(Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).count(), 1)

    def test_broken_management_form(self):
        paid = self.paid(100)
        for values in ({"refund-TOTAL_FORMS": "мусор"}, {"refund-INITIAL_FORMS": "x"}, {"refund-TOTAL_FORMS": "100000"}):
            response = self.create([(paid, "40")], amount="40", **values)
            self.assertEqual(response.status_code, 200, values)
            self.assertFalse(Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).exists())

    def test_request_without_rows_creates_only_a_draft(self):
        """Запрос без раздела исходных оплат (старая открытая страница): черновик — можно, провести — нет."""
        values = {"refund-TOTAL_FORMS": None, "refund-INITIAL_FORMS": None, "refund_seen": None}
        self.assertEqual(self.create(**values).status_code, 302)
        response = self.create(action="save_post", **values)
        self.assertContains(response, "распределён не полностью")
        self.assertEqual(Payment.objects.filter(settlement_purpose=CUSTOMER_REFUND).count(), 1)

    def test_incoming_payment_ignores_refund_rows(self):
        paid = self.paid(100)
        data = self.data(rows=[(paid, "40")], amount="40", settlement_purpose="customer_payment")
        self.assertEqual(self.client.post(reverse("payment_create_in"), data).status_code, 302)
        self.assertFalse(RefundAllocation.objects.exists())
        self.assertNotContains(self.client.get(reverse("payment_create_in")), 'id="refund-rows"')


class EditTests(ViewsBase):
    def test_amount_and_rows_are_saved_together(self):
        paid = self.paid(100)
        refund = self.refund(40, (paid, 40))
        self.assertContains(self.edit(refund, [(paid, "40")], amount="50"), "указано 40,00 из 50,00")
        self.assertEqual(self.edit(refund, [(paid, "50")], amount="50").status_code, 302)
        self.assertEqual((self.fresh(refund).amount, self.fresh(refund).status, self.left(paid)), (50, "posted", 50))

    def test_only_rows_changed_the_payment_is_not_saved(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(40, (first, 40))
        before = money_state()
        with mock.patch.object(Payment, "save", side_effect=AssertionError("платёж не сохраняется")):
            self.assertEqual(self.edit(refund, [(second, "40")]).status_code, 302)
        self.assertEqual((self.rows(refund), money_state()), ({second.pk: D("40.00")}, before))

    def test_repeat_of_the_edit_is_harmless(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(40, (first, 40))
        seen = refunds.rows_token(self.rows(refund))
        for _ in range(2):
            self.assertEqual(self.edit(refund, [(second, "40")], seen=seen).status_code, 302)
        self.assertEqual(RefundAllocationEvent.objects.filter(refund_ref=refund.pk, action="changed").count(), 2)

    def test_stale_page_is_refused(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(40, (first, 40))
        seen = refunds.rows_token(self.rows(refund))
        self.edit(refund, [(second, "40")], seen=seen)
        for token in (seen, "", "подделка"):
            response = self.edit(refund, [(first, "30"), (second, "10")], seen=token)
            self.assertContains(response, "Распределение изменили")
        self.assertEqual(self.rows(refund), {second.pk: D("40.00")})

    def test_removed_row(self):
        first, second = self.paid(100), self.paid(100)
        refund = self.refund(40, (first, 10), (second, 30), post=False)
        self.edit(refund, [(first, "мусор"), (second, "30")], **{"refund-0-DELETE": "on"})
        self.assertEqual(self.rows(refund), {second.pk: D("30.00")})

    def test_request_without_rows_keeps_allocation(self):
        paid = self.paid(100)
        refund = self.refund(40, (paid, 40))
        response = self.edit(refund, purpose="Новый комментарий", **{
            "refund-TOTAL_FORMS": None, "refund-INITIAL_FORMS": None, "refund_seen": None})
        self.assertEqual(response.status_code, 302)
        self.assertEqual((self.fresh(refund).purpose, self.rows(refund)), ("Новый комментарий", {paid.pk: D("40.00")}))

    def test_contradictory_changes_are_refused_and_shown(self):
        paid = self.paid(100)
        refund = self.refund(40, (paid, 40), post=False)
        before = self.state()
        for values, text in ((dict(counterparty=self.other.pk), "от другого клиента"),
                             (dict(organization=self.org_b.pk, account=self.bank[self.org_b.pk].pk),
                              "другой нашей организации"),
                             (dict(settlement_purpose=UNALLOCATED), "Уберите строки"),
                             (dict(settlement_purpose=""), "Уберите строки"), (dict(amount="39"), "больше суммы возврата")):
            response = self.edit(refund, [(paid, "40")], **values)
            self.assertContains(response, text)
            self.assertContains(response, 'name="refund-0-amount" value="40"')
            self.assertEqual(self.state(), before)

    def test_card_shows_rows_status_and_history(self):
        paid = self.paid(100)
        refund = self.refund(40, (paid, 40))
        page = self.client.get(reverse("payment_edit", args=[refund.pk]))
        self.assertContains(page, "Распределён полностью")
        self.assertContains(page, f'<option value="{paid.pk}" selected>')
        self.assertContains(page, "доступно 100,00")        # своя строка доступность не уменьшает
        self.assertContains(page, "История распределения")
        source = self.client.get(reverse("payment_edit", args=[paid.pk]))
        self.assertContains(source, 'id="payment-refunded"')
        self.assertContains(source, reverse("payment_edit", args=[refund.pk]))      # связанные документы

    def test_post_and_unpost_buttons(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60), post=False)
        rival = self.refund(60, (paid, 60), post=False)
        url = lambda name, doc: reverse(f"payment_{name}", args=[doc.pk])  # noqa: E731
        self.client.post(url("post", refund))
        self.assertIn("доступно к возврату 40,00", self.texts(self.client.post(url("post", rival))))
        self.assertEqual(self.fresh(rival).status, "draft")
        for client in (self.client, self.as_user("admin")):
            self.assertIn("оформлен возврат", self.texts(client.post(url("unpost", paid))))
            self.assertIn("оформлен возврат", self.texts(client.post(url("delete", paid))))
        self.assertEqual(self.fresh(paid).status, "posted")
        self.client.post(url("unpost", refund))
        self.client.post(url("delete", refund))
        self.assertFalse(Payment.objects.filter(pk=refund.pk).exists())
        self.assertEqual(self.events(refund, "deleted")[0].actor, self.users["accountant"])

    def test_source_card_shows_drafts_too(self):
        paid = self.paid(100)
        url = reverse("payment_edit", args=[paid.pk])
        self.assertNotContains(self.client.get(url), 'id="payment-refunded"')
        self.refund(60, (paid, 60), post=False)
        self.assertContains(self.client.get(url), "ссылаются возвраты: 1. Возвращено 0,00 из 100,00")

    def test_source_card_explains_the_refusal(self):
        paid = self.paid(100)
        self.refund(60, (paid, 60))
        for values in (dict(amount="50"), dict(counterparty=self.other.pk), dict(settlement_purpose=UNALLOCATED)):
            response = self.edit(paid, **values, **{"refund-TOTAL_FORMS": None, "refund-INITIAL_FORMS": None})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "возвра")
        self.assertEqual(self.left(paid), 40)


class SourcesTests(ViewsBase):
    def get(self, name="accountant", **params):
        return self.as_user(name).get(reverse("payment_refund_sources"), params)

    def test_list_and_invoice_visibility(self):
        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        for name, shown in (("accountant", False), ("manager", True), ("admin", True)):
            row, = self.get(name, organization=self.org_a.pk, counterparty=self.cp.pk).json()["sources"]
            self.assertEqual((row["id"], row["available"]), (paid.pk, "100.00"))
            self.assertEqual(row["invoice"], str(invoice) if shown else "есть счёт", name)
            self.assertEqual(invoice.number in row["invoice"], shown, name)
            page = self.as_user(name).get(reverse("payment_edit", args=[self.refund(1, post=False).pk])).content.decode()
            part = page.split('id="refund-rows"')[1]
            self.assertEqual(str(invoice) in part, shown, name)
            self.assertNotIn(reverse("invoice_edit", args=[invoice.pk]), part)

    def test_invoice_card_stays_closed_to_the_accountant(self):
        invoice = self.invoice(self.cp, 100)
        self.assertEqual(self.client.get(reverse("invoice_edit", args=[invoice.pk])).status_code, 403)

    def test_bad_parameters(self):
        good = dict(organization=self.org_a.pk, counterparty=self.cp.pk)
        for bad in ({}, {"organization": "abc"}, {"counterparty": "-1"}, {"refund": "x"}, {"organization": "9" * 30},
                    {"counterparty": "²"}, {"refund": "0"}):
            params = {**good, **bad} if bad else {}
            self.assertEqual(self.get(**params).status_code, 400, bad)
        self.assertEqual(self.get(organization=10 ** 12, counterparty=self.cp.pk).json(), {"sources": []})
        self.assertEqual(self.get(refund=10 ** 12, **good).status_code, 200)

    def test_read_only(self):
        self.paid(100)
        before = self.state()
        self.get(organization=self.org_a.pk, counterparty=self.cp.pk)
        self.assertEqual(self.as_user("accountant").post(reverse("payment_refund_sources")).status_code, 405)
        self.assertEqual(self.state(), before)


class OldRefundViewTests(ViewsBase):
    def test_card_and_list_show_the_old_refund(self):
        old = self.old_refund(100)
        page = self.client.get(reverse("payment_edit", args=[old.pk]))
        self.assertContains(page, "Старый возврат: исходная оплата не указана")
        self.assertContains(page, "Деньги при этом заново не проводятся")
        self.assertContains(self.client.get(reverse("payment_list")), "без исходной оплаты")

    def test_filters(self):
        paid = self.paid(500)
        old, full = self.old_refund(100), self.refund(10, (paid, 10))
        draft = self.refund(20, (paid, 5), post=False)
        shown = lambda value: {p.pk for p in self.client.get(  # noqa: E731
            reverse("payment_list"), {"refund": value}).context["payments"]}
        self.assertEqual(shown("all"), {old.pk, full.pk, draft.pk})
        self.assertEqual(shown("rest"), {old.pk, draft.pk})
        self.assertEqual(shown("old"), {old.pk})
        self.assertEqual(shown("мусор"), {paid.pk, old.pk, full.pk, draft.pk})

    def test_manual_allocation_writes_only_rows_and_history(self):
        paid, old = self.paid(100), self.old_refund(100)
        before = money_state()
        with mock.patch.object(Payment, "save", side_effect=AssertionError("платёж не сохраняется")):
            self.assertEqual(self.edit(old, [(paid, "40")]).status_code, 302)
            self.assertEqual(money_state(), before)
            self.assertContains(self.client.get(reverse("payment_edit", args=[old.pk])), "указана частично")
            self.assertEqual(self.edit(old, [(paid, "100")]).status_code, 302)
        self.assertEqual(money_state(), before)
        self.assertEqual([(e.action, e.actor_name) for e in self.events(old)],
                         [("changed", "accountant"), ("changed", "accountant"), ("legacy_closed", "accountant")])
        self.assertContains(self.client.get(reverse("payment_edit", args=[old.pk])), "Распределён полностью")

    def test_old_refund_cannot_be_turned_into_a_new_one(self):
        old = self.old_refund(100)
        before = self.state()
        self.assertContains(self.edit(old, amount="90"), "старый возврат без исходной оплаты")
        self.assertContains(self.edit(old, counterparty=self.other.pk), "старый возврат без исходной оплаты")
        self.assertEqual(self.state(), before)
        self.assertEqual(self.edit(old, purpose="Комментарий можно").status_code, 302)

    def test_forged_marks_are_ignored(self):
        paid = self.paid(100)
        self.create([(paid, "40")], amount="50", action="save_post", legacy_refund="1", legacy="1", closed_at="")
        self.assertFalse(LegacyRefund.objects.exists() or Payment.objects.filter(
            settlement_purpose=CUSTOMER_REFUND).exists())


class HistoryViewTests(ViewsBase):
    def test_deleted_refund_is_in_the_history(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        label = str(refund)
        self.client.post(reverse("payment_delete", args=[refund.pk]))
        page = self.client.get(reverse("payment_refund_history"))
        for text in (label, "Возврат удалён", "Изменено распределение", "accountant", "60.00"):
            self.assertContains(page, text)
        self.assertContains(self.client.get(reverse("payment_refund_history"), {"action": "deleted"}), "Возврат удалён")
        self.assertNotContains(self.client.get(reverse("payment_refund_history"), {"q": "нет такого"}), label)

    def test_number_is_escaped(self):
        paid = self.paid(100)
        self.change(paid, number="<b>1</b>")
        self.refund(60, (paid, 60))
        page = self.client.get(reverse("payment_refund_history")).content.decode()
        self.assertNotIn("<b>1</b>", page)
        self.assertIn("&lt;b&gt;1&lt;/b&gt;", page)


class BulkAndAdminTests(ViewsBase):
    def test_bulk_delete(self):
        paid, free = self.paid(100), self.paid(50)
        refund = self.refund(60, (paid, 60))
        response = self.client.post(reverse("payment_bulk_delete"), {"ids": [paid.pk, free.pk]})
        self.assertIn("оформлен возврат", self.texts(response))
        self.assertEqual(set(Payment.objects.values_list("pk", flat=True)), {paid.pk, refund.pk})
        self.assertEqual(self.fresh(paid).status, "posted")             # отказ не оставил снятия с проведения
        self.client.post(reverse("payment_bulk_delete"), {"ids": [refund.pk]})
        self.assertEqual(self.events(refund, "deleted")[0].actor, self.users["accountant"])

    def test_bulk_delete_of_invoices(self):
        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        self.refund(60, (paid, 60))
        response = self.as_user("manager").post(reverse("invoice_bulk_delete"), {"ids": [invoice.pk]})
        self.assertIn("возврат", self.texts(response))
        response = self.as_user("manager").post(reverse("invoice_delete", args=[invoice.pk]))
        self.assertIn("возврат", self.texts(response))
        self.assertEqual(self.fresh(paid).invoice, invoice)

    def admin_data(self, payment, **values):
        data = {"kind": payment.kind, "number": payment.number, "date": f"{payment.date:%d.%m.%Y}",
                "time": f"{payment.time:%H:%M:%S}", "organization": payment.organization_id, "account": payment.account_id,
                "counterparty": payment.counterparty_id, "invoice": payment.invoice_id or "",
                "amount": f"{payment.amount}", "purpose": payment.purpose,
                "settlement_purpose": payment.settlement_purpose, "status": payment.status}
        data.update(values)
        return data

    def test_admin_form_shows_the_refusal(self):
        boss, paid = self.as_user("boss"), self.paid(100)
        refund = self.refund(60, (paid, 60))
        draft = self.refund(10, post=False)
        add = self.admin_data(self.fresh(draft), status="posted", number="")
        before = self.state()
        for url, data, text in (
            (reverse("admin:finance_payment_add"), add, "распределён не полностью"),
            (reverse("admin:finance_payment_change", args=[draft.pk]), self.admin_data(draft, status="posted"),
             "распределён не полностью"),
            (reverse("admin:finance_payment_change", args=[refund.pk]), self.admin_data(refund, amount="61"),
             "распределён не полностью"),
            (reverse("admin:finance_payment_change", args=[paid.pk]), self.admin_data(paid, amount="59"), "уже возвращено"),
            (reverse("admin:finance_payment_change", args=[paid.pk]), self.admin_data(paid, status="draft"),
             "оформлен возврат"),
            (reverse("admin:finance_payment_change", args=[paid.pk]),
             self.admin_data(paid, counterparty=self.other.pk), "оформлен возврат"),
        ):
            response = boss.post(url, data)
            self.assertEqual(response.status_code, 200, (url, text))
            self.assertContains(response, text)
            self.assertEqual(self.state(), before, text)

    def test_admin_allows_what_is_allowed(self):
        boss, paid = self.as_user("boss"), self.paid(100)
        refund, rival = (self.refund(60, (paid, 60), post=False) for _ in range(2))
        url = reverse("admin:finance_payment_change", args=[refund.pk])
        self.assertEqual(boss.post(url, self.admin_data(refund, status="posted")).status_code, 302)
        self.assertEqual(self.events(refund, "posted")[0].actor, self.users["boss"])
        response = boss.post(reverse("admin:finance_payment_change", args=[rival.pk]),
                             self.admin_data(rival, status="posted"))
        self.assertContains(response, "доступно к возврату 40,00")
        paid = self.fresh(paid)
        self.assertEqual(boss.post(reverse("admin:finance_payment_change", args=[paid.pk]),
                                   self.admin_data(paid, purpose="Текст")).status_code, 302)

    def test_admin_first_invoice(self):
        boss, paid, invoice = self.as_user("boss"), self.paid(100), self.invoice(self.cp, 100)
        refund = self.refund(60, (paid, 60))
        paid = self.fresh(paid)
        url = reverse("admin:finance_payment_change", args=[paid.pk])
        self.assertEqual(boss.post(url, self.admin_data(paid, invoice=invoice.pk)).status_code, 302)
        self.assertEqual(RefundAllocation.objects.get(refund=refund).source_invoice, invoice)
        self.assertContains(boss.post(url, self.admin_data(self.fresh(paid), invoice="")), "другую покупку")

    def test_admin_delete(self):
        boss, paid = self.as_user("boss"), self.paid(100)
        refund = self.refund(60, (paid, 60))
        for url, data in ((reverse("admin:finance_payment_delete", args=[paid.pk]), {"post": "yes"}),
                          (reverse("admin:finance_payment_changelist"), {
                              "action": "delete_selected", "_selected_action": [paid.pk], "post": "yes"})):
            boss.post(url, data)
            self.assertTrue(Payment.objects.filter(pk=paid.pk).exists())
        boss.post(reverse("admin:finance_payment_delete", args=[refund.pk]), {"post": "yes"})
        self.assertFalse(Payment.objects.filter(pk=refund.pk).exists())
        self.assertEqual(self.events(refund, "deleted")[0].actor, self.users["boss"])

    def test_admin_old_refund(self):
        boss, old = self.as_user("boss"), self.old_refund(100)
        url = reverse("admin:finance_payment_change", args=[old.pk])
        self.assertContains(boss.post(url, self.admin_data(old, amount="90")), "старый возврат без исходной оплаты")
        self.assertEqual(boss.post(url, self.admin_data(old, purpose="Текст")).status_code, 302)
        self.assertTrue(LegacyRefund.objects.get(payment=old).active)

    def test_invoice_payment_button_does_not_depend_on_refunds(self):
        """«Платёж из счёта» предлагает неоплаченный остаток по «Оплачено» — прежнее правило."""
        from .testing import press_payment

        invoice = self.invoice(self.cp, 100)
        paid = self.paid(100, invoice=invoice)
        self.refund(40, (paid, 40))
        press_payment(self.as_user("manager"), invoice)
        self.assertEqual(Payment.objects.filter(kind="incoming").count(), 1)

    def test_wrongly_allocated_payment_is_visible_on_the_card(self):
        paid = self.paid(100)
        refund = self.refund(60, (paid, 60))
        models.QuerySet.update(Payment.objects.filter(pk=refund.pk), amount=D("70"))
        self.assertContains(self.client.get(reverse("payment_edit", args=[refund.pk])), "Распределение неверно")
