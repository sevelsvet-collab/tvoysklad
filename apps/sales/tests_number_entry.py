"""Номер счёта в карточке (INT-02.1, docs/int-02.1-numbering-navigation.md).

Предложенный номер, ручной свободный номер, подсказки, сохранность введённого и повторная
отправка формы. Карточка читается и отправляется так, как это делает браузер (PageForm).
Сами правила ряда — tests_numbering.py, повторное использование — tests_number_reuse.py,
экран — tests_browser_number_entry.py.
"""
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest import mock

from django.urls import reverse

from apps.catalog.models import Product
from apps.core import numbering
from apps.core.models import DocumentNumber, NumberingChange, SharedDocumentNumber, UsedNumber
from apps.partners.models import Contract, Counterparty

from .models import Invoice, InvoiceLine
from .tests_invoice_copy import PageForm, html, texts
from .tests_numbering import SHARED, NumberingTestCase, flat

NOW = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)          # 24.12.2026 и по Москве


class EntryTestCase(NumberingTestCase):
    """«Сегодня» — 24.12.2026: год новой карточки не зависит от дня прогона."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def new_card(self, client=None, url=None):
        """Поля открытой карточки нового счёта — с выбранным покупателем и одной строкой."""
        page = (client or self.client).get(url or reverse("invoice_create"))
        self.assertEqual(page.status_code, 200)
        values = PageForm(html(page)).values
        values.update({"customer": self.customer.pk, "action": "save", "lines-TOTAL_FORMS": "1",
                       "lines-0-product": self.product.pk, "lines-0-quantity": "1", "lines-0-price": "100",
                       "lines-0-vat_rate": "none"})
        return values

    def send(self, values, client=None, url=None, follow=False, **changes):
        values.update({name: (value.pk if hasattr(value, "pk") else value) for name, value in changes.items()})
        return (client or self.client).post(url or reverse("invoice_create"), values, follow=follow)

    def save_new(self, client=None, **changes):
        """Открыть новый счёт, изменить поля, сохранить. Возвращает созданный счёт."""
        before = set(Invoice.objects.values_list("pk", flat=True))
        response = self.send(self.new_card(client), client, **changes)
        self.assertEqual(response.status_code, 302, flat(response)[:3000] if response.status_code == 200 else "")
        return Invoice.objects.exclude(pk__in=before).get()

    def hint(self, client=None, **params):
        response = (client or self.client).get(reverse("invoice_number_preview"), {
            "organization": self.alfa.pk, "date": "2026-12-24", "number": "", **params})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def state(self):
        """Всё, что относится к нумерации: просмотр и подсказки не должны это менять."""
        return [sorted(model.objects.values_list()) for model in
                (DocumentNumber, SharedDocumentNumber, UsedNumber, NumberingChange, Invoice)]


class OwnerRulesTests(EntryTestCase):
    """Примеры владельца: правила ряда."""

    def test_sequence_of_a_new_year(self):
        self.assertEqual(self.next_for(self.alfa), "00001")
        for entered, saved, upcoming in [
            ("", "00001", "00002"), ("", "00002", "00003"), ("00015", "00015", "00016"), ("", "00016", "00017"),
            ("00010", "00010", "00017"),                # меньший свободный: не 00011
            ("", "00017", "00018"), ("00050", "00050", "00051"), ("00007", "00007", "00051"),
        ]:
            with self.subTest(entered=entered or "авто", saved=saved):
                self.assertEqual(self.create_via_form(self.alfa, entered).status_code, 302)
                self.assertEqual(Invoice.objects.latest("pk").number, saved)
                self.assertEqual(self.next_for(self.alfa), upcoming)

    def test_eleven_invoices_and_a_free_smaller_number(self):
        for number in (*range(101, 105), *range(106, 112), 192):
            self.invoice(self.alfa, f"{number:05d}")
        self.assertEqual(Invoice.objects.count(), 11)
        self.assertEqual(self.next_for(self.alfa), "00193")
        self.invoice(self.beta, "00105")                       # у другой организации — не мешает
        self.assertEqual(self.create_via_form(self.alfa, "00105").status_code, 302)
        self.assertEqual(self.next_for(self.alfa), "00193")
        self.assertEqual(self.save_new().number, "00193")

    def test_shared_series_checks_all_organizations(self):
        self.invoice(self.alfa, "00192")
        self.invoice(self.beta, "00105")
        self.switch(SHARED)
        self.assertEqual(self.create_via_form(self.alfa, "00105").status_code, 200)
        self.assertEqual(self.create_via_form(self.alfa, "00106").status_code, 302)
        self.assertEqual(self.next_for(self.beta), "00193")

    def test_years_are_independent(self):
        self.invoice(self.alfa, "00040", day=date(2026, 12, 31))
        self.assertEqual(self.invoice(self.alfa, day=date(2027, 1, 1)).number, "00001")
        self.assertEqual(self.invoice(self.alfa, day=date(2026, 6, 1)).number, "00041")     # задним числом
        self.assertEqual(self.invoice(self.alfa, day=date(2027, 1, 2)).number, "00002")
        self.assertEqual(self.invoice(self.alfa, day=date(2025, 3, 1)).number, "00001")

    def test_opening_and_saving_keeps_the_number_as_written(self):
        for number in ("56", "0077", "А-15"):
            doc = self.filled(self.alfa, number)
            before = self.next_for(self.alfa)
            self.assertEqual(self.card_data(doc)["number"], number)
            self.assertEqual(self.edit(doc, comment="правка").status_code, 302)
            doc.refresh_from_db()
            self.assertEqual((doc.number, doc.comment), (number, "правка"))
            self.assertEqual(self.next_for(self.alfa), before)

    def test_zeros_and_spaces_are_the_same_number(self):
        self.invoice(self.alfa, "00056")
        for number in ("56", "0056", " 00056 ", "000056"):
            with self.subTest(number=number):
                self.assertEqual(self.create_via_form(self.alfa, number).status_code, 200)
        self.assertEqual(self.save_new(number="  00033 ").number, "00033")     # пробелы по краям не хранятся
        self.assertEqual(self.save_new(number="   ").number, "00057")          # одни пробелы — пустой номер

    def test_stale_counter_never_offers_a_taken_number(self):
        for number in ("00001", "00002", "00003"):
            self.invoice(self.alfa, number)
        DocumentNumber.objects.update(last_number=0)
        self.assertEqual(self.next_for(self.alfa), "00004")
        UsedNumber.objects.all().delete()                      # учёт тоже отстал — есть сами счета
        self.assertEqual(self.next_for(self.alfa), "00004")


class SuggestedNumberTests(EntryTestCase):
    def test_new_card_shows_the_next_number_and_changes_nothing(self):
        self.invoice(self.alfa, "00192")
        before = self.state()
        values = self.new_card()
        self.assertEqual(values["number"], "00193")
        self.assertEqual(values["number_suggested"], "00193")
        self.new_card()
        self.assertEqual(self.state(), before)

    def test_untouched_suggestion_is_saved(self):
        self.assertEqual([self.save_new().number for _ in range(3)], ["00001", "00002", "00003"])
        self.assertEqual(self.next_for(self.alfa), "00004")

    def test_suggestion_taken_by_a_colleague_becomes_the_next_number(self):
        values = self.new_card()
        self.assertEqual(self.save_new().number, "00001")       # коллега сохранил раньше
        response = self.send(values, follow=True)
        self.assertEqual(Invoice.objects.latest("pk").number, "00002")
        self.assertIn("Предложенный номер 00001 к моменту сохранения не подошёл", texts(response))
        self.assertEqual(Invoice.objects.count(), 2)

    def test_typed_number_is_never_replaced(self):
        """Тот же номер, но вписан вручную (отметка снята): занят — отказ, а не другой номер."""
        values = self.new_card()
        self.save_new()
        response = self.send(values, number="00001", number_suggested="")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(PageForm(html(response)).values["number"], "00001")

    def test_other_organization_gets_a_number_of_its_own_series(self):
        self.invoice(self.alfa, "00192")
        self.invoice(self.beta, "00004")
        doc = self.save_new(organization=self.beta)             # номер в поле — ещё от «Альфы»
        self.assertEqual((doc.organization, doc.number), (self.beta, "00005"))
        self.assertEqual(self.next_for(self.alfa), "00193")

    def test_other_year_gets_a_number_of_its_own_series(self):
        self.invoice(self.alfa, "00192")
        self.assertEqual(self.save_new(date="2027-01-01").number, "00001")
        self.assertEqual(self.save_new(date="2025-05-05", organization=self.beta).number, "00001")
        self.assertEqual(self.save_new(date="2027-01-01").number, "00002")
        self.assertEqual(self.next_for(self.alfa), "00193")

    def test_typed_number_stays_when_organization_and_year_change(self):
        self.invoice(self.alfa, "00192")
        doc = self.save_new(number="00077", organization=self.beta, date="2027-02-02")
        self.assertEqual((doc.organization, doc.number, doc.date.year), (self.beta, "00077", 2027))

    def test_error_in_another_field_keeps_the_suggestion_automatic(self):
        values = self.new_card()
        self.save_new()                                         # 00001 занял коллега
        response = self.send(values, customer="")
        self.assertEqual(response.status_code, 200)
        again = PageForm(html(response)).values
        self.assertEqual((again["number"], again["number_suggested"]), ("00002", "00002"))
        self.send(again, customer=self.customer)
        self.assertEqual(Invoice.objects.latest("pk").number, "00002")

    def test_error_in_another_field_keeps_the_typed_number(self):
        response = self.send(self.new_card(), customer="", number="00044")
        again = PageForm(html(response)).values
        self.assertEqual(again["number"], "00044")
        self.assertNotEqual(again["number_suggested"], "00044")

    def test_empty_number_is_still_automatic(self):
        self.invoice(self.alfa, "00192")
        self.assertEqual(self.save_new(number="").number, "00193")

    def test_copy_is_offered_the_next_number(self):
        source = self.filled(self.beta, "00010")
        url = reverse("invoice_copy", args=[source.pk])
        values = PageForm(html(self.client.get(url))).values
        self.assertEqual((values["number"], values["number_suggested"]), ("00011", "00011"))
        self.assertEqual(self.client.post(url, {**values, "action": "save"}).status_code, 302)
        self.assertEqual(Invoice.objects.latest("pk").number, "00011")

    def test_saved_invoice_shows_its_own_number_without_a_mark(self):
        doc = self.filled(self.alfa, "00010")
        values = self.card_data(doc)
        self.assertEqual(values["number"], "00010")
        self.assertEqual(values["number_suggested"], "")
        # кнопка подбора в сохранённом счёте: номер в поле и отметка — следующий номер ряда
        self.edit(doc, number="00011", number_suggested="00011")
        doc.refresh_from_db()
        self.assertEqual(doc.number, "00011")

    def test_stopped_series_leaves_the_field_empty_and_explains(self):
        DocumentNumber.objects.create(organization=self.alfa, doc_type="invoice", year=2026,
                                      last_number=numbering.MAX_VALUE)
        page = self.client.get(reverse("invoice_create"))
        values = PageForm(html(page)).values
        self.assertEqual((values["number"], values["number_suggested"]), ("", ""))
        self.assertIn("исчерпан", flat(page))
        self.assertEqual(self.save_new(number="00001").number, "00001")


class NumberHintTests(EntryTestCase):
    """Подсказка до сохранения: ответ сервера, который показывает static/js/number-preview.js."""

    def setUp(self):
        super().setUp()
        self.taken = self.invoice(self.alfa, "00105", day=date(2026, 9, 17))
        self.invoice(self.alfa, "00192")

    def test_free_smaller_number(self):
        data = self.hint(number="00106")
        self.assertEqual((data["kind"], data["next"], data["offer"]), ("keep", "00193", ""))
        self.assertIn("Номер 00106 свободен", data["text"])
        self.assertIn("Следующий автоматический номер останется 00193", data["text"])

    def test_free_larger_number(self):
        data = self.hint(number="00500")
        self.assertEqual((data["kind"], data["next"]), ("raise", "00501"))
        self.assertIn("Номер 00500 свободен", data["text"])
        self.assertIn("Следующий автоматический номер станет 00501", data["text"])

    def test_taken_number_names_the_date_and_offers_the_next(self):
        data = self.hint(number="105")
        self.assertEqual((data["kind"], data["offer"]), ("taken", "00193"))
        self.assertIn("Номер 105 уже используется в счёте от 17.09.2026", data["text"])
        self.assertIn("Следующий свободный номер — 00193", data["text"])
        self.assertIn("«105» и «00105» — один номер", data["text"])

    def test_number_used_before_needs_an_administrator(self):
        self.taken.delete()
        for name in ("manager", "admin"):
            data = self.hint(self.as_user(name), number="00105")
            self.assertEqual((data["kind"], data["offer"]), ("used", "00193"))
            self.assertIn("Этот номер ранее выдавался", data["text"])
            self.assertIn("подтверждение администратора", data["text"])

    def test_pick_the_next_number(self):
        before = self.state()
        data = self.hint(suggest="1", number="00106")
        self.assertEqual((data["kind"], data["number"]), ("suggest", "00193"))
        self.assertEqual(self.hint(suggest="1", organization=self.beta.pk)["number"], "00001")
        self.assertEqual(self.hint(suggest="1", date="2027-01-01")["number"], "00001")
        for _ in range(3):
            self.assertEqual(self.hint(suggest="1")["number"], "00193")     # не резервируется
        self.assertEqual(self.state(), before)

    def test_checks_write_nothing(self):
        before = self.state()
        for number in ("00105", "00106", "00500", "А-1", "", "1" * 19, " 7 "):
            self.hint(number=number)
        self.assertEqual(self.state(), before)

    def test_answer_has_no_customer_or_money(self):
        self.taken.lines.create(product=self.product, quantity=3, price="777.77", vat_rate="none")
        Invoice.objects.filter(pk=self.taken.pk).update(comment="секретный комментарий")
        text = str(self.hint(number="105"))
        for secret in (self.customer.name, "777", "2333", "секретный", self.product.name):
            self.assertNotIn(secret, text)
        for name in ("accountant", "keeper"):
            for params in ({"number": "105"}, {"suggest": "1"}):
                response = self.as_user(name).get(reverse("invoice_number_preview"), {
                    "organization": self.alfa.pk, "date": "2026-12-24", **params})
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(response, "17.09.2026", status_code=403)

    def test_shared_series_names_the_organization(self):
        self.switch(SHARED)
        data = self.hint(number="00105", organization=self.beta.pk)
        self.assertEqual((data["kind"], data["offer"]), ("taken", "00193"))
        self.assertIn("«Альфа»", data["text"])

    def test_hint_and_save_agree(self):
        """Подсказка «свободен» — номер принимается; «занят», «выдавался» — нет."""
        Invoice.objects.get(number="00192").delete()
        for number, free in (("00106", True), ("00105", False), ("00192", False), ("А-1", True)):
            with self.subTest(number=number):
                self.assertEqual(self.hint(number=number)["kind"] in ("keep", "raise", "free"), free)
                self.assertEqual(self.create_via_form(self.alfa, number).status_code, 302 if free else 200)


class RefusedNumberKeepsEverythingTests(EntryTestCase):
    """Отказ по номеру не теряет введённое: шапка, строки, скидки, НДС, серийные номера."""

    def filled_values(self):
        self.second = Product.objects.create(name="Насос", unit=self.unit, sale_price=250)
        self.other = Counterparty.objects.create(name="Второй покупатель", partner_type=Counterparty.TYPE_BOTH)
        values = self.new_card()
        values.update({
            "organization": self.beta.pk, "customer": self.other.pk, "date": "2026-11-30", "time": "10:15",
            "due_date": "2026-12-30", "comment": "Срочно, до праздников", "lines-TOTAL_FORMS": "2",
            "lines-0-product": self.product.pk, "lines-0-quantity": "3", "lines-0-price": "120.50",
            "lines-0-discount": "5", "lines-0-vat_rate": "20", "lines-0-serial_numbers": "SN-1\nSN-2\nSN-3",
            "lines-1-product": self.second.pk, "lines-1-quantity": "1.500", "lines-1-price": "250",
            "lines-1-discount": "0", "lines-1-vat_rate": "none", "lines-1-serial_numbers": "",
        })
        return values

    KEPT = ("organization", "customer", "date", "time", "due_date", "comment",
            *(f"lines-{n}-{name}" for n in (0, 1)
              for name in ("product", "quantity", "price", "discount", "vat_rate", "serial_numbers")))

    def assertKept(self, response, values):
        self.assertEqual(response.status_code, 200)
        page = PageForm(html(response)).values
        self.assertEqual({name: page.get(name) for name in self.KEPT}, {name: str(values[name]) for name in self.KEPT})
        for name in (self.product.name, "Насос", "Второй покупатель"):
            self.assertContains(response, name)
        self.assertEqual((Invoice.objects.filter(organization=self.beta).count(), InvoiceLine.objects.count()), (1, 0))

    def test_number_taken_before_saving(self):
        self.invoice(self.beta, "00010")
        values = self.filled_values()
        response = self.send(values, number="00010")
        self.assertKept(response, values)
        self.assertEqual(PageForm(html(response)).values["number"], "00010")

    def test_number_taken_while_saving(self):
        """Форма проверила номер, а к записи его занял коллега (проверка под блокировкой ряда)."""
        values = self.filled_values()
        self.invoice(self.beta, "00010")
        with mock.patch.object(numbering, "check", return_value=None):
            response = self.send(values, number="00010")
        self.assertKept(response, values)

    def test_error_is_shown_at_the_field_and_in_the_summary(self):
        self.invoice(self.beta, "00010", day=date(2026, 9, 17))
        response = self.send(self.filled_values(), number="00010", due_date="не дата")
        page = html(response)
        heading = re.search(r'<h1.*?</h1>', page, re.S).group(0)
        summary = re.search(r'<div[^>]*id="form-errors".*?</div>', page, re.S)
        self.assertIsNotNone(summary, "нет общей сводки ошибок")
        self.assertIn("Счёт не сохранён", summary.group(0))
        for text in (heading, summary.group(0)):
            self.assertIn("Номер 00010 уже используется в счёте от 17.09.2026", re.sub(r"\s+", " ", text))
        self.assertIn("План. дата оплаты", summary.group(0))

    def test_saved_invoice_keeps_edits_too(self):
        self.invoice(self.alfa, "00001")
        doc = self.filled(self.alfa, "00002")
        contract = Contract.objects.create(counterparty=self.customer, number="Д-1", organization=self.alfa,
                                           date=date(2026, 1, 1))
        response = self.edit(doc, number="1", comment="Новый комментарий", contract=contract,
                             **{"lines-0-price": "333.33"})
        page = PageForm(html(response)).values
        self.assertEqual((page["number"], page["comment"], page["contract"], page["lines-0-price"]),
                         ("1", "Новый комментарий", str(contract.pk), "333.33"))
        doc.refresh_from_db()
        self.assertEqual((doc.number, doc.comment), ("00002", ""))
        self.assertEqual(doc.lines.get().price, Decimal("100"))


class RepeatedSaveTests(EntryTestCase):
    """Одна открытая форма — один счёт, сколько бы раз её ни отправили."""

    def test_repeat_opens_the_created_invoice(self):
        for number in (None, "00077", "А-15"):
            with self.subTest(number=number or "предложенный"):
                values = self.new_card()
                if number:
                    values["number"] = number
                first = self.send(dict(values))
                count = Invoice.objects.count()
                second = self.send(dict(values))
                self.assertEqual((first.status_code, second.status_code), (302, 302))
                self.assertEqual(second.url, first.url)
                self.assertEqual(Invoice.objects.count(), count)

    def test_refused_form_can_be_corrected_and_saved(self):
        self.invoice(self.alfa, "00001")
        values = self.new_card()
        refused = self.send(dict(values), number="1")
        self.assertEqual(refused.status_code, 200)
        again = PageForm(html(refused)).values
        self.assertEqual(self.send(again, number="00005", action="save").status_code, 302)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00005"])
