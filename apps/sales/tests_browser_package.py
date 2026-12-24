"""Второй пакет обновлений в настоящем браузере (Chromium, Playwright): сценарий З задания INT-01 и узкие экраны.

З: список из 100 отгрузок с фильтром, размером страницы и прокруткой → карточка → «Создать → Счёт» → возврат через
карточки → ZIP → снова карточка и возврат. Место, фильтр, размер страницы и отметки строк не теряются.
Экраны 1280, 768, 390 и 360 px: действия доступны без наведения мыши, окно и сообщения помещаются, страница не
прокручивается вбок. Остальные сценарии — apps/documents/tests_package_scenarios.py.

Пропуск — только без Playwright, Chromium или CDN (tag browser). SHOTS_ENV — папка для снимков экрана.
"""
import io
import os
import pathlib
import re
import zipfile
from contextlib import contextmanager
from datetime import date, timedelta
from unittest import mock

from django.contrib.auth.models import Group
from django.test import tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.core import roles
from apps.core.models import Organization
from apps.documents import views as print_views
from apps.documents.tests_archive import fake_pdf
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.partners.models import Counterparty

from . import tests_browser_list_navigation as navigation
from .models import Invoice, Shipment

SHOTS_ENV = "SKLAD_PACKAGE_SHOTS"
WIDTHS = (1280, 768, 390, 360)
LONG_ORG = "Общество с ограниченной ответственностью «Вымышленная торгово-производственная компания Северо-Западного региона»"
LONG_NUMBER = "СЗФО-2026/12-ОПТ-0000000000012345"[:32]

# То, что шире окна и не лежит в области со своей прокруткой
WIDER = """() => {
  const wide = [];
  if (document.documentElement.scrollWidth <= window.innerWidth) return wide;
  for (const el of document.querySelectorAll('body *')) {
    const box = el.getBoundingClientRect();
    if (!box.width || box.right <= window.innerWidth + 1) continue;
    let scroller = el.parentElement;
    while (scroller && !/(auto|scroll|hidden)/.test(getComputedStyle(scroller).overflowX)) scroller = scroller.parentElement;
    if (!scroller) wide.push(`${el.tagName}.${el.className} ${Math.round(box.right)}`);
  }
  return wide.slice(0, 8);
}"""


class PackageWorld(BrowserWorld):
    nav = navigation.ListNavigationBrowserTests
    goto, click, state, returned = nav.goto, nav.click, nav.state, nav.returned
    scroll_and_pick, settle, scroll_y, path = nav.scroll_and_pick, staticmethod(nav.settle), nav.scroll_y, nav.path
    open_row, close, assertBackAt, filter_by = nav.open_row, nav.close, nav.assertBackAt, nav.filter_by

    def setUp(self):
        super().setUp()
        self.product = Product.objects.create(name="Кабель", unit=self.unit)
        patch = mock.patch.object(print_views, "render_pdf", side_effect=lambda html, base_url=None: fake_pdf(html, base_url))
        patch.start()
        self.addCleanup(patch.stop)

    def shot(self, name, full=False):
        folder = os.environ.get(SHOTS_ENV)
        if folder:
            pathlib.Path(folder).mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(pathlib.Path(folder) / f"{name}.png"), full_page=full)

    @property
    def dialog(self):
        return self.page.locator("#archive-dialog")

    def open_archive(self):
        self.page.locator(".list-bulk-menu").click()
        self.page.locator('[data-bs-target="#archive-dialog"]').click()
        self.page.wait_for_function("() => { const m = bootstrap.Modal.getInstance(document.getElementById("
                                    "'archive-dialog')); return m && m._isShown && !m._isTransitioning; }")

    def download(self, form):
        self.dialog.locator(f"#archive-{form}").check()
        with self.page.expect_download() as info:
            self.dialog.get_by_role("button", name="Скачать ZIP").click()
        with open(info.value.path(), "rb") as fh:
            pack = zipfile.ZipFile(io.BytesIO(fh.read()))
        self.dialog.locator(".archive-status", has_text="Готово").wait_for()
        return pack.namelist()

    def close_archive(self):
        self.dialog.get_by_role("button", name="Закрыть").last.click()
        self.dialog.wait_for(state="hidden")
        # подложка ещё гаснет: до этого страница не прокручивается
        self.page.wait_for_function("!document.body.classList.contains('modal-open') && !document.querySelector('.modal-backdrop')")

    def create_invoice_item(self):
        """«Создать → Счёт» — нажатием, без наведения мыши."""
        menu = self.page.locator("#shipment-create-menu")
        menu.get_by_role("button", name="Создать").click()
        item = menu.get_by_role("button", name="Счёт")
        item.wait_for()
        return item

    def shipment(self, org=None, customer=None, day=date(2026, 1, 1), number="", **fields):
        shipment = Shipment.objects.create(organization=org or self.org, warehouse=self.wh, customer=customer or self.party,
                                           date=day, number=number, **fields)
        shipment.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
        return shipment


@tag("browser")
class LongListBrowserTests(PackageWorld):
    def test_place_in_list_survives_invoice_and_archive(self):
        other = Counterparty.objects.create(name="Посторонний", partner_type=Counterparty.TYPE_CUSTOMER)
        for n in range(100):
            self.shipment(day=date(2026, 1, 1) + timedelta(days=n))
        for n in range(5):
            self.shipment(customer=other, day=date(2026, 3, 1) + timedelta(days=n))
        self.open("shipment_list")
        self.goto(reverse("shipment_list") + "?partner=Контраг&sort=number&per_page=50&page=2")
        before = self.state()
        self.assertEqual((len(before["rows"]), before["size"], before["page"]), (50, "50", "2"))
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        # «Создать → Счёт»: карточка счёта; «Закрыть» — в отгрузку, ещё раз — в тот же список на то же место
        self.click(self.create_invoice_item())
        invoice = Shipment.objects.get(pk=pk).invoice
        self.assertEqual(self.path(), reverse("invoice_edit", args=[invoice.pk]))
        self.close()
        self.assertEqual(self.path(), reverse("shipment_edit", args=[pk]))
        self.close()
        self.assertBackAt(before, pk, y)
        # отметить три строки и скачать ZIP: страница та же, отметки на месте
        chosen = before["rows"][:2] + [pk]
        for item in dict.fromkeys(chosen):
            self.page.locator(f'.list-check[value="{item}"]').check()
        self.open_archive()
        names = self.download("upd")
        self.assertEqual(len(names), len(set(chosen)))
        self.close_archive()
        self.assertEqual(self.state(), before)
        self.assertEqual(sorted(self.page.locator(".list-check:checked").evaluate_all(
            "items => items.map((item) => Number(item.value))")), sorted(set(chosen)))
        # повторный проход: меню уже открывает созданный счёт, второй не появляется, возврат — туда же
        pk_again, y = self.scroll_and_pick()
        self.open_row(pk_again)
        self.close()
        self.assertBackAt(before, pk_again, y)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertNoPageProblems()


@tag("browser")
class NarrowScreenTests(PackageWorld):
    """Новые и затронутые страницы пакета на четырёх ширинах."""

    def setUp(self):
        super().setUp()
        Organization.objects.filter(pk=self.org.pk).update(
            name=LONG_ORG, full_name=LONG_ORG, inn="7700000019", bank_name="АО «Придуманный банк»", bik="044525019",
            bank_account="40702810000000000019", corr_account="30101810000000000019")
        self.org.refresh_from_db()

    @contextmanager
    def at(self, width, url_name, *args):
        """Страница в новой вкладке шириной width: правки прошлой ширины не спрашивают об уходе."""
        with self.subTest(width=width):
            self.width = width
            self.open(url_name, *args)
            self.page.set_viewport_size({"width": width, "height": 800})
            yield

    def assertFits(self, what):
        self.assertEqual(self.page.evaluate(WIDER), [], f"{what}: шире экрана {self.width} px")

    def assertInside(self, locator, what):
        box = locator.bounding_box()
        self.assertIsNotNone(box, f"{what}: не видно")
        self.assertGreaterEqual(round(box["x"]), 0, what)
        self.assertLessEqual(round(box["x"] + box["width"]), self.width, f"{what}: за краем экрана {self.width} px")

    def test_shipment_card_menu_and_invoice(self):
        shipment = self.shipment(number=LONG_NUMBER, torg12_basis="Договор поставки № 5 от 01.11.2026")
        for width in WIDTHS:
            with self.at(width, "shipment_edit", shipment.pk):
                self.assertInside(self.create_invoice_item(), "пункт «Счёт»")
                self.assertFits("карточка отгрузки")
                self.shot(f"otgruzka-menu-{width}")
        self.open("shipment_edit", shipment.pk)
        self.click(self.create_invoice_item())
        invoice = Invoice.objects.get()
        for width in WIDTHS:
            with self.at(width, "invoice_edit", invoice.pk):
                self.number_preview_settled()
                self.assertFits("карточка счёта")
                self.shot(f"schet-iz-otgruzki-{width}")
        self.assertNoPageProblems()

    def test_number_conflict_keeps_input(self):
        taken = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party, number="00001")
        doc = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party)
        doc.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
        for width in WIDTHS:
            with self.at(width, "invoice_edit", doc.pk):
                self.page.locator("#id_number").fill(taken.number)
                self.page.locator("#id_comment").fill(f"Введено на {width}")
                self.number_preview_settled()
                self.click(self.page.locator('button[name="action"][value="save"]').first)
                self.assertEqual((self.page.locator("#id_number").input_value(), self.page.locator("#id_comment").input_value()),
                                 (taken.number, f"Введено на {width}"))
                button = self.page.get_by_role("button", name=re.compile("Получить новый номер"))
                button.scroll_into_view_if_needed()
                self.assertInside(button, "«Получить новый номер»")
                self.assertFits("занятый номер")
                self.shot(f"nomer-zanyat-{width}")
        doc.refresh_from_db()
        self.assertEqual((doc.number, doc.comment), ("00002", ""))
        self.assertNoPageProblems()

    def test_lists_and_archive_dialog(self):
        invoices = []
        for number in (LONG_NUMBER, "00002"):
            invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party, number=number)
            invoice.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
            invoices.append(invoice)
        empty = self.shipment(number=LONG_NUMBER)
        for width in WIDTHS:
            with self.at(width, "invoice_list"):
                self.page.locator("[data-list-select-all]").check()
                self.open_archive()
                self.assertInside(self.dialog.locator(".modal-content"), "окно архива")
                self.assertInside(self.dialog.get_by_role("button", name="Скачать ZIP"), "«Скачать ZIP»")
                names = self.download("invoice_qr")
                self.assertEqual(len(names), 2)
                self.assertInside(self.dialog.locator(".archive-status"), "сообщение о готовом архиве")
                self.assertFits("список счетов с окном архива")
                self.shot(f"zip-scheta-{width}")
                # ошибка со списком документов: длинные номер и организация переносятся
                self.goto(reverse("shipment_list"))
                self.page.locator(f'.list-check[value="{empty.pk}"]').check()
                self.open_archive()
                self.dialog.locator("#archive-act").check()
                self.dialog.get_by_role("button", name="Скачать ZIP").click()
                error = self.dialog.locator(".archive-error", has_text="не подходит")
                error.wait_for()
                self.assertInside(error, "сообщение об ошибке")
                self.assertEqual(error.evaluate("el => el.scrollWidth - el.clientWidth"), 0)
                self.assertFits("список отгрузок с ошибкой архива")
                self.shot(f"zip-oshibka-{width}")
        self.assertNoPageProblems()

    def test_refused_deletion_message(self):
        shipment = self.shipment(number=LONG_NUMBER)
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party, number="00007")
        invoice.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
        Shipment.objects.filter(pk=shipment.pk).update(invoice=invoice)
        for width in WIDTHS:
            with self.at(width, "invoice_edit", invoice.pk):
                self.page.locator("button[formaction*=\"/delete/\"]").first.click()
                self.click(self.page.locator("#confirmModal.show .confirm-ok"))
                message = self.page.locator(".alert", has_text="Удаление счёта невозможно")
                self.assertInside(message, "отказ в удалении")
                self.assertFits("отказ в удалении")
                self.shot(f"schet-ne-udalyaetsya-{width}")
        self.assertNoPageProblems()

    def test_numbering_settings(self):
        self.user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0])
        for org in (self.org, self.free_org):
            Invoice.objects.create(organization=org, warehouse=self.wh, customer=self.party)
        for width in WIDTHS:
            with self.at(width, "numbering_settings"):
                self.assertFits("настройки нумерации")
                self.shot(f"numeraciya-{width}", full=True)
        self.assertNoPageProblems()
