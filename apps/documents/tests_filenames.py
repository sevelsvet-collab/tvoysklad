"""Имена печатных форм (п. 6 пакета): «ТОРГ-12 № 00009 от 03.12.2026.pdf».

Сервер задаёт имя PDF заголовком Content-Disposition: полное имя в UTF-8 (filename*) и
запасное ASCII-имя (filename). HTML-просмотр получает то же название в <title> — для браузера
это лишь подсказка при «Сохранить как PDF».
"""
import datetime
import email
import re
from email import policy
from urllib.parse import unquote

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice, Shipment

from .filenames import MAX_CHARS, ascii_filename, content_disposition, document_title, pdf_filename

User = get_user_model()
DAY = datetime.date(2026, 12, 3)
HEADER = re.compile(r"^(inline|attachment); filename=\"([\x20-\x7e]*)\"; filename\*=UTF-8''([A-Za-z0-9%._~-]+)$")


def parse(header):
    """(вид, ASCII-имя, полное имя) из заголовка Content-Disposition."""
    match = HEADER.match(header)
    assert match, header
    kind, fallback, encoded = match.groups()
    return kind, fallback, unquote(encoded, encoding="utf-8", errors="strict")


class FilenameTests(SimpleTestCase):
    def test_title_and_name(self):
        title = document_title("ТОРГ-12", "00009", DAY)
        self.assertEqual(title, "ТОРГ-12 № 00009 от 03.12.2026")
        self.assertEqual(pdf_filename(title), "ТОРГ-12 № 00009 от 03.12.2026.pdf")
        self.assertEqual(ascii_filename(pdf_filename(title)), "TORG-12 No 00009 ot 03.12.2026.pdf")
        self.assertEqual(ascii_filename("Счёт на оплату № 1.pdf"), "Schet na oplatu No 1.pdf")

    def test_missing_number_or_date(self):
        self.assertEqual(document_title("ТОРГ-12", "", DAY), "ТОРГ-12 от 03.12.2026")
        self.assertEqual(document_title("ТОРГ-12", None, None), "ТОРГ-12")
        self.assertEqual(document_title("УПД", "7", None), "УПД № 7")
        # ни буквы, ни цифры — номер не печатается
        self.assertEqual(document_title("Акт", " . / ", DAY), "Акт от 03.12.2026")
        self.assertEqual(pdf_filename(""), "Документ.pdf")
        self.assertEqual(pdf_filename(" .. "), "Документ.pdf")

    def test_path_separators_and_forbidden_characters(self):
        for number, expected in [
            ("../../etc/passwd", "УПД № .._.._etc_passwd от 03.12.2026.pdf"),
            ("..\\..\\boot.ini", "УПД № .._.._boot.ini от 03.12.2026.pdf"),
            ('12/3 <a>:"b"|c?*', "УПД № 12_3 _a___b__c__ от 03.12.2026.pdf"),
        ]:
            with self.subTest(number=number):
                name = pdf_filename(document_title("УПД", number, DAY))
                self.assertEqual(name, expected)
                self.assertFalse(set(name) & set('<>:"/\\|?*'))

    def test_control_and_invisible_characters(self):
        # перевод строки, нулевой символ, смена направления текста (подмена расширения), нулевая ширина
        title = document_title("Акт", "A\r\nB\x00‮gpj.exe​", DAY)
        self.assertEqual(title, "Акт № A Bgpj.exe от 03.12.2026")
        name = pdf_filename(title)
        self.assertTrue(name.endswith(" от 03.12.2026.pdf"))
        self.assertFalse(any(ord(char) < 32 or 0x200B <= ord(char) <= 0x206F for char in name))

    def test_length_is_limited(self):
        name = pdf_filename(document_title("Счёт на оплату с QR-кодом", "Щ" * 500, DAY))
        self.assertEqual(len(name), MAX_CHARS)
        self.assertTrue(name.endswith(".pdf"))
        self.assertLessEqual(len(name.encode("utf-8")), 255)
        fallback = ascii_filename(name)
        self.assertLessEqual(len(fallback), MAX_CHARS)
        self.assertTrue(fallback.endswith(".pdf"))

    def test_unicode_is_normalized(self):
        decomposed = "ё"          # «ё» из двух знаков
        self.assertEqual(document_title("Счёт", decomposed, None), "Счёт № ё")

    def test_header_is_ascii_with_unicode_name(self):
        for attachment in (False, True):
            name = "ТОРГ-12 № 12_3 \"q\" %41; от 03.12.2026.pdf"
            header = content_disposition(name, attachment=attachment)
            header.encode("ascii")
            kind, fallback, full = parse(header)
            self.assertEqual(kind, "attachment" if attachment else "inline")
            self.assertEqual(full, name)
            self.assertEqual(fallback, "TORG-12 No 12_3 _q_ _41; ot 03.12.2026.pdf")

    def test_other_scripts_fall_back_to_underscores(self):
        self.assertEqual(ascii_filename("Счёт № 日本-Ü.pdf"), "Schet No __-U.pdf")


class DownloadHeaderTests(TestCase):
    def setUp(self):
        unit = Unit.objects.create(name="шт", okei_code="796")
        # банковские реквизиты — чтобы у счёта был QR-код: без него и имя файла его не обещает (tests_invoice_qr.py)
        self.org = Organization.objects.create(
            name="Орг", inn="7712345678", is_default=True, bank_name="АО «Вымышленный банк»",
            bank_account="40702810000000000001", bik="044525000", corr_account="30101810000000000000")
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        product = Product.objects.create(name="Товар", unit=unit)
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                              number="00057", date=DAY)
        self.invoice.lines.create(product=product, quantity=1, price=100, vat_rate="20")
        self.shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                                invoice=self.invoice, number="00009", date=DAY)
        self.shipment.lines.create(product=product, quantity=1, price=100, vat_rate="20")
        user = User.objects.create_user("m", password="pass12345")
        user.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))
        user.groups.add(Group.objects.get(name=roles.ROLE_ACCOUNTANT))
        self.client.force_login(user)

    def forms(self):
        from apps.finance.models import Account, Payment

        account = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH)
        payment = Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=account,
                                         counterparty=self.customer, number="5", date=DAY, amount=100)
        return [
            ("print_invoice_payment", self.invoice.pk, "Счёт на оплату № 00057 от 03.12.2026"),
            ("print_invoice_payment_qr", self.invoice.pk, "Счёт на оплату с QR-кодом № 00057 от 03.12.2026"),
            ("print_shipment_torg12", self.shipment.pk, "ТОРГ-12 № 00009 от 03.12.2026"),
            ("print_shipment_act", self.shipment.pk, "Акт № 00009 от 03.12.2026"),
            ("print_shipment_upd", self.shipment.pk, "УПД № 00009 от 03.12.2026"),
            ("print_shipment_sales_receipt", self.shipment.pk, "Товарный чек № 00009 от 03.12.2026"),
            ("print_payment_cash_order", payment.pk, "Приходный кассовый ордер № 5 от 03.12.2026"),
        ]

    def test_pdf_names_view_and_download(self):
        for url_name, pk, title in self.forms():
            for params, kind in (({}, "inline"), ({"download": "1"}, "attachment")):
                with self.subTest(form=url_name, kind=kind):
                    response = self.client.get(reverse(url_name, args=[pk]), params)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response["Content-Type"], "application/pdf")
                    self.assertTrue(response.content.startswith(b"%PDF"))
                    raw = response.serialize_headers()
                    raw.decode("ascii")                       # заголовки — только ASCII
                    header = response["Content-Disposition"]
                    self.assertEqual(parse(header), (kind, ascii_filename(title + ".pdf"), title + ".pdf"))

    def test_html_view_has_title_and_no_file_name(self):
        for url_name, pk, title in self.forms():
            with self.subTest(form=url_name):
                response = self.client.get(reverse(url_name, args=[pk]), {"fmt": "html"})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Content-Disposition", response)
                self.assertContains(response, f"<title>{title}</title>", html=False)

    def test_special_number(self):
        Shipment.objects.filter(pk=self.shipment.pk).update(number='9/1 <b>&"')
        response = self.client.get(reverse("print_shipment_torg12", args=[self.shipment.pk]), {"download": "1"})
        self.assertEqual(parse(response["Content-Disposition"]),
                         ("attachment", "TORG-12 No 9_1 _b_&_ ot 03.12.2026.pdf", 'ТОРГ-12 № 9_1 _b_&_ от 03.12.2026.pdf'))
        html = self.client.get(reverse("print_shipment_torg12", args=[self.shipment.pk]), {"fmt": "html"})
        # в заголовке страницы номер как есть, экранированный
        self.assertContains(html, "<title>ТОРГ-12 № 9/1 &lt;b&gt;&amp;&quot; от 03.12.2026</title>", html=False)

    def test_rights_are_unchanged(self):
        # полностью права печати проверяет apps/core/tests_list_print_roles.py
        storekeeper = User.objects.create_user("s", password="pass12345")
        storekeeper.groups.add(Group.objects.get(name=roles.ROLE_STOREKEEPER))
        self.client.force_login(storekeeper)
        self.assertEqual(self.client.get(reverse("print_invoice_payment", args=[self.invoice.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("print_shipment_torg12", args=[self.shipment.pk])).status_code, 200)

    def test_email_attachment_name(self):
        for url_name, title in (("send_invoice_email", "Счёт на оплату № 00057 от 03.12.2026"),
                                ("send_invoice_email_qr", "Счёт на оплату с QR-кодом № 00057 от 03.12.2026")):
            with self.subTest(form=url_name):
                mail.outbox.clear()
                self.client.post(reverse(url_name, args=[self.invoice.pk]),
                                 {"to_email": "a@example.com", "subject": "Счёт", "message": "Текст"})
                name, content, mime = mail.outbox[0].attachments[0]
                self.assertEqual(name, title + ".pdf")
                parsed = email.message_from_bytes(mail.outbox[0].message().as_bytes(), policy=policy.default)
                files = [part.get_filename() for part in parsed.iter_attachments()]
                self.assertEqual(files, [title + ".pdf"])
