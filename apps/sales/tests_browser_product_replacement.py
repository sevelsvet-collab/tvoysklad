"""Замена товара в строке счёта покупателю и отгрузки — кнопка «⇄» у товара.

Документ создаётся сохранённым и открывается заново, как у пользователя: цена строки
пришла с сервера. Прежний код считал такую цену введённой вручную и при замене товара
оставлял её — менялось только название. Теперь при замене цена берётся у нового
товара (цена продажи из карточки), количество остаётся, суммы пересчитываются.

Цена 0 в карточке товара не отличается от «цена не задана» (поле не пустое, по
умолчанию 0): строка остаётся без цены, пользователь вводит её сам, в том числе 0.

Закупочные документы этим правилом не затронуты — проверка в конце.
"""
import re
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import unquote

from apps.catalog.models import Product, Unit
from apps.documents.tests_browser_product_create import BrowserWorld
from apps.purchases.models import Receipt, ReceiptLine

from .models import Invoice, InvoiceLine, Shipment, ShipmentLine

KINDS = ("invoice", "shipment")
MODELS = {"invoice": (Invoice, InvoiceLine), "shipment": (Shipment, ShipmentLine)}


class ReplacementWorld(BrowserWorld):
    def setUp(self):
        super().setUp()
        self.kg = Unit.objects.create(name="кг", okei_code="166")
        self.old = Product.objects.create(name="Старый товар", unit=self.unit, sale_price=100,
                                          purchase_price=60, vat_rate="20")
        self.new = Product.objects.create(name="Замена дороже", unit=self.kg, sale_price=250,
                                          purchase_price=150, vat_rate="10")
        self.other = Product.objects.create(name="Соседняя позиция", unit=self.unit, sale_price=40)

    # ----- подготовка

    def make(self, kind, *lines, comment=""):
        """Сохранённый черновик; строка — (товар, количество, цена[, поля])."""
        model, line_model = MODELS[kind]
        doc = model.objects.create(organization=self.org, warehouse=self.wh, customer=self.party, comment=comment)
        for product, qty, price, *extra in lines:
            line_model.objects.create(**{kind: doc}, product=product, quantity=Decimal(qty),
                                      price=Decimal(price), **(extra[0] if extra else {}))
        return doc

    def open_doc(self, kind, doc):
        self.open(f"{kind}_edit", doc.pk)

    # ----- действия в строке

    def start_replace(self, index=0):
        row = self.row(index)
        row.locator(".line-product-change").click()
        return row

    def replace_with(self, index, query, label):
        """«⇄», поиск, выбор существующего товара из подсказок."""
        row = self.start_replace(index)
        row.locator(".line-product-text").fill(query)
        self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text=label).click()
        return row

    def replace_by_creating(self, index, name, **values):
        """«⇄», «Создать новый товар», карточка в окне, «Сохранить» — товар выбран в строке."""
        row = self.start_replace(index)
        frame = self.ask_create(row, name)
        self.fill_and_save(frame, **values)
        self.wait_closed()
        self.wait_label(index, name)
        return row

    def wait_label(self, index, text):
        self.page.wait_for_function("""([i, t]) => {
          const row = document.querySelectorAll('.lines-body tr.line-row:not(.d-none)')[i];
          const link = row && row.querySelector('.line-product-link');
          return link && link.offsetParent !== null && link.textContent.trim() === t;
        }""", arg=[index, text])

    def save(self):
        self.page.locator("button[name=action][value=save]").click()
        self.page.wait_for_load_state("load")

    def save_ok(self):
        self.save()
        self.page.locator(".alert-success").wait_for()

    def reopen(self):
        self.page.reload()
        self.page.wait_for_load_state("load")

    def lines(self, doc):
        return [(line.product_id, line.quantity, line.price) for line in doc.lines.order_by("pk")]

    def hint(self, row):
        return row.locator(".line-price-hint")


class ReplaceExistingProductTests(ReplacementWorld):
    def test_new_price_quantity_and_totals(self):
        """Цена прежнего товара (в документе — 95,50, не из карточки) не переносится."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                row = self.replace_with(0, "Замена", "Замена дороже")
                state = self.state(row)
                self.assertEqual((state["id"], state["label"]), (str(self.new.pk), "Замена дороже"))
                self.assertEqual((Decimal(state["qty"]), state["price"]), (Decimal("3"), "250.00"))
                self.assertEqual(state["sum"], "750,00")
                self.assertEqual(self.total(), "750,00")
                self.assertEqual(row.locator(".line-unit").inner_text(), "кг")
                self.assertEqual(state["vat"], "10")
                self.assertEqual(self.hint(row).count(), 0)

                self.save_ok()
                self.reopen()
                state = self.state(self.row())
                self.assertEqual((state["id"], Decimal(state["qty"]), state["price"]),
                                 (str(self.new.pk), Decimal("3"), "250.00"))
                self.assertEqual(self.total(), "750,00")
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("250"))])
                self.assertNoPageProblems()

    def test_manual_price_typed_before_replacement_is_not_kept(self):
        """Цена, введённая вручную для прежнего товара, тоже не переносится."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "2", "100"))
                self.open_doc(kind, doc)
                self.row().locator(".line-price").fill("123.45")
                row = self.replace_with(0, "Замена", "Замена дороже")
                self.assertEqual(self.state(row)["price"], "250.00")
                self.assertEqual(self.total(), "500,00")

    def test_price_can_be_changed_after_replacement(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "2", "95.50"))
                self.open_doc(kind, doc)
                row = self.replace_with(0, "Замена", "Замена дороже")
                row.locator(".line-price").fill("199.99")
                self.assertEqual(self.state(row)["sum"], "399,98")
                self.assertEqual(self.total(), "399,98")
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("2"), Decimal("199.99"))])

    def test_only_the_chosen_row_changes(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"), (self.other, "1", "40"))
                self.open_doc(kind, doc)
                untouched = self.state(self.row(1))
                self.replace_with(0, "Замена", "Замена дороже")
                self.assertEqual(self.state(self.row(1)), untouched)
                self.assertEqual(self.total(), "790,00")
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("250")),
                                                   (self.other.pk, Decimal("1"), Decimal("40"))])

    def test_discount_is_kept_and_applied_to_new_price(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "2", "95.50", {"discount": Decimal("10")}))
                self.open_doc(kind, doc)
                row = self.replace_with(0, "Замена", "Замена дороже")
                state = self.state(row)
                self.assertEqual((Decimal(state["discount"]), state["sum"]), (Decimal("10"), "450,00"))

    def test_serial_numbers_of_previous_product_are_dropped(self):
        """Номера прежнего товара к новому не относятся (правило serials.js, не менялось)."""
        self.old.track_serials = True
        self.old.save()
        doc = self.make("invoice", (self.old, "1", "95.50", {"serial_numbers": "SN-1"}))
        self.open_doc("invoice", doc)
        row = self.replace_with(0, "Замена", "Замена дороже")
        self.assertEqual(row.locator(".line-serials").input_value(), "")
        self.assertEqual(self.state(row)["price"], "250.00")


class ReplaceByCreatingTests(ReplacementWorld):
    def test_created_product_brings_its_price(self):
        """Подтверждённый дефект: имя менялось, цена оставалась от прежнего товара."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                row = self.replace_by_creating(0, f"Создан для {kind}", sale_price="321.40")
                state = self.state(row)
                created = Product.objects.get(name=f"Создан для {kind}")
                self.assertEqual((state["id"], Decimal(state["qty"]), state["price"]),
                                 (str(created.pk), Decimal("3"), "321.40"))
                self.assertEqual(state["sum"], "964,20")
                self.assertEqual(self.total(), "964,20")

                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "321.40")
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("321.40"))])
                self.assertNoPageProblems()

    def test_window_does_not_offer_price_of_replaced_product(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "1", "95.50"))
                self.open_doc(kind, doc)
                frame = self.ask_create(self.start_replace(0), "Без чужой цены")
                frame.locator("[name=name]").wait_for()
                self.assertEqual(Decimal(frame.locator("[name=sale_price]").input_value()), Decimal("0"))

    def test_closing_window_leaves_row_as_it_was(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                before = self.state(self.row())
                frame = self.ask_create(self.start_replace(0), "Передумал")
                frame.locator("[name=name]").wait_for()
                self.page.locator("#entityModal .btn-close").click()
                self.wait_closed()
                self.wait_label(0, "Старый товар")
                self.assertEqual(self.state(self.row()), before)
                self.assertFalse(Product.objects.filter(name="Передумал").exists())
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])


class CancelAndHistoryTests(ReplacementWorld):
    def test_leaving_search_without_choice_changes_nothing(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                before = self.state(self.row())
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Замена дороже").wait_for()
                row.locator(".line-product-text").press("Escape")
                self.page.locator("[name=comment]").click()
                self.wait_label(0, "Старый товар")
                self.assertEqual(self.state(self.row()), before)

    def test_choosing_the_same_product_again_is_not_a_replacement(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                before = self.state(self.row())
                self.replace_with(0, "Старый", "Старый товар")
                self.assertEqual(self.state(self.row()), before)
                self.assertEqual(self.hint(self.row()).count(), 0)

    def test_editing_other_fields_keeps_historical_price(self):
        """Цена в справочнике изменилась — сохранённый документ её не подхватывает."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.old.sale_price = Decimal("130")
                self.old.save()
                self.open_doc(kind, doc)
                self.assertEqual(self.state(self.row())["price"], "95.50")
                self.page.locator("[name=comment]").fill("Только комментарий")
                self.row().locator(".line-qty").fill("4")
                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "95.50")
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("4"), Decimal("95.50"))])
                self.old.sale_price = Decimal("100")
                self.old.save()


class MissingPriceTests(ReplacementWorld):
    def setUp(self):
        super().setUp()
        self.unpriced = Product.objects.create(name="Без цены продажи", unit=self.unit,
                                               sale_price=0, purchase_price=70)

    def test_price_must_be_entered_and_zero_is_allowed(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                row = self.replace_with(0, "Без цены", "Без цены продажи")
                self.assertEqual(self.state(row)["price"], "")
                self.assertIn("цен", self.hint(row).inner_text())
                self.assertEqual(self.total(), "0,00")

                self.save()     # без цены не сохраняется
                self.page.locator(".lines-body td.text-danger", has_text="Цена: Обязательное поле").wait_for()
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])

                row = self.row()
                self.assertEqual((self.state(row)["id"], self.state(row)["price"]), (str(self.unpriced.pk), ""))
                self.assertTrue(self.hint(row).is_visible())    # подсказка и после ответа сервера
                row.locator(".line-price").fill("0")      # явный ноль
                self.assertEqual(self.hint(row).count(), 0)
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.unpriced.pk, Decimal("3"), Decimal("0"))])

    def test_created_product_without_price(self):
        doc = self.make("shipment", (self.old, "2", "95.50"))
        self.open_doc("shipment", doc)
        row = self.replace_by_creating(0, "Создан без цены", sale_price="0")
        self.assertEqual(self.state(row)["price"], "")
        self.assertTrue(self.hint(row).is_visible())
        row.locator(".line-price").fill("10")
        self.assertEqual(self.state(row)["sum"], "20,00")
        self.save_ok()
        created = Product.objects.get(name="Создан без цены")
        self.assertEqual(self.lines(doc), [(created.pk, Decimal("2"), Decimal("10"))])


class HeldAnswerWorld(ReplacementWorld):
    """Созданный в окне товар подставляется по ответу сервера (поиск по id), выбор по Enter
    до ответа поиска — по этому ответу. Ответ держит сам тест: маршрут Playwright не
    пропускает запрос, пока его не отпустят, поэтому порядок событий не зависит от скорости
    машины. Отметка «ответ обработан» (или «запрос сорвался») ставится отдельной задачей
    после json() или сбоя запроса — когда код страницы уже отработал."""

    def setUp(self):
        super().setUp()
        self.held, self.hold_rule = [], None
        self.context.route(re.compile(r"/api/products/search/"), self._route)
        self.context.add_init_script("""(() => {
          const original = window.fetch;
          const later = (fn) => { const ch = new MessageChannel(); ch.port1.onmessage = fn; ch.port2.postMessage(0); };
          window.__processed = { lookup: 0, search: 0, failed: 0 };
          window.fetch = async (url, options) => {
            let response;
            try {
              response = await original(url, options);
            } catch (e) {
              if (/api\\/products\\/search/.test(url)) later(() => { window.__processed.failed += 1; });
              throw e;
            }
            const kind = /api\\/products\\/search/.test(url) ? (/[?&]id=/.test(url) ? 'lookup' : 'search') : null;
            if (kind) {
              const json = response.json.bind(response);
              response.json = async () => {
                const data = await json();
                later(() => { window.__processed[kind] += 1; });
                return data;
              };
            }
            return response;
          };
        })();""")

    def _route(self, route):
        rule = self.hold_rule
        if rule and rule["left"] > 0 and rule["pattern"].search(unquote(route.request.url)):
            rule["left"] -= 1
            self.held.append(route)
            return
        route.continue_()

    def hold(self, pattern, count=1):
        """Задержать следующие count запросов поиска товаров, адрес которых подходит под pattern."""
        self.held, self.hold_rule = [], {"pattern": re.compile(pattern), "left": count}
        self.page.evaluate("window.__processed = { lookup: 0, search: 0, failed: 0 }")

    def hold_lookups(self, count=1):
        self.hold(r"[?&]id=", count)

    def wait_until(self, check, what):
        for _ in range(400):
            if check():
                return
            self.page.wait_for_timeout(25)
        self.fail(f"не дождались: {what}")

    def wait_held(self, count):
        self.wait_until(lambda: len(self.held) >= count, f"задержанных запросов {count}")

    def wait_processed(self, kind, count):
        self.wait_until(lambda: self.page.evaluate(f"window.__processed.{kind}") >= count,
                        f"обработанных ответов {kind} {count}")

    def create_pending(self, name, price, index=0, current="Старый товар"):
        """«⇄» → окно → «Сохранить»: товар создан, ответ сервера с ним ещё не пришёл."""
        frame = self.ask_create(self.start_replace(index), name)
        self.fill_and_save(frame, sale_price=price)
        self.wait_closed()
        self.wait_label(index, current)         # в строке пока прежний товар


class LateAnswerTests(HeldAnswerWorld):
    """Запоздавшие ответы. Правило: ручная цена, введённая после того, как пользователь ушёл
    из поиска товара (открыл окно создания или перешёл в другое поле, пока товар ещё не
    подставлен), подстановкой не затирается. Опоздавший ответ после более нового выбора
    строку не меняет."""

    def test_price_typed_while_created_product_is_on_its_way_is_kept(self):
        """Воспроизведение: до исправления ответ затирал введённую цену ценой нового товара."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Поздний {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                row = self.row()
                row.locator(".line-price").fill("77")
                self.held[0].continue_()
                self.wait_label(0, name)
                created = Product.objects.get(name=name)
                state = self.state(row)
                self.assertEqual((state["id"], state["price"]), (str(created.pk), "77"))
                self.assertEqual((state["sum"], self.total()), ("231,00", "231,00"))
                self.assertEqual(self.hint(row).count(), 0)
                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "77.00")
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("77"))])
                self.assertNoPageProblems()

    def test_late_created_product_brings_its_price_and_stays_editable(self):
        """Ничего не вводили — цена нового товара; потом её можно поправить, сохранить, открыть."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Без ввода {kind}"
                self.create_pending(name, "321.40")
                self.wait_held(1)
                self.held[0].continue_()
                self.wait_label(0, name)
                row = self.row()
                self.assertEqual((self.state(row)["price"], self.total()), ("321.40", "964,20"))
                row.locator(".line-price").fill("123.45")
                self.assertEqual((self.state(row)["sum"], self.total()), ("370,35", "370,35"))
                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "123.45")
                created = Product.objects.get(name=name)
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("123.45"))])

    def test_late_answer_does_not_override_newer_choice_and_price(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                self.create_pending(f"Опоздавший {kind}", "500")
                self.wait_held(1)
                row = self.replace_with(0, "Замена", "Замена дороже")
                self.assertEqual(self.state(row)["price"], "250.00")
                row.locator(".line-price").fill("77")
                self.held[0].continue_()
                self.wait_processed("lookup", 1)
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(self.new.pk), "Замена дороже", "77"))
                self.assertEqual(row.locator(".ac-error").count(), 0)
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("77"))])

    def test_answer_for_earlier_created_product_does_not_override_later_one(self):
        """Создали два товара подряд, ответ по первому пришёл раньше — в строке второй."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups(2)
                self.create_pending(f"Первый {kind}", "500")
                self.wait_held(1)
                self.create_pending(f"Второй {kind}", "300")
                self.wait_held(2)
                self.held[0].continue_()
                self.wait_processed("lookup", 1)
                self.held[1].continue_()
                self.wait_processed("lookup", 2)
                second = Product.objects.get(name=f"Второй {kind}")
                state = self.state(self.row())
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(second.pk), f"Второй {kind}", "300.00"))
                self.save_ok()
                self.assertEqual(self.lines(doc), [(second.pk, Decimal("3"), Decimal("300"))])

    def test_cancel_and_failed_answer_leave_row_and_price_usable(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                before = self.state(self.row())
                # отмена: окно закрыто без сохранения
                frame = self.ask_create(self.start_replace(0), "Передумал")
                frame.locator("[name=name]").wait_for()
                self.page.locator("#entityModal .btn-close").click()
                self.wait_closed()
                self.wait_label(0, "Старый товар")
                row = self.row()
                self.assertEqual(self.state(row), before)
                self.assertTrue(row.locator(".line-price").is_editable())
                row.locator(".line-price").fill("88")
                self.assertEqual(self.state(row)["sum"], "264,00")
                # сбой ответа: товар создан, подставить не вышло
                self.hold_lookups()
                name = f"Не подставлен {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                self.held[0].abort()
                row.locator(".ac-error", has_text=name).wait_for()
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]), (str(self.old.pk), "Старый товар", "88"))
                self.assertTrue(row.locator(".line-price").is_editable())
                row.locator(".line-price").fill("66")
                self.assertEqual((self.state(row)["sum"], self.total()), ("198,00", "198,00"))
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("66"))])

    def test_price_typed_after_leaving_search_with_pending_enter_is_kept(self):
        """Enter до ответа поиска, затем сразу в поле цены. Таймеры страницы стоят (часы
        Playwright): подсказки не закроются сами, ответ придёт, когда его отпустят."""
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                page_now = self.page.evaluate("Date.now()")             # время часов страницы, мс
                self.context.clock.pause_at(datetime.fromtimestamp(page_now / 1000) + timedelta(seconds=1))
                self.hold(r"[?&]q=Замена")
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.context.clock.run_for(300)             # отложенный поиск ушёл и задержан
                self.wait_held(1)
                row.locator(".line-product-text").press("Enter")
                row.locator(".line-price").fill("77")
                self.held[0].continue_()
                self.wait_processed("search", 1)
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(self.new.pk), "Замена дороже", "77"))
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("77"))])


WAIT_TEXT = "Дождитесь завершения выбора товара"
DONE_TEXT = "Документ ещё не сохранён"
WAIT_LIMIT_MS = 30000           # срок ожидания подстановки (static/js/doc-lines.js)
CHECK_CATALOG = "Перед повторным созданием проверьте каталог — найдите товар поиском по названию."


class SaveAttemptWorld(HeldAnswerWorld):
    """Попытки сохранить документ, пока выбор товара ждёт ответа, и отметки ожиданий."""

    def setUp(self):
        super().setUp()
        # Каждое нажатие кнопки сохранения и каждая отправка формы документа — и отменены
        # ли они. Отметка ставится отдельной задачей, когда все обработчики отработали
        # (неотменённая форма к этому времени уже уходит). Enter в поле формы — тоже клик:
        # браузер нажимает кнопку сохранения сам. Начала ожиданий — по часам страницы
        # (те же часы, что у таймеров), их итоги — по порядку.
        self.context.add_init_script("""(() => {
          window.__attempts = [];
          window.__waits = [];
          window.__settled = [];
          const record = (e) => {
            const ch = new MessageChannel();
            ch.port1.onmessage = () => window.__attempts.push([e.type, e.defaultPrevented]);
            ch.port2.postMessage(0);
          };
          window.addEventListener('click', (e) => {
            const button = e.target.closest && e.target.closest('button[type=submit], input[type=submit]');
            if (button && button.form && button.form.id === 'doc-form') record(e);
          }, true);
          window.addEventListener('submit', (e) => {
            if (e.target && e.target.id === 'doc-form') record(e);
          }, true);
          document.addEventListener('ac:waiting', () => window.__waits.push(Date.now()), true);
          document.addEventListener('ac:settled', (e) => window.__settled.push(e.detail.outcome), true);
        })();""")

    def open(self, url_name, *args):
        super().open(url_name, *args)
        # Отправки формы документа (переходы главной страницы методом POST): после отмены
        # ожидания или опоздавшего ответа документ сам не сохраняется
        self.doc_posts = []
        self.page.on("request", lambda r: self.doc_posts.append(r.url) if (
            r.method == "POST" and r.is_navigation_request() and r.frame.parent_frame is None) else None)

    def pause_clock(self):
        """Таймеры страницы стоят: поиск не закроется сам, отложенный запрос ждёт run_for."""
        page_now = self.page.evaluate("Date.now()")             # время часов страницы, мс
        self.context.clock.pause_at(datetime.fromtimestamp(page_now / 1000) + timedelta(seconds=1))

    def pause_and_time_left(self, wait=-1):
        """Остановить часы страницы; сколько мс осталось до срока ожидания номер wait
        (по порядку начала, -1 — последнее)."""
        self.pause_clock()
        started = self.page.evaluate(f"window.__waits.at({wait})")
        return started + WAIT_LIMIT_MS - self.page.evaluate("Date.now()")

    def settled(self):
        return self.page.evaluate("window.__settled")

    def waiting_op(self, index=0):
        """Номер ожидания в строке (0 — не ждёт)."""
        return self.page.evaluate("""(i) => document.querySelectorAll(
          '.lines-body tr.line-row:not(.d-none)')[i].querySelector('.ac')._ac.waiting""", index)

    def error_text(self, row):
        error = row.locator(".ac-error")
        return error.inner_text() if error.count() else ""

    def wait_message(self):
        return self.page.locator(".alert", has_text=WAIT_TEXT)

    def button(self, action="save"):
        return self.page.locator(f"#doc-form button[name=action][value={action}]")

    def open_unsaved_window(self):
        """«Закрыть» при несохранённых изменениях — окно с выбором (static/js/dirty-form.js)."""
        self.page.locator("#doc-form a.btn", has_text="Закрыть").click()
        self.page.wait_for_function("""() => {
          const el = document.getElementById('unsavedModal');
          const modal = el && bootstrap.Modal.getInstance(el);
          return modal && modal._isShown && !modal._isTransitioning;
        }""")

    def assert_save_stopped(self, doc, action):
        """Сохранение остановлено: нажатие или отправка отменены, на сервер ничего не ушло,
        документ в базе прежний."""
        from playwright.sync_api import Error as PlaywrightError
        before = self.lines(doc)
        sent, result = [], []

        def on_request(request):
            if request.method == "POST" and request.resource_type == "document":
                sent.append(request)

        start = self.page.evaluate("window.__attempts.length")

        def outcome():
            if sent:
                return "отправлено"
            try:
                marks = self.page.evaluate("window.__attempts")[start:]
            except PlaywrightError:     # страница уже уходит — форма отправлена
                return "отправлено"
            if any(prevented for _, prevented in marks):
                return "остановлено"
            if any(kind == "submit" for kind, _ in marks):
                return "отправлено"
            return None                 # нажатие прошло, отправка ещё впереди

        self.page.on("request", on_request)
        try:
            action()
            self.wait_until(lambda: result.append(outcome()) or result[-1], "нажатия или отправки формы")
            if result[-1] == "отправлено":
                self.wait_until(lambda: bool(sent), "запроса формы")
        finally:
            self.page.remove_listener("request", on_request)
        if sent:
            sent[0].response()          # запись закончена: база покажет, что ушло
        doc.refresh_from_db()
        self.assertEqual(self.lines(doc), before, "документ записан, пока товар ждал подстановки")
        self.assertFalse(doc.is_posted)
        self.assertEqual((result[-1], len(sent)), ("остановлено", 0))
        self.assertTrue(self.wait_message().is_visible())


class PendingSaveTests(SaveAttemptWorld):
    """Сохранение, пока подтверждённый выбор товара ждёт подстановки в строку.

    Подтверждённый выбор — «Сохранить» в окне создания товара (товар создан, строка ждёт
    ответа сервера) или Enter в поиске до ответа на запрос. До ответа в строке прежний товар:
    сохранение в этот момент записало бы прежний товар с ценой, введённой для нового.
    Сохранение останавливается — «Сохранить», «Сохранить и провести», Enter в поле формы,
    «Сохранить» в окне несохранённых изменений; после ответа пользователь сохраняет сам.
    При сбое или отмене строка возвращается к товару и цене, которые были до выбора."""

    def test_save_is_stopped_while_created_product_is_on_its_way(self):
        """Воспроизведение: до исправления уходили прежний товар и цена, введённая для нового."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Ждёт подстановки {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                row = self.row()
                row.locator(".line-price").fill("77")

                self.assert_save_stopped(doc, lambda: self.button("save").click())
                self.assert_save_stopped(doc, lambda: self.button("save_post").click())
                self.assert_save_stopped(doc, lambda: row.locator(".line-price").press("Enter"))
                self.open_unsaved_window()
                self.assert_save_stopped(doc, lambda: self.page.locator("#um-save").click())
                self.page.locator("#unsavedModal").wait_for(state="hidden")
                # защита от ухода со страницы осталась, кнопки не заблокированы
                self.open_unsaved_window()
                self.page.locator("#unsavedModal .modal-footer [data-bs-dismiss=modal]").click()
                self.page.locator("#unsavedModal").wait_for(state="hidden")
                self.assertTrue(self.button("save").is_enabled())
                self.assertTrue(self.button("save_post").is_enabled())
                self.assertEqual((self.state(row)["id"], self.state(row)["price"]), (str(self.old.pk), "77"))

                self.held[0].continue_()
                self.wait_label(0, name)
                created = Product.objects.get(name=name)
                state = self.state(row)
                self.assertEqual((state["id"], state["price"], self.total()), (str(created.pk), "77", "231,00"))
                self.assertEqual(self.wait_message().count(), 0)
                self.assertTrue(self.page.locator(".alert", has_text=DONE_TEXT).is_visible())
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])  # сам не сохранился

                self.save_ok()
                self.reopen()
                state = self.state(self.row())
                self.assertEqual((state["id"], state["price"]), (str(created.pk), "77.00"))
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("77"))])
                self.assertNoPageProblems()

    def test_failed_answer_restores_row_and_unblocks_saving(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Сорвался {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                row = self.row()
                row.locator(".line-price").fill("77")
                self.assert_save_stopped(doc, lambda: self.button().click())

                self.held[0].abort()
                row.locator(".ac-error", has_text=name).wait_for()
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(self.old.pk), "Старый товар", "95.50"))
                self.assertEqual((state["sum"], self.total()), ("286,50", "286,50"))
                self.assertIn("Цена возвращена", row.inner_text())
                self.assertEqual(self.wait_message().count(), 0)
                self.assertTrue(row.locator(".line-price").is_editable())

                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "95.50")
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])
                self.assertTrue(Product.objects.filter(name=name).exists())     # создан и остался в каталоге
                self.assertNoPageProblems()

    def test_cancelled_enter_choice_restores_row_and_unblocks_saving(self):
        """Enter до ответа поиска, потом уход из поиска. Таймеры страницы стоят (часы
        Playwright): поиск закрывается — и выбор по Enter отменяется, — когда тест пустит часы."""
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.pause_clock()
                self.hold(r"[?&]q=Замена")
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.context.clock.run_for(300)             # отложенный поиск ушёл и задержан
                self.wait_held(1)
                row.locator(".line-product-text").press("Enter")
                row.locator(".line-price").fill("77")
                self.assert_save_stopped(doc, lambda: self.button().click())

                self.context.clock.run_for(300)             # закрытие поиска после ухода из поля
                self.wait_until(lambda: self.wait_message().count() == 0, "конца ожидания")
                self.held[0].continue_()
                self.wait_processed("search", 1)            # ответ на закрытый поиск ничего не меняет
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(self.old.pk), "Старый товар", "95.50"))
                self.assertEqual(self.total(), "286,50")
                self.assertIn("Цена возвращена", row.inner_text())
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])

    def test_enter_before_search_answer_stops_saving_until_choice(self):
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.pause_clock()
                self.hold(r"[?&]q=Замена")
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.context.clock.run_for(300)
                self.wait_held(1)
                row.locator(".line-product-text").press("Enter")
                self.assert_save_stopped(doc, lambda: row.locator(".line-qty").press("Enter"))
                self.assert_save_stopped(doc, lambda: self.button().click())

                self.held[0].continue_()
                self.wait_processed("search", 1)
                state = self.state(row)
                self.assertEqual((state["id"], state["label"], state["price"]),
                                 (str(self.new.pk), "Замена дороже", "250.00"))
                self.assertEqual(self.wait_message().count(), 0)
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("250"))])

    def test_answer_to_earlier_choice_does_not_release_later_one(self):
        """Два созданных товара подряд: ответ (или сбой) по первому не снимает ожидание
        второго и не меняет строку."""
        for kind in KINDS:
            for earlier in ("answer", "failure"):
                with self.subTest(kind=kind, earlier=earlier):
                    doc = self.make(kind, (self.old, "3", "95.50"))
                    self.open_doc(kind, doc)
                    self.hold_lookups(2)
                    self.create_pending(f"Первый {kind} {earlier}", "500")
                    self.wait_held(1)
                    row = self.row()
                    row.locator(".line-price").fill("77")
                    second = f"Второй {kind} {earlier}"
                    self.create_pending(second, "300")
                    self.wait_held(2)
                    if earlier == "answer":
                        self.held[0].continue_()
                        self.wait_processed("lookup", 1)
                    else:
                        self.held[0].abort()
                        self.wait_processed("failed", 1)
                    state = self.state(row)
                    self.assertEqual((state["id"], state["label"], state["price"]),
                                     (str(self.old.pk), "Старый товар", "77"))
                    self.assertEqual(row.locator(".ac-error").count(), 0)
                    self.assert_save_stopped(doc, lambda: self.button().click())

                    self.held[1].continue_()
                    self.wait_label(0, second)
                    created = Product.objects.get(name=second)
                    self.assertEqual(self.state(row)["price"], "300.00")
                    self.assertEqual(self.wait_message().count(), 0)
                    self.save_ok()
                    self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("300"))])

    def test_every_row_must_settle_and_deleted_row_does_not_block(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"), (self.other, "1", "40"))
                self.open_doc(kind, doc)
                self.hold_lookups(2)
                self.create_pending(f"Верхний {kind}", "500", index=0)
                self.wait_held(1)
                lower = f"Нижний {kind}"
                self.create_pending(lower, "300", index=1, current="Соседняя позиция")
                self.wait_held(2)
                self.held[1].continue_()
                self.wait_label(1, lower)
                self.assert_save_stopped(doc, lambda: self.button().click())    # верхняя строка ещё ждёт

                self.row(0).locator(".line-del").click()
                self.assertEqual(self.wait_message().count(), 0)
                self.held[0].continue_()                    # ответ по удалённой строке
                self.wait_processed("lookup", 2)
                deleted = self.page.locator(".lines-body tr.line-row.d-none")
                self.assertEqual(deleted.count(), 1)
                self.assertEqual(deleted.locator(".line-product").input_value(), str(self.old.pk))
                self.wait_label(0, lower)
                self.assertEqual(self.total(), "300,00")

                self.save_ok()
                created = Product.objects.get(name=lower)
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("1"), Decimal("300"))])
                self.reopen()
                state = self.state(self.row())
                self.assertEqual((state["id"], state["price"]), (str(created.pk), "300.00"))

    def test_search_or_window_without_choice_does_not_block_saving(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                # поиск открыт и закрыт без выбора
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.page.locator(".ac-menu:not(.d-none) .ac-item", has_text="Замена дороже").wait_for()
                row.locator(".line-product-text").press("Escape")
                self.page.locator("[name=comment]").click()
                self.wait_label(0, "Старый товар")
                # окно создания открыто и закрыто без сохранения
                frame = self.ask_create(self.start_replace(0), "Передумал")
                frame.locator("[name=name]").wait_for()
                self.page.locator("#entityModal .btn-close").click()
                self.wait_closed()
                self.wait_label(0, "Старый товар")
                # поиск ещё ждёт ответа, но выбора не было
                self.page.locator("[name=comment]").fill(f"Сохранено {kind}")
                self.hold(r"[?&]q=Замена")
                row = self.start_replace(0)
                row.locator(".line-product-text").fill("Замена")
                self.wait_held(1)
                self.save_ok()
                doc.refresh_from_db()
                self.assertEqual(doc.comment, f"Сохранено {kind}")
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])
                self.assertEqual(self.wait_message().count(), 0)


class WaitTimeoutTests(SaveAttemptWorld):
    """Срок ожидания подстановки (30 секунд) и кнопка «Отменить ожидание» в строке.

    Срок отсчитывают таймеры страницы — тест ведёт их часами Playwright (pause_at, run_for),
    ответы сервера держит маршрутом: 30 секунд никто не ждёт. По сроку или кнопке выбор
    отменяется: в строке товар и цена, что были до выбора, опоздавший ответ ничего не
    меняет, документ сам не сохраняется, более новый выбор не затрагивается. Созданный
    в окне товар на сервере остаётся — пользователь находит его поиском, а не создаёт снова."""

    def assert_row(self, row, product, label, price):
        state = self.state(row)
        self.assertEqual((state["id"], state["label"], state["price"]), (str(product.pk), label, price))

    def test_created_product_wait_times_out_and_late_answer_changes_nothing(self):
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Срок вышел {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                row = self.row()
                row.locator(".line-price").fill("77")

                left = self.pause_and_time_left()
                self.assertGreater(left, 5000)
                self.context.clock.run_for(left - 500)      # до срока полсекунды: ещё ждём
                self.assertEqual(self.settled(), [])
                self.assertTrue(row.locator(".line-wait-cancel").is_visible())
                self.assert_save_stopped(doc, lambda: self.button().click())
                self.assertEqual(self.state(row)["price"], "77")

                self.context.clock.run_for(1000)            # срок вышел
                self.assertEqual(self.settled(), ["timeout"])
                self.assert_row(row, self.old, "Старый товар", "95.50")
                self.assertEqual((self.state(row)["sum"], self.total()), ("286,50", "286,50"))
                self.assertIn("Цена возвращена", row.inner_text())
                self.assertEqual(self.error_text(row),
                                 f"Товар «{name}» создан, но в строку не подставлен: сервер не ответил "
                                 f"за 30 секунд. {CHECK_CATALOG}")
                self.assertEqual(row.locator(".line-wait").count(), 0)
                self.assertEqual(self.wait_message().count(), 0)
                self.assertTrue(self.page.locator(".alert", has_text=DONE_TEXT).is_visible())
                self.assertTrue(row.locator(".line-price").is_editable())

                before = self.state(row)
                self.held[0].continue_()                    # опоздавший ответ
                self.wait_processed("lookup", 1)
                self.assertEqual(self.state(row), before)
                self.assertIn(CHECK_CATALOG, self.error_text(row))
                self.assertEqual(self.settled(), ["timeout"])
                self.assertEqual(self.doc_posts, [])        # сам не сохранился
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])

                # товар в каталоге остался, один — его находят поиском и выбирают
                created = Product.objects.get(name=name)
                self.context.clock.resume()
                row = self.replace_with(0, name, name)
                self.assert_row(row, created, name, "500.00")
                self.assertEqual(self.error_text(row), "")
                self.save_ok()
                self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("500"))])
                self.assertEqual(Product.objects.filter(name=name).count(), 1)
                self.assertNoPageProblems()

    def test_cancel_button_restores_row_and_late_answer_changes_nothing(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                name = f"Ожидание отменено {kind}"
                self.create_pending(name, "500")
                self.wait_held(1)
                row = self.row()
                row.locator(".line-price").fill("77")
                self.assert_save_stopped(doc, lambda: self.button().click())
                wait = row.locator(".line-wait")
                self.assertIn("Ждём ответа сервера", wait.inner_text())   # после попытки — сразу
                wait.locator(".line-wait-cancel").click()

                self.wait_until(lambda: self.settled() == ["cancelled"], "отмены ожидания")
                self.assert_row(row, self.old, "Старый товар", "95.50")
                self.assertEqual((self.state(row)["sum"], self.total()), ("286,50", "286,50"))
                self.assertIn("Цена возвращена", row.inner_text())
                self.assertEqual(self.error_text(row),
                                 f"Товар «{name}» создан, но в строку не подставлен: ожидание отменено. "
                                 f"{CHECK_CATALOG}")
                self.assertEqual(wait.count(), 0)
                self.assertEqual(self.wait_message().count(), 0)
                self.assertTrue(self.page.locator(".alert", has_text=DONE_TEXT).is_visible())
                self.assertTrue(row.locator(".line-price").is_editable())

                before = self.state(row)
                self.held[0].continue_()                    # опоздавший ответ
                self.wait_processed("lookup", 1)
                self.assertEqual(self.state(row), before)
                self.assertEqual(self.settled(), ["cancelled"])
                self.assertEqual(self.doc_posts, [])
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])

                self.save_ok()
                self.reopen()
                self.assertEqual(self.state(self.row())["price"], "95.50")
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])
                self.assertEqual(Product.objects.filter(name=name).count(), 1)
                self.assertNoPageProblems()

    def test_earlier_choice_does_not_cancel_newer_one(self):
        """Новый выбор после отмены прежнего (или вместо ещё ждущего): ни отмена прежнего
        по его номеру, ни его срок новый выбор не снимают."""
        self.context.clock.install()
        for kind in KINDS:
            for how in ("cancel", "supersede"):
                with self.subTest(kind=kind, how=how):
                    doc = self.make(kind, (self.old, "3", "95.50"))
                    self.open_doc(kind, doc)
                    self.hold_lookups(2)
                    self.create_pending(f"Первый {kind} {how}", "500")
                    self.wait_held(1)
                    row = self.row()
                    first_op = self.waiting_op()
                    row.locator(".line-price").fill("77")
                    if how == "cancel":
                        row.locator(".line-wait-cancel").click()    # кнопка появляется через секунду
                        self.wait_until(lambda: self.settled() == ["cancelled"], "отмены ожидания")
                        self.assertEqual(self.state(row)["price"], "95.50")
                    self.context.clock.fast_forward(5000)           # второй выбор начнётся заметно позже
                    second = f"Второй {kind} {how}"
                    self.create_pending(second, "300")
                    self.wait_held(2)
                    second_op = self.waiting_op()
                    self.assertNotIn(second_op, (0, first_op))
                    self.assertEqual(self.error_text(row), "")      # сообщение о прежнем выборе убрано
                    waits = self.page.evaluate("window.__waits")
                    self.assertGreaterEqual(waits[1] - waits[0], 5000)

                    self.page.evaluate("""(op) => document.querySelectorAll(
                      '.lines-body tr.line-row:not(.d-none)')[0].querySelector('.ac')._ac.cancelWaiting('cancelled', op)""",
                                       first_op)
                    left = self.pause_and_time_left(0)
                    self.assertGreater(left, 1000)
                    self.context.clock.run_for(left + 500)          # срок первого прошёл, второго — нет
                    self.assertLess(self.page.evaluate("Date.now()"), waits[1] + WAIT_LIMIT_MS)
                    expected = ["cancelled"] if how == "cancel" else []
                    self.assertEqual((self.waiting_op(), self.settled()), (second_op, expected))
                    self.assert_save_stopped(doc, lambda: self.button().click())

                    self.held[0].continue_()                        # опоздавший ответ первому
                    self.wait_processed("lookup", 1)
                    self.assert_row(row, self.old, "Старый товар", "95.50" if how == "cancel" else "77")
                    self.assertEqual(self.waiting_op(), second_op)
                    self.held[1].continue_()
                    self.wait_processed("lookup", 2)
                    created = Product.objects.get(name=second)
                    self.assert_row(row, created, second, "300.00")
                    self.assertEqual(self.settled(), expected + ["selected"])
                    self.assertEqual(self.wait_message().count(), 0)
                    self.assertEqual(self.doc_posts, [])
                    self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])
                    self.context.clock.resume()
                    self.save_ok()
                    self.assertEqual(self.lines(doc), [(created.pk, Decimal("3"), Decimal("300"))])

    def test_enter_choice_times_out_and_next_enter_waits_its_own_time(self):
        """Enter до ответа поиска, фокус остаётся в поиске. По сроку выбор отменяется, поиск
        закрывается, опоздавший ответ не учитывается; следующий Enter ждёт свой срок."""
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                self.pause_clock()
                self.hold(r"[?&]q=Замена", 2)
                row = self.start_replace(0)
                field = row.locator(".line-product-text")
                field.fill("Замена")
                self.context.clock.run_for(300)             # отложенный поиск ушёл и задержан
                self.wait_held(1)
                field.press("Enter")
                first_op = self.waiting_op()
                self.assertNotEqual(first_op, 0)

                left = self.pause_and_time_left()
                self.assertGreater(left, 5000)
                self.context.clock.run_for(left - 500)
                self.assertEqual((self.waiting_op(), self.settled()), (first_op, []))
                self.assert_save_stopped(doc, lambda: self.button().click())     # фокус остался в поиске
                self.assertTrue(row.locator(".line-wait-cancel").is_visible())
                self.context.clock.run_for(1000)            # срок вышел
                self.assertEqual(self.settled(), ["timeout"])
                self.assert_row(row, self.old, "Старый товар", "95.50")
                self.assertEqual(self.error_text(row),
                                 "Выбор товара не завершён: сервер не ответил за 30 секунд. Строка не изменена.")
                self.assertEqual(self.wait_message().count(), 0)
                self.assertTrue(self.page.locator(".alert", has_text=DONE_TEXT).is_visible())

                self.held[0].continue_()                    # опоздавший ответ поиска
                self.wait_processed("search", 1)
                self.assert_row(row, self.old, "Старый товар", "95.50")
                self.assertEqual(self.page.locator(".ac-menu:not(.d-none)").count(), 0)

                field.fill("Замена")                        # новый поиск в той же строке
                self.context.clock.run_for(300)
                self.wait_held(2)
                field.press("Enter")
                second_op = self.waiting_op()
                self.assertNotIn(second_op, (0, first_op))
                self.assertEqual(self.error_text(row), "")
                self.context.clock.run_for(WAIT_LIMIT_MS - 1000)     # свой срок ещё не вышел
                self.assertEqual((self.waiting_op(), self.settled()), (second_op, ["timeout"]))
                self.held[1].continue_()
                self.wait_processed("search", 2)
                self.assert_row(row, self.new, "Замена дороже", "250.00")
                self.assertEqual(self.settled(), ["timeout", "selected"])
                self.assertEqual(self.doc_posts, [])
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.new.pk, Decimal("3"), Decimal("250"))])

    def test_each_row_waits_with_its_own_deadline(self):
        """Срок верхней строки вышел — нижняя ждёт дальше и держит сохранение."""
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"), (self.other, "1", "40"))
                self.open_doc(kind, doc)
                self.hold_lookups(2)
                upper = f"Верхний {kind}"
                self.create_pending(upper, "500", index=0)
                self.wait_held(1)
                self.context.clock.fast_forward(5000)       # нижняя строка начнёт ждать заметно позже
                lower = f"Нижний {kind}"
                self.create_pending(lower, "300", index=1, current="Соседняя позиция")
                self.wait_held(2)
                waits = self.page.evaluate("window.__waits")
                self.assertGreaterEqual(waits[1] - waits[0], 5000)

                left = self.pause_and_time_left(0)
                self.assertGreater(left, 1000)
                self.context.clock.run_for(left + 500)      # срок верхней вышел, нижней — нет
                self.assertLess(self.page.evaluate("Date.now()"), waits[1] + WAIT_LIMIT_MS)
                upper_row, lower_row = self.row(0), self.row(1)
                self.assertEqual(self.settled(), ["timeout"])
                self.assertEqual(self.waiting_op(0), 0)
                self.assertNotEqual(self.waiting_op(1), 0)
                self.assert_row(upper_row, self.old, "Старый товар", "95.50")
                self.assertIn(f"Товар «{upper}» создан, но в строку не подставлен", self.error_text(upper_row))
                self.assertEqual(self.error_text(lower_row), "")
                self.assertEqual(upper_row.locator(".line-wait").count(), 0)
                self.assertTrue(lower_row.locator(".line-wait-cancel").is_visible())
                self.assert_save_stopped(doc, lambda: self.button().click())     # нижняя ещё ждёт

                self.held[0].continue_()
                self.wait_processed("lookup", 1)
                self.held[1].continue_()
                self.wait_processed("lookup", 2)
                created = Product.objects.get(name=lower)
                self.assert_row(upper_row, self.old, "Старый товар", "95.50")
                self.assert_row(lower_row, created, lower, "300.00")
                self.assertEqual(self.settled(), ["timeout", "selected"])
                self.assertEqual(self.wait_message().count(), 0)
                self.assertEqual(self.doc_posts, [])
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50")),
                                                   (created.pk, Decimal("1"), Decimal("300"))])

    def test_deleted_row_drops_its_timer_and_late_answer(self):
        self.context.clock.install()
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"), (self.other, "1", "40"))
                self.open_doc(kind, doc)
                self.hold_lookups()
                self.create_pending(f"В удалённой строке {kind}", "500", index=0)
                self.wait_held(1)
                self.pause_clock()
                self.row(0).locator(".line-del").click()
                self.assertEqual(self.settled(), ["cancelled"])
                deleted = self.page.locator(".lines-body tr.line-row.d-none")
                self.context.clock.run_for(WAIT_LIMIT_MS + 10000)    # срок прошёл бы с запасом
                self.assertEqual(self.settled(), ["cancelled"])
                self.assertEqual(deleted.locator(".line-wait").count(), 0)
                self.assertEqual(self.page.locator(".ac-error").count(), 0)
                self.held[0].continue_()
                self.wait_processed("lookup", 1)
                self.assertEqual(deleted.locator(".line-product").input_value(), str(self.old.pk))
                self.assertEqual(self.settled(), ["cancelled"])
                self.assertEqual(self.doc_posts, [])
                self.context.clock.resume()
                self.save_ok()
                self.assertEqual(self.lines(doc), [(self.other.pk, Decimal("1"), Decimal("40"))])

    def wait_window_finished(self):
        """Окно закрыто до конца: обработчик закрытия отработал — кадр очищен. Скрытое окно
        (wait_closed) ещё не значит, что обработчик закрытия уже вызван."""
        self.wait_closed()
        self.page.wait_for_function(
            "document.querySelector('.entity-frame').getAttribute('src') === 'about:blank'")

    def test_window_closed_before_card_answer_warns_product_may_exist(self):
        """Окно создания закрыли, пока карточка сохранялась: сервер её принял и товар создал,
        ответ в окно не дошёл. Строка не меняется, сохранение не останавливается; товар не
        удаляется и сам не создаётся снова — пользователя просят проверить каталог.
        Закрытие без отправки или после ответа с ошибкой формы — без предупреждения."""
        cards = {"hold": False, "posted": 0, "accepted": 0}

        def card(route):
            if route.request.method != "POST" or not cards["hold"]:
                if route.request.method == "POST":
                    cards["posted"] += 1
                route.continue_()
                return
            cards["posted"] += 1
            route.fetch(max_redirects=0)        # сервер принял карточку; ответ окну не отдаём
            cards["accepted"] += 1

        self.context.route(re.compile(r"/products/new/"), card)
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind, (self.old, "3", "95.50"))
                self.open_doc(kind, doc)
                before = self.state(self.row())
                cards.update(hold=False, posted=0, accepted=0)
                # закрыто без отправки
                frame = self.ask_create(self.start_replace(0), f"Не отправлен {kind}")
                frame.locator("[name=name]").wait_for()
                self.page.locator("#entityModal .btn-close").click()
                self.wait_window_finished()
                self.wait_label(0, "Старый товар")
                self.assertEqual(self.error_text(self.row()), "")
                # ответ с ошибкой формы пришёл, потом окно закрыли
                frame = self.ask_create(self.start_replace(0), f"С ошибкой {kind}")
                self.fill_and_save(frame, sale_price="99999999999999999")
                frame.locator(".text-danger").first.wait_for()
                self.page.locator("#entityModal .btn-close").click()
                self.wait_window_finished()
                self.wait_label(0, "Старый товар")
                self.assertEqual(self.error_text(self.row()), "")
                self.assertFalse(Product.objects.filter(name=f"С ошибкой {kind}").exists())

                # карточку сервер принял, ответа нет — окно закрыли
                cards["hold"] = True
                name = f"Без ответа {kind}"
                frame = self.ask_create(self.start_replace(0), name)
                frame.locator("[name=name]").wait_for()
                frame.locator("[name=sale_price]").fill("500")
                # ответа не будет — нажатие не ждёт перехода окна
                frame.locator("button.btn-success[type=submit]").click(no_wait_after=True)
                self.wait_until(lambda: cards["accepted"] == 1, "карточки, принятой сервером")
                self.page.locator("#entityModal .btn-close").click()
                self.wait_window_finished()
                self.wait_label(0, "Старый товар")
                row = self.row()
                self.assertEqual(self.error_text(row),
                                 f"Окно закрыто до ответа сервера: товар «{name}» мог успеть сохраниться. "
                                 f"{CHECK_CATALOG}")
                self.assertEqual(self.state(row), before)
                self.assertEqual(self.settled(), [])            # подстановки не ждали
                self.assertEqual(Product.objects.filter(name=name).count(), 1)
                cards["hold"] = False
                self.save()
                # Сообщение сервера о товаре, которое окно не успело показать, выходит на
                # следующей странице документа — рядом с сообщением о сохранении документа
                self.page.locator(".alert-success", has_not_text="Товар сохранён").wait_for()
                self.assertEqual(self.page.locator(".alert-success", has_text="Товар сохранён").count(), 1)
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])
                self.assertEqual(Product.objects.filter(name=name).count(), 1)   # не удалён, не создан снова
                self.assertEqual(cards["posted"], 2)            # карточка с ошибкой и принятая — и всё
                self.assertNoPageProblems()


class PurchaseUnchangedTests(ReplacementWorld):
    def test_receipt_keeps_its_price_on_replacement(self):
        """Закупочные цены по аналогии не менялись: приёмка ведёт себя как раньше."""
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.party)
        ReceiptLine.objects.create(receipt=receipt, product=self.old, quantity=Decimal("3"), price=Decimal("55"))
        self.open("receipt_edit", receipt.pk)
        row = self.replace_with(0, "Замена", "Замена дороже")
        self.assertEqual(self.state(row)["price"], "55.00")
        self.assertEqual(self.hint(row).count(), 0)
