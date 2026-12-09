"""Конструктор договора в настоящем браузере (Chromium, Playwright).

Ответы заполняются в нескольких разделах, ошибка вызывается настоящим сохранением
формы, после ответа сервера проверяется страница. Смена вида договора: отказ,
подтверждение, сбой и зависание загрузки условий, опоздавший ответ. Загрузку условий
держит маршрут Playwright, срок загрузки — часы Playwright: реального ожидания нет.

Условия запуска и пропуска — как в documents.tests_browser_product_create (tag browser).
Живой сервер очищает базу между тестами, поэтому виды договоров создаются здесь же
из тех же формулировок, что и в миграциях (builtin_supply, builtin_sale).
"""
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from django.core.files.base import ContentFile
from django.test import override_settings
from django.urls import reverse

from apps.documents.tests_browser_product_create import BrowserWorld
from apps.partners import builtin_sale, builtin_supply
from apps.partners.contracts import sync_answers
from apps.partners.models import Contract, ContractOption, ContractQuestion, ContractTemplate
from apps.partners.tests_contract_form import CUSTOM, nonstandard_answers

PDF = b"%PDF-1.4\n%%EOF\n"
PAGE = b"<!doctype html><title>t</title>"
LOAD_LIMIT_MS = 15000   # static/js/contract-form.js


def make_template(name, kind, source):
    """Вид договора с вопросами — как в миграциях конструктора."""
    template = ContractTemplate.objects.create(name=name, kind=kind, title=name.upper(),
                                               intro=source.INTRO, outro=source.OUTRO, is_active=True)
    for q_order, (section, title, hint, options, allow_none) in enumerate(source.QUESTIONS, start=1):
        question = ContractQuestion.objects.create(
            template=template, section=section, order=q_order * 10, title=title, help_text=hint,
            allow_none=allow_none, allow_custom=True)
        for o_order, (label, body, is_default) in enumerate(options, start=1):
            ContractOption.objects.create(question=question, order=o_order * 10, label=label, body=body,
                                          is_default=is_default)
    return template


class ContractBrowserWorld(BrowserWorld):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.media = Path(media)
        settings_override = override_settings(MEDIA_ROOT=media)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        # Названия задают порядок: новый договор открывается с первым видом
        self.supply = make_template("А. Договор поставки", "supply", builtin_supply)
        self.sale = make_template("Б. Договор купли-продажи", "sale", builtin_sale)
        self.small = ContractTemplate.objects.create(name="В. Короткий договор", kind="other", is_active=True)
        question = ContractQuestion.objects.create(template=self.small, section="Особые условия",
                                                   title="Особый пункт короткого договора")
        ContractOption.objects.create(question=question, label="Есть", body="Особый пункт.", is_default=True)
        self.document_posts = []
        # Ответ загрузки условий обработан страницей: отметка ставится задачей после ответа
        self.context.add_init_script("""
          window.__texts = [];
          const text = Response.prototype.text;
          Response.prototype.text = function () {
            const url = this.url;
            return text.call(this).then((t) => { setTimeout(() => window.__texts.push(url)); return t; });
          };
        """)

    def open(self, url_name, *args):
        super().open(url_name, *args)
        self.page.on("request", lambda r: self.document_posts.append(r.url)
                     if r.method == "POST" and r.is_navigation_request() else None)

    # ----- форма

    def fill_main(self, **values):
        """Контрагент — скрытое поле выбора (сам выбор проверяют тесты подсказок)."""
        self.page.locator('input[name="counterparty"]').evaluate("(el, v) => { el.value = v; }", str(self.party.pk))
        for name, value in values.items():
            self.page.locator(f"#id_{name}").fill(value)

    def answer(self, picks):
        for qid, (value, text) in picks.items():
            if value == "custom":
                self.page.locator(f"#custom{qid}").check()
                self.page.locator(f"#ctext{qid}").fill(text)
            elif value == "none":
                self.page.locator(f"#none{qid}").check()
            else:
                self.page.locator(f"#opt{value}").check()

    def save(self):
        self.page.locator("button.btn-success[type=submit]").first.click()
        self.page.wait_for_load_state("load")

    def assertAnswers(self, picks):
        for qid, (value, text) in picks.items():
            radio = {"custom": f"#custom{qid}", "none": f"#none{qid}"}.get(value, f"#opt{value}")
            self.assertTrue(self.page.locator(radio).is_checked(), f"вопрос {qid}: {value}")
            if value == "custom":
                field = self.page.locator(f"#ctext{qid}")
                self.assertTrue(field.is_visible())
                self.assertEqual(field.input_value(), text)

    def saved_answers(self, contract):
        return {a.question_id: (a.option_id, a.is_skipped, a.custom_text) for a in contract.answers.all()}

    def kind(self):
        return self.page.locator("#id_template").input_value()

    def shown_kind(self):
        return self.page.locator("input[name=constructor_template]").input_value()

    def processed(self, template):
        """Ответ загрузки условий этого вида дошёл до обработчика страницы."""
        self.page.wait_for_function("(id) => window.__texts.some((u) => u.endsWith('template=' + id))",
                                    arg=str(template.pk))

    def wait_busy(self):
        """Условия нового вида загружаются: прежние на странице недоступны."""
        self.page.locator('#constructor[aria-busy="true"]').wait_for()

    def wait_held(self, held, count):
        """Запрос условий дошёл до маршрута теста (обработчик маршрута вызывается между шагами)."""
        for _ in range(400):
            if len(held) >= count:
                return
            self.page.wait_for_timeout(25)
        self.fail(f"запросов условий {len(held)}, ожидалось {count}")

    def switch_to(self, template):
        self.page.locator("#id_template").select_option(str(template.pk))

    def modal(self):
        return self.page.locator("#templateSwitchModal")

    def wait_modal_ready(self):
        """Окно вопроса открылось до конца: курсор на безопасной кнопке «Оставить прежний вид»."""
        self.page.locator("#templateSwitchModal .switch-keep:focus").wait_for()

    def wait_modal_closed(self):
        """Окно закрылось до конца: обработчик hidden.bs.modal вызывается сразу после снятия затемнения."""
        self.page.locator(".modal-backdrop").wait_for(state="detached")
        self.page.locator("body.modal-open").wait_for(state="detached")

    def confirm_switch(self):
        self.wait_modal_ready()
        self.modal().locator(".switch-ok").click()
        self.wait_modal_closed()

    def refuse_switch(self, how):
        self.wait_modal_ready()
        if how == "Escape":
            self.page.keyboard.press("Escape")
        else:
            self.modal().locator(".switch-keep").click()
        self.wait_modal_closed()


class ErrorKeepsAnswersTests(ContractBrowserWorld):
    def test_new_contract_answers_survive_real_save_error_and_then_save(self):
        picks = nonstandard_answers(self.supply)
        self.open("contract_create")
        self.assertEqual(self.kind(), str(self.supply.pk))
        self.fill_main(place="Севастополь", valid_from="2026-12-10", valid_to="2026-12-01")
        self.answer(picks)
        self.save()

        self.assertEqual(Contract.objects.count(), 0)
        summary = self.page.locator("#contract-errors")
        self.assertIn("Договор не сохранён", summary.inner_text())
        self.assertIn("Действует по — дата окончания раньше даты начала", summary.inner_text())
        self.assertAnswers(picks)
        self.assertEqual(self.kind(), str(self.supply.pk))
        self.assertEqual(self.page.locator("#id_place").input_value(), "Севастополь")
        self.assertEqual(self.page.locator("#id_valid_from").input_value(), "2026-12-10")
        self.assertEqual(self.page.locator('input[name="counterparty"]').input_value(), str(self.party.pk))
        # клавиатура: курсор на сводке, Tab — ссылка на поле, Enter — курсор в поле
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "contract-errors")
        self.page.keyboard.press("Tab")
        self.assertEqual(self.page.evaluate("document.activeElement.dataset.errorTarget"), "id_valid_to")
        self.page.keyboard.press("Enter")
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "id_valid_to")
        field = self.page.locator("#id_valid_to")
        self.assertTrue(field.is_visible())
        self.assertIn("is-invalid", field.get_attribute("class"))
        self.assertEqual(self.page.locator("#id_valid_to_error").inner_text(), "Дата окончания раньше даты начала")

        field.fill("2027-12-10")
        self.save()
        self.page.locator(".alert-success", has_text="Договор сохранён").wait_for()
        contract = Contract.objects.get()
        self.page.reload()
        self.assertAnswers(picks)
        self.assertEqual(contract.answers.count(), self.supply.questions.count())
        custom = contract.answers.get(question_id=next(q for q, (v, _) in picks.items() if v == "custom"))
        self.assertEqual(custom.custom_text.replace("\r\n", "\n"), CUSTOM)   # браузер шлёт переносы как CRLF
        self.assertNoPageProblems()

    def test_edit_answers_survive_scan_error_and_previous_scan_stays(self):
        contract = Contract.objects.create(organization=self.org, counterparty=self.party, template=self.supply,
                                           date="2026-12-06", place="Севастополь")
        sync_answers(contract)
        contract.scan.save("old.pdf", ContentFile(PDF))
        before = self.saved_answers(contract)
        picks = nonstandard_answers(self.supply)
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "bad.html").write_bytes(PAGE)

        self.open("contract_edit", contract.pk)
        self.answer(picks)
        self.page.locator("#id_place").fill("Симферополь")
        self.page.locator("input[type=file][name=scan]").set_input_files(str(folder / "bad.html"))
        self.save()

        self.assertIn("Скан подписанного", self.page.locator("#contract-errors").inner_text())
        self.assertIn("Можно загрузить только", self.page.locator("#id_scan_error").inner_text())
        self.assertAnswers(picks)
        self.assertEqual(self.page.locator("#id_place").input_value(), "Симферополь")
        link = self.page.locator('a[target="_blank"]', has_text="Загруженный файл")
        self.assertEqual(link.get_attribute("href"), "/media/contracts/old.pdf")
        contract.refresh_from_db()
        self.assertEqual((contract.place, contract.scan.name), ("Севастополь", "contracts/old.pdf"))
        self.assertEqual(self.saved_answers(contract), before)
        # ссылка сводки ведёт к полю файла
        self.page.locator('#contract-errors a[data-error-target="id_scan"]').click()
        self.assertEqual(self.page.evaluate("document.activeElement.id"), "id_scan")
        self.assertNoPageProblems()

    def test_edit_error_and_save_keep_fields_missing_from_page(self):
        """Название и комментарий заданы в администрировании, на странице их нет:
        ни ошибка, ни исправление с сохранением их не меняют."""
        hidden = {"name": "Поставка станков, 2027", "comment": "Оригинал у юриста.\nНе продлевать без согласования."}
        contract = Contract.objects.create(organization=self.org, counterparty=self.party, template=self.supply,
                                           date="2026-12-06", place="Севастополь", **hidden)
        sync_answers(contract)
        picks = nonstandard_answers(self.supply)

        self.open("contract_edit", contract.pk)
        self.assertEqual(self.page.locator('#contract-form [name="name"], #contract-form [name="comment"]').count(), 0)
        self.answer(picks)
        self.fill_main(place="Симферополь", valid_from="2026-12-10", valid_to="2026-12-01")
        self.save()
        self.assertIn("Договор не сохранён", self.page.locator("#contract-errors").inner_text())
        contract.refresh_from_db()
        self.assertEqual((contract.name, contract.comment, contract.place),
                         (hidden["name"], hidden["comment"], "Севастополь"))

        self.page.locator("#id_valid_to").fill("2027-12-10")
        self.save()
        self.page.locator(".alert-success", has_text="Договор сохранён").wait_for()
        contract.refresh_from_db()
        self.assertEqual((contract.name, contract.comment, contract.place, str(contract.valid_to)),
                         (hidden["name"], hidden["comment"], "Симферополь", "2027-12-10"))
        self.page.reload()
        self.assertAnswers(picks)
        self.assertNoPageProblems()


class KindSwitchTests(ContractBrowserWorld):
    def start_new_with_custom_text(self):
        """Новый договор, в первом пункте — свой текст: при смене вида он пропал бы."""
        self.open("contract_create")
        first = self.supply.questions.first()
        picks = {first.pk: ("custom", CUSTOM)}
        self.answer(picks)
        return picks

    def test_untouched_new_contract_switches_without_question(self):
        self.open("contract_create")
        self.switch_to(self.small)
        self.processed(self.small)
        self.assertEqual(self.shown_kind(), str(self.small.pk))
        self.assertFalse(self.modal().is_visible())
        self.assertEqual(self.page.locator(".contract-question").count(), 1)
        self.assertNoPageProblems()

    def test_refusal_keeps_kind_and_answers(self):
        picks = self.start_new_with_custom_text()
        requests = []
        self.page.on("request", lambda r: requests.append(r.url) if "/contracts/questions/" in r.url else None)
        for refuse in ("Escape", "button"):
            with self.subTest(refuse):
                self.switch_to(self.sale)
                self.modal().wait_for(state="visible")
                self.assertIn("«Б. Договор купли-продажи»", self.modal().inner_text())
                self.assertIn("свой текст пропадут", self.modal().inner_text())
                # по умолчанию курсор на безопасной кнопке; отказ — Escape или кнопка
                self.refuse_switch(refuse)
                self.assertEqual(self.page.evaluate("document.activeElement.id"), "id_template")
                self.assertEqual(self.kind(), str(self.supply.pk))
                self.assertEqual(self.shown_kind(), str(self.supply.pk))
                self.assertAnswers(picks)
                self.assertFalse(self.page.locator(f"#ctext{next(iter(picks))}").is_disabled())
        self.assertEqual(requests, [])
        self.assertNoPageProblems()

    def test_confirmed_switch_loads_new_conditions_and_saves_them(self):
        self.start_new_with_custom_text()
        self.fill_main()
        self.switch_to(self.sale)
        self.confirm_switch()
        self.processed(self.sale)
        self.assertEqual(self.shown_kind(), str(self.sale.pk))
        self.assertEqual(self.page.locator(".contract-question").count(), self.sale.questions.count())
        self.assertEqual(self.page.locator("#constructor-status").inner_text(), "")
        self.save()
        self.page.locator(".alert-success", has_text="Договор сохранён").wait_for()
        contract = Contract.objects.get()
        self.assertEqual(contract.template, self.sale)
        self.assertEqual(set(contract.answers.values_list("question__template", flat=True)), {self.sale.pk})
        self.assertNoPageProblems()

    def test_saved_contract_asks_before_switch(self):
        contract = Contract.objects.create(organization=self.org, counterparty=self.party, template=self.supply,
                                           date="2026-12-06")
        sync_answers(contract)
        self.open("contract_edit", contract.pk)
        self.switch_to(self.small)
        self.modal().wait_for(state="visible")
        self.assertIn("заменятся и сохранённые условия", self.modal().inner_text())
        self.refuse_switch("Escape")
        self.assertEqual(self.kind(), str(self.supply.pk))
        self.assertEqual(self.shown_kind(), str(self.supply.pk))
        self.assertNoPageProblems()

    def test_load_failure_returns_previous_kind_and_answers(self):
        for failure in ("abort", "500"):
            with self.subTest(failure):
                picks = self.start_new_with_custom_text()

                def fail(route):
                    if failure == "abort":
                        route.abort()
                    else:
                        route.fulfill(status=500, body="ошибка")

                self.page.route("**/contracts/questions/**", fail)
                self.switch_to(self.sale)
                self.confirm_switch()
                status = self.page.locator("#constructor-status")
                status.get_by_text("Не удалось загрузить условия вида «Б. Договор купли-продажи»").wait_for()
                self.assertEqual(self.kind(), str(self.supply.pk))
                self.assertEqual(self.shown_kind(), str(self.supply.pk))
                self.assertAnswers(picks)
                self.assertFalse(self.page.locator(f"#ctext{next(iter(picks))}").is_disabled())
                self.assertEqual(self.page.locator("#constructor").get_attribute("aria-busy"), "false")
                self.page.unroute("**/contracts/questions/**")
        # После сбоя сохраняется прежний вид с условиями со страницы
        self.fill_main()
        self.save()
        self.page.locator(".alert-success", has_text="Договор сохранён").wait_for()
        contract = Contract.objects.get()
        self.assertEqual(contract.template, self.supply)
        self.assertEqual(contract.answers.get(question=self.supply.questions.first()).custom_text
                         .replace("\r\n", "\n"), CUSTOM)
        self.assertNoPageProblems()

    def test_hung_load_returns_previous_kind_after_limit(self):
        """Часы Playwright после install() идут сами, пока их не остановить, а срок отсчитывается
        от начала загрузки. Поэтому часы останавливаются сразу после её начала, и уже прошедшее
        время засчитывается сроку: иначе медленная машина «доживает» до срока раньше проверки."""
        self.context.clock.install()
        picks = self.start_new_with_custom_text()
        held = []
        self.page.route("**/contracts/questions/**", lambda route: held.append(route))
        self.switch_to(self.sale)
        before = self.page.evaluate("Date.now()")          # загрузка начнётся не раньше
        self.confirm_switch()
        self.wait_busy()
        paused = self.page.evaluate("Date.now()") + 1000   # часы страницы, мс; pause_at — только вперёд
        self.context.clock.pause_at(datetime.fromtimestamp(paused / 1000))
        # от начала загрузки прошло не больше paused - before
        self.assertLess(paused - before, LOAD_LIMIT_MS - 1000, "до остановки часов прошло слишком много")
        self.page.clock.run_for(before + LOAD_LIMIT_MS - 500 - paused)
        self.assertEqual(self.page.locator("#constructor").get_attribute("aria-busy"), "true")
        self.assertEqual(self.kind(), str(self.sale.pk))
        self.page.clock.run_for(1000 + paused - before)    # срок вышел при любом начале загрузки
        self.page.clock.resume()
        self.page.locator("#constructor-status").get_by_text("Не удалось загрузить условия").wait_for()
        self.assertEqual(self.kind(), str(self.supply.pk))
        self.assertEqual(self.shown_kind(), str(self.supply.pk))
        self.assertAnswers(picks)
        self.assertFalse(self.page.locator(f"#ctext{next(iter(picks))}").is_disabled())
        self.assertEqual(len(held), 1)   # запрос прерван по сроку, повторно не отправлялся
        self.assertNoPageProblems()

    def test_late_answer_does_not_replace_newer_choice_and_saving_waits(self):
        picks = self.start_new_with_custom_text()
        self.fill_main()
        held = []
        self.page.route("**/contracts/questions/**", lambda route: held.append(route))
        self.switch_to(self.sale)
        self.wait_modal_ready()
        self.modal().locator(".switch-ok").click()
        self.wait_busy()
        # сразу выбран ещё один вид, пока окно первого вопроса закрывается: прежние условия
        # всё ещё на странице — новый вопрос откроется, когда первое окно закроется
        self.switch_to(self.small)
        self.modal().get_by_text("«В. Короткий договор»").wait_for()
        self.confirm_switch()
        # пока условия грузятся — договор не сохраняется, прежние условия не правятся
        self.page.locator("button.btn-success[type=submit]").first.click()
        self.page.locator("#constructor-status").get_by_text("Дождитесь загрузки условий договора").wait_for()
        self.assertEqual(self.document_posts, [])
        self.assertTrue(self.page.locator(f"#ctext{next(iter(picks))}").is_disabled())
        self.wait_held(held, 2)
        held[1].continue_()
        self.processed(self.small)
        self.assertEqual(self.shown_kind(), str(self.small.pk))
        held[0].continue_()
        self.processed(self.sale)
        self.assertEqual(self.kind(), str(self.small.pk))
        self.assertEqual(self.shown_kind(), str(self.small.pk))
        self.assertEqual(self.page.locator(".contract-question").count(), 1)
        self.save()
        self.page.locator(".alert-success", has_text="Договор сохранён").wait_for()
        self.assertEqual(Contract.objects.get().template, self.small)
        self.assertNoPageProblems()

    def test_return_to_previous_kind_while_loading_cancels_load(self):
        picks = self.start_new_with_custom_text()
        held = []
        self.page.route("**/contracts/questions/**", lambda route: held.append(route))
        self.switch_to(self.sale)
        self.confirm_switch()
        self.wait_busy()
        self.switch_to(self.supply)       # передумал: прежний вид, условия которого на странице
        self.assertFalse(self.modal().is_visible())
        self.assertAnswers(picks)
        self.assertFalse(self.page.locator(f"#ctext{next(iter(picks))}").is_disabled())
        self.wait_held(held, 1)
        held[0].continue_()
        self.processed(self.sale)        # ответ отменённой загрузки дошёл до страницы и не применён
        self.assertEqual(self.shown_kind(), str(self.supply.pk))
        self.assertEqual(self.kind(), str(self.supply.pk))
        self.assertAnswers(picks)
        self.assertNoPageProblems()
