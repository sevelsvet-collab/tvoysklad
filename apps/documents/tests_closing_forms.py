"""Акт, УПД и счёт: статус УПД (VAT-P1-3), должности подписантов (VAT-P1-9), скидка (VAT-P2-6).

Стороны и товары вымышленные. Проверяется то, что видно в форме: страница печати отдаёт тот же HTML, из которого
собирается PDF. Размещение на листах — tests_upd_pages.py и ниже ActAndInvoicePagesTests.
"""
import io
import os
import re
import shutil
import tempfile
from decimal import Decimal
from unittest import mock

from django.db.models import QuerySet
from django.test import override_settings
from django.urls import reverse

from apps.catalog.models import Product
from apps.core.models import Organization
from apps.partners.models import Counterparty
from apps.sales.models import Invoice, ShipmentLine

from . import closing, pdf_testing
from . import views as print_views
from .tests_sales_receipt import DAY, ReceiptWorld, body_text, plain
from .tests_torg12_pages import ENGINE_ENV, REAL_ENGINES, PdfReader, _png, _squeeze

D = Decimal
FREE, TAXED = "none", "20"


def cells(html, table):
    """Строки таблицы класса table: [[текст ячейки, …], …] — вместе с шапкой."""
    body = re.search(rf'<table class="[^"]*\b{table}\b[^"]*".*?</table>', html, flags=re.S).group(0)
    return [[body_text(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, flags=re.S)]


class ClosingWorld(ReceiptWorld):
    def setUp(self):
        super().setUp()
        self.set_org(vat_payer=False, default_vat_rate=FREE)

    def set_org(self, **fields):
        for name, value in fields.items():
            setattr(self.org, name, value)
        self.org.save()

    def form(self, name, document):
        response = self.client.get(reverse(f"print_{name}", args=[document.pk]), {"fmt": "html"})
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def upd(self, shipment):
        return self.form("shipment_upd", shipment)

    def act(self, shipment):
        return self.form("shipment_act", shipment)

    def free(self, **kwargs):
        return self.shipment([(self.cable, "2", "600", "0", FREE), (self.delivery, "1", "500", "0", FREE)], **kwargs)

    def invoice(self, lines, number="00057"):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                         number=number, date=DAY)
        for product, quantity, price, discount, vat in lines:
            invoice.lines.create(product=product, quantity=D(quantity), price=D(price), discount=D(discount), vat_rate=vat)
        return invoice

    def card_notes(self, shipment):
        response = self.client.get(reverse("shipment_edit", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual("print-notes" in response.content.decode(), bool(response.context["print_notes"]))
        return response.context["print_notes"]


class UpdStatusTests(ClosingWorld):
    def assertTransfer(self, html):
        text = body_text(html)
        self.assertIn("Статус: 2 — передаточный документ (акт)", text)
        self.assertIn("Документ № 00009", text)
        for wrong in ("Счёт-фактура", "счёт-фактура", "платёжно-расчётному", "постановлению Правительства", "В том числе НДС"):
            self.assertNotIn(wrong, text)
        return text

    def assertInvoice(self, html):
        text = body_text(html)
        self.assertIn("Статус: 1 — счёт-фактура и передаточный документ (акт)", text)
        self.assertIn("Счёт-фактура № 00009", text)
        return text

    def test_without_vat_is_a_transfer_document(self):
        html = self.upd(self.free())
        text = self.assertTransfer(html)
        self.assertIn("Всего к оплате: Одна тысяча семьсот рублей 00 копеек Без НДС", text)
        rows = cells(html, "u-items")
        # графы 7 «ставка» и 8 «сумма НДС» не заполняются, стоимость в графах 5 и 9 одна
        self.assertEqual(rows[2], ["1", "Кабель ВВГнг-LS 3×1,5", "шт", "2", "600,00", "1 200,00", "—", "—", "1 200,00"])
        self.assertEqual(rows[3], ["2", "Доставка по городу", "усл.", "1", "500,00", "500,00", "—", "—", "500,00"])
        self.assertEqual(rows[4], ["Всего к оплате:", "1 700,00", "", "—", "1 700,00"])

    def test_one_taxed_line_keeps_the_invoice(self):
        """Статус — по всем строкам, а не по одной: ни первая, ни последняя строка его не решает."""
        lines = [(self.cable, "1", "120", "0", TAXED), (self.glue, "1", "100", "0", FREE), (self.delivery, "1", "10", "0", FREE)]
        for order in (lines, lines[::-1], [lines[1], lines[0], lines[2]]):
            text = self.assertInvoice(self.upd(self.shipment(order)))
            self.assertIn("В том числе НДС: Двадцать рублей 00 копеек", text)

    def test_zero_rate_is_still_vat(self):
        self.assertInvoice(self.upd(self.shipment([(self.cable, "1", "100", "0", "0")])))
        self.assertInvoice(self.upd(self.shipment([(self.cable, "1", "100", "0", "0"), (self.glue, "1", "100", "0", FREE)])))

    def test_organization_setting_does_not_change_old_documents(self):
        """Переход организации на НДС и обратно не меняет статус прежних отгрузок."""
        free, taxed = self.free(), self.shipment([(self.cable, "1", "120", "0", TAXED)])
        for payer, rate in ((False, FREE), (True, TAXED), (False, FREE)):
            self.set_org(vat_payer=payer, default_vat_rate=rate)
            self.assertTransfer(self.upd(free))
            self.assertInvoice(self.upd(taxed))
        self.assertEqual(set(ShipmentLine.objects.filter(shipment=taxed).values_list("vat_rate", flat=True)), {TAXED})

    def test_empty_shipment_follows_the_organization(self):
        empty = self.shipment([])
        self.assertTransfer(self.upd(empty))
        self.set_org(vat_payer=True, default_vat_rate=TAXED)
        self.assertInvoice(self.upd(empty))

    def test_invoice_for_payment_is_a_basis_not_a_payment_document(self):
        """Счёт на оплату — основание передачи. Номер платёжного документа вписывают от руки."""
        invoice = self.invoice([(self.cable, "1", "100", "0", FREE)])
        text = self.assertTransfer(self.upd(self.free(invoice=invoice)))
        self.assertIn("[8] Основание передачи (приёмки): Счёт № 00057 от 03.12.2026", text)
        taxed = self.shipment([(self.cable, "1", "120", "0", TAXED)], invoice=invoice)
        text = self.assertInvoice(self.upd(taxed))
        self.assertIn("К платёжно-расчётному документу: № ____________ от ____________ Покупатель", text)
        self.assertEqual(text.count("00057"), 1)
        self.assertIn("[8] Основание передачи (приёмки): Счёт № 00057 от 03.12.2026", text)

    def test_basis_is_left_for_handwriting_without_invoice(self):
        self.assertRegex(self.assertTransfer(self.upd(self.free())), r"\[8\] Основание передачи \(приёмки\): _{20,}")

    def test_services_have_no_consignor(self):
        text = self.assertTransfer(self.upd(self.shipment([(self.delivery, "1", "500", "0", FREE)])))
        self.assertIn("Грузоотправитель и его адрес: — Грузополучатель и его адрес: — Покупатель", text)
        self.assertIn("Грузоотправитель и его адрес: ООО &quot;Ромашка&quot;, 123456", self.assertTransfer(self.upd(self.free())))

    def test_requisites_without_empty_separators(self):
        self.set_org(kpp="", legal_address="")
        text = self.assertTransfer(self.upd(self.free()))
        self.assertIn("ИНН/КПП продавца: 7712345678 Грузоотправитель и его адрес: ООО &quot;Ромашка&quot; Грузополучатель", text)
        self.assertIn("Валюта: наименование, код Российский рубль, 643", text)

    def test_price_after_discount_gives_the_cost(self):
        """Количество × цена = стоимость: скидки отдельной графы в УПД нет, цена — уже со скидкой, как в ТОРГ-12."""
        html = self.upd(self.shipment([(self.delivery, "1", "600", "5", FREE), (self.cable, "3", "99999.99", "33.333", FREE),
                                       (self.glue, "0.333", "99.99", "33.333", FREE)]))
        for row, (quantity, price, total) in zip(cells(html, "u-items")[2:], (
                ("1", "570,00", "570,00"), ("3", "66 666,993", "200 000,98"), ("0,333", "66,66", "22,20"))):
            self.assertEqual((row[3], row[4], row[5], row[8]), (quantity, price, total, total))
            number = D(row[4].replace(" ", "").replace(",", "."))
            self.assertEqual((D(quantity.replace(",", ".")) * number).quantize(D("0.01")), D(total.replace(" ", "").replace(",", ".")))

    def test_printing_changes_nothing(self):
        shipment = self.shipment([(self.cable, "1", "120", "0", TAXED), (self.glue, "1", "100", "7.5", FREE)])
        before = list(ShipmentLine.objects.order_by("pk").values())
        self.upd(shipment), self.act(shipment), self.card_notes(shipment)
        self.assertEqual(list(ShipmentLine.objects.order_by("pk").values()), before)


class SignersTests(ClosingWorld):
    """Должность, подпись и ФИО (402-ФЗ, ст. 9): из карточки организации; чего нет — пустая строка, не выдумка."""

    def act_signs(self, shipment):
        rows = cells(self.act(shipment), "a-sign")
        return {"position": rows[1][0], "name": rows[3][2], "customer": [rows[1][2], *rows[3][4:]], "captions": rows[2] + rows[4]}

    def upd_signs(self, shipment):
        rows = cells(self.upd(shipment), "u-sign")
        return {"position": rows[1][0], "name": rows[1][4], "customer": rows[1][7:12], "responsible": rows[4][:5]}

    def both(self, shipment=None):
        shipment = shipment or self.free()
        act, upd = self.act_signs(shipment), self.upd_signs(shipment)
        self.assertEqual((act["position"], act["name"]), (upd["position"], upd["name"]))
        self.assertEqual(set(act["customer"] + upd["customer"] + upd["responsible"]), {""})     # за покупателя не пишем
        return act["position"], act["name"]

    def test_company(self):
        self.assertEqual(self.both(), ("Генеральный директор", "Иванов И.И."))
        self.set_org(director_position="Директор")
        self.assertEqual(self.both(), ("Директор", "Иванов И.И."))

    def test_entrepreneur(self):
        self.set_org(kind=Organization.KIND_ENTREPRENEUR, inn="771234567890", kpp="")
        self.assertEqual(self.both(), ("Индивидуальный предприниматель", "Иванов И.И."))

    def test_director_is_not_invented(self):
        shipment = self.free()
        self.set_org(director_name="")
        self.assertEqual(self.both(shipment), ("", ""))
        self.assertEqual(len(self.card_notes(shipment)), 1)
        self.assertIn("не указан руководитель", self.card_notes(shipment)[0])
        self.set_org(director_name="Иванов И.И.", director_position="")
        self.assertEqual(self.both(shipment), ("", "Иванов И.И."))
        self.assertIn("не указана должность руководителя", self.card_notes(shipment)[0])
        self.set_org(director_position="Директор")
        self.assertEqual(self.card_notes(shipment), [])

    def test_customer_director_from_the_card_is_not_the_signer(self):
        """Руководитель покупателя в карточке — не подтверждение, что подпишет именно он."""
        self.customer.director_name = "Покупателев П.П."
        self.customer.save()
        self.both()
        self.assertNotIn("Покупателев", self.act(self.free()) + self.upd(self.free()))

    def test_person_has_no_position(self):
        person = Counterparty.objects.create(name="Небывалов Пётр Петрович", kind=Counterparty.KIND_PERSON)
        shipment = self.free(customer=person)
        self.both(shipment)
        self.assertEqual(self.act_signs(shipment)["captions"].count("должность"), 1)            # только у исполнителя
        self.assertEqual(self.act_signs(self.free())["captions"].count("должность"), 2)
        text = body_text(self.upd(shipment))
        self.assertEqual(text.count("Ответственный за правильность оформления"), 1)
        self.assertNotIn("[18]", text)
        self.assertEqual(body_text(self.upd(self.free())).count("Ответственный за правильность оформления"), 2)

    def test_act_keeps_only_services_of_a_mixed_shipment(self):
        rows = cells(self.act(self.free()), "a-items")
        self.assertEqual(rows[1:], [["1", "Доставка по городу", "1", "усл.", "500,00", "500,00"], ["Итого:", "500,00"]])


class PrintNotesTests(ClosingWorld):
    def test_taxed_lines_of_a_non_payer(self):
        shipment = self.shipment([(self.cable, "1", "120", "0", TAXED), (self.glue, "1", "100", "0", FREE)])
        note, = self.card_notes(shipment)
        self.assertIn("организация — не плательщик НДС", note)
        self.assertIn("со статусом 1", note)
        self.set_org(vat_payer=True, default_vat_rate=TAXED)
        note, = self.card_notes(shipment)
        self.assertNotIn("не плательщик", note)

    def test_nothing_to_warn_about(self):
        self.assertEqual(self.card_notes(self.free()), [])
        self.assertEqual(self.card_notes(self.shipment([])), [])

    def test_status_is_the_same_as_in_the_form(self):
        """Предупреждение и форма решают одинаково — у них одно правило."""
        for lines in ([FREE], [TAXED], ["0"], [FREE, "10"], [FREE, FREE]):
            shipment = self.shipment([(self.cable, "1", "100", "0", vat) for vat in lines])
            self.assertEqual(bool(self.card_notes(shipment)), "Статус: 1" in body_text(self.upd(shipment)), lines)


class DiscountTests(ClosingWorld):
    LINES = (("1", "600", "5"), ("3", "333.33", "7.5"), ("1.5", "250", "33.333"), ("1", "700", "0"))

    def lines(self, vat=FREE, rows=LINES):
        return [(Product.objects.create(name=f"Услуга {n}", unit=self.svc, item_type=Product.TYPE_SERVICE), *row, vat)
                for n, row in enumerate(rows, 1)]

    def check(self, rows, totals):
        self.assertEqual(rows[0][4:], ["Цена", "Скидка", "Сумма"])
        self.assertEqual([row[4:] for row in rows[1:5]], [
            ["600,00", "30,00 5 %", "570,00"], ["333,33", "75,00 7,5 %", "924,99"],
            ["250,00", "125,00 33,333 %", "250,00"], ["700,00", "", "700,00"]])
        for row in rows[1:5]:
            quantity, price, total = (D(row[n].replace(" ", "").replace(",", ".")) for n in (2, 4, 6))
            discount = D(row[5].split()[0].replace(",", ".")) if row[5] else D(0)
            self.assertEqual((quantity * price).quantize(D("0.01")) - discount, total)
        self.assertEqual(rows[5:], totals)

    def test_invoice_and_act_show_the_discount(self):
        lines = self.lines()
        invoice = self.invoice(lines)
        html = self.form("invoice_payment", invoice)
        self.check(cells(html, "i-items"), [])
        self.assertIn("Сумма без скидки: 2 674,99 Скидка: 230,00 Итого: 2 444,99 Без НДС Всего к оплате: 2 444,99", body_text(html))
        self.assertEqual(invoice.total, D("2444.99"))
        shipment = self.shipment(lines)
        html = self.act(shipment)
        self.check(cells(html, "a-items"), [["Итого:", "230,00", "2 444,99"]])
        self.assertEqual(shipment.total, D("2444.99"))

    def test_vat_total_keeps_its_column(self):
        html = self.act(self.shipment(self.lines(TAXED)))
        self.assertEqual(cells(html, "a-items")[-1], ["В том числе НДС:", "407,50"])
        self.assertIn('<td colspan="6" class="right">В том числе НДС:', html)

    def test_without_discount_the_form_is_compact(self):
        lines = self.lines(rows=[("1", "600", "0"), ("2", "0.01", "10")])          # скидка меньше копейки сумму не меняет
        for html, table in ((self.form("invoice_payment", self.invoice(lines)), "i-items"),
                            (self.act(self.shipment(lines)), "a-items")):
            self.assertEqual(cells(html, table)[0][4:], ["Цена", "Сумма"])
            self.assertNotIn("Скидка", body_text(html))
            self.assertNotIn("без скидки", body_text(html))

    def test_full_discount_of_an_old_document(self):
        invoice = self.invoice(self.lines(rows=[("1", "600", "0")]))
        QuerySet(type(invoice.lines.get())).filter(invoice=invoice).update(discount=D("100"))
        html = self.form("invoice_payment", invoice)
        self.assertEqual(cells(html, "i-items")[1][4:], ["600,00", "600,00 100 %", "0,00"])

    def test_qr_form_shows_the_same_discount(self):
        html = self.form("invoice_payment_qr", self.invoice(self.lines()))
        self.check(cells(html, "i-items"), [])


class ActAndInvoicePagesTests(ClosingWorld):
    """Листы настоящего PDF-движка: строки не рвутся, итоги и подписи — одним блоком на последнем листе."""

    ACT_END = ("Всего оказано услуг на сумму", "должность", "расшифровка")
    INVOICE_END = ("Всего наименований", "Руководитель", "Бухгалтер", "расшифровка")

    def pages(self, name, document):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        engines, render_pdf = [], print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse(f"print_{name}", args=[document.pk]))
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engines, [required])
        elif engines[0] not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engines[0]}")
        pdf_testing.keep_pdf(self, response.content, name)
        self.sheets = pdf_testing.layout(PdfReader(io.BytesIO(response.content)))
        return [_squeeze(page.extract_text()) for page in PdfReader(io.BytesIO(response.content)).pages]

    def assert_pages(self, pages, count, end, total):
        text = "".join(pages)
        for n in range(1, count + 1):
            self.assertEqual(text.count(f"Работа{n:03d}"), 1, f"строка {n} потеряна, повторена или разорвана")
        for label in end:
            self.assertIn(_squeeze(label), pages[-1], label)
            self.assertFalse(any(_squeeze(label) in page for page in pages[:-1]), f"«{label}» оторвано")
        self.assertIn(total, pdf_testing.line_texts(self.sheets), "итог перенесён")
        self.assertEqual([len(sheet.crossings()) for sheet in self.sheets], [0] * len(self.sheets), "рамка через знаки")

    def lines(self, count, discount):
        return [(Product.objects.create(name=f"Работа {n:03d}", unit=self.svc, item_type=Product.TYPE_SERVICE),
                 "1", "1234.50", discount, FREE) for n in range(1, count + 1)]

    def test_boundaries_of_the_sheet(self):
        """Длины около границ листа, со скидкой (строки выше) и без неё."""
        for discount, counts in (("0", (3, 28, 31, 34, 37, 40, 43, 120)), ("7.5", (18, 21, 24, 27, 30))):
            for count in counts:
                with self.subTest(count=count, discount=discount):
                    lines = self.lines(count, discount)
                    line = D("1234.50") if discount == "0" else D("1141.91")
                    total = f"{line * count:,.2f}".replace(",", " ").replace(".", ",")
                    self.assert_pages(self.pages("shipment_act", self.shipment(lines)), count, self.ACT_END, total)
                    invoice = self.invoice(lines, number=f"{count:05d}")        # номера в одном ряду не повторяются
                    self.assert_pages(self.pages("invoice_payment", invoice), count, self.INVOICE_END, total)

    def test_wide_signature_does_not_reach_the_name(self):
        """Картинка подписи остаётся в своей ячейке и не закрывает расшифровку и строки над ней."""
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            for size in ((900, 100), (300, 120), (120, 400)):
                with self.subTest(size=size):
                    self.org.signature.save("s.png", _png(*size, lambda d: d.line([(0, 0), (90, 90)], fill="blue", width=6)))
                    self.org.stamp.save("p.png", _png(300, 300, lambda d: d.ellipse([5, 5, 295, 295], outline="blue")))
                    self.pages("shipment_act", self.shipment(self.lines(2, "5")))
                    sheet, = self.sheets
                    self.assertEqual(len(sheet.images), 2)
                    self.assertEqual([line.text for box in sheet.images for line in sheet.under(box, margin=0.5)], [])

    def test_signature_does_not_cover_the_amount_in_words(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            self.org.signature.save("s.png", _png(300, 120, lambda d: d.line([(0, 0), (90, 90)], fill="blue", width=6)))
            self.pages("invoice_payment", self.invoice(self.lines(2, "5")))
            sheet, = self.sheets
            self.assertEqual(len(sheet.images), 1)
            self.assertEqual([line.text for line in sheet.under(sheet.images[0], margin=0.5)], [])


class OneRuleTests(ClosingWorld):
    def test_status_rule(self):
        for codes, payer, status in (({FREE}, True, "2"), ({FREE}, False, "2"), ({FREE, "0"}, False, "1"), ({"0"}, False, "1"),
                                     ({TAXED}, False, "1"), (set(), True, "1"), (set(), False, "2"), ({"22"}, False, "1")):
            self.org.vat_payer = payer
            self.assertEqual(closing.upd_status(codes, self.org), status, (codes, payer))
