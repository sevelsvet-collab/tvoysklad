"""Второй пакет обновлений вместе: счёт из отгрузки, нумерация по организациям, ZIP печатных форм, защита счёта —
с расчётом долга и QR-кодом БУХ-А и новой ТОРГ-12. Сценарии А–Ж задания INT-01 (docs/release-document-package-2.md);
сценарий З и узкие экраны — apps/sales/tests_browser_package.py.

Действия — запросами, которые отправил бы браузер: адреса кнопок и поля форм берутся из страниц.
"""
import re
from unittest import mock
from urllib.parse import unquote, urlsplit

from django.db.models import ProtectedError, QuerySet
from django.urls import reverse

from apps.core import roles
from apps.core.models import NumberingSetting, Organization
from apps.finance.models import Payment
from apps.finance.testing import press_payment
from apps.partners.models import Counterparty
from apps.sales.models import Invoice, InvoiceLine, Shipment
from apps.sales.tests_invoice_copy import PageForm, html, texts
from apps.sales.tests_invoice_from_shipment import World
from apps.tasks.testing import accounting_state

from . import qr
from .tests_archive import INVOICES, SHIPMENTS, SINGLE, ArchiveWorld


class ScenarioWorld(ArchiveWorld):
    card, create_action, press, printed_basis = World.card, World.create_action, World.press, World.printed_basis

    def setUp(self):
        super().setUp()
        self.fill_bank()
        self.engine = self.use_fake_engine()

    def make_invoice_from(self, shipment, issue=True):
        """«Создать → Счёт» в карточке отгрузки и «Выставить» в карточке счёта."""
        location = self.press(shipment)["Location"]
        shipment.refresh_from_db()
        invoice = shipment.invoice
        self.assertEqual(urlsplit(location).path, reverse("invoice_edit", args=[invoice.pk]))
        if issue:
            self.client.post(reverse("invoice_post", args=[invoice.pk]))
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)
        return invoice

    def save_card(self, name, document, **changes):
        """Открыть карточку и сохранить форму с правками — поля берутся из страницы."""
        url = reverse(f"{name}_edit", args=[document.pk])
        response = self.client.post(url, {**PageForm(html(self.client.get(url))).values, "action": "save", **changes})
        self.assertEqual(response.status_code, 302, "форма не сохранена")
        document.refresh_from_db()
        return response

    def print_page(self, form, document):
        return html(self.client.get(reverse(SINGLE[form], args=[document.pk]), {"fmt": "html"}))

    def zipped(self, url_name, form, documents):
        """{имя файла: HTML страницы}. Каждый файл — та же страница, что печатается из карточки."""
        files = self.files(self.ask(url_name, form, documents))
        self.assertEqual(sorted(files.values()), sorted(self.single(form, item) for item in documents))
        return {name: pdf.decode("utf-8") for name, pdf in files.items()}


class ScenarioTests(ScenarioWorld):
    def test_a_two_organizations_same_numbers_and_qr_archive(self):
        """А. Раздельная нумерация, счета из отгрузок с одинаковыми номерами, частичная и полная оплата, ZIP с QR."""
        self.assertEqual(NumberingSetting.objects.get(doc_type="invoice").mode, NumberingSetting.MODE_ORGANIZATION)
        Organization.objects.filter(pk=self.other_org.pk).update(bank_account="40702810000000000777")
        first = self.make_invoice_from(self.make_shipment("00021"))
        second = self.make_invoice_from(self.make_shipment("00021", self.other_org))
        self.assertEqual([(item.number, item.organization) for item in (first, second)],
                         [("00001", self.org), ("00001", self.other_org)])
        total = first.total
        self.pay(first, "1000.25")
        self.pay(second, second.total)
        codes = []

        def spy(payload, *args, **kwargs):
            codes.append(payload)
            return f"data:image/png;base64,CODE{len(codes)}"

        with mock.patch.object(qr, "qr_data_uri", spy):
            response = self.ask(INVOICES, "invoice_qr", [first, second])
            note = unquote(response["X-Archive-Note"])
            files = {name: pdf.decode("utf-8") for name, pdf in self.files(response).items()}
        day = f"{first.date:%d.%m.%Y}"
        with_qr = f"Счёт на оплату с QR-кодом № 00001 от {day} — ООО _Ромашка_.pdf"
        without = f"Счёт на оплату № 00001 от {day} — ООО «Василёк».pdf"
        self.assertEqual(set(files), {with_qr, without})
        self.assertIn("Без QR-кода — 1 из 2", note)
        # QR — на остаток и на счёт своей организации, у оплаченного кода нет
        left = int((total - 1000) * 100) - 25
        self.assertTrue(codes)
        for code in codes:
            self.assertIn(f"|Sum={left}|", code)
            self.assertIn("40702810000000000019", code)
            self.assertNotIn("40702810000000000777", code)
        self.assertIn("base64,CODE", files[with_qr])
        self.assertNotIn("base64,CODE", files[without])
        # данные организаций не смешаны
        self.assertIn("40702810000000000777", files[without])
        self.assertNotIn("40702810000000000777", files[with_qr])
        self.assertNotIn("Василёк", files[with_qr])
        self.assertNotIn("Ромашка", files[without])

    def test_b_manual_basis_survives_invoice_and_its_new_number(self):
        """Б. Основание вручную → счёт из отгрузки → другой номер счёта → печать и ZIP."""
        basis = "Договор поставки № 5\nот 01.11.2026"
        shipment, other = self.make_shipment(torg12_basis=basis), self.make_shipment("00010", self.other_org)
        invoice = self.make_invoice_from(shipment, issue=False)
        self.save_card("invoice", invoice, number="777")
        self.assertEqual(invoice.number, "777")
        self.assertEqual(self.printed_basis(shipment), "Договор поставки № 5<br>от 01.11.2026")
        files = self.zipped(SHIPMENTS, "torg12", [shipment, other])
        self.assertEqual(sum("Договор поставки № 5<br>от 01.11.2026" in page for page in files.values()), 1)
        for page in files.values():
            self.assertNotIn("777", re.search(r'class="[^"]*t12-basis".*?</table>', page, re.S).group(0))
        shipment.refresh_from_db()
        self.assertEqual((shipment.torg12_basis, shipment.torg12_basis_blank), (basis, False))

    def test_c_no_basis_does_not_appear_by_itself(self):
        """В. «Не печатать» и отгрузка без основания: счёт, оплата, повторное сохранение основания не добавляют."""
        for number, title, fields in (("00001", "не печатать", {"torg12_basis_blank": True}),
                                      ("00002", "основания не было", {})):
            with self.subTest(title):
                shipment = self.make_shipment(number, **fields)
                invoice = self.make_invoice_from(shipment)
                self.pay(invoice, "10")
                self.save_card("shipment", shipment, comment="Проверено")
                self.save_card("shipment", shipment)
                self.assertEqual((shipment.torg12_basis, shipment.torg12_basis_blank, shipment.invoice),
                                 (None, True, invoice))
                self.assertIsNone(self.printed_basis(shipment))
                page, = self.zipped(SHIPMENTS, "torg12", [shipment]).values()
                self.assertNotIn(f"№ {invoice.number} от", page.split("</title>")[1])
                self.assertIn("Основание:", page)               # поле бланка на месте — для записи от руки

    def test_d_historical_vat(self):
        """Г. Ставки старого счёта не совпадают с нынешними настройками организации: открытие, сохранение, печать
        и ZIP их не меняют; копия — новая продажа, в ней действуют нынешние правила, с предупреждением."""
        invoice = self.make_invoice()
        InvoiceLine.objects.filter(invoice=invoice).update(vat_rate="10")
        invoice.lines.create(product=self.delivery, quantity=1, price=500, vat_rate="0")
        Organization.objects.filter(pk=self.org.pk).update(vat_payer=False, default_vat_rate="none")
        rows = list(invoice.lines.order_by("pk").values())
        printed = self.print_page("invoice", invoice)
        self.assertIn("272,73", printed)                        # 3000 ₽, в том числе НДС 10 %
        self.save_card("invoice", invoice, comment="Архивный")
        self.client.post(reverse("invoice_post", args=[invoice.pk]))
        self.assertEqual(list(invoice.lines.order_by("pk").values()), rows)
        page, = self.zipped(INVOICES, "invoice", [invoice]).values()
        self.assertEqual(page.split("</title>")[1], printed.split("</title>")[1])
        source = reverse("invoice_copy", args=[invoice.pk])
        form = self.client.get(source)
        self.assertIn("ставки в строках станут «Без НДС»", html(form))
        self.client.post(source, {**PageForm(html(form)).values, "action": "save"})
        copy = Invoice.objects.exclude(pk=invoice.pk).get()
        self.assertEqual(set(copy.lines.values_list("vat_rate", flat=True)), {"none"})
        self.assertEqual(list(invoice.lines.order_by("pk").values()), rows)

    def test_e_linked_invoice_is_kept_with_all_links(self):
        """Д. Счёт с платежом и отгрузкой: удаление и возврат в черновики отклонены, учёт не изменился. Настоящая
        одновременность — apps/sales/tests_invoice_links_concurrency.py (PostgreSQL)."""
        self.org.allow_negative_stock = True
        self.org.save()
        shipment = self.make_shipment()
        invoice = self.make_invoice_from(shipment)
        self.client.post(reverse("shipment_post", args=[shipment.pk]))
        shipment.refresh_from_db()
        self.assertTrue(shipment.is_posted)
        payment = self.pay(invoice, "100")
        before = accounting_state()
        other = self.client_class()
        other.force_login(self.user(roles.ROLE_MANAGER, "второй"))
        for client in (self.client, other):
            for url, data in ((reverse("invoice_delete", args=[invoice.pk]), {}),
                              (reverse("invoice_bulk_delete"), {"ids": [invoice.pk]}),
                              (reverse("invoice_unpost", args=[invoice.pk]), {})):
                self.assertIn(payment.number, texts(client.post(url, data)))
        for delete in (invoice.delete, Invoice.objects.filter(pk=invoice.pk).delete,
                       QuerySet(Invoice).filter(pk=invoice.pk).delete):
            with self.assertRaises(ProtectedError):
                delete()
        self.assertEqual(accounting_state(), before)

    def test_f_unclear_debt_is_the_same_everywhere(self):
        """Е. «Требуется сверка»: ни QR-кода, ни суммы — в печати, ZIP и форме платежа."""
        invoice = self.make_invoice_from(self.make_shipment())
        stranger = Counterparty.objects.create(name="Чужой плательщик", partner_type=Counterparty.TYPE_CUSTOMER)
        QuerySet(Payment).filter(pk=self.pay(invoice, "10").pk).update(counterparty=stranger)       # старая запись
        single = self.print_page("invoice_qr", invoice)
        self.assertNotIn("data:image", single)
        response = self.ask(INVOICES, "invoice_qr", [invoice])
        self.assertIn("нужна сверка", unquote(response["X-Archive-Note"]))
        (name, pdf), = self.files(response).items()
        self.assertNotIn("QR", name)
        self.assertEqual(pdf.decode("utf-8").split("</title>")[1], single.split("</title>")[1])
        before = Payment.objects.count()
        self.assertIn("требуется сверка", texts(press_payment(self.client, invoice)))
        self.assertEqual(Payment.objects.count(), before)
        form = self.client.get(reverse("payment_create_in"), {"invoice": invoice.pk})
        self.assertFalse(form.context["form"]["amount"].value())
        self.assertContains(self.client.get(reverse("invoice_edit", args=[invoice.pk])), "Требуется сверка")

    def test_g_keeper_sees_shipment_but_not_invoices(self):
        """Ж. Кладовщик: отгрузка открыта, счета закрыты — кнопки, прямые адреса, архив, подмена идентификатора."""
        shipment = self.make_shipment(lines=[(self.cable, "1", "4321.09", "20")])
        invoice = self.make_invoice_from(self.make_shipment("00010", lines=[(self.cable, "1", "8765.43", "20")]))
        linked = Shipment.objects.get(invoice=invoice)
        self.client.force_login(self.user(roles.ROLE_STOREKEEPER))
        for document in (shipment, linked):
            page = html(self.card(document))
            self.assertNotIn(reverse("shipment_to_invoice", args=[document.pk]), page)
            self.assertNotIn("Открыть счёт", page)
        # номер и дата связанного счёта в блоке «Основание» — прежнее поведение (решение владельца 10.12, TECH-14)
        before = accounting_state()
        for method, url in (("post", reverse("shipment_to_invoice", args=[shipment.pk])),
                            ("post", reverse("shipment_to_invoice", args=[linked.pk])),
                            ("get", reverse("invoice_edit", args=[invoice.pk])), ("get", reverse("invoice_list")),
                            ("get", reverse("invoice_copy", args=[invoice.pk])),
                            ("get", reverse(SINGLE["invoice"], args=[invoice.pk])),
                            ("get", reverse(SINGLE["invoice_qr"], args=[invoice.pk]))):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 403, url)
            self.assertNotIn("8 765,43", html(response).replace("\xa0", " "))
        self.engine.reset_mock()
        for form in ("invoice", "invoice_qr"):
            response = self.ask(INVOICES, form, [invoice])
            self.assertEqual(response.status_code, 403)
            self.assertNotIn(b"PK\x03\x04", response.content)
            self.assertRefused(self.ask(SHIPMENTS, form, [invoice]), 400, "Выберите печатную форму")
        # идентификатор счёта в разделе отгрузок — это отгрузка с таким номером записи или ничего
        Shipment.objects.filter(pk=invoice.pk + 5000).delete()
        answer = self.assertRefused(self.ask(SHIPMENTS, "upd", [shipment.pk, invoice.pk + 5000]), 404, "недоступна")
        self.assertNotIn(str(invoice.number), str(answer))
        self.engine.assert_not_called()
        self.assertEqual(accounting_state(), before)
        # свои формы кладовщику доступны — как из карточки
        self.assertEqual(len(self.files(self.ask(SHIPMENTS, "upd", [shipment, linked]))), 2)

    def test_role_taken_away_before_archive(self):
        """Права проверяются при запросе, а не при показе окна: роль сняли — архива нет."""
        invoice = self.make_invoice()
        self.assertContains(self.client.get(reverse("invoice_list")), 'id="archive-dialog"')
        self.manager.groups.clear()
        response = self.ask(INVOICES, "invoice", [invoice])
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(invoice.number, html(response))
        self.engine.assert_not_called()

    def test_free_line_of_old_shipment(self):
        """Старая отгрузка с нулевой ценой: печать и ZIP работают, черновик счёта создаётся, выставить его нельзя."""
        shipment = self.make_shipment(lines=[(self.cable, "1", "100", "20"), (self.glue, "1", "0", "20")])
        QuerySet(Shipment).filter(pk=shipment.pk).update(status="posted")
        invoice = self.make_invoice_from(shipment, issue=False)
        response = self.client.post(reverse("invoice_post", args=[invoice.pk]))
        self.assertIn("нельзя выставить счёт", texts(response))
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.lines.count()), (Invoice.STATUS_DRAFT, 2))
        self.zipped(SHIPMENTS, "torg12", [shipment])
        self.zipped(INVOICES, "invoice", [invoice])
