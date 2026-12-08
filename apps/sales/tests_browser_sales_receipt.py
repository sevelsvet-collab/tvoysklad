"""Товарный чек из отгрузки — в настоящем браузере (Chromium, Playwright).

Карточка отгрузки → меню «Печать» → «Товарный чек — просмотр (HTML)» и «Товарный чек (PDF)».
Имя файла проверяется тем, что предлагает браузер при скачивании (Content-Disposition).
Просмотр и скачивание ничего не меняют: ни отгрузку, ни движения, ни платежи, ни номера.
Пропуски — только без Playwright, Chromium или CDN (tag browser).
"""
import datetime
import io
import time
from decimal import Decimal

from django.test import tag

from apps.catalog.models import Product
from apps.core.models import DocumentNumber
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.finance.models import Payment
from apps.inventory.models import StockMovement
from apps.purchases.models import Receipt

from .models import Invoice, Shipment, ShipmentLine

DAY = datetime.date(2026, 12, 3)
TITLE = "Товарный чек № 00009 от 03.12.2026"
FILE = f"{TITLE}.pdf"


@tag("browser")
class SalesReceiptBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.cable = Product.objects.create(name="Кабель", unit=self.unit, sale_price=Decimal("999.00"))
        self.delivery = Product.objects.create(name="Доставка по городу", unit=self.unit,
                                               item_type=Product.TYPE_SERVICE)
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.party,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=self.cable, quantity=10, price=100)
        receipt.post()
        self.receipt_movements = StockMovement.objects.count()
        self.downloads = []
        # обработчик — функция Python: Playwright помечает её, встроенный метод списка не подходит
        self.context.on("page", lambda page: page.on("download", lambda download: self.downloads.append(download)))

    def make_shipment(self, post=True):
        """Кабель 2 × 150 со скидкой 10 % (270,00) и доставка 500,00 — НДС 20 % «в том числе»."""
        shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                           number="00009", date=DAY)
        shipment.lines.create(product=self.cable, quantity=2, price=Decimal("150.00"),
                              discount=Decimal("10"), vat_rate="20")
        shipment.lines.create(product=self.delivery, quantity=1, price=Decimal("500.00"), vat_rate="20")
        if post:
            shipment.post()
        return shipment

    # ----- действия

    def snapshot(self):
        return {model.__name__: list(model.objects.order_by("pk").values())
                for model in (Shipment, ShipmentLine, Invoice, Payment, StockMovement, DocumentNumber)}

    def print_menu(self, item):
        self.page.get_by_role("button", name="Печать").click()
        return self.page.get_by_role("link", name=item, exact=True)

    def open_view(self):
        with self.context.expect_page() as info:
            self.print_menu("Товарный чек — просмотр (HTML)").click()
        view = info.value
        view.wait_for_load_state("load")
        return view

    def download_pdf(self):
        """«Товарный чек (PDF)» из меню: новая вкладка, браузер без просмотрщика PDF скачивает файл."""
        self.downloads.clear()
        self.print_menu("Товарный чек (PDF)").click()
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

    def test_view_and_download_from_shipment_print_menu(self):
        shipment = self.make_shipment()
        self.assertEqual(shipment.total, Decimal("770.00"))
        before = self.snapshot()
        self.open("shipment_edit", shipment.pk)

        # просмотр HTML: заголовок вкладки, название, строки и итог как в отгрузке
        view = self.open_view()
        self.assertEqual(view.title(), TITLE)
        self.assertEqual(view.locator(".title").inner_text().strip(), f"{TITLE} г.")
        rows = view.locator(".r-items tbody tr")
        self.assertEqual(rows.count(), 3)                                   # две строки и «Итого»
        cable = [cell.strip() for cell in rows.nth(0).locator("td").all_inner_texts()]
        self.assertEqual(cable[1], "Кабель")
        self.assertEqual(cable[3:5], ["2", "150,00"])
        self.assertEqual(cable[5].split(), ["30,00", "10", "%"])            # скидка: рубли и процент
        self.assertEqual(cable[6], "270,00")
        delivery = [cell.strip() for cell in rows.nth(1).locator("td").all_inner_texts()]
        self.assertEqual(delivery[:5], ["2", "Доставка по городу", "шт", "1", "500,00"])
        self.assertEqual(delivery[5:], ["", "500,00"])                         # без скидки — пустая ячейка
        total = " ".join(rows.nth(2).inner_text().split())
        self.assertEqual(total, "Итого: 30,00 770,00")
        end = " ".join(view.locator(".r-end").inner_text().split())
        self.assertIn("В том числе НДС: 128,33 руб.", end)
        self.assertIn("Всего наименований 2, на сумму 770,00 руб.", end)
        self.assertIn("Товар отпустил", end)
        self.assertNotIn("оплачен", end.lower())
        view.close()

        # PDF по ссылке меню: имя файла — из заголовка сервера
        name, data = self.download_pdf()
        self.assertEqual(name, FILE)
        self.assertTrue(data.startswith(b"%PDF"))
        try:
            text = self.pdf_text(data)
        except ImportError:
            self.skipTest("pypdf не установлен — текст PDF не проверен (имя и формат проверены)")
        self.assertIn("Товарный чек № 00009 от 03.12.2026", text)
        self.assertIn("770,00", text)
        self.assertIn("Доставка по городу", text)

        # печать ничего не провела, не создала и не изменила
        self.assertEqual(self.snapshot(), before)
        self.page.reload()
        self.assertEqual(self.page.locator(".badge.bg-success").inner_text().strip(), "Проведён")
        self.assertEqual(self.js_errors, [])

    def test_draft_is_printed_and_stays_draft(self):
        shipment = self.make_shipment(post=False)
        before = self.snapshot()
        self.assertEqual(len(before["StockMovement"]), self.receipt_movements)   # черновик движений не создал
        self.open("shipment_edit", shipment.pk)
        view = self.open_view()
        self.assertEqual(view.title(), TITLE)
        self.assertIn("Итого: 30,00 770,00", " ".join(view.locator(".r-items tr.r-total").inner_text().split()))
        view.close()
        name, data = self.download_pdf()
        self.assertEqual(name, FILE)
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(Shipment.objects.get(pk=shipment.pk).is_posted)
        self.assertEqual(self.js_errors, [])
