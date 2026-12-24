"""Копирование счёта — в настоящем браузере (Chromium, Playwright).

Карточка или список → «Копировать» → форма → «Закрыть» либо «Сохранить» → место,
откуда начали. Повтор — перехваченный запрос, отправленный заново без изменений;
кнопка «Назад» не используется. Одновременные запросы — только на PostgreSQL: живой
сервер тестов на SQLite делит одно соединение между потоками. Остальные пропуски —
только без Playwright, Chromium или CDN (tag browser).
"""
import re
from decimal import Decimal
from unittest import skipUnless
from urllib.parse import parse_qs

from django.db import connection
from django.test import tag
from django.urls import reverse

from apps.catalog.models import Product
from apps.core.models import SubmitToken
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.finance.models import Account, Payment
from apps.partners.models import Counterparty

from .models import Invoice

POSTGRES = connection.vendor == "postgresql"
ONLY_POSTGRES = "одновременные запросы проверяются только на PostgreSQL"

SEND_AT_ONCE = """([url, body]) => Promise.all([1, 2, 3].map(() =>
  fetch(url, {method: 'POST', body: new URLSearchParams(body)}).then(r => new URL(r.url).pathname)))"""
FORM_BODY = "() => Object.fromEntries(new FormData(document.getElementById('doc-form')))"


def digits(text):
    return re.sub(r"\s", "", text)


@tag("browser")
class CopyBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.cable = Product.objects.create(name="Кабель", unit=self.unit, sale_price=999)
        self.lamp = Product.objects.create(name="Лампа", unit=self.unit, sale_price=888)
        self.source = self.make_invoice(comment="Сохранённый комментарий")
        self.source_url = reverse("invoice_edit", args=[self.source.pk])
        self.posts = []

    def make_invoice(self, **fields):
        invoice = Invoice.objects.create(organization=self.free_org, warehouse=self.wh, customer=self.party, **fields)
        invoice.lines.create(product=self.cable, quantity=2, price="150.50", vat_rate="none")
        invoice.lines.create(product=self.lamp, quantity=3, price="100.00", discount="33.333", vat_rate="none")
        return invoice

    # ----- действия

    def click(self, locator):
        with self.page.expect_navigation():
            locator.click()
        self.page.wait_for_load_state("load")

    def link(self, name):
        return self.page.get_by_role("link", name=name)     # не exact: в имя входит значок кнопки

    def open_card(self):
        self.open("invoice_edit", self.source.pk)

    def open_copy(self):
        """Форма копии из карточки исходного счёта."""
        self.open_card()
        self.click(self.link("Копировать"))
        self.assertEqual(self.path(), reverse("invoice_copy", args=[self.source.pk]))
        self.page.on("request", lambda r: self.posts.append(r) if r.method == "POST" and "/copy/" in r.url else None)

    def open_list(self, query):
        self.open("invoice_list")
        self.assertTrue(self.page.goto(self.live_server_url + reverse("invoice_list") + query).ok)
        self.page.wait_for_load_state("load")

    def save(self):
        self.click(self.save_button())

    def save_button(self):
        return self.page.locator('button[name=action][value="save"]')

    def close(self):
        self.click(self.link("Закрыть"))

    def resend(self, request):
        """Тот же запрос ещё раз, байт в байт, с теми же cookies — как повтор после сбоя сети."""
        answer = self.context.request.post(request.url, data=request.post_data,
                                           headers={"Content-Type": request.headers["content-type"]})
        self.assertEqual(answer.status, 200)
        return answer.url.split(self.live_server_url)[1].split("?")[0]

    # ----- проверки

    def path(self):
        return self.page.evaluate("location.pathname")

    def address(self):
        return self.page.evaluate("location.pathname + location.search")

    def list_address(self, query=None):
        """Список и его параметры без учёта порядка: открытый сейчас или список с этим query."""
        if query is None:
            path, query = self.page.evaluate("[location.pathname, location.search]")
        else:
            path = reverse("invoice_list")
        return path, parse_qs(query.lstrip("?"))

    def copies(self):
        return list(Invoice.objects.exclude(pk=self.source.pk).order_by("pk"))

    def rows_of(self, invoice):
        return [tuple(str(v) for v in row) for row in
                invoice.lines.order_by("pk").values_list("product__name", "quantity", "price", "discount")]

    ROWS = [("Кабель", "2.000", "150.50", "0.000"), ("Лампа", "3.000", "100.00", "33.333")]

    def source_state(self):
        return (Invoice.objects.filter(pk=self.source.pk).values().get(),
                list(self.source.lines.order_by("pk").values()))

    def modal(self):
        return self.page.locator("#unsavedModal.show")

    def leave(self, button):
        """Ответ на предупреждение о несохранённых изменениях."""
        self.page.wait_for_function("""() => {
          const el = document.getElementById('unsavedModal');
          const modal = el && bootstrap.Modal.getInstance(el);
          return modal && modal._isShown && !modal._isTransitioning;
        }""")
        return self.modal().locator("button", has_text=button)

    # ----- из карточки

    def test_close_without_saving_returns_to_source_and_writes_nothing(self):
        self.open_copy()
        self.assertEqual([self.state(self.row(i))["label"] for i in range(2)], ["Кабель", "Лампа"])
        self.assertEqual(digits(self.total()), "501,00")                    # 301,00 + 300 − 33,333 %
        self.assertIn(f"Копия: {self.source}", self.page.locator("#copy-note").inner_text())
        self.close()                                                        # без правок — без вопросов
        self.assertEqual(self.path(), self.source_url)
        self.assertEqual((self.copies(), SubmitToken.objects.count()), ([], 0))
        self.assertNoPageProblems()

    def test_edit_save_and_close_returns_to_source(self):
        before = self.source_state()
        self.open_copy()
        self.page.locator("[name=comment]").fill("Комментарий копии")
        self.row(0).locator(".line-qty").fill("4")
        self.row(0).locator(".line-price").fill("10")
        self.assertEqual(digits(self.total()), "240,00")
        self.save()
        copy, = self.copies()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[copy.pk]))
        self.assertEqual((copy.status, copy.comment, copy.total), ("draft", "Комментарий копии", Decimal("240.00")))
        self.assertNotIn(copy.number, ("", self.source.number))
        self.assertEqual(self.rows_of(copy), [("Кабель", "4.000", "10.00", "0.000"), self.ROWS[1]])
        # дальше — обычные действия; место возврата остаётся
        self.click(self.page.locator('button[formaction*="/post/"]'))
        self.page.locator("[name=comment]").fill("Ещё раз")
        self.save()
        copy.refresh_from_db()
        self.assertEqual((copy.status, copy.comment), ("issued", "Ещё раз"))
        self.close()
        self.assertEqual(self.path(), self.source_url)
        self.assertEqual(self.source_state(), before)
        self.assertNoPageProblems()

    def test_error_keeps_input_and_return(self):
        self.make_invoice(number="777")
        self.open_copy()
        self.page.locator("[name=number]").fill("777")
        self.page.locator("[name=comment]").fill("Набрал")
        self.row(1).locator(".line-del").click()
        self.number_preview_settled()
        self.save()
        self.assertIn("Номер 777 уже используется в счёте", self.page.locator("main").inner_text())   # нумерация по организациям, п. 13
        self.assertEqual(self.page.locator("[name=comment]").input_value(), "Набрал")
        # удалённая до ошибки строка не вернулась на экран: видны «Кабель» и пустая строка ввода
        self.assertEqual([self.row(i).locator(".line-product").input_value() for i in range(self.rows().count())],
                         [str(self.cable.pk), ""])
        self.assertEqual(len(self.copies()), 1)                             # только счёт с занятым номером
        self.page.locator("[name=number]").fill("778")
        self.number_preview_settled()
        self.save()
        copy = Invoice.objects.get(number="778")
        self.assertEqual((copy.comment, self.rows_of(copy)), ("Набрал", self.ROWS[:1]))
        self.close()
        self.assertEqual(self.path(), self.source_url)
        self.assertNoPageProblems()

    def test_order_from_copy_returns_to_copy(self):
        """Возврат из ордера и его защита работают и для копии."""
        Account.objects.create(organization=self.free_org, name="Касса", kind=Account.KIND_CASH, is_default=True)
        self.open_copy()
        self.save()
        copy, = self.copies()
        self.click(self.page.get_by_role("button", name="Приходный ордер"))
        payment = Payment.objects.get()
        self.assertEqual((payment.invoice, payment.amount, payment.status), (copy, Decimal("501.00"), "draft"))
        self.close()
        self.assertEqual(self.path(), reverse("invoice_edit", args=[copy.pk]))
        self.assertNoPageProblems()

    # ----- из списка

    def test_list_button_works_for_one_row_and_returns_to_same_list(self):
        for _ in range(21):
            self.make_invoice()
        query = "?q=%D0%9A%D0%BE%D0%BD%D1%82%D1%80&status=draft&per_page=20&page=2"
        self.open_list(query)
        menu = self.page.locator(".list-bulk-menu")
        copy = self.page.locator("button.list-bulk-single")
        checks = self.page.locator(".list-check")
        self.assertEqual(checks.count(), 2)                                 # вторая страница: последние два из 22
        self.assertTrue(menu.is_disabled())
        self.assertTrue(copy.is_disabled())
        checks.nth(0).check()
        self.assertFalse(menu.is_disabled() or copy.is_disabled())
        checks.nth(1).check()
        self.assertFalse(menu.is_disabled())                                # «Удалить» доступно и для нескольких
        self.assertTrue(copy.is_disabled())
        self.assertEqual(copy.get_attribute("title"), "Отметьте одну строку")
        checks.nth(0).uncheck()
        chosen = int(checks.nth(1).get_attribute("value"))
        self.assertFalse(copy.is_disabled())

        def copy_chosen():
            menu.click()
            self.click(copy)
            self.assertEqual(self.path(), reverse("invoice_copy", args=[chosen]))

        copy_chosen()
        self.close()
        self.assertEqual(self.list_address(), self.list_address(query))
        known = set(Invoice.objects.values_list("pk", flat=True))
        self.assertEqual(len(known), 22)                                    # закрыли — ничего не создано
        checks.nth(1).check()
        copy_chosen()
        self.save()
        created = Invoice.objects.exclude(pk__in=known).get()
        self.assertEqual((self.path(), self.rows_of(created)),
                         (reverse("invoice_edit", args=[created.pk]), self.ROWS))
        self.close()
        self.assertEqual(self.list_address(), self.list_address(query))
        self.assertNoPageProblems()

    # ----- несохранённые правки исходного счёта

    def assertAsksBeforeCopy(self):
        """«Копировать» не уводит молча: предупреждение объясняет, что копируются сохранённые данные."""
        self.link("Копировать").click()
        cancel = self.leave("Отмена")
        self.assertIn("несохранённые изменения в копию не попадут", self.modal().inner_text())
        self.assertEqual(self.path(), self.source_url)
        return cancel

    def test_unsaved_changes_are_not_lost_silently(self):
        self.open_card()
        comment = self.page.locator("[name=comment]")
        comment.fill("Не сохранено")
        self.assertAsksBeforeCopy().click()
        self.modal().wait_for(state="hidden")
        self.assertEqual(comment.input_value(), "Не сохранено")             # «Отмена» — остались, правки на месте
        self.assertAsksBeforeCopy()
        self.click(self.leave("Уйти без сохранения"))
        self.assertEqual(self.path(), reverse("invoice_copy", args=[self.source.pk]))
        self.assertEqual(comment.input_value(), "Сохранённый комментарий")  # копируются сохранённые данные
        self.source.refresh_from_db()
        self.assertEqual(self.source.comment, "Сохранённый комментарий")
        self.assertNoPageProblems()

    def test_save_in_warning_then_copy_takes_new_data(self):
        self.open_card()
        self.page.locator("[name=comment]").fill("Теперь сохранено")
        self.assertAsksBeforeCopy()
        self.click(self.leave(re.compile(r"^Сохранить$")))
        self.assertEqual(self.path(), self.source_url)
        self.click(self.link("Копировать"))
        self.assertEqual(self.page.locator("[name=comment]").input_value(), "Теперь сохранено")
        self.assertNoPageProblems()

    def test_deleted_row_counts_as_unsaved(self):
        self.open_card()
        self.row(0).locator(".line-del").click()
        self.assertAsksBeforeCopy()

    def test_choice_from_hints_without_typing_counts_as_unsaved(self):
        self.open_card()
        self.row(2).locator(".line-product-text").click()                   # пустая строка внизу
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Кабель").click()
        self.assertAsksBeforeCopy()

    def test_form_with_error_counts_as_unsaved(self):
        self.make_invoice(number="777")
        self.open_card()
        self.page.locator("[name=number]").fill("777")
        self.number_preview_settled()
        self.save()
        self.assertIn("Номер 777 уже используется в счёте", self.page.locator("main").inner_text())   # нумерация по организациям, п. 13
        self.assertAsksBeforeCopy()

    def test_changed_copy_form_asks_before_closing(self):
        self.open_copy()
        self.page.locator("[name=comment]").fill("Правка копии")
        self.link("Закрыть").click()
        self.click(self.leave("Уйти без сохранения"))
        self.assertEqual((self.path(), self.copies()), (self.source_url, []))

    # ----- недействующие справочники

    def test_archived_product_is_refused_until_replaced(self):
        Product.objects.filter(pk=self.lamp.pk).update(is_active=False)
        other = Product.objects.create(name="Розетка", unit=self.unit, sale_price=5)
        self.open_copy()
        self.assertIn("Строка 2: товар «Лампа» в архиве", self.page.locator("#copy-problems").inner_text())
        self.save()
        self.assertIn("товар «Лампа» в архиве", self.page.locator(".doc-lines").inner_text())
        self.assertIn("Счёт не сохранён", self.page.locator("#lines-error").inner_text())   # видно без прокрутки
        self.assertEqual([self.state(self.row(i))["label"] for i in range(2)], ["Кабель", "Лампа"])
        self.assertEqual(self.copies(), [])
        self.row(1).locator(".line-product-change").click()
        self.row(1).locator(".line-product-text").fill("Розетка")
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Розетка").click()
        self.save()
        copy, = self.copies()
        # замена товара: цена — новой позиции из каталога, количество и скидка строки — из исходного счёта
        self.assertEqual(self.rows_of(copy), [self.ROWS[0], ("Розетка", "3.000", "5.00", "33.333")])
        self.assertTrue(other.is_active)
        self.lamp.refresh_from_db()
        self.assertFalse(self.lamp.is_active)
        self.assertNoPageProblems()

    def test_archived_organization_and_customer_must_be_chosen(self):
        type(self.free_org).objects.filter(pk=self.free_org.pk).update(is_active=False)
        Counterparty.objects.filter(pk=self.party.pk).update(is_active=False)
        Counterparty.objects.create(name="Действующий", partner_type=Counterparty.TYPE_CUSTOMER)
        self.open_copy()
        notice = self.page.locator("#copy-problems").inner_text()
        self.assertIn("Организация «Без НДС» в архиве", notice)
        self.assertIn("Покупатель «Контрагент» в архиве", notice)
        self.assertEqual([self.page.locator(f"[name={n}]").input_value() for n in ("organization", "customer")], ["", ""])
        self.save_button().click()                                          # пустую организацию не пускает сам браузер
        self.page.wait_for_timeout(300)
        self.assertEqual((self.posts, self.copies()), ([], []))
        self.page.locator("[name=organization]").select_option(label="Плательщик НДС")
        self.save()
        self.assertIn("Обязательное поле", self.page.locator("#doc-form").inner_text())
        self.assertEqual(self.copies(), [])
        self.page.locator(".ac .ac-input").first.fill("Действ")
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Действующий").click()
        self.save()
        copy, = self.copies()
        self.assertEqual((copy.organization, copy.customer.name), (self.org, "Действующий"))
        self.assertEqual([row[:3] for row in self.rows_of(copy)], [row[:3] for row in self.ROWS])

    # ----- одна форма — один счёт

    def test_same_request_again_creates_one_copy(self):
        self.open_copy()
        self.save()
        copy, = self.copies()
        request, = self.posts
        Invoice.objects.filter(pk=copy.pk).update(comment="Исправлено после сохранения")
        for _ in range(2):
            self.assertEqual(self.resend(request), reverse("invoice_edit", args=[copy.pk]))
        self.assertEqual(self.copies(), [copy])
        copy.refresh_from_db()
        self.assertEqual((copy.comment, self.rows_of(copy)), ("Исправлено после сохранения", self.ROWS))

    def test_new_opening_creates_second_copy(self):
        for expected in (1, 2):
            self.open_copy()
            self.save()
            self.assertEqual(len(self.copies()), expected)
        self.assertEqual([self.rows_of(c) for c in self.copies()], [self.ROWS] * 2)

    def test_double_click_creates_one_copy(self):
        self.open_copy()
        with self.page.expect_navigation():
            self.save_button().dblclick()
        self.page.wait_for_load_state("networkidle")
        copy, = self.copies()
        self.assertEqual((self.path(), self.rows_of(copy)), (reverse("invoice_edit", args=[copy.pk]), self.ROWS))
        self.assertEqual(len(self.posts), 1)                                # второй клик не пустил скрипт страницы
        self.assertNoPageProblems()

    @skipUnless(POSTGRES, ONLY_POSTGRES)
    def test_double_click_without_page_script_creates_one_copy(self):
        """Скрипт защиты кнопок не загрузился — остаётся только серверная защита."""
        self.context.route("**/js/submit-once.js*", lambda route: route.abort())
        self.open_copy()
        with self.page.expect_navigation():
            self.save_button().dblclick()
        self.page.wait_for_url(re.compile(r"/sales/invoices/\d+/(\?|$)"))
        self.page.wait_for_load_state("networkidle")
        copy, = self.copies()
        self.assertEqual((self.path(), self.rows_of(copy)), (reverse("invoice_edit", args=[copy.pk]), self.ROWS))
        self.assertEqual(SubmitToken.objects.filter(token__startswith="invoice-copy:").count(), 1)

    @skipUnless(POSTGRES, ONLY_POSTGRES)
    def test_same_form_three_times_at_once_creates_one_copy(self):
        self.open_copy()
        body = self.page.evaluate(FORM_BODY)
        paths = self.page.evaluate(SEND_AT_ONCE, [self.address(), body])
        copy, = self.copies()
        self.assertEqual(paths, [reverse("invoice_edit", args=[copy.pk])] * 3)
        self.assertEqual(self.rows_of(copy), self.ROWS)
        self.assertEqual(len(self.posts), 3)
