"""Дополнительные реквизиты ТОРГ-12: упаковка и масса по строкам, транспортная накладная, доверенность.

Всё необязательно. Запись — отдельно от документа: проведение, движения, суммы и строки не меняются. В печати
значения проверяются по графам готового PDF, как в apps/documents/tests_torg12_form.py.
"""
import datetime
from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.core import roles
from apps.core.constants import DOC_DRAFT, DOC_POSTED
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.documents.tests_torg12_form import TOTAL, Torg12World
from apps.inventory.models import StockMovement
from apps.purchases.models import Receipt

from .models import Invoice, Shipment, Torg12Details, Torg12LineDetails

DAY = datetime.date(2026, 12, 3)
HEADER = {"waybill_number": "ТН-15", "waybill_date": "2026-12-02", "proxy_number": "41", "proxy_date": "2026-12-01",
          "proxy_issued_by": "ООО «Покупатель»", "proxy_issued_to": "водителю Образцову О. О.",
          "attachment_sheets": "2", "certificate_sheets": "1", "net_mass": "", "gross_mass": ""}


def post_data(shipment, header=None, rows=()):
    """Запрос раздела: поля накладной и по каждой строке — (вид упаковки, в одном месте, мест, брутто)."""
    data = {"form_name": "torg12_details", **{f"t12-{name}": "" for name in HEADER},
            **{f"t12-{name}": value for name, value in (header or {}).items()}}
    goods = [line for line in shipment.lines.order_by("pk") if not line.product.is_service]
    for index, line in enumerate(goods):
        values = rows[index] if index < len(rows) else ("", "", "", "")
        for name, value in zip(("package_kind", "units_per_place", "places", "gross_mass"), values):
            data[f"t12-{line.pk}-{line.product_id}-{name}"] = value
    return data


class DetailsWorld(Torg12World):
    def setUp(self):
        super().setUp()
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.customer,
                                         date=DAY - datetime.timedelta(days=1))
        for product in (self.toy, self.glue):
            receipt.lines.create(product=product, quantity=1000, price=10)
        receipt.post()

    def two(self):
        return self.shipment([(self.toy, "38", "288", "0", "none"), (self.glue, "12.5", "100", "0", "20")])

    def url(self, shipment):
        return reverse("shipment_edit", args=[shipment.pk])

    def save(self, shipment, header=None, rows=(), fetch=False):
        return self.client.post(self.url(shipment), post_data(shipment, header, rows),
                                headers={"X-Requested-With": "fetch"} if fetch else None)

    def snapshot(self, shipment):
        """Всё, что относится к учёту: документ, строки, движения."""
        return (Shipment.objects.filter(pk=shipment.pk).values().get(), list(shipment.lines.order_by("pk").values()),
                list(StockMovement.objects.order_by("pk").values()))


class PrintTests(DetailsWorld):
    def test_every_value_stands_in_its_graph(self):
        shipment = self.two()
        self.assertRedirects(self.save(shipment, HEADER, [("коробка", "19", "2", "20.5"), ("ведро", "6.25", "3", "14")]),
                             self.url(shipment))
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                first, second, total = (self.graphs(sheets, name) for name in ("Игрушка мягкая", "Клей монтажный", TOTAL))
                self.assertEqual([first[n] for n in range(6, 11)], ["коробка", "19", "2", "20,500", "38"])
                self.assertEqual([second[n] for n in range(6, 11)], ["ведро", "6,250", "3", "14", "12,500"])
                self.assertEqual((total[8], total[9], total[10]), ("5", "34,500", "38 шт 12,500 кг"))
                self.assert_clean(sheets)
        page = self.print_html(shipment)
        for name, value in {
                "places": "Пять", "gross": "Тридцать четыре кг 500 г", "gross-box": "34,500", "net": "", "net-box": "",
                "attachments": "Двух", "certificates": "Одном", "records": "Два", "waybill-number": "ТН-15",
                "waybill-date": "02.12.2026", "proxy-number": "41", "proxy-date": "«01» декабря 2026 года,",
                "proxy-people": "ООО «Покупатель», водителю Образцову О. О."}.items():
            self.assertEqual(self.field(page, name), value, name)

    def test_partly_filled_lines_give_no_totals(self):
        shipment = self.two()
        self.save(shipment, None, [("коробка", "", "2", "20.5")])
        sheets = self.sheets(shipment)
        self.assertEqual([self.graphs(sheets, "Игрушка мягкая")[n] for n in range(6, 10)], ["коробка", "", "2", "20,500"])
        self.assertEqual([self.graphs(sheets, TOTAL)[n] for n in (8, 9)], ["", ""])
        page = self.print_html(shipment)
        self.assertEqual([self.field(page, name) for name in ("places", "gross", "gross-box")], [""] * 3)

    def test_masses_of_the_whole_document(self):
        shipment = self.two()
        self.save(shipment, {"net_mass": "1 200,25", "gross_mass": "1250"})
        page = self.print_html(shipment)
        self.assertEqual([self.field(page, name) for name in ("net", "net-box", "gross", "gross-box")],
                         ["Одна тысяча двести кг 250 г", "1 200,250", "Одна тысяча двести пятьдесят кг", "1 250"])
        self.assertEqual(self.graphs(self.sheets(shipment), TOTAL)[9], "1 250")

    def test_details_of_replaced_product_are_not_printed(self):
        shipment = self.control()
        self.save(shipment, None, [("коробка", "19", "2", "20")])
        line = shipment.lines.get()
        line.product = self.cable
        line.save()
        row = self.graphs(self.sheets(shipment), "Кабель ВВГнг")
        self.assertEqual([row[n] for n in (6, 7, 8, 9)], [""] * 4)
        self.assertContains(self.client.get(self.url(shipment)), "Товар в строке заменён")
        self.save(shipment, None, [("бухта", "38", "1", "")])
        saved = Torg12LineDetails.objects.get()
        self.assertEqual((saved.product, saved.package_kind, saved.gross_mass), (self.cable, "бухта", None))

    def test_deleted_line_does_not_pass_its_packing_on(self):
        """Строку удалили и добавили новую: соседняя сохраняет свои сведения, новая — без сведений."""
        shipment = self.two()
        self.save(shipment, None, [("коробка", "19", "2", "20.5"), ("ведро", "6.25", "3", "14")])
        shipment.lines.filter(product=self.toy).delete()
        shipment.lines.create(product=self.cable, quantity=38, price=288, vat_rate="none")
        shipment.lines.create(product=self.toy, quantity=38, price=288, vat_rate="none")
        sheets = self.sheets(shipment)
        packing = {name: [self.graphs(sheets, name)[n] for n in (6, 7, 8, 9)]
                   for name in ("Клей монтажный", "Кабель ВВГнг", "Игрушка мягкая")}
        self.assertEqual(packing, {"Клей монтажный": ["ведро", "6,250", "3", "14"], "Кабель ВВГнг": [""] * 4,
                                   "Игрушка мягкая": [""] * 4})

    def test_long_values_do_not_break_the_form(self):
        shipment = self.control()
        header = {**HEADER, "waybill_number": "ТН-2026/12-000015", "proxy_number": "ЦБ-00000041",
                  "proxy_issued_by": "Общество с ограниченной ответственностью «Торгово-производственная компания»",
                  "proxy_issued_to": "водителю-экспедитору Константинопольскому-Преображенскому Александру Владимировичу"}
        self.save(shipment, header, [("ящик деревянный решётчатый", "19", "1200", "12345.678")])
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                row = self.graphs(sheets, "Игрушка мягкая")
                self.assertEqual((row[8], row[9]), ("1 200", "12 345,678"))
                self.assert_clean(sheets)

    def test_mass_of_the_whole_document_alone_fits_its_graph(self):
        """Строки не заполнены, указана только общая масса: графа 9 — нужной ширины и без сведений по строкам."""
        shipment = self.control()
        self.save(shipment, {"gross_mass": "12345.678"})
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                self.assertEqual(self.graphs(sheets, TOTAL)[9], "12 345,678")
                self.assert_clean(sheets)


class SaveTests(DetailsWorld):
    def test_posted_document_is_not_reposted(self):
        shipment = self.two()
        shipment.post()
        before = self.snapshot(shipment)
        self.save(shipment, HEADER, [("коробка", "19", "2", "20")])
        self.assertEqual(self.snapshot(shipment), before)
        self.assertEqual((Torg12Details.objects.count(), Torg12LineDetails.objects.count()), (1, 1))

    def test_details_survive_unposting_posting_and_saving_the_document(self):
        shipment = self.two()
        self.save(shipment, HEADER, [("коробка", "19", "2", "20"), ("ведро", "", "1", "")])
        before = list(Torg12Details.objects.values()), list(Torg12LineDetails.objects.order_by("pk").values())
        for name in ("shipment_post", "shipment_unpost", "shipment_post"):
            self.client.post(reverse(name, args=[shipment.pk]))
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).status, DOC_POSTED)
        lines = list(shipment.lines.order_by("pk"))
        data = {"organization": self.org.pk, "warehouse": self.wh.pk, "customer": self.customer.pk, "number": "00009",
                "date": "2026-12-03", "time": "10:00", "comment": "правка", "action": "save",
                "lines-TOTAL_FORMS": "2", "lines-INITIAL_FORMS": "2", "lines-MIN_NUM_FORMS": "0",
                "lines-MAX_NUM_FORMS": "1000"}
        for index, line in enumerate(lines):
            data.update({f"lines-{index}-id": line.pk, f"lines-{index}-product": line.product_id,
                         f"lines-{index}-quantity": "20" if index == 0 else line.quantity,
                         f"lines-{index}-price": line.price, f"lines-{index}-discount": "0",
                         f"lines-{index}-vat_rate": line.vat_rate, f"lines-{index}-serial_numbers": ""})
        self.assertRedirects(self.client.post(self.url(shipment), data), self.url(shipment))
        self.assertEqual(shipment.lines.order_by("pk").first().quantity, Decimal("20"))
        self.assertEqual((list(Torg12Details.objects.values()), list(Torg12LineDetails.objects.order_by("pk").values())),
                         before)
        card = self.client.get(self.url(shipment))
        self.assertContains(card, "Заполнено для количества 38, сейчас 20")
        self.assertContains(card, "количество изменилось — проверьте")

    def test_nothing_filled_leaves_no_records_and_clearing_removes_them(self):
        shipment = self.two()
        self.save(shipment)
        self.assertEqual((Torg12Details.objects.count(), Torg12LineDetails.objects.count()), (0, 0))
        self.save(shipment, HEADER, [("коробка", "", "", "")])
        self.save(shipment)
        self.assertEqual((Torg12Details.objects.count(), Torg12LineDetails.objects.count()), (0, 0))

    def test_fields_absent_in_the_request_are_kept(self):
        """Строку добавили в другой вкладке: старая страница о ней не знает и её сведения не стирает."""
        shipment = self.two()
        self.save(shipment, None, [("коробка", "", "", ""), ("ведро", "", "", "")])
        first = shipment.lines.order_by("pk").first()
        data = {name: value for name, value in post_data(shipment).items() if not name.startswith(f"t12-{first.pk}-")}
        self.client.post(self.url(shipment), data)
        self.assertEqual(list(Torg12LineDetails.objects.values_list("package_kind", flat=True)), ["коробка"])

    def test_deleting_line_or_document_removes_details(self):
        shipment = self.two()
        self.save(shipment, HEADER, [("коробка", "", "", ""), ("ведро", "", "", "")])
        shipment.lines.filter(product=self.glue).delete()
        self.assertEqual(Torg12LineDetails.objects.count(), 1)
        self.client.post(reverse("shipment_delete", args=[shipment.pk]))
        self.assertEqual((Shipment.objects.count(), Torg12Details.objects.count(), Torg12LineDetails.objects.count()),
                         (0, 0, 0))

    def test_shipment_from_invoice_starts_empty(self):
        self.invoice.lines.create(product=self.toy, quantity=2, price=100)
        self.client.post(reverse("invoice_to_shipment", args=[self.invoice.pk]))
        shipment = Shipment.objects.get()
        self.assertEqual((shipment.status, Torg12Details.objects.count(), Torg12LineDetails.objects.count()),
                         (DOC_DRAFT, 0, 0))
        self.assertEqual(self.client.get(self.url(shipment)).status_code, 200)

    def test_errors(self):
        shipment = self.two()
        for header, rows, text in (
                ({"net_mass": "12", "gross_mass": "10"}, (), "Масса нетто больше массы брутто"),
                ({"gross_mass": "50"}, [("", "", "", "20"), ("", "", "", "14,5")], "По строкам получается 34,5 кг"),
                ({}, [("", "", "-1", "")], "больше либо равно 0"),
                ({}, [("", "0", "", "")], "Введите число больше нуля"),
                ({}, [("", "", "1,5", "")], "Введите целое число"),
                ({"gross_mass": "много"}, (), "Введите число")):
            with self.subTest(text):
                response = self.save(shipment, header, rows, fetch=True)
                self.assertEqual(response.status_code, 422)
                self.assertContains(response, text, status_code=422)
                self.assertNotContains(response, "<html", status_code=422)
        self.assertEqual((Torg12Details.objects.count(), Torg12LineDetails.objects.count()), (0, 0))
        page = self.save(shipment, {"net_mass": "12", "gross_mass": "10"})       # без JavaScript — вся карточка
        self.assertContains(page, 'id="torg12-details" open')
        self.assertContains(page, 'value="12"')

    def test_same_roles_as_the_card(self):
        shipment = self.two()
        for role, allowed in ((roles.ROLE_ADMIN, True), (roles.ROLE_STOREKEEPER, True), (roles.ROLE_ACCOUNTANT, None)):
            self.client.force_login(self.user(role))
            card = self.client.get(self.url(shipment)).status_code == 200
            if allowed is not None:
                self.assertEqual(card, allowed)
            status = self.save(shipment, HEADER, fetch=True).status_code
            self.assertEqual(status == 200, card, role)
        self.client.logout()
        self.assertEqual(self.save(shipment, fetch=True).status_code, 302)


class CardTests(DetailsWorld):
    def test_section_is_closed_and_outside_the_document_form(self):
        """Раздел закрыт; его поля не входят в форму документа — число полей в ней ограничено (1000)."""
        shipment = self.shipment([(self.toy, "1", "10", "0", "none"), (self.delivery, "1", "10", "0", "none")])
        page = self.client.get(self.url(shipment)).content.decode()
        self.assertIn('<details id="torg12-details">', page)
        document_form = page.split('id="doc-form"', 1)[1].split("</form>", 1)[0]
        self.assertNotIn('name="t12-', document_form)
        section = page.split('id="torg12-details"', 1)[1].split("</details>", 1)[0]
        self.assertIn("Игрушка мягкая", section)
        self.assertNotIn("Доставка по городу", section, "услуги в ТОРГ-12 не печатаются")
        self.assertNotIn("required", section)

    def test_new_document_has_no_section(self):
        self.assertNotContains(self.client.get(reverse("shipment_create")), "torg12-details")


class MigrationTests(TransactionTestCase):
    BEFORE, AFTER = [("sales", "0010_shipment_torg12_basis")], [("sales", "0011_torg12_details")]

    def migrate(self, target):
        MigrationExecutor(connection).migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_documents_survive_forward_and_back(self):
        old = self.migrate(self.BEFORE)
        unit = old.get_model("catalog", "Unit").objects.create(name="шт")
        product = old.get_model("catalog", "Product").objects.create(name="Товар", unit=unit)
        shipment = old.get_model("sales", "Shipment").objects.create(
            organization=old.get_model("core", "Organization").objects.create(name="Орг"),
            warehouse=old.get_model("core", "Warehouse").objects.create(name="Склад"),
            customer=old.get_model("partners", "Counterparty").objects.create(name="Покупатель"),
            number="00009", date=DAY, status=DOC_POSTED)
        old.get_model("sales", "ShipmentLine").objects.create(shipment=shipment, product=product, quantity=38, price=288)

        def rows(apps):
            return [list(apps.get_model("sales", name).objects.values()) for name in ("Shipment", "ShipmentLine")]

        before = rows(old)
        new = self.migrate(self.AFTER)
        self.assertEqual(rows(new), before)
        self.assertEqual(new.get_model("sales", "Torg12Details").objects.count(), 0)
        new.get_model("sales", "Torg12Details").objects.create(shipment_id=shipment.pk, proxy_number="41")
        self.assertEqual(rows(self.migrate(self.BEFORE)), before)


@tag("browser")
class DetailsBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        toy = Product.objects.create(name="Игрушка", unit=self.unit)
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.party,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=toy, quantity=100, price=10)
        receipt.post()
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party, number="1", date=DAY)
        self.shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                                invoice=invoice, number="00009", date=DAY)
        self.line = self.shipment.lines.create(product=toy, quantity=38, price=288, vat_rate="none")
        self.shipment.post()
        self.open("shipment_edit", self.shipment.pk)
        self.section = self.page.locator("#torg12-details")

    def cell(self, name):
        return self.section.locator(f"[name='t12-{self.line.pk}-{self.line.product_id}-{name}']")

    def save_details(self):
        self.section.get_by_role("button", name="Сохранить реквизиты").click()

    def test_details_are_saved_without_losing_unsaved_document_edits(self):
        page = self.page
        self.assertFalse(self.cell("places").is_visible(), "раздел должен быть закрыт")
        page.fill("#id_comment", "ещё не сохранено")
        self.section.locator("summary").click()
        self.cell("package_kind").fill("коробка")
        self.cell("places").fill("2")
        self.cell("gross_mass").fill("12,5")
        self.section.locator("[name='t12-proxy_number']").fill("41")
        self.save_details()
        self.section.get_by_text("Реквизиты сохранены").wait_for()
        self.assertEqual(page.input_value("#id_comment"), "ещё не сохранено")
        self.assertEqual(self.cell("gross_mass").input_value(), "12,5")
        saved = Torg12LineDetails.objects.get()
        self.assertEqual((saved.package_kind, saved.places, saved.gross_mass), ("коробка", 2, Decimal("12.5")))
        self.assertEqual(Torg12Details.objects.get().proxy_number, "41")
        # защита несохранённых изменений отгрузки продолжает работать
        page.get_by_role("link", name="Закрыть", exact=True).first.click()
        page.locator("#unsavedModal").get_by_text("Несохранённые изменения").wait_for()
        self.assertEqual(self.js_errors, [])

    def test_document_is_not_saved_over_unsaved_details(self):
        page = self.page
        self.section.locator("summary").click()
        self.cell("places").fill("2")
        self.section.locator("summary").click()
        page.locator("#doc-form button[name=action][value=save]").click()
        self.section.get_by_text("Здесь есть несохранённые изменения").wait_for()
        self.assertEqual(self.cell("places").input_value(), "2")
        self.section.get_by_role("button", name="Отменить изменения").click()
        with page.expect_navigation():
            page.locator("#doc-form button[name=action][value=save]").click()
        page.get_by_text("сохранён и перепроведён").wait_for()
        self.assertEqual(Torg12LineDetails.objects.count(), 0)
        self.assertEqual(self.js_errors, [])

    def test_error_is_shown_in_place_and_value_kept(self):
        self.section.locator("summary").click()
        self.section.locator("[name='t12-net_mass']").fill("12")
        self.section.locator("[name='t12-gross_mass']").fill("10")
        self.save_details()
        self.section.get_by_text("Масса нетто больше массы брутто").wait_for()
        self.assertEqual(self.section.locator("[name='t12-net_mass']").input_value(), "12")
        self.section.locator("[name='t12-gross_mass']").fill("13")
        self.save_details()
        self.section.get_by_text("Реквизиты сохранены").wait_for()
        self.assertEqual(Torg12Details.objects.get().gross_mass, Decimal("13"))

    def test_section_does_not_widen_the_page(self):
        page = self.page
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 800})
            before = page.evaluate("document.documentElement.scrollWidth")
            table = page.locator(".lines-body").evaluate("e => e.closest('table').scrollWidth")
            self.section.evaluate("e => { e.open = true; }")
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), max(before, width))
            self.assertEqual(page.locator(".lines-body").evaluate("e => e.closest('table').scrollWidth"), table)
            self.section.evaluate("e => { e.open = false; }")
