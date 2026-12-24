"""Раздел «Продажи» в настоящем браузере (Chromium, Playwright; apps/core/sections.py).

Порядок вкладок, первый вход, последняя открытая вкладка, личная настройка, два сотрудника, один
сотрудник в двух браузерах, смена прав, «Назад» и «Вперёд», фильтры, страница и прокрутка,
ширина телефона. Пропуски — только без Playwright, Chromium или CDN (tag browser).
"""
import re
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import tag
from django.urls import reverse

from apps.core import roles
from apps.core.models import SectionPreference
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.sales import tests_browser_list_navigation as lists
from apps.sales.models import Invoice

TITLES = ["Счета покупателям", "Заказы", "Отгрузки", "Возвраты покупателей"]
PATHS = {"invoices": "/sales/invoices/", "orders": "/orders/", "shipments": "/sales/shipments/",
         "returns": "/sales/returns/"}


@tag("browser")
class SectionBrowserTests(BrowserWorld):
    # действия в списке — те же, что в tests_browser_list_navigation. Класс — только внутри этого:
    # имя на уровне модуля Django приняло бы за тесты и выполнило бы их здесь второй раз
    _lists = lists.ListNavigationBrowserTests
    tab, login_context, goto, click = _lists.tab, _lists.login_context, _lists.goto, _lists.click
    back, state, scroll_y, path = _lists.back, _lists.state, _lists.scroll_y, _lists.path
    returned, filter_by, go_page = _lists.returned, _lists.filter_by, _lists.go_page
    settle = staticmethod(_lists.settle)
    pick_after, open_row, close, assertBackAt = _lists.pick_after, _lists.open_row, _lists.close, _lists.assertBackAt

    def setUp(self):
        super().setUp()
        for code, url_name in (("invoices", "invoice_list"), ("orders", "order_list"), ("shipments", "shipment_list"),
                               ("returns", "customer_return_list")):
            self.assertEqual(reverse(url_name), PATHS[code])

    def start(self, page=None):
        page = page or self.tab()
        self.goto(reverse("task_mine"), page)
        return page

    def device(self, user):
        """Вкладка в отдельном браузере с входом user; прежние входы остаются (вход тем же клиентом
        завершил бы его прошлую сессию)."""
        self.client = self.client_class()
        return self.start(self.tab(self.login_context(user)))

    def sales(self, page):
        """Щелчок по «Продажам» в верхнем меню → код открывшейся вкладки."""
        self.click(page.locator("a.topbar-item", has_text="Продажи"), page)
        path = self.path(page)
        active = page.locator(".submenu-item.active").inner_text()
        code = next(code for code, value in PATHS.items() if value == path)
        self.assertEqual(active, TITLES[list(PATHS).index(code)])
        return code

    def open_tab(self, title, page):
        self.click(page.locator("a.submenu-item", has_text=title), page)

    def choose(self, title, page, wait="Сохранено"):
        page.locator("#section-start-toggle").click()
        page.get_by_label(title, exact=True).check()
        page.locator("#section-start-status", has_text=wait).wait_for()
        page.keyboard.press("Escape")

    def second_user(self, name="second", role=roles.ROLE_MANAGER):
        user = get_user_model().objects.create_user(name, password="pass12345")
        user.groups.add(Group.objects.get_or_create(name=role)[0])
        return user

    def test_order_first_visit_and_last_tab(self):
        page = self.start()
        self.assertEqual(self.sales(page), "invoices")
        self.assertEqual(page.locator(".submenu-item").all_inner_texts(), TITLES)
        for title, code in (("Заказы", "orders"), ("Возвраты покупателей", "returns"), ("Отгрузки", "shipments")):
            self.open_tab(title, page)
            self.start(page)                                    # ушли в другой раздел и вернулись
            self.assertEqual(self.sales(page), code)
        self.assertNoPageProblems()

    def test_always_the_chosen_tab(self):
        page = self.start()
        self.sales(page)
        self.choose("Заказы", page)
        self.assertEqual(self.path(page), PATHS["invoices"])    # открытая страница сама не переключается
        self.open_tab("Отгрузки", page)
        self.assertTrue(page.locator("#section-start-orders").is_checked())
        self.assertEqual(self.sales(page), "orders")
        self.choose("Последний открытый подраздел", page)
        self.open_tab("Возвраты покупателей", page)
        self.assertEqual(self.sales(self.start(page)), "returns")
        self.assertNoPageProblems()

    def test_two_people_and_one_person_in_two_browsers(self):
        page = self.start()
        self.sales(page)
        self.open_tab("Заказы", page)
        same = self.device(self.user)                                           # другое устройство
        self.assertEqual(self.sales(same), "orders")
        other = self.device(self.second_user())
        self.assertEqual(self.sales(other), "invoices")
        self.choose("Возвраты покупателей", other)
        self.choose("Отгрузки", same)
        self.assertEqual(self.sales(self.start(page)), "shipments")             # настройка — на всех устройствах
        self.assertEqual(self.sales(self.start(other)), "returns")
        self.assertNoPageProblems()

    def test_several_tabs_do_not_move_each_other(self):
        first, second = self.start(), self.start()
        self.sales(first)
        self.sales(second)
        self.open_tab("Отгрузки", second)
        self.assertEqual(self.path(first), PATHS["invoices"])
        self.assertTrue(first.locator("a.submenu-item.active", has_text="Счета").is_visible())
        self.open_tab("Заказы", first)
        self.assertEqual(self.path(second), PATHS["shipments"])
        self.assertEqual(self.sales(second), "orders")                          # последней открыли «Заказы»

    def test_rights_taken_away(self):
        page = self.start()
        self.sales(page)
        self.choose("Заказы", page)
        self.user.groups.set([Group.objects.get_or_create(name=roles.ROLE_STOREKEEPER)[0]])
        self.assertEqual(self.sales(page), "shipments")
        self.assertEqual(page.locator(".submenu-item").all_inner_texts(), ["Отгрузки", "Возвраты покупателей"])
        page.locator("#section-start-toggle").click()
        self.assertEqual(page.locator("#section-start label").all_inner_texts(),
                         ["Последний открытый подраздел", "Отгрузки", "Возвраты покупателей"])
        self.assertTrue(page.locator("#section-start-lost").is_visible())
        self.assertNoPageProblems()

    def test_failed_saving_returns_the_mark(self):
        page = self.start()
        self.sales(page)
        page.route(re.compile(r"/section/sales/start/"), lambda route: route.abort())
        self.choose("Заказы", page, wait="Не сохранено")
        self.assertTrue(page.locator("#section-start-last").is_checked())
        self.assertEqual(SectionPreference.objects.get(user=self.user).start, "")

    def test_setting_with_keyboard(self):
        page = self.start()
        self.sales(page)
        toggle = page.locator("#section-start-toggle")
        self.assertEqual(toggle.get_attribute("aria-label"), "Что открывать в разделе «Продажи»")
        toggle.focus()
        page.keyboard.press("Enter")
        page.locator("#section-start").wait_for(state="visible")
        page.locator("#section-start-last").focus()
        with page.expect_response(re.compile(r"/section/sales/start/")):
            page.keyboard.press("ArrowDown")
        page.locator("#section-start-status", has_text="Сохранено").wait_for()
        self.assertEqual(SectionPreference.objects.get(user=self.user).start, "invoices")

    def test_back_and_forward(self):
        page = self.start()
        self.sales(page)
        self.open_tab("Заказы", page)
        self.open_tab("Отгрузки", page)
        self.back(page)
        self.assertEqual(self.path(page), PATHS["orders"])
        self.back(page)
        self.assertEqual(self.path(page), PATHS["invoices"])
        self.back(page)
        self.assertEqual(self.path(page), reverse("task_mine"))         # адрес раздела в истории не остаётся
        page.go_forward(wait_until="load")
        self.assertEqual(self.path(page), PATHS["invoices"])

    def test_filters_page_and_scroll_stay(self):
        for i in range(45):
            Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.party,
                                   date=date(2026, 1, 1) + timedelta(days=i))
        page = self.page = self.start()
        self.sales(page)
        self.filter_by(partner="Контраг")
        self.go_page(2)
        before = self.state()
        pk, y = self.pick_after(300)
        self.open_row(pk)
        self.close()
        self.assertBackAt(before, pk, y)
        self.open_tab("Отгрузки", page)
        self.open_tab("Счета покупателям", page)
        self.start(page)
        self.assertEqual(self.sales(page), "invoices")
        self.assertEqual(self.state()["fields"]["partner"], "Контраг")      # запомненный вид списка — как раньше
        self.assertEqual(self.state()["page"], "1")
        self.assertNoPageProblems()

    def test_phone_widths(self):
        page = self.start()
        self.sales(page)
        for width in (360, 390, 430):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 800})
                button = page.locator("#section-start-toggle").bounding_box()
                self.assertLessEqual(button["x"] + button["width"], width)
                page.locator("#section-start-toggle").click()
                menu = page.locator("#section-start")
                menu.wait_for(state="visible")
                box = menu.bounding_box()
                self.assertGreaterEqual(box["x"], 0)
                self.assertLessEqual(box["x"] + box["width"], width)
                page.keyboard.press("Escape")
                menu.wait_for(state="hidden")
                last = page.locator("a.submenu-item", has_text="Возвраты покупателей")
                last.scroll_into_view_if_needed()                       # до последней вкладки можно долистать
                self.assertLessEqual(last.bounding_box()["x"] + last.bounding_box()["width"], button["x"] + 1)
