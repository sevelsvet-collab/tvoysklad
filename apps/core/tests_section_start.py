"""Что открывает раздел «Продажи» (INT-02.1, apps/core/sections.py).

Порядок вкладок, первый вход, последняя открытая вкладка, выбор сотрудника и права. Экран —
tests_browser_section_start.py.
"""
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError
from django.test import Client, TestCase
from django.urls import reverse

from apps.core import roles, sections
from apps.core.models import ListPreference, Organization, SectionPreference, Warehouse
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

User = get_user_model()
LISTS = {"invoices": "invoice_list", "orders": "order_list", "shipments": "shipment_list",
         "returns": "customer_return_list"}
TITLES = ["Счета покупателям", "Заказы", "Отгрузки", "Возвраты покупателей"]


class SectionTestCase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Альфа", is_default=True)
        Warehouse.objects.create(name="Основной", is_default=True)
        self.manager = self.person("manager", roles.ROLE_MANAGER)
        self.keeper = self.person("keeper", roles.ROLE_STOREKEEPER)
        self.client = self.browser(self.manager)

    def person(self, name, *names):
        user = User.objects.create(username=name)
        user.groups.set(Group.objects.get_or_create(name=role)[0] for role in names)
        return user

    def browser(self, user):
        client = Client()
        client.force_login(user)
        return client

    def menu_link(self, client=None, page="task_mine"):
        """Адрес пункта «Продажи» в верхнем меню (None — пункта нет)."""
        text = (client or self.client).get(reverse(page)).content.decode()
        found = re.search(r'<a href="([^"]+)" class="topbar-item[^"]*">\s*<i[^>]*></i><span>Продажи</span>', text)
        return found.group(1) if found else None

    def opened(self, client=None):
        """Какая вкладка открывается щелчком по «Продажам» — код."""
        client = client or self.client
        response = client.get(self.menu_link(client), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(response.redirect_chain), 2)
        name = response.resolver_match.url_name
        return next(code for code, url_name in LISTS.items() if url_name == name)

    def visit(self, code, client=None, **extra):
        response = (client or self.client).get(reverse(LISTS[code]), **extra)
        self.assertEqual(response.status_code, 200)
        return response

    def tabs(self, client=None, code="shipments"):
        text = (client or self.client).get(reverse(LISTS[code])).content.decode()
        return re.findall(r'class="submenu-item[^"]*">([^<]+)</a>', text)


class OrderAndFirstVisitTests(SectionTestCase):
    def test_tabs_go_from_invoices(self):
        self.assertEqual(self.tabs(), TITLES)
        self.assertEqual(self.tabs(self.browser(self.keeper)), ["Отгрузки", "Возвраты покупателей"])

    def test_first_visit_opens_invoices(self):
        self.assertEqual(self.opened(), "invoices")

    def test_first_visit_without_invoices_opens_the_first_allowed_tab(self):
        self.assertEqual(self.opened(self.browser(self.keeper)), "shipments")


class LastVisitedTests(SectionTestCase):
    def test_last_list_is_remembered_for_the_person(self):
        for code in ("orders", "returns", "shipments", "invoices"):
            with self.subTest(code=code):
                self.visit(code)
                self.assertEqual(self.opened(), code)

    def test_people_do_not_share_the_choice(self):
        self.visit("orders")
        other = self.browser(self.person("second", roles.ROLE_MANAGER))
        self.assertEqual(self.opened(other), "invoices")
        self.visit("returns", other)
        self.assertEqual(self.opened(), "orders")

    def test_same_person_on_another_device(self):
        self.visit("orders")
        self.assertEqual(self.opened(self.browser(self.manager)), "orders")


class VisitTests(SectionTestCase):
    """Последней считается вкладка, список которой сотрудник действительно открыл."""

    def setUp(self):
        super().setUp()
        self.visit("orders")

    def last(self, user=None):
        return SectionPreference.objects.get(user=user or self.manager, section="sales").last

    def test_background_requests_do_not_count(self):
        url = reverse("shipment_list")
        for name, extra in {
            "fetch": {"headers": {"X-Requested-With": "XMLHttpRequest"}}, "htmx": {"headers": {"HX-Request": "true"}},
            "предзагрузка": {"headers": {"Sec-Purpose": "prefetch;prerender"}}, "Purpose": {"headers": {"Purpose": "prefetch"}},
            "cors": {"headers": {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}},
            "рамка": {"headers": {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}},
        }.items():
            with self.subTest(name=name):
                self.assertEqual(self.client.get(url, **extra).status_code, 200)
                self.assertEqual(self.last(), "orders")
        self.client.get(url, {"embed": "1"})
        self.client.head(url)
        self.assertEqual(self.last(), "orders")
        self.client.get(url, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        self.assertEqual(self.last(), "shipments")

    def test_cards_files_and_other_sections_do_not_count(self):
        doc = Invoice.objects.create(organization=self.org, warehouse=Warehouse.objects.get(),
                                     customer=Counterparty.objects.create(name="Покупатель"))
        for url in (reverse("invoice_edit", args=[doc.pk]), reverse("invoice_create"), reverse("shipment_create"),
                    reverse("invoice_number_preview"), reverse("task_mine"), reverse("product_list"),
                    reverse("print_invoice_payment", args=[doc.pk])):
            with self.subTest(url=url):
                self.assertLess(self.client.get(url).status_code, 500)
                self.assertEqual(self.last(), "orders")

    def test_refused_and_redirected_lists_do_not_count(self):
        keeper = self.browser(self.keeper)
        self.visit("returns", keeper)
        self.assertEqual(keeper.get(reverse("invoice_list")).status_code, 403)
        self.assertEqual(self.last(self.keeper), "returns")
        # список переадресует на запомненный вид — запоминается показанная страница, а не переадресация
        ListPreference.objects.create(user=self.manager, section="shipments", query="status=draft")
        response = self.client.get(reverse("shipment_list"))
        self.assertEqual((response.status_code, self.last()), (302, "orders"))
        self.client.get(response.url)
        self.assertEqual(self.last(), "shipments")

    def test_failed_page_does_not_count(self):
        with mock.patch("apps.sales.views.ShipmentListView.get_queryset", side_effect=ZeroDivisionError), \
                self.assertRaises(ZeroDivisionError):
            self.client.get(reverse("shipment_list"))
        self.assertEqual(self.last(), "orders")

    def test_repeated_visits_write_once(self):
        before = SectionPreference.objects.get(user=self.manager).updated_at
        self.visit("orders")
        self.assertEqual(SectionPreference.objects.get(user=self.manager).updated_at, before)
        self.assertEqual(SectionPreference.objects.count(), 1)

    def test_only_a_code_is_stored(self):
        self.client.get(reverse("invoice_list"), {"q": "секрет", "per_page": "50", "next": "https://example.com"})
        values = str(SectionPreference.objects.filter(user=self.manager).values().get())
        self.assertIn("'invoices'", values)
        for part in ("секрет", "http", "per_page", "/"):
            self.assertNotIn(part, values)

    def test_row_created_by_another_tab_at_the_same_moment(self):
        with mock.patch.object(SectionPreference.objects, "create", side_effect=IntegrityError):
            sections._save(self.manager, "sales", last="returns")
        self.assertEqual(self.last(), "returns")
        SectionPreference.objects.all().delete()
        with mock.patch.object(SectionPreference.objects, "create", side_effect=IntegrityError):
            sections._save(self.manager, "sales", last="returns")       # сотрудника удаляют — страница не падает


class StartSettingTests(SectionTestCase):
    def choose(self, start, client=None, **extra):
        return (client or self.client).post(reverse("section_start", args=["sales"]), {"start": start},
                                            headers={"Accept": "application/json"}, **extra)

    def options(self, client=None, code="shipments"):
        text = (client or self.client).get(reverse(LISTS[code])).content.decode()
        form = re.search(r'<form[^>]*id="section-start".*?</form>', text, re.S)
        if not form:
            return None
        return [(label.strip(), "checked" in attrs) for attrs, label in re.findall(
            r'<input type="radio"([^>]*)><label[^>]*>([^<]+)</label>', form.group(0))]

    def test_default_is_the_last_opened(self):
        self.assertEqual(self.options(), [("Последний открытый подраздел", True), *[(title, False) for title in TITLES]])

    def test_chosen_tab_opens_always(self):
        for code in LISTS:
            with self.subTest(code=code):
                self.assertEqual(self.choose(code).json(), {"start": code})
                self.visit("orders")
                self.visit("returns")
                self.assertEqual(self.opened(), code)
        self.assertEqual([title for title, checked in self.options() if checked], ["Возвраты покупателей"])
        self.assertEqual(self.choose("").json(), {"start": ""})
        self.visit("shipments")
        self.assertEqual(self.opened(), "shipments")

    def test_visits_do_not_change_the_choice(self):
        self.choose("orders")
        self.visit("returns")
        saved = SectionPreference.objects.get(user=self.manager)
        self.assertEqual((saved.start, saved.last), ("orders", "returns"))

    def test_setting_is_personal_and_needs_no_administrator(self):
        self.choose("returns")
        other = self.browser(self.person("second", roles.ROLE_MANAGER))
        self.assertEqual(self.opened(other), "invoices")
        self.assertEqual(self.choose("orders", other).status_code, 200)
        self.assertEqual((self.opened(), self.opened(other)), ("returns", "orders"))

    def test_forbidden_unknown_and_foreign_values_are_refused(self):
        keeper = self.browser(self.keeper)
        self.choose("returns", keeper)
        for value in ("invoices", "orders", "https://example.com/", "/invoices/", "INVOICES", "x" * 100):
            with self.subTest(value=value[:20]):
                self.assertEqual(self.choose(value, keeper).status_code, 400)
        self.assertEqual(SectionPreference.objects.get(user=self.keeper).start, "returns")
        self.assertEqual(self.options(keeper), [("Последний открытый подраздел", False), ("Отгрузки", False),
                                               ("Возвраты покупателей", True)])

    def test_access_rules_of_the_address(self):
        url = reverse("section_start", args=["sales"])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(reverse("section_start", args=["money"]), {"start": ""}).status_code, 404)
        self.assertEqual(self.choose("", self.browser(self.person("nobody"))).status_code, 403)
        self.assertIn("/login/", Client().post(url, {"start": ""}).url)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.manager)
        self.assertEqual(strict.post(url, {"start": "orders"}).status_code, 403)
        self.assertFalse(SectionPreference.objects.exists())

    def test_plain_form_returns_to_the_same_list(self):
        url = reverse("section_start", args=["sales"])
        here = reverse("shipment_list") + "?q=1&per_page=50&page=2"
        self.assertEqual(self.client.post(url, {"start": "orders", "next": here}).url, here)
        for bad in ("https://example.com/", "//example.com", "javascript:alert(1)", ""):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.post(url, {"start": "orders", "next": bad}).url, "/section/sales/")

    def test_setting_is_only_on_lists_of_the_section(self):
        for url in (reverse("invoice_create"), reverse("task_mine"), reverse("payment_list")):
            with self.subTest(url=url):
                self.assertNotContains(self.client.get(url), "section-start")


class RightsTests(SectionTestCase):
    """Открывается только то, что сотруднику доступно сейчас."""

    ALLOWED = {roles.ROLE_ADMIN: list(LISTS), roles.ROLE_MANAGER: list(LISTS),
               roles.ROLE_STOREKEEPER: ["shipments", "returns"], roles.ROLE_ACCOUNTANT: []}

    def set_roles(self, user, *names):
        user.groups.set(Group.objects.get_or_create(name=name)[0] for name in names)

    def test_every_role_and_every_saved_value(self):
        for role, listed in self.ALLOWED.items():
            user = self.person(f"u{len(role)}{role[0]}", role)
            client = self.browser(user)
            allowed = [code for code in LISTS if client.get(reverse(LISTS[code])).status_code == 200]
            self.assertEqual([code for code in allowed if code in listed], listed)
            for field in ("start", "last"):
                for value in ("", *LISTS, "нет такого"):
                    with self.subTest(role=role, field=field, value=value):
                        SectionPreference.objects.update_or_create(user=user, section="sales", defaults={
                            "start": "", "last": "", field: value})
                        if not allowed:
                            self.assertIsNone(self.menu_link(client))
                            self.assertEqual(client.get("/section/sales/").status_code, 403)
                            continue
                        self.assertEqual(self.opened(client), value if value in allowed else allowed[0])

    def test_role_changed_after_the_choice(self):
        self.client.post(reverse("section_start", args=["sales"]), {"start": "orders"})
        self.visit("invoices")
        self.set_roles(self.manager, roles.ROLE_STOREKEEPER)
        self.assertEqual(self.opened(), "shipments")
        self.assertEqual(self.tabs(), ["Отгрузки", "Возвраты покупателей"])
        page = self.client.get(reverse("shipment_list")).content.decode()
        self.assertIn("Выбранный раньше подраздел сейчас недоступен", page)
        for hidden in ("Счета покупателям", ">Заказы<"):
            self.assertNotIn(hidden, page)
        self.set_roles(self.manager, roles.ROLE_MANAGER)        # права вернули — выбор снова действует
        self.assertEqual(self.opened(), "orders")

    def test_no_roles_at_all(self):
        client = self.browser(self.person("nobody"))
        self.assertIsNone(self.menu_link(client, "dashboard"))
        self.assertEqual(client.get("/section/sales/").status_code, 403)

    def test_removed_tab_and_changed_order(self):
        self.visit("orders")
        rest = tuple(tab for tab in sections.SECTIONS["sales"] if tab.code != "orders")
        with mock.patch.dict(sections.SECTIONS, {"sales": rest}):
            self.assertEqual(self.opened(), "invoices")
            self.assertNotIn("Заказы", self.tabs())

    def test_guest_and_unknown_section(self):
        self.assertIn("/login/", Client().get("/section/sales/").url)
        self.assertEqual(self.client.get("/section/money/").status_code, 404)
        self.assertEqual(self.client.post("/section/sales/").status_code, 405)

    def test_home_writes_nothing_and_is_not_cached(self):
        response = self.client.get("/section/sales/")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertFalse(SectionPreference.objects.exists())


class ListStateTests(SectionTestCase):
    """Фильтры, размер, сортировка и прямые ссылки работают как раньше."""

    def test_section_opens_the_list_as_it_was_left(self):
        self.client.get(reverse("shipment_list"), {"q": "ромашка", "status": "draft", "per_page": "50", "sort": "number"})
        response = self.client.get("/section/sales/", follow=True)
        self.assertEqual(len(response.redirect_chain), 2)
        url = response.redirect_chain[-1][0]
        self.assertTrue(url.startswith(reverse("shipment_list") + "?"))
        for part in ("status=draft", "per_page=50", "sort=number", "q=%D1%80"):
            self.assertIn(part, url)

    def test_direct_links_open_what_they_say(self):
        self.client.post(reverse("section_start", args=["sales"]), {"start": "orders"})
        for code, url_name in LISTS.items():
            with self.subTest(code=code):
                response = self.client.get(reverse(url_name), {"q": "1", "per_page": "20"})
                self.assertEqual((response.status_code, response.resolver_match.url_name), (200, url_name))

    def test_tabs_lead_to_lists_not_to_the_section(self):
        text = self.visit("invoices").content.decode()
        self.assertEqual(re.findall(r'<a href="([^"]+)" class="submenu-item', text),
                         [reverse(name) for name in LISTS.values()])
