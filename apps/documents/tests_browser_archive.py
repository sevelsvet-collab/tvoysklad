"""«Скачать PDF (ZIP)» в списках счетов и отгрузок — в настоящем браузере (Chromium, Playwright).

Отметка строк → окно → форма → настоящее скачивание: содержимое сохранённого файла сверяется с
отмеченными документами. Страница не перезагружается: адрес с фильтрами, прокрутка и отметки строк
после скачивания и после ошибки прежние. Движок PDF, кроме одного теста, подменён — здесь проверяется
интерфейс, а не вёрстка. Пропуск — только без Playwright, Chromium или CDN (tag browser).
"""
import io
import threading
import zipfile
from unittest import mock

from django.test import tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.finance.models import Account, Payment
from apps.sales.models import Invoice, Shipment

from . import archive
from . import views as print_views
from .tests_archive import fake_pdf
from .tests_browser_product_create import BrowserWorld


@tag("browser")
class ArchiveBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.product = Product.objects.create(name="Кабель", unit=self.unit)
        self.service = Product.objects.create(name="Доставка", unit=self.unit, item_type=Product.TYPE_SERVICE)
        self.engine = None
        patch = mock.patch.object(print_views, "render_pdf", side_effect=lambda *args, **kwargs: self.render(*args, **kwargs))
        self.calls = patch.start()
        self.addCleanup(patch.stop)

    def render(self, html, base_url=None):
        return (self.engine or fake_pdf)(html, base_url)

    def shipments(self, count, products=None, start=1):
        made = []
        for n in range(start, start + count):
            shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                               number=f"{n:05d}")
            for product in products or [self.product, self.service]:
                shipment.lines.create(product=product, quantity=1, price=10, vat_rate="none")
            made.append(shipment)
        return made

    # ----- помощники страницы

    def open_list(self, name, query=""):
        self.open(name)
        if query:
            self.page.goto(self.live_server_url + reverse(name) + query)
            self.page.wait_for_load_state("load")

    def check(self, *documents):
        for document in documents:
            self.page.locator(f'.list-check[value="{document.pk}"]').check()

    def checked(self):
        return self.page.locator(".list-check:checked").evaluate_all("items => items.map((item) => Number(item.value))")

    @property
    def dialog(self):
        return self.page.locator("#archive-dialog")

    def open_dialog(self):
        self.page.locator(".list-bulk-menu").click()
        self.page.locator('[data-bs-target="#archive-dialog"]').click()
        self.page.locator("#archive-dialog.show").wait_for()
        self.page.wait_for_function("() => { const m = bootstrap.Modal.getInstance(document.getElementById("
                                    "'archive-dialog')); return m && m._isShown && !m._isTransitioning; }")

    def submit(self):
        return self.dialog.get_by_role("button", name="Скачать ZIP")

    def download(self):
        """Нажать «Скачать ZIP» → (имя файла, {имя PDF: содержимое})."""
        with self.page.expect_download() as info:
            self.submit().click()
        with open(info.value.path(), "rb") as fh:
            pack = zipfile.ZipFile(io.BytesIO(fh.read()))
        self.assertIsNone(pack.testzip())
        self.dialog.locator(".archive-status", has_text="Готово").wait_for()
        return info.value.suggested_filename, {name: pack.read(name).decode("utf-8") for name in pack.namelist()}

    def error(self, text):
        self.dialog.locator(".archive-error", has_text=text).wait_for()
        self.assertTrue(self.dialog.locator(".archive-status").is_hidden())
        return self.dialog.locator(".archive-error").inner_text()

    def place(self):
        return self.page.evaluate("() => ({url: location.href, y: Math.round(scrollY), mark: window.notReloaded})")

    # ----- сценарии

    def test_choose_rows_and_form_then_download(self):
        """Фильтр, вторая страница, прокрутка: скачивание и повтор другой формой ничего не сбивают."""
        made = self.shipments(45)
        self.shipments(3, start=900)
        self.open_list("shipment_list", "?q=000&sort=number&per_page=20&page=2")
        chosen = [made[22], made[27], made[35]]                       # все — на второй странице
        self.check(*chosen)
        # прокрутка, при которой панель с действиями ещё видна: к ней пользователь прокручивает сам
        self.page.evaluate("""() => {
          window.notReloaded = true;
          const bar = document.querySelector('.list-toolbar').getBoundingClientRect().top + scrollY;
          const top = document.elementFromPoint(5, 5).closest('header, nav');
          window.scrollTo({top: bar - (top ? top.offsetHeight : 0) - 10, behavior: 'instant'});
        }""")
        before = self.place()
        self.assertGreater(before["y"], 0)
        self.open_dialog()
        self.assertEqual(self.dialog.locator(".archive-count").inner_text(), "3")
        self.assertTrue(self.submit().is_disabled(), "форма ещё не выбрана")
        self.dialog.get_by_label("ТОРГ-12").check()
        filename, files = self.download()
        self.assertRegex(filename, r"^ТОРГ-12 — 3 шт\. — .*\.zip$")
        self.assertEqual(len(files), 3)
        for shipment, (name, html) in zip(chosen, files.items()):
            self.assertIn(f"ТОРГ-12 № {shipment.number} от ", name)
            self.assertIn("Плательщик НДС", name)
            self.assertIn(shipment.number, html)
        self.assertIn(filename, self.dialog.locator(".archive-status").inner_text())
        # повтор другой формой, не закрывая окна
        self.dialog.get_by_label("Акт").check()
        self.assertTrue(self.dialog.locator(".archive-status").is_hidden())
        filename, files = self.download()
        self.assertTrue(filename.startswith("Акты — 3 шт."))
        self.assertTrue(all(name.startswith("Акт № ") for name in files))
        self.dialog.get_by_role("button", name="Закрыть").last.click()
        self.dialog.wait_for(state="hidden")
        self.assertEqual(self.place(), before)
        self.assertEqual(sorted(self.checked()), sorted(item.pk for item in chosen))
        self.assertNoPageProblems()

    def test_invoices_plain_and_with_qr(self):
        """Обычный счёт выбран сразу. С QR-кодом — у оплаченного кода нет: окно говорит об этом."""
        type(self.org).objects.update(full_name="ООО «Вымышленная»", inn="7700000019", bank_name="АО «Придуманный банк»", bik="044525019",
                                      bank_account="40702810000000000019", corr_account="30101810000000000019")
        invoices = []
        for org in (self.org, self.free_org):
            invoice = Invoice.objects.create(organization=org, warehouse=self.wh, customer=self.party, number="00001")
            invoice.lines.create(product=self.product, quantity=1, price=10, vat_rate="none")
            invoices.append(invoice)
        self.open_list("invoice_list")
        self.page.locator("[data-list-select-all]").check()
        self.open_dialog()
        self.assertTrue(self.dialog.locator("#archive-invoice").is_checked())
        filename, files = self.download()
        self.assertRegex(filename, r"^Счета на оплату — 2 шт\.")
        self.assertEqual(len(files), 2)
        self.assertEqual({name.rsplit(" — ", 1)[1] for name in files}, {"Плательщик НДС.pdf", "Без НДС.pdf"})
        self.assertNotIn("Без QR-кода", self.dialog.locator(".archive-status").inner_text())
        account, _ = Account.ensure_default(Account.KIND_BANK, self.org)
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.org, account=account, invoice=invoices[0],
                               counterparty=self.party, amount=10).post()
        self.dialog.get_by_label("Счёт на оплату с QR-кодом").check()
        filename, files = self.download()
        self.assertTrue(filename.startswith("Счета на оплату с QR-кодом — 2 шт."))
        self.assertEqual({name.split(" № ")[0]: "data:image/png;base64," in html for name, html in files.items()},
                         {"Счёт на оплату": False, "Счёт на оплату с QR-кодом": True})
        self.assertIn("Без QR-кода — 1 из 2", self.dialog.locator(".archive-status").inner_text())
        self.assertNoPageProblems()

    def test_clear_error_then_success(self):
        goods, = self.shipments(1, [self.product])
        both, = self.shipments(1, start=2)
        self.open_list("shipment_list", "?sort=number&per_page=50")
        self.page.evaluate("() => { window.notReloaded = true; }")
        before = self.place()
        self.check(goods, both)
        self.open_dialog()
        self.dialog.get_by_label("Акт").check()
        self.submit().click()
        text = self.error("Форма «Акт» не подходит")
        self.assertIn(f"№ {goods.number} от ", text)
        self.assertNotIn(both.number, text)
        self.assertEqual(self.calls.call_count, 0)
        # другая форма — сразу, без новой отметки строк
        self.dialog.get_by_label("УПД").check()
        self.assertTrue(self.dialog.locator(".archive-error").is_hidden())
        self.assertEqual(len(self.download()[1]), 2)
        # документ удалили в другой вкладке: архива нет, страница и отметки прежние
        Shipment.objects.filter(pk=both.pk).delete()
        self.submit().click()
        self.error("Часть выбранных документов недоступна")
        # сбой движка: назван документ, подробности — в журнале
        self.dialog.get_by_role("button", name="Закрыть").last.click()
        self.dialog.wait_for(state="hidden")
        self.page.locator(f'.list-check[value="{both.pk}"]').uncheck()
        self.open_dialog()
        self.assertTrue(self.dialog.locator(".archive-error").is_hidden())

        def broken(html, base_url=None):
            raise RuntimeError("внутренняя подробность")

        self.engine = broken
        with self.assertLogs("apps.documents.archive", "ERROR"):
            self.submit().click()
            text = self.error("Не удалось сформировать PDF")
        self.assertIn(goods.number, text)
        self.assertNotIn("внутренняя", text)
        self.engine = None
        self.assertEqual(len(self.download()[1]), 1)
        self.assertEqual(self.place(), before)
        self.assertNoPageProblems()

    def test_second_start_is_blocked_and_cancel_allows_retry(self):
        shipment, = self.shipments(1)
        entered, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow(html, base_url=None):
            entered.set()
            go.wait(20)
            return fake_pdf(html, base_url)

        self.engine = slow
        self.open_list("shipment_list")
        requests = []
        self.page.on("request", lambda r: requests.append(r) if r.method == "POST" else None)
        self.check(shipment)
        self.open_dialog()
        self.dialog.get_by_label("УПД").check()
        self.submit().click()
        self.dialog.locator(".archive-status", has_text="Формируется архив: «УПД», документов — 1").wait_for()
        self.assertTrue(entered.wait(10))
        self.assertTrue(self.submit().is_disabled())
        self.assertTrue(self.dialog.get_by_label("Акт").is_disabled())
        self.page.evaluate("() => document.querySelector('#archive-dialog form').requestSubmit()")
        self.assertEqual(len(requests), 1, "повторный запуск не уходит")
        # отмена: ожидание прервано, файла нет; сервер ещё занят прежним архивом
        self.dialog.get_by_role("button", name="Отменить").click()
        self.dialog.wait_for(state="hidden")
        self.open_dialog()
        self.assertTrue(self.dialog.locator(".archive-error").is_hidden())
        self.submit().click()
        self.error("Сейчас формируется другой архив")
        self.assertEqual(self.calls.call_count, 1)
        go.set()
        self.engine = None
        for _ in range(100):                    # сервер закончил прежний архив и освободил право
            try:
                with archive._slot():
                    break
            except archive.ArchiveError:
                self.page.wait_for_timeout(100)
        self.assertEqual(len(self.download()[1]), 1)
        self.assertNoPageProblems()

    def test_limit_is_explained_before_request(self):
        self.shipments(archive.MAX_DOCUMENTS + 3)
        self.open_list("shipment_list", "?per_page=50")
        requests = []
        self.page.on("request", lambda r: requests.append(r) if r.method == "POST" else None)
        self.page.locator("[data-list-select-all]").check()
        self.open_dialog()
        self.error(f"не больше {archive.MAX_DOCUMENTS}. Снимите отметку с лишних строк (3)")
        self.dialog.get_by_label("УПД").check()
        self.error(f"не больше {archive.MAX_DOCUMENTS}")
        self.assertTrue(self.submit().is_disabled())
        self.assertEqual(requests, [])
        # на странице в 20 строк «Выбрать все» — только её строки, остальные страницы не выбираются
        self.open_list("shipment_list", "?per_page=20")
        self.page.locator("[data-list-select-all]").check()
        self.open_dialog()
        self.assertEqual(self.dialog.locator(".archive-count").inner_text(), "20")
        self.dialog.get_by_label("УПД").check()
        self.assertEqual(len(self.download()[1]), 20)
        self.assertNoPageProblems()

    def test_lost_connection_and_finished_session(self):
        shipment, = self.shipments(1)
        self.open_list("shipment_list")
        self.check(shipment)
        self.open_dialog()
        self.dialog.get_by_label("УПД").check()
        url = f"**{reverse('print_shipments_archive')}"
        self.page.route(url, lambda route: route.abort())
        self.submit().click()
        self.error("Связь с сервером прервалась")
        self.page.unroute(url)
        # файл передан не целиком: неполный архив не сохраняется
        downloads = []
        self.page.on("download", lambda item: downloads.append(item))
        self.page.route(url, lambda route: route.fulfill(
            status=200, headers={"Content-Type": "application/zip", "Content-Length": "999"}, body=b"PK"))
        self.submit().click()
        self.error("архив не скачан")
        self.assertEqual(downloads, [])
        self.page.unroute(url)
        self.page.route(url, lambda route: route.fulfill(status=502, content_type="text/html", body="<h1>Bad</h1>"))
        self.submit().click()
        self.error("ответ 502")
        self.page.unroute(url)
        self.assertEqual(len(self.download()[1]), 1)
        self.context.clear_cookies(name="sessionid")
        self.submit().click()
        self.error("войдите снова")
        self.assertEqual(self.js_errors, [])

    def test_real_engine(self):
        """Движок локальной разработки внутри живого сервера: в скачанном файле — настоящий PDF."""
        shipment, = self.shipments(1)
        mock.patch.stopall()
        self.open_list("shipment_list")
        self.check(shipment)
        self.open_dialog()
        self.dialog.get_by_label("Товарный чек").check()
        with self.page.expect_download(timeout=60000) as info:
            self.submit().click()
        with zipfile.ZipFile(info.value.path()) as pack:
            name, = pack.namelist()
            self.assertTrue(pack.read(name).startswith(b"%PDF-1"))
        self.assertNoPageProblems()
