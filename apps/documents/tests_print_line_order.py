"""Порядок строк в печатных формах — как в карточке документа.

Карточка счёта и отгрузки показывает строки inline-формсетом. Своего порядка у строк нет, и Django
упорядочивает такой формсет по pk. Печать (счёт и счёт с QR — и в браузере, и во вложении письма;
ТОРГ-12, Акт, УПД, товарный чек) должна давать тот же порядок.

Без ORDER BY база вправе вернуть строки в любом порядке: PostgreSQL — в порядке хранения (после правки
строки её новая версия ложится туда, где нашлось место), SQLite — обычно по вставке. Поэтому проверка
порядка не полагается на базу:

- до печати порядок «без сортировки» делается обратным порядку карточки. На SQLite —
  PRAGMA reverse_unordered_selects: запросы без ORDER BY отдают строки в обратном порядке. На PostgreSQL —
  таблицы строк и товаров переписываются заново по убыванию id (CLUSTER по временному индексу): строки
  хранятся от последней к первой, и это не зависит от того, что в таблицах оставили прежние тесты.
  Планировщику на время теста (SET LOCAL) оставлены только последовательное чтение и вложенные циклы
  (PG_UNORDERED_PLAN): строки читаются в порядке хранения при любом порядке соединения таблиц.
  Всё это, вместе с перезаписью таблиц, откатывается вместе с транзакцией теста;
- тест сначала убеждается, что прежний запрос печати (без сортировки) на самом деле вернул строки
  не как карточка — и все строки, и отдельно товары (ТОРГ-12) и услуги (Акт). Иначе проверка прошла бы
  и без исправления — тогда она падает, а не проходит;
- отдельная проверка не зависит от данных: запрос строк печати сортирует так же, как запрос карточки
  (одинаковый ORDER BY в SQL).
"""
import re
from decimal import Decimal
from unittest import mock

from django.db import connection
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
# Планировщик PostgreSQL на время перемешивания: таблицы читаются только последовательно, в порядке
# хранения, а соединяются только вложенными циклами — они сохраняют порядок обеих сторон, какую бы
# таблицу планировщик ни поставил первой. Задан весь набор, а не только запреты: иначе выбор зависит
# от статистики таблиц, то есть от прежних тестов. Каждый параметр — SET LOCAL, до конца транзакции теста.
PG_UNORDERED_PLAN = (
    ("enable_seqscan", "on"),
    # Чтение через индекс идёт в порядке индекса: по первичному ключу товаров — как карточка.
    ("enable_indexscan", "off"),
    ("enable_indexonlyscan", "off"),
    # 10.12.2026 при прежнем перемешивании (перезапись строк UPDATE) планировщик после автоочистки
    # sales_invoiceline выбрал Bitmap Heap Scan по индексу счёта: индекс указывал на исходные места строк,
    # и строки пришли как в карточке. После CLUSTER этот путь читает в порядке хранения; запрет оставлен,
    # чтобы порядок зависел только от последовательного чтения.
    ("enable_bitmapscan", "off"),
    ("enable_nestloop", "on"),
    # Хеш-соединение отдаёт совпадения в обратном порядке заполнения своей таблицы: с единицами
    # измерения первыми строки шли группами по единице и внутри группы — как карточка.
    ("enable_hashjoin", "off"),
    ("enable_mergejoin", "off"),        # слияние сортирует по ключу соединения — товары созданы по порядку строк
    ("max_parallel_workers_per_gather", "0"),   # параллельное чтение перемешало бы порядок по-своему
    ("synchronize_seqscans", "off"),    # иначе чтение большой таблицы может начаться с середины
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
                for name, value in PG_UNORDERED_PLAN:
                    cursor.execute(f"SET LOCAL {name} = {value}")
                # Перестраивать таблицу нельзя, пока ждут отложенные проверки внешних ключей (у Django они
                # DEFERRABLE INITIALLY DEFERRED): проверки выполняются сейчас, затем режим возвращается.
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
                # Товары созданы в порядке строк, поэтому и их таблица — по убыванию id.
                for table in (lines.model._meta.db_table, Product._meta.db_table):
                    self.store_backwards(cursor, table)
                cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        unordered_query = lines.select_related("product", "product__unit")
        found = [(line.pk, line.product.item_type) for line in unordered_query]
        # Формы печатают все строки, только товары (ТОРГ-12) или только услуги (Акт): каждая выборка
        # без сортировки должна идти не как карточка, иначе проверка этой формы прошла бы и без исправления.
        selections = {"все строки": [pk for pk, _kind in found],
                      "товары": [pk for pk, kind in found if kind == Product.TYPE_PRODUCT],
                      "услуги": [pk for pk, kind in found if kind == Product.TYPE_SERVICE]}
        as_card = {title: pks for title, pks in selections.items() if pks == sorted(pks)}
        if as_card:
            self.fail(f"база и без сортировки вернула строки как карточка ({as_card}) — проверка ничего бы "
                      f"не доказала{self.storage_report(unordered_query)}")

    @staticmethod
    def store_backwards(cursor, table):
        """Переписать таблицу PostgreSQL по убыванию id. CLUSTER кладёт строки на новые страницы подряд
        в порядке индекса — порядок хранения точно известен. Прежнее перемешивание перезаписью строк
        (UPDATE) зависело от свободных мест: новая версия ложится туда, где есть место, и после прежних
        тестов обратный порядок не гарантирован. Временный индекс, перезапись и блокировка таблицы
        откатываются с транзакцией теста."""
        index = f"{table}_backwards_tmp"
        cursor.execute(f'CREATE INDEX "{index}" ON "{table}" (id DESC)')
        cursor.execute(f'CLUSTER "{table}" USING "{index}"')
        cursor.execute(f'DROP INDEX "{index}"')

    @staticmethod
    def storage_report(query):
        """Для сообщения о провале на PostgreSQL: план запроса и места строк (ctid) — по ним видно,
        почему порядок «без сортировки» совпал с карточкой."""
        if connection.vendor != "postgresql":
            return ""
        sql, params = query.query.sql_with_params()
        table = query.model._meta.db_table
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (COSTS OFF) " + sql, params)
            plan = "\n".join(row[0] for row in cursor.fetchall())
            cursor.execute(f'SELECT id, ctid::text FROM "{table}" WHERE id = ANY(%s) ORDER BY id',
                           [[row.pk for row in query]])
            places = ", ".join(f"{pk}: {ctid}" for pk, ctid in cursor.fetchall())
        return f"\nплан:\n{plan}\nместа строк: {places}"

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
        self.check_shipment_forms()

    def test_invoice_prints_and_email_attachments_keep_card_order(self):
        self.check_invoice_forms()

    def test_planner_preferring_indexes_changes_nothing(self):
        """Условия сбоя 10.12.2026 — без зависимости от статистики. Тогда после автоочистки sales_invoiceline
        планировщику оказалось выгоднее читать строки через индекс счёта (Bitmap Heap Scan — в порядке
        создания строк), и предусловие упало. Здесь неудобные для проверки предпочтения навязаны заранее:
        последовательное чтение запрещено и дорого, чтение через индекс дёшево, вложенные циклы запрещены
        и дороги (без Materialize каждый проход по внутренней таблице — новое чтение страниц), хеш-соединение
        и слияние разрешены. Перемешивание само задаёт весь план — проверки проходят так же."""
        if connection.vendor != "postgresql":
            self.skipTest("выбор плана — только PostgreSQL; на SQLite порядок задаёт PRAGMA reverse_unordered_selects")
        with connection.cursor() as cursor:
            for name, value in (("enable_seqscan", "off"), ("enable_bitmapscan", "on"), ("enable_indexscan", "on"),
                                ("seq_page_cost", "1000"), ("random_page_cost", "0.01"), ("enable_material", "off"),
                                ("enable_nestloop", "off"), ("enable_hashjoin", "on"), ("enable_mergejoin", "on")):
                cursor.execute(f"SET LOCAL {name} = {value}")
        self.check_invoice_forms()
        self.check_shipment_forms()

    def check_shipment_forms(self):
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

    def check_invoice_forms(self):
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
