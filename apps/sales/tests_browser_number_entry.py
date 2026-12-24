"""Номер счёта в карточке — в настоящем браузере (Chromium, Playwright; static/js/number-preview.js).

Предложенный номер, кнопка подбора, подсказки, «Использовать …», запоздавшие ответы, смена
организации и даты, несколько вкладок, отказ при сохранении с введёнными строками, подтверждение
администратора и ширина телефона. Порядок ответов задаёт сам тест: запрос подсказки удерживается
(hold) и отпускается в нужный момент — без пауз и случайности.
Пропуски — только без Playwright, Chromium или CDN (tag browser).
"""
import re
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import Group
from django.test import tag
from django.utils import timezone

from apps.catalog.models import Product
from apps.core import roles
from apps.core.models import DocumentNumber, NumberingChange, Organization, UsedNumber
from apps.documents.tests_browser_product_create import BrowserWorld

from .models import Invoice

NUMBER = 'input[name="number"]'
PREVIEW = re.compile(r"/sales/invoices/number-preview/")
BUTTON = "#number-suggest"


@tag("browser")
class NumberEntryBrowserTests(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.second = Organization.objects.create(name="Вторая")
        self.cable = Product.objects.create(name="Кабель", unit=self.unit, sale_price=100)
        self.year = timezone.localdate().year
        self.day = date(self.year, 1, 15)
        self.make(self.org, "00105")
        self.make(self.org, "00192")
        self.held = None                            # удержанные запросы подсказки; None — не удерживаются
        self.asked = []                             # параметры всех запросов подсказки
        self.context.route(PREVIEW, self._route)

    def make(self, org, number=""):
        invoice = Invoice.objects.create(organization=org, warehouse=self.wh, customer=self.party, number=number,
                                         date=self.day)
        invoice.lines.create(product=self.cable, quantity=1, price="100.00", vat_rate="none")
        return invoice

    # ----- управление ответами

    def _route(self, route):
        self.asked.append({key: value[0] for key, value in parse_qs(urlsplit(route.request.url).query).items()})
        if self.held is None:
            route.continue_()
        else:
            self.held.append(route)

    def hold(self):
        self.held = []

    def wait_held(self, count):
        for _ in range(200):
            if len(self.held) >= count:
                return
            self.page.wait_for_timeout(25)
        self.fail(f"запросов подсказки {len(self.held)}, ожидалось {count}")

    def release(self, index=None):
        """Отпустить удержанный запрос (все — и дальше не удерживать). Прерванный страницей — не ошибка."""
        routes = [self.held[index]] if index is not None else self.held
        for route in routes:
            try:
                route.continue_()
            except Exception as exc:
                if "handled" not in str(exc) and "closed" not in str(exc):
                    raise
        if index is None:
            self.held = None

    # ----- страница

    def value(self, selector=NUMBER, page=None):
        return (page or self.page).locator(selector).input_value()

    def suggested(self, page=None):
        return (page or self.page).locator('input[name="number_suggested"]').input_value()

    def hint(self, contains, page=None):
        page = page or self.page
        page.wait_for_function(
            "text => { const box = document.getElementById('number-preview');"
            " return box.dataset.state === 'idle' && !box.hidden && box.textContent.includes(text); }", arg=contains)
        return re.sub(r"\s+", " ", page.locator("#number-preview").inner_text()).strip()

    def number_becomes(self, number, page=None):
        (page or self.page).wait_for_function(
            "number => document.querySelector('input[name=\"number\"]').value === number"
            " && document.getElementById('number-preview').dataset.state === 'idle'", arg=number)

    def pick(self, field, text, page=None):
        page = page or self.page
        field.click()
        field.fill(text)
        page.locator(".ac-menu:not(.d-none) .ac-item", has_text=text).first.click()

    def fill_card(self, page=None):
        """Покупатель и две строки: товар, количество, цена, скидка, комментарий."""
        page = page or self.page
        page.locator('input[name="customer"]').evaluate("(el, id) => { el.value = id; }", str(self.party.pk))
        for index, (qty, price) in enumerate((("3", "120.50"), ("2", "80.00"))):
            row = page.locator(".lines-body tr.line-row:not(.d-none)").nth(index)
            self.pick(row.locator(".line-product-text"), "Кабель", page)
            row.locator(".line-qty").fill(qty)
            row.locator(".line-price").fill(price)
        page.locator('textarea[name="comment"]').fill("Срочно")

    def save(self, page=None, selector='button[name=action][value="save"]'):
        page = page or self.page
        page.locator("#number-preview[data-state=idle]").wait_for(state="attached")
        with page.expect_navigation():
            page.locator(selector).first.click()
        page.wait_for_load_state("load")

    def body(self, page=None):
        return re.sub(r"\s+", " ", (page or self.page).locator("body").inner_text())

    def counters(self):
        return (list(DocumentNumber.objects.order_by("pk").values_list("year", "last_number")),
                UsedNumber.objects.count(), Invoice.objects.count())

    # ----- номер и подсказки

    def test_new_card_suggests_and_saves_the_next_number(self):
        before = self.counters()
        self.open("invoice_create")
        self.assertEqual((self.value(), self.suggested()), ("00193", "00193"))
        self.assertTrue(self.page.locator("#number-preview").is_hidden())
        self.assertEqual((self.asked, self.counters()), ([], before))       # открытие ничего не запрашивает и не меняет
        self.fill_card()
        self.save()
        self.assertEqual(Invoice.objects.latest("pk").number, "00193")
        self.assertNoPageProblems()

    def test_hints_for_free_taken_and_used_numbers(self):
        self.make(self.org, "00104").delete()
        self.open("invoice_create")
        self.page.locator(NUMBER).fill("00106")
        self.assertIn("Номер 00106 свободен. Следующий автоматический номер останется 00193.", self.hint("свободен"))
        self.page.locator(NUMBER).fill("00500")
        self.assertIn("Следующий автоматический номер станет 00501", self.hint("станет"))
        self.page.locator(NUMBER).fill("00105")
        text = self.hint("уже используется")
        self.assertIn(f"Номер 00105 уже используется в счёте от 15.01.{self.year}. Следующий свободный номер — 00193.", text)
        self.assertIn("Использовать 00193", text)
        self.page.locator(NUMBER).fill("00104")
        self.assertIn("Этот номер ранее выдавался", self.hint("подтверждение администратора"))
        self.page.locator("#number-preview [data-number-use]").click()
        self.assertEqual((self.value(), self.suggested()), ("00193", "00193"))
        self.fill_card()
        self.save()
        self.assertEqual(Invoice.objects.latest("pk").number, "00193")
        self.assertNoPageProblems()

    def test_leaving_the_field_checks_at_once(self):
        self.open("invoice_create")
        self.page.locator(NUMBER).fill("00105")
        self.page.locator(NUMBER).press("Tab")
        self.hint("уже используется")
        self.assertEqual([ask["number"] for ask in self.asked], ["00105"])      # один запрос, а не два

    def test_smaller_number_is_saved_and_the_sequence_stays(self):
        self.open("invoice_create")
        self.page.locator(NUMBER).fill("00106")
        self.hint("останется 00193")
        self.fill_card()
        self.save()
        self.assertEqual(Invoice.objects.latest("pk").number, "00106")
        self.open("invoice_create")
        self.assertEqual(self.value(), "00193")

    def test_pick_button_with_mouse_and_keyboard(self):
        before = self.counters()
        self.open("invoice_create")
        button = self.page.locator(BUTTON)
        self.assertEqual(button.get_attribute("title"), "Подобрать следующий свободный номер")
        self.assertEqual(button.get_attribute("aria-label"), "Подобрать следующий свободный номер")
        for press in (button.click, lambda: button.press("Enter"), lambda: button.press("Space")):
            self.page.locator(NUMBER).fill("00106")
            self.hint("останется 00193")
            press()
            self.number_becomes("00193")
            self.assertEqual(self.suggested(), "00193")
        self.assertIn("/invoices/new/", self.page.url)                      # форма не отправлялась
        self.assertEqual(self.counters(), before)                           # номер не зарезервирован
        self.page.locator(NUMBER).focus()
        self.page.keyboard.press("Tab")                                     # кнопка — следующая после поля
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "number-suggest")
        self.assertNoPageProblems()

    def test_picking_in_a_saved_invoice_is_an_edit(self):
        invoice = self.make(self.org, "00050")
        self.open("invoice_edit", invoice.pk)
        self.assertEqual((self.value(), self.suggested()), ("00050", ""))
        self.page.locator(BUTTON).click()
        self.number_becomes("00193")
        self.save()
        invoice.refresh_from_db()
        self.assertEqual(invoice.number, "00193")

    # ----- организация и дата

    def test_suggested_number_follows_organization_and_year(self):
        self.make(self.second, "00007")
        self.open("invoice_create")
        self.page.locator('select[name="organization"]').select_option(label="Вторая")
        self.number_becomes("00008")
        self.page.locator('input[name="date"]').fill(f"{self.year + 1}-01-01")
        self.number_becomes("00001")
        self.page.locator('select[name="organization"]').select_option(label="Плательщик НДС")
        self.page.locator('input[name="date"]').fill(f"{self.year}-12-31")
        self.number_becomes("00193")
        self.assertEqual(self.suggested(), "00193")
        self.assertNoPageProblems()

    def test_typed_number_is_checked_again_but_not_replaced(self):
        self.make(self.second, "00106")
        self.open("invoice_create")
        self.page.locator(NUMBER).fill("00106")
        self.hint("свободен")
        self.page.locator('select[name="organization"]').select_option(label="Вторая")
        self.assertIn("Номер 00106 уже используется", self.hint("уже используется"))
        self.assertEqual(self.value(), "00106")
        self.page.locator('input[name="date"]').fill(f"{self.year - 1}-05-05")
        self.hint("Номер 00106 свободен")
        self.assertEqual((self.value(), self.suggested()), ("00106", ""))

    # ----- запоздавшие ответы

    def test_late_suggestion_does_not_overwrite_typing(self):
        self.make(self.second, "00007")
        self.open("invoice_create")
        self.hold()
        self.page.locator('select[name="organization"]').select_option(label="Вторая")
        self.wait_held(1)                                       # подбор номера для «Второй» в пути
        self.page.locator(NUMBER).fill("00300")
        self.release()
        self.hint("Номер 00300 свободен")
        self.page.wait_for_timeout(200)
        self.assertEqual((self.value(), self.suggested()), ("00300", ""))

    def test_late_answer_to_the_pick_button_does_not_overwrite_typing(self):
        self.open("invoice_create")
        self.hold()
        self.page.locator(BUTTON).click()
        self.wait_held(1)
        self.page.locator(NUMBER).press_sequentially("5")       # правка сразу после щелчка, до ответа
        typed = self.value()
        self.release()
        self.number_preview_settled()
        self.page.wait_for_timeout(200)
        self.assertEqual((self.value(), self.suggested()), (typed, ""))
        self.assertNotEqual(typed, "00193")

    def test_answers_out_of_order_show_the_last_number(self):
        """Ответ о прежнем номере доставлен после ответа о новом (прерывание запросов отключено)."""
        self.context.add_init_script("AbortController.prototype.abort = function () {};")
        self.open("invoice_create")
        self.hold()
        self.page.locator(NUMBER).fill("00105")                 # занят
        self.wait_held(1)
        self.page.locator(NUMBER).fill("00106")                 # свободен
        self.wait_held(2)
        self.release(1)
        self.hint("Номер 00106 свободен")
        with self.page.expect_response(PREVIEW):
            self.release(0)                                     # ответ «занят» пришёл последним
        self.page.wait_for_timeout(200)
        self.assertIn("Номер 00106 свободен", self.hint("00106"))
        self.assertEqual(self.value(), "00106")

    def test_failed_check_explains_and_saving_still_works(self):
        self.context.unroute(PREVIEW)
        self.context.route(PREVIEW, lambda route: route.abort())
        self.open("invoice_create")
        self.page.locator(NUMBER).fill("00106")
        self.hint("Не удалось проверить номер")
        self.fill_card()
        self.save()
        self.assertEqual(Invoice.objects.latest("pk").number, "00106")

    # ----- сохранение

    def test_refused_number_keeps_the_document(self):
        self.open("invoice_create")
        self.fill_card()
        self.page.locator(NUMBER).fill("00106")
        self.hint("свободен")
        self.make(self.org, "00106")                            # номер заняли после проверки
        self.save()
        self.assertEqual(self.value(), "00106")
        rows = self.rows()
        # числом: Firefox показывает набранное «120.50» как «120.5»
        self.assertEqual([tuple(Decimal(rows.nth(i).locator(name).input_value()) for name in (".line-qty", ".line-price"))
                          for i in range(2)], [(3, Decimal("120.50")), (2, 80)])
        self.assertEqual(self.total(), "521,50")
        self.assertEqual(self.value('textarea[name="comment"]'), "Срочно")
        for place in ("#heading-errors", "#form-errors"):
            self.assertIn("Номер 00106 уже используется в счёте", self.page.locator(place).inner_text())
        self.page.locator("#heading-errors [data-number-use]").click()
        self.assertEqual(self.value(), "00193")
        # отказ был о прежнем номере: рядом с новым он не остаётся, сводка о несохранённом счёте — остаётся
        self.assertEqual(self.page.locator("#number-conflict, [data-number-error]").count(), 0)
        self.assertIn("Счёт не сохранён", self.page.locator("#form-errors").inner_text())
        self.save()
        saved = Invoice.objects.latest("pk")
        self.assertEqual((saved.number, saved.comment, saved.lines.count()), ("00193", "Срочно", 2))
        self.assertNoPageProblems()

    def test_two_tabs_with_the_same_suggestion(self):
        self.open("invoice_create")
        first = self.page
        self.page = None
        self.open("invoice_create")
        second = self.page
        for page in (first, second):
            self.assertEqual(self.value(page=page), "00193")
            self.fill_card(page)
        self.save(first)
        self.save(second)
        self.assertIn("Предложенный номер 00193 к моменту сохранения не подошёл", self.body(second))
        self.assertEqual(sorted(Invoice.objects.filter(comment="Срочно").values_list("number", flat=True)),
                         ["00193", "00194"])
        first.close()

    def test_administrator_confirms_a_used_number(self):
        self.user.groups.add(Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0])
        self.make(self.org, "00104").delete()
        self.open("invoice_create")
        self.fill_card()
        self.page.locator(NUMBER).fill("00104")
        self.hint("подтверждение администратора")
        self.save()
        self.assertIn("Использовать номер 00104 повторно?", self.body())
        self.save(selector="#number-reuse-confirm")             # без причины
        self.assertIn("Укажите причину повторного использования номера", self.body())
        self.assertFalse(NumberingChange.objects.exists())
        self.page.locator("#number-reuse-reason").fill("Счёт удалён по ошибке")
        self.save(selector="#number-reuse-confirm")
        saved = Invoice.objects.latest("pk")
        self.assertEqual((saved.number, saved.lines.count()), ("00104", 2))
        self.assertEqual(NumberingChange.objects.get().reason, "Счёт удалён по ошибке")
        self.open("invoice_create")
        self.assertEqual(self.value(), "00193")
        self.assertNoPageProblems()

    def test_manager_sees_no_confirmation(self):
        self.make(self.org, "00104").delete()
        self.open("invoice_create")
        self.fill_card()
        self.page.locator(NUMBER).fill("00104")
        self.hint("подтверждение администратора")
        self.save()
        self.assertEqual(self.page.locator("#number-reuse").count(), 0)
        self.assertTrue(self.page.locator("#number-conflict").is_visible())

    # ----- ширина телефона

    def test_phone_widths(self):
        self.open("invoice_create")
        for width in (360, 390, 430):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 800})
                self.page.locator(NUMBER).fill("00105")
                self.hint("уже используется")
                boxes = {name: self.page.locator(selector).first.bounding_box() for name, selector in (
                    ("поле", NUMBER), ("кнопка", BUTTON), ("подсказка", "#number-preview"),
                    ("использовать", "#number-preview [data-number-use]"))}
                for name, box in boxes.items():
                    self.assertGreaterEqual(box["x"], 0, name)
                    self.assertLessEqual(box["x"] + box["width"], width, name)
                self.assertLess(abs(boxes["поле"]["y"] - boxes["кнопка"]["y"]), 2)      # в одной строке
                self.assertGreaterEqual(boxes["поле"]["width"], 90)                     # номер виден целиком
                self.page.locator(NUMBER).fill("")
                self.number_preview_settled()
