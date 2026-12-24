"""Основание в ТОРГ-12 и имя файла — в настоящем браузере (Chromium, Playwright).

Карточка проведённой отгрузки → окно «Основание в ТОРГ-12» → сохранение → печать:
просмотр HTML и PDF по ссылке меню «Печать». Имя файла проверяется тем, что предлагает
браузер при скачивании (Content-Disposition). Пропуски — только без Playwright, Chromium
или CDN (tag browser).
"""
import datetime
import io
import time

from django.test import tag

from apps.catalog.models import Product
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.inventory.models import StockMovement
from apps.purchases.models import Receipt

from .models import Invoice, Shipment

DAY = datetime.date(2026, 12, 3)
BASIS = "Договор поставки № 12/П от 01.11.2026\nСпецификация № 3 <к договору>"
FILE = "ТОРГ-12 № 00009 от 03.12.2026.pdf"


@tag("browser")
class Torg12BasisBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        product = Product.objects.create(name="Кабель", unit=self.unit)
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.party,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=product, quantity=10, price=100)
        receipt.post()
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                              number="00057", date=DAY)
        self.invoice.lines.create(product=product, quantity=2, price=150, vat_rate="20")
        self.shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                                invoice=self.invoice, number="00009", date=DAY)
        self.shipment.lines.create(product=product, quantity=2, price=150, vat_rate="20")
        self.shipment.post()
        self.downloads = []
        # обработчик — функция Python: Playwright помечает её, встроенный метод списка не подходит
        self.context.on("page", lambda page: page.on("download", lambda download: self.downloads.append(download)))

    # ----- действия

    def open_card(self):
        self.open("shipment_edit", self.shipment.pk)

    def line(self):
        return self.page.locator("[data-torg12-basis]").inner_text()

    def modal(self):
        return self.page.locator("#torg12BasisModal")

    def wait_modal_shown(self):
        self.page.wait_for_function("""() => {
          const modal = bootstrap.Modal.getInstance(document.getElementById('torg12BasisModal'));
          return modal && modal._isShown && !modal._isTransitioning;
        }""")

    def open_basis(self):
        self.page.locator("[data-torg12-basis] button", has_text="Изменить").click()
        self.wait_modal_shown()
        return self.modal()

    def submit(self, name):
        with self.page.expect_navigation():
            # не exact: в имя кнопки входит значок (символ шрифта значков)
            self.modal().get_by_role("button", name=name).click()
        self.page.wait_for_load_state("load")

    def print_menu(self, item):
        self.page.get_by_role("button", name="Печать").click()
        return self.page.get_by_role("link", name=item, exact=True)

    def stored(self):
        return Shipment.objects.get(pk=self.shipment.pk).torg12_basis

    def movements(self):
        return list(StockMovement.objects.order_by("pk").values())

    def download_pdf(self):
        """«ТОРГ-12 (PDF)» из меню: новая вкладка, браузер без просмотрщика PDF скачивает файл."""
        self.downloads.clear()
        self.print_menu("ТОРГ-12 (PDF)").click()
        deadline = time.monotonic() + 20
        while not self.downloads and time.monotonic() < deadline:
            self.page.wait_for_timeout(100)
        self.assertEqual(len(self.downloads), 1, "браузер не начал скачивание PDF")
        download = self.downloads[0]
        self.assertIsNone(download.failure())
        with open(download.path(), "rb") as fh:
            return download.suggested_filename, fh.read()

    def pdf_text(self, data):
        from pypdf import PdfReader

        return " ".join("".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages).split())

    # ----- сценарии

    def test_manual_basis_is_printed_and_downloaded_with_clear_name(self):
        before = self.movements()
        self.open_card()
        self.assertIn("Счёт № 00057 от 03.12.2026", self.line())
        self.assertIn("автоматически, по счёту", self.line())

        modal = self.open_basis()
        self.assertTrue(modal.locator("#basis-mode-auto").is_checked())
        modal.locator("#basis-text").fill(BASIS)
        self.assertTrue(modal.locator("#basis-mode-manual").is_checked())     # ввод текста выбрал «Вручную»
        self.submit("Сохранить")
        self.assertIn("Основание в ТОРГ-12 сохранено", self.page.locator(".alert-success").inner_text())
        self.assertIn("Договор поставки № 12/П от 01.11.2026\nСпецификация № 3 <к договору>", self.line())
        self.assertIn("вручную", self.line())
        self.assertEqual(self.stored(), BASIS)
        self.assertEqual(self.movements(), before)
        self.assertEqual(self.page.locator(".badge.bg-success").inner_text().strip(), "Проведён")

        # просмотр HTML: заголовок вкладки и строка «Основание»
        with self.context.expect_page() as info:
            self.print_menu("ТОРГ-12 — просмотр (HTML)").click()
        view = info.value
        view.wait_for_load_state("load")
        self.assertEqual(view.title(), "ТОРГ-12 № 00009 от 03.12.2026")
        cell = view.locator("td.muted", has_text="Основание:").locator("xpath=following-sibling::td[1]")
        self.assertEqual(cell.inner_text(), BASIS)
        self.assertEqual(cell.locator("br").count(), 1)
        view.close()

        # PDF по ссылке меню: имя файла — из заголовка сервера
        name, data = self.download_pdf()
        self.assertEqual(name, FILE)
        self.assertTrue(data.startswith(b"%PDF"))
        try:
            text = self.pdf_text(data)
        except ImportError:
            self.skipTest("pypdf не установлен — текст PDF не проверен (имя и формат проверены)")
        self.assertIn("Договор поставки № 12/П от 01.11.2026", text)
        self.assertIn("Спецификация № 3 <к договору>", text)
        self.assertNotIn("Счёт № 00057", text)
        self.assertEqual(self.js_errors, [])

    def test_empty_manual_basis_keeps_window_and_text(self):
        self.open_card()
        modal = self.open_basis()
        modal.locator("#basis-mode-manual").check()
        modal.locator("#basis-text").fill("   \n  ")
        self.submit("Сохранить")
        self.wait_modal_shown()                                    # окно открыто сразу с ошибкой
        self.assertIn("пустое основание не сохраняется", modal.locator("[data-basis-error]").inner_text())
        self.assertTrue(modal.locator("#basis-mode-manual").is_checked())
        self.assertEqual(modal.locator("#basis-text").input_value(), "   \n  ")
        self.assertIsNone(self.stored())

        # исправить в том же окне и сохранить
        modal.locator("#basis-text").fill("Заказ № 4")
        self.submit("Сохранить")
        self.assertEqual(self.stored(), "Заказ № 4")
        self.assertEqual(self.js_errors, [])

    def test_return_to_automatic(self):
        Shipment.objects.filter(pk=self.shipment.pk).update(torg12_basis="Заказ № 4")
        self.open_card()
        self.assertIn("Заказ № 4", self.line())
        self.open_basis()
        self.submit("Вернуть автоматическое")
        self.assertIsNone(self.stored())
        self.assertIn("Счёт № 00057 от 03.12.2026", self.line())
        self.assertIn("снова автоматическое", self.page.locator(".alert-success").inner_text())
        name, data = self.download_pdf()
        self.assertEqual(name, FILE)
        try:
            self.assertIn("Счёт № 00057 от 03.12.2026", self.pdf_text(data))
        except ImportError:
            pass
        self.assertEqual(self.js_errors, [])

    def printed_basis_cell(self):
        """Поле «Основание» в просмотре ТОРГ-12 (меню «Печать»): текст, "" — поле пустое, None — поля нет."""
        with self.page.expect_popup() as popup:
            self.print_menu("ТОРГ-12 — просмотр (HTML)").click()
        view = popup.value
        view.wait_for_load_state("load")
        cells = view.locator("td.muted", has_text="Основание:")
        value = cells.locator("xpath=following-sibling::td[1]").inner_text() if cells.count() else None
        view.close()
        return value

    def test_invoice_from_shipment_keeps_no_basis_and_mode_is_explained(self):
        """Отгрузка без счёта → «Создать → Счёт»: связь есть, а поле «Основание» в ТОРГ-12 по-прежнему пустое;
        карточка и окно объясняют режим «Не печатать»; из него можно перейти к тексту и к автоматическому."""
        alone = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                        number="00010", date=DAY)
        alone.lines.create(product=Product.objects.get(name="Кабель"), quantity=1, price=150, vat_rate="20")
        alone.post()
        self.shipment = alone
        self.open_card()
        self.assertIn("не печатается — отгрузка без счёта", self.line())
        self.assertEqual(self.printed_basis_cell(), "")
        self.page.get_by_role("button", name="Создать").click()
        with self.page.expect_navigation():
            self.page.locator("#shipment-create-menu").get_by_role("button", name="Счёт").click()
        self.assertIn("Основание в ТОРГ-12 отгрузки не изменилось: поле «Основание» остаётся пустым",
                      self.page.locator(".alert-info").inner_text())
        invoice = Invoice.objects.exclude(pk=self.invoice.pk).get()
        self.assertEqual(Shipment.objects.get(pk=alone.pk).invoice, invoice)

        self.open_card()
        self.assertIn("не печатается", self.line())
        badge = self.page.locator("[data-torg12-basis] .badge")
        self.assertEqual(badge.inner_text(), "задано: не печатать")
        self.assertIn("даже если у отгрузки есть счёт", badge.get_attribute("title"))
        self.assertEqual(self.printed_basis_cell(), "")                 # печать — как до создания счёта

        modal = self.open_basis()
        self.assertTrue(modal.locator("#basis-mode-blank").is_checked())
        self.assertIn(f"Счёт № {invoice.number}", modal.locator("label[for=basis-mode-auto]").inner_text())
        self.assertIn("если его не было — «Не печатать»", modal.locator("#basis-text-help").inner_text())
        modal.locator("#basis-text").fill("Договор № 9")                 # ввод выбирает «Вручную»
        self.assertTrue(modal.locator("#basis-mode-manual").is_checked())
        self.submit("Сохранить")
        self.assertEqual(self.printed_basis_cell(), "Договор № 9")
        self.open_basis().locator("#basis-mode-blank").check()
        self.submit("Сохранить")
        self.assertIn("не печатается — поле останется пустым, даже если у отгрузки есть счёт", self.page.locator(".alert-success").inner_text())
        self.assertEqual(self.printed_basis_cell(), "")
        self.open_basis()
        self.submit("Вернуть автоматическое")
        self.assertIn(f"Счёт № {invoice.number}", self.line())
        self.assertEqual(self.printed_basis_cell(), f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}")
        self.assertEqual(self.js_errors, [])

    def test_unsaved_document_changes_are_announced(self):
        self.open_card()
        modal = self.open_basis()
        self.assertFalse(modal.locator("[data-basis-unsaved-doc]").is_visible())
        modal.get_by_role("button", name="Отмена").click()
        modal.wait_for(state="hidden")
        self.page.locator("textarea[name=comment]").fill("Новый комментарий")
        modal = self.open_basis()
        self.assertTrue(modal.locator("[data-basis-unsaved-doc]").is_visible())
        self.assertEqual(self.js_errors, [])
