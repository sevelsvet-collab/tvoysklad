"""Строки документа на странице: нулевая стоимость и ставки НДС (static/js/doc-lines.js).

Правила — apps/core/line_rules.py, серверная сторона — tests_line_rules. Здесь — что видит пользователь:
предупреждение, подсветка, сохранность введённого и ставок при смене организации.
"""
from decimal import Decimal

from django.urls import reverse

from apps.core.models import Organization
from apps.reports.accounting.testing import change

from .tests_browser_product_replacement import KINDS, MODELS, ReplacementWorld


class FreeRowsTests(ReplacementWorld):
    def summary(self):
        return self.page.locator("[data-free-summary]")

    def note(self, index=0):
        return self.row(index).locator(".line-free-note")

    def press(self, action):
        self.page.locator(f"button[name=action][value={action}]").click()

    def test_warning_follows_the_values(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "100"), (self.other, "2", "0"))
                self.open_doc(kind, doc)
                self.assertIn("строке 2", self.summary().inner_text())
                self.assertIn("Черновик сохранить можно", self.summary().inner_text())
                self.assertEqual((self.note(0).count(), self.note(1).inner_text()), (0, "Цена 0 ₽ — укажите цену"))
                self.assertIn("table-warning", self.row(1).get_attribute("class"))
                self.row(0).locator(".line-discount-input").fill("100")
                self.assertIn("строках 1, 2", self.summary().inner_text())
                self.assertIn("Скидка 100 %", self.note(0).inner_text())
                self.row(0).locator(".line-discount-input").fill("10")
                self.row(1).locator(".line-price").fill("0.01")
                self.assertFalse(self.summary().is_visible())
                self.row(1).locator(".line-qty").fill("0.1")
                self.assertIn("после округления", self.note(1).inner_text())
                self.row(1).locator(".line-del").click()
                self.assertFalse(self.summary().is_visible())
                self.assertNoPageProblems()

    def test_posting_is_stopped_on_the_page_and_nothing_is_lost(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "0"))
                self.open_doc(kind, doc)
                url = self.page.url
                self.page.locator("[name=comment]").fill("введённый комментарий")
                self.press("save_post")
                self.assertEqual(self.page.url, url)
                self.assertIn("alert-danger", self.summary().get_attribute("class"))
                self.assertEqual(self.page.locator("[name=comment]").input_value(), "введённый комментарий")
                doc.refresh_from_db()
                self.assertEqual((doc.status, doc.comment), ("draft", ""))
                self.save_ok()                                              # черновик сохраняется
                doc.refresh_from_db()
                self.assertEqual((doc.status, doc.comment), ("draft", "введённый комментарий"))
                self.assertTrue(self.summary().is_visible())
                # «Провести» отправляет сохранённый документ: отказывает сервер и называет строку
                self.page.locator("button[form=doc-action]", has_text="Провести").first.click() if kind == "shipment" \
                    else self.page.locator("button[form=doc-action][formaction*='/post/']").click()
                self.page.locator(".alert-danger", has_text="строка 1").first.wait_for()
                doc.refresh_from_db()
                self.assertEqual(doc.status, "draft")
                self.assertNoPageProblems()

    def test_old_posted_document_is_quiet_until_the_line_is_changed(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "0"))
                change(doc, status="issued" if kind == "invoice" else "posted")
                self.open_doc(kind, doc)
                self.assertFalse(self.summary().is_visible())
                self.assertEqual(self.note(0).count(), 0)
                self.row(0).locator(".line-qty").fill("2")
                self.assertIn("Документ уже проведён", self.summary().inner_text())
                self.press("save")
                self.assertIn("alert-danger", self.summary().get_attribute("class"))
                self.assertEqual(doc.lines.get().quantity, 1)
                self.assertNoPageProblems()

    def test_phone_width(self):
        doc = self.make("invoice", (self.old, "1", "0"))
        self.open_doc("invoice", doc)
        self.page.set_viewport_size({"width": 375, "height": 800})
        box = self.summary().bounding_box()
        self.assertGreater(box["width"], 200)
        self.assertLessEqual(box["x"] + box["width"], 376)


class EmptyDocumentTests(ReplacementWorld):
    """Без позиций счёт не выставляется, отгрузка не проводится: причина, подсветка, переход к таблице."""

    def summary(self):
        return self.page.locator("[data-free-summary]")

    def press(self, action):
        self.page.locator(f"button[name=action][value={action}]").click()

    def assertInView(self, selector):
        """Прокрутка плавная — ждём её конца."""
        self.page.wait_for_function("""selector => {
          const box = document.querySelector(selector).getBoundingClientRect();
          return box.top >= 0 && box.bottom <= window.innerHeight;
        }""", arg=selector)

    def test_new_document(self):
        for kind in KINDS:
            with self.subTest(kind):
                self.open(f"{kind}_create")
                self.assertFalse(self.summary().is_visible())                   # новый документ не ругает заранее
                self.page.locator("[name=comment]").fill("введённый комментарий")
                url = self.page.url
                self.press("save_post")
                self.assertEqual(self.page.url, url)
                self.assertIn("хотя бы одну позицию с указанной стоимостью", self.summary().inner_text())
                self.assertIn("alert-danger", self.summary().get_attribute("class"))
                self.assertInView("[data-free-summary]")
                self.assertEqual(self.page.evaluate("document.activeElement.classList.contains('ac-input') && "
                                                    "!!document.activeElement.closest('.doc-lines')"), True)
                self.assertEqual(self.page.locator("[name=comment]").input_value(), "введённый комментарий")
                self.assertFalse(MODELS[kind][0].objects.exists())
                self.assertNoPageProblems()

    def test_last_row_is_removed(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "100"))
                self.open_doc(kind, doc)
                self.assertFalse(self.summary().is_visible())
                self.row(0).locator(".line-del").click()
                self.assertIn("нет ни одной позиции", self.summary().inner_text())
                self.assertIn("Черновик сохранить можно", self.summary().inner_text())
                self.press("save_post")
                self.assertIn("alert-danger", self.summary().get_attribute("class"))
                self.assertEqual((doc.lines.count(), type(doc).objects.get(pk=doc.pk).status), (1, "draft"))
                self.save_ok()                                                  # черновиком — можно
                self.assertEqual(doc.lines.count(), 0)
                self.assertTrue(self.summary().is_visible())
                self.assertNoPageProblems()

    def test_server_refuses_and_opens_the_table(self):
        """Кнопка «Провести» отправляет сохранённый документ: отказывает сервер, открыта таблица позиций."""
        for kind, text in (("invoice", "Чтобы выставить счёт, добавьте хотя бы одну позицию"),
                           ("shipment", "Для проведения документа добавьте хотя бы одну позицию")):
            with self.subTest(kind):
                doc = self.make(kind)
                self.open_doc(kind, doc)
                self.page.locator("button[form=doc-action][formaction*='/post/']").click()
                self.page.locator(".alert-danger", has_text=text).first.wait_for()
                self.assertTrue(self.page.url.endswith("#doc-lines"), self.page.url)
                table = self.page.locator("#doc-lines")
                self.assertIn("border-danger", table.get_attribute("class"))
                self.assertGreaterEqual(table.bounding_box()["y"], -1)
                self.assertEqual(type(doc).objects.get(pk=doc.pk).status, "draft")
                self.assertNoPageProblems()

    def test_without_javascript(self):
        """Защита не зависит от JavaScript: форма возвращается с причиной и введённым."""
        context = self.browser.new_context(java_script_enabled=False)
        context.add_cookies(self.context.cookies())
        self.addCleanup(context.close)
        page = context.new_page()
        for kind in KINDS:
            page.goto(self.live_server_url + reverse(f"{kind}_create"))
            page.locator("[name=comment]").fill("введённый комментарий")
            page.evaluate("document.querySelector('[name=customer]').value = '%s'" % self.party.pk)
            page.locator("button[name=action][value=save_post]").click()
            page.locator("#lines-error").wait_for()
            self.assertIn("добавьте хотя бы одну позицию", page.locator("#lines-error").inner_text())
            self.assertEqual(page.locator("#doc-lines .alert-danger:visible").count(), 1)
            self.assertEqual(page.locator("[name=comment]").input_value(), "введённый комментарий")
            self.assertFalse(MODELS[kind][0].objects.exists())

    def test_unposting_of_an_old_document_is_confirmed(self):
        """Старый проведённый документ без позиций: до снятия сказано, что провести его снова не выйдет."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = change(self.make(kind), status="issued" if kind == "invoice" else "posted")
                self.open_doc(kind, doc)
                self.assertFalse(self.summary().is_visible())
                self.assertIn("только после исправления", self.page.locator("#unpost-warning").inner_text())
                self.page.locator("button[formaction*='/unpost/']").click()
                window = self.page.locator(".modal.show")
                window.wait_for()
                self.assertIn("нет ни одной позиции", window.inner_text())
                window.get_by_role("button", name="Отмена").click()
                window.wait_for(state="hidden")
                self.assertNotEqual(type(doc).objects.get(pk=doc.pk).status, "draft")
                self.page.locator("button[formaction*='/unpost/']").click()
                window.wait_for()
                with self.page.expect_navigation():
                    window.get_by_role("button", name="Снять с проведения").click()
                self.assertEqual(type(doc).objects.get(pk=doc.pk).status, "draft")
                self.assertNoPageProblems()

    def test_phone_width(self):
        for width in (390, 360):
            self.open("invoice_create")
            self.page.set_viewport_size({"width": width, "height": 800})
            self.press("save_post")
            box = self.summary().bounding_box()
            self.assertGreater(box["width"], 200)
            self.assertLessEqual(box["x"] + box["width"], width + 1)
            self.assertInView("[data-free-summary]")
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)


class RefusedRowsTests(ReplacementWorld):
    def test_bad_value_returns_with_the_row_marked_and_input_kept(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "100"), (self.other, "2", "40"))
                self.open_doc(kind, doc)
                self.page.locator("[name=comment]").fill("введено")
                self.row(1).locator(".line-qty").fill("0")
                self.save()
                self.assertIn("исправьте строку 2", self.page.locator("#lines-error").inner_text())
                self.assertIn("table-danger", self.row(1).get_attribute("class"))
                self.assertNotIn("table-danger", self.row(0).get_attribute("class"))
                self.assertIn("Количество должно быть больше нуля", self.page.locator("tr.line-errors").inner_text())
                self.assertEqual((self.row(1).locator(".line-qty").input_value(),
                                  self.page.locator("[name=comment]").input_value()), ("0", "введено"))
                self.row(1).locator(".line-qty").fill("3")
                self.save_ok()
                self.assertEqual([line[1] for line in self.lines(doc)], [Decimal("1"), Decimal("3")])
                self.assertNoPageProblems()


class VatOnPageTests(ReplacementWorld):
    def setUp(self):
        super().setUp()
        self.payer2 = Organization.objects.create(name="Второй плательщик", vat_payer=True, default_vat_rate="20")

    def vats(self):
        return [self.state(self.row(i))["vat"] for i in range(self.rows().count() - 1)]

    def choose(self, organization):
        self.page.locator("[name=organization]").select_option(str(organization.pk))

    def notice(self):
        return self.page.locator("[data-vat-notice]")

    def old_document(self, kind, organization):
        doc = self.make(kind, (self.old, "1", "100", {"vat_rate": "20"}), (self.new, "1", "50", {"vat_rate": "0"}),
                        (self.other, "1", "50", {"vat_rate": "none"}))
        return change(doc, organization=organization)

    def test_organization_without_vat_keeps_old_rates_when_the_page_is_saved(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.old_document(kind, self.free_org)
                self.open_doc(kind, doc)
                self.assertEqual(self.vats(), ["20", "0", "none"])
                self.assertFalse(self.notice().is_visible())
                self.page.locator("[name=comment]").fill("исправлен")
                self.save_ok()
                self.assertEqual([line.vat_rate for line in doc.lines.order_by("pk")], ["20", "0", "none"])
                self.assertNoPageProblems()

    def test_change_of_organization_does_not_rewrite_saved_lines(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.old_document(kind, self.org)
                self.open_doc(kind, doc)
                self.choose(self.free_org)
                self.assertEqual(self.vats(), ["20", "0", "none"])
                self.assertIn("строках 1, 2", self.notice().inner_text())
                self.choose(self.org)                                       # вернули — всё как было
                self.assertEqual(self.vats(), ["20", "0", "none"])
                self.assertFalse(self.notice().is_visible())
                self.choose(self.free_org)
                self.save()                                                 # отказ сервера, ничего не потеряно
                self.assertIn("исправьте строки 1, 2", self.page.locator("#lines-error").inner_text())
                self.assertEqual(self.vats(), ["20", "0", "none"])
                self.assertTrue(self.notice().is_visible())
                self.notice().locator("button").click()                     # явное действие пользователя
                self.assertEqual(self.vats(), ["none", "none", "none"])
                self.assertFalse(self.notice().is_visible())
                self.save_ok()
                self.assertEqual({line.vat_rate for line in doc.lines.all()}, {"none"})
                self.assertNoPageProblems()

    def test_from_no_vat_to_a_payer_is_shown_too(self):
        doc = self.make("invoice", (self.old, "1", "100", {"vat_rate": "none"}))
        change(doc, organization=self.free_org)
        self.open_doc("invoice", doc)
        self.choose(self.payer2)
        self.assertEqual(self.vats(), ["none"])
        self.assertIn("указано «Без НДС»", self.notice().inner_text())
        self.notice().locator("button").click()
        self.assertEqual(self.vats(), ["20"])

    def test_new_document_follows_the_organization(self):
        self.open("invoice_create")
        row = self.row()
        row.locator(".line-product-text").fill("Замена")
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Замена дороже").click()
        self.page.wait_for_function("document.querySelectorAll('.lines-body tr.line-row').length > 1")
        self.assertEqual(self.vats(), ["10"])
        self.choose(self.free_org)
        self.assertEqual(self.vats(), ["none"])
        self.choose(self.org)
        self.assertEqual(self.vats(), ["10"])
        self.assertFalse(self.notice().is_visible())

    def test_replaced_product_takes_its_own_rate_and_the_same_product_keeps_the_old_one(self):
        doc = self.old_document("invoice", self.org)
        self.open_doc("invoice", doc)
        self.replace_with(1, "Замена", "Замена дороже")             # тот же товар (в карточке — 10 %)
        self.wait_label(1, "Замена дороже")
        self.assertEqual(self.vats(), ["20", "0", "none"])
        self.replace_with(2, "Замена", "Замена дороже")             # другой товар
        self.wait_label(2, "Замена дороже")
        self.assertEqual(self.vats(), ["20", "0", "10"])
