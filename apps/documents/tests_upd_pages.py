"""УПД на листах: номер строки в колонке «№» не переносится и при трёхзначных номерах.

Проверяется готовый PDF настоящего движка, собранный во view через render_pdf. Движок — как в
tests_torg12_pages: PDF_TEST_ENGINE требует его явно, запасной xhtml2pdf без переменной пропускается.
"""
import io
import os
import sys
from unittest import mock

from django.urls import reverse

from apps.catalog.models import Product

from . import views as print_views
from .tests_sales_receipt import ReceiptWorld
from .tests_torg12_pages import ENGINE_ENV, REAL_ENGINES, PdfReader, _squeeze


class UpdPagesTests(ReceiptWorld):
    """Данные — общие с товарным чеком (организация, покупатель, отгрузка № 00009)."""

    engines_seen = set()

    @classmethod
    def tearDownClass(cls):
        if cls.engines_seen:
            sys.stderr.write(f"\nУПД на листах: PDF собран движком {', '.join(sorted(cls.engines_seen))}\n")
        super().tearDownClass()

    def render(self, shipment):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse("print_shipment_upd", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        engine = engines[0]
        type(self).engines_seen.add(engine)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engine, required, f"PDF собран движком {engine}, а {ENGINE_ENV} требует {required}")
        elif engine not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engine}: его вёрстка не как на сервере")
        return PdfReader(io.BytesIO(response.content))

    def test_three_digit_row_numbers_are_not_wrapped(self):
        products = [Product.objects.create(name=f"Изделие {n:03d}", unit=self.pcs, article=f"A-{n:03d}")
                    for n in range(1, 106)]
        reader = self.render(self.shipment([(product, "1", "100", "0", "20") for product in products]))
        self.assertGreaterEqual(len(reader.pages), 2)
        text = "".join(_squeeze(page.extract_text()) for page in reader.pages)
        for n in range(1, 106):
            self.assertEqual(text.count(f"Изделие{n:03d}"), 1, f"строка {n} потеряна или повторена")
        # перенесённый номер «10 / 0» — два фрагмента текста PDF; целый — один «100»
        cells = set()

        def visit(fragment, cm, tm, font, size):
            if fragment.strip():
                cells.add(fragment.strip())

        for page in reader.pages:
            page.extract_text(visitor_text=visit)
        self.assertEqual([n for n in range(1, 106) if str(n) not in cells], [], "номер строки перенесён")
