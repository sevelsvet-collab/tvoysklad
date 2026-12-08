"""Возврат к исходному списку через документы, созданные из карточки, и длинные фильтры — на сервере.

Цепочки: список счетов (фильтр, сортировка, размер, страница) → счёт → «Входящий платёж»,
«Приходный ордер», «Создать отгрузку» или «Копировать» → созданный документ → «Сохранить»,
«Сохранить и провести» → «Закрыть» → тот же счёт → «Закрыть» → тот же список к строке счёта.
Запомненный вид, изменённый в другой вкладке, место возврата не подменяет. Права, защита от
повторного нажатия и прямое открытие документов — как раньше.

Длинные фильтры (не помещаются в адрес карточки) хранятся на сервере целиком
(core.ReturnContext, apps/core/return_to.py): возврат с ними, запомненный вид с ними, изоляция
пользователей и вкладок, отсутствующая и устаревшая ссылка, пределы хранения.

Проверяется то, что видит пользователь: строки и значения формы фильтра списка, кнопки
«Закрыть». Прокрутка, «Назад» и вкладки браузера — apps/sales/tests_browser_list_navigation.py.
"""
import re
from datetime import date, timedelta
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Product, Unit
from apps.core import return_to
from apps.core.listing import MAX_VALUE
from apps.core.models import ListPreference, ReturnContext, SubmitToken
from apps.core.tests_list_navigation import (
    FILTER_FORM, NavBase, back_of, close_url, party_links, query, row_url, rows, strip_fragment, text,
)
from apps.finance.models import Account, Payment
from apps.finance.testing import key_from_money
from apps.partners.models import Counterparty
from apps.partners.tests_contract_form import FormSubmission
from apps.sales.models import Invoice, Shipment

# 159 знаков: два таких фильтра (отбор по покупателю и поиск) не помещаются в адрес карточки
LONG_NAME = ("Общество с ограниченной ответственностью «Северо-Западная торгово-промышленная компания "
             "по поставкам строительных, отделочных и кровельных материалов» (филиал)")
GUNICORN_LINE = 4094            # предел строки запроса рабочего сервера (gunicorn limit_request_line)


class ChainBase(NavBase):
    PARAMS = {"partner": "Альф", "sort": "number", "per_page": "20", "page": "2"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.product = Product.objects.create(name="Товар", unit=Unit.objects.create(name="шт"))
        cls.bank = Account.objects.create(organization=cls.org, name="Расчётный", kind=Account.KIND_BANK,
                                          is_default=True)
        cls.mine = cls.make_invoices(45)
        cls.make_invoices(5, cls.beta, start=100)
        for invoice in cls.mine:
            invoice.lines.create(product=cls.product, quantity=1, price=100, vat_rate="none")

    def open_from_list(self, params=None):
        """Список → щелчок по строке: (ответ списка, id счёта, адрес карточки из строки)."""
        listing = self.get("invoice_list", params or self.PARAMS)
        pk = rows(listing)[5]
        return listing, pk, row_url(listing, pk)

    @staticmethod
    def button(card, url_name, pk):
        """formaction и ключ кнопки карточки счёта — то, что отправит браузер."""
        action = re.escape(reverse(url_name, args=[pk]))
        found = re.search(rf'<button[^>]*formaction="({action}[^"]*)"[^>]*>', text(card))
        assert found, f"в карточке нет кнопки {url_name}"
        key = re.search(r'name="payment_key" value="([^"]+)"', found.group(0))
        return unescape(found.group(1)), (unescape(key.group(1)) if key else None)

    def other_tab_changes_view(self):
        """Другая вкладка показывает раздел в другом виде — запомненный вид меняется."""
        self.get("invoice_list", {"partner": "Бет", "sort": "-number", "per_page": "50"})
        self.assertEqual(self.saved("invoices"), {"partner": "Бет", "sort": "-number", "per_page": "50"})

    def assertInvoiceCard(self, url, pk, back):
        self.assertEqual((urlsplit(url).path, back_of(url)), (reverse("invoice_edit", args=[pk]), back))

    def assertListAt(self, url, listing, pk, params=None):
        """«Закрыть» привёл в тот же список: те же параметры, строки и поля фильтра; строка счёта — в адресе."""
        params = params or self.PARAMS
        self.assertEqual((urlsplit(url).path, query(url), urlsplit(url).fragment),
                         (reverse("invoice_list"), params, f"row-{pk}"))
        shown = self.client.get(strip_fragment(url))
        self.assertEqual(shown.status_code, 200)
        self.assertEqual(rows(shown), rows(listing))
        self.assertIn(pk, rows(shown))
        sent = {key: value for key, value in FormSubmission(text(shown), FILTER_FORM).data().items() if value}
        self.assertEqual(sent, {key: value for key, value in params.items() if key != "page"})
        self.assertEqual(shown.context["page_obj"].number, int(params.get("page", 1)))


# ---------- платёж, ордер, отгрузка и копия из счёта ----------

class PaymentFromInvoiceTests(ChainBase):
    def test_payment_save_and_post_then_close_to_invoice_then_to_list(self):
        listing, pk, card = self.open_from_list()
        action, key = self.button(self.client.get(card), "invoice_to_payment", pk)
        self.assertEqual(back_of(action), back_of(card))            # кнопка несёт место возврата счёта
        self.other_tab_changes_view()
        created = self.client.post(action, {"payment_key": key})
        payment = Payment.objects.get(invoice_id=pk)
        self.assertEqual(urlsplit(created["Location"]).path, reverse("payment_edit", args=[payment.pk]))
        self.assertEqual(back_of(created["Location"]), f"invoice:{pk};{back_of(card)}")
        page = self.client.get(created["Location"])
        for pressed in ("save", "save_post"):                        # «Сохранить», «Сохранить и провести»
            saved = self.client.post(created["Location"],
                                     {**FormSubmission(text(page), "doc-form").data(), "action": pressed})
            self.assertEqual((saved.status_code, saved["Location"]), (302, created["Location"]), pressed)
            page = self.client.get(saved["Location"])
        payment.refresh_from_db()
        self.assertEqual(payment.status, "posted")
        invoice = close_url(page)
        self.assertInvoiceCard(invoice, pk, back_of(card))
        self.assertListAt(close_url(self.client.get(invoice)), listing, pk)

    def test_cash_order_closes_to_invoice_then_to_list(self):
        listing, pk, card = self.open_from_list()
        action, key = self.button(self.client.get(card), "invoice_to_cash_order", pk)
        self.other_tab_changes_view()
        created = self.client.post(action, {"payment_key": key})
        self.assertEqual(Payment.objects.get(invoice_id=pk).account, self.cash)
        invoice = close_url(self.client.get(created["Location"]))
        self.assertInvoiceCard(invoice, pk, back_of(card))
        self.assertListAt(close_url(self.client.get(invoice)), listing, pk)

    def test_repeated_press_and_refusals_keep_invoice_return(self):
        listing, pk, card = self.open_from_list()
        action, key = self.button(self.client.get(card), "invoice_to_payment", pk)
        first = self.client.post(action, {"payment_key": key})
        second = self.client.post(action, {"payment_key": key})     # двойное нажатие — тот же платёж
        self.assertEqual(Payment.objects.filter(invoice_id=pk).count(), 1)
        self.assertEqual(second["Location"], first["Location"])
        refused = self.client.post(action, {"payment_key": "испорченный"})
        self.assertInvoiceCard(refused["Location"], pk, back_of(card))
        Payment.objects.get(invoice_id=pk).post()                    # счёт оплачен полностью
        action, key = self.button(self.client.get(card), "invoice_to_payment", pk)
        paid = self.client.post(action, {"payment_key": key})
        self.assertInvoiceCard(paid["Location"], pk, back_of(card))
        self.assertEqual(Payment.objects.filter(invoice_id=pk).count(), 1)

    def test_direct_invoice_and_closed_invoice_card(self):
        pk = self.mine[0].pk
        action, key = self.button(self.client.get(reverse("invoice_edit", args=[pk])), "invoice_to_payment", pk)
        self.assertEqual(action, reverse("invoice_to_payment", args=[pk]))    # открыт напрямую — без места
        created = self.client.post(action, {"payment_key": key})
        self.assertEqual(back_of(created["Location"]), f"invoice:{pk}")
        invoice = close_url(self.client.get(created["Location"]))
        self.assertEqual(invoice, reverse("invoice_edit", args=[pk]))
        self.assertEqual(close_url(self.client.get(invoice)), reverse("invoice_list"))   # как прямое открытие счёта
        # бухгалтеру карточка счёта закрыта: ордер с местом возврата счёта закрывается в платежи
        _, other, card = self.open_from_list()
        self.client.force_login(self.accountant)
        key = key_from_money(self.client, other, Account.KIND_CASH)
        created = self.client.post(reverse("invoice_to_cash_order", args=[other]) + "?"
                                   + urlencode({"back": back_of(card)}), {"payment_key": key})
        self.assertEqual(close_url(self.client.get(created["Location"])), reverse("payment_list"))


class ShipmentAndCopyFromInvoiceTests(ChainBase):
    def test_shipment_closes_to_invoice_then_to_list(self):
        listing, pk, card = self.open_from_list()
        action, _ = self.button(self.client.get(card), "invoice_to_shipment", pk)
        self.assertEqual(back_of(action), back_of(card))
        self.other_tab_changes_view()
        created = self.client.post(action)
        shipment = Shipment.objects.get(invoice_id=pk)
        self.assertEqual(urlsplit(created["Location"]).path, reverse("shipment_edit", args=[shipment.pk]))
        self.assertEqual(back_of(created["Location"]), f"invoice:{pk};{back_of(card)}")
        page = self.client.get(created["Location"])
        saved = self.client.post(created["Location"], {**FormSubmission(text(page), "doc-form").data(),
                                                       "action": "save"})
        self.assertEqual((saved.status_code, saved["Location"]), (302, created["Location"]))
        invoice = close_url(self.client.get(saved["Location"]))
        self.assertInvoiceCard(invoice, pk, back_of(card))
        self.assertListAt(close_url(self.client.get(invoice)), listing, pk)

    def test_storekeeper_without_invoice_card_closes_to_shipments(self):
        _, pk, card = self.open_from_list()
        self.client.force_login(self.storekeeper)
        created = self.client.post(reverse("invoice_to_shipment", args=[pk]) + "?" + urlencode({"back": back_of(card)}))
        self.assertEqual(created.status_code, 302)
        self.assertEqual(close_url(self.client.get(created["Location"])), reverse("shipment_list"))

    def test_shipment_from_directly_opened_invoice(self):
        pk = self.mine[0].pk
        created = self.client.post(reverse("invoice_to_shipment", args=[pk]))
        invoice = close_url(self.client.get(created["Location"]))
        self.assertEqual(invoice, reverse("invoice_edit", args=[pk]))
        self.assertEqual(close_url(self.client.get(invoice)), reverse("invoice_list"))   # как прямое открытие счёта

    def test_copy_from_card_closes_to_invoice_then_to_list(self):
        listing, pk, card = self.open_from_list()
        copy = unescape(re.search(r'<a href="([^"]*/copy/[^"]*)"', text(self.client.get(card))).group(1))
        self.assertEqual(back_of(copy), f"invoice:{pk};{back_of(card)}")
        invoice = close_url(self.client.get(copy))
        self.assertInvoiceCard(invoice, pk, back_of(card))
        self.assertListAt(close_url(self.client.get(invoice)), listing, pk)


# ---------- длинные фильтры ----------

class LongFilterTests(ChainBase):
    PARAMS = {"partner": LONG_NAME, "q": LONG_NAME, "status": "draft", "sort": "number", "per_page": "20",
              "page": "2"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.long_party = Counterparty.objects.create(name=LONG_NAME, partner_type=Counterparty.TYPE_CUSTOMER)
        cls.long_invoices = cls.make_invoices(45, cls.long_party, start=200)
        for invoice in cls.long_invoices:
            invoice.lines.create(product=cls.product, quantity=1, price=100, vat_rate="none")

    def ref_of(self, card):
        found = re.fullmatch(r"list~([A-Za-z0-9_-]{16,32})", back_of(card))
        self.assertTrue(found, back_of(card))
        return found.group(1)

    def test_card_counterparty_and_payment_chains_keep_long_filters_whole(self):
        listing, pk, card = self.open_from_list()
        self.assertGreater(len(listing.context["list_query"]), return_to.MAX_INLINE)   # не помещаются в адрес
        ref = self.ref_of(card)
        self.assertLess(len(card), 100)
        self.assertListAt(close_url(self.client.get(card)), listing, pk, self.PARAMS)
        # контрагент из строки списка → «Закрыть» → тот же список к той же строке
        link = dict((row, href) for row, (href, _) in zip(rows(listing), party_links(listing)))[pk]
        self.assertEqual(back_of(link), f"list:invoices@{pk}~{ref}")
        self.assertListAt(close_url(self.client.get(link)), listing, pk, self.PARAMS)
        # платёж из счёта; повтор нажатия ведёт туда же, хотя адрес длиннее записи ключа (512)
        action, key = self.button(self.client.get(card), "invoice_to_payment", pk)
        created = self.client.post(action, {"payment_key": key})
        self.assertEqual(self.client.post(action, {"payment_key": key})["Location"], created["Location"])
        self.assertEqual(back_of(created["Location"]), f"invoice:{pk};list~{ref}")
        invoice = close_url(self.client.get(created["Location"]))
        self.assertInvoiceCard(invoice, pk, f"list~{ref}")
        self.assertListAt(close_url(self.client.get(invoice)), listing, pk, self.PARAMS)

    def test_long_payment_return_repeats_even_when_key_record_keeps_only_card(self):
        listing, pk, card = self.open_from_list({**self.PARAMS, "q": LONG_NAME[:100], "partner": LONG_NAME[:60]})
        inline = back_of(card)
        self.assertTrue(inline.startswith("list?"), inline)              # помещается — фильтры прямо в адресе
        action, key = self.button(self.client.get(card), "invoice_to_payment", pk)
        first = self.client.post(action, {"payment_key": key})
        self.assertGreater(len(first["Location"]), 512)
        self.assertEqual(SubmitToken.objects.get(url__contains="/payments/").url, urlsplit(first["Location"]).path)
        self.assertEqual(self.client.post(action, {"payment_key": key})["Location"], first["Location"])

    def test_remembered_view_keeps_long_filters(self):
        longest = (LONG_NAME + " " + LONG_NAME)[:MAX_VALUE]
        params = {**self.PARAMS, "partner": longest, "q": longest}
        self.get("invoice_list", params)
        # прежний предел запомненного вида — 2000 знаков: такие фильтры не запоминались
        self.assertGreater(len(ListPreference.objects.get(user=self.manager, section="invoices").query), 2000)
        entry = self.get("invoice_list")
        self.assertEqual(query(entry["Location"]), {k: v for k, v in params.items() if k != "page"})

    def test_longest_valid_filters_fit(self):
        """Самые длинные значения, которые дают ввести поля списка (maxlength 200: 200 знаков по три
        байта), и все остальные фильтры: адрес списка проходит рабочий сервер, возврат и запомненный
        вид — целиком."""
        wide = "語" * MAX_VALUE
        party = Counterparty.objects.create(name=wide, partner_type=Counterparty.TYPE_CUSTOMER)
        invoices = self.make_invoices(25, party, start=400)
        params = {"date_from": "2027-01-01", "date_to": "2027-12-31", "partner": wide, "status": "draft",
                  "organization": str(self.org.pk), "warehouse": str(self.wh.pk), "q": wide, "sort": "-customer",
                  "per_page": "20", "page": "2"}
        listing = self.get("invoice_list", params)
        self.assertEqual(len(rows(listing)), 5)
        line = f"GET {reverse('invoice_list')}?{listing.context['list_query']} HTTP/1.1"
        self.assertLess(len(line), GUNICORN_LINE)
        pk = rows(listing)[0]
        self.assertIn(pk, [invoice.pk for invoice in invoices])
        self.ref_of(row_url(listing, pk))
        self.assertListAt(close_url(self.client.get(row_url(listing, pk))), listing, pk, params)
        self.assertEqual(self.saved("invoices"), {k: v for k, v in params.items() if k not in ("page", "per_page")})

    def test_reference_belongs_to_its_user(self):
        listing, pk, card = self.open_from_list()
        ref = self.ref_of(card)
        self.client.force_login(self.manager2)
        # чужая ссылка ничего не открывает — список раздела в запомненном виде этого пользователя
        self.assertEqual(close_url(self.client.get(card)), reverse("invoice_list") + f"#row-{pk}")
        own = self.ref_of(self.open_from_list()[2])
        self.assertNotEqual(own, ref)
        self.assertEqual(ReturnContext.objects.get(token=ref).user, self.manager)

    def test_tabs_get_their_own_unchanging_references(self):
        _, pk, first = self.open_from_list()
        other_params = {**self.PARAMS, "status": "", "sort": "-number", "page": "1"}
        other_listing, other_pk, second = self.open_from_list(other_params)
        self.assertNotEqual(self.ref_of(first), self.ref_of(second))
        self.assertEqual(self.ref_of(self.open_from_list()[2]), self.ref_of(first))   # то же состояние — та же
        self.other_tab_changes_view()
        self.assertEqual(query(close_url(self.client.get(first))), self.PARAMS)
        self.assertListAt(close_url(self.client.get(second)), other_listing, other_pk,
                          {k: v for k, v in other_params.items() if v and k != "page"})

    def test_missing_or_wrong_reference_returns_to_section_list(self):
        listing, pk, card = self.open_from_list()
        ReturnContext.objects.all().delete()                         # удалена за давностью
        close = close_url(self.client.get(card))
        self.assertEqual(close, reverse("invoice_list") + f"#row-{pk}")
        # вход в раздел — запомненный вид (эти же фильтры: их список показывался последним)
        self.assertEqual(query(self.client.get(strip_fragment(close))["Location"]),
                         {k: v for k, v in self.PARAMS.items() if k != "page"})
        card_url = reverse("invoice_edit", args=[pk])
        for back in ("list~" + "A" * 15, "list~" + "A" * 33, "list~../../admin", "list~AAAAAAAAAAAAAAAAAAAAAA",
                     "list:invoices@1~" + "Z" * 22, "list~https://evil.example", "list~//evil.example",
                     "list~AAAAAAAAAAAAAAAAAAAAAA?q=x", f"invoice:{pk};list~" + "B" * 22):
            with self.subTest(back=back):
                close = close_url(self.client.get(card_url, {"back": back}))
                self.assertTrue(close.startswith(reverse("invoice_list")), close)
                self.assertNotIn("evil", close)
                self.assertNotIn("//", close)

    def test_storage_is_bounded(self):
        old = return_to.store_context(self.manager, "q=old")
        ReturnContext.objects.filter(token=old).update(
            used_at=timezone.now() - timedelta(days=return_to.CONTEXT_DAYS + 1))
        tokens = [return_to.store_context(self.manager, f"q=n{index}") for index in range(return_to.KEEP_CONTEXTS + 5)]
        self.assertEqual(ReturnContext.objects.filter(user=self.manager).count(), return_to.KEEP_CONTEXTS)
        self.assertFalse(ReturnContext.objects.filter(token=old).exists())
        self.assertFalse(ReturnContext.objects.filter(token=tokens[0]).exists())
        self.assertTrue(ReturnContext.objects.filter(token=tokens[-1]).exists())
        self.assertEqual(return_to.store_context(self.manager, f"q=n{return_to.KEEP_CONTEXTS + 4}"), tokens[-1])
        # длиннее предела хранения — не сохраняется; место возврата — список без этих фильтров
        self.assertIsNone(return_to.store_context(self.manager, "q=" + "x" * ReturnContext.MAX_QUERY))
        huge = urlencode([(f"k{letter}", "ы" * MAX_VALUE) for letter in "abcdefgh"])
        self.assertEqual(return_to.list_tail(self.manager, huge), "")
        self.assertIsNone(return_to.load_context(self.manager2, tokens[-1]))

    def test_text_fields_do_not_take_more_than_the_list_accepts(self):
        page = text(self.get("invoice_list", {"per_page": "20"}))
        for name in ("q", "partner"):
            self.assertRegex(page, rf'<input[^>]*name="{name}"[^>]*maxlength="{MAX_VALUE}"')
        other = text(self.client.get(reverse("counterparty_list")))
        self.assertNotRegex(other, r'<input[^>]*name="q"[^>]*maxlength=')
