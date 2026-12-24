"""Нумерация счетов: диапазон чисел, старые значения вне диапазона, подсказка карточки
(п. 13, apps/core/numbering.py, docs/organization-numbering-plan.md — «Ручной номер и диапазон»).

Воспроизводят дефекты, найденные аудитом (docs/organization-numbering-audit.md, раздел 1):
большой ручной номер не двигал автоматическую выдачу, старый большой счётчик останавливал её
молча («ряд исчерпан»), счёт из отгрузки советовал «попробовать ещё раз». SQLite и PostgreSQL.
"""
import json
import re
from datetime import date
from unittest import mock

from django.db import DatabaseError, connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core import numbering
from apps.core.models import DocumentNumber, NumberingChange, NumberingSetting, UsedNumber

from . import invoice_from_shipment
from .models import Invoice, InvoiceLine, Shipment, ShipmentLine
from .tests_invoice_copy import PageForm, html
from .tests_numbering import D, SHARED, NumberingTestCase, flat

MAX = numbering.MAX_VALUE
MAX_TEXT = "999999999999999999"            # 18 девяток
OVER = "1000000000000000000"              # 19 значащих цифр


def writes(queries):
    return [q["sql"] for q in queries if re.match(r"\s*(INSERT|UPDATE|DELETE)", q["sql"], re.I)]


class RangeTests(NumberingTestCase):
    """Ручной номер до 18 значащих цифр: больший поднимает счётчик, меньший его не двигает,
    больше 18 — отказ до записи; граница — понятный устойчивый отказ без переполнения."""

    def state(self):
        return (list(Invoice.objects.order_by("pk").values_list("pk", "number")),
                list(UsedNumber.objects.order_by("pk").values_list("pk", "key")),
                list(DocumentNumber.objects.order_by("pk").values_list("pk", "last_number")))

    def test_big_manual_number_moves_next_automatic(self):
        self.invoice(self.alfa)                                               # 00001
        for number, following in (("3000000000", "3000000001"), ("2147483648", "3000000001"),
                                  ("123456789012345678", "123456789012345679")):
            response = self.create_via_form(self.alfa, number, follow=True)
            self.assertEqual(response.status_code, 200, number)
            self.assertTrue(Invoice.objects.filter(number=number).exists(), number)
            self.assertEqual(self.next_for(self.alfa), following, number)
        self.assertIn("Номер 123456789012345678 сохранён. Номер больше прежнего счётчика: следующий автоматический "
                      "номер в ряду «Альфа», 2026 год — 123456789012345679", flat(response))
        counter = DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice", year=2026)
        self.assertEqual(counter.last_number, 123456789012345678)
        self.assertEqual(UsedNumber.objects.get(key="n:123456789012345678").value, 123456789012345678)
        self.assertEqual(self.invoice(self.alfa).number, "123456789012345679")
        self.assertEqual(self.invoice(self.beta).number, "00001")             # другая организация — свой ряд

    def test_lower_free_number_keeps_big_counter(self):
        self.invoice(self.alfa, "3000000000")
        response = self.create_via_form(self.alfa, "5", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("больше прежнего счётчика", flat(response))
        self.assertEqual(DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice").last_number, 3_000_000_000)
        self.assertEqual(self.invoice(self.alfa).number, "3000000001")

    def test_upper_boundary_and_next_after_it(self):
        self.invoice(self.alfa, "999999999999999998")
        self.assertEqual(self.invoice(self.alfa).number, MAX_TEXT)             # наибольший — автоматически
        with self.assertRaises(numbering.NumberingError) as caught:
            self.invoice(self.alfa)
        self.assertIn("исчерпан", caught.exception.text)
        self.assertIn("999 999 999 999 999 999", caught.exception.text)
        self.assertNotIn("ещё раз", caught.exception.text)
        before = self.state()
        with self.assertRaises(numbering.NumberingError):                       # устойчиво: повтор — то же
            self.invoice(self.alfa)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.invoice(self.alfa, "7").number, "7")             # вручную — можно
        self.assertEqual(DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice").last_number, MAX)
        # ручной наибольший сразу исчерпывает ряд — и сообщение говорит об этом после сохранения
        response = self.create_via_form(self.beta, "000" + MAX_TEXT, follow=True)   # нули цифр не добавляют
        self.assertIn("наибольший допустимый: ряд «Бета», 2026 год исчерпан", flat(response))
        self.assertEqual(Invoice.objects.get(organization=self.beta).number, "000" + MAX_TEXT)   # написание то же
        with self.assertRaises(numbering.NumberingError):
            self.invoice(self.beta)

    def test_number_beyond_range_is_refused_before_write(self):
        self.invoice(self.alfa)
        before = self.state()
        for number in (OVER, "3" * 25, "0" * 13 + OVER):                      # 19, 25 значащих; нули не спасают
            response = self.create_via_form(self.alfa, number, comment="введённое остаётся")
            self.assertEqual(response.status_code, 200, number)
            self.assertIn(f"Номер {number} не принят: числовой номер — не больше 18 значащих цифр", flat(response))
            self.assertIn("Текстом такой номер не сохраняется", flat(response))
            self.assertEqual(PageForm(html(response)).values["comment"], "введённое остаётся")
            with self.assertRaises(numbering.NumberingError):
                self.invoice(self.alfa, number)                                # мимо формы — тот же отказ
            self.assertEqual(self.state(), before, number)
        doc = self.invoice(self.alfa, "8")
        doc.number = OVER
        with self.assertRaises(numbering.NumberingError):
            doc.save()
        doc.refresh_from_db()
        self.assertEqual(doc.number, "8")

    def test_very_long_input(self):
        self.assertEqual(self.create_via_form(self.alfa, "1" * 33).status_code, 200)   # длиннее поля — форма
        for number in ("1" * 33, "9" * 64, "Б" * 40):
            with self.assertRaises(numbering.NumberingError) as caught:             # мимо формы — до записи
                self.invoice(self.alfa, number)
            self.assertIn("длиннее 32 знаков", caught.exception.text)
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(UsedNumber.objects.exists())

    def test_spaces_and_leading_zeros_are_one_number_display_kept(self):
        self.invoice(self.alfa, "00120")
        for number in ("120", " 120 ", "000120"):
            with self.assertRaises(numbering.NumberTaken, msg=number):
                self.invoice(self.alfa, number)
        self.assertEqual(self.create_via_form(self.alfa, " 120 ").status_code, 200)
        self.assertEqual(self.invoice(self.beta, "120").number, "120")         # другая организация — свободен
        self.assertEqual(self.numbers(self.alfa), ["00120"])                    # написание не переписано
        self.assertEqual(self.invoice(self.alfa).number, "00121")


class ExhaustedSeriesPathsTests(NumberingTestCase):
    """Ряд исчерпан: каждый путь создания счёта показывает понятный отказ, ничего не записав;
    повтор не поможет — совета «попробуйте ещё раз» нет, бесконечных повторов нет."""

    def setUp(self):
        super().setUp()
        DocumentNumber.objects.create(organization=self.alfa, doc_type="invoice", year=2026, last_number=MAX)
        self.source = self.invoice(self.beta)

    def state(self):
        return (list(Invoice.objects.order_by("pk").values_list("pk", "number", "organization_id")),
                list(UsedNumber.objects.order_by("pk").values_list("pk", "key", "doc_id")),
                list(DocumentNumber.objects.order_by("pk").values_list("pk", "last_number")),
                InvoiceLine.objects.count())

    def assert_refused(self, text):
        self.assertIn("Ряд номеров «Альфа», 2026 год исчерпан", text)
        self.assertNotIn("ещё раз", text)

    def test_form_and_copy(self):
        before = self.state()
        response = self.create_via_form(self.alfa, comment="сохраните меня")
        self.assertEqual(response.status_code, 200)
        self.assert_refused(flat(response))
        self.assertEqual(PageForm(html(response)).values["comment"], "сохраните меня")
        self.assertNotContains(response, 'id="number-renew"')                 # не «занят»: новый номер не поможет
        page = self.client.get(reverse("invoice_copy", args=[self.source.pk]))
        data = {**PageForm(html(page)).values, "organization": self.alfa.pk, "date": "2026-12-01", "action": "save"}
        response = self.client.post(reverse("invoice_copy", args=[self.source.pk]), data)
        self.assertEqual(response.status_code, 200)
        self.assert_refused(flat(response))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.create_via_form(self.alfa, "00042").status_code, 302)   # вручную — можно

    def test_invoice_from_shipment(self):
        shipment = Shipment.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer)
        ShipmentLine.objects.create(shipment=shipment, product=self.product, quantity=1, price=100, vat_rate="none")
        today_counter = DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice")
        today_counter.year = timezone.localdate().year                          # счёт из отгрузки — сегодняшний
        today_counter.save()
        before = self.state()
        basis = Shipment.objects.filter(pk=shipment.pk).values("invoice_id", "torg12_basis", "torg12_basis_blank").get()
        response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        text = flat(response)
        self.assertIn("Счёт не создан:", text)
        self.assertIn("исчерпан", text)
        self.assertIn("Отгрузка не изменилась", text)
        self.assertNotIn("ещё раз", text)
        self.assertEqual(self.state(), before)
        self.assertEqual(Shipment.objects.filter(pk=shipment.pk).values(
            "invoice_id", "torg12_basis", "torg12_basis_blank").get(), basis)
        with self.assertRaises(numbering.NumberingError):                       # сервис — то же, без записи
            invoice_from_shipment.create(shipment.pk)
        self.assertEqual(self.state(), before)

    def test_admin_add(self):
        from django.contrib.auth import get_user_model

        admin = Client()
        admin.force_login(get_user_model().objects.create_superuser("root", "root@example.com", "x"))
        before = self.state()
        data = {"date": "01.12.2026", "time": "10:00:00", "organization": self.alfa.pk, "warehouse": self.wh.pk,
                "customer": self.customer.pk, "contract": "", "due_date": "", "comment": "", "status": "draft",
                "paid_amount": "0", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000"}
        response = admin.post(reverse("admin:sales_invoice_add"), data)
        self.assertEqual(response.status_code, 200)                             # ошибка формы, не 500
        self.assert_refused(flat(response))
        self.assertEqual(self.state(), before)

    def test_code(self):
        before = self.state()
        with self.assertRaises(numbering.NumberingError):
            self.invoice(self.alfa)
        self.assertEqual(self.state(), before)


class FromShipmentRollbackTests(NumberingTestCase):
    """Счёт из отгрузки — одна транзакция: сбой после записи счёта, строк, учёта и счётчика
    откатывает всё. Следующий счёт получает тот же номер, отгрузка не изменилась."""

    def test_failure_after_number_written_rolls_back_everything(self):
        self.invoice(self.alfa, day=timezone.localdate())                       # 00001
        shipment = Shipment.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer)
        ShipmentLine.objects.create(shipment=shipment, product=self.product, quantity=1, price=100, vat_rate="none")
        before = (list(Invoice.objects.values_list("pk", "number")), InvoiceLine.objects.count(),
                  list(UsedNumber.objects.values_list("pk", "key")),
                  list(DocumentNumber.objects.filter(doc_type="invoice").values_list("pk", "last_number")))
        written = []
        original = numbering.after_save

        def record(pending):
            original(pending)
            written.append((Invoice.objects.count(), UsedNumber.objects.count(),
                            DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice").last_number))

        with mock.patch.object(numbering, "after_save", record), \
                mock.patch("apps.sales.models.PostableQuerySet.update", side_effect=DatabaseError("сбой связи")):
            response = self.client.post(reverse("shipment_to_invoice", args=[shipment.pk]), follow=True)
        self.assertEqual(written, [(2, 2, 2)])                                 # счёт, учёт и счётчик были записаны
        self.assertIn("Счёт не создан: не удалось записать данные", flat(response))
        self.assertEqual((list(Invoice.objects.values_list("pk", "number")), InvoiceLine.objects.count(),
                          list(UsedNumber.objects.values_list("pk", "key")),
                          list(DocumentNumber.objects.filter(doc_type="invoice").values_list("pk", "last_number"))), before)
        self.assertIsNone(Shipment.objects.get(pk=shipment.pk).invoice_id)
        invoice, created, _, _ = invoice_from_shipment.create(shipment.pk)
        self.assertTrue(created)
        self.assertEqual(invoice.number, "00002")                               # номер отката — следующему


class LegacyBeyondRangeTests(NumberingTestCase):
    """Значения больше 999 999 999 999 999 999, записанные раньше (прежней версией или в обход):
    не изменяются и остаются занятыми, но выдачу их ряда останавливают до решения администратора;
    общий режим при них не включается; отчёт их показывает."""

    def setUp(self):
        super().setUp()
        self.big = self.invoice(self.alfa, "00001")
        Invoice.objects.filter(pk=self.big.pk).update(number="1234567890123456789")   # как записала прежняя версия
        UsedNumber.objects.filter(doc_id=self.big.pk).update(key="n:1234567890123456789", value=None,
                                                             number="1234567890123456789")
        self.big.refresh_from_db()

    def test_automatic_issue_stops_only_in_affected_series(self):
        with self.assertRaises(numbering.NumberingError) as caught:
            self.invoice(self.alfa)
        text = caught.exception.text
        self.assertIn("Автоматическая выдача в ряду «Альфа», 2026 год остановлена", text)
        self.assertIn(f"счёт id {self.big.pk} № 1234567890123456789", text)
        self.assertIn("numbering_report", text)
        self.assertEqual(self.invoice(self.beta).number, "00001")               # другие ряды работают
        self.assertEqual(self.invoice(self.alfa, day=date(2025, 5, 5)).number, "00001")
        response = self.create_via_form(self.alfa, "5", follow=True)            # вручную — можно
        self.assertEqual(response.status_code, 200)
        self.assertIn("Номер 5 сохранён. Автоматическая выдача в ряду «Альфа», 2026 год остановлена", flat(response))
        self.assertEqual(Invoice.objects.get(pk=self.big.pk).number, "1234567890123456789")   # не изменён
        response = self.create_via_form(self.alfa)
        self.assertIn("остановлена", flat(response))

    def test_old_document_saves_but_number_does_not_move(self):
        self.assertEqual(self.edit(self.big, comment="без смены номера").status_code, 302)
        self.assertEqual(self.edit(self.big, number="01234567890123456789").status_code, 302)   # то же число
        response = self.edit(self.big, organization=self.beta, number="01234567890123456789")
        self.assertEqual(response.status_code, 200)                              # в другой ряд — нельзя
        self.assertIn("не принят: числовой номер — не больше 18 значащих цифр", flat(response))
        self.big.refresh_from_db()
        self.assertEqual((self.big.organization, self.big.number), (self.alfa, "01234567890123456789"))
        self.assertEqual(UsedNumber.objects.filter(organization=self.beta).count(), 0)

    def test_deleted_document_keeps_series_stopped(self):
        self.big.delete()
        self.assertTrue(UsedNumber.objects.filter(key="n:1234567890123456789").exists())
        with self.assertRaises(numbering.NumberingError):
            self.invoice(self.alfa)

    def test_old_counter_beyond_range(self):
        DocumentNumber.objects.create(organization=self.beta, doc_type="invoice", year=2026, last_number=MAX + 5)
        with self.assertRaises(numbering.NumberingError) as caught:
            self.invoice(self.beta)
        self.assertIn(f"счётчик «Бета» — {MAX + 5}", caught.exception.text)
        self.assertEqual(DocumentNumber.objects.get(organization=self.beta, doc_type="invoice").last_number, MAX + 5)   # не уменьшен
        self.assertEqual(self.invoice(self.beta, "00003").number, "00003")
        self.assertEqual(DocumentNumber.objects.get(organization=self.beta, doc_type="invoice").last_number, MAX + 5)

    def test_settings_refuse_raise_and_shared_mode(self):
        admin = self.as_user("admin")
        page = admin.get(reverse("numbering_settings"))
        self.assertIn("Автоматическая выдача номеров не работает в 1 ряд(ах) 2026 года", flat(page))
        self.assertIn('остановлен</span>', html(page))
        page = admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026, "organization": self.alfa.pk,
                                                       "value": "00100", "step": "apply"})
        self.assertIn("Следующий номер не изменён", flat(page))
        page = admin.post(reverse("numbering_mode"), {"doc_type": "invoice", "mode": SHARED, "year": 2026,
                                                       "step": "preview"})
        self.assertIn("Общая нумерация не включится", flat(page))
        self.assertNotContains(page, 'id="numbering-apply"')
        digest = numbering.mode_preview(numbering.SERIES["invoice"], SHARED, 2026)["digest"]
        with self.assertRaisesMessage(numbering.Refused, "Общая нумерация не включена"):
            numbering.switch_mode(numbering.SERIES["invoice"], SHARED, 2026, digest, self.people["admin"])
        self.assertEqual(numbering.current_mode("invoice"), NumberingSetting.MODE_ORGANIZATION)
        self.assertFalse(NumberingChange.objects.exists())
        self.assertEqual(DocumentNumber.objects.filter(organization=self.alfa).count(), 1)

    def test_report_shows_values_beyond_range(self):
        import io

        from django.core.management import call_command

        DocumentNumber.objects.create(organization=self.beta, doc_type="invoice", year=2026, last_number=MAX + 1)
        out = io.StringIO()
        call_command("numbering_report", "--doc-type", "invoice", stdout=out)
        text = out.getvalue()
        self.assertIn(f"id {self.big.pk} «1234567890123456789»", text)
        self.assertIn(f"2026, организация id {self.beta.pk}: счётчик {MAX + 1}", text)
        self.assertIn(f"2026, организация id {self.alfa.pk}: в учёте номер 1234567890123456789 (документ id "
                      f"{self.big.pk})", text)
        self.assertIn("номера и достигнутые значения не уменьшаются", text)


class ManualNumberPreviewTests(NumberingTestCase):
    """Подсказка карточки до сохранения: каким станет следующий автоматический номер. Учитывает
    организацию, год и режим; только чтение; значения — строки (точность 18 цифр)."""

    def preview(self, number, org=None, day="2026-12-01", doc=None, client=None):
        response = (client or self.client).get(reverse("invoice_number_preview"), {
            "number": number, "organization": (org or self.alfa).pk, "date": day, "doc": doc.pk if doc else ""})
        self.assertEqual(response.status_code, 200)
        return response.json(), response.content.decode()

    def test_raise_shows_next_exactly_as_string(self):
        self.invoice(self.alfa)
        data, raw = self.preview("123456789012345678")
        self.assertEqual(data["kind"], "raise")
        self.assertEqual(data["next"], "123456789012345679")
        self.assertIn('"next": "123456789012345679"', raw)                    # строка, не число JSON
        self.assertIn("станет 123456789012345679 (сейчас — 00002)", data["text"])
        self.assertIn("Номер не резервируется", data["note"])
        self.assertEqual(json.loads(raw)["next"], "123456789012345679")

    def test_organization_year_and_mode(self):
        for _ in range(3):
            self.invoice(self.alfa)
        self.invoice(self.beta)
        for params, row, now in (((None, "2026-12-01"), "«Альфа», 2026 год", "00004"),
                                 ((self.beta, "2026-12-01"), "«Бета», 2026 год", "00002"),
                                 ((None, "2025-03-01"), "«Альфа», 2025 год", "00001")):
            data = self.preview("10", *params)[0]
            self.assertIn(f"станет 00011 (сейчас — {now})", data["text"])
            self.assertIn(f"Ряд: {row}.", data["note"])
        self.assertEqual(self.preview("2")[0]["kind"], "taken")
        self.assertEqual(self.preview("2", self.beta)[0]["kind"], "raise")       # у Беты 00002 свободен
        self.switch(SHARED)
        data = self.preview("10", self.beta)[0]
        self.assertIn("станет 00011 (сейчас — 00004)", data["text"])
        self.assertIn("Ряд: все организации, 2026 год.", data["note"])
        self.assertEqual(self.preview("3", self.beta)[0]["kind"], "taken")        # общий: занят у Альфы

    def test_kinds(self):
        doc = self.invoice(self.alfa, "00010")
        self.assertEqual(self.preview("5")[0]["kind"], "keep")
        self.assertIn("останется 00011", self.preview("5")[0]["text"])
        self.assertEqual(self.preview("10")[0]["kind"], "taken")
        self.assertEqual(set(self.preview("10", doc=doc)[0].values()), {""})       # свой номер — подсказки нет
        self.assertEqual(self.preview("010", doc=doc)[0]["kind"], "")             # другое написание своего
        self.assertEqual(self.preview(OVER)[0]["kind"], "invalid")
        self.assertEqual(self.preview("1" * 33)[0]["kind"], "invalid")
        self.assertEqual(self.preview(MAX_TEXT)[0]["kind"], "exhaust")
        self.assertEqual(self.preview("А-15")[0]["kind"], "free")                 # текст счётчик не меняет
        self.assertIn("останется 00011", self.preview("А-15")[0]["text"])
        self.assertEqual(self.preview("")[0]["kind"], "empty")
        self.assertIn("Номер присвоится при сохранении. Сейчас следующий — 00011", self.preview("")[0]["text"])
        Invoice.objects.filter(pk=doc.pk).update(number=OVER)
        data = self.preview("7")[0]
        self.assertEqual(data["kind"], "stopped")
        self.assertIn("Номер 7 свободен.", data["text"])

    def test_read_only_and_roles(self):
        self.invoice(self.alfa)
        with CaptureQueriesContext(connection) as queries:
            self.preview("500")
        self.assertEqual(writes(queries), [])
        self.assertEqual(self.as_user("keeper").get(reverse("invoice_number_preview")).status_code, 403)
        self.assertEqual(self.client_class().get(reverse("invoice_number_preview")).status_code, 302)
        self.assertEqual(self.client.post(reverse("invoice_number_preview")).status_code, 405)
        for params in ({"number": "5", "organization": "x", "date": "2026-12-01"},
                       {"number": "5", "organization": self.alfa.pk, "date": "вчера"},
                       {"number": "5", "organization": self.alfa.pk, "date": "2026-12-01", "doc": "abc"}):
            response = self.client.get(reverse("invoice_number_preview"), params)
            self.assertEqual(response.status_code, 200)

    def test_card_has_preview_and_server_rechecks(self):
        page = self.client.get(reverse("invoice_create"))
        self.assertIn(f'data-url="{reverse("invoice_number_preview")}"', html(page))
        self.assertIn("js/number-preview.js", html(page))
        # подсказка не резервирует: пока карточка открыта, другой счёт занял номер — сервер откажет
        self.assertEqual(self.preview("00050")[0]["kind"], "raise")
        self.invoice(self.alfa, "50")
        response = self.create_via_form(self.alfa, "00050")
        self.assertEqual(response.status_code, 200)
        self.assertIn("уже используется в счёте", flat(response))

    def test_failed_save_renders_preview_in_markup(self):
        """После неудачного сохранения подсказка — в разметке, без фонового запроса при загрузке:
        номер остаётся на форме, сервер пересчитал, что он сделает со счётчиком."""
        doc = self.invoice(self.alfa)
        response = self.edit(doc, number="123456789012345678", customer="")       # ошибка в другом поле
        self.assertEqual(response.status_code, 200)
        page = html(response)
        self.assertRegex(page, r'id="number-preview" class="number-preview text-success-emphasis" role="status" aria-live="polite"')
        self.assertIn('data-kind="raise" data-next="123456789012345679"', page)
        self.assertIn("станет 123456789012345679 (сейчас — 00002)", flat(response))
        self.assertEqual(Invoice.objects.get(pk=doc.pk).number, "00001")
        response = self.edit(doc, number="00001", customer="")                     # свой номер — подсказки нет
        self.assertIn('id="number-preview" class="number-preview" hidden', html(response))
        self.invoice(self.alfa, "00007")
        response = self.edit(doc, number="7")                                      # занят: причина у поля
        self.assertIn("уже используется в счёте", flat(response))
        self.assertIn('id="number-preview" class="number-preview" hidden', html(response))
        page = html(self.client.get(reverse("invoice_edit", args=[doc.pk])))        # без отправки — пусто
        self.assertIn('id="number-preview" class="number-preview" hidden', page)
