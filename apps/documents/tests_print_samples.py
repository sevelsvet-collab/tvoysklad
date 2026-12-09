"""Образцы PDF для приёмки пакета на проверочной версии: ТОРГ-12, товарный чек, УПД.

Выполняется, только если задана переменная PRINT_SAMPLES_DIR — папка для PDF и отчёта; в обычных
прогонах тест пропускается. Данные создаются во временной тестовой базе (её создаёт и удаляет
Django); рабочие и проверочные документы не читаются и не меняются. PDF собирается тем же путём,
что при печати из карточки отгрузки: страница печати → render_pdf.

В отчёт report.txt (и report.json) пишутся фактический движок, версия WeasyPrint, шрифты PDF,
число листов и картинок по листам и результаты автоматических проверок. PDF_TEST_ENGINE=weasyprint
требует WeasyPrint: на другом движке тест падает. Автоматические проверки не заменяют осмотра —
каждый PDF нужно открыть и посмотреть глазами.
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
from unittest import mock

from django.test import override_settings
from django.urls import reverse

from apps.catalog.models import Product
from apps.core.models import Organization
from apps.sales.models import Invoice

from . import views as print_views
from .tests_sales_receipt import DAY, ReceiptWorld, money, plain
from .tests_torg12_pages import ENGINE_ENV, SIGNATURES, PdfReader, _png, _squeeze
from .tests_upd_pages import END_LABELS as UPD_END_LABELS

SAMPLES_ENV = "PRINT_SAMPLES_DIR"
MONEY = re.compile(r"-?\d{1,3}(?: \d{3})*,\d{2}")
FORMS = {
    # форма: (адрес печати, подписи и итоги — все на последнем листе)
    "torg12": ("print_shipment_torg12", SIGNATURES),
    "receipt": ("print_shipment_sales_receipt", ("Всего наименований", "Товар отпустил", "М.П.")),
    "upd": ("print_shipment_upd", UPD_END_LABELS),
}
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


def _placed(reader, page):
    """Сколько картинок выведено на листе (оператор Do с /Image) и какие шрифты выбраны (Tf).

    Считаются вызовы, а не ресурсы листа: ресурсы могут быть общими для всех листов документа.
    Вложенные Form XObject обходятся."""
    from pypdf.generic import ContentStream

    count, fonts = 0, set()

    def walk(content, resources, depth):
        nonlocal count
        resources = resources.get_object() if resources is not None else {}
        xobjects = resources.get("/XObject")
        xobjects = xobjects.get_object() if xobjects is not None else {}
        font_dict = resources.get("/Font")
        font_dict = font_dict.get_object() if font_dict is not None else {}
        for operands, operator in ContentStream(content, reader).operations:
            if operator == b"Tf" and operands and operands[0] in font_dict:
                base = str(font_dict[operands[0]].get_object().get("/BaseFont", "?"))
                fonts.add(base.lstrip("/").split("+")[-1])
            elif operator == b"Do" and operands and operands[0] in xobjects:
                xobject = xobjects[operands[0]].get_object()
                if xobject.get("/Subtype") == "/Image":
                    count += 1
                elif xobject.get("/Subtype") == "/Form" and depth < 10:
                    walk(xobject, xobject.get("/Resources", resources), depth + 1)

    contents = page.get_contents()
    if contents is not None:
        walk(contents, page.get("/Resources"), 0)
    return count, fonts


class PrintSamples(ReceiptWorld):
    def setUp(self):
        if not os.environ.get(SAMPLES_ENV):
            self.skipTest(f"образцы PDF пишутся только с {SAMPLES_ENV}=<папка>")
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        super().setUp()
        self.out = pathlib.Path(os.environ[SAMPLES_ENV])
        self.out.mkdir(parents=True, exist_ok=True)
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

    def render(self, form, shipment):
        """PDF тем же путём, что при печати из карточки, и HTML той же формы — для сверки ячеек."""
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        url = reverse(FORMS[form][0], args=[shipment.pk])
        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engines[0], required, f"PDF собран движком {engines[0]}, а {ENGINE_ENV} требует {required}")
        html = self.client.get(url, {"fmt": "html"})
        self.assertEqual(html.status_code, 200)
        return response.content, engines[0], html.content.decode("utf-8")

    def inspect(self, form, shipment, pdf, html, expected_pages):
        reader = PdfReader(io.BytesIO(pdf))
        pages = [_squeeze(page.extract_text()) for page in reader.pages]
        text = "".join(pages)
        fragments = []

        def visit(fragment, cm, tm, font, size):
            if fragment.strip():
                fragments.append(" ".join(fragment.split()))

        for page in reader.pages:
            page.extract_text(visitor_text=visit)
        placed = [_placed(reader, page) for page in reader.pages]
        images = [count for count, _ in placed]
        fonts = sorted(set().union(*(used for _, used in placed)))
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
        expected_images = int(bool(shipment.organization.signature)) + int(bool(shipment.organization.stamp))
        if images != [0] * (len(pages) - 1) + [expected_images]:
            remarks.append(f"картинки по листам {images}, ожидалось {expected_images} на последнем")
        # значение целой ячейки HTML в PDF — один фрагмент текста; перенесённое — два и больше
        # известные ограничения крупных сумм (в этом пакете не исправляются) — в примечания, не в замечания.
        # Со шрифтом шире Arial переносятся: в УПД итог «Всего к оплате» от 1 000 000,00 и цена от 100 000,00;
        # в товарном чеке итог от 1 000 000,00 (найдено при подготовке выпуска)
        known, known_about = set(), {"upd": "известное ограничение крупных сумм УПД",
                                     "receipt": "ограничение крупных сумм товарного чека"}.get(form)
        if form == "upd":
            known = {plain(money(line.price)) for line in lines if line.price >= 100000}
        if form in ("upd", "receipt") and shipment.total >= 1000000:
            known.add(total)
        whole_cells, sums_whole = {}, 0
        keys = (total, "03.12.2026") + (("[7]", "Счёт-фактура №") if form == "upd" else ())
        for value in dict.fromkeys(keys + tuple(sorted(set(sums)))):
            expected, whole = cells.count(value), fragments.count(value)
            if value in keys:
                whole_cells[value] = f"{whole} из {expected}"
            if value in sums:
                sums_whole += min(whole, expected)
            if whole < expected:
                remark = f"«{value}» целиком {whole} раз из {expected} — перенос в ячейке (по фрагментам текста PDF)"
                if value in known:
                    notes.append(f"{remark}; {known_about}")
                else:
                    remarks.append(remark)
        whole_cells["сумм целиком"] = f"{sums_whole} из {len(sums)}"
        rows = [sum(_squeeze(line.product.name) in page for line in lines) for page in pages]
        return {"pages": len(pages), "rows_per_page": rows, "images_per_page": images, "fonts": fonts,
                "requisites_checked": checked,
                "sums_checked": len(sums), "whole_cells": whole_cells, "remarks": remarks, "notes": notes}

    def test_write_samples(self):
        report, engines, sweeps = {}, set(), []
        for name, form, about, expected_pages, shipment in self.cases():
            pdf, engine, html = self.render(form, shipment)
            engines.add(engine)
            (self.out / f"{name}.pdf").write_bytes(pdf)
            report[name] = {"form": form, "check": about, "engine": engine,
                            **self.inspect(form, shipment, pdf, html, expected_pages)}
        # границы листов на этом движке: 1…N строк подряд; PDF по обе стороны каждой границы — в папку
        for prefix, form, top, price in (("08_torg12", "torg12", 30, "1234.50"),
                                         ("15_receipt", "receipt", 40, "1234.50"), ("26_upd", "upd", 30, "100")):
            layouts, previous = [], None
            for count in range(1, top + 1):
                shipment = self.make(self.lines(count, price=price))
                pdf, engine, html = self.render(form, shipment)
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
        head = [f"Движок PDF: {', '.join(sorted(engines))}", f"WeasyPrint: {weasy}",
                f"Шрифты PDF: {', '.join(sorted({f for r in report.values() for f in r['fonts']}))}",
                f"Python: {sys.version.split()[0]}", "", "Листы по числу строк (на этом движке):",
                *(f"    {line}" for line in sweeps), ""]
        body = []
        for name, r in report.items():
            body.append(f"{name}.pdf — {r['check']}")
            body.append(f"    листов {r['pages']}; строк по листам {r['rows_per_page']}; "
                        f"картинок по листам {r['images_per_page']}; движок {r['engine']}; "
                        f"реквизитов сверено {r['requisites_checked']}, сумм {r['sums_checked']}")
            body.append("    целых ячеек: " + "; ".join(f"«{k}» {v}" for k, v in r["whole_cells"].items()))
            for item in r["remarks"]:
                body.append(f"    ЗАМЕЧАНИЕ: {item}")
            for item in r["notes"]:
                body.append(f"    примечание: {item}")
        remarks = [f"{name}: {item}" for name, r in report.items() for item in r["remarks"]]
        notes = sum(len(r["notes"]) for r in report.values())
        body += ["", f"Образцов: {len(report)}; замечаний: {len(remarks)}; примечаний об известных ограничениях: "
                     f"{notes}. Каждый PDF осмотреть глазами."]
        (self.out / "report.txt").write_text("\n".join(head + body) + "\n", encoding="utf-8")
        (self.out / "report.json").write_text(json.dumps({"engines": sorted(engines), "weasyprint": weasy,
                                                          "sweeps": sweeps, "samples": report},
                                                         ensure_ascii=False, indent=1),
                                              encoding="utf-8")
        sys.stderr.write(f"\nОбразцы PDF: {len(report)} в {self.out}; движок {', '.join(sorted(engines))}; "
                         f"WeasyPrint {weasy}; замечаний {len(remarks)}\n")
        self.assertEqual(remarks, [], "замечания — в report.txt")
