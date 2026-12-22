"""ТОРГ-12 на листах настоящего PDF-движка.

Проверяется готовый PDF — число листов и текст каждого листа, — а не отдельные CSS-свойства.
Нужен движок, которым PDF собирается на самом деле: WeasyPrint (сервер) или Chromium через
Playwright (разработка на Windows). Это разные движки: результат одного не подтверждает другой.

Движок выбирает render_pdf: WeasyPrint, если он загружается (тогда его ошибка — ошибка теста,
отката на Chromium нет), иначе Playwright, иначе xhtml2pdf. Фактический движок печатается в конце
прогона класса. PDF_TEST_ENGINE=weasyprint (или playwright) требует именно этот движок — иначе
тест падает, а не переключается молча. Без переменной запасной xhtml2pdf пропускается с причиной:
его вёрстка не похожа на серверную.
"""
import datetime
import io
import os
import re
import shutil
import sys
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice, Shipment

from . import pdf_testing
from . import views as print_views

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover — pypdf ставится вместе с xhtml2pdf
    PdfReader = None

REAL_ENGINES = ("weasyprint", "playwright")
ENGINE_ENV = "PDF_TEST_ENGINE"
SIGNATURES = ("Товарная накладная имеет приложение на", "Всего отпущено на сумму", "Отпуск груза разрешил",
              "Главный (старший) бухгалтер", "Отпуск груза произвел", "По доверенности №", "Груз принял",
              "Груз получил грузополучатель")


def _squeeze(text):
    """Без пробелов и переводов строк: извлечение текста из PDF по-разному расставляет пробелы."""
    return re.sub(r"\s+", "", text)


def _png(width, height, draw):
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    draw(ImageDraw.Draw(image))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return ContentFile(buffer.getvalue())


class Torg12PagesTests(TestCase):
    engines_seen = set()

    @classmethod
    def tearDownClass(cls):
        if cls.engines_seen:
            sys.stderr.write(f"\nТОРГ-12 на листах: PDF собран движком {', '.join(sorted(cls.engines_seen))}\n")
        super().tearDownClass()

    def setUp(self):
        if PdfReader is None:
            self.skipTest("нет pypdf — нечем прочитать листы PDF")
        self.day = datetime.date(2026, 12, 3)
        self.unit = Unit.objects.create(name="шт", okei_code="796")
        self.org = Organization.objects.create(
            name='ООО "Ромашка"', full_name='ООО "Ромашка"', inn="7712345678", kpp="771201001",
            legal_address="123456, г. Москва, ул. Ленина, д. 1", bank_name="ПАО Сбербанк", bik="044525225",
            bank_account="40702810400000000001", corr_account="30101810400000000225",
            director_name="Иванов И.И.", accountant_name="Петрова А.А.", is_default=True,
        )
        self.wh = Warehouse.objects.create(name="Основной", is_default=True)
        self.customer = Counterparty.objects.create(
            name='ООО "Покупатель"', full_name='ООО "Покупатель"', inn="7701234567", kpp="770101001",
            legal_address="190000, г. Санкт-Петербург, Невский пр., д. 100", partner_type=Counterparty.TYPE_CUSTOMER,
        )
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                              number="00057", date=self.day)
        user = get_user_model().objects.create_user("m", password="pass12345")
        user.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))
        self.client.force_login(user)

    def shipment(self, lines, basis=None):
        shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                           invoice=self.invoice, number="00009", date=self.day, torg12_basis=basis)
        for n in range(1, lines + 1):
            product = Product.objects.create(name=f"Кабель ВВГнг-LS 3×{n} мм²", unit=self.unit, article=f"A-{n:03d}")
            shipment.lines.create(product=product, quantity=n, price="1234.50", vat_rate="20")
        return shipment

    def pages(self, shipment):
        """Текст каждого листа PDF, собранного тем же путём, что и на сервере (render_pdf во view)."""
        engines = []
        render_pdf = print_views.render_pdf

        def recording(html, base_url=None):
            pdf, engine = render_pdf(html, base_url=base_url)
            engines.append(engine)
            return pdf, engine

        with mock.patch.object(print_views, "render_pdf", recording):
            response = self.client.get(reverse("print_shipment_torg12", args=[shipment.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(engines), 1)
        pdf_testing.keep_pdf(self, response.content, f"{shipment.lines.count()}_lines")
        engine = engines[0]
        type(self).engines_seen.add(engine)
        required = os.environ.get(ENGINE_ENV)
        if required:
            self.assertEqual(engine, required, f"PDF собран движком {engine}, а {ENGINE_ENV} требует {required}")
        elif engine not in REAL_ENGINES:
            self.skipTest(f"PDF собран запасным движком {engine}: его вёрстка не как на сервере")
        self.reader = PdfReader(io.BytesIO(response.content))
        return [_squeeze(page.extract_text()) for page in self.reader.pages]

    def assert_signatures_on_one_page(self, pages):
        """Итоги и подписи целиком на одном листе — последнем; на других их нет."""
        last = pages[-1]
        for label in SIGNATURES:
            self.assertIn(_squeeze(label), last, f"«{label}» не на последнем листе")
            for page in pages[:-1]:
                self.assertNotIn(_squeeze(label), page, f"«{label}» оторвано от остальных подписей")
        self.assertEqual(last.count("М.П."), 2, "обе строки «М.П.» — на последнем листе")

    def signature_block_height(self):
        """Высота подписей на последнем листе — от «Всего отпущено» до нижней «М.П.», в pt. Базовые
        линии — по строкам текста на листе (pdf_testing), а не по фрагментам pypdf: WeasyPrint отдаёт
        одним фрагментом всю строку листа."""
        lines = pdf_testing.layout(self.reader)[-1].lines()
        found = {label: [line.y for line in lines if line.text.startswith(label)] for label in ("Всего отпущено", "М.П.")}
        self.assertTrue(found["Всего отпущено"] and found["М.П."], "на листе не найдены «Всего отпущено» и «М.П.»")
        return max(abs(found["Всего отпущено"][0] - y) for y in found["М.П."])

    def test_one_line_fits_one_page(self):
        """Одна строка, обычные реквизиты, основание — счёт: один лист, подписи на нём целиком."""
        pages = self.pages(self.shipment(lines=1))
        self.assertEqual(len(pages), 1, "однострочная ТОРГ-12 должна помещаться на один лист")
        for label in ("ТОВАРНАЯНАКЛАДНАЯ", "Грузоотправитель:", "Плательщик:", "Основание:", "Счёт№00057от03.12.2026",
                      "(арт.A-001)", "Всегопонакладной:"):
            self.assertIn(label, pages[0])
        self.assert_signatures_on_one_page(pages)

    def test_long_manual_basis_keeps_signatures_together(self):
        """Ручное основание на пределе (5 строк): подписи не рвутся, ничего не теряется."""
        basis = "\n".join(f"Основание, строка {n}: договор поставки № 12/П-2026 от 01.11.2026, спецификация № {n}"
                          for n in range(1, 6))
        pages = self.pages(self.shipment(lines=1, basis=basis))
        text = "".join(pages)
        for n in range(1, 6):
            self.assertIn(_squeeze(f"Основание, строка {n}:"), text)
        self.assertIn("(арт.A-001)", text)
        self.assert_signatures_on_one_page(pages)

    def test_many_lines_break_between_rows(self):
        """Много строк: несколько листов, шапка таблицы на каждом, строки не теряются и не дублируются,
        подписи целиком на последнем листе."""
        pages = self.pages(self.shipment(lines=45))
        self.assertGreaterEqual(len(pages), 2)
        text = "".join(pages)
        for n in range(1, 46):
            self.assertEqual(text.count(f"(арт.A-{n:03d})"), 1, f"строка {n} потеряна или повторена")
        for number, page in enumerate(pages, 1):
            self.assertIn(_squeeze("наименование, характеристика, сорт, артикул товара"), page,
                          f"нет шапки таблицы на листе {number}")
        self.assertEqual(text.count("Всегопонакладной:"), 1)
        self.assert_signatures_on_one_page(pages)

    def test_one_line_with_signature_and_stamp_fits_one_page(self):
        """Одна строка, обычные реквизиты, картинки подписи и печати: один лист, обе картинки на нём,
        подписи целиком. Картинки не увеличивают блок подписей: он той же высоты, что без них."""
        shipment = self.shipment(lines=1)
        self.pages(shipment)
        plain_height = self.signature_block_height()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            self.org.signature.save("signature.png", _png(300, 120, lambda d: d.line(
                [(10, 100), (80, 20), (150, 90), (220, 15), (290, 80)], fill=(20, 40, 160, 255), width=6)), save=False)
            self.org.stamp.save("stamp.png", _png(300, 300, lambda d: d.ellipse(
                [5, 5, 295, 295], outline=(30, 60, 200, 255), width=8)), save=False)
            self.org.save()
            pages = self.pages(shipment)
        self.assertEqual(len(pages), 1, "однострочная ТОРГ-12 с подписью и печатью должна помещаться на один лист")
        # нарисованные картинки (Do), а не ресурсы листа: у WeasyPrint ресурсы общие для всех листов
        self.assertEqual(pdf_testing.images_per_page(pdf_testing.layout(self.reader)), [2],
                         "на листе — картинка подписи и картинка печати")
        self.assertIn("(арт.A-001)", pages[0])
        self.assert_signatures_on_one_page(pages)
        self.assertAlmostEqual(self.signature_block_height(), plain_height, delta=0.5,
                               msg="картинки подписи и печати увеличили блок подписей")
