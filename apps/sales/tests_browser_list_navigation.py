"""Возврат к исходному документу и состояние списков — в настоящем браузере (Chromium, Playwright).

Пользовательские сценарии счетов покупателям и отгрузок: фильтр, сортировка щелчком по
столбцу, страница, размер страницы и прокрутка → карточка → «Закрыть» или кнопка «Назад»
браузера → тот же список: те же значения фильтра, порядок и строки, та же прокрутка,
подсвеченная строка, из которой открывали карточку. Цепочка через карточку контрагента,
две вкладки, новый контекст браузера с запомненным видом, пользователи и разделы, сброс
фильтра, удалённый и больше не подходящий документ, исчезнувшая страница, прямой вход в
карточку, недоступное хранилище, чужой адрес возврата, отметки строк и свежие данные.

Два посещения одного и того же адреса списка в истории вкладки — у каждого своя прокрутка
и строка («Назад» и «Вперёд»). Документы, созданные из счёта (платёж, отгрузка): «Закрыть»
ведёт в счёт, его «Закрыть» — в исходный список, хотя другая вкладка в это время меняет
запомненный вид; длинные фильтры, которые не помещаются в адрес карточки.

Проверяется то, что видит пользователь (значения полей, строки, видимость строки), а не
только адрес. Серверные проверки тех же правил — apps/core/tests_list_navigation.py и
apps/core/tests_return_chains.py.
Пропуск — только без Playwright, Chromium или CDN Bootstrap (tag browser).
"""
import re
from datetime import date, timedelta
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.core import roles
from apps.core.models import ListPreference
from apps.documents.tests_browser_product_create import PAGE_LOAD, WAIT, BrowserWorld
from apps.finance.models import Payment
from apps.partners.models import Counterparty

from .models import Invoice, Shipment

User = get_user_model()

# Хранилища браузера недоступны (запрет сайта, режим приватности): любое обращение — ошибка
NO_STORAGE = """
for (const name of ['sessionStorage', 'localStorage']) {
  Object.defineProperty(window, name, {
    configurable: true,
    get() { throw new DOMException('Хранилище недоступно', 'SecurityError'); },
  });
}
"""

STATE = """() => {
  const values = {};
  for (const el of document.getElementById('list-filter-form').elements) {
    if (el.name && el.value && el.type !== 'submit' && el.type !== 'button') values[el.name] = el.value;
  }
  const sorted = document.querySelector('th[aria-sort]');
  const active = document.querySelector('.pagination .page-item.active');
  return {
    path: location.pathname,
    query: Object.fromEntries(new URLSearchParams(location.search)),
    fields: values,
    sort: sorted ? [sorted.textContent.trim(), sorted.getAttribute('aria-sort')] : null,
    page: active ? active.textContent.trim() : '1',
    size: document.getElementById('per-page-select').value,
    rows: [...document.querySelectorAll('tr[data-row-id]')].map((r) => Number(r.dataset.rowId)),
  };
}"""

RETURNED = """() => {
  const rows = document.querySelectorAll('tr.list-row-return');
  if (rows.length !== 1) return rows.length ? 'несколько' : null;
  const box = rows[0].getBoundingClientRect();
  return {id: Number(rows[0].dataset.rowId), visible: box.top >= 0 && box.bottom <= window.innerHeight};
}"""


@tag("browser")
class ListNavigationBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.other = Counterparty.objects.create(name="Посторонний", partner_type=Counterparty.TYPE_CUSTOMER)

    # ----- данные

    def make_invoices(self, count, customer=None, start=0):
        return [Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=customer or self.party,
                                       date=date(2026, 1, 1) + timedelta(days=start + i)) for i in range(count)]

    def add_line(self, invoice_id):
        product = Product.objects.get_or_create(name="Товар для счёта", unit=self.unit)[0]
        Invoice.objects.get(pk=invoice_id).lines.create(product=product, quantity=1, price=100, vat_rate="none")

    def make_shipments(self, count, customer=None, start=0):
        return [Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=customer or self.party,
                                        date=date(2026, 1, 1) + timedelta(days=start + i)) for i in range(count)]

    @staticmethod
    def by_number(docs):
        return [doc.pk for doc in sorted(docs, key=lambda doc: doc.number)]

    # ----- браузер

    def tab(self, context=None):
        page = (context or self.context).new_page()
        page.on("pageerror", lambda exc: self.js_errors.append(f"{exc.name}: {exc.message} @ {page.url}"))
        page.on("dialog", self._on_dialog)
        return page

    def login_context(self, user, init_script=None):
        """Новый контекст браузера (как перезапуск браузера) с входом пользователя."""
        self.client.force_login(user)
        context = self.browser.new_context(locale="ru-RU")
        context.add_cookies([{"name": "sessionid", "value": self.client.cookies["sessionid"].value,
                              "url": self.live_server_url}])
        context.set_default_timeout(WAIT)
        context.set_default_navigation_timeout(PAGE_LOAD)
        if init_script:
            context.add_init_script(init_script)
        self.addCleanup(context.close)
        return context

    def goto(self, url, page=None):
        page = page or self.page
        response = page.goto(self.live_server_url + url)
        self.assertTrue(response.ok, f"{url}: HTTP {response.status}")
        page.wait_for_load_state("load")

    def click(self, locator, page=None):
        page = page or self.page
        with page.expect_navigation():
            locator.click()
        page.wait_for_load_state("load")

    def back(self, page=None):
        page = page or self.page
        page.go_back(wait_until="load")

    def state(self, page=None):
        """То, что видит пользователь в списке: адрес, поля фильтра, сортировка, страница, размер, строки."""
        return (page or self.page).evaluate(STATE)

    def returned(self, page=None):
        """Подсвеченная строка возврата: {id, visible} или None."""
        return (page or self.page).evaluate(RETURNED)

    def scroll_y(self, page=None):
        return (page or self.page).evaluate("window.scrollY")

    def path(self, page=None):
        return (page or self.page).evaluate("location.pathname")

    def new_tab(self, opened):
        """Вкладка, открытая щелчком по ссылке. Сначала в ней пустая страница about:blank, и её
        «load» может наступить раньше перехода — ждём, пока вкладка уйдёт со стартовой страницы."""
        page = opened.value
        page.wait_for_url(re.compile(r"^https?://"))
        page.wait_for_load_state("load")
        return page

    # ----- действия пользователя в списке

    def filter_by(self, page=None, **values):
        page = page or self.page
        if not page.locator("#filter-panel").is_visible():
            page.locator("[data-filter-toggle]").click()
        for name, value in values.items():
            field = page.locator(f'#filter-panel [name="{name}"]')
            if field.evaluate("el => el.tagName") == "SELECT":
                field.select_option(value)
            else:
                field.fill(value)
        self.click(page.get_by_role("button", name="Найти"), page)

    def sort_by(self, label, page=None):
        page = page or self.page
        self.click(page.locator("thead a.list-sort").filter(has_text=label), page)

    def go_page(self, number, page=None):
        page = page or self.page
        self.click(page.locator(".pagination a.page-link").filter(has_text=re.compile(rf"^{number}$")), page)

    def size(self, value, page=None):
        page = page or self.page
        with page.expect_navigation():
            page.select_option("#per-page-select", str(value))
        page.wait_for_load_state("load")

    def scroll_and_pick(self, page=None):
        """Пролистать список колесом мыши вниз и выбрать последнюю целиком видимую строку."""
        page = page or self.page
        page.mouse.move(600, 400)
        page.mouse.wheel(0, 2000)
        page.wait_for_function("window.scrollY > 0")
        self.settle(page)
        pk = page.evaluate("""() => {
          const seen = [...document.querySelectorAll('tr[data-row-id]')].filter((r) => {
            const box = r.getBoundingClientRect(); return box.top >= 0 && box.bottom <= window.innerHeight;
          });
          return Number(seen[seen.length - 1].dataset.rowId);
        }""")
        return pk, self.scroll_y(page)

    @staticmethod
    def settle(page):
        """Дождаться конца прокрутки (колесо мыши прокручивает плавно): 150 мс без движения."""
        page.evaluate("""() => new Promise((done) => {
          let y = window.scrollY, still = performance.now();
          (function check() {
            if (window.scrollY !== y) { y = window.scrollY; still = performance.now(); }
            if (performance.now() - still >= 150) done(); else requestAnimationFrame(check);
          })();
        })""")

    def pick_after(self, dy, page=None):
        """Пролистать колесом мыши на dy и выбрать первую целиком видимую строку."""
        page = page or self.page
        page.mouse.move(600, 400)
        page.mouse.wheel(0, dy)
        page.wait_for_function("window.scrollY > 0")
        self.settle(page)
        pk = page.evaluate("""() => Number([...document.querySelectorAll('tr[data-row-id]')].find((r) => {
          const box = r.getBoundingClientRect(); return box.top >= 0 && box.bottom <= window.innerHeight;
        }).dataset.rowId)""")
        return pk, self.scroll_y(page)

    def open_row(self, pk, page=None):
        """Щелчок по строке (ячейка номера) — карточка документа в этой же вкладке."""
        page = page or self.page
        self.click(page.locator(f'tr[data-row-id="{pk}"] td').nth(1), page)

    def close(self, page=None):
        page = page or self.page
        self.click(page.get_by_role("link", name="Закрыть", exact=True), page)

    def assertBackAt(self, before, pk, y, page=None):
        """Тот же список: поля, порядок, страница, размер, строки; строка видна и подсвечена; та же прокрутка."""
        page = page or self.page
        self.assertEqual(self.state(page), before)
        self.assertEqual(self.returned(page), {"id": pk, "visible": True})
        self.assertAlmostEqual(self.scroll_y(page), y, delta=2)

    def prepared_invoice_list(self):
        """Счета: фильтр по покупателю, сортировка по номеру, вторая страница — всё щелчками."""
        mine = self.make_invoices(45)
        self.make_invoices(5, self.other, start=100)
        self.open("invoice_list")
        self.filter_by(partner="Контраг")
        self.sort_by("№")
        self.go_page(2)
        before = self.state()
        self.assertEqual(before["query"], {"partner": "Контраг", "sort": "number", "per_page": "20", "page": "2"})
        self.assertEqual((before["fields"]["partner"], before["sort"], before["page"], before["size"]),
                         ("Контраг", ["№", "ascending"], "2", "20"))
        self.assertEqual(before["rows"], self.by_number(mine)[20:40])
        return mine, before

    # ----- счета и отгрузки: «Закрыть» и «Назад»

    def test_invoices_close_returns_to_same_list_and_row(self):
        _, before = self.prepared_invoice_list()
        pk, y = self.scroll_and_pick()
        self.assertGreater(y, 100)
        self.open_row(pk)
        self.assertEqual(self.path(), reverse("invoice_edit", args=[pk]))
        self.close()
        self.assertEqual(self.page.evaluate("location.hash"), f"#row-{pk}")
        self.assertBackAt(before, pk, y)
        self.assertNoPageProblems()

    def test_invoices_browser_back_returns_to_same_list_and_row(self):
        _, before = self.prepared_invoice_list()
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        self.back()
        self.assertBackAt(before, pk, y)
        self.assertNoPageProblems()

    def test_shipments_close_and_back(self):
        mine = self.make_shipments(45)
        self.make_shipments(5, self.other, start=100)
        self.open("shipment_list")
        self.filter_by(partner="Контраг", status="draft")
        self.sort_by("№")
        self.sort_by("№")                                           # повторный щелчок — в обратную сторону
        self.go_page(2)
        before = self.state()
        self.assertEqual(before["query"], {"partner": "Контраг", "status": "draft", "sort": "-number",
                                           "per_page": "20", "page": "2"})
        self.assertEqual(before["sort"], ["№", "descending"])
        self.assertEqual(before["rows"], list(reversed(self.by_number(mine)))[20:40])
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        self.assertEqual(self.path(), reverse("shipment_edit", args=[pk]))
        self.close()
        self.assertBackAt(before, pk, y)
        other = before["rows"][2]
        self.page.evaluate("window.scrollTo(0, 0)")
        self.open_row(other)
        self.back()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.returned(), {"id": other, "visible": True})
        self.assertNoPageProblems()

    # ----- цепочка через карточку контрагента

    def test_counterparty_chain_from_invoice(self):
        _, before = self.prepared_invoice_list()
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        card = self.page.url
        self.click(self.page.locator(".ac-open"))
        self.assertEqual(self.path(), reverse("counterparty_edit", args=[self.party.pk]))
        self.close()
        self.assertEqual(self.page.url, card)                      # тот же счёт, с тем же возвратом
        self.close()
        self.assertBackAt(before, pk, y)
        self.assertNoPageProblems()

    def test_counterparty_chain_from_shipment_and_from_list_row(self):
        self.make_shipments(45)
        self.open("shipment_list")
        self.filter_by(partner="Контраг")
        self.go_page(2)
        before = self.state()
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        card = self.page.url
        self.click(self.page.locator(".ac-open"))
        self.close()
        self.assertEqual(self.page.url, card)
        self.close()
        self.assertBackAt(before, pk, y)
        # наименование покупателя в строке — ссылка на контрагента; «Закрыть» — к той же строке
        row = before["rows"][1]
        self.click(self.page.locator(f'tr[data-row-id="{row}"] a.list-party-link'))
        self.assertEqual(self.path(), reverse("counterparty_edit", args=[self.party.pk]))
        self.close()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.returned(), {"id": row, "visible": True})
        self.assertNoPageProblems()

    def test_links_open_in_new_tab_by_usual_means(self):
        invoice, = self.make_invoices(1)
        self.open("invoice_list")
        link = self.page.locator(f'tr[data-row-id="{invoice.pk}"] a.list-party-link')
        with self.context.expect_page() as opened:
            link.click(button="middle")              # колесо мыши; Ctrl+щелчок безголовый Chromium не моделирует
        new = self.new_tab(opened)
        self.assertEqual(self.path(new), reverse("counterparty_edit", args=[self.party.pk]))
        self.assertEqual(self.path(), reverse("invoice_list"))       # исходная вкладка осталась в списке
        new.close()
        self.open_row(invoice.pk)
        with self.context.expect_page() as opened:
            self.page.locator(".ac-open").click(button="middle")
        new = self.new_tab(opened)
        self.assertEqual(self.path(new), reverse("counterparty_edit", args=[self.party.pk]))
        self.assertEqual(self.path(), reverse("invoice_edit", args=[invoice.pk]))
        new.close()
        # новый счёт: кнопка неактивна, пока покупатель не выбран; выбранный — в новой вкладке
        self.goto(reverse("invoice_create"))
        button = self.page.locator(".ac-open")
        self.assertIn("disabled", button.get_attribute("class"))
        box = self.page.locator('.ac-value[name="customer"]').locator("xpath=..").locator(".ac-input")
        box.click()
        box.fill("Посторон")
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Посторонний").click()
        self.assertNotIn("disabled", button.get_attribute("class"))
        with self.page.expect_popup() as opened:
            button.click()
        new = self.new_tab(opened)
        self.assertEqual(self.path(new), reverse("counterparty_edit", args=[self.other.pk]))
        self.assertEqual(self.path(), reverse("invoice_create"))     # заполненная форма не потеряна
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.js_errors, [])

    # ----- вкладки, перезапуск браузера, пользователи и разделы

    def test_two_tabs_keep_their_own_lists(self):
        mine = self.make_invoices(45)
        self.open("invoice_list")
        first = self.page
        self.filter_by(partner="Контраг")
        self.sort_by("№")
        self.go_page(2)
        state_a = self.state(first)
        second = self.tab()
        self.goto(reverse("invoice_list"), second)                  # вход из меню — запомненный вид первой
        self.assertEqual((self.state(second)["fields"].get("partner"), self.state(second)["sort"]),
                         ("Контраг", ["№", "ascending"]))
        self.filter_by(second, partner="")
        self.size(50, second)
        self.sort_by("№", second)                                   # был по возрастанию — теперь по убыванию
        state_b = self.state(second)
        self.assertEqual(state_b["query"], {"sort": "-number", "per_page": "50"})
        self.assertEqual(len(state_b["rows"]), 45)
        # первая вкладка: карточка и «Закрыть» — её собственный список, не вид второй вкладки
        pk, y = self.scroll_and_pick(first)
        self.open_row(pk, first)
        self.close(first)
        self.assertBackAt(state_a, pk, y, first)
        self.go_page(1, first)
        self.assertEqual(self.state(first)["query"],
                         {"partner": "Контраг", "sort": "number", "per_page": "20", "page": "1"})
        self.assertEqual(self.state(first)["rows"], self.by_number(mine)[:20])
        # вторая вкладка после обновления — тоже своя
        second.reload(wait_until="load")
        self.assertEqual(self.state(second), state_b)
        self.assertNoPageProblems()

    def test_view_survives_browser_restart_per_user_and_section(self):
        self.make_invoices(60)
        self.make_shipments(3)
        self.open("invoice_list")
        self.filter_by(partner="Контраг", status="draft")
        self.size(50)
        self.sort_by("Контрагент")
        shown = self.state()
        self.page.close()
        # «перезапуск»: новый контекст (без вкладок и хранилища прежнего), новый вход того же
        # пользователя, вход в раздел из меню
        page = self.tab(self.login_context(self.user))
        self.goto("/", page)
        self.click(page.locator("a.topbar-item", has_text="Продажи"), page)
        self.click(page.locator("a.submenu-item", has_text="Счета покупателям"), page)
        restored = self.state(page)
        self.assertEqual({k: restored[k] for k in ("fields", "sort", "size", "rows", "query")},
                         {k: shown[k] for k in ("fields", "sort", "size", "rows", "query")})
        # другой раздел — свой вид (по умолчанию)
        self.goto(reverse("shipment_list"), page)
        self.assertEqual((self.state(page)["size"], self.state(page)["fields"]), ("20", {"per_page": "20"}))
        # другой пользователь в том же браузере — свой вид
        other = User.objects.create_user("m2", password="pass12345")
        other.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))
        page = self.tab(self.login_context(other))
        self.goto(reverse("invoice_list"), page)
        self.assertEqual((self.state(page)["size"], self.state(page)["fields"], len(self.state(page)["rows"])),
                         ("20", {"per_page": "20"}, 20))
        self.assertEqual(self.js_errors, [])

    # ----- размер страницы, неверные параметры, сброс

    def test_page_sizes_and_invalid_parameters(self):
        docs = self.make_invoices(105)
        newest = [doc.pk for doc in reversed(docs)]
        self.open("invoice_list")
        self.assertEqual((self.state()["size"], self.state()["rows"]), ("20", newest[:20]))
        self.assertEqual(self.page.locator("#per-page-select option").all_inner_texts(), ["20", "50", "100"])
        self.go_page(2)
        self.size(50)
        self.assertEqual((self.state()["page"], self.state()["rows"]), ("1", newest[:50]))    # первая страница
        self.size(100)
        self.assertEqual(self.state()["rows"], newest[:100])
        for query, rows, page, size in (("per_page=abc&page=999", newest[100:], "6", "20"),
                                        ("per_page=-5&page=0", newest[:20], "1", "20"),
                                        ("per_page=500&page=2", newest[100:], "2", "100"),
                                        ("per_page=10&page=x", newest[:20], "1", "20")):
            self.goto(reverse("invoice_list") + "?" + query)
            state = self.state()
            self.assertEqual((state["rows"], state["page"], state["size"]), (rows, page, size), query)
        self.assertNoPageProblems()

    def test_reset_clears_filters_but_keeps_sort_and_size(self):
        self.make_invoices(30)
        self.make_invoices(5, self.other, start=100)
        self.open("invoice_list")
        self.filter_by(partner="Контраг", status="draft")
        self.size(50)
        self.sort_by("№")
        if not self.page.locator("#filter-panel").is_visible():
            self.page.locator("[data-filter-toggle]").click()
        self.click(self.page.get_by_role("link", name="Очистить"))
        state = self.state()
        self.assertEqual(state["fields"], {"sort": "number", "per_page": "50"})
        self.assertEqual((state["sort"], state["size"], len(state["rows"])), (["№", "ascending"], "50", 35))
        self.goto(reverse("invoice_list"))                          # запомненные фильтры тоже сброшены
        self.assertEqual(self.state()["query"], {"sort": "number", "per_page": "50"})
        self.assertNoPageProblems()

    # ----- документ удалён, больше не подходит под фильтр, страницы больше нет

    def test_deleted_document_returns_to_nearest_position(self):
        mine, before = self.prepared_invoice_list()
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        self.page.locator('button[formaction*="/delete/"]').click()
        self.page.locator("#confirmModal .confirm-ok").wait_for(state="visible")
        with self.page.expect_navigation():
            self.page.locator("#confirmModal .confirm-ok").click()
        self.page.wait_for_load_state("load")
        state = self.state()
        self.assertEqual({k: state[k] for k in ("query", "fields", "sort", "page", "size")},
                         {k: before[k] for k in ("query", "fields", "sort", "page", "size")})
        self.assertNotIn(pk, state["rows"])
        self.assertEqual(state["rows"], [row for row in self.by_number(mine) if row != pk][20:40])
        self.assertIsNone(self.returned())
        self.assertAlmostEqual(self.scroll_y(), y, delta=60)        # прежнее место (строкой выше — не страшно)
        self.assertIn("удалён", self.page.locator(".alert").first.inner_text())
        self.assertNoPageProblems()

    def test_document_no_longer_matching_filter_and_vanished_page(self):
        docs = self.make_invoices(21)
        self.open("invoice_list")
        self.filter_by(status="draft")
        self.go_page(2)
        only, = self.state()["rows"]
        self.add_line(only)                                     # пустой счёт не выставить
        self.open_row(only)
        self.click(self.page.locator('button[form="doc-action"][formaction*="/post/"]'))   # «Выставить»
        self.close()
        state = self.state()
        # фильтр не снят, чтобы показать строку; страницы 2 больше нет — последняя доступная
        self.assertEqual((state["fields"]["status"], state["page"], self.returned()), ("draft", "1", None))
        self.assertEqual(state["rows"], [doc.pk for doc in reversed(docs) if doc.pk != only])
        self.assertNoPageProblems()

    # ----- прямой вход, хранилище, чужой адрес

    def test_direct_card_entry_closes_to_list(self):
        invoice, = self.make_invoices(1)
        self.open("invoice_edit", invoice.pk)
        self.close()
        self.assertEqual(self.path(), reverse("invoice_list"))
        self.assertEqual(self.page.evaluate("location.hash"), "")
        self.assertIsNone(self.returned())
        self.assertNoPageProblems()

    def test_unavailable_storage_does_not_break_navigation(self):
        self.make_invoices(45)
        self.page = None                    # BrowserWorld.open откроет вкладку в новом контексте
        self.context = self.login_context(self.user, NO_STORAGE)
        self.open("invoice_list")
        self.assertTrue(self.page.evaluate("() => { try { sessionStorage; return false; } catch (e) { return true; } }"))
        self.sort_by("№")
        self.go_page(2)
        before = self.state()
        pk, _ = self.scroll_and_pick()
        self.open_row(pk)
        self.close()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.returned(), {"id": pk, "visible": True})
        self.open_row(before["rows"][0])
        self.back()
        self.assertEqual(self.state(), before)
        self.assertNoPageProblems()

    def test_foreign_return_address_stays_on_site(self):
        invoice, = self.make_invoices(1)
        shipment, = self.make_shipments(1)
        self.open("invoice_list")
        for card, back, target in (("invoice_edit", "//evil.example", "invoice_list"),
                                   ("invoice_edit", "https://evil.example/", "invoice_list"),
                                   ("shipment_edit", "javascript:alert(1)", "shipment_list"),
                                   ("shipment_edit", "list:evil@1", "shipment_list")):
            pk = invoice.pk if card == "invoice_edit" else shipment.pk
            self.goto(reverse(card, args=[pk]) + "?back=" + back.replace(":", "%3A").replace("/", "%2F"))
            self.close()
            self.assertTrue(self.page.url.startswith(self.live_server_url + reverse(target)), (back, self.page.url))
        self.assertNoPageProblems()

    # ----- отметки строк и свежие данные после «Назад»

    def test_back_shows_current_data_and_no_restored_checks(self):
        docs = self.make_invoices(5)
        self.open("invoice_list")
        target = docs[2].pk
        self.add_line(target)                                   # пустой счёт не выставить
        self.page.locator(f'tr[data-row-id="{docs[0].pk}"] .list-check').check()
        self.assertEqual(self.page.locator(".list-bulk-count").first.inner_text(), "1")
        self.open_row(target)
        self.click(self.page.locator('button[form="doc-action"][formaction*="/post/"]'))   # «Выставить»
        while self.path() != reverse("invoice_list"):
            self.back()
        row = self.page.locator(f'tr[data-row-id="{target}"]')
        self.assertIn("Выставлен", row.inner_text())                # не прежняя копия страницы
        self.assertEqual(self.page.locator(".list-check:checked").count(), 0)
        self.assertEqual(self.page.locator(".list-bulk-count").first.inner_text(), "0")
        self.assertEqual(self.returned(), {"id": target, "visible": True})
        self.assertNoPageProblems()

    def test_page_restored_from_browser_cache_is_reloaded(self):
        # Тестовый Chromium по «Назад» список из кэша страниц не восстанавливает (ответ — no-store),
        # поэтому восстановление изображено событием pageshow с persisted, как его присылает браузер.
        docs = self.make_invoices(3)
        self.open("invoice_list")
        self.page.evaluate("window.staleCopy = true")
        Invoice.objects.filter(pk=docs[0].pk).update(number="ИЗ-КЭША-1")
        with self.page.expect_navigation():
            self.page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
        self.page.wait_for_load_state("load")
        self.assertFalse(self.page.evaluate("window.staleCopy === true"))       # страница загружена заново
        self.assertIn("ИЗ-КЭША-1", self.page.locator(f'tr[data-row-id="{docs[0].pk}"]').inner_text())
        self.assertNoPageProblems()

    # ----- посещения одного списка в истории вкладки

    def test_two_visits_of_the_same_list_address_keep_their_own_scroll(self):
        self.make_invoices(60)
        self.open("invoice_list")
        self.size(50)
        address = self.page.url
        first_pk, first_y = self.scroll_and_pick()
        self.open_row(first_pk)
        # второе посещение того же адреса (закладка, адресная строка) — новая запись истории
        self.goto(address.removeprefix(self.live_server_url))
        self.assertEqual(self.page.url, address)
        self.assertIsNone(self.returned())
        second_pk, second_y = self.pick_after(600)
        self.assertGreater(abs(first_y - second_y), 200)
        self.assertNotEqual(first_pk, second_pk)
        self.open_row(second_pk)
        # «Назад» — второе посещение: его прокрутка и строка
        self.back()
        self.assertEqual(self.page.url, address)
        self.assertEqual(self.returned(), {"id": second_pk, "visible": True})
        self.assertAlmostEqual(self.scroll_y(), second_y, delta=2)
        self.back()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[first_pk]))
        # ещё «Назад» — первое посещение того же адреса: его прокрутка, не прокрутка второго
        self.back()
        self.assertEqual(self.page.url, address)
        self.assertEqual(self.returned(), {"id": first_pk, "visible": True})
        self.assertAlmostEqual(self.scroll_y(), first_y, delta=2)
        # «Вперёд» — карточка, затем снова второе посещение со своей прокруткой
        self.page.go_forward(wait_until="load")
        self.assertEqual(self.path(), reverse("invoice_edit", args=[first_pk]))
        self.page.go_forward(wait_until="load")
        self.assertEqual(self.returned(), {"id": second_pk, "visible": True})
        self.assertAlmostEqual(self.scroll_y(), second_y, delta=2)
        # «Закрыть» карточки первой строки — прокрутка того посещения, из которого её открыли
        self.back()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[first_pk]))
        self.close()
        self.assertEqual(self.page.evaluate("location.hash"), f"#row-{first_pk}")
        self.assertEqual(self.returned(), {"id": first_pk, "visible": True})
        self.assertAlmostEqual(self.scroll_y(), first_y, delta=2)
        self.assertNoPageProblems()

    # ----- документы, созданные из счёта

    def test_payment_from_invoice_closes_to_original_list_while_other_tab_changes_view(self):
        mine, before = self.prepared_invoice_list()
        pk, y = self.scroll_and_pick()
        product = Product.objects.create(name="Товар", unit=self.unit)
        Invoice.objects.get(pk=pk).lines.create(product=product, quantity=1, price=100, vat_rate="none")
        self.open_row(pk)
        self.click(self.page.locator('button[formaction*="/pay/"]'))          # «Входящий платёж»
        payment = Payment.objects.get(invoice_id=pk)
        self.assertEqual(self.path(), reverse("payment_edit", args=[payment.pk]))
        # другая вкладка в это время показывает счета в другом виде — запомненный вид меняется
        other = self.tab()
        self.goto(reverse("invoice_list"), other)
        self.filter_by(other, partner="Посторон")
        self.size(50, other)
        other.close()
        saved = dict(parse_qsl(ListPreference.objects.get(user=self.user, section="invoices").query))
        self.assertEqual(saved, {"partner": "Посторон", "sort": "number", "per_page": "50"})
        self.click(self.page.locator('button[name="action"][value="save_post"]'))   # «Сохранить и провести»
        payment.refresh_from_db()
        self.assertEqual(payment.status, "posted")
        self.close()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[pk]))
        self.close()
        self.assertBackAt(before, pk, y)
        self.assertNoPageProblems()

    def test_invoice_from_shipment_closes_to_shipment_and_original_list(self):
        """«Создать → Счёт» в отгрузке: новый счёт → «Закрыть» → та же отгрузка → «Закрыть» → тот же
        список отгрузок (фильтр, обратная сортировка, страница, прокрутка, строка)."""
        mine = self.make_shipments(45)
        self.make_shipments(5, self.other, start=100)
        self.open("shipment_list")
        self.filter_by(partner="Контраг", status="draft")
        self.sort_by("№")
        self.sort_by("№")
        self.go_page(2)
        before = self.state()
        self.assertEqual(before["query"], {"partner": "Контраг", "status": "draft", "sort": "-number",
                                           "per_page": "20", "page": "2"})
        self.assertEqual(before["rows"], list(reversed(self.by_number(mine)))[20:40])
        pk, y = self.scroll_and_pick()
        product = Product.objects.create(name="Товар", unit=self.unit)
        Shipment.objects.get(pk=pk).lines.create(product=product, quantity=2, price="150.50", vat_rate="none")
        self.open_row(pk)
        self.page.get_by_role("button", name="Создать").click()
        self.click(self.page.locator("#shipment-create-menu").get_by_role("button", name="Счёт"))
        invoice = Invoice.objects.get()
        self.assertEqual(Shipment.objects.get(pk=pk).invoice, invoice)
        self.assertEqual(self.path(), reverse("invoice_edit", args=[invoice.pk]))
        self.assertEqual(self.page.locator('[name="lines-0-price"]').input_value(), "150.50")
        self.close()
        self.assertEqual(self.path(), reverse("shipment_edit", args=[pk]))
        self.assertIn("не печатается", self.page.locator("[data-torg12-basis]").inner_text())   # основание прежнее
        # повторно — уже не создание, а переход в связанный счёт с той же цепочкой
        self.page.get_by_role("button", name="Создать").click()
        self.click(self.page.locator("#shipment-create-menu").get_by_role("link", name="Открыть счёт:"))
        self.assertEqual(self.path(), reverse("invoice_edit", args=[invoice.pk]))
        self.close()
        self.close()
        self.assertBackAt(before, pk, y)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertNoPageProblems()

    def test_shipment_from_invoice_with_long_filters_closes_to_original_list(self):
        name = ("Общество с ограниченной ответственностью «Северо-Западная торгово-промышленная компания "
                "по поставкам строительных, отделочных и кровельных материалов» (филиал)")
        party = Counterparty.objects.create(name=name, partner_type=Counterparty.TYPE_CUSTOMER)
        mine = self.make_invoices(45, party)
        self.make_invoices(5, start=100)
        self.open("invoice_list")
        self.page.locator("input.list-search").fill(name)
        self.filter_by(partner=name)
        self.sort_by("№")
        self.go_page(2)
        before = self.state()
        self.assertEqual(before["query"], {"q": name, "partner": name, "sort": "number", "per_page": "20", "page": "2"})
        self.assertEqual((before["fields"]["q"], before["fields"]["partner"]), (name, name))
        self.assertEqual(before["rows"], self.by_number(mine)[20:40])
        pk, y = self.scroll_and_pick()
        self.open_row(pk)
        # фильтры не поместились в адрес карточки — в нём ссылка на сохранённые на сервере
        self.assertRegex(parse_qs(urlsplit(self.page.url).query)["back"][0], r"^list~[A-Za-z0-9_-]{16,32}$")
        self.click(self.page.locator('button[formaction*="/ship/"]'))         # «Создать отгрузку»
        shipment = Shipment.objects.get(invoice_id=pk)
        self.assertEqual(self.path(), reverse("shipment_edit", args=[shipment.pk]))
        self.close()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[pk]))
        self.close()
        self.assertBackAt(before, pk, y)
        self.assertNoPageProblems()
