"""Повторное использование номера счёта с подтверждения администратора (INT-02.1).

Номер удалённого или перенумерованного счёта автоматически не выдаётся никогда; вписать его может
администратор: ключ сервера, причина, повторная проверка при записи, журнал. Правила —
apps/core/numbering.py («Повторное использование номера»). Одновременная работа —
tests_number_reuse_concurrency.py.
"""
import time
from datetime import date
from unittest import mock

from django.contrib.auth.models import Group
from django.core import signing
from django.db import transaction
from django.urls import reverse

from apps.core import numbering, roles
from apps.core.models import DocumentNumber, NumberingChange, UsedNumber

from .models import Invoice
from .tests_invoice_copy import PageForm, html
from .tests_number_entry import EntryTestCase
from .tests_numbering import SHARED, flat

REASON = "Счёт удалён по ошибке"


class ReuseTestCase(EntryTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.as_user("admin")
        for number in ("00001", "00002", "00003"):
            self.invoice(self.alfa, number)
        self.old_pk = Invoice.objects.get(number="00002").pk
        Invoice.objects.get(number="00002").delete()

    def ask(self, client=None, number="00002", **changes):
        """Сохранение с использованным номером: страница отказа и её поля."""
        response = self.send(self.new_card(client), client, number=number, **changes)
        self.assertEqual(response.status_code, 200)
        return response, {**PageForm(html(response)).values, "action": "save"}

    def confirm(self, values, client=None, reason=REASON, **changes):
        return self.send({**values, "number_action": "reuse", "number_reuse_reason": reason}, client or self.admin,
                         **changes)

    def assertRefused(self, response, *parts):
        self.assertEqual(response.status_code, 200)
        page = flat(response)
        for part in parts:
            self.assertIn(part, page)
        self.assertFalse(NumberingChange.objects.filter(action="reuse").exists())
        self.assertEqual(UsedNumber.objects.get(organization=self.alfa, year=2026, key="n:2").doc_id, self.old_pk)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00003"])


class AutomaticNeverReusesTests(ReuseTestCase):
    def test_deleted_number_is_not_issued(self):
        self.assertEqual(self.save_new().number, "00004")
        Invoice.objects.latest("pk").delete()                   # последний номер ряда
        self.assertEqual(self.save_new().number, "00005")
        DocumentNumber.objects.update(last_number=0)
        Invoice.objects.latest("pk").delete()
        self.assertEqual(self.next_for(self.alfa), "00006")

    def test_number_freed_by_renumbering_or_moving_is_not_issued(self):
        doc = self.filled(self.alfa, "00009")
        self.edit(doc, number="00008")
        self.assertEqual(self.next_for(self.alfa), "00010")
        self.edit(doc, organization=self.beta, number="00001")
        self.assertEqual(self.next_for(self.alfa), "00010")
        doc.refresh_from_db()
        self.edit(doc, date="2025-05-05", number="00001")
        self.assertEqual(self.next_for(self.beta), "00002")

    def test_admin_without_confirmation_is_refused_too(self):
        response, _ = self.ask(self.admin)
        self.assertRefused(response, "Этот номер ранее выдавался", "требуется подтверждение администратора")


class ConfirmationTests(ReuseTestCase):
    def test_admin_confirms_and_history_stays(self):
        recorded = UsedNumber.objects.get(organization=self.alfa, year=2026, key="n:2").created_at
        response, values = self.ask(self.admin)
        page = flat(response)
        self.assertIn("Использовать номер 00002 повторно?", page)
        self.assertIn("Раньше: счёт № 00002, «Альфа», 2026 год, запись в учёте от 24.12.2026 12:00.", page)
        self.assertIn("Этот счёт удалён.", page)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00003"])       # показ ничего не меняет
        self.assertEqual(self.confirm(values).status_code, 302)
        doc = Invoice.objects.latest("pk")
        self.assertEqual((doc.number, doc.organization, doc.status), ("00002", self.alfa, Invoice.STATUS_DRAFT))
        change = NumberingChange.objects.get(action="reuse")
        self.assertEqual(
            (change.user, change.doc_type, change.organization, change.year, change.number, change.document_id,
             change.previous_document_id, change.previous_issued_at, change.reason),
            (self.people["admin"], "invoice", self.alfa, 2026, "00002", doc.pk, self.old_pk, recorded, REASON))
        self.assertIsNotNone(change.created_at)
        self.assertEqual(UsedNumber.objects.get(organization=self.alfa, year=2026, key="n:2").doc_id, doc.pk)
        self.assertEqual(self.next_for(self.alfa), "00004")                 # счётчик назад не двигается
        settings = flat(self.admin.get(reverse("numbering_settings")))
        self.assertIn("Повторное использование номера", settings)
        self.assertIn(f"Причина: {REASON}", settings)

    def test_number_can_be_reused_again_with_a_new_confirmation(self):
        _, values = self.ask(self.admin)
        self.confirm(values)
        first = Invoice.objects.latest("pk")
        first_pk = first.pk
        first.delete()
        _, again = self.ask(self.admin)
        stale = self.confirm({**again, "number_reuse_token": values["number_reuse_token"]})    # прежний ключ не годится
        self.assertEqual(stale.status_code, 200)
        self.assertIn("изменились номер, организация, год или история номера", flat(stale))
        self.assertEqual(self.confirm(again).status_code, 302)
        self.assertEqual(list(NumberingChange.objects.filter(action="reuse").order_by("pk")
                              .values_list("previous_document_id", flat=True)), [self.old_pk, first_pk])

    def test_saved_invoice_can_take_a_used_number(self):
        doc = self.filled(self.alfa, "00010")
        response = self.edit(doc, self.admin, number="2")
        values = {**PageForm(html(response)).values, "action": "save"}
        done = self.confirm(values, url=reverse("invoice_edit", args=[doc.pk]))
        self.assertEqual(done.status_code, 302)
        doc.refresh_from_db()
        self.assertEqual(doc.number, "2")
        self.assertEqual(NumberingChange.objects.get(action="reuse").document_id, doc.pk)
        self.assertEqual(self.next_for(self.alfa), "00011")
        self.assertEqual(numbering.find_conflict(numbering.Area("invoice", 2026, self.alfa.pk, False), "n:10").deleted,
                         False)                     # прежний номер счёта остался использованным

    def test_text_number(self):
        self.invoice(self.alfa, "А-15").delete()
        _, values = self.ask(self.admin, number="А-15")
        self.assertEqual(self.confirm(values).status_code, 302)
        self.assertEqual(Invoice.objects.latest("pk").number, "А-15")

    def test_freed_by_renumbering_names_the_living_document(self):
        doc = Invoice.objects.get(number="00003")
        doc.number = "00020"
        doc.save()
        response, values = self.ask(self.admin, number="00003")
        self.assertIn("Этот счёт существует: сейчас он № 00020", flat(response))
        self.assertEqual(self.confirm(values).status_code, 302)
        doc.refresh_from_db()
        self.assertEqual(doc.number, "00020")

    def test_shared_series(self):
        self.switch(SHARED)
        _, values = self.ask(self.admin, organization=self.beta)
        self.assertEqual(self.confirm(values).status_code, 302)
        doc = Invoice.objects.latest("pk")
        self.assertEqual((doc.organization, doc.number), (self.beta, "00002"))
        # запись «Альфы» не тронута: в её ряду номер был у другого счёта
        self.assertEqual(UsedNumber.objects.get(organization=self.alfa, year=2026, key="n:2").doc_id, self.old_pk)
        self.assertEqual(UsedNumber.objects.get(organization=self.beta, key="n:2").doc_id, doc.pk)
        self.assertEqual(self.next_for(self.beta), "00004")


class RefusedConfirmationTests(ReuseTestCase):
    def test_reason_is_required_and_everything_stays_on_the_page(self):
        _, values = self.ask(self.admin, comment="Важно")
        response = self.confirm(values, reason="   ")
        self.assertRefused(response, "Укажите причину повторного использования номера")
        page = PageForm(html(response)).values
        self.assertEqual((page["comment"], page["number"], page["lines-0-price"]), ("Важно", "00002", "100"))
        self.assertEqual(self.confirm({**page, "action": "save"}).status_code, 302)

    def test_only_an_administrator(self):
        response, _ = self.ask(self.client)
        page = html(response)
        self.assertNotIn("number_reuse_token", page)            # ключа у менеджера нет
        self.assertNotIn("number-reuse", page)
        _, values = self.ask(self.admin)
        self.assertRefused(self.confirm(values, self.client), "может только администратор")

    def test_rights_are_read_when_saving(self):
        _, values = self.ask(self.admin)
        self.people["admin"].groups.set([Group.objects.get(name=roles.ROLE_MANAGER)])
        self.assertRefused(self.confirm(values), "может только администратор")

    def test_key_of_another_administrator(self):
        _, values = self.ask(self.admin)
        self.people["manager"].groups.add(Group.objects.get(name=roles.ROLE_ADMIN))
        self.assertRefused(self.confirm(values, self.client), "Подтверждение дано для других данных")

    def test_forged_missing_and_expired_keys(self):
        _, values = self.ask(self.admin)
        token = values["number_reuse_token"]
        for forged in ("", "1", "да", token[:-1] + ("a" if token[-1] != "a" else "b"),
                       signing.dumps(signing.loads(token, salt=numbering.REUSE_SALT), salt="другое")):
            with self.subTest(forged=forged[:12]):
                self.assertRefused(self.confirm({**values, "number_reuse_token": forged}), "Подтверждение не принято")

    def test_key_expires(self):
        area = numbering.Area("invoice", 2026, self.alfa.pk, False)
        conflict = numbering.find_conflict(area, "n:2")

        def issued(minutes_ago):
            with mock.patch("django.core.signing.time.time", return_value=time.time() - minutes_ago * 60):
                return numbering.issue_reuse(area, "n:2", self.alfa.pk, None, self.people["admin"], conflict)

        _, values = self.ask(self.admin)
        old, fresh = issued(numbering.REUSE_MINUTES + 1), issued(numbering.REUSE_MINUTES - 1)
        self.assertRefused(self.confirm({**values, "number_reuse_token": old}), "Подтверждение устарело")
        self.assertEqual(self.confirm({**values, "number_reuse_token": fresh}).status_code, 302)

    def test_key_is_bound_to_number_organization_year_and_document(self):
        self.invoice(self.alfa, "00005").delete()
        self.invoice(self.beta, "00002").delete()
        self.invoice(self.alfa, "00002", day=date(2025, 1, 1)).delete()
        _, values = self.ask(self.admin)
        for changes in ({"number": "00005"}, {"organization": self.beta}, {"date": "2025-02-02"}):
            with self.subTest(changes=str(changes)):
                self.assertRefused(self.confirm(dict(values), **changes), "Подтверждение дано для других данных")
        doc = self.filled(self.beta, "00033")
        response = self.edit(doc, self.admin, organization=self.alfa, number="00002", number_action="reuse",
                             number_reuse_token=values["number_reuse_token"], number_reuse_reason=REASON)
        self.assertRefused(response, "Подтверждение дано для других данных")

    def test_existing_document_is_never_replaced(self):
        _, values = self.ask(self.admin)
        taken = self.confirm(dict(values), number="00003")      # № 00003 есть у действующего счёта
        self.assertRefused(taken, "Номер 00003 уже используется в счёте от 01.12.2026")
        self.assertNotIn("number_reuse_token", html(taken))

    def test_history_changed_after_the_warning(self):
        """Предупреждение показано, номер занял другой администратор — первый ключ не действует."""
        _, values = self.ask(self.admin)
        _, other = self.ask(self.admin)
        self.assertEqual(self.confirm(other).status_code, 302)
        response = self.confirm(values)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Номер 00002 уже используется в счёте", flat(response))
        self.assertEqual(NumberingChange.objects.filter(action="reuse").count(), 1)

    def test_ambiguous_history_is_refused(self):
        """В общем ряду о номере две записи разных организаций — чей он, не определить."""
        self.invoice(self.beta, "00002").delete()
        _, values = self.ask(self.admin)
        self.switch(SHARED)
        response, page = self.ask(self.admin)
        self.assertIn("ранее выдавался несколько раз", flat(response))
        self.assertNotIn("number_reuse_token", page)
        self.assertRefused(self.confirm(values), "ранее выдавался несколько раз")

    def test_repeated_confirmation_opens_the_same_invoice(self):
        _, values = self.ask(self.admin)
        first, second = self.confirm(dict(values)), self.confirm(dict(values))
        self.assertEqual((first.status_code, second.status_code), (302, 302))
        self.assertEqual(first.url, second.url)
        self.assertEqual(NumberingChange.objects.filter(action="reuse").count(), 1)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002", "00003"])

    def test_rolled_back_saving_leaves_no_trace(self):
        area = numbering.Area("invoice", 2026, self.alfa.pk, False)
        conflict = numbering.find_conflict(area, "n:2")
        token = numbering.issue_reuse(area, "n:2", self.alfa.pk, None, self.people["admin"], conflict)
        before = self.state()
        with self.assertRaises(ZeroDivisionError), transaction.atomic():
            doc = Invoice(organization=self.alfa, warehouse=self.wh, customer=self.customer, number="2",
                          date=date(2026, 12, 24))
            doc.numbering_reuse = numbering.Reuse(self.people["admin"], token, REASON)
            doc.save()
            self.assertEqual(NumberingChange.objects.count(), 1)
            1 / 0
        self.assertEqual(self.state(), before)

    def test_confirmation_without_need_changes_nothing(self):
        """Кнопка подтверждения при свободном номере: обычное сохранение, в журнале пусто."""
        _, values = self.ask(self.admin)
        self.assertEqual(self.confirm(values, number="00077").status_code, 302)
        self.assertFalse(NumberingChange.objects.exists())
