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


class LateAnswerTests(ReplacementWorld):
    """Запоздавшие ответы. Созданный в окне товар подставляется по ответу сервера (поиск
    по id), выбор по Enter до ответа поиска — по этому ответу. Ответ держит сам тест:
    маршрут Playwright не пропускает запрос, пока его не отпустят, поэтому порядок
    событий не зависит от скорости машины. Отметка «ответ обработан» ставится
    отдельной задачей после json() — когда код страницы уже отработал.

    Правило: ручная цена, введённая после того, как пользователь ушёл из поиска товара
    (открыл окно создания или перешёл в другое поле, пока товар ещё не подставлен),
    подстановкой не затирается. Опоздавший ответ после более нового выбора строку не меняет."""

    def setUp(self):
        super().setUp()
        self.held, self.hold_rule = [], None
        self.context.route(re.compile(r"/api/products/search/"), self._route)
        self.context.add_init_script("""(() => {
          const original = window.fetch;
          const later = (fn) => { const ch = new MessageChannel(); ch.port1.onmessage = fn; ch.port2.postMessage(0); };
          window.__processed = { lookup: 0, search: 0 };
          window.fetch = async (url, options) => {
            const response = await original(url, options);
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
        self.page.evaluate("window.__processed = { lookup: 0, search: 0 }")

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

    def create_pending(self, name, price):
        """«⇄» → окно → «Сохранить»: товар создан, ответ сервера с ним ещё не пришёл."""
        frame = self.ask_create(self.start_replace(0), name)
        self.fill_and_save(frame, sale_price=price)
        self.wait_closed()
        self.wait_label(0, "Старый товар")      # в строке пока прежний товар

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


class PurchaseUnchangedTests(ReplacementWorld):
    def test_receipt_keeps_its_price_on_replacement(self):
        """Закупочные цены по аналогии не менялись: приёмка ведёт себя как раньше."""
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.party)
        ReceiptLine.objects.create(receipt=receipt, product=self.old, quantity=Decimal("3"), price=Decimal("55"))
        self.open("receipt_edit", receipt.pk)
        row = self.replace_with(0, "Замена", "Замена дороже")
        self.assertEqual(self.state(row)["price"], "55.00")
        self.assertEqual(self.hint(row).count(), 0)
