"""Графа 11 ТОРГ-12: фактическая цена единицы — без НДС и после скидки. Проверяются все денежные графы.

Правило: у цены столько знаков после запятой (не меньше двух), чтобы «количество × цена» с округлением до копеек
давало сумму графы 12. Подбирается только показ цены — сумма, НДС и итог строки остаются как в отгрузке.
Значения графы читаются из готового PDF по её номеру, как в tests_torg12_form.
"""
import random
from decimal import ROUND_HALF_UP, Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from apps.catalog.models import Product
from apps.core.constants import DOC_POSTED, VAT_RATES, line_total, vat_amount
from apps.core.models import Organization
from apps.finance.models import Payment
from apps.inventory.models import StockMovement
from apps.sales.models import Shipment, Torg12Details, Torg12LineDetails

from . import pdf_testing
from .tests_sales_receipt import DAY
from .tests_torg12_form import TOTAL, FormReader, Torg12World
from .torg12 import PRICE_DIGITS, unit_price

CENT = Decimal("0.01")


def number(text):
    """«1 190 476,183» → Decimal."""
    return Decimal(text.replace(" ", "").replace(",", "."))


def row(quantity, price, discount="0", vat="none"):
    """Строка печати с теми же суммами, что считает отгрузка."""
    quantity, price, discount = Decimal(quantity), Decimal(price), Decimal(discount)
    total = line_total(quantity, price, discount)
    return {"quantity": quantity, "price": price, "discount": discount, "vat_code": vat,
            "total_without_vat": total - vat_amount(total, vat)}


class PriceRuleTests(SimpleTestCase):
    def test_examples(self):
        for args, expected in (
                (("38", "288"), "288.00"),                          # без скидки и НДС — цена отгрузки
                (("3", "99.99", "33.333", "20"), "55.55"),          # пример владельца
                (("3", "100", "0", "20"), "83.333"),                # 250 : 3 — двух знаков мало: 83,33 × 3 = 249,99
                (("1000", "100", "0", "20"), "83.33333"),
                (("0.125", "99.99"), "99.99"),                      # 12,50 : 0,125 = 100 — но цена была 99,99
                (("0.5", "100", "0", "20"), "83.34"),               # 41,67 : 0,5
                (("5", "80", "100", "20"), "0.00"),                 # скидка 100 %
                (("0", "50", "0", "20"), "41.67")):                 # нулевое количество не делит на ноль
            with self.subTest(args):
                self.assertEqual(str(unit_price(row(*args))), expected)

    def test_quantity_by_price_gives_the_sum(self):
        """Случайные строки, количество до миллиона: сходится всегда, а с меньшим числом знаков — уже нет."""
        rnd = random.Random(12)
        for _ in range(4000):
            whole = rnd.choice((1, 10, 1000, 100000, 1000000))
            quantity = (Decimal(rnd.randint(1, whole)) if rnd.random() < 0.6
                        else Decimal(rnd.randint(1, min(whole, 1000) * 1000)) / 1000)
            line = row(quantity, Decimal(rnd.randint(1, rnd.choice((500, 50000, 5000000)))) / 100,
                       rnd.choice(("0", "5", "10", "33.333", "7.125")), rnd.choice(list(VAT_RATES)))
            price, amount = unit_price(line), line["total_without_vat"]
            with self.subTest(line=line, price=price):
                self.assertEqual(line_total(quantity, price), amount)
                digits = -price.as_tuple().exponent
                self.assertTrue(2 <= digits <= PRICE_DIGITS)
                for fewer in range(2, digits):
                    shorter = (amount / quantity).quantize(Decimal(1).scaleb(-fewer), rounding=ROUND_HALF_UP)
                    self.assertNotEqual(line_total(quantity, shorter), amount, f"хватило бы {fewer} знаков")
                if not line["discount"] and not VAT_RATES[line["vat_code"]]:
                    self.assertEqual(str(price), str(line["price"].quantize(CENT)), "цена отгрузки изменена")

    def test_huge_quantity_keeps_the_sum_and_stops_at_the_limit(self):
        """Больше миллиона единиц: знаков не больше предела, расхождение — копейки, сумма строки прежняя."""
        line = row("84604450", "1.31", "0", "20")
        price = unit_price(line)
        self.assertEqual((str(price), line["total_without_vat"]), ("1.09166667", Decimal("92359857.92")))
        self.assertLess(abs(line_total(line["quantity"], price) - line["total_without_vat"]), 1)


class PriceGraphTests(Torg12World):
    """Денежные графы готового PDF — на вымышленных строках, покрывающих скидки, НДС и округление."""

    def money_graphs(self, sheets, name):
        found = self.graphs(sheets, name)
        return [found[graph] for graph in range(10, 16)]

    def product(self, name, unit=None):
        return Product.objects.create(name=name, unit=unit or self.pcs)

    def check(self, lines, wide=False):
        """lines: (наименование, строка отгрузки, [графы 10–15]). Кроме самих значений — то, что посчитает
        покупатель: графа 10 × графа 11 = графа 12, графа 12 + графа 14 = графа 15, суммы строк = итогу."""
        shipment = self.shipment([(self.product(name), *values) for name, values, _expected in lines])
        before = list(shipment.lines.order_by("pk").values())
        sheets = self.sheets(shipment, wide=wide)
        printed = []
        for name, _values, expected in lines:
            with self.subTest(name, wide=wide):
                graphs = self.money_graphs(sheets, name)
                self.assertEqual(graphs, expected)
                quantity, price, amount, _rate, vat, total = graphs
                self.assertEqual((number(quantity) * number(price)).quantize(CENT, rounding=ROUND_HALF_UP), number(amount))
                self.assertEqual(number(amount) + number(vat), number(total))
                cell = pdf_testing.numbered_cells(sheets, name, 15)[11]
                self.assertEqual(pdf_testing.whole_in_cell(sheets, cell, price), "", "цена не помещается в графу 11")
                printed.append([number(value) for value in (amount, vat, total)])
        totals = self.graphs(sheets, TOTAL)
        self.assertEqual([number(totals[graph]) for graph in (12, 14, 15)], [sum(column) for column in zip(*printed)])
        self.assertEqual(totals[11], "Х")
        self.assertEqual(number(totals[15]), shipment.total)
        self.assert_clean(sheets)
        self.assertEqual(list(shipment.lines.order_by("pk").values()), before)
        return sheets

    def test_owner_example_with_discount(self):
        """3 × 99,99 со скидкой: было 99,99 в графе 11 при сумме 166,65."""
        for wide in (False, True):
            self.check([("Лампа", ("3", "99.99", "33.333", "20"), ["3", "55,55", "166,65", "20%", "33,33", "199,98"])], wide)

    def test_discounts(self):
        self.check([
            ("Без налога", ("7", "145.50", "10", "none"), ["7", "130,95", "916,65", "Без НДС", "0,00", "916,65"]),
            ("С налогом", ("4", "250", "15", "20"), ["4", "177,083", "708,33", "20%", "141,67", "850,00"]),
            ("Ставка ноль", ("4", "250", "15", "0"), ["4", "212,50", "850,00", "0%", "0,00", "850,00"]),
            ("Подарок", ("5", "80", "100", "20"), ["5", "0,00", "0,00", "20%", "0,00", "0,00"]),
        ])

    def test_every_rate(self):
        """Ставка 0 % и «Без НДС» дают равные суммы, но остаются разными режимами."""
        self.check([
            ("Двадцать", ("1", "120", "0", "20"), ["1", "100,00", "100,00", "20%", "20,00", "120,00"]),
            ("Десять", ("1", "110", "0", "10"), ["1", "100,00", "100,00", "10%", "10,00", "110,00"]),
            ("Нулевая", ("1", "100", "0", "0"), ["1", "100,00", "100,00", "0%", "0,00", "100,00"]),
            ("Вне налога", ("1", "100", "0", "none"), ["1", "100,00", "100,00", "Без НДС", "0,00", "100,00"]),
        ])

    def test_zero_rate_document_is_not_printed_as_exempt(self):
        zero = self.shipment([(self.toy, "2", "50", "0", "0")])
        exempt = self.shipment([(self.toy, "2", "50", "0", "none")])
        Organization.objects.filter(pk=self.org.pk).update(vat_payer=False, default_vat_rate="none")
        self.assertNotIn("Без НДС", self.print_html(zero))
        Organization.objects.filter(pk=self.org.pk).update(vat_payer=True, default_vat_rate="20")
        self.assertNotIn("0%", self.print_html(exempt).split("<body>")[1])

    def test_fractional_quantities(self):
        self.check([
            ("Крупа", ("12.345", "96.40", "33.333", "10"), ["12,345", "58,4245", "721,25", "10%", "72,13", "793,38"]),
            ("Сыр", ("0.35", "500", "0", "10"), ["0,350", "454,55", "159,09", "10%", "15,91", "175,00"]),
            ("Чай", ("0.125", "99.99", "0", "none"), ["0,125", "99,99", "12,50", "Без НДС", "0,00", "12,50"]),
        ])

    def test_sum_not_divisible_by_quantity(self):
        self.check([
            ("Втулка", ("3", "100", "0", "20"), ["3", "83,333", "250,00", "20%", "50,00", "300,00"]),
            ("Гайка", ("6", "333.33", "0", "20"), ["6", "277,775", "1 666,65", "20%", "333,33", "1 999,98"]),
            ("Шайба", ("3", "100", "0", "10"), ["3", "90,91", "272,73", "10%", "27,27", "300,00"]),
        ])

    def test_big_quantities_and_millions_fit(self):
        """Количество больше 1000 и суммы в миллионах: длинная цена — целиком в своей графе с обоими шрифтами."""
        for wide in (False, True):
            self.check([
                ("Саморез", ("1500", "10", "0", "20"), ["1 500", "8,33333", "12 500,00", "20%", "2 500,00", "15 000,00"]),
                ("Скоба", ("9999", "12.34", "7", "10"),
                 ["9 999", "10,432908", "104 318,65", "10%", "10 431,87", "114 750,52"]),
            ], wide)
            self.check([("Станок", ("7", "1428571.42", "0", "20"),
                         ["7", "1 190 476,183", "8 333 333,28", "20%", "1 666 666,66", "9 999 999,94"])], wide)

    def test_long_name_and_price_next_to_packing(self):
        """Новая отгрузка с упаковкой: графы 6–9 широкие, наименование длинное, у цены шесть знаков."""
        name = "Светильник светодиодный промышленный подвесной IP65 50 Вт, 4000 К, корпус алюминиевый, рассеиватель матовый"
        shipment = self.shipment([(self.product(name), "9999", "12.34", "7", "10")], invoice=self.invoice)
        line = shipment.lines.get()
        Torg12LineDetails.objects.create(line=line, product=line.product, quantity=line.quantity, package_kind="Ящик",
                                         units_per_place=Decimal("99"), places=101, gross_mass=Decimal("12345.678"))
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(shipment, wide=wide)
                found = self.graphs(sheets, name[:40])
                self.assertEqual([found[n] for n in range(6, 16)], [
                    "Ящик", "99", "101", "12 345,678", "9 999", "10,432908", "104 318,65", "10%", "10 431,87", "114 750,52"])
                self.assert_clean(sheets)

    def test_printing_changes_nothing(self):
        """Печать не пишет ни в документ, ни в справочник, ни в движения и платежи."""
        toy = Product.objects.create(name="Кукла", unit=self.pcs, sale_price=Decimal("99.99"))
        shipment = self.shipment([(toy, "3", "99.99", "33.333", "20")])

        def state():
            return [list(model.objects.order_by("pk").values()) for model in (Shipment, Product, StockMovement, Payment,
                                                                              Organization, Torg12Details)]
        before = state()
        self.assertEqual(self.graphs(self.sheets(shipment), "Кукла")[11], "55,55")
        self.assertEqual(state(), before)
        self.assertEqual(shipment.lines.get().price, Decimal("99.99"))


class OrganizationIndependenceTests(Torg12World):
    def test_editing_one_organization_does_not_change_another(self):
        """Реквизиты, подписанты и настройка НДС одной организации не попадают в накладные другой."""
        other = Organization.objects.create(
            name="ООО «Вторая»", inn="7800000009", kpp="780001001", okpo="00222222", director_name="Орлов О. О.",
            accountant_name="Лебедева Л. Л.", released_by_name="Соколов С. С.", released_by_position="Кладовщик")
        first, second = self.control(), self.control(organization=other)
        self.assertNotEqual(self.print_html(first), self.print_html(second))
        before = self.print_html(second)
        Organization.objects.filter(pk=self.org.pk).update(
            name="ООО «Новая»", full_name="ООО «Новая»", inn="7700000001", okpo="00111111", bank_account="4" * 20,
            director_name="Чужой Ч. Ч.", accountant_name="Чужая Ч. Ч.", release_allowed_name="Чужих Ч. Ч.",
            release_allowed_position="Чужая должность", released_by_name="Чужак Ч. Ч.", vat_payer=False,
            default_vat_rate="none", is_default=False)
        self.assertEqual(self.print_html(second), before)
        self.assertIn("Чужих Ч. Ч.", self.print_html(first))

    def test_entrepreneur_with_an_accountant(self):
        """Назначенный бухгалтер ИП печатается в своей строке, а «отпуск произвёл» остаётся пустым."""
        org = Organization.objects.create(name="ИП Примеров", inn="770000000001", director_name="Примеров П. П.",
                                          accountant_name="Счетова С. С.", kind=Organization.KIND_ENTREPRENEUR)
        page = self.print_html(self.control(organization=org))
        self.assertEqual([self.field(page, name) for name in ("allowed-position", "allowed-name", "accountant-name",
                                                              "released-position", "released-name")],
                         ["Индивидуальный предприниматель", "Примеров П. П.", "Счетова С. С.", "", ""])


class OldShipmentTests(FormReader, TransactionTestCase):
    """Отгрузка, созданная до обеих миграций: данные прежние, печать — новая форма."""

    # finance.0009 (ACC-11) опирается на миграции sales: откатить sales, оставив её, нельзя
    BEFORE = {"core": "0007_return_context", "sales": "0010_shipment_torg12_basis", "finance": "0008_mark_old_refunds"}
    TABLES = (("core", "Organization"), ("partners", "Counterparty"), ("catalog", "Product"), ("sales", "Shipment"),
              ("sales", "ShipmentLine"), ("inventory", "StockMovement"), ("finance", "Payment"))

    def migrate(self, versions=None):
        """К последним миграциям; versions — {приложение: версия}, если для него нужна другая."""
        executor = MigrationExecutor(connection)
        target = [(app, (versions or {}).get(app, name)) for app, name in executor.loader.graph.leaf_nodes()]
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def tearDown(self):
        self.migrate()

    def rows(self, apps, columns):
        return {name: list(apps.get_model(*name).objects.order_by("pk").values(*columns[name])) for name in self.TABLES}

    def test_old_document_prints_in_the_new_form_and_survives_rollback(self):
        old = self.migrate(self.BEFORE)
        columns = {name: [field.attname for field in old.get_model(*name)._meta.concrete_fields] for name in self.TABLES}
        self.assertNotIn("okpo", columns["core", "Organization"])
        create = {name: old.get_model(*name).objects.create for name in self.TABLES}
        org = create["core", "Organization"](name="ООО «Прежняя»", inn="7712345678", director_name="Иванов И. И.")
        warehouse = old.get_model("core", "Warehouse").objects.create(name="Склад")
        customer = create["partners", "Counterparty"](name="ООО «Покупатель»", inn="7701234567", okpo="00987654")
        unit = old.get_model("catalog", "Unit").objects.create(name="шт", okei_code="796")
        product = create["catalog", "Product"](name="Лампа", unit=unit, code="000007", sale_price=Decimal("99.99"))
        shipment = create["sales", "Shipment"](organization=org, warehouse=warehouse, customer=customer, number="00009",
                                               date=DAY, status=DOC_POSTED)
        create["sales", "ShipmentLine"](shipment=shipment, product=product, quantity=3, price=Decimal("99.99"),
                                        discount=Decimal("33.333"), vat_rate="20")
        account = old.get_model("finance", "Account").objects.create(organization=org, name="Касса", kind="cash")
        create["finance", "Payment"](organization=org, account=account, counterparty=customer, date=DAY, kind="incoming",
                                     settlement_purpose="customer_payment", amount=Decimal("199.98"))
        before = self.rows(old, columns)

        self.assertEqual(self.rows(self.migrate(), columns), before, "обновление изменило прежние данные")
        self.client.force_login(get_user_model().objects.create_superuser("root", password="pass12345"))
        document = Shipment.objects.get(pk=shipment.pk)
        sheets = self.sheets(document)
        self.assertEqual(self.graphs(sheets, "Лампа"), {
            1: "1", 2: "Лампа", 3: "000007", 4: "шт", 5: "796", 6: "", 7: "", 8: "", 9: "", 10: "3", 11: "55,55",
            12: "166,65", 13: "20%", 14: "33,33", 15: "199,98"})
        page = self.print_html(document)
        self.assertEqual([self.field(page, f"{name}-okpo") for name in ("sender", "consignee")], ["", "00987654"])
        self.assertEqual(self.field(page, "allowed-name"), "Иванов И. И.")

        # откат: новые реквизиты теряются, прежние данные целы; повторное обновление проходит
        Organization.objects.update(okpo="00123456")
        Torg12Details.objects.create(shipment=document, proxy_number="41")
        self.assertEqual(self.rows(self.migrate(self.BEFORE), columns), before, "откат изменил прежние данные")
        self.assertEqual(self.rows(self.migrate(), columns), before, "повторное обновление изменило данные")
        self.assertEqual((Organization.objects.get().okpo, Torg12Details.objects.count()), ("", 0))
        self.assertEqual(self.graphs(self.sheets(document), "Лампа")[11], "55,55")
