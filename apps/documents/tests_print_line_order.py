"""Порядок строк в печатных формах — как в карточке документа.

Карточка счёта и отгрузки показывает строки inline-формсетом. Своего порядка у строк нет, и Django
упорядочивает такой формсет по pk. Печать (счёт и счёт с QR — и в браузере, и во вложении письма;
ТОРГ-12, Акт, УПД, товарный чек) должна давать тот же порядок.

Без ORDER BY база вправе вернуть строки в любом порядке: PostgreSQL — в порядке хранения (после правки
строки её новая версия уходит в конец таблицы), SQLite — обычно по вставке. Поэтому проверка порядка
не полагается на базу:

- до печати порядок «без сортировки» делается обратным порядку карточки. На SQLite —
  PRAGMA reverse_unordered_selects: запросы без ORDER BY отдают строки в обратном порядке. На PostgreSQL —
  строки (и их товары) перезаписываются от последней к первой, а индексное чтение на время теста
  выключено (SET LOCAL), чтобы строки читались в порядке хранения;
- тест сначала убеждается, что прежний запрос печати (без сортировки) на самом деле вернул строки
  не как карточка. Иначе проверка прошла бы и без исправления — тогда она падает, а не проходит;
- отдельная проверка не зависит от данных: запрос строк печати сортирует так же, как запрос карточки
  (одинаковый ORDER BY в SQL).
"""
import re
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.catalog.models import Product
from apps.sales.models import Invoice

from . import views as print_views
from .tests_sales_receipt import DAY, ReceiptWorld

# товар (P) и услуга (S) вперемешку: ТОРГ-12 печатает только товары, Акт — только услуги
KINDS = "PSPPSPSS"
ORDER_BY = re.compile(r"\sORDER BY\s(.+?)(?:\sLIMIT\s.*|\sOFFSET\s.*)?$", re.S)
SHIPMENT_FORMS = (
    ("ТОРГ-12", "print_shipment_torg12", "P"),
    ("Акт", "print_shipment_act", "S"),
    ("УПД", "print_shipment_upd", "PS"),
    ("товарный чек", "print_shipment_sales_receipt", "PS"),
)
INVOICE_FORMS = (
    ("счёт", "print_invoice_payment", False),
    ("счёт с QR", "print_invoice_payment_qr", True),
)


class LineOrderWorld(ReceiptWorld):
    def setUp(self):
        super().setUp()
        bank = dict(bank_name="ПАО Сбербанк", bik="044525225", bank_account="40702810400000000001",
                    corr_account="30101810400000000225")
        for name, value in bank.items():
            setattr(self.org, name, value)
        self.org.save()
        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA reverse_unordered_selects = ON")
            self.addCleanup(self._sqlite_order_back)
        elif connection.vendor != "postgresql":
            self.skipTest(f"порядок «без сортировки» умеем перемешивать только на SQLite и PostgreSQL, "
                          f"а база — {connection.vendor}")

    @staticmethod
    def _sqlite_order_back():
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA reverse_unordered_selects = OFF")

    def products(self):
        """Товары и услуги строк; self.created — их наименования в порядке создания строк."""
        made = []
        for n, kind in enumerate(KINDS, 1):
            service = kind == "S"
            made.append(Product.objects.create(
                name=f"Строка печати {n:02d} {'услуга' if service else 'товар'}",
                unit=self.svc if service else self.pcs, article=f"ORD-{n:02d}",
                item_type=Product.TYPE_SERVICE if service else Product.TYPE_PRODUCT))
        self.created = [product.name for product in made]
        return made

    def fill(self, document):
        for n, product in enumerate(self.products(), 1):
            document.lines.create(product=product, quantity=Decimal(n), price=Decimal(f"{100 + n}.00"),
                                  discount=Decimal("0"), vat_rate="20")
        return document

    def invoice(self):
        return self.fill(Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                                number="00031", date=DAY))

    def shipment_with_lines(self):
        return self.shipment([(product, str(n), f"{100 + n}.00", "0", "20")
                              for n, product in enumerate(self.products(), 1)])

    def scramble(self, document):
        """Порядок строк «без сортировки» — обратный порядку карточки; проверено прежним запросом печати."""
        lines = document.lines
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL enable_indexscan = off")
                cursor.execute("SET LOCAL enable_indexonlyscan = off")
            pks = sorted(lines.values_list("pk", flat=True), reverse=True)
            for pk in pks:
                # UPDATE пишет новую версию строки в конец таблицы — как правка строки в карточке
                lines.model.objects.filter(pk=pk).update(quantity=F("quantity"))
            for product_pk in lines.order_by("-pk").values_list("product_id", flat=True):
                Product.objects.filter(pk=product_pk).update(name=F("name"))
        unordered = [line.pk for line in lines.select_related("product", "product__unit")]
        self.assertNotEqual(unordered, sorted(unordered),
                            "база и без сортировки вернула строки как карточка — проверка ничего бы не доказала")

    def card_names(self, url_name, document):
        response = self.client.get(reverse(url_name, args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        forms = [form for form in response.context["formset"].forms if form.instance.pk]
        self.assertEqual(len(forms), len(KINDS))
        return [form.instance.product.name for form in forms]

    def printed_names(self, html, names):
        """Наименования строк в том порядке, в каком они стоят в напечатанном HTML; каждое — один раз."""
        for name in names:
            self.assertEqual(html.count(name), 1, f"«{name}» в печати не один раз")
        return sorted(names, key=html.index)

    def print_html(self, url_name, document):
        response = self.client.get(reverse(url_name, args=[document.pk]), {"fmt": "html"})
        self.assertEqual(response.status_code, 200)
        numbers = [row["n"] for row in response.context["rows"]]
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)))
        return response.content.decode("utf-8")


class PrintFollowsCardOrderTests(LineOrderWorld):
    def test_shipment_forms_print_lines_in_card_order(self):
        shipment = self.shipment_with_lines()
        self.scramble(shipment)
        card = self.card_names("shipment_edit", shipment)
        self.assertEqual(card, self.created, "карточка отгрузки показывает строки не в порядке их создания")
        for title, url_name, kinds in SHIPMENT_FORMS:
            with self.subTest(form=title):
                expected = [name for name in card if ("S" if name.endswith("услуга") else "P") in kinds]
                html = self.print_html(url_name, shipment)
                self.assertEqual(self.printed_names(html, expected), expected,
                                 f"{title}: порядок строк не как в карточке отгрузки")

    def test_invoice_prints_and_email_attachments_keep_card_order(self):
        invoice = self.invoice()
        self.scramble(invoice)
        card = self.card_names("invoice_edit", invoice)
        self.assertEqual(card, self.created, "карточка счёта показывает строки не в порядке их создания")
        request = self.client.get(reverse("invoice_edit", args=[invoice.pk])).wsgi_request
        for title, url_name, with_qr in INVOICE_FORMS:
            with self.subTest(form=title):
                html = self.print_html(url_name, invoice)
                self.assertEqual(self.printed_names(html, card), card, f"{title}: порядок строк не как в карточке")
            with self.subTest(form=f"{title} во вложении письма"):
                captured = []

                def capture(html, base_url=None):
                    captured.append(html)
                    return b"%PDF-1.4 test", "test"

                with mock.patch.object(print_views, "render_pdf", capture):
                    print_views._invoice_pdf(request, invoice, with_qr)
                self.assertEqual(len(captured), 1)
                self.assertEqual(self.printed_names(captured[0], card), card,
                                 f"{title} во вложении письма: порядок строк не как в карточке")


class PrintSortsLikeCardTests(LineOrderWorld):
    """Не зависит от того, в каком порядке база отдала строки: сравнивается сам запрос."""

    def order_by(self, sql):
        found = ORDER_BY.search(sql)
        return found.group(1).strip() if found else None

    def assert_print_sorts_like_card(self, card_url, print_urls, document):
        table = document.lines.model._meta.db_table
        response = self.client.get(reverse(card_url, args=[document.pk]))
        card_order = self.order_by(str(response.context["formset"].get_queryset().query))
        self.assertEqual(card_order, f'"{table}"."id" ASC')
        for url_name in print_urls:
            with self.subTest(form=url_name):
                with CaptureQueriesContext(connection) as queries:
                    self.client.get(reverse(url_name, args=[document.pk]), {"fmt": "html"})
                rows = [query["sql"] for query in queries.captured_queries
                        if query["sql"].startswith(f'SELECT "{table}"."id"')]
                self.assertTrue(rows, f"{url_name}: запрос строк не найден")
                for sql in rows:
                    self.assertEqual(self.order_by(sql), card_order, f"{url_name}: строки без порядка карточки\n{sql}")

    def test_shipment_prints_query_lines_with_card_order(self):
        self.assert_print_sorts_like_card("shipment_edit", [url for _title, url, _kinds in SHIPMENT_FORMS],
                                          self.shipment_with_lines())

    def test_invoice_prints_query_lines_with_card_order(self):
        self.assert_print_sorts_like_card("invoice_edit", [url for _title, url, _qr in INVOICE_FORMS],
                                          self.invoice())
