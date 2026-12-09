"""Товарный чек из отгрузки: данные, суммы, права, HTML и PDF, имя файла, печать без побочных действий.

Товарный чек — печатная форма A4 по существующей отгрузке, не кассовый чек. Просмотр и скачивание
ничего не создают и не меняют: ни документов, ни платежей, ни движений, ни номеров.
"""
import datetime
import io
import os
import re
import shutil
import sys
import tempfile
from decimal import Decimal
from html.parser import HTMLParser
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.humanize.templatetags.humanize import intcomma
from django.template.defaultfilters import floatformat
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import DocumentNumber, Organization, Warehouse
from apps.finance.models import Payment
from apps.inventory.models import StockMovement
from apps.partners.models import Counterparty
from apps.purchases.models import Receipt
from apps.sales.models import CustomerReturn, Invoice, Shipment, ShipmentLine

from . import pdf_testing
from . import views as print_views
from .filenames import ascii_filename
from .tests_torg12_pages import ENGINE_ENV, REAL_ENGINES, PdfReader, _png, _squeeze

User = get_user_model()
DAY = datetime.date(2026, 12, 3)
TITLE = "Товарный чек № 00009 от 03.12.2026"


def money(value):
    """Сумма так, как её печатают формы: 1 234,50."""
    return intcomma(floatformat(value, 2))


def plain(text):
    """Неразрывные пробелы разрядов — обычные: так проще сравнивать."""
    return " ".join(text.replace("\xa0", " ").split())


def body_text(html):
    """Видимый текст страницы: без стилей и заголовка окна, теги — пробелы."""
    html = re.sub(r"<(style|title)[^>]*>.*?</\1>", " ", html, flags=re.S)
    return plain(re.sub(r"<[^>]+>", " ", html))


class _Rows(HTMLParser):
    """Строки таблицы позиций чека: тексты ячеек каждой строки tbody таблицы .r-items."""

    def __init__(self):
        super().__init__()
        self.rows, self._in_items, self._in_body, self._row, self._cell = [], 0, False, None, None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table" and "r-items" in (attrs.get("class") or ""):
            self._in_items += 1
        elif self._in_items and tag == "tbody":
            self._in_body = True
        elif self._in_body and tag == "tr":
            self._row = []
        elif self._row is not None and tag == "td":
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            self._row.append(plain("".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self._in_body = False
        elif tag == "table" and self._in_items:
            self._in_items -= 1

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data + " ")


def item_rows(html):
    parser = _Rows()
    parser.feed(html)
    return parser.rows


class ReceiptWorld(TestCase):
    def setUp(self):
        self.pcs = Unit.objects.create(name="шт", okei_code="796")
        self.kg = Unit.objects.create(name="кг", okei_code="166")
        self.svc = Unit.objects.create(name="усл.", okei_code="")
        self.org = Organization.objects.create(
            name='ООО "Ромашка"', full_name='ООО "Ромашка"', inn="7712345678", kpp="771201001",
            legal_address="123456, г. Москва, ул. Ленина, д. 1", director_name="Иванов И.И.",
            accountant_name="Петрова А.А.", is_default=True)
        self.wh = Warehouse.objects.create(name="Основной", is_default=True)
        self.customer = Counterparty.objects.create(
            name='ООО "Покупатель"', full_name='ООО "Покупатель"', inn="7701234567", kpp="770101001",
            legal_address="190000, г. Санкт-Петербург, Невский пр., д. 100", partner_type=Counterparty.TYPE_CUSTOMER)
        self.cable = Product.objects.create(name="Кабель ВВГнг-LS 3×1,5", unit=self.pcs, article="VVG-15",
                                            sale_price=Decimal("1234.50"), purchase_price=Decimal("800"))
        self.glue = Product.objects.create(name="Клей монтажный", unit=self.kg, sale_price=Decimal("99.99"))
        self.delivery = Product.objects.create(name="Доставка по городу", unit=self.svc,
                                               item_type=Product.TYPE_SERVICE, sale_price=Decimal("500"))
        self.manager = self.user(roles.ROLE_MANAGER)
        self.client.force_login(self.manager)

    def user(self, role, name=None):
        user = User.objects.create_user(name or f"u-{role}", password="pass12345")
        if role:
            user.groups.add(Group.objects.get(name=role))
        return user

    def shipment(self, lines, organization=None, customer=None, invoice=None):
        shipment = Shipment.objects.create(organization=organization or self.org, warehouse=self.wh,
                                           customer=customer or self.customer, invoice=invoice,
                                           number="00009", date=DAY)
        for product, quantity, price, discount, vat in lines:
            shipment.lines.create(product=product, quantity=Decimal(quantity), price=Decimal(price),
                                  discount=Decimal(discount), vat_rate=vat)
        return shipment

    def mixed(self, **kwargs):
        """Товар со скидкой и дробным количеством, весовой товар, услуга; ставки 20 %, 10 % и «Без НДС»."""
        return self.shipment([
            (self.cable, "2.5", "1234.50", "10", "20"),
            (self.glue, "0.333", "99.99", "33.333", "10"),
            (self.delivery, "1", "500.00", "0", "none"),
        ], **kwargs)

    def html(self, shipment):
        response = self.client.get(reverse("print_shipment_sales_receipt", args=[shipment.pk]), {"fmt": "html"})
        self.assertEqual(response.status_code, 200)
        return response.content.decode("utf-8")


class ReceiptContentTests(ReceiptWorld):
    def test_title_parties_and_lines_match_shipment(self):
        shipment = self.mixed()
        html = self.html(shipment)
        text = body_text(html)
        self.assertIn("<title>Товарный чек № 00009 от 03.12.2026</title>", html)
        self.assertIn("Товарный чек № 00009 от 03.12.2026 г.", text)
        self.assertIn('Продавец: ООО "Ромашка", ИНН 7712345678, КПП 771201001, 123456, г. Москва, ул. Ленина, д. 1',
                      text.replace("&quot;", '"'))
        self.assertIn('Покупатель: ООО "Покупатель", ИНН 7701234567, КПП 770101001, 190000, г. Санкт-Петербург',
                      text.replace("&quot;", '"'))

        lines = list(shipment.lines.order_by("pk"))
        rows = item_rows(html)
        self.assertEqual(len(rows), len(lines) + 1, "строки отгрузки и «Итого»")
        for number, (row, line) in enumerate(zip(rows, lines), 1):
            gross = (line.quantity * line.price).quantize(Decimal("0.01"))
            self.assertEqual(row[0], str(number))
            self.assertTrue(row[1].startswith(line.product.name), row)
            self.assertEqual(row[2], line.product.unit.name)
            self.assertEqual(row[3], plain(floatformat(line.quantity, "-3")))
            self.assertEqual(row[4], plain(money(line.price)))
            if line.discount:
                # скидка в рублях и процент, как записан в строке; цена × кол-во − скидка = сумма
                self.assertEqual(row[5], plain(f"{money(gross - line.total)} {line.discount.normalize():f} %").replace(".", ","))
            else:
                self.assertEqual(row[5], "")
            self.assertEqual(row[6], plain(money(line.total)))
        # «Итого» — сумма отгрузки и сумма скидок
        self.assertEqual(rows[-1], ["Итого:", plain(money(sum(
            ((l.quantity * l.price).quantize(Decimal("0.01")) - l.total for l in lines), Decimal("0")))),
            plain(money(shipment.total))])

    def test_totals_vat_and_words(self):
        shipment = self.mixed()
        text = body_text(self.html(shipment))
        lines = list(shipment.lines.all())
        # значения отгрузки: 2,5 × 1234,50 − 10 % = 2777,62; 0,333 × 99,99 − 33,333 % = 22,20; услуга 500,00
        self.assertEqual([line.total for line in lines], [Decimal("2777.62"), Decimal("22.20"), Decimal("500.00")])
        self.assertEqual(shipment.total, Decimal("3299.82"))
        vat = sum((line.vat_total for line in lines), Decimal("0"))
        self.assertEqual(vat, Decimal("464.96"))                # 462,94 по 20 % + 2,02 по 10 %; «Без НДС» — 0
        self.assertIn("В том числе НДС: 464,96 руб.", text)
        self.assertIn("Всего наименований 3, на сумму 3 299,82 руб.", text)
        self.assertIn("Три тысячи двести девяносто девять рублей 82 копейки", text)

    def test_without_vat(self):
        shipment = self.shipment([(self.cable, "1", "990", "0", "none"), (self.delivery, "1", "300", "0", "none")])
        text = body_text(self.html(shipment))
        self.assertIn("Без НДС", text)
        self.assertNotIn("В том числе НДС", text)
        self.assertNotIn("Скидка", text, "колонки скидки нет, когда скидок нет")

    def test_historical_prices_not_catalog(self):
        """Цены строк отгрузки, а не текущие цены товара и не цены счёта."""
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                         number="00057", date=DAY)
        invoice.lines.create(product=self.cable, quantity=2, price=Decimal("1500.00"), vat_rate="20")
        shipment = self.shipment([(self.cable, "2", "1234.50", "0", "20")], invoice=invoice)
        Product.objects.filter(pk=self.cable.pk).update(sale_price=Decimal("9999.00"), purchase_price=Decimal("7777.00"))
        rows = item_rows(self.html(shipment))
        self.assertEqual(rows[0][4], "1 234,50")
        self.assertEqual(rows[0][5], "2 469,00")  # скидок нет — колонки скидки нет
        text = self.html(shipment)
        for other in ("9 999,00", "9\xa0999,00", "7\xa0777,00", "1\xa0500,00"):
            self.assertNotIn(other, text)

    def test_optional_requisites_are_not_printed_as_placeholders(self):
        bare = Organization.objects.create(name="ИП Смирнов А.А.", inn="500100732259", vat_payer=False)
        retail = Counterparty.objects.create(name="Розничный покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        shipment = self.shipment([(self.cable, "1", "990", "0", "none")], organization=bare, customer=retail)
        html = self.html(shipment)
        text = body_text(html)
        self.assertIn("Продавец: ИП Смирнов А.А., ИНН 500100732259 Покупатель: Розничный покупатель №", text)
        for junk in ("None", "КПП", "ИНН ,", ", ,", "null", "—"):
            self.assertNotIn(junk, text)
        # без ФИО руководителя — линия для расшифровки от руки, а не пустое место
        self.assertEqual(html.count('class="line"'), 4)

    def test_no_payment_or_fiscal_wording(self):
        text = body_text(self.html(self.mixed())).lower()
        for word in ("оплачен", "кассов", "фискал", "претензи", "к оплате"):
            self.assertNotIn(word, text)

    def test_services_and_goods_both_listed(self):
        shipment = self.mixed()
        names = [row[1] for row in item_rows(self.html(shipment))[:-1]]
        self.assertEqual(len(names), 3)
        self.assertTrue(names[2].startswith("Доставка по городу"))

    def test_signature_places_and_images(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            self.org.signature.save("s.png", _png(300, 120, lambda d: d.line([(5, 100), (295, 20)], fill="blue", width=6)),
                                    save=False)
            self.org.stamp.save("p.png", _png(300, 300, lambda d: d.ellipse([5, 5, 295, 295], outline="blue", width=8)),
                                save=False)
            self.org.save()
            html = self.html(self.mixed())
        text = body_text(html)
        self.assertIn("Товар отпустил", text)
        self.assertIn("Иванов И.И. подпись расшифровка подписи М.П.", text)
        self.assertIn("Покупатель подпись расшифровка подписи", text)
        self.assertEqual(html.count('class="sign-pic"'), 1)
        self.assertEqual(html.count('class="stamp-pic"'), 1)

    def test_draft_and_posted_are_printed_alike(self):
        """Черновик печатается, как ТОРГ-12, Акт и УПД: проверки статуса у печатных форм отгрузки нет."""
        shipment = self.mixed()
        self.assertFalse(shipment.is_posted)
        for name in ("print_shipment_torg12", "print_shipment_upd", "print_shipment_sales_receipt"):
            self.assertEqual(self.client.get(reverse(name, args=[shipment.pk]), {"fmt": "html"}).status_code, 200)


class ReceiptNoSideEffectsTests(ReceiptWorld):
    def snapshot(self):
        models = (Shipment, ShipmentLine, Invoice, CustomerReturn, Payment, StockMovement, DocumentNumber)
        return {model.__name__: list(model.objects.order_by("pk").values()) for model in models}

    def test_print_changes_nothing(self):
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.customer,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=self.cable, quantity=10, price=800)
        receipt.lines.create(product=self.glue, quantity=5, price=50)
        receipt.post()
        shipment = self.mixed()
        shipment.post()
        before = self.snapshot()
        self.assertTrue(before["StockMovement"])
        url = reverse("print_shipment_sales_receipt", args=[shipment.pk])
        with mock.patch.object(Shipment, "post") as post, mock.patch.object(Shipment, "save") as save:
            for params in ({}, {"download": "1"}, {"fmt": "html"}):
                self.assertEqual(self.client.get(url, params).status_code, 200)
        post.assert_not_called()
        save.assert_not_called()
        self.assertEqual(self.snapshot(), before)


class ReceiptAccessAndFileTests(ReceiptWorld):
    def test_roles_as_other_shipment_forms(self):
        shipment = self.mixed()
        url = reverse("print_shipment_sales_receipt", args=[shipment.pk])
        torg12 = reverse("print_shipment_torg12", args=[shipment.pk])
        for role, status in ((roles.ROLE_ADMIN, 200), (roles.ROLE_MANAGER, 200), (roles.ROLE_STOREKEEPER, 200),
                             (roles.ROLE_ACCOUNTANT, 403), (None, 403)):
            self.client.force_login(self.user(role, f"r-{role}"))
            with self.subTest(role=role):
                self.assertEqual(self.client.get(url, {"fmt": "html"}).status_code, status)
                self.assertEqual(self.client.get(torg12, {"fmt": "html"}).status_code, status)
        self.client.logout()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

    def test_pdf_view_and_download_names(self):
        shipment = self.mixed()
        url = reverse("print_shipment_sales_receipt", args=[shipment.pk])
        for params, kind in (({}, "inline"), ({"download": "1"}, "attachment")):
            with self.subTest(kind=kind):
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "application/pdf")
                self.assertTrue(response.content.startswith(b"%PDF"))
                header = response["Content-Disposition"]
                header.encode("ascii")
                self.assertTrue(header.startswith(kind + ";"))
                self.assertIn(f'filename="{ascii_filename(TITLE + ".pdf")}"', header)
                self.assertIn("filename*=UTF-8''", header)
                from urllib.parse import unquote
                self.assertEqual(unquote(header.split("filename*=UTF-8''", 1)[1]), TITLE + ".pdf")

    def test_pdf_text_has_document_and_totals(self):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать PDF")
        shipment = self.mixed()
        response = self.client.get(reverse("print_shipment_sales_receipt", args=[shipment.pk]))
        text = plain(" ".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages))
        squeezed = _squeeze(text)
        for part in ("Товарный чек № 00009 от 03.12.2026", "Кабель ВВГнг-LS 3×1,5", "Доставка по городу",
                     "Итого:", "3 299,82", "В том числе НДС: 464,96", "Товар отпустил", "Иванов И.И."):
            self.assertIn(_squeeze(part), squeezed)

    def test_menu_of_shipment_card(self):
        shipment = self.mixed()
        url = reverse("print_shipment_sales_receipt", args=[shipment.pk])
        page = self.client.get(reverse("shipment_edit", args=[shipment.pk])).content.decode("utf-8")
        self.assertIn(f'href="{url}">Товарный чек (PDF)</a>', page)
        self.assertIn(f'href="{url}?fmt=html">Товарный чек — просмотр (HTML)</a>', page)
        # в новой отгрузке меню печати нет, как и раньше
        self.assertNotIn("Товарный чек", self.client.get(reverse("shipment_create")).content.decode("utf-8"))


class ReceiptPagesTests(ReceiptWorld):
    """Готовый PDF настоящего движка: листы, картинки, подписи. Движок — как в tests_torg12_pages:
    PDF_TEST_ENGINE требует его явно, запасной xhtml2pdf без переменной пропускается."""

    engines_seen = set()

    @classmethod
    def tearDownClass(cls):
        if cls.engines_seen:
            sys.stderr.write(f"\nТоварный чек на листах: PDF собран движком {', '.join(sorted(cls.engines_seen))}\n")
        super().tearDownClass()

    def pages(self, shipment):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse("print_shipment_sales_receipt", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        pdf_testing.keep_pdf(self, response.content, f"{shipment.lines.count()}_lines")
        engine = engines[0]
        type(self).engines_seen.add(engine)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engine, required, f"PDF собран движком {engine}, а {ENGINE_ENV} требует {required}")
        elif engine not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engine}: его вёрстка не как на сервере")
        self.engine = engine
        self.reader = PdfReader(io.BytesIO(response.content))
        return [_squeeze(page.extract_text()) for page in self.reader.pages]

    def assert_end_on_last_page(self, pages):
        for label in ("Всего наименований", "Товар отпустил", "М.П."):
            self.assertIn(_squeeze(label), pages[-1], f"«{label}» не на последнем листе")
            for page in pages[:-1]:
                self.assertNotIn(_squeeze(label), page, f"«{label}» оторвано от подписей")
        self.assertEqual(pages[-1].count("расшифровкаподписи"), 2, "обе расшифровки — на последнем листе")

    def test_short_with_signature_and_stamp_fits_one_page(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            self.org.signature.save("s.png", _png(300, 120, lambda d: d.line([(5, 100), (295, 20)], fill="blue", width=6)),
                                    save=False)
            self.org.stamp.save("p.png", _png(300, 300, lambda d: d.ellipse([5, 5, 295, 295], outline="blue", width=8)),
                                save=False)
            self.org.save()
            pages = self.pages(self.mixed())
        self.assertEqual(len(pages), 1, "короткий товарный чек с подписью и печатью — на одном листе")
        # нарисованные картинки (Do), а не ресурсы листа: у WeasyPrint ресурсы общие для всех листов
        self.assertEqual(pdf_testing.images_per_page(pdf_testing.layout(self.reader)), [2],
                         "на листе — картинка подписи и картинка печати")
        self.assertIn(_squeeze("Итого:"), pages[0])
        self.assert_end_on_last_page(pages)

    def test_many_lines_break_between_rows(self):
        products = [Product.objects.create(name=f"Изделие {n:03d}", unit=self.pcs, article=f"A-{n:03d}")
                    for n in range(1, 106)]
        shipment = self.shipment([(product, "1", "100", "0", "20") for product in products])
        pages = self.pages(shipment)
        self.assertGreaterEqual(len(pages), 3)
        text = "".join(pages)
        for n in range(1, 106):
            self.assertEqual(text.count(f"(арт.A-{n:03d})"), 1, f"строка {n} потеряна или повторена")
        # номер строки — одна строка текста в ячейке слева от наименования, трёхзначный тоже не переносится.
        # По координатам строк текста (pdf_testing), а не по фрагментам pypdf: WeasyPrint отдаёт строку
        # таблицы одним фрагментом «100 Изделие 100 …», отдельного «100» среди фрагментов нет
        found = pdf_testing.row_numbers(pdf_testing.layout(self.reader), [product.name for product in products])
        self.assertEqual([product.name for product, cells in zip(products, found)
                          if pdf_testing.whole_number(cells) is None], [], "номер строки перенесён или потерян")
        self.assertEqual(sorted(pdf_testing.whole_number(cells) for cells in found), list(range(1, 106)),
                         "номера строк — не 1…105")
        with_rows = [number for number, page in enumerate(pages, 1) if re.search(r"\(арт\.A-\d{3}\)", page)]
        for number in with_rows:
            self.assertIn(_squeeze("Наименование товара (работы, услуги)"), pages[number - 1],
                          f"нет шапки таблицы на листе {number}")
        # лист без строк — только последний, и на нём итоги и подписи целиком (не пустой лист)
        self.assertEqual(with_rows, list(range(1, len(with_rows) + 1)))
        self.assertIn(len(pages) - len(with_rows), (0, 1))
        # «Итого» — один раз, на листе с последней строкой
        self.assertEqual(text.count("Итого:"), 1)
        last_rows = pages[with_rows[-1] - 1]
        self.assertIn("(арт.A-105)", last_rows)
        self.assertIn("Итого:", last_rows)
        self.assert_end_on_last_page(pages)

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

    def test_end_block_is_not_split(self):
        """Под таблицей мало места: итоги, сумма прописью и подписи переходят на следующий лист целиком.

        Число строк, при котором блок не помещается, зависит от движка и шрифта; проверяется
        неизменное правило — блок не рвётся, — на нескольких длинах таблицы."""
        for count in (40, 44):
            with self.subTest(count=count):
                products = [Product.objects.create(name=f"Позиция {count}-{n:03d}", unit=self.pcs)
                            for n in range(1, count + 1)]
                pages = self.pages(self.shipment([(product, "1", "100", "0", "20") for product in products]))
                self.assert_end_on_last_page(pages)
                for label in ("В том числе НДС", "рублей 00 копеек"):                # НДС и сумма прописью
                    for page in pages[:-1]:
                        self.assertNotIn(_squeeze(label), page, f"«{label}» оторвано от подписей")
