"""Импорт товаров: ставка НДС не подставляется молча (VAT-P1-2, VAT-P3-6)."""
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from apps.core import roles
from apps.core.models import Organization, User

from .importers import import_products
from .models import Product, ProductGroup, Unit
from .tests import MOYSKLAD_HEADER, make_xlsx, moysklad_row

HEADER = ["Наименование", "Ставка НДС", "Цена продажи"]


class ImportVatTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Вымышленный Север", vat_payer=False, default_vat_rate="none",
                                               is_default=True)

    def load(self, *rows, header=HEADER, notes=None):
        return import_products(make_xlsx([list(row) for row in rows], header), notes)

    def rate(self, name):
        return Product.objects.get(name=name).vat_rate

    def test_known_rates_as_text_and_numbers(self):
        cases = {"20": ("20", "20%", "20 %", " 20,0 ", "НДС 20%", 20, 20.0, 0.2), "10": ("10", "10%", 10, 0.1),
                 "0": ("0", "0%", 0, 0.0), "none": ("Без НДС", "без ндс", "БЕЗ  НДС", "без", "нет", "-", "Не облагается")}
        for code, values in cases.items():
            for value in values:
                with self.subTest(value=value):
                    Product.objects.all().delete()
                    self.assertEqual(self.load(["Товар", value, 1]), (1, 0, []))
                    self.assertEqual(self.rate("Товар"), code)

    def test_percent_formatted_cells(self):
        """Настоящие ячейки Excel с форматом «0%»: 20 % хранится долей 0,2, 0 % — нулём."""
        file = make_xlsx([["Двадцать", 0.2, 1], ["Десять", 0.1, 1], ["Ноль", 0, 1], ["Двадцать два", 0.22, 1]], HEADER)
        book = load_workbook(file)
        for row in range(2, 6):
            book.active.cell(row=row, column=2).number_format = "0%"
        file.seek(0)
        file.truncate()
        book.save(file)
        file.seek(0)
        created, _, errors = import_products(file)
        self.assertEqual((created, self.rate("Двадцать"), self.rate("Десять"), self.rate("Ноль")), (3, "20", "10", "0"))
        self.assertIn("«22 %»", errors[0])

    def test_unsupported_rates_are_reported_and_nothing_is_replaced(self):
        for value, shown in (("5%", "5 %"), (7, "7 %"), ("22%", "22 %"), (0.22, "22 %"), ("20.5", "20.5 %"), ("льготная", "льготная"),
                             ("20/120", "20/120"), ("без 5 минут", "без 5 минут"), ("NaN", "NaN"), ("-20", "-20 %")):
            with self.subTest(value=value):
                created, updated, errors = self.load(["Товар", value, 1])
                self.assertEqual((created, updated, len(errors)), (0, 0, 1))
                self.assertIn(f"«{shown}» не поддерживается", errors[0])
                self.assertIn("№ 2", errors[0])
                self.assertFalse(Product.objects.exists())

    def test_existing_product_is_left_as_it_was(self):
        self.load(["Товар", "10%", 100])
        created, updated, errors = self.load(["Товар", "22%", 999], ["Другой", "20%", 5])
        self.assertEqual((created, updated, len(errors)), (1, 0, 1))
        product = Product.objects.get(name="Товар")
        self.assertEqual((product.vat_rate, product.sale_price), ("10", 100))

    def test_missing_rate_does_not_change_an_existing_product(self):
        for code in ("20", "10", "0", "none"):
            Product.objects.all().delete()
            unit = Unit.objects.get_or_create(name="шт")[0]
            Product.objects.create(name="Товар", unit=unit, vat_rate=code)
            for header, row in ((HEADER, ["Товар", None, 7]), (HEADER, ["Товар", "  ", 8]),
                                (["Наименование", "Цена продажи"], ["Товар", 9])):
                notes = []
                self.assertEqual(self.load(row, header=header, notes=notes), (0, 1, []))
                self.assertEqual((self.rate("Товар"), notes), (code, []))
        self.assertEqual(Product.objects.get(name="Товар").sale_price, 9)

    def test_new_product_without_a_rate_takes_the_rate_of_the_organization(self):
        for fields, code, title in ((dict(vat_payer=False, default_vat_rate="20"), "none", "Без НДС"),
                                    (dict(vat_payer=True, default_vat_rate="10"), "10", "10%")):
            Organization.objects.filter(pk=self.org.pk).update(**fields)
            for header, row in ((HEADER, ["Товар", None, 7]), (["Наименование"], ["Товар"])):
                Product.objects.all().delete()
                notes = []
                self.assertEqual(self.load(row, header=header, notes=notes), (1, 0, []))
                self.assertEqual(self.rate("Товар"), code)
                self.assertIn(title, notes[0])

    def test_repeated_import_changes_nothing(self):
        rows = [["А", "20%", 1], ["Б", None, 2], ["В", "Без НДС", 3], ["Г", "22%", 4]]
        self.assertEqual(self.load(*rows)[:2], (3, 0))
        fields = [f.attname for f in Product._meta.concrete_fields if f.name not in ("created_at", "updated_at")]
        before = list(Product.objects.order_by("pk").values(*fields))
        self.assertEqual(self.load(*rows)[:2], (0, 3))
        self.assertEqual(list(Product.objects.order_by("pk").values(*fields)), before)

    def test_one_message_for_many_rows_with_the_same_rate(self):
        rows = [[f"Товар {n}", "22%", 1] for n in range(30)] + [["Хороший", "20%", 1], ["Пятый", "5%", 1]]
        created, _, errors = self.load(*rows)
        self.assertEqual((created, len(errors)), (1, 2))
        self.assertIn("строк: 30 — № 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 и ещё 20", errors[0])
        self.assertIn("№ 33", errors[1])

    def test_refused_row_creates_no_groups_and_units(self):
        """И следующая строка с той же группой загружается: группа из отклонённой не осталась в памяти."""
        header = ["Наименование", "Ставка НДС", "Группа", "Ед. изм."]
        created, _, errors = self.load(["Плохой", "22%", "Группа", "упак"], ["Хороший", "20%", "Группа", "упак"],
                                       header=header)
        self.assertEqual((created, len(errors)), (1, 1))
        product = Product.objects.get()
        self.assertEqual((product.group, product.unit), (ProductGroup.objects.get(), Unit.objects.get(name="упак")))

    def test_moysklad_file_of_organization_without_vat(self):
        rows = [moysklad_row("1", "Первый"), moysklad_row("2", "Второй", vat=None), moysklad_row("3", "Третий", vat="22%")]
        created, _, errors = import_products(make_xlsx(rows, MOYSKLAD_HEADER))
        self.assertEqual((created, len(errors)), (2, 1))
        self.assertEqual({self.rate("Первый"), self.rate("Второй")}, {"none"})

    def test_page_reports_refused_rows_and_default_rate(self):
        user = User.objects.create_user("importer", password="pass12345")
        user.groups.add(Group.objects.get_or_create(name=roles.ROLE_MANAGER)[0])
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("catalog_import")), "сейчас «Без НДС»")
        file = make_xlsx([["А", "22%", 1], ["Б", None, 1]], HEADER)
        file.name = "товары.xlsx"
        page = self.client.post(reverse("catalog_import"), {"file": file}, follow=True)
        self.assertContains(page, "создано 1, обновлено 0")
        self.assertContains(page, "Ставка НДС «22 %» не поддерживается")
        self.assertContains(page, "Новых товаров без ставки НДС в файле: 1")
