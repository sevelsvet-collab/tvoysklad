"""Нумерация счетов в настоящем браузере (Chromium, Playwright; apps/core/numbering.py).

Настройка «Нумерация документов» (проверка → применение, устаревший предпросмотр, повышение
следующего номера), ручной номер в карточке и разрешение конфликта номера кнопкой «Получить
новый номер», подсказка до сохранения о следующем автоматическом номере — 18 цифр без потери
точности. Пропуски — только без Playwright, Chromium или CDN (tag browser).
"""
import re

from django.contrib.auth.models import Group
from django.test import tag
from django.utils import timezone

from apps.catalog.models import Product
from apps.core import roles
from apps.core.models import NumberingChange, NumberingSetting, Organization
from apps.documents.tests_browser_product_create import BrowserWorld

from .models import Invoice


@tag("browser")
class NumberingBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.second = Organization.objects.create(name="Вторая")
        self.cable = Product.objects.create(name="Кабель", unit=self.unit, sale_price=100)
        self.year = timezone.localdate().year

    def make_invoice(self, org, number=""):
        invoice = Invoice.objects.create(organization=org, warehouse=self.wh, customer=self.party, number=number)
        invoice.lines.create(product=self.cable, quantity=1, price="100.00", vat_rate="none")
        return invoice

    def click(self, locator):
        with self.page.expect_navigation():
            locator.click()
        self.page.wait_for_load_state("load")

    def text(self, selector):
        return re.sub(r"\s+", " ", self.page.locator(selector).first.inner_text()).strip()

    def next_numbers(self):
        rows = self.page.locator("tr[data-organization]")
        return {Organization.objects.get(pk=row.get_attribute("data-organization")).name:
                row.locator("[data-next]").inner_text().strip() for row in rows.all()}

    def test_settings_switch_stale_preview_and_raise_next(self):
        self.user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0])
        for org in (self.org, self.org, self.second):
            self.make_invoice(org)
        self.open("numbering_settings")
        self.assertEqual(self.text("#numbering-mode"), "Раздельная: свой ряд у каждой организации")
        self.assertEqual(self.next_numbers(), {"Плательщик НДС": "00003", "Без НДС": "00001", "Вторая": "00002"})

        self.click(self.page.locator("#numbering-switch"))
        self.assertIn(f"1 номер(ов) в {self.year} году уже совпадают", self.text("#numbering-preview-coincidences"))
        self.assertIn("— 00003 для любой организации", self.text("#numbering-preview-next"))
        self.make_invoice(self.second)                          # пока предпросмотр открыт: «Вторая» 00002
        self.click(self.page.locator("#numbering-apply"))
        self.assertTrue(self.page.locator("#numbering-stale").is_visible())
        self.assertEqual(NumberingSetting.objects.get(doc_type="invoice").mode, NumberingSetting.MODE_ORGANIZATION)
        self.assertIn("2 номер(ов)", self.text("#numbering-preview-coincidences"))
        self.click(self.page.locator("#numbering-apply"))
        self.assertEqual(self.text("#numbering-mode"), "Общая для всех организаций")
        shared_row = self.page.locator("#numbering-shared-row")
        self.assertEqual(shared_row.locator("[data-next]").inner_text().strip(), "00003")

        shared_row.locator('input[name="value"]').fill("00002")
        self.click(shared_row.get_by_role("button", name="Проверить…"))
        # меньшее значение — пояснение на той же странице, введённое остаётся в поле (INT-02.1)
        self.assertIn("Следующий автоматический номер — 00003.", self.text("#numbering-notice"))
        self.assertEqual(self.page.locator("#numbering-apply").count(), 0)
        self.assertEqual(self.page.locator('#numbering-shared-row input[name="value"]').input_value(), "00002")
        self.page.locator('#numbering-shared-row input[name="value"]').fill("100")
        self.click(self.page.locator("#numbering-shared-row").get_by_role("button", name="Проверить…"))
        self.assertIn("Сейчас следующий — 00003, станет — 00100", self.text("#numbering-preview-next"))
        self.click(self.page.locator("#numbering-apply"))
        self.assertEqual(self.page.locator("#numbering-shared-row [data-next]").inner_text().strip(), "00100")
        self.assertEqual(self.page.locator("#numbering-journal tbody tr").count(), 2)
        self.assertEqual(NumberingChange.objects.count(), 2)
        self.assertEqual(self.make_invoice(self.free_org).number, "00100")
        self.assertEqual(self.js_errors, [])

    def test_manual_number_and_conflict_resolution(self):
        self.make_invoice(self.org)                             # 00001
        self.make_invoice(self.org, "00005")
        invoice = self.make_invoice(self.org)                   # 00006
        self.make_invoice(self.second, "00004")
        number = 'input[name="number"]'

        # меньший свободный номер вручную — счётчик назад не двигается
        self.open("invoice_edit", invoice.pk)
        self.page.locator(number).fill("3")
        self.assertIn("Номер 3 свободен", self.preview("останется 00007")[2])
        self.click(self.page.locator('button[name=action][value="save"]'))
        invoice.refresh_from_db()
        self.assertEqual(invoice.number, "3")

        # «1» и «00001» — один номер; введённое остаётся; Enter — «Сохранить», не «Получить новый номер»
        self.page.locator(number).fill("1")
        self.assertEqual(self.preview("уже используется в счёте")[0], "taken")
        self.click(self.page.locator('button[name=action][value="save"]'))
        self.assertIn("«1» и «00001» — один номер", self.page.locator("body").inner_text())
        self.assertEqual(self.page.locator(number).input_value(), "1")
        self.assertTrue(self.page.locator("#number-renew").is_visible())
        self.page.locator(number).fill("4")
        self.preview("останется 00007")
        with self.page.expect_navigation():
            self.page.locator(number).press("Enter")
        self.page.wait_for_load_state("load")
        invoice.refresh_from_db()
        self.assertEqual((invoice.organization, invoice.number), (self.org, "4"))

        # смена организации: номер занят у новой — понятное сообщение и явное действие
        self.page.locator('select[name="organization"]').select_option(label="Вторая")
        self.page.locator('textarea[name="comment"]').fill("Перенос во вторую организацию")
        self.assertEqual(self.preview("Номер 4 уже используется")[0], "taken")      # до сохранения — в новом ряду
        self.click(self.page.locator('button[name=action][value="save"]'))
        self.assertIn("Номер 4 уже используется в счёте", self.page.locator("body").inner_text())
        self.assertIn("«Вторая»", self.page.locator("body").inner_text())
        note = self.text("#number-renew-note")
        self.assertIn(f"в ряду «Вторая», {self.year} год: сейчас это 00005", note)
        self.assertIn("Номер заранее не резервируется", note)
        self.assertEqual(self.page.locator('textarea[name="comment"]').input_value(), "Перенос во вторую организацию")
        invoice.refresh_from_db()
        self.assertEqual((invoice.organization, invoice.number), (self.org, "4"))      # ничего не записано
        self.click(self.page.locator("#number-renew"))
        invoice.refresh_from_db()
        self.assertEqual((invoice.organization, invoice.number, invoice.comment),
                         (self.second, "00005", "Перенос во вторую организацию"))
        self.assertEqual(self.page.locator(number).input_value(), "00005")
        self.assertIn("Номер присвоен при сохранении: 00005", self.page.locator("body").inner_text())

        # прежние номера остались использованными: автоматически дальше, а не назад
        self.assertEqual(self.make_invoice(self.org).number, "00007")
        self.assertEqual(self.make_invoice(self.second).number, "00006")
        self.assertEqual(self.js_errors, [])

    def preview(self, contains):
        """Дождаться подсказки с текстом contains; вернуть (вид, следующий номер, текст)."""
        self.page.wait_for_function(
            "text => { const box = document.getElementById('number-preview');"
            " return box && box.dataset.state === 'idle' && !box.hidden && box.textContent.includes(text); }",
            arg=contains)
        box = self.page.locator("#number-preview")
        return box.get_attribute("data-kind"), box.get_attribute("data-next"), self.text("#number-preview")

    def test_manual_number_preview_keeps_eighteen_digits(self):
        self.make_invoice(self.org)                             # 00001
        invoice = self.make_invoice(self.org)                   # 00002
        self.make_invoice(self.second, "00007")
        number = 'input[name="number"]'
        self.open("invoice_edit", invoice.pk)
        self.assertTrue(self.page.locator("#number-preview").is_hidden())      # свой номер — подсказки нет

        # в Number это стало бы 123456789012345680 — подсказка приходит с сервера строкой
        self.page.locator(number).fill("123456789012345678")
        kind, upcoming, text = self.preview("станет 123456789012345679")
        self.assertEqual((kind, upcoming), ("raise", "123456789012345679"))
        self.assertIn(f"Ряд: «Плательщик НДС», {self.year} год", text)
        self.assertIn("(сейчас — 00003)", text)
        self.assertIn("Номер не резервируется", text)

        # организация и год даты — другой ряд
        self.page.locator('select[name="organization"]').select_option(label="Вторая")
        kind, upcoming, text = self.preview("(сейчас — 00008)")
        self.assertEqual((kind, upcoming), ("raise", "123456789012345679"))
        self.assertIn(f"«Вторая», {self.year} год", text)
        self.page.locator('input[name="date"]').fill(f"{self.year - 1}-06-01")
        kind, _, text = self.preview(f"«Вторая», {self.year - 1} год")
        self.assertIn("(сейчас — 00001)", text)
        self.page.locator('input[name="date"]').fill(invoice.date.isoformat())
        self.page.locator('select[name="organization"]').select_option(label="Плательщик НДС")

        self.page.locator(number).fill("0999999999999999999")                 # ведущий ноль не считается
        kind, upcoming, text = self.preview("наибольший допустимый")
        self.assertEqual((kind, upcoming), ("exhaust", ""))
        self.page.locator(number).fill("1000000000000000000")
        kind, _, text = self.preview("не больше 18 значащих цифр")
        self.assertEqual(kind, "invalid")
        self.page.locator(number).fill("1")
        kind, _, text = self.preview("уже используется в счёте")
        self.assertEqual(kind, "taken")
        self.page.locator(number).fill(" 00002 ")                              # свой номер другим написанием
        self.number_preview_settled()
        self.assertTrue(self.page.locator("#number-preview").is_hidden())

        # сохранение: сервер проверяет заново и сообщает фактический результат
        self.page.locator(number).fill("123456789012345678")
        self.preview("станет 123456789012345679")
        self.click(self.page.locator('button[name=action][value="save"]'))
        body = re.sub(r"\s+", " ", self.page.locator("body").inner_text())
        self.assertIn("Номер 123456789012345678 сохранён. Номер больше прежнего счётчика: следующий автоматический "
                      f"номер в ряду «Плательщик НДС», {self.year} год — 123456789012345679", body)
        invoice.refresh_from_db()
        self.assertEqual(invoice.number, "123456789012345678")
        self.assertTrue(self.page.locator("#number-preview").is_hidden())
        self.assertEqual(self.make_invoice(self.org).number, "123456789012345679")
        self.assertEqual(self.js_errors, [])
