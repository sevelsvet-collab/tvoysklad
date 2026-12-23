"""Правила строк документов (apps/core/line_rules.py): недопустимые значения, нулевая стоимость, ставка НДС.

Формы отправляются так, как их отправил бы браузер: поля берутся из разметки страницы (PageForm).
"""
import re
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from apps.core import line_rules
from apps.core.models import User
from apps.inventory.models import StockAdjustment, StockMovement, Transfer
from apps.inventory.services import StockError
from apps.reports.accounting.testing import Data, change, raw
from apps.reports.accounting.world import KINDS

from .models import Invoice, Shipment
from .tests_invoice_copy import PageForm, html

ALL = ("invoice", "shipment", "receipt", "customer_return", "supplier_return")
SALES = ("invoice", "shipment")


class LinesWorld(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.data = Data()
        change(cls.data.org, allow_negative_stock=True, is_default=True)
        change(cls.data.warehouse, is_default=True)
        cls.payer = cls.data.organization(name="Вымышленный Юг", vat_payer=True, default_vat_rate="20",
                                          allow_negative_stock=True)
        cls.boss = User.objects.create_superuser("lines-boss", password="pass12345")

    def setUp(self):
        self.client.force_login(self.boss)

    def doc(self, kind, *lines, posted=False, **fields):
        """Документ с записанными мимо проверок строками: (товар, количество, цена, скидка, ставка)."""
        return self.data.document(kind, *(lines or [(self.data.service, 1, 100)]), posted=posted, **fields)

    def url(self, kind, doc=None):
        return reverse(f"{kind}_edit", args=[doc.pk]) if doc else reverse(f"{kind}_create")

    def page(self, kind, doc=None):
        response = self.client.get(self.url(kind, doc))
        self.assertEqual(response.status_code, 200)
        return PageForm(html(response)).values

    def save(self, kind, doc=None, action="save", **values):
        """Открыть страницу, изменить поля и нажать кнопку. «lines_0_price» — поле «lines-0-price»."""
        data = self.page(kind, doc)
        data.update({name.replace("_", "-", 2) if name.startswith("lines_") else name: str(value)
                     for name, value in values.items()}, action=action)
        return self.client.post(self.url(kind, doc), data)

    def new(self, kind, line, action="save", **header):
        """Новый документ с одной строкой: line — {поле: значение}."""
        data = self.page(kind)
        party = "customer" if kind in ("invoice", "shipment", "customer_return") else "supplier"
        data.update({"organization": self.data.org.pk, "warehouse": self.data.warehouse.pk,
                     party: getattr(self.data, party).pk, "lines-TOTAL_FORMS": "1"})
        line = {"product": self.data.service.pk, "quantity": "1", "price": "100", "discount": "0",
                "vat_rate": "none", "serial_numbers": ""} | line
        data.update({f"lines-0-{name}": value for name, value in line.items()})
        data.update(header, action=action)
        return self.client.post(self.url(kind), {k: "" if v is None else str(v) for k, v in data.items()})

    def values(self, doc):
        return [(line.product_id, line.quantity, line.price, line.discount, line.vat_rate, line.total)
                for line in type(doc).objects.get(pk=doc.pk).lines.order_by("pk")]

    def texts(self, response):
        return " ".join(str(message) for message in response.wsgi_request._messages._queued_messages)

    def status(self, doc):
        return type(doc).objects.get(pk=doc.pk).status


BAD_VALUES = {
    "отрицательная цена": ({"price": "-5"}, "Цена не может быть отрицательной"),
    "отрицательное количество": ({"quantity": "-1"}, "Количество должно быть больше нуля"),
    "нулевое количество": ({"quantity": "0"}, "Количество должно быть больше нуля"),
    "пустое количество": ({"quantity": ""}, "Введите количество"),
    "отрицательная скидка": ({"discount": "-10"}, "Скидка не может быть отрицательной"),
    "скидка больше 100": ({"discount": "100.001"}, "Скидка не может быть больше 100 %"),
    "пустая цена": ({"price": ""}, "Введите цену"),
    "не число": ({"price": "сто"}, "Цена:"),
    "бесконечность": ({"quantity": "Infinity"}, "Количество:"),
    "лишние знаки цены": ({"price": "1.005"}, "Цена:"),
    "лишние знаки количества": ({"quantity": "0.0001"}, "Количество:"),
    "лишние знаки скидки": ({"discount": "1.0001"}, "Скидка, %:"),
    "слишком большая цена": ({"price": "1" + "0" * 15}, "Цена:"),
}


class ValueTests(LinesWorld):
    def test_new_document_with_a_bad_line_is_not_created(self):
        for kind in ALL:
            model = KINDS[kind].model
            for name, (line, text) in BAD_VALUES.items():
                with self.subTest(kind=kind, case=name):
                    response = self.new(kind, line, comment="введённый комментарий")
                    self.assertEqual(response.status_code, 200)
                    page = html(response)
                    self.assertIn(text, page)
                    self.assertIn("исправьте строку 1", page)
                    self.assertIn("введённый комментарий", page)
                    for field, value in line.items():               # введённое осталось в форме
                        self.assertEqual(PageForm(page).values[f"lines-0-{field}"], value)
                    self.assertFalse(model.objects.exists())

    def test_saved_document_keeps_its_line_when_refused(self):
        for kind in ALL:
            for posted in (True, False):
                doc = self.doc(kind, (self.data.service, 2, 100), posted=posted)
                before = self.values(doc)
                response = self.save(kind, doc, comment="не запишется", lines_0_price="-1")
                self.assertContains(response, "Цена не может быть отрицательной")
                self.assertEqual(self.values(doc), before)
                self.assertNotEqual(type(doc).objects.get(pk=doc.pk).comment, "не запишется")

    def test_only_the_bad_rows_are_named(self):
        """Номера — как на странице: удалённые и пустые строки не считаются."""
        service = self.data.service
        doc = self.doc("invoice", (service, 1, 10), (service, 1, 20), (service, 1, 30), (service, 1, 40))
        response = self.save("invoice", doc, **{"lines_0_DELETE": "on", "lines_1_price": "-1", "lines_3_quantity": "0"})
        self.assertEqual(response.context["line_error_rows"], [1, 3])
        self.assertContains(response, "исправьте строки 1, 3")

    def test_old_bad_line_does_not_stop_the_comment(self):
        """Недопустимое значение записано раньше: комментарий сохраняется, строка — как была."""
        for kind in ALL:
            doc = self.doc(kind, (self.data.service, 1, 100, 150))
            before = self.values(doc)
            self.assertEqual(self.save(kind, doc, comment="новый").status_code, 302, kind)
            self.assertEqual(self.values(doc), before)
            self.assertEqual(type(doc).objects.get(pk=doc.pk).comment, "новый")

    def test_direct_posting_checks_every_kind_of_document(self):
        for kind in ALL:
            for line in ((self.data.service, 0, 1), (self.data.service, -1, 1), (self.data.service, 1, -1),
                         (self.data.service, 1, 1, -1), (self.data.service, 1, 1, 101)):
                doc = self.doc(kind, line)
                with self.assertRaises(line_rules.LinesRefused):
                    type(doc).objects.get(pk=doc.pk).post()
                self.assertEqual(self.status(doc), "draft")
        header = dict(organization=self.data.org, number="1")
        for doc in (StockAdjustment.objects.create(kind="income", warehouse=self.data.warehouse, **header),
                    Transfer.objects.create(warehouse_from=self.data.warehouse, warehouse_to=self.data.warehouse,
                                            **header)):
            doc.lines.create(product=self.data.goods, quantity=-1)
            with self.assertRaises(StockError):
                doc.post()
        self.assertFalse(StockMovement.objects.exists())

    def test_admin_checks_values_too(self):
        doc = self.doc("invoice")
        url = reverse("admin:sales_invoice_change", args=[doc.pk])
        form = self.client.get(url).context["inline_admin_formsets"][0].formset
        line = doc.lines.get()
        data = {"organization": doc.organization_id, "warehouse": doc.warehouse_id, "customer": doc.customer_id,
                "number": doc.number, "date": "10.06.2025", "time": "12:00", "comment": "",
                f"{form.prefix}-TOTAL_FORMS": 1, f"{form.prefix}-INITIAL_FORMS": 1, f"{form.prefix}-0-id": line.pk,
                f"{form.prefix}-0-invoice": doc.pk, f"{form.prefix}-0-product": line.product_id,
                f"{form.prefix}-0-quantity": "-3", f"{form.prefix}-0-price": "1", f"{form.prefix}-0-discount": "0",
                f"{form.prefix}-0-vat_rate": "none"}
        response = self.client.post(url, data)
        self.assertContains(response, "Количество должно быть больше нуля")
        self.assertEqual(doc.lines.get().quantity, 1)


FREE = {
    "цена 0": ({"price": "0"}, "Цена 0 ₽"),
    "скидка 100 %": ({"discount": "100"}, "Скидка 100 %"),
    "0 после округления": ({"quantity": "0.001", "price": "4.99"}, "после округления"),
    "0 после скидки": ({"price": "0.10", "discount": "99"}, "после округления"),
}


class FreeLineTests(LinesWorld):
    def test_draft_is_saved_but_not_posted(self):
        for kind in SALES:
            for name, (line, text) in FREE.items():
                with self.subTest(kind=kind, case=name):
                    model = KINDS[kind].model
                    model.objects.all().delete()
                    response = self.new(kind, line, action="save_post", comment="введено")
                    # проводить нечего — не записано ничего: ни черновика, ни номера; введённое — на странице
                    self.assertEqual((response.status_code, model.objects.count()), (200, 0))
                    self.assertEqual(response.context["line_error_rows"], [1])
                    self.assertContains(response, text)
                    self.assertContains(response, "введено")
                    self.assertContains(response, "Счёт не выставлен" if kind == "invoice" else "Отгрузка не проведена")
                    self.assertEqual(self.new(kind, line, comment="введено").status_code, 302)      # черновиком — можно
                    doc = model.objects.get()
                    self.assertEqual((doc.status, doc.comment, doc.lines.count()), ("draft", "введено", 1))
                    response = self.save(kind, doc, action="save_post", comment="правка")           # строка не менялась
                    self.assertEqual((response.status_code, response.context["line_error_rows"]), (200, [1]))
                    self.assertEqual(model.objects.get().comment, "введено")
                    response = self.client.post(reverse(f"{kind}_post", args=[doc.pk]))     # прямой запрос
                    self.assertIn("строка 1", self.texts(response))
                    self.assertEqual(self.status(doc), "draft")
                    with self.assertRaises(StockError):                                     # из кода
                        model.objects.get(pk=doc.pk).post()
        self.assertFalse(StockMovement.objects.exists())

    def test_one_free_line_among_many_is_named(self):
        goods, service = self.data.goods, self.data.service
        for kind in SALES:
            doc = self.doc(kind, (goods, 1, 100), (service, 1, 0), (goods, 1, 50), (service, 2, 10, 100))
            text = self.texts(self.client.post(reverse(f"{kind}_post", args=[doc.pk])))
            self.assertIn(f"строка 2 «{service.name}»", text)
            self.assertIn("строка 4", text)
            self.assertNotIn("строка 1", text)
            self.assertNotIn("строка 3", text)

    def test_one_kopeck_is_not_free(self):
        for kind in SALES:
            doc = self.doc(kind, (self.data.service, 1, "0.01"), (self.data.service, "0.001", 6))
            self.client.post(reverse(f"{kind}_post", args=[doc.pk]))
            self.assertNotEqual(self.status(doc), "draft")

    def test_other_documents_may_have_zero_price(self):
        for kind in ("receipt", "customer_return", "supplier_return"):
            if kind == "supplier_return":
                self.doc("receipt", (self.data.goods, 5, 0))
            doc = self.doc(kind, (self.data.service, 1, 0))
            type(doc).objects.get(pk=doc.pk).post()
            self.assertEqual(self.status(doc), "posted", kind)

    def test_old_posted_document_is_opened_printed_and_edited(self):
        """Проведённый раньше документ с нулевой ценой: просмотр, печать и нестоимостные поля — как были."""
        prints = {"invoice": ("print_invoice_payment",), "shipment": (
            "print_shipment_torg12", "print_shipment_act", "print_shipment_upd", "print_shipment_sales_receipt")}
        for kind in SALES:
            doc = self.doc(kind, (self.data.service, 1, 0, 0, "20"), (self.data.service, 2, 70, 100, "10"),
                           posted=True, org=self.payer)
            before, status = self.values(doc), self.status(doc)
            for name in prints[kind]:
                self.assertEqual(self.client.get(reverse(name, args=[doc.pk]) + "?fmt=html").status_code, 200)
            self.assertEqual(self.save(kind, doc, comment="исправлен комментарий").status_code, 302)
            self.assertEqual((self.values(doc), self.status(doc)), (before, status))
            self.assertEqual(type(doc).objects.get(pk=doc.pk).comment, "исправлен комментарий")

    def test_posted_document_does_not_take_new_free_lines(self):
        for kind in SALES:
            for name, (line, text) in FREE.items():
                with self.subTest(kind=kind, case=name):
                    doc = self.doc(kind, (self.data.service, 1, 100), (self.data.service, 1, 0), posted=True)
                    before = self.values(doc)
                    response = self.save(kind, doc, comment="введено",
                                         **{f"lines_0_{field}": value for field, value in line.items()})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.context["line_error_rows"], [1])          # старая строка 2 не названа
                    self.assertContains(response, text)
                    self.assertContains(response, "введено")
                    self.assertEqual(self.values(doc), before)

    def test_changed_old_free_line_needs_a_price(self):
        doc = self.doc("shipment", (self.data.service, 1, 0), posted=True)
        self.assertEqual(self.save("shipment", doc, lines_0_quantity="2").status_code, 200)
        self.assertEqual(self.save("shipment", doc, lines_0_quantity="2", lines_0_price="50").status_code, 302)
        self.assertEqual(self.values(doc)[0][1:3], (2, 50))

    def test_code_cannot_put_a_free_line_into_a_posted_document(self):
        for kind in SALES:
            doc = self.doc(kind, posted=True)
            doc = type(doc).objects.get(pk=doc.pk)
            before = self.values(doc)
            with self.assertRaises(line_rules.LinesRefused), doc.editing():
                doc.lines.create(product=self.data.service, quantity=1, price=0)
            self.assertEqual(self.values(doc), before)

    def test_reposting_without_changes_is_allowed(self):
        """Перепроведение старых документов (исправление истории, смена организации) правило не останавливает."""
        doc = self.doc("shipment", (self.data.service, 1, 0), posted=True)
        doc = Shipment.objects.get(pk=doc.pk)
        doc.post()
        doc.change_organization(self.payer)
        self.assertEqual((self.status(doc), self.values(doc)[0][2]), ("posted", 0))

    def test_copy_and_shipment_of_an_old_invoice(self):
        source = self.doc("invoice", (self.data.service, 1, 0), (self.data.service, 1, 10), posted=True)
        page = self.client.get(reverse("invoice_copy", args=[source.pk]))
        self.assertContains(page, "Строка 1: цена 0 ₽")
        response = self.client.post(reverse("invoice_to_shipment", args=[source.pk]))
        self.assertIn("Нулевая стоимость: строка 1", self.texts(response))
        shipment = Shipment.objects.get()
        self.assertEqual([line[2] for line in self.values(shipment)], [0, 10])
        with self.assertRaises(StockError):
            shipment.post()

    def test_page_tells_the_script_what_is_forbidden(self):
        """Подсветку на странице делает doc-lines.js (браузерные тесты); разметка говорит ему, что запрещено."""
        self.assertContains(self.client.get(self.url("invoice")), 'data-free-action="выставить счёт"')
        self.assertContains(self.client.get(self.url("shipment")), 'data-free-action="провести отгрузку"')
        for kind in ("receipt", "customer_return", "supplier_return"):
            self.assertNotContains(self.client.get(self.url(kind)), "data-free-action")


class VatTests(LinesWorld):
    """VAT-P0-1: сохранённая ставка НДС не меняется молча."""

    def old(self, kind, posted=False, **fields):
        service = self.data.service
        return self.doc(kind, (service, 1, 120, 0, "20"), (service, 3, "33.33", "33.333", "10"),
                        (service, 1, 50, 0, "0"), (service, 1, 70, 5, "none"), posted=posted, **fields)

    def test_comment_does_not_touch_the_lines(self):
        for kind in ALL:
            for posted in (True, False):
                with self.subTest(kind=kind, posted=posted):
                    doc = self.old(kind, posted)
                    before = self.values(doc)
                    for comment in ("первый", "второй"):                    # повторное открытие и сохранение
                        response = self.save(kind, doc, comment=comment)
                        self.assertEqual(response.status_code, 302)
                        self.assertNotIn("НДС", self.texts(response))
                        self.assertEqual(self.values(doc), before)
                    self.assertEqual(type(doc).objects.get(pk=doc.pk).comment, "второй")

    def test_changed_line_keeps_its_rate_and_others_too(self):
        for kind in ALL:
            doc = self.old(kind)
            before = self.values(doc)
            self.save(kind, doc, lines_0_quantity="2")
            after = self.values(doc)
            self.assertEqual((after[0][1], after[0][4]), (2, "20"), kind)
            self.assertEqual(after[1:], before[1:])

    def test_new_line_and_replaced_product_go_without_vat_and_old_lines_stay(self):
        other = self.data.product(item_type="service", vat_rate="20")
        for kind in ALL:
            doc = self.old(kind)
            before = self.values(doc)
            data = self.page(kind, doc)
            data.update({"lines-TOTAL_FORMS": "5", "lines-1-product": other.pk, "lines-4-product": other.pk,
                         "lines-4-id": "", "lines-4-quantity": "1", "lines-4-price": "10", "lines-4-discount": "0",
                         "lines-4-vat_rate": "20", "lines-4-serial_numbers": "", "action": "save"})
            response = self.client.post(self.url(kind, doc), data)
            self.assertEqual(response.status_code, 302, kind)
            after = self.values(doc)
            self.assertEqual([line[4] for line in after], ["20", "none", "0", "none", "none"], kind)
            self.assertEqual([after[i] for i in (0, 2, 3)], [before[i] for i in (0, 2, 3)])
            self.assertIn("Ставка НДС в строках 2, 5 заменена на «Без НДС»", self.texts(response))

    def test_rate_is_not_changed_to_another_one(self):
        for kind in ALL:
            doc = self.old(kind)
            before = self.values(doc)
            for index, rate in ((0, "10"), (2, "20"), (3, "20")):
                response = self.save(kind, doc, comment="введено", **{f"lines_{index}_vat_rate": rate})
                self.assertContains(response, "оставьте прежнюю ставку")
                self.assertContains(response, "введено")
                self.assertEqual(self.values(doc), before)
            self.assertEqual(self.save(kind, doc, lines_0_vat_rate="none").status_code, 302)     # явный выбор
            self.assertEqual(self.values(doc)[0][4], "none")

    def test_organization_without_vat_is_refused_until_rates_are_chosen(self):
        for kind in ALL:
            doc = self.old(kind, org=self.payer)
            before = self.values(doc)
            response = self.save(kind, doc, organization=self.data.org.pk)
            self.assertEqual(response.status_code, 200, kind)
            self.assertEqual(response.context["line_error_rows"], [1, 2, 3])
            self.assertEqual((self.values(doc), type(doc).objects.get(pk=doc.pk).organization), (before, self.payer))
            rates = {f"lines_{index}_vat_rate": "none" for index in range(3)}
            self.assertEqual(self.save(kind, doc, organization=self.data.org.pk, **rates).status_code, 302)
            self.assertEqual({line[4] for line in self.values(doc)}, {"none"})

    def test_print_notes_speak_of_the_stored_shipment(self):
        """Смена организации отклонена — предупреждение «Перед печатью» по-прежнему о записанной отгрузке."""
        doc = self.old("shipment", org=self.payer)
        response = self.save("shipment", doc, organization=self.data.org.pk)
        self.assertEqual(response.status_code, 200)
        note, = response.context["print_notes"]
        self.assertIn("со статусом 1", note)
        self.assertNotIn("не плательщик", note)

    def test_payer_keeps_every_rate(self):
        for kind in ALL:
            doc = self.old(kind, org=self.payer)
            self.save(kind, doc, comment="к", lines_3_vat_rate="20", lines_0_vat_rate="0")
            self.assertEqual([line[4] for line in self.values(doc)], ["0", "10", "0", "20"])

    def test_new_document_of_organization_without_vat(self):
        for kind in ALL:
            for rate, warned in (("20", True), ("0", True), ("none", False)):
                response = self.new(kind, {"vat_rate": rate})
                doc = KINDS[kind].model.objects.latest("pk")
                self.assertEqual(doc.lines.get().vat_rate, "none")
                self.assertEqual("заменена на «Без НДС»" in self.texts(response), warned, (kind, rate))

    def test_zero_rate_differs_from_no_vat(self):
        doc = self.old("invoice", posted=True)
        self.save("invoice", doc, comment="к")
        self.assertEqual([line[4] for line in self.values(doc)][2:], ["0", "none"])

    def test_shipment_from_an_old_invoice_keeps_rates_and_warns(self):
        source = self.old("invoice", posted=True)
        response = self.client.post(reverse("invoice_to_shipment", args=[source.pk]))
        shipment = Shipment.objects.get()
        self.assertEqual(self.values(shipment), self.values(source))
        self.assertIn("Программа их не меняла", self.texts(response))
        self.save("shipment", shipment, comment="к")
        self.assertEqual(self.values(shipment), self.values(source))
        fresh = self.doc("invoice", org=self.payer, posted=True)
        self.assertNotIn("НДС", self.texts(self.client.post(reverse("invoice_to_shipment", args=[fresh.pk]))))

    def test_copy_of_an_old_invoice_goes_without_vat_openly(self):
        source = self.old("invoice", posted=True)
        before = self.values(source)
        page = self.client.get(reverse("invoice_copy", args=[source.pk]))
        self.assertContains(page, "сейчас не выставляет НДС")
        data = PageForm(html(page)).values
        response = self.client.post(reverse("invoice_copy", args=[source.pk]), {**data, "action": "save"})
        self.assertEqual(response.status_code, 302)
        copy = Invoice.objects.latest("pk")
        self.assertEqual({line[4] for line in self.values(copy)}, {"none"})
        self.assertEqual([line[1:4] for line in self.values(copy)], [line[1:4] for line in before])
        self.assertEqual(self.values(source), before)

    def test_setting_of_the_organization_does_not_rewrite_documents(self):
        doc = self.old("shipment", posted=True, org=self.payer)
        before = self.values(doc)
        change(self.payer, vat_payer=False, default_vat_rate="none")
        self.save("shipment", doc, comment="к")
        self.assertEqual(self.values(doc), before)


class ConcurrentStatusTests(LinesWorld):
    def test_form_opened_for_a_draft_does_not_break_an_issued_invoice(self):
        """Счёт выставили, пока форма была открыта: статус остаётся, бесплатная строка не проходит."""
        doc = self.doc("invoice")
        page = self.page("invoice", doc)
        Invoice.objects.get(pk=doc.pk).post()
        self.client.post(self.url("invoice", doc), {**page, "comment": "к", "action": "save"})
        self.assertEqual((self.status(doc), Invoice.objects.get(pk=doc.pk).comment), ("issued", "к"))
        before = self.values(doc)
        self.client.post(self.url("invoice", doc), {**page, "lines-0-price": "0", "action": "save"})
        self.assertEqual(self.values(doc), before)

    def test_status_comes_from_the_database_inside_editing(self):
        doc = self.doc("invoice")
        stale = Invoice.objects.get(pk=doc.pk)
        Invoice.objects.get(pk=doc.pk).post()
        with self.assertRaises(line_rules.LinesRefused), stale.editing() as issued:
            self.assertTrue(issued)
            stale.save()
            raw(KINDS["invoice"].lines, invoice=stale, product=self.data.service, quantity=1, price=0, vat_rate="none")
        self.assertEqual((self.status(doc), len(self.values(doc))), ("issued", 1))


class DiscountStorageTests(LinesWorld):
    def test_total_is_what_the_rules_see(self):
        self.assertIsNone(line_rules.free_problem(D("1"), D("0.01"), D("0")))
        self.assertIsNotNone(line_rules.free_problem(D("0.5"), D("0.01"), D("0")))


class EmptyDocumentTests(LinesWorld):
    """Без позиций счёт не выставляется, отгрузка не проводится. Черновик сохранить можно (решение владельца 23.12.2026)."""

    NEEDS = {"invoice": "Чтобы выставить счёт, добавьте хотя бы одну позицию с указанной стоимостью",
             "shipment": "Для проведения документа добавьте хотя бы одну позицию с указанной стоимостью"}

    def empty(self, kind, posted=False):
        doc = self.doc(kind, posted=posted)
        doc.lines.all()._raw_delete("default")          # мимо защиты: так выглядит документ прежней версии
        return doc

    def assertRefusedPage(self, response, kind):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.NEEDS[kind])
        self.assertContains(response, 'id="lines-error"')
        self.assertContains(response, "введённый комментарий")

    def test_empty_draft_is_saved(self):
        for kind in SALES:
            response = self.new(kind, {"product": ""}, comment="пока без товара")
            self.assertEqual(response.status_code, 302)
            doc = KINDS[kind].model.objects.get()
            self.assertEqual((doc.status, doc.comment, doc.lines.count()), ("draft", "пока без товара", 0))
            self.assertEqual(self.save(kind, doc, comment="ещё правка").status_code, 302)
            self.assertEqual(self.client.get(self.url(kind, doc)).status_code, 200)

    def test_new_empty_document_is_not_created_by_posting(self):
        for kind in SALES:
            response = self.new(kind, {"product": ""}, action="save_post", comment="введённый комментарий")
            self.assertRefusedPage(response, kind)
            self.assertFalse(KINDS[kind].model.objects.exists())
        self.assertFalse(StockMovement.objects.exists())

    def test_button_and_code_refuse(self):
        for kind in SALES:
            doc = self.empty(kind)
            response = self.client.post(reverse(f"{kind}_post", args=[doc.pk]))
            self.assertIn(self.NEEDS[kind], self.texts(response))
            self.assertTrue(response["Location"].endswith("#doc-lines"), response["Location"])     # к таблице позиций
            self.assertEqual(self.status(doc), "draft")
            with self.assertRaises(StockError):
                type(doc).objects.get(pk=doc.pk).post()
            self.assertEqual(self.status(doc), "draft")
        self.assertFalse(StockMovement.objects.exists())

    def test_deleted_rows_are_not_positions(self):
        """Последняя строка отмечена на удаление: проводить нечего, и сама строка остаётся."""
        for kind in SALES:
            doc = self.doc(kind)
            response = self.save(kind, doc, action="save_post", lines_0_DELETE="on", comment="введённый комментарий")
            self.assertRefusedPage(response, kind)
            self.assertEqual((self.status(doc), doc.lines.count(), type(doc).objects.get(pk=doc.pk).comment),
                             ("draft", 1, doc.comment))

    def test_blank_rows_are_ignored_next_to_a_real_one(self):
        for kind in SALES:
            data = self.page(kind)
            data.update({"organization": self.data.org.pk, "warehouse": self.data.warehouse.pk,
                         "customer": self.data.customer.pk, "action": "save_post", "lines-TOTAL_FORMS": 3,
                         "lines-0-product": "", "lines-1-product": self.data.service.pk, "lines-1-quantity": "1",
                         "lines-1-price": "10", "lines-1-discount": "0", "lines-1-vat_rate": "none",
                         "lines-2-product": ""})
            self.assertEqual(self.client.post(self.url(kind), data).status_code, 302)
            doc = KINDS[kind].model.objects.get()
            self.assertEqual((doc.lines.count(), doc.is_posted), (1, True))

    def test_a_real_row_does_not_hide_a_free_one(self):
        for kind in SALES:
            doc = self.doc(kind, (self.data.service, 1, 100), (self.data.service, 1, 0))
            response = self.save(kind, doc, action="save_post")
            self.assertEqual((response.status_code, response.context["line_error_rows"]), (200, [2]))
            self.assertEqual(self.status(doc), "draft")

    def test_one_real_position_is_enough(self):
        for kind in SALES:
            line = {"product": self.data.service.pk, "quantity": "1", "price": "0.01"}
            self.assertEqual(self.new(kind, line, action="save_post").status_code, 302)
            self.assertTrue(KINDS[kind].model.objects.get().is_posted)

    def test_posted_document_keeps_at_least_one_position(self):
        """Удалить последнюю строку проведённого документа нельзя: страницей, запросом и кодом."""
        for kind in SALES:
            doc = self.doc(kind, posted=True)
            before = self.values(doc)
            response = self.save(kind, doc, lines_0_DELETE="on", comment="введённый комментарий")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "должна остаться хотя бы одна позиция")
            self.assertContains(response, "введённый комментарий")
            with self.assertRaises(StockError):
                loaded = type(doc).objects.get(pk=doc.pk)
                with loaded.editing():
                    loaded.lines.all().delete()
            self.assertEqual((self.values(doc), type(doc).objects.get(pk=doc.pk).is_posted), (before, True))

    def test_old_empty_posted_document_is_not_blocked(self):
        for kind in SALES:
            doc = self.empty(kind, posted=True)
            self.assertEqual(self.save(kind, doc, comment="исправлен комментарий").status_code, 302)
            stored = type(doc).objects.get(pk=doc.pk)
            self.assertEqual((stored.comment, stored.is_posted), ("исправлен комментарий", True))
        stored.change_organization(self.payer)              # перепроведение без правки строк
        self.assertTrue(type(stored).objects.get(pk=stored.pk).is_posted)

    def test_warning_before_unposting(self):
        """Старый документ потом не провести без исправления — об этом сказано до снятия с проведения."""
        for kind in SALES:
            for doc, text in ((self.empty(kind, posted=True), "нет ни одной позиции"),
                              (self.doc(kind, (self.data.service, 1, 0), posted=True), "нулев")):
                page = self.client.get(self.url(kind, doc))
                self.assertContains(page, 'id="unpost-warning"')
                note = page.context["unpost_warning"]
                self.assertIn(text, note)
                self.assertIn("только после исправления", note)
                button = re.search(r'<button[^>]*_?unpost/[^>]*>', page.content.decode())[0]
                self.assertIn("data-confirm=", button)
            good = self.client.get(self.url(kind, self.doc(kind, posted=True)))
            self.assertNotContains(good, 'id="unpost-warning"')
            self.assertNotIn("data-confirm", re.search(r'<button[^>]*_?unpost/[^>]*>', good.content.decode())[0])

    def test_shipment_made_from_an_empty_invoice(self):
        source = self.empty("invoice", posted=True)
        response = self.client.post(reverse("invoice_to_shipment", args=[source.pk]))
        self.assertIn("нет ни одной позиции", self.texts(response))
        with self.assertRaises(StockError):
            Shipment.objects.get().post()

    def test_copy_of_an_empty_invoice_is_a_draft(self):
        source = self.empty("invoice", posted=True)
        data = PageForm(html(self.client.get(reverse("invoice_copy", args=[source.pk])))).values
        self.client.post(reverse("invoice_copy", args=[source.pk]), data | {"action": "save_post"})
        copy = Invoice.objects.exclude(pk=source.pk).get()
        self.assertEqual((copy.status, copy.lines.count()), ("draft", 0))

    def test_other_documents_are_posted_without_lines_as_before(self):
        for kind in ("receipt", "customer_return", "supplier_return"):
            doc = self.empty(kind)
            type(doc).objects.get(pk=doc.pk).post()
            self.assertEqual(self.status(doc), "posted", kind)
