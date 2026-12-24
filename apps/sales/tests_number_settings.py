"""«Настройки → Нумерация документов»: таблица, пояснения, меньшее значение (INT-02.1).

Права, переключение режима и повышение следующего номера — tests_numbering.py.
"""
import re
from datetime import date

from django.urls import reverse

from apps.core.models import DocumentNumber, NumberingChange, SharedDocumentNumber

from .models import Invoice
from .tests_invoice_copy import html
from .tests_number_entry import EntryTestCase
from .tests_numbering import SHARED, flat


class SettingsPageTests(EntryTestCase):
    def setUp(self):
        super().setUp()
        self.admin = self.as_user("admin")

    def page(self, year=2026):
        return self.admin.get(reverse("numbering_settings"), {"year": year})

    def row(self, organization=None, response=None):
        """Ячейки строки таблицы: организация, год, количество, наибольший, следующий, повышение."""
        text = html(response or self.page())
        start = f'data-organization="{organization.pk}"' if organization else 'id="numbering-shared-row"'
        body = text.split(start, 1)[1].split("</tr>", 1)[0]
        return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
                for cell in re.findall(r"<td.*?</td>", body, re.S)]

    def enter(self, value, organization=None, step="preview"):
        return self.admin.post(reverse("numbering_next"), {
            "doc_type": "invoice", "year": 2026, "step": step, "value": value,
            "organization": organization.pk if organization else ""})

    def test_columns_and_plain_series(self):
        self.invoice(self.alfa, "00001")
        self.invoice(self.alfa, "00002")
        text = flat(self.page())
        for title in ("Организация", "Год", "Количество счетов", "Максимальный существующий номер",
                      "Следующий автоматический номер"):
            self.assertIn(f">{title}</th>", text)
        self.assertEqual(self.row(self.alfa)[:5], ["Альфа", "2026", "2", "00002", "00003"])
        self.assertEqual(self.row(self.beta)[:5], ["Бета", "2026", "0", "—", "00001"])
        self.assertNotIn("data-why", html(self.page()))          # следующий — «наибольший + 1»: пояснять нечего

    def test_why_next_is_not_the_maximum_plus_one(self):
        self.invoice(self.alfa, "00005")
        self.invoice(self.alfa, "00009").delete()
        cells = self.row(self.alfa)
        self.assertEqual(cells[2:5], ["1", "00005", "00010"])
        self.assertIn("Номер 00009 уже выдавался", cells[5])
        self.enter("00100", self.beta, step="apply")
        self.assertIn("повышен администратором 24.12.2026", self.row(self.beta)[5])
        DocumentNumber.objects.filter(organization=self.beta).update(last_number=500)
        self.assertIn("Счётчик помнит номера до 00500", self.row(self.beta)[5])

    def test_smaller_value_is_explained_and_kept_in_the_field(self):
        self.invoice(self.alfa, "00192")
        before = self.state()
        for step in ("preview", "apply"):
            with self.subTest(step=step):
                response = self.enter("00105", self.alfa, step)
                self.assertEqual(response.status_code, 200)
                text = flat(response)
                self.assertIn("Следующий автоматический номер — 00193. Чтобы выставить отдельный счёт с меньшим "
                              "свободным номером, укажите его непосредственно в карточке счёта. Автоматическая "
                              "последовательность сохранится. Номер 00105 сейчас свободен.", text)
                self.assertNotIn("alert-danger", text)
                self.assertIn('id="numbering-rows"', text)          # та же страница, не отдельный экран ошибки
                self.assertIn('value="00105"', html(response).split(f'data-organization="{self.alfa.pk}"')[1]
                              .split("</tr>")[0])
                self.assertEqual(html(response).count('value="00105"'), 1)
        self.assertEqual(self.state(), before)

    def test_smaller_value_that_is_not_free(self):
        self.invoice(self.alfa, "00105", day=date(2026, 9, 17))
        self.invoice(self.alfa, "00106").delete()
        self.invoice(self.alfa, "00192")
        self.assertIn("Номер 00105 уже используется в счёте от 17.09.2026", flat(self.enter("105", self.alfa)))
        self.assertIn("Этот номер ранее выдавался", flat(self.enter("106", self.alfa)))

    def test_same_and_wrong_values(self):
        self.invoice(self.alfa, "00192")
        self.assertIn("уже 00193 — менять нечего", flat(self.enter("193", self.alfa)))
        for value in ("А-15", "0", "", "1" * 19):
            with self.subTest(value=value):
                response = self.enter(value, self.alfa)
                self.assertIn("целое число от 1 до", flat(response))
                self.assertIn(f'value="{value}"', html(response))
        self.assertFalse(NumberingChange.objects.exists())

    def test_no_claim_that_all_smaller_numbers_were_issued(self):
        self.invoice(self.alfa, "00192")
        text = flat(self.enter("00105", self.alfa)) + flat(self.page())
        for wrong in ("уже использовались или выдавались", "номера до 00192", "Использовано до"):
            self.assertNotIn(wrong, text)

    def test_shared_series(self):
        self.invoice(self.alfa, "00005")
        self.invoice(self.beta, "00007")
        self.switch(SHARED)
        self.assertEqual(self.row()[1:5], ["2026", "2", "00007", "00008"])
        self.assertEqual(self.row(self.alfa)[2:5], ["1", "00005", "в общем ряду"])
        response = self.enter("00006")
        self.assertIn("Номер 00006 сейчас свободен", flat(response))
        self.assertEqual(html(response).count('value="00006"'), 1)
        self.enter("00100", step="apply")
        self.assertEqual(self.next_for(self.alfa), "00100")
        self.assertIn("повышен администратором", self.row()[5])
        self.assertEqual(SharedDocumentNumber.objects.get().last_number, 99)

    def test_next_year_needs_no_setting(self):
        self.invoice(self.alfa, "00192")
        self.assertIn("каждый новый год сам начинается с 00001", flat(self.page()))
        self.assertEqual(self.save_new(date="2027-01-01").number, "00001")
        self.assertEqual(self.row(self.alfa, self.page(2027))[1:5], ["2027", "1", "00001", "00002"])

    def test_raised_next_works_until_reached(self):
        self.enter("00100", self.alfa, step="apply")
        self.assertEqual(self.save_new().number, "00100")
        self.assertEqual(self.save_new(number="00050").number, "00050")     # промежуток свободен для ручных номеров
        self.assertEqual(self.save_new().number, "00101")
        self.assertEqual(Invoice.objects.count(), 3)
