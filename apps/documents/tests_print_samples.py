"""Образцы PDF для приёмки пакета на проверочной версии: ТОРГ-12, товарный чек, УПД, акт, счёт на оплату.

Выполняется, только если задана переменная PRINT_SAMPLES_DIR — папка для PDF и отчёта; в обычных
прогонах тест пропускается. Данные создаются во временной тестовой базе (её создаёт и удаляет
Django); рабочие и проверочные документы не читаются и не меняются. PDF собирается тем же путём,
что при печати из карточки отгрузки: страница печати → render_pdf.

В отчёт report.txt (и report.json) пишутся фактический движок, версия WeasyPrint, шрифты PDF,
число листов и картинок по листам и результаты автоматических проверок. PDF_TEST_ENGINE=weasyprint
требует WeasyPrint: на другом движке тест падает. Автоматические проверки не заменяют осмотра —
каждый PDF нужно открыть и посмотреть глазами.

Размещение проверяется по координатам (pdf_testing), а не по фрагментам текста pypdf: WeasyPrint
отдаёт строку таблицы одним фрагментом, Chromium — по фрагменту на ячейку. Значение ячейки целое,
если оно — одна строка текста между линиями рамки; номер строки таблицы — единственная строка в
ячейке слева от наименования; картинка — на листе, где для неё выполнен Do; линия рамки не проходит
через знаки; картинка не закрывает строки текста.

PRINT_SAMPLES_FROM=<папка> — не собирать PDF, а заново разобрать уже собранные (например, на
проверочной версии): берутся файлы с теми же именами, HTML для сверки строится здесь. Движок в
этом режиме не проверяется — он записан в report.json той папки. Границы листов по числу строк в
этом режиме не ищутся: разбираются только сохранённые там PDF.
"""
import html as html_lib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
from collections import Counter
from decimal import Decimal
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from apps.catalog.models import Product
from apps.core.constants import line_total
from apps.core.models import Organization
from apps.sales.models import Invoice

from . import pdf_testing
from . import views as print_views
from .tests_sales_receipt import DAY, ReceiptWorld, money, plain
from .tests_torg12_pages import ENGINE_ENV, SIGNATURES, PdfReader, _png, _squeeze
from .tests_upd_pages import END_LABELS as UPD_END_LABELS

SAMPLES_ENV = "PRINT_SAMPLES_DIR"
FROM_ENV = "PRINT_SAMPLES_FROM"
MONEY = re.compile(r"-?\d{1,3}(?: \d{3})*,\d{2,8}")     # у цены ТОРГ-12 бывает до 8 знаков после запятой
FORMS = {
    # форма: (адрес печати, подписи и итоги — все на последнем листе)
    "torg12": ("print_shipment_torg12", SIGNATURES),
    "receipt": ("print_shipment_sales_receipt", ("Всего наименований", "Товар отпустил", "М.П.")),
    "upd": ("print_shipment_upd", UPD_END_LABELS),
    "upd2": ("print_shipment_upd", UPD_END_LABELS),        # все строки «Без НДС»: передаточный документ, статус 2
    "act": ("print_shipment_act", ("Всего оказано услуг на сумму", "должность", "расшифровка")),
    "invoice": ("print_invoice_payment", ("Всего наименований", "Руководитель", "Бухгалтер", "расшифровка")),
}
# надписи, которые должны остаться в одной строке своей ячейки
WHOLE = {"upd": ("[10]", "[18]", "Счёт-фактура №"), "upd2": ("[10]", "[18]", "Документ №")}
LONG = ("Светильник светодиодный промышленный подвесной IP65 {n} Вт, 4000 К, корпус алюминиевый, "
        "рассеиватель поликарбонатный матовый, кронштейн поворотный, кабельный ввод M20, комплект крепежа")
BASIS_300 = ("Договор поставки № 12/П-2026 от 01.11.2026, спецификация № 4 к договору, дополнительное "
             "соглашение № 2 от 20.11.2026 об изменении сроков отгрузки, письмо покупателя № 118 от "
             "25.11.2026 о замене грузополучателя, доверенность № 77 от 02.12.2026 на получение товара "
             "представителем покупателя")[:300]
BASIS_5 = "\n".join(f"Основание, строка {n}: договор поставки № 12/П-2026 от 01.11.2026, спецификация № {n}"
                    for n in range(1, 6))


def _html_cells(html):
    """Тексты между тегами страницы печати (без стилей и заголовка окна): ячейки и надписи формы."""
    html = re.sub(r"<(style|title|script)[^>]*>.*?</\1>", " ", html, flags=re.S)
    return [cell for cell in (plain(html_lib.unescape(part)) for part in re.split(r"<[^>]+>", html)) if cell]


def _torg12_problem(sheets, line):
    """Что не так с денежными графами строки ТОРГ-12, пустая строка — всё в порядке: суммы — как в отгрузке, каждое
    значение целиком в своей ячейке, количество × цена с округлением до копеек даёт графу 12."""
    cells = pdf_testing.numbered_cells(sheets, line.product.name, 15)
    if cells is None:
        return "ячейка наименования или номера граф на её листе не найдены"
    without_vat = line.total - line.vat_total
    price = cells[11].text if cells[11] else ""
    for graph, value in ((11, price), (12, plain(money(without_vat))), (14, plain(money(line.vat_total))),
                         (15, plain(money(line.total)))):
        problem = pdf_testing.whole_in_cell(sheets, cells[graph], value)
        if problem:
            return f"графа {graph}: {problem}"
    if not MONEY.fullmatch(price):
        return f"графа 11: «{price}» — не цена"
    if line_total(line.quantity, Decimal(price.replace(" ", "").replace(",", "."))) != without_vat:
        return f"{line.quantity} × {price} не даёт сумму графы 12 — {money(without_vat)}"
    return ""


class PrintSamples(ReceiptWorld):
    def setUp(self):
        if not os.environ.get(SAMPLES_ENV):
            self.skipTest(f"образцы PDF пишутся только с {SAMPLES_ENV}=<папка>")
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        super().setUp()
        self.out = pathlib.Path(os.environ[SAMPLES_ENV])
        self.out.mkdir(parents=True, exist_ok=True)
        self.source, self.source_engines = None, {}
        if os.environ.get(FROM_ENV):
            self.source = pathlib.Path(os.environ[FROM_ENV])
            self.assertNotEqual(self.source.resolve(), self.out.resolve(), f"{FROM_ENV} и {SAMPLES_ENV} — разные папки")
            report = self.source / "report.json"
            if report.exists():
                samples = json.loads(report.read_text(encoding="utf-8")).get("samples", {})
                self.source_engines = {name: info.get("engine", "?") for name, info in samples.items()}
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        bank = dict(bank_name="ПАО Сбербанк", bik="044525225", bank_account="40702810400000000001",
                    corr_account="30101810400000000225")
        Organization.objects.filter(pk=self.org.pk).update(**bank)
        self.org.refresh_from_db()
        # те же реквизиты без картинок — для образцов «без подписи и печати»
        self.plain_org = Organization.objects.create(
            name=self.org.name, full_name=self.org.full_name, inn=self.org.inn, kpp=self.org.kpp,
            legal_address=self.org.legal_address, director_name=self.org.director_name,
            accountant_name=self.org.accountant_name, **bank)
        self.org.signature.save("signature.png", _png(300, 120, lambda d: d.line(
            [(10, 100), (80, 20), (150, 90), (220, 15), (290, 80)], fill=(20, 40, 160, 255), width=6)), save=False)
        self.org.stamp.save("stamp.png", _png(300, 300, lambda d: d.ellipse(
            [5, 5, 295, 295], outline=(30, 60, 200, 255), width=8)), save=False)
        self.org.save()
        self.long_org = Organization.objects.create(
            name='ООО "ТПК СЗЭА"', inn="7812345670", kpp="781201001", director_name=(
                "Константинопольский-Преображенский Александр Владимирович"),
            full_name=('Общество с ограниченной ответственностью "Торгово-производственная компания '
                       'Северо-Западный электротехнический альянс и партнёры по оптовой и розничной торговле"'),
            legal_address=("190000, г. Санкт-Петербург, наб. реки Мойки, д. 58, лит. А, пом. 17-Н, комн. 4, "
                           "бизнес-центр «Северная столица»"),
            accountant_name="Петрова-Водкина Анастасия Сергеевна", **bank)
        self.long_org.director_position = ("Исполняющий обязанности заместителя генерального директора по эксплуатации "
                                           "и ремонту оборудования")
        self.long_org.signature.save("signature.png", _png(300, 120, lambda d: d.line(
            [(10, 100), (290, 20)], fill=(20, 40, 160, 255), width=6)), save=False)
        self.long_org.stamp.save("stamp.png", _png(300, 300, lambda d: d.ellipse(
            [5, 5, 295, 295], outline=(30, 60, 200, 255), width=8)), save=False)
        self.long_org.save()
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                              number="00057", date=DAY)
        self.product_no = 0

    def products(self, count, name="Кабель ВВГнг-LS 3×{n} мм²"):
        made = []
        for n in range(1, count + 1):
            self.product_no += 1
            made.append(Product.objects.create(name=name.format(n=n), unit=self.pcs,
                                               article=f"S{self.product_no:04d}"))
        return made

    def lines(self, count, price="1234.50", name="Кабель ВВГнг-LS 3×{n} мм²"):
        return [(product, str(n), price, "0", "20") for n, product in enumerate(self.products(count, name), 1)]

    def make(self, lines, org=None, basis=None, invoice=True, customer=None):
        shipment = self.shipment(lines, organization=org or self.org, customer=customer,
                                 invoice=self.invoice if invoice else None)
        if basis is not None:
            shipment.torg12_basis = basis
            shipment.save(update_fields=["torg12_basis"])
        return shipment

    def cases(self):
        """(файл, форма, что проверить глазами, ожидаемое число листов или None, отгрузка)."""
        long_customer = self.customer.__class__.objects.create(
            name='АО "ОТК"', inn="6601234567", kpp="660101001", partner_type=self.customer.TYPE_CUSTOMER,
            full_name=('Акционерное общество "Объединённая торговая компания по снабжению промышленных '
                       'предприятий Уральского и Сибирского федеральных округов"'),
            legal_address="620000, Свердловская обл., г. Екатеринбург, ул. Малышева, д. 51, оф. 1204, вход со двора")
        yield ("01_torg12_1_line_signature_stamp", "torg12",
               "1 позиция, обычные реквизиты, основание — счёт, подпись и печать: 1 лист", 1, self.make(self.lines(1)))
        yield ("02_torg12_1_line_no_images", "torg12", "1 позиция без картинок: 1 лист", 1,
               self.make(self.lines(1), org=self.plain_org))
        yield ("03_torg12_basis_300_chars", "torg12", "ручное основание 300 знаков, подпись и печать", None,
               self.make(self.lines(1), basis=BASIS_300))
        yield ("04_torg12_basis_5_lines", "torg12", "ручное основание 5 строк, подпись и печать", None,
               self.make(self.lines(1), basis=BASIS_5))
        yield ("05_torg12_discounts_and_rounding", "torg12",
               "скидки, ставки 20 %, 10 %, 0 % и «Без НДС», дробные количества; графа 10 × графа 11 = графа 12: 1 лист", 1,
               self.make([(p, *values) for p, values in zip(self.products(6, "Позиция {n}"), (
                   ("3", "99.99", "33.333", "20"), ("7", "145.50", "10", "none"), ("40", "55", "0", "0"),
                   ("12.345", "96.40", "33.333", "10"), ("9999", "12.34", "7", "10"), ("7", "1428571.42", "0", "20")))]))
        for count in (45, 80):
            yield (f"06_torg12_{count}_lines", "torg12", f"многостраничная, {count} строк", None,
                   self.make(self.lines(count)))
        yield ("07_torg12_long_requisites", "torg12",
               "длинные наименования (~190 знаков), организация, покупатель, ФИО, основание 300 знаков", None,
               self.make([(p, str(n), "15400", "0", "20") for n, p in
                          enumerate(self.products(3, LONG), 1)], org=self.long_org, basis=BASIS_300,
                         customer=long_customer, invoice=False))
        yield ("11_receipt_short_signature_stamp", "receipt", "товары и услуга, скидки, подпись и печать: 1 лист", 1,
               self.mixed())
        yield ("12_receipt_short_no_images", "receipt", "то же без картинок: 1 лист", 1,
               self.mixed(organization=self.plain_org))
        for count in (60, 120):
            yield (f"13_receipt_{count}_lines", "receipt", f"{count} строк, трёхзначные номера", None,
                   self.make(self.lines(count)))
        yield ("14_receipt_long_names", "receipt", "40 многострочных наименований", None,
               self.make(self.lines(40, name="Изделие {n:03d} кабель силовой с медными жилами в оболочке из ПВХ "
                                             "пониженной горючести, ГОСТ 31996-2012, сечение по спецификации")))
        yield ("21_upd_short_signature_stamp", "upd", "товары и услуга, «Без НДС», подпись и печать: 1 лист", 1,
               self.mixed())
        yield ("22_upd_short_no_images", "upd", "то же без картинок: 1 лист", 1,
               self.mixed(organization=self.plain_org))
        for count in (105, 120):
            yield (f"23_upd_{count:03d}_lines", "upd", f"{count} строк", None,
                   self.make(self.lines(count, price="100")))
        yield ("24_upd_long_requisites", "upd", "5 длинных наименований, длинные реквизиты и ФИО", None,
               self.make([(p, str(n), "15400", "0", "20") for n, p in enumerate(self.products(5, LONG), 1)],
                         org=self.long_org, customer=long_customer, invoice=False))
        yield ("25_upd_total_1234567_89", "upd",
               "итог 1 234 567,89 и цена 411 522,63 — известное ограничение: со шрифтом шире Arial "
               "итог от 1 000 000,00 и цена от 100 000,00 переносятся", None,
               self.make([(self.products(1)[0], "3", "411522.63", "0", "20")]))
        yield ("31_upd2_short_signature_stamp", "upd2", "статус 2: без НДС, скидки, цена с тремя знаками, подпись и печать: 1 лист", 1,
               self.make(self.free(("2", "600", "5"), ("3", "99999.99", "33.333"), ("0.333", "99.99", "7.5")), invoice=True))
        yield ("32_upd2_long_requisites", "upd2", "статус 2: длинные реквизиты, должность и ФИО", None,
               self.make(self.free(*[("1", "15400", "0")] * 5, name=LONG), org=self.long_org, customer=long_customer, invoice=False))
        yield ("33_upd2_060_lines", "upd2", "статус 2: 60 строк", None, self.make(self.free(*[("1", "100", "0")] * 60)))
        yield ("41_act_discounts_signature_stamp", "act", "скидки 5 %, 7,5 % и 33,333 %, подпись и печать: 1 лист", 1,
               self.make(self.free(("1", "600", "5"), ("3", "333.33", "7.5"), ("1.5", "250", "33.333"), ("1", "700", "0"),
                                   service=True)))
        yield ("42_act_no_discount_no_images", "act", "без скидки — без колонки скидки, без картинок: 1 лист", 1,
               self.make(self.free(("1", "600", "0"), ("2", "250", "0"), service=True), org=self.plain_org))
        yield ("43_act_long_requisites", "act", "длинные реквизиты, должность и ФИО", None,
               self.make(self.free(*[("1", "15400", "10")] * 4, name=LONG, service=True), org=self.long_org,
                         customer=long_customer))
        yield ("44_act_055_lines", "act", "55 строк со скидкой", None,
               self.make(self.free(*[("1", "1234.50", "7.5")] * 55, service=True)))
        yield ("51_invoice_discounts", "invoice", "скидки, «Сумма без скидки», подпись и печать: 1 лист", 1,
               self.bill(self.free(("1", "600", "5"), ("3", "333.33", "7.5"), ("1.5", "250", "33.333"), ("1", "700", "0"))))
        yield ("52_invoice_no_discount", "invoice", "без скидки — без колонки скидки: 1 лист", 1,
               self.bill(self.free(("1", "600", "0"), ("2", "250", "0"))))
        yield ("53_invoice_070_lines", "invoice", "70 строк со скидкой", None,
               self.bill(self.free(*[("1", "1234.50", "7.5")] * 70)))

    def free(self, *rows, name="Изделие {n} вымышленное", service=False):
        """Строки «Без НДС»: (количество, цена, скидка)."""
        products = self.products(len(rows), name)
        if service:
            for product in products:
                product.item_type = Product.TYPE_SERVICE
                product.save(update_fields=["item_type"])
        return [(product, *row, "none") for product, row in zip(products, rows)]

    def bill(self, lines):
        # номер выдаёт программа: счетов несколько, а занятый номер она второй раз не примет
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer, date=DAY)
        for product, quantity, price, discount, vat in lines:
            invoice.lines.create(product=product, quantity=Decimal(quantity), price=Decimal(price),
                                 discount=Decimal(discount), vat_rate=vat)
        return invoice

    def render(self, form, shipment, name):
        """PDF тем же путём, что при печати из карточки, и HTML той же формы — для сверки ячеек.
        С PRINT_SAMPLES_FROM PDF берётся из той папки (None — такого файла там нет)."""
        url = reverse(FORMS[form][0], args=[shipment.pk])
        html = self.client.get(url, {"fmt": "html"})
        self.assertEqual(html.status_code, 200)
        if self.source is not None:
            path = self.source / f"{name}.pdf"
            if not path.exists():
                return None
            engine = self.source_engines.get(name, "?")
            return path.read_bytes(), engine, html.content.decode("utf-8")
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engines[0], required, f"PDF собран движком {engines[0]}, а {ENGINE_ENV} требует {required}")
        return response.content, engines[0], html.content.decode("utf-8")

    def inspect(self, form, shipment, pdf, html, expected_pages):
        reader = PdfReader(io.BytesIO(pdf))
        pages = [_squeeze(page.extract_text()) for page in reader.pages]
        text = "".join(pages)
        sheets = pdf_testing.layout(reader)
        line_texts = pdf_testing.line_texts(sheets)
        images = pdf_testing.images_per_page(sheets)
        fonts = sorted(set().union(*(sheet.fonts for sheet in sheets)))
        remarks, notes = [], []
        if expected_pages and len(pages) != expected_pages:
            remarks.append(f"листов {len(pages)}, ожидалось {expected_pages}")
        lines = list(shipment.lines.select_related("product"))
        for line in lines:
            found = text.count(_squeeze(line.product.name))
            if found != 1:
                remarks.append(f"строка «{line.product.name[:40]}» найдена {found} раз")
        for label in FORMS[form][1]:
            if _squeeze(label) not in pages[-1] or any(_squeeze(label) in page for page in pages[:-1]):
                remarks.append(f"«{label}» не только на последнем листе — блок итогов и подписей разорван")
        total = plain(money(shipment.total))
        # реквизиты и суммы: всё, что есть в HTML этой формы, должно быть и в тексте PDF
        cells = _html_cells(html)
        page_text = _squeeze(" ".join(cells))
        org, customer = shipment.organization, shipment.customer
        requisites = [org.full_name or org.name, org.inn, org.kpp, org.legal_address, org.director_name,
                      org.accountant_name, org.bank_account, org.bik, customer.full_name or customer.name,
                      customer.inn, customer.kpp, customer.legal_address, shipment.number, "03.12.2026", total]
        if form == "torg12":
            requisites.append(shipment.torg12_basis_print)
        checked = 0
        for value in filter(None, requisites):
            if _squeeze(value) in page_text:
                checked += 1
                if _squeeze(value) not in text:
                    remarks.append(f"нет «{value[:60]}»")
        sums = [cell for cell in cells if MONEY.fullmatch(cell)]
        for value in sorted(set(sums)):
            if text.count(_squeeze(value)) < sums.count(value):
                remarks.append(f"сумма {value}: в PDF {text.count(_squeeze(value))} раз из {sums.count(value)}")
        missing = Counter(page_text) - Counter(text)
        if missing:
            remarks.append(f"знаков HTML нет в тексте PDF: {dict(missing)}")
        # картинки — по вызовам Do на листе (ресурсы WeasyPrint общие для всех листов)
        expected_images = int(bool(shipment.organization.signature)) + int(bool(shipment.organization.stamp))
        if images != [0] * (len(pages) - 1) + [expected_images]:
            remarks.append(f"картинки по листам {images}, ожидалось {expected_images} на последнем")
        covered = [(sheet.number, line.text) for sheet in sheets for box in sheet.images
                   for line in sheet.under(box, margin=0.5)]
        for number, line_text in covered:
            remarks.append(f"лист {number}: картинка закрывает «{line_text[:50]}»")
        # линия рамки через знак — текст вылез из ячейки или рамка легла на строку
        crossings = [(sheet.number, glyph) for sheet in sheets for glyph, _ in sheet.crossings()]
        for number in sorted({number for number, _ in crossings}):
            sample = "".join(glyph.text for n, glyph in crossings if n == number)[:30]
            remarks.append(f"лист {number}: линия рамки проходит через {sum(n == number for n, _ in crossings)} "
                           f"знаков («{sample}»)")
        # номер строки таблицы — единственная строка в ячейке слева от наименования, номера — 1…N.
        # Порядок строк — как в карточке отгрузки: форма строк показывает их по pk
        ordered = sorted(lines, key=lambda line: line.pk)
        found = pdf_testing.row_numbers(sheets, [line.product.name for line in ordered])
        broken = [(line, cells_left) for line, cells_left in zip(ordered, found)
                  if pdf_testing.whole_number(cells_left) is None]
        for line, cells_left in broken[:5]:
            remarks.append(f"номер строки «{line.product.name[:30]}»: " + (
                "ячейка наименования не найдена или не одна" if cells_left is None
                else f"слева от наименования {cells_left or 'пусто'} — номер перенесён или потерян"))
        if len(broken) > 5:
            remarks.append(f"номера строк: ещё {len(broken) - 5} с тем же замечанием")
        printed = [pdf_testing.whole_number(cells_left) for cells_left in found]
        if not broken and sorted(printed) != list(range(1, len(lines) + 1)):
            counts = Counter(printed)
            absent = sorted(set(range(1, len(lines) + 1)) - set(printed))
            remarks.append(f"номера строк не 1…{len(lines)}: нет {absent}, "
                           f"повторены {sorted(n for n, times in counts.items() if times > 1)}")
        elif not broken and printed != list(range(1, len(lines) + 1)):
            moved = [(n, number, line) for n, (number, line) in enumerate(zip(printed, ordered), 1) if number != n]
            n, number, line = moved[0]
            remarks.append(f"порядок строк не как в карточке: «{line.product.name[:30]}» напечатана под № {number}, "
                           f"в карточке — № {n}; не на своём месте строк: {len(moved)}")
        wrong = broken if broken else [n for n, number in enumerate(printed, 1) if number != n]
        # значение целой ячейки HTML в PDF — одна строка текста между линиями рамки; перенесённое — две,
        # вылезшее за рамку — разрезано ею. Известные ограничения крупных сумм (в этом пакете не исправляются) —
        # в примечания, не в замечания. Со шрифтом шире Arial переносятся: в УПД итог «Всего к оплате»
        # от 1 000 000,00 и цена от 1 000 000,00 (до колонки цены 54pt — от 100 000,00: на сервере с DejaVu Sans
        # «115 500,0» и «0»); в товарном чеке итог от 1 000 000,00 (найдено при подготовке выпуска)
        known, known_about = set(), {"upd": "известное ограничение крупных сумм УПД",
                                     "receipt": "ограничение крупных сумм товарного чека"}.get(form)
        if form == "upd":
            known = {plain(money(line.price)) for line in lines if line.price >= 1000000}
        if form in ("upd", "receipt") and shipment.total >= 1000000:
            known.add(total)
        whole_cells, sums_whole = {}, 0
        keys = (total, "03.12.2026") + WHOLE.get(form, ())
        for value in dict.fromkeys(keys + tuple(sorted(set(sums)))):
            expected, whole = cells.count(value), line_texts.count(value)
            if value in keys:
                whole_cells[value] = f"{whole} из {expected}"
            if value in sums:
                sums_whole += min(whole, expected)
            if whole < expected:
                remark = f"«{value}» одной строкой {whole} раз из {expected} — перенесено или разрезано рамкой"
                if value in known:
                    notes.append(f"{remark}; {known_about}")
                else:
                    remarks.append(remark)
        whole_cells["сумм целиком"] = f"{sums_whole} из {len(sums)}"
        if form == "upd":
            # цена за единицу — одной строкой целиком внутри своей ячейки, по координатам (как в tests_upd_pages)
            price_cells = pdf_testing.column_cells(sheets, "Цена за ед.", [line.product.name for line in lines])
            bad = [(line, problem) for line, cell in zip(lines, price_cells)
                   if (problem := pdf_testing.whole_in_cell(sheets, cell, plain(money(line.price))))]
            for line, problem in bad[:5]:
                remark = f"цена «{plain(money(line.price))}» строки «{line.product.name[:30]}»: {problem}"
                if plain(money(line.price)) in known:
                    notes.append(f"{remark}; {known_about}")
                else:
                    remarks.append(remark)
            if len(bad) > 5:
                remarks.append(f"цены за единицу: ещё {len(bad) - 5} с тем же замечанием")
            whole_cells["цен за единицу целиком в своей ячейке"] = f"{len(lines) - len(bad)} из {len(lines)}"
        if form == "torg12":
            bad = [(line, problem) for line in lines if (problem := _torg12_problem(sheets, line))]
            for line, problem in bad[:5]:
                remarks.append(f"строка «{line.product.name[:30]}»: {problem}")
            if len(bad) > 5:
                remarks.append(f"денежные графы: ещё {len(bad) - 5} строк с замечаниями")
            whole_cells["строк с верными графами 11–15"] = f"{len(lines) - len(bad)} из {len(lines)}"
        whole_cells["номеров строк целых и на месте"] = f"{len(lines) - len(wrong)} из {len(lines)}"
        rows = [sum(_squeeze(line.product.name) in page for line in lines) for page in pages]
        return {"pages": len(pages), "rows_per_page": rows, "images_per_page": images, "fonts": fonts,
                "requisites_checked": checked, "crossings": len(crossings), "covered": len(covered),
                "sums_checked": len(sums), "whole_cells": whole_cells, "remarks": remarks, "notes": notes}

    def test_write_samples(self):
        report, engines, sweeps, absent = {}, set(), [], []
        for name, form, about, expected_pages, shipment in self.cases():
            rendered = self.render(form, shipment, name)
            if rendered is None:
                absent.append(name)
                continue
            pdf, engine, html = rendered
            engines.add(engine)
            if self.source is None:
                (self.out / f"{name}.pdf").write_bytes(pdf)
            report[name] = {"form": form, "check": about, "engine": engine,
                            **self.inspect(form, shipment, pdf, html, expected_pages)}
        # границы листов на этом движке: 1…N строк подряд; PDF по обе стороны каждой границы — в папку
        for prefix, form, top, price in (("08_torg12", "torg12", 30, "1234.50"),
                                         ("15_receipt", "receipt", 40, "1234.50"), ("26_upd", "upd", 30, "100")):
            layouts, previous = [], None
            for count in range(1, top + 1):
                # отгрузки создаются при любом режиме — артикулы и номера те же, что в собранных PDF
                shipment = self.make(self.lines(count, price=price))
                if self.source is not None:
                    for name in (f"{prefix}_boundary_{count:02d}_lines", f"{prefix}_sweep_{count:02d}_lines"):
                        rendered = self.render(form, shipment, name)
                        if rendered is not None:
                            pdf, engine, html = rendered
                            engines.add(engine)
                            report[name] = {"form": form, "check": f"{count} строк", "engine": engine,
                                            **self.inspect(form, shipment, pdf, html, None)}
                    continue
                pdf, engine, html = self.render(form, shipment, None)
                engines.add(engine)
                info = self.inspect(form, shipment, pdf, html, None)
                layout = (info["pages"], info["rows_per_page"][-1] == 0)
                if previous and layout != previous[0]:
                    for n, data, inf in (previous[1:], (count, pdf, info)):
                        name = f"{prefix}_boundary_{n:02d}_lines"
                        (self.out / f"{name}.pdf").write_bytes(data)
                        report[name] = {"form": form, "check": f"граница листов: {n} строк", "engine": engine, **inf}
                elif info["remarks"] or info["notes"]:
                    name = f"{prefix}_sweep_{count:02d}_lines"
                    (self.out / f"{name}.pdf").write_bytes(pdf)
                    report[name] = {"form": form, "check": f"{count} строк", "engine": engine, **info}
                previous = (layout, count, pdf, info)
                layouts.append((count, layout))
            if self.source is not None:
                continue
            ranges = []
            for count, (pages, only_end) in layouts:
                if ranges and tuple(ranges[-1][2:]) == (pages, only_end):
                    ranges[-1][1] = count
                else:
                    ranges.append([count, count, pages, only_end])
            sweeps.append(f"{form}: " + "; ".join(
                f"{a}–{b} строк — листов {pages}" + (", на последнем только итоги и подписи" if only_end else "")
                for a, b, pages, only_end in ranges))
        try:
            import weasyprint
            weasy = weasyprint.__version__
        except Exception as error:  # noqa: BLE001 — сведения для отчёта, не условие теста
            weasy = f"не загружается: {type(error).__name__}"
        if self.source is not None:
            source_report = self.source / "report.json"
            if source_report.exists():
                sweeps = json.loads(source_report.read_text(encoding="utf-8")).get("sweeps", [])
            weasy = f"не проверялся здесь — PDF разобраны из {self.source}"
            sweeps = [f"{line} (из report.json разобранной папки)" for line in sweeps]
        head = [f"Движок PDF: {', '.join(sorted(engines))}", f"WeasyPrint: {weasy}",
                f"Шрифты PDF: {', '.join(sorted({f for r in report.values() for f in r['fonts']}))}",
                f"Python: {sys.version.split()[0]}", "", "Листы по числу строк (на этом движке):",
                *(f"    {line}" for line in sweeps), ""]
        body = []
        for name, r in report.items():
            body.append(f"{name}.pdf — {r['check']}")
            body.append(f"    листов {r['pages']}; строк по листам {r['rows_per_page']}; "
                        f"картинок по листам (Do) {r['images_per_page']}; движок {r['engine']}; "
                        f"реквизитов сверено {r['requisites_checked']}, сумм {r['sums_checked']}; "
                        f"рамка через знаки: {r['crossings']}; строк под картинками: {r['covered']}")
            body.append("    целых ячеек: " + "; ".join(f"«{k}» {v}" for k, v in r["whole_cells"].items()))
            for item in r["remarks"]:
                body.append(f"    ЗАМЕЧАНИЕ: {item}")
            for item in r["notes"]:
                body.append(f"    примечание: {item}")
        remarks = [f"{name}: {item}" for name, r in report.items() for item in r["remarks"]]
        notes = sum(len(r["notes"]) for r in report.values())
        if absent:
            body += ["", f"Нет в разобранной папке: {', '.join(absent)}"]
        body += ["", f"Образцов: {len(report)}; замечаний: {len(remarks)}; примечаний об известных ограничениях: "
                     f"{notes}. Каждый PDF осмотреть глазами."]
        (self.out / "report.txt").write_text("\n".join(head + body) + "\n", encoding="utf-8")
        (self.out / "report.json").write_text(json.dumps({"engines": sorted(engines), "weasyprint": weasy,
                                                          "sweeps": sweeps, "absent": absent, "samples": report},
                                                         ensure_ascii=False, indent=1),
                                              encoding="utf-8")
        sys.stderr.write(f"\nОбразцы PDF: {len(report)} в {self.out}; движок {', '.join(sorted(engines))}; "
                         f"WeasyPrint {weasy}; замечаний {len(remarks)}\n")
        self.assertEqual(remarks, [], "замечания — в report.txt")
