"""Состояние списков документов и возврат к исходной строке — на сервере.

apps/core/listing.py (запоминаемое состояние: фильтры, поиск, сортировка, размер и номер
страницы) и apps/core/return_to.py (цепочка возврата «Закрыть»). Охвачены счета
покупателям, отгрузки и платежи; карточка контрагента — точка возврата.

Проверяется то, что видит пользователь: строки списка и их порядок, значения формы
фильтра (FormSubmission — ровно то, что отправит браузер), ссылки строк, заголовков,
страниц, «Очистить», «Закрыть» и «Перейти в карточку контрагента». Прокрутка, кнопка
«Назад», вкладки и недоступное хранилище — в браузере: apps/sales/tests_browser_list_navigation.py.
"""
import re
from datetime import date, timedelta
from html import unescape
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.listing import page_number, per_page_from
from apps.core.models import ListPreference, Organization, Warehouse
from apps.finance.models import Account, Payment
from apps.finance.testing import key_from_card, send_key
from apps.partners.models import Counterparty
from apps.partners.tests_contract_form import FormSubmission
from apps.sales.models import CustomerReturn, Invoice, Shipment

User = get_user_model()
CLOSE = re.compile(r'<a href="([^"]*)"[^>]*>Закрыть</a>')
FILTER_FORM = "list-filter-form"


def text(response):
    return response.content.decode()


def rows(response):
    """id документов в строках списка — в порядке вывода."""
    return [int(pk) for pk in re.findall(r'<tr[^>]*\bdata-row-id="([0-9]+)"', text(response))]


def row_url(response, pk):
    """Адрес карточки, которую открывает щелчок по строке."""
    found = re.search(rf'<tr[^>]*\bdata-row-id="{pk}"[^>]*\bdata-url="([^"]*)"', text(response))
    assert found, f"в списке нет строки {pk}"
    return unescape(found.group(1))


def close_url(response):
    found = CLOSE.findall(text(response))
    assert len(found) == 1, f"кнопок «Закрыть»: {len(found)}"
    return unescape(found[0])


def party_links(response):
    """Ссылки на контрагентов в строках списка: [(адрес, наименование)]."""
    return [(unescape(href), unescape(name)) for href, name in
            re.findall(r'<a href="([^"]*)" class="list-party-link">([^<]*)</a>', text(response))]


def open_link(response):
    """Кнопка «Перейти в карточку контрагента» у поля контрагента: атрибуты или None."""
    found = re.search(r'<a class="btn btn-outline-secondary ac-open[^"]*"(.*?)>', text(response), re.S)
    if not found:
        return None
    attrs = dict(re.findall(r'([a-z-]+)="([^"]*)"', found.group(1)))
    attrs = {key: unescape(value) for key, value in attrs.items()}
    attrs["new_tab"] = 'target="_blank"' in found.group(1)
    attrs["disabled"] = "disabled" in found.group(0).split('"')[1]
    return attrs


def sort_href(response, label):
    found = re.search(rf'<a href="([^"]*)" class="list-sort[^"]*"[^>]*>{re.escape(label)}', text(response))
    assert found, f"нет сортировки «{label}»"
    return unescape(found.group(1))


def query(url):
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


def back_of(url):
    return parse_qs(urlsplit(url).query).get("back", [""])[0]


def strip_fragment(url):
    return url.split("#", 1)[0]


class NavBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(name="Орг", is_default=True)
        cls.wh = Warehouse.objects.create(name="Склад", is_default=True)
        cls.alpha = Counterparty.objects.create(name="Альфа", partner_type=Counterparty.TYPE_CUSTOMER)
        cls.beta = Counterparty.objects.create(name="Бета", partner_type=Counterparty.TYPE_CUSTOMER)
        cls.cash = Account.objects.create(organization=cls.org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        cls.users = {}
        for index, role in enumerate(roles.ALL_ROLES):
            user = User.objects.create(username=f"user{index}")
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            cls.users[role] = user
        cls.manager = cls.users[roles.ROLE_MANAGER]
        cls.storekeeper = cls.users[roles.ROLE_STOREKEEPER]
        cls.accountant = cls.users[roles.ROLE_ACCOUNTANT]
        cls.manager2 = User.objects.create(username="manager2")
        cls.manager2.groups.add(Group.objects.get(name=roles.ROLE_MANAGER))

    def setUp(self):
        self.client.force_login(self.manager)

    @classmethod
    def make_invoices(cls, count, customer=None, start=0):
        """Счета с датами по возрастанию: в списке по умолчанию (сначала новые) — в обратном порядке."""
        return [Invoice.objects.create(organization=cls.org, warehouse=cls.wh, customer=customer or cls.alpha,
                                       date=date(2026, 1, 1) + timedelta(days=start + i)) for i in range(count)]

    @classmethod
    def make_shipments(cls, count, customer=None, start=0):
        return [Shipment.objects.create(organization=cls.org, warehouse=cls.wh, customer=customer or cls.alpha,
                                        date=date(2026, 1, 1) + timedelta(days=start + i)) for i in range(count)]

    @classmethod
    def make_payments(cls, count, customer=None, start=0):
        return [Payment.objects.create(kind=Payment.KIND_IN, organization=cls.org, account=cls.cash,
                                       counterparty=customer or cls.alpha, amount=10 + i,
                                       settlement_purpose=Payment.PURPOSE_UNALLOCATED,
                                       date=date(2026, 1, 1) + timedelta(days=start + i)) for i in range(count)]

    @staticmethod
    def add_service(*documents):
        """Позиция, с которой документ можно провести без остатков на складе."""
        unit = Unit.objects.get_or_create(name="усл")[0]
        service = Product.objects.get_or_create(name="Услуга", unit=unit, item_type=Product.TYPE_SERVICE)[0]
        for document in documents:
            document.lines.create(product=service, quantity=1, price=100, vat_rate="none")

    def get(self, url_name, params=None, **kwargs):
        url = reverse(url_name) + ("?" + urlencode(params) if params else "")
        return self.client.get(url, **kwargs)

    def saved(self, section, user=None):
        pref = ListPreference.objects.filter(user=user or self.manager, section=section).first()
        return None if pref is None else dict(parse_qsl(pref.query))


# ---------- размер и номер страницы ----------

class PageSizeTests(NavBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.invoices = cls.make_invoices(105)
        cls.newest_first = [inv.pk for inv in reversed(cls.invoices)]

    def test_size_values(self):
        cases = {"20": 20, "50": 50, "100": 100, "10": 20, "25": 50, "250": 100, "500": 100, "100000": 100,
                 "1": 20, " 50 ": 50, "0": None, "-5": None, "abc": None, "1e3": None, "²": None, "٥٠": None,
                 "5.5": None, "": None, None: None, "9" * 12: None}
        for raw, expected in cases.items():
            self.assertEqual(per_page_from(raw), expected, raw)

    def test_page_values(self):
        cases = {"1": 1, "3": 3, "6": 6, "7": 6, "999999": 6, "9" * 12: 1, "0": 1, "-1": 1, "abc": 1, "": 1,
                 None: 1, "last": 6, "²": 1, "2.0": 1}
        for raw, expected in cases.items():
            self.assertEqual(page_number(raw, 6), expected, raw)

    def test_default_is_twenty_with_choices_20_50_100(self):
        response = self.get("invoice_list")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(rows(response), self.newest_first[:20])
        select = re.search(r'<select name="per_page" id="per-page-select".*?</select>', text(response), re.S).group(0)
        self.assertEqual(re.findall(r'<option value="(\d+)"', select), ["20", "50", "100"])
        self.assertEqual(re.findall(r'<option value="(\d+)" selected', select), ["20"])

    def test_each_size_shows_that_many_rows(self):
        for size in (20, 50, 100):
            response = self.get("invoice_list", {"per_page": size})
            self.assertEqual(rows(response), self.newest_first[:size], size)

    def test_old_and_invalid_sizes_never_fail_or_show_everything(self):
        for raw, size in (("10", 20), ("25", 50), ("250", 100), ("500", 100), ("100000", 100), ("0", 20),
                          ("-5", 20), ("abc", 20), ("1e3", 20), ("²", 20), ("9" * 40, 20)):
            response = self.get("invoice_list", {"per_page": raw})
            self.assertEqual(response.status_code, 200, raw)
            self.assertEqual(len(rows(response)), size, raw)

    def test_page_out_of_range_shows_last_page_and_invalid_shows_first(self):
        for raw, expected in (("999", self.newest_first[100:]), ("6", self.newest_first[100:]),
                              ("last", self.newest_first[100:]), ("abc", self.newest_first[:20]),
                              ("0", self.newest_first[:20]), ("-3", self.newest_first[:20]),
                              ("9" * 30, self.newest_first[:20])):
            response = self.get("invoice_list", {"per_page": 20, "page": raw})
            self.assertEqual(response.status_code, 200, raw)
            self.assertEqual(rows(response), expected, raw)

    def test_changing_size_or_filter_goes_to_first_page(self):
        response = self.get("invoice_list", {"per_page": 20, "page": 3, "sort": "number"})
        size_form = re.search(r'<form method="get" class="d-flex align-items-center gap-1 mb-0">(.*?)</form>',
                              text(response), re.S).group(1)
        self.assertEqual(dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', size_form)),
                         {"sort": "number"})
        sent = FormSubmission(text(response), FILTER_FORM).fill(partner="Аль").data()
        self.assertNotIn("page", sent)
        self.assertEqual((sent["per_page"], sent["sort"], sent["partner"]), ("20", "number", "Аль"))
        self.assertEqual(rows(self.client.get(reverse("invoice_list"), sent)),
                         sorted(self.newest_first, key=lambda pk: Invoice.objects.get(pk=pk).number)[:20])

    def test_page_links_keep_the_whole_state(self):
        response = self.get("invoice_list", {"partner": "Аль", "sort": "-number", "per_page": 50, "page": 2,
                                             "next": "//evil.example"})
        links = {unescape(href) for href in re.findall(r'class="page-link" href="(\?[^"]*)"', text(response))}
        self.assertTrue(links)
        for link in links:
            params = query(link)
            self.assertEqual({k: v for k, v in params.items() if k != "page"},
                             {"partner": "Аль", "sort": "-number", "per_page": "50"}, link)

    def test_other_lists_keep_their_old_sizes(self):
        """Не охваченные этим этапом списки работают как прежде: размер 10 есть, вид не запоминается."""
        for _ in range(12):
            CustomerReturn.objects.create(customer=self.alpha, organization=self.org, warehouse=self.wh)
        response = self.get("customer_return_list", {"per_page": 10})
        self.assertContains(response, "Показаны 1–10 из 12")
        self.assertNotIn("no-store", response.get("Cache-Control", ""))
        self.assertFalse(ListPreference.objects.exists())


# ---------- сортировка ----------

class SortTests(NavBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.invoices = cls.make_invoices(3, cls.beta) + cls.make_invoices(3, cls.alpha, start=10)

    def test_default_order_newest_first(self):
        self.assertEqual(rows(self.get("invoice_list")), [inv.pk for inv in reversed(self.invoices)])

    def test_sort_by_column_and_direction(self):
        by_number = sorted(self.invoices, key=lambda inv: (inv.number, inv.pk))
        self.assertEqual(rows(self.get("invoice_list", {"sort": "number", "per_page": 20})),
                         [inv.pk for inv in by_number])
        self.assertEqual(rows(self.get("invoice_list", {"sort": "-number", "per_page": 20})),
                         [inv.pk for inv in reversed(by_number)])
        by_customer = rows(self.get("invoice_list", {"sort": "customer", "per_page": 20}))
        self.assertEqual(by_customer, [inv.pk for inv in self.invoices[3:] + self.invoices[:3]])   # Альфа, Бета
        self.assertEqual(rows(self.get("invoice_list", {"sort": "date", "per_page": 20})),
                         [inv.pk for inv in self.invoices])

    def test_unknown_sort_falls_back_to_default(self):
        default = [inv.pk for inv in reversed(self.invoices)]
        for raw in ("bogus", "-", "--number", "customer__name", "id", "row_total", "number;drop", "Number"):
            response = self.get("invoice_list", {"sort": raw, "per_page": 20})
            self.assertEqual(response.status_code, 200, raw)
            self.assertEqual(rows(response), default, raw)

    def test_header_links_toggle_and_reset_page(self):
        response = self.get("invoice_list", {"sort": "number", "per_page": 20, "page": 1, "partner": "а"})
        self.assertEqual(query(sort_href(response, "№")), {"partner": "а", "sort": "-number", "per_page": "20"})
        self.assertEqual(query(sort_href(response, "Контрагент")), {"partner": "а", "sort": "customer", "per_page": "20"})
        self.assertEqual(query(sort_href(response, "Время")), {"partner": "а", "per_page": "20"})   # по умолчанию
        self.assertIn('data-col="number" aria-sort="ascending"', text(response))
        descending = self.get("invoice_list", {"sort": "-number", "per_page": 20})
        self.assertEqual(query(sort_href(descending, "№")), {"sort": "number", "per_page": "20"})
        self.assertIn('data-col="number" aria-sort="descending"', text(descending))

    def test_shipments_and_payments_sort(self):
        shipments = self.make_shipments(2, self.beta) + self.make_shipments(2, self.alpha, start=5)
        self.assertEqual(rows(self.get("shipment_list", {"sort": "customer", "per_page": 20})),
                         [s.pk for s in shipments[2:] + shipments[:2]])
        payments = self.make_payments(3)
        self.assertEqual(rows(self.get("payment_list", {"sort": "-amount", "per_page": 20})),
                         [p.pk for p in sorted(payments, key=lambda p: -p.amount)])
        self.assertEqual(query(sort_href(self.get("payment_list", {"per_page": 20}), "Сумма")),
                         {"sort": "-amount", "per_page": "20"})          # суммы — с большей


# ---------- запомненный вид списка ----------

class PreferenceTests(NavBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.make_invoices(30)
        cls.make_invoices(5, cls.beta, start=40)
        cls.make_shipments(3)

    STATE = {"partner": "Альфа", "status": "draft", "sort": "number", "per_page": "50"}

    def test_shown_state_is_remembered_without_page(self):
        self.get("invoice_list", {**self.STATE, "page": 1})
        self.assertEqual(self.saved("invoices"), self.STATE)

    def test_entry_restores_remembered_state(self):
        self.get("invoice_list", self.STATE)
        entry = self.get("invoice_list")
        self.assertEqual(entry.status_code, 302)
        self.assertEqual(urlsplit(entry["Location"]).path, reverse("invoice_list"))
        self.assertEqual(query(entry["Location"]), self.STATE)
        shown = self.client.get(entry["Location"])
        self.assertEqual(len(rows(shown)), 30)
        sent = FormSubmission(text(shown), FILTER_FORM).data()
        self.assertEqual((sent["partner"], sent["status"], sent["sort"], sent["per_page"]),
                         ("Альфа", "draft", "number", "50"))

    def test_entry_keeps_requested_page(self):
        self.get("invoice_list", {"per_page": "20", "sort": "number"})
        entry = self.get("invoice_list", {"page": "2"})
        self.assertEqual(query(entry["Location"]), {"sort": "number", "per_page": "20", "page": "2"})

    def test_defaults_only_need_no_redirect(self):
        self.get("invoice_list", self.STATE)
        self.get("invoice_list", {"per_page": "20"})        # всё по умолчанию
        self.assertEqual(self.saved("invoices"), {})
        self.assertEqual(self.get("invoice_list").status_code, 200)

    def test_users_are_separate(self):
        self.get("invoice_list", self.STATE)
        self.client.force_login(self.manager2)
        response = self.get("invoice_list")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(rows(response)), 20)
        self.assertIsNone(self.saved("invoices", self.manager2))

    def test_sections_are_separate(self):
        self.get("invoice_list", self.STATE)
        self.assertEqual(self.get("shipment_list").status_code, 200)
        self.get("shipment_list", {"sort": "customer", "per_page": "100"})
        self.assertEqual(self.saved("invoices"), self.STATE)
        self.assertEqual(self.saved("shipments"), {"sort": "customer", "per_page": "100"})

    def test_link_parameters_win_over_remembered(self):
        self.get("invoice_list", self.STATE)
        # фильтр из ссылки заменяет запомненные фильтры; сортировка и размер — запомненные
        entry = self.get("invoice_list", {"status": "issued"})
        self.assertEqual(query(entry["Location"]), {"status": "issued", "sort": "number", "per_page": "50"})
        # сортировка из ссылки, фильтры — запомненные
        entry = self.get("invoice_list", {"sort": "customer"})
        self.assertEqual(query(entry["Location"]),
                         {"partner": "Альфа", "status": "draft", "sort": "customer", "per_page": "50"})
        # полный адрес (с размером страницы) — только то, что в нём
        response = self.get("invoice_list", {"per_page": "20", "partner": "Бета"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(rows(response)), 5)

    def test_saved_values_are_checked_like_link_values(self):
        ListPreference.objects.create(user=self.manager, section="invoices",
                                      query=urlencode({"per_page": "500", "sort": "bogus", "status": "draft",
                                                       "q": "x" * 300, "next": "//evil.example"}))
        entry = self.get("invoice_list")
        self.assertEqual(query(entry["Location"]), {"status": "draft", "per_page": "100"})
        ListPreference.objects.filter(user=self.manager).update(query="per_page=10")
        response = self.get("invoice_list")
        self.assertEqual((response.status_code, len(rows(response))), (200, 20))
        ListPreference.objects.filter(user=self.manager).update(query="per_page=-1&sort=")
        self.assertEqual(self.get("invoice_list").status_code, 200)

    def test_reset_clears_filters_and_search_but_keeps_sort_and_size(self):
        shown = self.get("invoice_list", {**self.STATE, "q": "0", "page": "1"})
        reset = re.search(r'<a href="([^"]*)" class="btn btn-sm btn-outline-secondary"\s+title="Сбросить',
                          text(shown)).group(1)
        reset = unescape(reset)
        self.assertEqual(query(reset), {"sort": "number", "per_page": "50"})
        response = self.client.get(reset)
        self.assertEqual(len(rows(response)), 35)
        sent = FormSubmission(text(response), FILTER_FORM).data()
        self.assertEqual((sent["q"], sent["partner"], sent["status"]), ("", "", ""))
        self.assertEqual(self.saved("invoices"), {"sort": "number", "per_page": "50"})   # и запомненные фильтры
        self.assertEqual(query(self.get("invoice_list")["Location"]), {"sort": "number", "per_page": "50"})

    def test_lists_are_never_cached(self):
        for url_name in ("invoice_list", "shipment_list", "payment_list"):
            response = self.get(url_name, {"per_page": "20"})
            self.assertIn("no-store", response["Cache-Control"], url_name)


# ---------- строка → карточка → «Закрыть» ----------

class RowReturnTests(NavBase):
    def check_round_trip(self, url_name, card_name, docs, state):
        listing = self.get(url_name, state)
        target = rows(listing)[-1]
        card_link = row_url(listing, target)
        self.assertEqual(urlsplit(card_link).path, reverse(card_name, args=[target]))
        close = close_url(self.client.get(card_link))
        self.assertEqual(urlsplit(close).path, reverse(url_name))
        self.assertEqual(urlsplit(close).fragment, f"row-{target}")
        self.assertEqual(query(close), state)
        back = self.client.get(strip_fragment(close))
        self.assertEqual(rows(back), rows(listing))
        self.assertIn(target, rows(back))
        self.assertEqual({k: v for k, v in FormSubmission(text(back), FILTER_FORM).data().items() if v},
                         {k: v for k, v in state.items() if k != "page"})

    def test_invoices(self):
        docs = self.make_invoices(45) + self.make_invoices(3, self.beta)
        self.check_round_trip("invoice_list", "invoice_edit", docs,
                              {"partner": "Альфа", "sort": "number", "per_page": "20", "page": "2"})

    def test_shipments(self):
        docs = self.make_shipments(25)
        self.check_round_trip("shipment_list", "shipment_edit", docs,
                              {"status": "draft", "sort": "-number", "per_page": "20", "page": "2"})

    def test_payments(self):
        docs = self.make_payments(25)
        self.check_round_trip("payment_list", "payment_edit", docs,
                              {"kind": "incoming", "sort": "amount", "per_page": "20", "page": "2"})

    def test_card_actions_keep_the_return(self):
        invoice, = self.make_invoices(1)
        shipment, = self.make_shipments(1)
        self.add_service(invoice, shipment)                     # пустые документы не проводятся
        for card_name, pk, list_name, actions in (("invoice_edit", invoice.pk, "invoice_list", ("post", "unpost")),
                                                  ("shipment_edit", shipment.pk, "shipment_list", ("post",))):
            back = "list?" + urlencode({"status": "draft", "per_page": "50"})
            card = reverse(card_name, args=[pk]) + "?" + urlencode({"back": back})
            for action in actions:
                found = re.search(rf'formaction="([^"]*/{pk}/{action}/[^"]*)"', text(self.client.get(card)))
                location = self.client.post(unescape(found.group(1)))["Location"]
                self.assertEqual(back_of(location), back, (card_name, action))
            found = re.search(rf'formaction="([^"]*/{pk}/delete/[^"]*)"', text(self.client.get(card)))
            location = self.client.post(unescape(found.group(1)))["Location"]
            self.assertEqual(location, reverse(list_name) + "?status=draft&per_page=50" + f"#row-{pk}")

    def test_direct_card_closes_to_list_with_remembered_view(self):
        invoice, = self.make_invoices(1)
        shipment, = self.make_shipments(1)
        payment, = self.make_payments(1)
        for card_name, pk, list_name in (("invoice_edit", invoice.pk, "invoice_list"),
                                         ("shipment_edit", shipment.pk, "shipment_list"),
                                         ("payment_edit", payment.pk, "payment_list")):
            self.assertEqual(close_url(self.client.get(reverse(card_name, args=[pk]))), reverse(list_name))
        self.get("shipment_list", {"sort": "number", "per_page": "50"})
        self.assertEqual(query(self.get("shipment_list")["Location"]), {"sort": "number", "per_page": "50"})

    def test_saved_after_edit_closes_to_same_row(self):
        shipment, = self.make_shipments(1)
        listing = self.get("shipment_list", {"per_page": "20"})
        card = row_url(listing, shipment.pk)
        saved = self.client.post(card, {**FormSubmission(text(self.client.get(card)), "doc-form").data(),
                                        "action": "save"})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(back_of(saved["Location"]), "list?per_page=20")
        self.assertEqual(close_url(self.client.get(saved["Location"])),
                         reverse("shipment_list") + f"?per_page=20#row-{shipment.pk}")

    def test_bulk_copy_returns_to_list_state(self):
        self.make_invoices(2)
        response = self.get("invoice_list", {"status": "draft", "sort": "number", "per_page": "50", "page": "1"})
        copy = unescape(re.search(r'formaction="([^"]*copy[^"]*)"', text(response)).group(1))
        self.assertEqual(back_of(copy), "list?status=draft&sort=number&per_page=50")


# ---------- документ удалён, не подходит под фильтр, страницы больше нет ----------

class VanishedRowTests(NavBase):
    def open_from_list(self, state, pk):
        listing = self.get("invoice_list", state)
        self.assertIn(pk, rows(listing))
        return row_url(listing, pk)

    def delete_from_card(self, card):
        found = re.search(r'formaction="([^"]*/delete/[^"]*)"', text(self.client.get(card)))
        return self.client.post(unescape(found.group(1)))

    def test_deleted_document_returns_to_same_page_without_it(self):
        invoices = self.make_invoices(45)
        state = {"sort": "number", "per_page": "20", "page": "2"}
        before = rows(self.get("invoice_list", state))
        target = before[5]
        location = self.delete_from_card(self.open_from_list(state, target))["Location"]
        self.assertEqual(query(location), state)
        self.assertTrue(location.endswith(f"#row-{target}"))
        after = self.client.get(strip_fragment(location))
        self.assertEqual(after.status_code, 200)
        self.assertNotIn(target, rows(after))
        self.assertEqual(rows(after), [pk for pk in before if pk != target] + [rows(after)[-1]])
        self.assertEqual(len(invoices) - 1, Invoice.objects.count())

    def test_vanished_page_shows_last_page(self):
        self.make_invoices(21)
        state = {"sort": "number", "per_page": "20", "page": "2"}
        only, = rows(self.get("invoice_list", state))
        location = self.delete_from_card(self.open_from_list(state, only))["Location"]
        self.assertEqual(query(location), state)                      # адрес — прежняя страница 2
        after = self.client.get(strip_fragment(location))
        self.assertEqual(after.status_code, 200)
        self.assertEqual(len(rows(after)), 20)                        # её больше нет — последняя (первая)
        self.assertContains(after, "Показаны 1–20 из 20")
        self.assertNotIn(only, rows(after))

    def test_document_no_longer_matching_filter_keeps_filter(self):
        invoices = self.make_invoices(3)
        self.add_service(invoices[1])                           # пустой счёт не выставить
        state = {"status": "draft", "per_page": "20"}
        card = self.open_from_list(state, invoices[1].pk)
        found = re.search(rf'formaction="([^"]*/{invoices[1].pk}/post/[^"]*)"', text(self.client.get(card)))
        posted = self.client.post(unescape(found.group(1)))["Location"]
        close = close_url(self.client.get(posted))
        after = self.client.get(strip_fragment(close))
        self.assertEqual(rows(after), [invoices[2].pk, invoices[0].pk])     # фильтр не снят ради строки
        self.assertEqual(FormSubmission(text(after), FILTER_FORM).data()["status"], "draft")


# ---------- контрагент: ссылки и цепочка возврата ----------

class CounterpartyLinkTests(NavBase):
    def test_list_names_link_to_counterparty_when_allowed(self):
        invoice, = self.make_invoices(1)
        shipment, = self.make_shipments(1)
        payment, = self.make_payments(1)
        for user, url_name, pk, linked in ((self.manager, "invoice_list", invoice.pk, True),
                                           (self.manager, "shipment_list", shipment.pk, True),
                                           (self.manager, "payment_list", payment.pk, True),
                                           (self.accountant, "payment_list", payment.pk, True),
                                           (self.storekeeper, "shipment_list", shipment.pk, False)):
            self.client.force_login(user)
            response = self.get(url_name, {"sort": "number", "per_page": "20"})
            links = party_links(response)
            if not linked:
                self.assertEqual(links, [], (user, url_name))
                self.assertContains(response, "<td>Альфа</td>")
                continue
            (href, name), = links
            self.assertEqual(name, "Альфа")
            self.assertEqual(urlsplit(href).path, reverse("counterparty_edit", args=[self.alpha.pk]))
            section = {"invoice_list": "invoices", "shipment_list": "shipments", "payment_list": "payments"}[url_name]
            self.assertEqual(back_of(href), f"list:{section}@{pk}?sort=number&per_page=20")
            close = close_url(self.client.get(href))
            self.assertEqual(close, reverse(url_name) + f"?sort=number&per_page=20#row-{pk}")

    def test_name_is_escaped(self):
        odd = Counterparty.objects.create(name='<b>"Ъ"</b>', partner_type=Counterparty.TYPE_CUSTOMER)
        self.make_invoices(1, odd)
        response = self.get("invoice_list")
        self.assertNotIn('<b>"Ъ"</b>', text(response))
        self.assertEqual(party_links(response)[0][1], '<b>"Ъ"</b>')

    def chain(self, url_name, card_name, kind, docs):
        state = {"partner": "Альфа", "sort": "number", "per_page": "20", "page": "2"}
        listing = self.get(url_name, state)
        target = rows(listing)[3]
        card_url = row_url(listing, target)
        card = self.client.get(card_url)
        link = open_link(card)
        self.assertFalse(link["new_tab"] or link["disabled"])
        self.assertEqual(urlsplit(link["href"]).path, reverse("counterparty_edit", args=[self.alpha.pk]))
        self.assertEqual(back_of(link["href"]), f"{kind}:{target};list?" + urlencode(state))
        party = self.client.get(link["href"])
        self.assertEqual(party.status_code, 200)
        to_card = close_url(party)
        self.assertEqual(to_card, card_url)                            # в тот же документ, с тем же возвратом
        to_list = close_url(self.client.get(to_card))
        self.assertEqual(to_list, reverse(url_name) + "?" + urlencode(state) + f"#row-{target}")
        back = self.client.get(strip_fragment(to_list))
        self.assertEqual(rows(back), rows(listing))
        self.assertEqual(FormSubmission(text(back), FILTER_FORM).data()["partner"], "Альфа")

    def test_chain_from_invoice(self):
        self.chain("invoice_list", "invoice_edit", "invoice", self.make_invoices(30) + self.make_invoices(2, self.beta))

    def test_chain_from_shipment(self):
        self.chain("shipment_list", "shipment_edit", "shipment",
                   self.make_shipments(30) + self.make_shipments(2, self.beta))

    def test_chain_from_payment(self):
        self.chain("payment_list", "payment_edit", "payment", self.make_payments(30) + self.make_payments(2, self.beta))

    def test_open_button_in_forms(self):
        invoice, = self.make_invoices(1)
        shipment, = self.make_shipments(1)
        # новый документ: контрагент не выбран — кнопка неактивна; ссылка — в новую вкладку, без возврата
        link = open_link(self.client.get(reverse("invoice_create")))
        self.assertTrue(link["new_tab"] and link["disabled"])
        self.assertEqual((link["href"], link["data-open-query"]), ("#", ""))
        # сохранённый — в той же вкладке
        link = open_link(self.client.get(reverse("shipment_edit", args=[shipment.pk])))
        self.assertEqual(link["href"], reverse("counterparty_edit", args=[self.alpha.pk])
                         + "?" + urlencode({"back": f"shipment:{shipment.pk}"}))
        self.assertFalse(link["new_tab"])
        self.assertEqual(link["data-open-base"], reverse("counterparty_edit", args=[0]))
        # поле выбора не стало ссылкой: прежнее поле ввода и карандаш на месте
        page = text(self.client.get(reverse("invoice_edit", args=[invoice.pk])))
        self.assertIn('class="form-control ac-input', page)
        self.assertIn("ac-edit", page)
        # кладовщику карточка контрагента закрыта — кнопки нет
        self.client.force_login(self.storekeeper)
        self.assertIsNone(open_link(self.client.get(reverse("shipment_edit", args=[shipment.pk]))))
        self.assertEqual(self.client.get(reverse("counterparty_edit", args=[self.alpha.pk])).status_code, 403)

    def test_counterparty_card_return_safety(self):
        invoice, = self.make_invoices(1)
        card = reverse("counterparty_edit", args=[self.alpha.pk])
        for back in ("https://evil.example/", "//evil.example", "/admin/", "javascript:alert(1)", "list:evil@1",
                     "list:invoices@abc", "list:invoices@1;invoice:1", "invoice:999999", "counterparty:1",
                     "list:invoices@1?next=//evil.example", "list:invoices@" + "9" * 40, "list:invoices@1?q=" + "x" * 3000,
                     f"invoice:{invoice.pk};invoice:{invoice.pk};invoice:{invoice.pk};list", "list:ИНВ@1",
                     f"invoice:{invoice.pk}/../../admin"):
            close = close_url(self.client.get(card, {"back": back}))
            self.assertNotIn("evil", close, back)
            self.assertFalse(close.startswith("//") or "://" in close or "admin" in close, back)
            self.assertTrue(close.startswith((reverse("counterparty_list"), reverse("invoice_list"),
                                              reverse("invoice_edit", args=[invoice.pk]))), (back, close))
        self.assertEqual(close_url(self.client.get(card)), reverse("counterparty_list"))

    def test_return_into_closed_section_falls_back(self):
        """Бухгалтеру счета закрыты: из его карточки контрагента в них не вернуться."""
        invoice, = self.make_invoices(1)
        self.client.force_login(self.accountant)
        card = reverse("counterparty_edit", args=[self.alpha.pk])
        for back in (f"list:invoices@{invoice.pk}?per_page=20", f"invoice:{invoice.pk};list?per_page=20"):
            self.assertEqual(close_url(self.client.get(card, {"back": back})), reverse("counterparty_list"), back)
        self.assertEqual(close_url(self.client.get(card, {"back": "list:payments@1?per_page=50"})),
                         reverse("payment_list") + "?per_page=50#row-1")

    def counterparty_data(self, party):
        return {"name": party.name, "full_name": "", "kind": party.kind, "partner_type": party.partner_type,
                "inn": "", "kpp": "", "ogrn": "", "okpo": "", "legal_address": "", "actual_address": "",
                "phone": "", "email": "", "contact_person": "", "director_name": "", "comment": "",
                "is_active": "on",
                "banks-TOTAL_FORMS": "0", "banks-INITIAL_FORMS": "0", "banks-MIN_NUM_FORMS": "0",
                "banks-MAX_NUM_FORMS": "1000", "contacts-TOTAL_FORMS": "0", "contacts-INITIAL_FORMS": "0",
                "contacts-MIN_NUM_FORMS": "0", "contacts-MAX_NUM_FORMS": "1000"}

    def test_saving_counterparty_keeps_return(self):
        invoice, = self.make_invoices(1)
        back = f"invoice:{invoice.pk};list?per_page=20"
        card = reverse("counterparty_edit", args=[self.alpha.pk])
        saved = self.client.post(card + "?" + urlencode({"back": back}), self.counterparty_data(self.alpha))
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(back_of(saved["Location"]), back)
        self.assertEqual(close_url(self.client.get(saved["Location"])),
                         reverse("invoice_edit", args=[invoice.pk]) + "?back=list%3Fper_page%3D20")
        embedded = self.client.post(card + "?" + urlencode({"back": back, "embed": "1"}),
                                    self.counterparty_data(self.alpha))
        self.assertEqual(query(embedded["Location"]), {"back": back, "embed": "1"})
        plain = self.client.post(card, self.counterparty_data(self.alpha))
        self.assertEqual(plain["Location"], card)

    def test_payment_from_invoice_still_returns_to_invoice(self):
        """Прежний возврат платёж → счёт: «Закрыть» платежа ведёт в счёт, контрагент — в платёж."""
        invoice, = self.make_invoices(1)
        product = Product.objects.create(name="Товар", unit=Unit.objects.create(name="шт"))
        invoice.lines.create(product=product, quantity=1, price=100, vat_rate="none")
        invoice.post()
        response = send_key(self.client, invoice, key_from_card(self.client, invoice, Account.KIND_CASH),
                            Account.KIND_CASH)
        payment = Payment.objects.get(invoice=invoice)
        card = self.client.get(response["Location"])
        self.assertEqual(close_url(card), reverse("invoice_edit", args=[invoice.pk]))
        link = open_link(card)
        self.assertEqual(back_of(link["href"]), f"payment:{payment.pk};invoice:{invoice.pk}")
        self.assertEqual(close_url(self.client.get(link["href"])), response["Location"])
