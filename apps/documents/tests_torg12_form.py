"""ТОРГ-12 по утверждённому бланку: реквизиты, 15 граф, итоги, подписанты.

Значения проверяются по месту в готовом PDF: графа — колонка под своим номером (1…15), строка —
между линиями рамки у наименования. Одного наличия числа где-либо на листе мало: прежняя форма
печатала верное количество, но в графах упаковки и мест.

ReportedErrorsTests воспроизводит ошибки, найденные клиентом, и не зависит от новой разметки: на
прежнем шаблоне каждая из этих проверок падает по своей причине. Движок PDF — как в tests_torg12_pages.
"""
import html as html_lib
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

from apps.catalog.models import Product, Unit
from apps.core.models import Organization
from apps.partners.models import BankAccount, Counterparty
from apps.sales.models import Invoice

from . import pdf_testing
from . import views as print_views
from .tests_sales_receipt import DAY, ReceiptWorld, money, plain
from .tests_torg12_pages import ENGINE_ENV, REAL_ENGINES, PdfReader, _png
from .tests_upd_pages import BASE_FONT, WIDE_FONT
from .torg12 import count_words, director_position, quantity_totals

TOTAL = "Всего по накладной:"
BANK = dict(bank_name="АО «Пример-Банк»", bik="044000000", bank_account="40702810000000000001",
            corr_account="30101810000000000000")


class FormReader:
    """Чтение ТОРГ-12, напечатанной тем же путём, что из карточки: поля HTML и графы готового PDF."""

    engines_seen = set()

    @classmethod
    def tearDownClass(cls):
        if cls.engines_seen:
            sys.stderr.write(f"\n{cls.__name__}: PDF собран движком {', '.join(sorted(cls.engines_seen))}\n")
        super().tearDownClass()

    # ----- HTML

    def print_html(self, shipment):
        response = self.client.get(reverse("print_shipment_torg12", args=[shipment.pk]), {"fmt": "html"})
        self.assertEqual(response.status_code, 200)
        return response.content.decode("utf-8")

    def field(self, page, name):
        """Текст поля формы по имени класса ячейки (t12-…); неразрывный пробел — обычный."""
        found = re.findall(rf'<td[^>]*\bt12-{name}"[^>]*>(.*?)</td>', page, re.S)
        self.assertEqual(len(found), 1, f"поле t12-{name} в форме не одно")
        return plain(html_lib.unescape(re.sub(r"<[^>]+>", "", found[0])))

    # ----- PDF

    def sheets(self, shipment, wide=False):
        """Листы готового PDF, собранного тем же путём, что при печати; wide — со шрифтом шире Arial."""
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        engines, render_pdf = [], print_views.render_pdf

        def recording(page, base_url=None):
            if wide:
                self.assertIn(BASE_FONT, page)
                page = page.replace(BASE_FONT, WIDE_FONT)
            pdf, engine = render_pdf(page, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse("print_shipment_torg12", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        pdf_testing.keep_pdf(self, response.content, "wide" if wide else "")
        engine = engines[0]
        type(self).engines_seen.add(engine)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engine, required, f"PDF собран движком {engine}, а {ENGINE_ENV} требует {required}")
        elif engine not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engine}: его вёрстка не как на сервере")
        return pdf_testing.layout(PdfReader(io.BytesIO(response.content)))

    def under_header(self, sheets, header, name):
        """Текст ячейки под заголовком графы в строке name; "" — ячейка пустая."""
        cell = pdf_testing.column_cells(sheets, header, [name])[0]
        return cell.text if cell else ""

    def graphs(self, sheets, name):
        """{номер графы: текст} строки name (или итога) — по колонкам под номерами граф 1…15."""
        found = pdf_testing.numbered_cells(sheets, name, 15)
        self.assertIsNotNone(found, f"строка «{name}» или номера граф 1…15 на её листе не найдены")
        return {number: cell.text if cell else "" for number, cell in found.items()}

    def assert_clean(self, sheets):
        """Текст не вылезает за рамки, картинки его не закрывают."""
        crossed = ["".join(glyph.text for glyph, _rule in sheet.crossings()) for sheet in sheets]
        self.assertEqual(crossed, [""] * len(sheets), "линия рамки проходит через знаки")
        covered = [line.text for sheet in sheets for box in sheet.images for line in sheet.under(box, margin=0.5)]
        self.assertEqual(covered, [], "картинка подписи или печати закрывает текст")


class Torg12World(FormReader, ReceiptWorld):
    """Вымышленные организация с банком, покупатель с банком и ОКПО, счёт № 00057."""

    def setUp(self):
        super().setUp()
        self.metre = Unit.objects.create(name="м", okei_code="006")
        Organization.objects.filter(pk=self.org.pk).update(phone="+7 (495) 000-00-01", **BANK)
        self.org.refresh_from_db()
        Counterparty.objects.filter(pk=self.customer.pk).update(phone="+7 (812) 000-00-04", okpo="00987654")
        self.customer.refresh_from_db()
        BankAccount.objects.create(counterparty=self.customer, bank_name="ПАО «Образец-Банк»", bik="044000001",
                                   account="40702810000000000003", corr_account="30101810000000000001")
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                              number="00057", date=DAY)
        self.toy = Product.objects.create(name="Игрушка мягкая", unit=self.pcs, article="TOY-1", code="000038")

    def control(self, **kwargs):
        """Контрольный пример задания: одна позиция, 38 шт по 288 рублей, без НДС, упаковка не указана."""
        return self.shipment([(self.toy, "38", "288", "0", "none")], **kwargs)


class ReportedErrorsTests(Torg12World):
    """Ошибки прежней формы, найденные клиентом."""

    def setUp(self):
        super().setUp()
        self.doc = self.control(invoice=self.invoice)

    def test_inn_is_not_printed_as_a_code(self):
        texts = pdf_testing.line_texts(self.sheets(self.doc))
        self.assertNotIn(self.org.inn, texts, "ИНН организации стоит отдельной ячейкой — в поле ОКПО")

    def test_form_code_is_printed_once(self):
        texts = pdf_testing.line_texts(self.sheets(self.doc))
        self.assertEqual(texts.count("0330212"), 1)

    def test_quantity_is_not_repeated_as_packing(self):
        sheets = self.sheets(self.doc)
        self.assertEqual(self.under_header(sheets, "в одном месте", "Игрушка мягкая"), "", "количество товара — в графе 7")
        self.assertEqual(self.under_header(sheets, "мест, штук", "Игрушка мягкая"), "", "количество товара — в графе 8")

    def test_number_of_lines_is_not_printed_as_places(self):
        sheets = self.sheets(self.doc)
        self.assertEqual(self.under_header(sheets, "мест, штук", TOTAL), "", "число строк документа — в итоге мест")

    def test_total_quantity_is_printed(self):
        sheets = self.sheets(self.doc)
        totals = [self.under_header(sheets, header, TOTAL) for header in ("Количество (масса нетто)", "Масса нетто")]
        self.assertIn("38", totals, "нет итогового количества товара")

    def test_there_are_fifteen_graphs(self):
        texts = pdf_testing.line_texts(self.sheets(self.doc))
        start = texts.index("1")
        self.assertEqual(texts[start:start + 15], [str(n) for n in range(1, 16)])

    def test_sum_without_vat_has_its_own_graph(self):
        text = pdf_testing.squeeze(" ".join(pdf_testing.line_texts(self.sheets(self.doc))))
        self.assertTrue("Суммабезучёта" in text or "Суммабезучета" in text, "нет графы «Сумма без учёта НДС»")

    def test_all_four_parties_have_full_requisites(self):
        page = plain(re.sub(r"<[^>]+>", "", self.print_html(self.doc)))
        for party in (self.org, self.customer):
            with self.subTest(party.name):
                self.assertEqual(page.count(f"ИНН {party.inn}"), 2)
                self.assertEqual(page.count(party.legal_address), 2)
                self.assertEqual(page.count(party.phone), 2)
        for account in ("40702810000000000001", "40702810000000000003"):
            self.assertEqual(page.count(account), 2)

    def test_missing_parts_of_the_form_are_present(self):
        text = pdf_testing.squeeze(" ".join(pdf_testing.line_texts(self.sheets(self.doc))))
        for label in ("структурное подразделение", "Вид деятельности по ОКДП", "Транспортная", "Вид операции",
                      "Масса груза (нетто)", "Масса груза (брутто)", "Приложение (паспорта, сертификаты",
                      "По доверенности №", "выданной", "Отпуск груза"):
            with self.subTest(label):
                self.assertIn(pdf_testing.squeeze(label), text)


class GraphTests(Torg12World):
    def check_line(self, row, line, price):
        """Графы строки — данные строки отгрузки; упаковка, места и масса не выдуманы. Цена — без НДС и после
        скидки (правило — в tests_torg12_price)."""
        without_vat = line.total - line.vat_total
        self.assertEqual([row[n] for n in (6, 7, 8, 9)], [""] * 4)
        self.assertEqual(row[3], line.product.code)
        self.assertEqual((row[4], row[5]), (line.product.unit.name, line.product.unit.okei_code))
        self.assertEqual(row[11], price)
        self.assertEqual(row[12], plain(money(without_vat)))
        self.assertEqual(row[13], line.get_vat_rate_display())
        self.assertEqual(row[14], plain(money(line.vat_total)))
        self.assertEqual(row[15], plain(money(line.total)))

    def test_control_example(self):
        """38 шт по 288 рублей без НДС — все графы и итоги задания."""
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(self.control(invoice=self.invoice), wide=wide)
                self.assertEqual(len(sheets), 1)
                self.assertEqual(self.graphs(sheets, "Игрушка мягкая"), {
                    1: "1", 2: "Игрушка мягкая (арт. TOY-1)", 3: "000038", 4: "шт", 5: "796", 6: "", 7: "", 8: "", 9: "",
                    10: "38", 11: "288,00", 12: "10 944,00", 13: "Без НДС", 14: "0,00", 15: "10 944,00"})
                total = self.graphs(sheets, TOTAL)
                self.assertEqual({n: total[n] for n in range(8, 16)}, {
                    8: "", 9: "", 10: "38", 11: "Х", 12: "10 944,00", 13: "Х", 14: "0,00", 15: "10 944,00"})
                self.assert_clean(sheets)

    def test_words_of_control_example(self):
        page = self.print_html(self.control())
        self.assertEqual(self.field(page, "records"), "Один")
        self.assertEqual(self.field(page, "sum"), "Десять тысяч девятьсот сорок четыре рубля 00 копеек")
        for empty in ("places", "net", "gross", "net-box", "gross-box", "attachments", "certificates",
                      "proxy-number", "waybill-number", "waybill-date"):
            self.assertEqual(self.field(page, empty), "", empty)

    def test_one_piece(self):
        sheets = self.sheets(self.shipment([(self.toy, "1", "11520", "0", "20")]))
        row = self.graphs(sheets, "Игрушка мягкая")
        self.assertEqual([row[n] for n in (7, 8, 9, 10, 12, 14, 15)],
                         ["", "", "", "1", "9 600,00", "1 920,00", "11 520,00"])

    def test_all_rates_units_and_discounts_in_one_document(self):
        """Все ставки программы, разные единицы, дробные количества, скидка с копейками в одном документе."""
        shipment = self.shipment([
            (self.toy, "12", "850", "0", "20"),
            (self.glue, "12.345", "96.40", "33.333", "10"),
            (Product.objects.create(name="Кабель силовой", unit=self.metre, code="К-1"), "150.5", "78.90", "7.5", "20"),
            (Product.objects.create(name="Брошюра", unit=self.pcs), "40", "55", "0", "0"),
            (Product.objects.create(name="Книга", unit=self.pcs), "3", "500", "0", "none"),
        ])
        sheets = self.sheets(shipment)
        lines = list(shipment.lines.order_by("pk"))
        printed = (("12", "708,333"), ("12,345", "58,4245"), ("150,500", "60,8188"), ("40", "55,00"), ("3", "500,00"))
        for number, (line, (quantity, price)) in enumerate(zip(lines, printed), 1):
            with self.subTest(line.product.name):
                row = self.graphs(sheets, line.product.name)
                self.assertEqual((row[1], row[10]), (str(number), quantity))
                self.check_line(row, line, price)
        self.assertEqual([self.graphs(sheets, name)[13] for name in ("Брошюра", "Книга")], ["0%", "Без НДС"])
        total = self.graphs(sheets, TOTAL)
        vat = sum((line.vat_total for line in lines), Decimal("0"))
        self.assertEqual(total[10], "55 шт 12,345 кг 150,500 м", "штуки, килограммы и метры не складываются")
        self.assertEqual((total[8], total[9]), ("", ""))
        self.assertEqual(total[12], plain(money(shipment.total - vat)))
        self.assertEqual(total[14], plain(money(vat)))
        self.assertEqual(total[15], plain(money(shipment.total)))
        self.assertEqual(self.field(self.print_html(shipment), "records"), "Пять")
        self.assert_clean(sheets)

    def test_fractional_quantity_of_one_unit_is_summed_exactly(self):
        lines = [(Product.objects.create(name=f"Крупа {n}", unit=self.kg), quantity, "10", "0", "10")
                 for n, quantity in enumerate(("0.1", "0.2", "0.001"), 1)]
        total = self.graphs(self.sheets(self.shipment(lines)), TOTAL)
        self.assertEqual(total[10], "0,301")

    def test_column_sums_equal_totals_for_awkward_rounding(self):
        """НДС округляется в каждой строке: итог — сумма напечатанных строк, а не пересчёт с итога."""
        lines = [(Product.objects.create(name=f"Мелочь {n}", unit=self.pcs), "1", "0.10", "0", "20") for n in range(1, 8)]
        shipment = self.shipment(lines)
        sheets = self.sheets(shipment)
        rows = [self.graphs(sheets, f"Мелочь {n}") for n in range(1, 8)]
        total = self.graphs(sheets, TOTAL)
        for graph in (12, 14, 15):
            printed = sum(Decimal(row[graph].replace(",", ".")) for row in rows)
            self.assertEqual(Decimal(total[graph].replace(",", ".")), printed, f"графа {graph}")
        self.assertEqual(total[15], plain(money(shipment.total)))

    def test_rate_comes_from_the_document_not_from_organization_settings(self):
        shipment = self.shipment([(self.toy, "1", "120", "0", "20")])
        Organization.objects.filter(pk=self.org.pk).update(vat_payer=False, default_vat_rate="none")
        row = self.graphs(self.sheets(shipment), "Игрушка мягкая")
        self.assertEqual((row[12], row[13], row[14], row[15]), ("100,00", "20%", "20,00", "120,00"))

    def test_big_sums_fit_their_graphs(self):
        """Суммы до 9 999 999,99 — одной строкой в своей ячейке, и со шрифтом шире Arial."""
        shipment = self.shipment([(self.toy, "7", "1428571.42", "0", "20")])
        for wide in (False, True):
            sheets = self.sheets(shipment, wide=wide)
            for name in ("Игрушка мягкая", TOTAL):
                cells = pdf_testing.numbered_cells(sheets, name, 15)
                for graph, value in ((12, "8 333 333,28"), (14, "1 666 666,66"), (15, "9 999 999,94")):
                    with self.subTest(wide=wide, row=name, graph=graph):
                        self.assertEqual(pdf_testing.whole_in_cell(sheets, cells[graph], value), "")
            self.assert_clean(sheets)


class PartyTests(Torg12World):
    def test_supplier_repeats_sender_and_payer_repeats_consignee(self):
        page = self.print_html(self.control())
        own = ('ООО "Ромашка", ИНН 7712345678, КПП 771201001, 123456, г. Москва, ул. Ленина, д. 1, '
               'тел.: +7 (495) 000-00-01, р/с 40702810000000000001, в банке АО «Пример-Банк», БИК 044000000, '
               'к/с 30101810000000000000')
        other = ('ООО "Покупатель", ИНН 7701234567, КПП 770101001, 190000, г. Санкт-Петербург, Невский пр., д. 100, '
                 'тел.: +7 (812) 000-00-04, р/с 40702810000000000003, в банке ПАО «Образец-Банк», БИК 044000001, '
                 'к/с 30101810000000000001')
        self.assertEqual([self.field(page, name) for name in ("sender", "supplier")], [own] * 2)
        self.assertEqual([self.field(page, name) for name in ("consignee", "payer")], [other] * 2)

    def test_okpo_keeps_leading_zeros_and_missing_one_stays_empty(self):
        page = self.print_html(self.control())
        self.assertEqual([self.field(page, f"{name}-okpo") for name in ("consignee", "payer")], ["00987654"] * 2)
        Counterparty.objects.filter(pk=self.customer.pk).update(okpo="")
        page = self.print_html(self.control())
        self.assertEqual([self.field(page, f"{name}-okpo") for name in ("consignee", "payer")], [""] * 2)

    def test_okpo_stands_in_the_code_box_of_its_party(self):
        sheets = self.sheets(self.control())
        found = [cell for sheet in sheets for cell in sheet.cells() if cell.text == "00987654"]
        self.assertEqual(len(found), 2)
        code = next(cell for sheet in sheets for cell in sheet.cells() if cell.text == "0330212")
        for cell in found:
            self.assertAlmostEqual(cell.box[0], code.box[0], delta=1)
            self.assertAlmostEqual(cell.box[2], code.box[2], delta=1)

    def test_empty_requisites_leave_no_traces(self):
        bare = Counterparty.objects.create(name="ИП Образцова", inn="780000000004", legal_address=" , ",
                                           partner_type=Counterparty.TYPE_CUSTOMER)
        org = Organization.objects.create(name="ООО «Без реквизитов»", director_position="")
        page = self.print_html(self.control(customer=bare, organization=org))
        self.assertEqual(self.field(page, "payer"), "ИП Образцова, ИНН 780000000004")
        self.assertEqual(self.field(page, "supplier"), "ООО «Без реквизитов»")
        text = plain(re.sub(r"<[^>]+>", " ", page.split("<body>")[1]))
        for trash in ("None", ", ,", "()", "КПП", "БИК", "р/с", "тел.:"):
            self.assertNotIn(trash, text)

    def test_actual_address_only_when_there_is_no_legal_one(self):
        Counterparty.objects.filter(pk=self.customer.pk).update(actual_address="г. Тверь, склад 5")
        self.assertNotIn("Тверь", self.print_html(self.control()))
        Counterparty.objects.filter(pk=self.customer.pk).update(legal_address="")
        self.assertIn("г. Тверь, склад 5", self.field(self.print_html(self.control()), "consignee"))

    def test_bank_account_is_never_chosen_at_random(self):
        """Счетов несколько: печатается единственный «Основной», а без него — ни один. Прочие реквизиты
        покупателя печатаются всегда."""
        rest = ('ООО "Покупатель", ИНН 7701234567, КПП 770101001, 190000, г. Санкт-Петербург, Невский пр., д. 100, '
                'тел.: +7 (812) 000-00-04')
        second = BankAccount.objects.create(counterparty=self.customer, bank_name="АО «Второй»", bik="044000002",
                                            account="40702810000000000099")
        page = self.print_html(self.control())
        self.assertEqual([self.field(page, name) for name in ("payer", "consignee")], [rest] * 2)
        BankAccount.objects.filter(pk=second.pk).update(is_default=True)
        payer = self.field(self.print_html(self.control()), "payer")
        self.assertIn("р/с 40702810000000000099, в банке АО «Второй», БИК 044000002", payer)
        self.assertNotIn("40702810000000000003", payer)
        self.assertFalse(payer.endswith("к/с"))
        BankAccount.objects.filter(counterparty=self.customer).update(is_default=True)
        self.assertEqual(self.field(self.print_html(self.control()), "payer"), rest)
        BankAccount.objects.filter(counterparty=self.customer).delete()
        self.assertEqual(self.field(self.print_html(self.control()), "payer"), rest)

    def test_each_organization_prints_its_own_requisites(self):
        other = Organization.objects.create(name="ООО «Вторая»", inn="7800000009", kpp="780001001",
                                            director_name="Орлов О. О.", accountant_name="",
                                            **{**BANK, "bank_account": "40702810000000000077"})
        first, second = self.print_html(self.control()), self.print_html(self.control(organization=other))
        self.assertIn("7712345678", self.field(first, "supplier"))
        self.assertNotIn("7800000009", first)
        self.assertIn("ИНН 7800000009, КПП 780001001, р/с 40702810000000000077", self.field(second, "supplier"))
        for foreign in ("7712345678", "40702810000000000001", "Иванов", "Петрова"):
            self.assertNotIn(foreign, second)


class BasisTests(Torg12World):
    def basis(self, page):
        return tuple(self.field(page, name) for name in ("basis", "basis-number", "basis-date"))

    def test_automatic_basis_fills_number_and_date_from_the_invoice(self):
        page = self.print_html(self.control(invoice=self.invoice))
        self.assertEqual(self.basis(page), ("Счёт № 00057 от 03.12.2026", "00057", "03.12.2026"))

    def test_manual_basis_is_not_parsed(self):
        shipment = self.control(invoice=self.invoice)
        shipment.torg12_basis = "Договор № 12/П от 01.11.2026"
        shipment.save(update_fields=["torg12_basis"])
        self.assertEqual(self.basis(self.print_html(shipment)), ("Договор № 12/П от 01.11.2026", "", ""))

    def test_without_invoice_the_field_stays_empty(self):
        self.assertEqual(self.basis(self.print_html(self.control())), ("", "", ""))


class SignerTests(Torg12World):
    def signers(self, page):
        return {name: self.field(page, name) for name in ("allowed-position", "allowed-name", "accountant-name",
                                                          "released-position", "released-name")}

    def test_legal_entity(self):
        self.assertEqual(self.signers(self.print_html(self.control())), {
            "allowed-position": "Генеральный директор", "allowed-name": "Иванов И.И.",
            "accountant-name": "Петрова А.А.", "released-position": "", "released-name": ""})

    def test_entrepreneur_is_neither_general_director_nor_accountant(self):
        """ИП: нетронутая должность по умолчанию не печатается, бухгалтер без настройки — пустая строка."""
        for name, extra in (("вид", {"kind": Organization.KIND_ENTREPRENEUR}), ("ИНН", {"inn": "770000000001"})):
            with self.subTest(name):
                org = Organization.objects.create(name="ИП Примеров", director_name="Примеров П. П.", **extra)
                signers = self.signers(self.print_html(self.control(organization=org)))
                self.assertEqual(signers["allowed-position"], "Индивидуальный предприниматель")
                self.assertEqual(signers["allowed-name"], "Примеров П. П.")
                self.assertEqual(signers["accountant-name"], "")

    def test_position_set_by_the_owner_is_kept(self):
        self.org.kind, self.org.director_position = Organization.KIND_ENTREPRENEUR, "Управляющий"
        self.assertEqual(director_position(self.org), "Управляющий")

    def test_no_director_no_position(self):
        org = Organization.objects.create(name="ООО «Пусто»")
        self.assertEqual(set(self.signers(self.print_html(self.control(organization=org))).values()), {""})

    def test_receiver_is_left_for_handwriting(self):
        page = self.print_html(self.control())
        receiver = page.split('class="half receiver"')[1]
        self.assertNotIn(DAY.strftime("%d.%m.%Y"), receiver)
        self.assertNotIn("декабря", receiver)
        self.assertNotIn("<img", receiver)


class PageTests(Torg12World):
    def pictures(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        self.org.signature.save("signature.png", _png(300, 120, lambda d: d.line(
            [(10, 100), (290, 20)], fill="blue", width=6)), save=False)
        self.org.stamp.save("stamp.png", _png(300, 300, lambda d: d.ellipse([5, 5, 295, 295], outline="blue", width=8)),
                            save=False)
        self.org.save()

    def test_one_line_with_full_requisites_is_one_page_with_both_fonts(self):
        """Полные реквизиты четырёх участников, подпись и печать: один лист и со шрифтом шире Arial."""
        self.pictures()
        shipment = self.control(invoice=self.invoice)
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                self.assertEqual(pdf_testing.images_per_page(sheets), [2])
                self.assert_clean(sheets)

    def test_ordinary_names_take_one_line(self):
        """Упаковка не указана — место её граф отдано наименованию: на первом листе не меньше 20 строк, и
        накладная из 45 строк занимает два листа, как в прежней форме, а не три."""
        for index in range(45):
            Product.objects.create(name=f"Кабель ВВГнг-LS 3×{index} мм²", unit=self.metre, article=f"KB-{index:04d}")
        sheets = self.sheets(self.shipment([(product, "1", "1234.50", "0", "20") for product in
                                            Product.objects.filter(article__startswith="KB-").order_by("pk")]))
        rows = [sum("KB-" in line.text for line in sheet.lines()) for sheet in sheets]
        self.assertEqual((len(sheets), sum(rows)), (2, 45))
        self.assertGreaterEqual(rows[0], 20)

    def test_signatures_are_never_torn_between_pages(self):
        """Число строк подобрано так, что блок итогов и подписей не помещается на первый лист целиком: он
        переходит на следующий весь, а не по частям."""
        self.pictures()
        labels = [pdf_testing.squeeze(label) for label in (
            "Товарная накладная имеет приложение на", "Масса груза (брутто)", "Всего отпущено на сумму", "разрешил",
            "Главный (старший) бухгалтер", "произвел", "По доверенности №", "Груз принял", "грузополучатель", "М.П.")]
        moved = 0
        for count in (6, 8, 10, 12, 14):
            with self.subTest(lines=count):
                sheets = self.sheets(self.shipment([
                    (Product.objects.create(name=f"Кабель {count}-{n}", unit=self.metre), "1", "10", "0", "20")
                    for n in range(count)]))
                texts = [pdf_testing.squeeze(" ".join(line.text for line in sheet.lines())) for sheet in sheets]
                self.assertEqual([label for label in labels if label not in texts[-1]], [])
                for text in texts[:-1]:
                    self.assertEqual([label for label in labels if label in text], [])
                self.assertEqual(pdf_testing.images_per_page(sheets), [0] * (len(sheets) - 1) + [2])
                moved += len(sheets) > 1
        self.assertTrue(moved, "ни в одном случае подписи не перешли на второй лист — проверка ничего не проверила")

    def test_signature_picture_stands_on_the_directors_line(self):
        self.pictures()
        sheet, = self.sheets(self.control())
        position = next(line for line in sheet.lines() if line.text.startswith("Генеральный"))
        name = next(line for line in sheet.lines() if line.text == "Иванов И.И.")
        accountant = next(line for line in sheet.lines() if line.text == "Петрова А.А.")
        signature = min(sheet.images, key=lambda box: box.x0)
        self.assertGreater(signature.x0, position.x1)
        self.assertLess(signature.x1, name.x0)
        self.assertLess(abs(signature.y0 - name.y), 6, "подпись — не у линии руководителя")
        self.assertGreater(signature.y0, accountant.y + accountant.size, "подпись заходит в строку бухгалтера")

    def test_long_requisites_and_names_are_not_cut(self):
        self.pictures()
        long_org = Organization.objects.create(
            name="ТПК", inn="7800000002", kpp="780001001", phone="+7 (812) 000-00-03, доб. 1204",
            full_name="Общество с ограниченной ответственностью «Торгово-производственная компания Северо-Западный "
                      "электротехнический альянс и партнёры по оптовой и розничной торговле»",
            legal_address="190000, г. Санкт-Петербург, наб. реки Примерной, д. 58, лит. А, пом. 17-Н, комн. 4, "
                          "бизнес-центр «Северная столица»",
            director_name="Константинопольский-Преображенский Александр Владимирович",
            director_position="Заместитель генерального директора по коммерческим вопросам",
            accountant_name="Петрова-Водкина Анастасия Сергеевна", signature=self.org.signature.name,
            stamp=self.org.stamp.name, **BANK)
        names = [f"Светильник светодиодный промышленный подвесной IP65 {n}0 Вт, 4000 К, корпус алюминиевый, "
                 f"рассеиватель поликарбонатный матовый, кронштейн поворотный" for n in (1, 2, 3)]
        shipment = self.shipment([(Product.objects.create(name=name, unit=self.pcs, article=f"L-{n}"), "2", "15400", "0",
                                   "20") for n, name in enumerate(names)], organization=long_org)
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                # только колонка реквизитов: подпись «Поставщик:» и «по ОКПО» стоят на той же строке листа
                lines = [line for sheet in sheets for line in sheet.lines()]
                left = next(line.x0 for line in lines if line.text.startswith("Общество"))
                text = pdf_testing.squeeze(" ".join(line.text for line in lines if abs(line.x0 - left) < 2))
                for value in (long_org.full_name, long_org.legal_address):
                    self.assertEqual(text.count(pdf_testing.squeeze(value)), 2)
                whole = {word for line in pdf_testing.line_texts(sheets) for word in line.replace(",", " ").split()}
                for code in ("7800000002", "780001001", BANK["bank_account"], BANK["bik"], BANK["corr_account"]):
                    self.assertIn(code, whole, f"{code} перенесён или обрезан")
                for name in names:
                    self.assertTrue(self.graphs(sheets, name[:60])[2].startswith(name[:60]))
                self.assert_clean(sheets)

    def test_lines_go_in_card_order_with_whole_numbers(self):
        names = [f"Кабель {chr(1071 - n % 32)} {n:03d}" for n in range(1, 36)]
        shipment = self.shipment([(Product.objects.create(name=name, unit=self.metre), "1", "10", "0", "20")
                                  for name in names])
        sheets = self.sheets(shipment)
        self.assertGreaterEqual(len(sheets), 2)
        numbers = [pdf_testing.whole_number(cells) for cells in pdf_testing.row_numbers(sheets, names)]
        self.assertEqual(numbers, list(range(1, 36)))
        self.assertEqual(self.graphs(sheets, TOTAL)[10], "35")
        self.assert_clean(sheets)


class HelperTests(Torg12World):
    def test_count_words(self):
        self.assertEqual([count_words(n) for n in (0, 1, 2, 38, 1000)],
                         ["", "Один", "Два", "Тридцать восемь", "Одна тысяча"])
        self.assertEqual(count_words(1, gender="n"), "Одно")
        self.assertEqual([count_words(n, case="p") for n in (1, 2, 5)], ["Одном", "Двух", "Пяти"])

    def test_quantity_totals_do_not_mix_units(self):
        rows = [{"unit": self.pcs, "quantity": Decimal("2")}, {"unit": self.kg, "quantity": Decimal("1.5")},
                {"unit": self.pcs, "quantity": Decimal("3")}]
        self.assertEqual(quantity_totals(rows), [(Decimal("5"), "шт"), (Decimal("1.5"), "кг")])
        self.assertEqual(quantity_totals(rows[:1]), [(Decimal("2"), "")])
        self.assertEqual(quantity_totals([]), [])
