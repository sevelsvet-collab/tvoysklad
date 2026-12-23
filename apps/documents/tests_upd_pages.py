"""УПД на листах настоящего PDF-движка: строки, итоги, подписи, картинки подписи и печати.

Проверяется готовый PDF, собранный во view через render_pdf. Движок — как в tests_torg12_pages:
PDF_TEST_ENGINE требует его явно, запасной xhtml2pdf без переменной пропускается. Chromium и
WeasyPrint — разные движки: результат одного не подтверждает другой.
"""
import io
import os
import re
import shutil
import sys
import tempfile
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from apps.catalog.models import Product

from . import pdf_testing
from . import views as print_views
from .tests_sales_receipt import ReceiptWorld, money, plain
from .tests_torg12_pages import ENGINE_ENV, REAL_ENGINES, PdfReader, _png, _squeeze

# итоги и подписи — один блок под таблицей
END_LABELS = ("Товар (груз) передал", "Товар (груз) получил", "Ответственный за правильность оформления",
              "должность", "подпись", "ФИО", "[10]", "[15]", "[13]", "[18]", "Дата отгрузки, передачи (сдачи)",
              "Дата получения (приёмки)")
BASE_FONT = "font-family: 'DejaVu', Arial, sans-serif;"
WIDE_FONT = "font-family: Verdana, 'DejaVu Sans', sans-serif;"
PRICE_HEADER = "Цена за ед."
# цены до 999 999,99 — целиком одной строкой в своей ячейке и с основным шрифтом, и со шрифтом шире Arial
PRICES = ("99.99", "115500", "411522.63", "999999.99")


def _signature(width=300, height=120):
    return _png(width, height, lambda d: d.line([(5, height - 10), (width - 5, 10)], fill="blue", width=6))


def _stamp(width=300, height=300):
    return _png(width, height, lambda d: d.ellipse([5, 5, width - 5, height - 5], outline="blue", width=8))


class UpdPagesTests(ReceiptWorld):
    """Данные — общие с товарным чеком (организация, покупатель, отгрузка № 00009 от 03.12.2026)."""

    engines_seen = set()
    # что печатается в УПД со статусом 1; у передаточного документа (статус 2) — свои значения, класс ниже
    VAT_LINE = "В том числе НДС"
    NUMBER_LABEL = "Счёт-фактура №"
    VAT_TOTALS = 1                      # сколько раз на листе итог НДС 38 500,00

    @classmethod
    def tearDownClass(cls):
        if cls.engines_seen:
            sys.stderr.write(f"\nУПД на листах: PDF собран движком {', '.join(sorted(cls.engines_seen))}\n")
        super().tearDownClass()

    def check_engine(self, engine):
        type(self).engines_seen.add(engine)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engine, required, f"PDF собран движком {engine}, а {ENGINE_ENV} требует {required}")
        elif engine not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engine}: его вёрстка не как на сервере")

    def render(self, shipment):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse("print_shipment_upd", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        pdf_testing.keep_pdf(self, response.content, f"{shipment.lines.count()}_lines")
        self.check_engine(engines[0])
        self.reader = PdfReader(io.BytesIO(response.content))
        return self.reader

    def pages(self, shipment):
        return [_squeeze(page.extract_text()) for page in self.render(shipment).pages]

    def with_images(self, signature=None, stamp=None):
        """Картинки подписи руководителя и печати организации; файлы — во временной папке теста."""
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        if signature:
            self.org.signature.save("s.png", signature, save=False)
        if stamp:
            self.org.stamp.save("p.png", stamp, save=False)
        self.org.save()

    def cell_texts(self, reader=None):
        """Строки текста всех листов по координатам знаков (pdf_testing): перенесённое значение ячейки —
        две строки, вылезшее за рамку — разрезано ею. Фрагменты pypdf для этого не годятся: WeasyPrint
        отдаёт строку таблицы одним фрагментом."""
        return pdf_testing.line_texts(pdf_testing.layout(reader or self.reader))

    def geometry(self, reader):
        """Рамки нарисованных картинок (Do) и базовые линии нужных строк на первом листе, в pt от низа листа."""
        sheet = pdf_testing.layout(reader)[0]
        images = [(box.x0, box.y0, box.x1, box.y1) for box in sheet.images]
        lines = {}
        for line in sheet.lines():
            for label in (self.VAT_LINE, "подпись", "Дата отгрузки"):
                if line.text.startswith(label):
                    lines.setdefault(label, line.y)
        self.assertEqual(set(lines), {self.VAT_LINE, "подпись", "Дата отгрузки"}, "на листе нет строк блока подписей")
        lines["НДС"] = lines.pop(self.VAT_LINE)
        return images, lines

    def assert_end_on_last_page(self, pages):
        for label in END_LABELS:
            self.assertIn(_squeeze(label), pages[-1], f"«{label}» не на последнем листе")
            for page in pages[:-1]:
                self.assertNotIn(_squeeze(label), page, f"«{label}» оторвано от подписей")
        # сумма прописью — над подписями, на том же листе
        self.assertEqual(len(re.findall(r"Всегокоплате:[А-ЯЁ]", pages[-1])), 1, "сумма прописью не на последнем листе")
        for page in pages[:-1]:
            self.assertNotRegex(page, r"Всегокоплате:[А-ЯЁ]", "сумма прописью оторвана от подписей")

    def test_short_with_signature_and_stamp_fits_one_page(self):
        """Короткий УПД с подписью и печатью — один лист; картинки не закрывают текст и не увеличивают строку."""
        shipment = self.mixed()
        plain = self.geometry(self.render(shipment))[1]
        self.with_images(_signature(), _stamp())
        pages = self.pages(shipment)
        self.assertEqual(len(pages), 1, "короткий УПД с подписью и печатью — на одном листе")
        # нарисованные картинки (Do), а не ресурсы листа: у WeasyPrint ресурсы общие для всех листов
        self.assertEqual(pdf_testing.images_per_page(pdf_testing.layout(self.reader)), [2],
                         "на листе — картинка подписи и картинка печати")
        self.assert_end_on_last_page(pages)
        images, lines = self.geometry(self.reader)
        # строка подписей той же высоты, что без картинок: от строки НДС до подписи «подпись»
        self.assertAlmostEqual(lines["НДС"] - lines["подпись"], plain["НДС"] - plain["подпись"], delta=0.5,
                               msg="картинка подписи увеличила строку подписей")

    def test_images_stay_in_their_places_and_keep_proportions(self):
        """Подпись — над своей линией, ниже суммы прописью, не шире 130pt и не выше 32pt; печать — под
        подписями, над датой отгрузки, не больше 90×90pt; пропорции сохраняются, маленькие не растягиваются."""
        cases = {
            "обычные": ((300, 120), (300, 300)),
            "широкие": ((600, 100), (400, 200)),
            "высокие": ((150, 225), (200, 400)),
            "маленькие": ((60, 24), (60, 60)),
            "большие": ((2000, 800), (1200, 1200)),
        }
        for name, (sig, stamp) in cases.items():
            with self.subTest(name):
                self.with_images(_signature(*sig), _stamp(*stamp))
                self.render(self.mixed())
                self.assertEqual(len(self.reader.pages), 1)
                images, lines = self.geometry(self.reader)
                self.assertEqual(len(images), 2)
                # печать — квадратнее и ниже подписи
                stamp_box, sig_box = sorted(images, key=lambda box: box[1])
                # допуск 1pt: края картинки округляются до пикселя (0,75pt)
                for box, (px_w, px_h), (max_w, max_h) in ((sig_box, sig, (130, 32)), (stamp_box, stamp, (90, 90))):
                    width, height = box[2] - box[0], box[3] - box[1]
                    self.assertLessEqual(width, max_w + 1, f"{name}: картинка шире {max_w}pt")
                    self.assertLessEqual(height, max_h + 1, f"{name}: картинка выше {max_h}pt")
                    self.assertLessEqual(height, px_h * 0.75 + 1, f"{name}: маленькая картинка растянута")
                    self.assertLessEqual(min(abs(height - width * px_h / px_w), abs(width - height * px_w / px_h)), 1,
                                         f"{name}: пропорции картинки искажены ({width:.1f}×{height:.1f}pt)")
                # по вертикали: строка НДС (с выносными элементами) — подпись — «подпись» — печать — дата отгрузки
                self.assertLess(sig_box[3], lines["НДС"] - 3, f"{name}: подпись закрывает сумму прописью")
                self.assertGreater(sig_box[1], lines["подпись"] + 6, f"{name}: подпись закрывает подпись к линии")
                self.assertLess(stamp_box[3], lines["подпись"] - 2, f"{name}: печать закрывает подписи")
                self.assertGreater(stamp_box[1], lines["Дата отгрузки"] + 6, f"{name}: печать закрывает дату отгрузки")
                for box in images:
                    self.assertGreaterEqual(box[0], 33, f"{name}: картинка за левым полем")

    def test_many_lines_break_between_rows(self):
        """Строки рвутся только между собой; шапка таблицы на каждом листе со строками; «Всего к оплате» —
        на листе с последней строкой; сумма прописью, подписи, печать и дата — целиком на последнем листе.

        Где таблица переходит на следующий лист, зависит от движка и шрифта; проверяются неизменные
        правила на длинах таблицы около границ первого листа: блок подписей перестаёт помещаться
        (11–15 строк), последняя строка — последняя на листе (24–30), и на 105 строках."""
        self.with_images(_signature(), _stamp())
        for count in (11, 12, 13, 14, 15, 22, 24, 25, 26, 27, 28, 29, 30, 105):
            with self.subTest(count=count):
                products = [Product.objects.create(name=f"Позиция {count}-{n:03d}", unit=self.pcs)
                            for n in range(1, count + 1)]
                pages = self.pages(self.shipment([(product, "1", "100", "0", "20") for product in products]))
                text = "".join(pages)
                for n in range(1, count + 1):
                    self.assertEqual(text.count(f"Позиция{count}-{n:03d}"), 1, f"строка {n} потеряна или повторена")
                with_rows = [number for number, page in enumerate(pages, 1) if f"Позиция{count}-" in page]
                self.assertEqual(with_rows, list(range(1, len(with_rows) + 1)))
                for number in with_rows:
                    self.assertIn(_squeeze("Наименование товара (работ, услуг)"), pages[number - 1],
                                  f"нет шапки таблицы на листе {number}")
                # лист без строк — только последний, с блоком подписей (не пустой лист)
                self.assertIn(len(pages) - len(with_rows), (0, 1))
                # строка «Всего к оплате» — одна, на листе с последней строкой таблицы
                totals = [number for number, page in enumerate(pages, 1) for _ in re.findall(r"Всегокоплате:\d", page)]
                self.assertEqual(totals, [with_rows[-1]], "«Всего к оплате» оторвано от последней строки")
                self.assertIn(f"Позиция{count}-{count:03d}", pages[with_rows[-1] - 1])
                self.assert_end_on_last_page(pages)
                # подпись не разорвана между листами, печать не осталась одна: обе картинки — на последнем листе.
                # Считаются вызовы Do на листе: ресурсы WeasyPrint общие, в них обе картинки на каждом листе
                self.assertEqual(pdf_testing.images_per_page(pdf_testing.layout(self.reader)),
                                 [0] * (len(pages) - 1) + [2],
                                 "картинки подписи и печати не на последнем листе или разорваны")

    def test_long_names_are_not_split_between_pages(self):
        """Многострочные наименования: строка таблицы целиком на одном листе, лист рвётся между строками."""
        tail = "кабель силовой с медными жилами в оболочке из ПВХ пониженной горючести, ГОСТ 31996-2012, " * 2
        names = [f"Изделие {n:03d} {tail}конец {n:03d}" for n in range(1, 41)]
        products = [Product.objects.create(name=name, unit=self.pcs) for name in names]
        pages = self.pages(self.shipment([(product, "1", "100", "0", "20") for product in products]))
        self.assertGreaterEqual(len(pages), 2)
        for n, name in enumerate(names, 1):
            whole = [number for number, page in enumerate(pages, 1) if _squeeze(name) in page]
            self.assertEqual(len(whole), 1, f"строка {n} разорвана между листами или потеряна")
        self.assert_end_on_last_page(pages)

    def test_header_and_signature_cells_are_not_wrapped(self):
        """«[10]», дата «от», «Счёт-фактура №» и «Налог.»/«ставка» — целиком; итоги — целыми числами;
        цена за единицу 115 500,00 — одной строкой в своей ячейке."""
        self.render(self.shipment([(self.cable, "1", "115500", "0", "20"), (self.glue, "1", "115500", "0", "20")]))
        self.assert_cells_whole(self.cell_texts())
        self.assert_prices_whole(self.reader, [(self.cable, Decimal("115500")), (self.glue, Decimal("115500"))])

    def render_with_font(self, shipment, font, label):
        """PDF УПД, где шрифт форм заменён на font: HTML формы, затем тот же render_pdf, что во view."""
        html = self.client.get(reverse("print_shipment_upd", args=[shipment.pk]), {"fmt": "html"}).content.decode()
        self.assertIn(BASE_FONT, html, "шрифт печатных форм изменился — обновите тест")
        pdf, engine = print_views.render_pdf(html.replace(BASE_FONT, font), base_url="http://testserver/")
        pdf_testing.keep_pdf(self, pdf, label)
        self.check_engine(engine)
        return PdfReader(io.BytesIO(pdf))

    def test_wide_font_keeps_cells_and_totals_whole(self):
        """То же со шрифтом шире Arial (Verdana, без неё — DejaVu Sans): итог 231 000,00 и НДС 38 500,00
        жирным 9pt — в одну строку, заголовок «Налог. ставка» — в две; цена за единицу 115 500,00 — одной
        строкой в своей ячейке. Без проверки цены тест проходил на сервере, где цена переносилась."""
        shipment = self.shipment([(self.cable, "1", "115500", "0", "20"), (self.glue, "1", "115500", "0", "20")])
        reader = self.render_with_font(shipment, WIDE_FONT, "wide_font")
        self.assert_cells_whole(self.cell_texts(reader))
        self.assert_prices_whole(reader, [(self.cable, Decimal("115500")), (self.glue, Decimal("115500"))])

    def test_unit_price_whole_in_its_cell(self):
        """Цена за единицу до 999 999,99 — целиком одной строкой внутри своей ячейки: с основным шрифтом и
        со шрифтом шире Arial (Verdana, без неё — DejaVu Sans). На сервере с DejaVu Sans при колонке 50pt
        цена 115 500,00 переносилась: «115 500,0» и «0»."""
        products = [Product.objects.create(name=f"Изделие для цены {n}", unit=self.pcs, article=f"PR-{n}")
                    for n in range(1, len(PRICES) + 1)]
        lines = [(product, Decimal(price)) for product, price in zip(products, PRICES)]
        shipment = self.shipment([(product, "1", str(price), "0", "20") for product, price in lines])
        for label, font in (("base_font", BASE_FONT), ("wide_font", WIDE_FONT)):
            with self.subTest(font=label):
                self.assert_prices_whole(self.render_with_font(shipment, font, label), lines)

    def assert_prices_whole(self, reader, lines):
        """Цена за единицу каждой строки — по координатам знаков и линий рамки, а не поиском текста: в ячейке
        колонки «Цена за ед.» ровно одна строка текста, это вся цена, каждый знак между линиями рамки ячейки
        (не вылез и не обрезан), линия рамки ни через один знак не проходит."""
        sheets = pdf_testing.layout(reader)
        cells = pdf_testing.column_cells(sheets, PRICE_HEADER, [product.name for product, _price in lines])
        problems = {}
        for (product, price), cell in zip(lines, cells):
            problem = pdf_testing.whole_in_cell(sheets, cell, plain(money(price)))
            if problem:
                problems[f"{product.name}: {plain(money(price))}"] = problem
        self.assertEqual(problems, {}, "цена за единицу перенесена, обрезана или вылезла из своей ячейки")

    def assert_cells_whole(self, cells):
        for cell in ("[10]", "[15]", "[13]", "[18]", "Налог.", "ставка", self.NUMBER_LABEL):
            self.assertIn(cell, cells, f"«{cell}» перенесено")
        self.assertGreaterEqual(cells.count("03.12.2026"), 2, "дата в шапке перенесена")
        self.assertEqual(cells.count("231 000,00"), 2, "итог «Всего к оплате» перенесён")
        self.assertEqual(cells.count("38 500,00"), self.VAT_TOTALS, "НДС «Всего к оплате» перенесён")

    def test_three_digit_row_numbers_are_not_wrapped(self):
        products = [Product.objects.create(name=f"Изделие {n:03d}", unit=self.pcs, article=f"A-{n:03d}")
                    for n in range(1, 106)]
        reader = self.render(self.shipment([(product, "1", "100", "0", "20") for product in products]))
        self.assertGreaterEqual(len(reader.pages), 2)
        text = "".join(_squeeze(page.extract_text()) for page in reader.pages)
        for n in range(1, 106):
            self.assertEqual(text.count(f"Изделие{n:03d}"), 1, f"строка {n} потеряна или повторена")
        # номер — одна строка текста в ячейке слева от наименования (по координатам, pdf_testing);
        # перенесённый «10 / 0» — две строки, потерянный — пустая ячейка
        found = pdf_testing.row_numbers(pdf_testing.layout(reader), [product.name for product in products])
        self.assertEqual([product.name for product, cells in zip(products, found)
                          if pdf_testing.whole_number(cells) is None], [], "номер строки перенесён или потерян")
        self.assertEqual(sorted(pdf_testing.whole_number(cells) for cells in found), list(range(1, 106)),
                         "номера строк — не 1…105")
        # цена каждой строки — в своей ячейке на своём листе (заголовок таблицы — на каждом листе)
        self.assert_prices_whole(reader, [(product, Decimal("100")) for product in products])


class UpdTransferPagesTests(UpdPagesTests):
    """Те же проверки вёрстки для передаточного документа: все строки «Без НДС» — УПД со статусом 2."""

    VAT_LINE = "Без НДС"
    NUMBER_LABEL = "Документ №"
    VAT_TOTALS = 0

    def shipment(self, lines, **kwargs):
        return super().shipment([(*line[:-1], "none") for line in lines], **kwargs)

    def test_price_after_discount_is_whole_in_its_cell(self):
        """Цена после скидки, в которой больше двух знаков после запятой, — целиком в своей ячейке."""
        products = [Product.objects.create(name=f"Изделие со скидкой {n}", unit=self.pcs, article=f"SK-{n}")
                    for n in range(1, 4)]
        shipment = self.shipment([(products[0], "3", "99999.99", "33.333", "none"),
                                  (products[1], "7", "145.50", "10", "none"),
                                  (products[2], "1", "600", "5", "none")])
        for label, font in (("base_font", BASE_FONT), ("wide_font", WIDE_FONT)):
            with self.subTest(font=label):
                sheets = pdf_testing.layout(self.render_with_font(shipment, font, label))
                cells = pdf_testing.column_cells(sheets, PRICE_HEADER, [product.name for product in products])
                for cell, price in zip(cells, ("66 666,993", "130,95", "570,00")):
                    self.assertEqual(pdf_testing.whole_in_cell(sheets, cell, price), "", price)
