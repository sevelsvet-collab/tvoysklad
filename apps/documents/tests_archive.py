"""Архив печатных форм отмеченных документов (apps/documents/archive.py): содержимое ZIP, совпадение
с печатью из карточки, права, отказы без неполного архива, имена, временные файлы.

Почти все тесты собирают PDF подменой движка (fake_pdf): в «PDF» лежит HTML страницы печати, поэтому
содержимое каждого файла архива сверяется точно. Настоящим движком — RealEngineTests.
"""
import datetime
import io
import os
import pathlib
import re
import shutil
import tempfile
import tracemalloc
import zipfile
from decimal import Decimal
from unittest import mock
from urllib.parse import unquote

from django.apps import apps as django_apps
from django.contrib.sessions.models import Session
from django.core.signals import request_finished
from django.db import close_old_connections, connection
from django.db.models import QuerySet
from django.http import QueryDict
from django.test import Client, RequestFactory, SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core import roles
from apps.core.models import Organization
from apps.finance.models import Account, Payment
from apps.partners.models import Counterparty
from apps.purchases.models import Receipt
from apps.sales.models import Invoice, Shipment

from . import archive, qr
from . import views as print_views
from .filenames import MAX_CHARS, MAX_NAME_BYTES, archive_names
from .tests_sales_receipt import DAY, ReceiptWorld
from .tests_torg12_pages import ENGINE_ENV, PdfReader, _png, _squeeze

INVOICES, SHIPMENTS = "print_invoices_archive", "print_shipments_archive"
# форма архива → печать из карточки
SINGLE = {"invoice": "print_invoice_payment", "invoice_qr": "print_invoice_payment_qr", "torg12": "print_shipment_torg12", "upd": "print_shipment_upd",
          "act": "print_shipment_act", "sales_receipt": "print_shipment_sales_receipt"}
INVOICE_FORMS = ["invoice", "invoice_qr"]
BANK = dict(bank_name="АО «Придуманный банк»", bik="044525019", bank_account="40702810000000000019",
            corr_account="30101810000000000019")
KIND = {"invoice": "Счёт на оплату", "torg12": "ТОРГ-12", "upd": "УПД", "act": "Акт",
        "sales_receipt": "Товарный чек"}
SHIPMENT_FORMS = ["torg12", "upd", "act", "sales_receipt"]


def fake_pdf(html, base_url=None):
    return b"%PDF-fake " + (base_url or "").encode() + b"\n" + html.encode("utf-8"), "fake"


def close(response):
    """Закрыть ответ, как это делает сервер. Закрытие завершает запрос, и Django закрывает соединение с
    базой; в тесте оно общее с транзакцией теста, поэтому на это время обработчик отключён — так же
    поступает тестовый клиент Django."""
    request_finished.disconnect(close_old_connections)
    try:
        response.close()
    finally:
        request_finished.connect(close_old_connections)


class ArchiveWorld(ReceiptWorld):
    """Две организации, отгрузки с товарами и услугами, счета. Временные файлы — в своей папке."""

    def setUp(self):
        super().setUp()
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patch = mock.patch.object(tempfile, "tempdir", str(self.tmp))
        patch.start()
        self.addCleanup(patch.stop)
        self.other_org = Organization.objects.create(name="ООО «Василёк»", full_name="ООО «Василёк»",
                                                     inn="7800000001")

    def use_fake_engine(self):
        patch = mock.patch.object(print_views, "render_pdf", side_effect=fake_pdf)
        self.addCleanup(patch.stop)
        return patch.start()

    def make_shipment(self, number="00009", org=None, date=DAY, lines=None, **kwargs):
        shipment = Shipment.objects.create(organization=org or self.org, warehouse=self.wh, customer=self.customer,
                                           number=number, date=date, **kwargs)
        for product, quantity, price, vat in lines or [(self.cable, "2", "1234.50", "20"),
                                                       (self.delivery, "1", "500", "none")]:
            shipment.lines.create(product=product, quantity=Decimal(quantity), price=Decimal(price), vat_rate=vat)
        return shipment

    def make_invoice(self, number="00057", org=None, date=DAY):
        invoice = Invoice.objects.create(organization=org or self.org, warehouse=self.wh, customer=self.customer,
                                         number=number, date=date)
        invoice.lines.create(product=self.cable, quantity=Decimal("3"), price=Decimal("1000"), vat_rate="20")
        return invoice

    def fill_bank(self):
        for org in (self.org, self.other_org):
            for name, value in BANK.items():
                setattr(org, name, value)
            org.save()

    def pay(self, invoice, amount, kind=Payment.KIND_IN, **extra):
        account, _ = Account.ensure_default(Account.KIND_BANK, invoice.organization)
        payment = Payment.objects.create(kind=kind, organization=invoice.organization, account=account, date=DAY,
                                         counterparty=invoice.customer, amount=Decimal(amount),
                                         invoice=invoice if kind == Payment.KIND_IN else None, **extra)
        payment.post()
        return payment

    def ask(self, url_name, form, documents, client=None):
        ids = [getattr(item, "pk", item) for item in documents]
        return (client or self.client).post(reverse(url_name), {"form": form, "ids": ids})

    def unpack(self, response):
        self.assertEqual(response.status_code, 200, "" if response.streaming else response.content[:500].decode())
        self.assertEqual(response["Content-Type"], "application/zip")
        body = b"".join(response.streaming_content)
        close(response)
        self.assertEqual(len(body), int(response["Content-Length"]))
        pack = zipfile.ZipFile(io.BytesIO(body))
        self.assertIsNone(pack.testzip())
        return pack

    def note(self, response):
        """Замечание о готовом архиве; ответ закрыт — право формировать следующий свободно."""
        self.assertEqual(response.status_code, 200)
        close(response)
        return unquote(response.get("X-Archive-Note", ""))

    def files(self, response):
        pack = self.unpack(response)
        self.assertEqual(len(pack.namelist()), len(set(pack.namelist())))
        return {name: pack.read(name) for name in pack.namelist()}

    def single(self, form, document):
        response = self.client.get(reverse(SINGLE[form], args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        return response.content

    def assertRefused(self, response, status, text):
        """Отказ: JSON с причиной, ни байта архива, временных файлов и занятого права нет."""
        self.assertEqual(response.status_code, status)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertNotIn(b"PK\x03\x04", response.content)
        self.assertNotIn("Content-Disposition", response)
        answer = response.json()
        self.assertIn(text, answer["error"])
        self.assertClean()
        return answer

    def assertClean(self):
        """Во временной папке — только пустой файл блокировки, и она снята."""
        left = sorted(self.tmp.iterdir())
        self.assertTrue(all(item.suffix == ".lock" and item.stat().st_size == 0 for item in left), left)
        with archive._slot():
            pass


class ContentTests(ArchiveWorld):
    def setUp(self):
        super().setUp()
        self.engine = self.use_fake_engine()

    def test_exactly_selected_documents(self):
        shipments = [self.make_shipment(f"{n:05d}") for n in range(1, 6)]
        files = self.files(self.ask(SHIPMENTS, "upd", [shipments[3], shipments[0], shipments[2]]))
        self.assertEqual(list(files), [f"УПД № {number} от 03.12.2026 — ООО _Ромашка_.pdf"
                                       for number in ("00001", "00003", "00004")])
        for name, pdf in files.items():
            number = re.search(r"№ (\d+)", name).group(1)
            self.assertIn(f"<title>УПД № {number} от".encode(), pdf)
        self.assertEqual(self.engine.call_count, 3)

    def test_every_form_equals_single_print(self):
        """Движку уходит та же страница, что при печати из карточки, — для каждой формы."""
        invoice = self.make_invoice()
        auto = self.make_shipment("00010", invoice=invoice)
        manual = self.make_shipment("00011", torg12_basis="Договор № 5\nот 01.11.2026", invoice=invoice)
        blank = self.make_shipment("00012", torg12_basis_blank=True, invoice=invoice, org=self.other_org)
        mixed = self.mixed()                # скидки, дробные количества, разные ставки НДС
        shipments = [auto, manual, blank, mixed]
        for form in SHIPMENT_FORMS:
            with self.subTest(form=form):
                files = self.files(self.ask(SHIPMENTS, form, shipments))
                self.assertEqual(sorted(files.values()), sorted(self.single(form, item) for item in shipments))
                self.assertTrue(all(name.startswith(KIND[form] + " № ") for name in files))
        with self.subTest(form="invoice"):
            invoices = [invoice, self.make_invoice("00058", self.other_org)]
            files = self.files(self.ask(INVOICES, "invoice", invoices))
            self.assertEqual(sorted(files.values()), sorted(self.single("invoice", item) for item in invoices))
            self.assertFalse(any("QR" in name for name in files))

    def test_invoices_with_qr_equal_single_print(self):
        """Счета с QR-кодом: сумма — остаток на момент печати, у оплаченного и требующего сверки кода нет, как при
        печати из карточки. Имя файла обещает QR-код, только если он в счёте есть."""
        self.fill_bank()
        full, part, twin = self.make_invoice("1"), self.make_invoice("2"), self.make_invoice("2", self.other_org)
        paid, unclear = self.make_invoice("3"), self.make_invoice("4")
        self.pay(part, "1000.50")
        self.pay(paid, "3000")
        other = Counterparty.objects.create(name="Чужой плательщик", partner_type=Counterparty.TYPE_CUSTOMER)
        # сейчас такой платёж не записать — старая запись: мимо проверок, обычной выборкой Django
        QuerySet(Payment).filter(pk=self.pay(unclear, "10").pk).update(counterparty=other)
        invoices = [full, part, twin, paid, unclear]
        payloads = []

        def spy(payload, *args, **kwargs):
            payloads.append(re.search(r"\|Sum=(\d+)\|", payload).group(1))
            return f"data:image/png;base64,SUM{payloads[-1]}"

        with mock.patch.object(qr, "qr_data_uri", spy):
            response = self.ask(INVOICES, "invoice_qr", invoices)
            note = unquote(response["X-Archive-Note"])
            files = self.files(response)
            singles = {item.number + item.organization.name: self.client.get(
                reverse(SINGLE["invoice_qr"], args=[item.pk])) for item in invoices}
        self.assertEqual(set(files), {
            "Счёт на оплату с QR-кодом № 1 от 03.12.2026 — ООО _Ромашка_.pdf",
            "Счёт на оплату с QR-кодом № 2 от 03.12.2026 — ООО _Ромашка_.pdf",
            "Счёт на оплату с QR-кодом № 2 от 03.12.2026 — ООО «Василёк».pdf",
            "Счёт на оплату № 3 от 03.12.2026 — ООО _Ромашка_.pdf",
            "Счёт на оплату № 4 от 03.12.2026 — ООО _Ромашка_.pdf"})
        self.assertEqual(sorted(files.values()), sorted(single.content for single in singles.values()))
        amounts = {name.split(" от ")[0].split("№ ")[1] + name[-8:-4]: re.findall(rb"base64,SUM(\d+)", pdf)
                   for name, pdf in files.items()}
        self.assertEqual(amounts, {"1шка_": [b"300000"], "2шка_": [b"199950"], "2лёк»": [b"300000"], "3шка_": [], "4шка_": []})
        self.assertIn("Без QR-кода — 2 из 5", note)
        for item in invoices:           # имя одиночного файла — то же название
            name = unquote(singles[item.number + item.organization.name]["Content-Disposition"].split("filename*=UTF-8''")[1])
            self.assertTrue(any(entry.startswith(name.removesuffix(".pdf") + " — ") for entry in files), name)

    def test_note_only_when_qr_is_missing(self):
        self.fill_bank()
        invoice, other = self.make_invoice("1"), self.make_invoice("2", self.other_org)
        self.assertEqual(self.note(self.ask(INVOICES, "invoice_qr", [invoice, other])), "")
        Organization.objects.filter(pk=self.other_org.pk).update(bik="")
        response = self.ask(INVOICES, "invoice_qr", [invoice, other])
        self.assertIn("Без QR-кода — 1 из 2", unquote(response["X-Archive-Note"]))
        response["X-Archive-Note"].encode("ascii")
        self.assertEqual(sorted("QR" in name for name in self.files(response)), [False, True])
        self.pay(invoice, "3000")
        for url_name, form, item in ((INVOICES, "invoice", invoice), (SHIPMENTS, "upd", self.make_shipment())):
            self.assertEqual(self.note(self.ask(url_name, form, [item])), "")

    def test_document_data_is_kept(self):
        """Сверка не с одиночной печатью, а с самими данными: историческая цена, основание, подпись,
        печать, порядок строк."""
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            self.org.signature.save("s.png", _png(30, 12, lambda d: d.line([(1, 1), (29, 11)], fill=(0, 0, 160, 255))),
                                    save=False)
            self.org.stamp.save("p.png", _png(30, 30, lambda d: d.ellipse([1, 1, 28, 28], outline=(0, 0, 200, 255))),
                                save=False)
            self.org.save()
            shipment = self.make_shipment("7", torg12_basis="Особое основание", lines=[
                (self.glue, "1", "10", "20"), (self.cable, "1", "77.70", "20"), (self.delivery, "1", "5", "20")])
            # карточка товара изменилась после создания документа
            type(self.cable).objects.filter(pk=self.cable.pk).update(sale_price=Decimal("9999.99"))
            pdf, = self.files(self.ask(SHIPMENTS, "torg12", [shipment])).values()
        html = pdf.decode("utf-8")
        self.assertEqual(html.count("data:image/png;base64,"), 2)
        self.assertIn("Особое основание", html)
        self.assertLess(html.index("Клей монтажный"), html.index("Кабель ВВГнг-LS"))
        self.assertIn("77,70", html)
        self.assertNotIn("9999,99", html.replace("\xa0", ""))
        self.assertNotIn("Доставка по городу", html)            # ТОРГ-12 — только товары

    def test_stable_order_by_date(self):
        late = self.make_shipment("1", date=DAY + datetime.timedelta(days=2))
        early = self.make_shipment("2", date=DAY - datetime.timedelta(days=2))
        middle = self.make_shipment("3")
        for chosen in ([late, early, middle], [middle, late, early]):
            names = list(self.files(self.ask(SHIPMENTS, "upd", chosen)))
            self.assertEqual([re.search(r"№ (\d)", name).group(1) for name in names], ["2", "3", "1"])

    def test_repeated_ids_once(self):
        shipment = self.make_shipment()
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", [shipment, shipment, f"0{shipment.pk}"]))), 1)
        # повторы не тратят предел
        with mock.patch.object(archive, "MAX_DOCUMENTS", 1):
            self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", [shipment] * 5))), 1)

    def test_same_numbers_of_organizations_and_historical_duplicates(self):
        first, second = self.make_invoice("00013"), self.make_invoice("00013", self.other_org)
        third = self.make_invoice("00099")
        Invoice.objects.filter(pk=third.pk).update(number="13")
        twin = self.make_invoice("00098")
        Invoice.objects.filter(pk=twin.pk).update(number=" 13")      # исторический повтор внутри организации
        documents = [first, second, third, twin]
        files = self.files(self.ask(INVOICES, "invoice", documents))
        expected = {
            first: "Счёт на оплату № 00013 от 03.12.2026 — ООО _Ромашка_.pdf",
            second: "Счёт на оплату № 00013 от 03.12.2026 — ООО «Василёк».pdf",
            third: f"Счёт на оплату № 13 от 03.12.2026 — ООО _Ромашка_ (id {third.pk}).pdf",
            twin: f"Счёт на оплату № 13 от 03.12.2026 — ООО _Ромашка_ (id {twin.pk}).pdf"}
        self.assertEqual(set(files), set(expected.values()))
        for document, name in expected.items():
            self.assertEqual(files[name], self.single("invoice", document))

    def test_zip_name_and_headers(self):
        response = self.ask(SHIPMENTS, "act", [self.make_shipment(), self.make_shipment("8")])
        header = response["Content-Disposition"]
        header.encode("ascii")
        self.assertTrue(header.startswith("attachment;"))
        self.assertRegex(unquote(header.split("filename*=UTF-8''")[1]),
                         r"^Акты — 2 шт\. — \d\d\.\d\d\.\d{4} \d\d-\d\d\.zip$")
        self.assertIn("no-store", response["Cache-Control"])
        for entry in self.unpack(response).infolist():
            self.assertTrue(entry.flag_bits & 0x800, "имя записано в UTF-8")
            self.assertFalse(entry.is_dir())
            self.assertEqual(entry.external_attr >> 16, 0o644)

    def test_drafts_and_posted_alike(self):
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.customer,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=self.cable, quantity=10, price=800)
        receipt.post()
        posted, draft = self.make_shipment("1"), self.make_shipment("2")
        posted.post()
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "torg12", [posted, draft]))), 2)


class ReadOnlyTests(ArchiveWorld):
    """Архив ничего не записывает: ни при успехе, ни при ошибке, ни при повторе."""

    def snapshot(self):
        return {model._meta.label: sorted(map(repr, model.objects.values_list()))
                for model in django_apps.get_models() if model is not Session}

    def test_no_writes(self):
        engine = self.use_fake_engine()
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.customer,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=self.cable, quantity=10, price=800)
        receipt.post()
        invoice = self.make_invoice()
        posted, draft = self.make_shipment("1", invoice=invoice), self.make_shipment("2", invoice=invoice)
        posted.post()
        before = self.snapshot()
        self.assertTrue(before["inventory.StockMovement"])

        def run(failing=False):
            engine.side_effect = [fake_pdf("первый"), RuntimeError("сбой")] if failing else fake_pdf
            with CaptureQueriesContext(connection) as queries:
                response = self.ask(SHIPMENTS, "torg12", [posted, draft])
                if failing:
                    self.assertEqual(response.status_code, 500)
                else:
                    self.assertEqual(len(self.files(response)), 2)
            return [query["sql"] for query in queries]

        with self.assertLogs("apps.documents.archive", "ERROR"):
            sql = run(failing=True)
        sql += run() + run()                                  # повтор после ошибки и после успеха
        self.assertTrue(sql)
        self.assertEqual([item for item in sql if not item.lstrip("( ").upper().startswith("SELECT")], [])
        self.assertFalse([item for item in sql if "FOR UPDATE" in item.upper()])
        self.assertEqual(self.snapshot(), before)


class RefusalTests(ArchiveWorld):
    def setUp(self):
        super().setUp()
        self.engine = self.use_fake_engine()

    def test_empty_choice(self):
        self.assertRefused(self.client.post(reverse(SHIPMENTS), {"form": "upd"}), 400,
                           "Не выбрано ни одного документа")

    def test_unknown_form(self):
        shipment, invoice = self.make_shipment(), self.make_invoice()
        for form in ("", "invoice", "invoice_qr", "cash_order", "UPD", "upd,act", "../upd"):
            with self.subTest(form=form):
                self.assertRefused(self.ask(SHIPMENTS, form, [shipment]), 400, "Выберите печатную форму")
        self.assertRefused(self.client.post(reverse(SHIPMENTS), {"ids": [shipment.pk]}), 400,
                           "Выберите печатную форму")
        for form in ("upd", "invoice_QR", "torg12", ""):
            self.assertRefused(self.ask(INVOICES, form, [invoice]), 400, "Выберите печатную форму")
        self.engine.assert_not_called()

    def test_bad_ids(self):
        shipment = self.make_shipment()
        for bad in ("²", "abc", "-1", "0", "", "1.5", "1 ", str(2 ** 63), "9" * 5000, "\x00"):
            for ids in ([bad], [shipment.pk, bad]):
                with self.subTest(ids=str(ids)[:30]):
                    self.assertRefused(self.ask(SHIPMENTS, "upd", ids), 400, "некорректный идентификатор")
        self.engine.assert_not_called()

    def test_limit_is_checked_before_any_work(self):
        shipments = [self.make_shipment(f"{n}") for n in range(1, archive.MAX_DOCUMENTS + 2)]
        with CaptureQueriesContext(connection) as queries:
            answer = self.assertRefused(
                self.ask(SHIPMENTS, "upd", shipments), 400,
                f"Выбрано документов: {len(shipments)}, а в одном архиве — не больше {archive.MAX_DOCUMENTS}")
        self.assertIn("Скачайте их частями", answer["error"])
        self.engine.assert_not_called()
        self.assertFalse([query for query in queries if "sales_shipment" in query["sql"]])
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", shipments[:-1]))), archive.MAX_DOCUMENTS)

    def test_missing_document_stops_whole_package(self):
        kept, gone = self.make_shipment("10"), self.make_shipment("11", self.other_org)
        missing = gone.pk
        gone.delete()
        for ids in ([missing], [kept.pk, missing], [kept.pk, 10 ** 9]):
            answer = self.assertRefused(self.ask(SHIPMENTS, "upd", ids), 404, "недоступна")
            self.assertEqual((answer["documents"], answer["more"]), ([], 0))
        self.engine.assert_not_called()

    def test_document_closed_for_user_is_not_described(self):
        """Ограничение на отдельный документ (появится — место ему в PrintForm.documents): ответ —
        как об удалённом, без номера, организации и id."""
        opened, closed = self.make_shipment("10"), self.make_shipment("СЕКРЕТ-11", self.other_org)
        documents = print_views.PrintForm.documents
        with mock.patch.object(print_views.PrintForm, "documents",
                               lambda form, user: documents(form, user).exclude(pk=closed.pk)):
            hidden = self.assertRefused(self.ask(SHIPMENTS, "upd", [opened, closed]), 404, "недоступна")
            self.assertEqual(self.client.get(reverse("print_shipment_upd", args=[closed.pk])).status_code, 404)
        self.engine.assert_not_called()
        self.assertEqual((hidden["documents"], hidden["more"]), ([], 0))
        self.assertNotRegex(hidden["error"], r"\d|СЕКРЕТ|Василёк")
        self.assertEqual(self.assertRefused(self.ask(SHIPMENTS, "upd", [opened, 10 ** 9]), 404, "недоступна"), hidden)

    def test_inapplicable_form(self):
        goods = self.make_shipment("20", lines=[(self.cable, "1", "10", "20")])
        services = self.make_shipment("21", self.other_org, lines=[(self.delivery, "1", "10", "20")])
        both = self.make_shipment("22")
        empty = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                        number="23", date=DAY)
        expected = {                                     # форма: (что не подходит, причина)
            "torg12": ({"21", "23"}, "нет товаров"), "act": ({"20", "23"}, "нет услуг"),
            "upd": ({"23"}, "нет строк"), "sales_receipt": ({"23"}, "нет строк"),
        }
        for form, (numbers, reason) in expected.items():
            with self.subTest(form=form):
                answer = self.assertRefused(self.ask(SHIPMENTS, form, [goods, services, both, empty]), 409, reason)
                self.assertIn(f"«{KIND[form]}» не подходит", answer["error"])
                self.assertEqual({re.match(r"№ (\d+) от 03\.12\.2026 — ", text).group(1)
                                  for text in answer["documents"]}, numbers)
        self.engine.assert_not_called()
        # смешанная отгрузка: акт — только услуги, как при печати из карточки
        pdf, = self.files(self.ask(SHIPMENTS, "act", [both])).values()
        self.assertIn("Доставка по городу", pdf.decode("utf-8"))
        self.assertNotIn("Кабель", pdf.decode("utf-8"))
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                         number="5", date=DAY)
        self.assertRefused(self.ask(INVOICES, "invoice", [self.make_invoice(), invoice]), 409, "нет строк")

    def test_long_list_of_documents_is_cut(self):
        goods = [self.make_shipment(f"{n}", lines=[(self.cable, "1", "10", "20")]) for n in range(1, 9)]
        answer = self.assertRefused(self.ask(SHIPMENTS, "act", goods), 409, "нет услуг")
        self.assertEqual((len(answer["documents"]), answer["more"]), (archive.SHOWN, 3))

    def test_failed_pdf_gives_no_partial_archive(self):
        shipments = [self.make_shipment(f"{n}") for n in (1, 2, 3)]
        for failure in (RuntimeError("внутренняя подробность"), MemoryError(), (b"", "x"), (b"<html>", "x")):
            with self.subTest(failure=str(failure)):
                self.engine.side_effect = [fake_pdf("1"), failure, fake_pdf("3")]
                with self.assertLogs("apps.documents.archive", "ERROR") as logs:
                    answer = self.assertRefused(self.ask(SHIPMENTS, "torg12", shipments), 500,
                                                "Не удалось сформировать PDF")
                self.assertEqual(answer["documents"], ['№ 2 от 03.12.2026 — ООО "Ромашка"'])
                self.assertNotIn("внутренняя", str(answer))                 # подробность — только в журнале
                self.assertIn(f"документа id {shipments[1].pk}", logs.output[0])
                self.assertIn("Traceback", logs.output[0])
        self.engine.side_effect = fake_pdf
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "torg12", shipments))), 3)        # повтор

    def test_document_deleted_or_changed_while_forming(self):
        def during(change):
            def engine(html, base_url=None):
                if "№ 1 от" in html:
                    change()
                return fake_pdf(html, base_url)
            return engine

        def update(**values):
            return lambda: Shipment.objects.filter(pk=second.pk).update(**values)

        for title, change, status, text in (
                ("удалён", lambda: second.delete(), 404, "недоступна"),
                ("номер", update(number="77"), 409, "изменили"),
                ("дата", update(date=DAY + datetime.timedelta(days=1)), 409, "изменили"),
                ("строки", lambda: second.lines.all().delete(), 409, "печатать нечего")):
            with self.subTest(change=title):
                first, second = self.make_shipment("1"), self.make_shipment("2")
                self.engine.side_effect = during(change)
                self.assertRefused(self.ask(SHIPMENTS, "upd", [first, second]), status, text)

    def test_invoice_paid_while_forming(self):
        """Счёт оплатили после того, как имя «с QR-кодом» уже выбрано: архив не создаётся, повтор — без кода."""
        self.fill_bank()
        first, second = self.make_invoice("1"), self.make_invoice("2")

        def engine(html, base_url=None):
            if "№ 1 от" in html:
                self.pay(second, "3000")
            return fake_pdf(html, base_url)

        self.engine.side_effect = engine
        answer = self.assertRefused(self.ask(INVOICES, "invoice_qr", [first, second]), 409, "изменили")
        self.assertEqual(answer["documents"], ['№ 2 от 03.12.2026 — ООО "Ромашка"'])
        self.engine.side_effect = fake_pdf
        names = list(self.files(self.ask(INVOICES, "invoice_qr", [first, second])))
        self.assertEqual(["QR" in name for name in names], [True, False])

    def test_time_limit(self):
        shipments = [self.make_shipment(f"{n}") for n in (1, 2, 3)]
        clock = iter([0, 1, archive.MAX_SECONDS - 1, archive.MAX_SECONDS + 1])
        with mock.patch.object(archive, "time", mock.Mock(monotonic=lambda: next(clock))):
            with self.assertLogs("apps.documents.archive", "WARNING"):
                self.assertRefused(self.ask(SHIPMENTS, "upd", shipments), 503, "готово 2 из 3")
        self.assertEqual(self.engine.call_count, 2)

    def test_size_limit(self):
        shipments = [self.make_shipment(f"{n}") for n in (1, 2, 3)]
        self.engine.side_effect = lambda html, base_url=None: (b"%PDF-" + b"0" * (10 * 1024 * 1024), "fake")
        self.assertRefused(self.ask(SHIPMENTS, "upd", shipments), 413, "больше 25 МБ")
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", shipments[:2]))), 2)

    def test_disk_error(self):
        shipment = self.make_shipment()
        with mock.patch.object(tempfile, "TemporaryFile", side_effect=OSError(28, "No space left on device")):
            with self.assertLogs("apps.documents.views_archive", "ERROR"):
                answer = self.assertRefused(self.ask(SHIPMENTS, "upd", [shipment]), 500, "не удалось записать архив")
        self.assertNotIn("No space", answer["error"])


class ResourceTests(ArchiveWorld):
    def setUp(self):
        super().setUp()
        self.engine = self.use_fake_engine()

    def respond(self, shipment):
        """Ответ, каким его получает сервер: тестовый клиент подменяет в нём файл."""
        request = RequestFactory().post(reverse(SHIPMENTS))
        request.user = self.manager
        data = QueryDict(f"form=upd&ids={shipment.pk}")
        return archive.respond(request, *archive.choose(archive.SHIPMENTS, self.manager, data))

    def test_one_archive_at_a_time_until_sent(self):
        shipment, invoice = self.make_shipment(), self.make_invoice()
        with archive._slot():
            self.assertEqual(self.ask(SHIPMENTS, "upd", [shipment]).status_code, 429)
            self.assertEqual(self.ask(INVOICES, "invoice", [invoice]).status_code, 429)
        self.engine.assert_not_called()
        response = self.ask(SHIPMENTS, "upd", [shipment])          # готов, но ещё не передан
        busy = self.ask(SHIPMENTS, "upd", [shipment])
        self.assertEqual(busy.status_code, 429)
        self.assertIn("формируется другой архив", busy.json()["error"])
        self.unpack(response)
        self.assertClean()
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", [shipment]))), 1)

    def test_broken_transfer_cleans_up(self):
        """Пользователь закрыл соединение: сервер закрывает ответ, не дочитав."""
        self.engine.side_effect = lambda html, base_url=None: (b"%PDF-" + os.urandom(300_000), "fake")
        response = self.respond(self.make_shipment())
        next(iter(response.streaming_content))
        self.assertEqual(self.ask(SHIPMENTS, "upd", [self.make_shipment("2")]).status_code, 429)
        close(response)
        self.assertTrue(response.file_to_stream.closed)
        self.assertClean()
        close(response)                                         # повторное закрытие безвредно
        self.assertClean()

    def test_ready_pdfs_are_not_kept_in_memory(self):
        """Полный архив, 20 PDF по 1 МБ: готовый PDF сразу уходит во временный файл, а не ждёт остальных."""
        self.engine.side_effect = lambda html, base_url=None: (b"%PDF-" + os.urandom(1024 ** 2), "fake")
        shipments = [self.make_shipment(str(number)) for number in range(1, archive.MAX_DOCUMENTS + 1)]
        close(self.respond(shipments[0]))               # шаблоны и модули загружены до замера
        tracemalloc.start()
        try:
            response = self.ask(SHIPMENTS, "upd", shipments)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertGreater(int(response["Content-Length"]), archive.MAX_DOCUMENTS * 1024 ** 2)
        close(response)
        self.assertLess(peak, 8 * 1024 ** 2)
        self.assertClean()

    def test_killed_while_forming_cleans_up(self):
        """Сервер прерывает слишком долгий запрос исключением SystemExit (gunicorn, timeout)."""
        self.engine.side_effect = SystemExit(1)
        with self.assertRaises(SystemExit):
            self.ask(SHIPMENTS, "upd", [self.make_shipment()])
        self.assertClean()

    def test_file_is_ready_for_sendfile(self):
        """gunicorn отдаёт файл системным вызовом: положение в файле и размер берёт у системы."""
        response = self.respond(self.make_shipment())
        descriptor = response.file_to_stream.fileno()
        self.assertEqual(os.lseek(descriptor, 0, os.SEEK_CUR), 0)
        self.assertEqual(os.fstat(descriptor).st_size, int(response["Content-Length"]))
        self.unpack(response)
        self.assertClean()

    def test_pdf_goes_to_temporary_file_outside_media(self):
        media = pathlib.Path(tempfile.mkdtemp(dir=self.tmp.parent))
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        sizes = []

        def engine(html, base_url=None):
            sizes.append(sum(item.stat().st_size for item in self.tmp.iterdir() if item.suffix != ".lock"))
            return b"%PDF-" + b"0" * 2_000_000, "fake"

        self.engine.side_effect = engine
        with override_settings(MEDIA_ROOT=media):
            self.unpack(self.ask(SHIPMENTS, "upd", [self.make_shipment(f"{n}") for n in (1, 2, 3)]))
        self.assertEqual(list(media.iterdir()), [])
        self.assertEqual(len(sizes), 3)
        if os.name == "nt":                                     # на Linux файла в папке нет вовсе
            self.assertGreater(sizes[2], 2_000_000)
        self.assertClean()


class AccessTests(ArchiveWorld):
    def setUp(self):
        super().setUp()
        self.use_fake_engine()

    def test_roles_match_single_print(self):
        shipment, invoice = self.make_shipment(), self.make_invoice()
        for role in [*roles.ALL_ROLES, None]:
            self.client.force_login(self.user(role, f"a-{role}"))
            for url_name, document, forms in ((INVOICES, invoice, INVOICE_FORMS), (SHIPMENTS, shipment, SHIPMENT_FORMS)):
                for form in forms:
                    with self.subTest(role=role, form=form):
                        single = self.client.get(reverse(SINGLE[form], args=[document.pk]), {"fmt": "html"}).status_code
                        response = self.ask(url_name, form, [document])
                        self.assertEqual(response.status_code, single)
                        if single == 200:
                            self.assertEqual(len(self.files(response)), 1)
                        else:
                            self.assertEqual(single, 403)
                            self.assertNotIn(document.number.encode(), response.content)

    def test_form_is_checked_besides_the_list(self):
        """Права проверяет и сама форма: доступ к списку отгрузок его не заменяет."""
        closed = print_views.PrintForm("upd", "УПД", Shipment, [roles.ROLE_ADMIN], "documents/print/upd.html",
                                       print_views._shipment_context)
        section = archive.Section(SHIPMENTS, (archive.Choice(closed, "УПД", "", ""),))
        shipment = self.make_shipment()
        with mock.patch.object(archive, "SHIPMENTS", section):
            self.assertEqual(self.ask(SHIPMENTS, "upd", [shipment]).status_code, 403)

    def test_guest_get_and_csrf(self):
        shipment = self.make_shipment()
        guest = self.ask(SHIPMENTS, "upd", [shipment], client=Client())
        self.assertEqual(guest.status_code, 302)
        self.assertIn(reverse("login"), guest["Location"])
        self.assertEqual(self.client.get(reverse(SHIPMENTS)).status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.manager)
        self.assertEqual(self.ask(SHIPMENTS, "upd", [shipment], client=strict).status_code, 403)

    def test_dialog_in_lists(self):
        for url_name, url, forms, chosen in (("invoice_list", INVOICES, INVOICE_FORMS, ["invoice"]),
                                             ("shipment_list", SHIPMENTS, SHIPMENT_FORMS, [])):
            page = self.client.get(reverse(url_name)).content.decode("utf-8")
            self.assertEqual(page.count('data-bs-target="#archive-dialog"'), 1)
            dialog = page[page.index('id="archive-dialog"'):]
            self.assertIn(f'data-limit="{archive.MAX_DOCUMENTS}"', dialog)
            self.assertIn(f'action="{reverse(url)}"', dialog)
            self.assertEqual(re.findall(r'name="form" id="[^"]+"\s+value="([^"]+)"', dialog), forms)
            # обычный счёт выбран сразу; формы отгрузки равноправны — выбирает пользователь
            self.assertEqual(re.findall(r'value="([^"]+)" data-title="[^"]+" checked>', dialog), chosen)
        self.assertNotIn("archive-dialog", self.client.get(reverse("customer_return_list")).content.decode("utf-8"))


class NamesTests(SimpleTestCase):
    def test_parts(self):
        self.assertEqual(archive_names([("ТОРГ-12 № 00009 от 03.12.2026", "ООО «Ромашка»", 5)]),
                         ["ТОРГ-12 № 00009 от 03.12.2026 — ООО «Ромашка».pdf"])
        self.assertEqual(archive_names([("Акт", "", 5), ("", "", 6)]), ["Акт.pdf", "Документ.pdf"])

    def test_dangerous_values(self):
        for number, organization in (
                ("../../etc/passwd", "..\\..\\windows"), ("C:\\x", "/abs/path"), ("a\x00b\r\n", "\u202egpj.exe"),
                ("CON", "NUL."), ("..", ".."), ("....//", "x" * 300), ("<>:\"|?*", "т\tа\u200bб"),
                ("%2e%2e%2f", "~root")):
            name, = archive_names([(f"УПД № {number} от 03.12.2026", organization, 7)])
            with self.subTest(name=name):
                self.assertTrue(name.startswith("УПД № ") and name.endswith(".pdf"))
                self.assertNotIn("..", name)
                self.assertFalse(set(name) & set('<>:"/\\|?*'))
                self.assertTrue(name.isprintable())
                self.assertEqual(pathlib.PureWindowsPath(name).name, name)
                self.assertEqual(pathlib.PurePosixPath(name).name, name)

    def test_length_keeps_number_date_and_difference(self):
        title = f"Счёт на оплату № {'9' * 32} от 03.12.2026"       # 32 знака — предел поля «Номер»
        names = archive_names([(title, "Ы" * 255, 1), (title, "Ы" * 254 + "Э", 2), (title, "𝔘" * 255, 3)])
        self.assertEqual(len(set(names)), 3)
        for name, pk in zip(names, (1, 2, None)):
            self.assertLessEqual(len(name), MAX_CHARS)
            self.assertLessEqual(len(name.encode("utf-8")), MAX_NAME_BYTES)
            self.assertTrue(name.startswith(title + " — "))
            self.assertEqual("(id " in name, pk is not None)
            if pk:
                self.assertTrue(name.endswith(f" (id {pk}).pdf"))

    def test_collisions(self):
        title = "УПД № {} от 03.12.2026"
        # совпали только после очистки или без учёта регистра (Windows)
        for first, second in (("1/2", "1\\2"), ("аб", "АБ"), ("5", "5\u200b"), ("й", "и\u0306"), ("1", "1")):
            names = archive_names([(title.format(first), "О", 10), (title.format(second), "О", 11),
                                   (title.format("х"), "О", 12)])
            with self.subTest(pair=(first, second)):
                self.assertEqual([name.endswith(f"(id {pk}).pdf") for name, pk in zip(names, (10, 11, 12))],
                                 [True, True, False])
                self.assertEqual(len({name.casefold() for name in names}), 3)
        # имя с id совпало с чужим обычным именем — id получают все
        names = archive_names([(title.format(1), "О", 10), (title.format(1), "О", 11), (title.format(1), "О (id 10)", 12)])
        self.assertEqual(len({name.casefold() for name in names}), 3)
        self.assertTrue(names[2].endswith("О (id 10) (id 12).pdf"))

    def test_suffix_does_not_depend_on_order(self):
        items = [("УПД № 1", "О", 10), ("УПД № 1", "О", 11)]
        self.assertEqual(archive_names(items), archive_names(items[::-1])[::-1])


class RealEngineTests(ArchiveWorld):
    """Настоящий движок (на сервере WeasyPrint, локально Chromium): PDF из архива — те же листы, текст и
    картинки, что при печати из карточки. PDF_TEST_ENGINE требует нужный движок, как в tests_torg12_pages."""

    def content(self, pdf):
        """Листы: текст, размер, число картинок. Целиком PDF не сравнить: в нём время создания."""
        return [(_squeeze(page.extract_text()), tuple(page.mediabox), len(page.images))
                for page in PdfReader(io.BytesIO(pdf)).pages]

    def test_pdf_from_archive_equals_single_print(self):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать PDF")
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        self.org.signature.save("s.png", _png(300, 120, lambda d: d.line(
            [(10, 100), (290, 20)], fill=(20, 40, 160, 255), width=6)), save=False)
        self.org.stamp.save("p.png", _png(300, 300, lambda d: d.ellipse(
            [5, 5, 295, 295], outline=(30, 60, 200, 255), width=8)), save=False)
        self.org.save()
        engines = set()
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.add(engine)
            return pdf, engine

        invoice = self.make_invoice()
        lines = [(self.cable, str(n), "1234.50", "20") for n in range(1, 41)] + [(self.delivery, "1", "500", "none")]
        shipments = [self.make_shipment("00010", invoice=invoice), self.make_shipment("00011", lines=lines)]
        cases = [(SHIPMENTS, form, shipments) for form in SHIPMENT_FORMS] + [
            (INVOICES, form, [invoice]) for form in INVOICE_FORMS]
        with mock.patch.object(print_views, "render_pdf", recording):
            for url_name, form, documents in cases:
                with self.subTest(form=form):
                    files = self.files(self.ask(url_name, form, documents))
                    self.assertEqual(len(files), len(documents))
                    for document, pdf in zip(documents, files.values()):
                        self.assertTrue(pdf.startswith(b"%PDF-"))
                        mine = self.content(pdf)
                        self.assertEqual(mine, self.content(self.single(form, document)))
                        text = "".join(page for page, _, _ in mine)
                        self.assertIn(document.number, text)
                        self.assertIn(_squeeze("Доставка по городу" if form == "act" else "Кабель ВВГнг-LS"), text)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engines, {required})
        print(f"\nАрхив: PDF собран движком {', '.join(sorted(engines))}")
