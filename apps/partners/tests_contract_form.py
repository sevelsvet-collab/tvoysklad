"""Форма договора после ошибки сохранения и согласованное сохранение условий.

После ошибки проверки на странице остаётся отправленное: реквизиты, вид договора,
выбранные варианты, «Пункт не предусмотрен», «Свой вариант» с текстом — при создании
и при правке. Ответы проверяются по правилам вопроса выбранного вида; договор и ответы
пишутся одной транзакцией. Используются типовые виды договора из миграций.
Транзакционные проверки (откат) нужно запускать и на PostgreSQL (docs/testing-postgres.md).
"""
import re
import shutil
import tempfile
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.core import roles
from apps.core.models import DocumentNumber, Organization
from apps.partners import contract_answers
from apps.partners.contracts import build_contract_text, sync_answers
from apps.partners.forms import ContractForm
from apps.partners.models import Contract, ContractAnswer, ContractTemplate, Counterparty

User = get_user_model()

PDF = b"%PDF-1.4\n%%EOF\n"
PAGE = b"<!doctype html><title>t</title>"
CUSTOM = "Особое условие: товар передаётся\nв заводской упаковке"


class FormPage(HTMLParser):
    """Что показывает страница: значения полей, отмеченные варианты, классы и атрибуты элементов."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.checked, self.values, self.selected, self.elements = {}, {}, {}, {}
        self.radios = {}
        self._textarea = self._select = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.elements[attrs["id"]] = attrs
        name = attrs.get("name")
        if tag == "input" and name:
            if attrs.get("type") == "radio":
                self.radios.setdefault(name, []).append(attrs.get("value"))
                if "checked" in attrs:
                    self.checked[name] = attrs.get("value")
            elif attrs.get("type") == "checkbox":
                self.values[name] = "checked" in attrs
            elif attrs.get("type") != "file":
                self.values[name] = attrs.get("value", "")
        elif tag == "textarea" and name:
            self._textarea = name
            self.values[name] = ""
        elif tag == "select" and name:
            self._select = name
        elif tag == "option" and self._select and "selected" in attrs:
            self.selected[self._select] = attrs.get("value")

    def handle_endtag(self, tag):
        if tag == "textarea" and self._textarea:
            # перенос сразу после <textarea> браузер отбрасывает
            if self.values[self._textarea].startswith("\n"):
                self.values[self._textarea] = self.values[self._textarea][1:]
            self._textarea = None
        elif tag == "select":
            self._select = None

    def handle_data(self, data):
        if self._textarea:
            self.values[self._textarea] += data

    def classes(self, element_id):
        return self.elements.get(element_id, {}).get("class", "").split()


class FormSubmission(HTMLParser):
    """Что отправит браузер из одной формы страницы — только поля, которые на ней есть.

    Как в браузере: скрытые и текстовые поля, текст многострочных полей, выбранный пункт
    списка (если не выбран ни один — первый), отмеченные флажки и переключатели. Не
    отправляются отключённые поля, поля файлов без выбранного файла, кнопки (кроме
    нажатой — press) и поля других форм. Менять можно только то, что есть на странице:
    fill, choose, tick и press падают на отсутствующем поле — помощник не добавит поле,
    которого нет в интерфейсе, и не скроет этим потерю данных.
    """

    def __init__(self, html, form_id):
        super().__init__(convert_charrefs=True)
        self.form_id = form_id
        self.values = {}     # поле → значение: текст, скрытое, список, отмеченный переключатель
        self.checks = {}     # флажок → [значение, отмечен]
        self.radios = {}     # группа переключателей → значения
        self.options = {}    # список → значения пунктов
        self.files, self.buttons = set(), {}
        self.pressed = None
        self._found = self._inside = False
        self._select = self._textarea = None
        self.feed(html)
        self.close()
        assert self._found, f"на странице нет формы {form_id}"

    def _mine(self, attrs):
        return attrs["form"] == self.form_id if "form" in attrs else self._inside

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._inside = attrs.get("id") == self.form_id
            self._found = self._found or self._inside
            return
        if tag == "option":
            if self._select:
                self.options[self._select].append(attrs.get("value", ""))
                if "selected" in attrs:
                    self.values[self._select] = attrs.get("value", "")
            return
        name = attrs.get("name")
        if not name or not self._mine(attrs) or "disabled" in attrs:
            return
        if tag == "input":
            kind = attrs.get("type", "text")
            if kind == "checkbox":
                self.checks[name] = [attrs.get("value", "on"), "checked" in attrs]
            elif kind == "radio":
                self.radios.setdefault(name, set()).add(attrs.get("value", "on"))
                if "checked" in attrs:
                    self.values[name] = attrs.get("value", "on")
            elif kind == "file":
                self.files.add(name)
            elif kind in ("submit", "button", "image", "reset"):
                self.buttons[name] = attrs.get("value", "")
            else:
                self.values[name] = attrs.get("value", "")
        elif tag == "button":
            self.buttons[name] = attrs.get("value", "")
        elif tag == "textarea":
            self._textarea = name
            self.values[name] = ""
        elif tag == "select":
            assert "multiple" not in attrs, f"список с несколькими значениями {name} не поддержан"
            self._select = name
            self.options[name] = []

    def handle_endtag(self, tag):
        if tag == "form":
            self._inside = False
        elif tag == "select" and self._select:
            if self._select not in self.values and self.options[self._select]:
                self.values[self._select] = self.options[self._select][0]
            self._select = None
        elif tag == "textarea" and self._textarea:
            # перенос сразу после <textarea> браузер отбрасывает
            if self.values[self._textarea].startswith("\n"):
                self.values[self._textarea] = self.values[self._textarea][1:]
            self._textarea = None

    def handle_data(self, data):
        if self._textarea:
            self.values[self._textarea] += data

    @property
    def names(self):
        """Поля формы на странице (без кнопок)."""
        return set(self.values) | set(self.checks) | set(self.radios) | set(self.options) | self.files

    def fill(self, **values):
        for name, value in values.items():
            assert name in self.values and name not in self.radios, f"на странице нет поля {name}"
            if name in self.options:
                assert str(value) in self.options[name], f"в списке {name} нет пункта {value}"
            self.values[name] = str(value)
        return self

    def choose(self, name, value):
        assert str(value) in self.radios.get(name, ()), f"на странице нет варианта {name}={value}"
        self.values[name] = str(value)
        return self

    def tick(self, name, on=True):
        assert name in self.checks, f"на странице нет флажка {name}"
        self.checks[name][1] = on
        return self

    def press(self, name):
        assert name in self.buttons, f"на странице нет кнопки {name}"
        self.pressed = name
        return self

    def answer(self, picks):
        """Ответы конструктора — переключателями и полями своего текста, которые есть на странице."""
        for qid, (value, text) in picks.items():
            self.choose(f"q_{qid}", value)
            if text:
                self.fill(**{f"custom_{qid}": text})
        return self

    def data(self):
        data = dict(self.values)
        data.update({name: value for name, (value, on) in self.checks.items() if on})
        if self.pressed:
            data[self.pressed] = self.buttons[self.pressed]
        return data


def nonstandard_answers(template):
    """Нестандартные ответы в четырёх разных разделах: свой текст, «не предусмотрен», другие варианты."""
    questions = list(template.questions.prefetch_related("options"))
    sections = list(dict.fromkeys(q.section for q in questions))
    chosen = {}

    def first_in(section_index, test):
        return next(q for q in questions if q.section == sections[section_index] and test(q)
                    and q.pk not in chosen)

    custom = first_in(0, lambda q: q.allow_custom)
    chosen[custom.pk] = ("custom", CUSTOM)
    skipped = next(q for q in questions if q.allow_none and q.section not in (sections[0],)
                   and contract_answers.initial_choice(q)[0] != "none")
    chosen[skipped.pk] = ("none", "")
    used = {custom.section, skipped.section}
    for question in questions:
        if len(chosen) == 4:
            break
        if question.section in used:
            continue
        default = contract_answers.initial_choice(question)[0]
        other = next((o for o in question.options.all() if str(o.pk) != default), None)
        if other:
            chosen[question.pk] = (str(other.pk), "")
            used.add(question.section)
    return chosen


class ContractFormWorld:
    def setUp(self):
        media = tempfile.mkdtemp()
        self.media = Path(media)
        settings_override = override_settings(MEDIA_ROOT=media)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        self.org = Organization.objects.create(name="Организация", is_default=True)
        self.party = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_BOTH)
        self.supply = ContractTemplate.objects.get(kind="supply", is_builtin=True, is_active=True)
        self.sale = ContractTemplate.objects.get(kind="sale", is_builtin=True, is_active=True)
        user = User.objects.create_user("m", password="pass12345")
        user.groups.add(Group.objects.get_or_create(name=roles.ROLE_MANAGER)[0])
        self.client.force_login(user)

    # ----- данные формы

    def main(self, **extra):
        data = {"template": self.supply.pk, "organization": self.org.pk, "counterparty": self.party.pk,
                "date": "2026-12-06", "place": "Севастополь", "amount": "150000",
                "subject": "поставка оборудования", "penalty_rate": "0.1", "penalty_cap_percent": "10",
                "claim_days": "10"}
        data.update(extra)
        return data

    def defaults(self, template):
        """Ответы, как их показывает новая форма: варианты по умолчанию."""
        data = {contract_answers.MARKER: str(template.pk)}
        for question in template.questions.prefetch_related("options"):
            selected, _ = contract_answers.initial_choice(question)
            data[f"q_{question.pk}"] = selected
        return data

    def picks(self, template):
        return nonstandard_answers(template)

    def answers_data(self, template, picks):
        data = self.defaults(template)
        for qid, (value, text) in picks.items():
            data[f"q_{qid}"] = value
            if text:
                data[f"custom_{qid}"] = text
        return data

    def saved_contract(self, **fields):
        """Договор, сохранённый формой с ответами по умолчанию."""
        response = self.client.post(reverse("contract_create"),
                                    {**self.main(**fields), **self.defaults(self.supply)})
        self.assertEqual(response.status_code, 302)
        return Contract.objects.latest("pk")

    # ----- проверки

    def assertAnswersShown(self, response, picks):
        page = FormPage(response.content.decode())
        for qid, (value, text) in picks.items():
            self.assertEqual(page.checked.get(f"q_{qid}"), value, f"вопрос {qid}")
            if value == "custom":
                self.assertEqual(page.values[f"custom_{qid}"], text)
                self.assertNotIn("d-none", page.classes(f"ctext{qid}"))   # поле своего текста видно
        return page

    def answers_in_db(self, contract):
        return {a.question_id: (a.option_id, a.is_skipped, a.custom_text, a.body_snapshot)
                for a in contract.answers.all()}

    def stored_files(self):
        return sorted(path.name for path in self.media.rglob("*") if path.is_file())


class KeptAfterErrorTests(ContractFormWorld, TestCase):
    def test_new_contract_keeps_everything_after_main_field_error(self):
        picks = self.picks(self.supply)
        response = self.client.post(reverse("contract_create"),
                                    {**self.main(counterparty=""), **self.answers_data(self.supply, picks)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contract.objects.count(), 0)
        page = self.assertAnswersShown(response, picks)
        self.assertEqual(page.selected["template"], str(self.supply.pk))
        self.assertEqual(page.values["place"], "Севастополь")
        self.assertEqual(page.values["subject"], "поставка оборудования")
        self.assertEqual(page.values[contract_answers.MARKER], str(self.supply.pk))
        self.assertContains(response, "Договор не сохранён")
        self.assertContains(response, 'data-error-target="id_counterparty"')
        self.assertIn("data-unsaved", page.elements["contract-form"])

    def test_existing_date_check_keeps_answers_on_create_and_edit(self):
        picks = self.picks(self.supply)
        contract = self.saved_contract()
        before = self.answers_in_db(contract)
        for url in (reverse("contract_create"), reverse("contract_edit", args=[contract.pk])):
            with self.subTest(url):
                response = self.client.post(url, {**self.main(valid_from="2026-12-10", valid_to="2026-12-01"),
                                                  **self.answers_data(self.supply, picks)})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["form"].errors["valid_to"], ["Дата окончания раньше даты начала"])
                page = self.assertAnswersShown(response, picks)
                self.assertEqual(page.values["valid_from"], "2026-12-10")
                # поле выделено и связано с текстом ошибки под ним; сводка ведёт к нему
                self.assertIn("is-invalid", page.classes("id_valid_to"))
                self.assertEqual(page.elements["id_valid_to"]["aria-describedby"], "id_valid_to_error")
                self.assertIn("id_valid_to_error", page.elements)
                self.assertContains(response, 'href="#id_valid_to"')
        self.assertEqual(Contract.objects.count(), 1)
        self.assertEqual(self.answers_in_db(contract), before)

    def test_edit_shows_sent_answers_not_saved_ones(self):
        contract = self.saved_contract()
        before = self.answers_in_db(contract)
        picks = self.picks(self.supply)
        response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                    {**self.main(counterparty="", place="Новое место"),
                                     **self.answers_data(self.supply, picks)})
        self.assertEqual(response.status_code, 200)
        page = self.assertAnswersShown(response, picks)
        self.assertEqual(page.values["place"], "Новое место")
        contract.refresh_from_db()
        self.assertEqual(contract.place, "Севастополь")
        self.assertEqual(self.answers_in_db(contract), before)
        # заголовок и предпросмотр — сохранённого договора, а не отправленного
        self.assertContains(response, f"Договор № {contract.number}")
        preview = re.search(r"<pre[^>]*>(.*?)</pre>", response.content.decode(), re.S).group(1)
        self.assertIn("Севастополь", preview)
        self.assertNotIn("Новое место", preview)
        self.assertNotIn("Особое условие", preview)

    def test_custom_text_kept_even_when_other_variant_chosen(self):
        """Текст, набранный в «Своём варианте», не пропадает, если потом выбрали готовый вариант."""
        picks = self.picks(self.supply)
        qid = next(q for q, (value, _) in picks.items() if value == "custom")
        data = self.answers_data(self.supply, picks)
        data[f"q_{qid}"] = self.defaults(self.supply)[f"q_{qid}"]
        response = self.client.post(reverse("contract_create"), {**self.main(counterparty=""), **data})
        page = FormPage(response.content.decode())
        self.assertEqual(page.values[f"custom_{qid}"], CUSTOM)
        self.assertIn("d-none", page.classes(f"ctext{qid}"))

    def test_bad_scan_keeps_answers_and_previous_scan(self):
        contract = self.saved_contract()
        contract.scan.save("old.pdf", ContentFile(PDF))
        picks = self.picks(self.supply)
        response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                    {**self.main(), **self.answers_data(self.supply, picks),
                                     "scan": SimpleUploadedFile("bad.html", PAGE)})
        self.assertEqual(response.status_code, 200)
        self.assertIn("scan", response.context["form"].errors)
        self.assertAnswersShown(response, picks)
        self.assertContains(response, 'data-error-target="id_scan"')
        self.assertContains(response, 'href="/media/contracts/old.pdf"')
        self.assertNotContains(response, "выберите его снова")   # причину объясняет ошибка поля
        contract.refresh_from_db()
        self.assertEqual(contract.scan.name, "contracts/old.pdf")
        self.assertEqual(self.stored_files(), ["old.pdf"])

    def test_good_scan_with_other_error_must_be_chosen_again(self):
        contract = self.saved_contract()
        contract.scan.save("old.pdf", ContentFile(PDF))
        picks = self.picks(self.supply)
        for url, saved_note in ((reverse("contract_create"), False),
                                (reverse("contract_edit", args=[contract.pk]), True)):
            with self.subTest(url):
                response = self.client.post(url, {**self.main(counterparty=""),
                                                  **self.answers_data(self.supply, picks),
                                                  "scan": SimpleUploadedFile("новый скан.pdf", PDF)})
                self.assertEqual(response.status_code, 200)
                self.assertAnswersShown(response, picks)
                self.assertContains(response, "Файл «новый скан.pdf» не сохранён — выберите его снова.")
                self.assertContains(response, "браузер не возвращает файл в поле")
                self.assertEqual("Сохранённый ранее скан не изменился." in response.content.decode(), saved_note)
                # ссылка — только на сохранённый файл, не на отправленный
                links = re.findall(r'href="(/media/[^"]+)"', response.content.decode())
                self.assertEqual(set(links), {"/media/contracts/old.pdf"} if saved_note else set())
        self.assertEqual(self.stored_files(), ["old.pdf"])


class AnswerRulesTests(ContractFormWorld, TestCase):
    def post_create(self, data):
        return self.client.post(reverse("contract_create"), {**self.main(), **data})

    def assertQuestionError(self, response, question, text):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contract.objects.count(), 0)
        page = FormPage(response.content.decode())
        self.assertEqual(page.elements[f"q{question.pk}"].get("aria-describedby"), f"qerr{question.pk}")
        self.assertIn("border-danger", page.classes(f"q{question.pk}"))
        self.assertContains(response, f'data-error-target="q{question.pk}"')
        self.assertContains(response, text[:1].upper() + text[1:])
        return page

    def test_option_of_another_question_is_an_error(self):
        picks = self.picks(self.supply)
        data = self.answers_data(self.supply, picks)
        first, second = [q for q in self.supply.questions.all() if q.pk not in picks][:2]
        data[f"q_{first.pk}"] = str(second.options.first().pk)
        page = self.assertQuestionError(self.post_create(data), first, contract_answers.WRONG_OPTION)
        self.assertNotIn(f"q_{first.pk}", page.checked)        # ничего не подставлено молча
        for qid, (value, _) in picks.items():
            self.assertEqual(page.checked[f"q_{qid}"], value)  # остальное заполнение на месте

    def test_unknown_value_is_an_error(self):
        data = self.defaults(self.supply)
        question = self.supply.questions.first()
        data[f"q_{question.pk}"] = "999999"
        self.assertQuestionError(self.post_create(data), question, contract_answers.WRONG_OPTION)

    def test_skip_only_where_question_allows_it(self):
        question = self.supply.questions.filter(allow_none=False).first()
        data = self.defaults(self.supply)
        data[f"q_{question.pk}"] = "none"
        self.assertQuestionError(self.post_create(data), question, contract_answers.NONE_NOT_ALLOWED)

    def test_custom_only_where_question_allows_it(self):
        question = self.supply.questions.first()
        question.allow_custom = False
        question.save()
        data = self.defaults(self.supply)
        data[f"q_{question.pk}"] = "custom"
        data[f"custom_{question.pk}"] = "Текст"
        self.assertQuestionError(self.post_create(data), question, contract_answers.CUSTOM_NOT_ALLOWED)

    def test_empty_custom_text_is_an_error(self):
        """Раньше пустой «Свой вариант» сохранялся, а в договор шла прежняя формулировка."""
        question = self.supply.questions.first()
        data = self.defaults(self.supply)
        data[f"q_{question.pk}"] = "custom"
        data[f"custom_{question.pk}"] = "   \n "
        page = self.assertQuestionError(self.post_create(data), question, contract_answers.CUSTOM_EMPTY)
        self.assertIn("is-invalid", page.classes(f"ctext{question.pk}"))
        self.assertEqual(page.checked[f"q_{question.pk}"], "custom")

    def test_nothing_chosen_in_shown_question_is_an_error(self):
        question = self.supply.questions.first()
        data = self.defaults(self.supply)
        del data[f"q_{question.pk}"]
        self.assertQuestionError(self.post_create(data), question, contract_answers.NOT_CHOSEN)

    def test_answers_of_another_kind_are_refused(self):
        data = self.defaults(self.supply)
        foreign = self.sale.questions.first()
        data[f"q_{foreign.pk}"] = str(foreign.options.first().pk)
        response = self.post_create(data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contract.objects.count(), 0)
        self.assertContains(response, "не относятся к виду договора")

    def test_new_kind_with_previous_conditions_is_not_saved(self):
        """Вид сменили, а условия на странице остались прежнего вида: не сохраняем, показываем согласованно."""
        picks = self.picks(self.supply)
        response = self.post_create({**self.answers_data(self.supply, picks), "template": self.sale.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contract.objects.count(), 0)
        self.assertContains(response, "Вид договора изменился, но его условия на страницу не загрузились")
        page = self.assertAnswersShown(response, picks)
        self.assertEqual(page.selected["template"], str(self.supply.pk))
        self.assertEqual(page.values[contract_answers.MARKER], str(self.supply.pk))
        # общая ошибка — без выдуманной привязки к полю
        self.assertNotContains(response, 'data-error-target="id_template"')

    def test_error_page_shows_no_internal_details(self):
        # «²» — цифра для str.isdigit(), но int() её не разбирает
        for extra in ({"q_abc": "1"}, {"q_²": "1"}, {contract_answers.MARKER: "²"}, {"template": "²"}):
            with self.subTest(extra):
                response = self.post_create({**self.defaults(self.supply), **extra})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Contract.objects.count(), 0)
                for word in ("Traceback", "ValueError", "q_abc", "q_²"):
                    self.assertNotContains(response, word)


class SaveTests(ContractFormWorld, TestCase):
    def test_fixed_error_saves_sent_answers_and_reopens_them(self):
        picks = self.picks(self.supply)
        data = self.answers_data(self.supply, picks)
        first = self.client.post(reverse("contract_create"),
                                 {**self.main(valid_from="2026-12-10", valid_to="2026-12-01"), **data})
        self.assertEqual(first.status_code, 200)
        # пользователь исправил дату; ответы отправляются со страницы как были
        response = self.client.post(reverse("contract_create"),
                                    {**self.main(valid_from="2026-12-10", valid_to="2027-12-10"), **data})
        self.assertEqual(response.status_code, 302)
        contract = Contract.objects.get()
        reopened = self.client.get(reverse("contract_edit", args=[contract.pk]))
        self.assertAnswersShown(reopened, picks)
        text = build_contract_text(contract)
        self.assertIn("Особое условие: товар передаётся", text)
        skipped = next(qid for qid, (value, _) in picks.items() if value == "none")
        self.assertTrue(contract.answers.get(question_id=skipped).is_skipped)
        self.assertEqual(contract.answers.count(), self.supply.questions.count())

    def test_edit_saves_changed_answers(self):
        contract = self.saved_contract()
        picks = self.picks(self.supply)
        response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                    {**self.main(), **self.answers_data(self.supply, picks)})
        self.assertEqual(response.status_code, 302)
        self.assertAnswersShown(self.client.get(reverse("contract_edit", args=[contract.pk])), picks)

    def test_kind_change_keeps_only_new_kind_conditions(self):
        """Раньше ответы прежнего вида оставались и попадали в текст вместе с новыми."""
        contract = self.saved_contract()
        response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                    {**self.main(template=self.sale.pk), **self.defaults(self.sale)})
        self.assertEqual(response.status_code, 302)
        contract.refresh_from_db()
        self.assertEqual(contract.template, self.sale)
        self.assertEqual(set(contract.answers.values_list("question__template", flat=True)), {self.sale.pk})
        self.assertEqual(contract.answers.count(), self.sale.questions.count())
        # текст — как у договора, сразу созданного по новому виду с теми же ответами
        created = self.client.post(reverse("contract_create"),
                                   {**self.main(template=self.sale.pk), **self.defaults(self.sale)})
        self.assertEqual(created.status_code, 302)
        fresh = Contract.objects.latest("pk")
        self.assertEqual(build_contract_text(contract).replace(contract.number, "N"),
                         build_contract_text(fresh).replace(fresh.number, "N"))

    def test_questions_block_names_its_kind(self):
        response = self.client.get(reverse("contract_questions"), {"template": self.sale.pk})
        self.assertContains(response, f'name="constructor_template" value="{self.sale.pk}"')
        for bad in ("x", "²"):
            self.assertEqual(self.client.get(reverse("contract_questions"), {"template": bad}).status_code, 400)
        self.assertNotContains(self.client.get(reverse("contract_questions"), {"template": ""}),
                               "constructor_template")


def FailingAnswerSave():
    """Сбой базы на третьей записи ответа — после записи договора и двух ответов."""
    real = ContractAnswer.save

    def save(answer, *args, **kwargs):
        save.calls += 1
        if save.calls == 3:
            raise DatabaseError("сбой записи для проверки")
        return real(answer, *args, **kwargs)

    save.calls = 0
    return save


class RollbackTests(ContractFormWorld, TestCase):
    """Откат проверяется на SQLite и на PostgreSQL."""

    def test_failed_answer_write_leaves_contract_and_answers_unchanged(self):
        contract = self.saved_contract()
        contract.scan.save("old.pdf", ContentFile(PDF))
        before = self.answers_in_db(contract)
        picks = self.picks(self.supply)
        failing = FailingAnswerSave()
        with mock.patch.object(ContractAnswer, "save", failing), self.assertLogs("apps.partners.views", "ERROR"):
            response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                        {**self.main(place="Новое место", amount="1"),
                                         **self.answers_data(self.supply, picks),
                                         "scan": SimpleUploadedFile("new.pdf", PDF)})
        self.assertEqual(failing.calls, 3)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Договор не сохранён: не удалось записать данные")
        self.assertNotContains(response, "сбой записи для проверки")     # без внутренних подробностей
        self.assertNotContains(response, "Traceback")
        self.assertAnswersShown(response, picks)
        self.assertContains(response, "Файл «new.pdf» не сохранён — выберите его снова.")
        contract.refresh_from_db()
        self.assertEqual((contract.place, contract.amount), ("Севастополь", 150000))
        self.assertEqual(contract.scan.name, "contracts/old.pdf")
        self.assertEqual(self.answers_in_db(contract), before)
        # новый файл, записанный до отката базы, убран; прежний скан на месте
        self.assertEqual(self.stored_files(), ["old.pdf"])

    def test_failed_new_contract_leaves_nothing(self):
        numbers = list(DocumentNumber.objects.values_list("doc_type", "last_number"))
        picks = self.picks(self.supply)
        failing = FailingAnswerSave()
        with mock.patch.object(ContractAnswer, "save", failing), self.assertLogs("apps.partners.views", "ERROR"):
            response = self.client.post(reverse("contract_create"),
                                        {**self.main(), **self.answers_data(self.supply, picks),
                                         "scan": SimpleUploadedFile("new.pdf", PDF)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Contract.objects.count(), 0)
        self.assertEqual(ContractAnswer.objects.count(), 0)
        self.assertEqual(list(DocumentNumber.objects.values_list("doc_type", "last_number")), numbers)
        self.assertEqual(self.stored_files(), [])
        self.assertContains(response, "Новый договор")          # страница снова «новый договор»
        self.assertNotContains(response, "Удалить договор?")
        self.assertAnswersShown(response, picks)
        # повторное сохранение после сбоя проходит
        retry = self.client.post(reverse("contract_create"), {**self.main(), **self.answers_data(self.supply, picks)})
        self.assertEqual(retry.status_code, 302)
        self.assertAnswersShown(self.client.get(retry.url), picks)

    def test_failed_kind_change_keeps_previous_conditions(self):
        contract = self.saved_contract()
        before = self.answers_in_db(contract)
        failing = FailingAnswerSave()
        with mock.patch.object(ContractAnswer, "save", failing), self.assertLogs("apps.partners.views", "ERROR"):
            response = self.client.post(reverse("contract_edit", args=[contract.pk]),
                                        {**self.main(template=self.sale.pk), **self.defaults(self.sale)})
        self.assertEqual(response.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.template, self.supply)
        self.assertEqual(self.answers_in_db(contract), before)


# Название и комментарий договора задаются в администрировании (карточка контрагента →
# договоры); на странице договора этих полей нет.
NOT_ON_PAGE = {"name": "Поставка станков, 2027", "comment": "Оригинал у юриста.\nНе продлевать без согласования."}


class FieldsMissingFromPageTests(ContractFormWorld, TestCase):
    """Поля договора, которых нет на странице, сохранение со страницы не меняет.

    Данные для отправки собираются со страницы (FormSubmission): только поля, которые на
    ней есть, как их отправит браузер. Поле, которого на странице нет, тест добавить не может.
    """

    def page_form(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return FormSubmission(response.content.decode(), "contract-form")

    def contract_with_fields_not_on_page(self):
        contract = self.saved_contract()
        Contract.objects.filter(pk=contract.pk).update(**NOT_ON_PAGE)   # как из администрирования
        return contract

    def assertFieldsNotOnPageKept(self, contract):
        contract.refresh_from_db()
        self.assertEqual({name: getattr(contract, name) for name in NOT_ON_PAGE}, NOT_ON_PAGE)

    def test_form_takes_only_fields_shown_on_page(self):
        """Форма договора принимает ровно те поля, что есть на странице: поле формы без поля
        на странице при каждом сохранении получало бы пустое значение."""
        contract = self.contract_with_fields_not_on_page()
        contract.scan.save("signed.pdf", ContentFile(PDF))
        for url in (reverse("contract_create"), reverse("contract_edit", args=[contract.pk])):
            with self.subTest(url):
                page = self.page_form(url)
                shown = {name for name in page.names
                         if not name.startswith(("q_", "custom_"))} - {"csrfmiddlewaretoken", contract_answers.MARKER}
                self.assertEqual(shown - {"scan-clear"}, set(ContractForm.base_fields))
                self.assertFalse(set(NOT_ON_PAGE) & page.names)

    def test_edit_keeps_name_and_comment(self):
        contract = self.contract_with_fields_not_on_page()
        url = reverse("contract_edit", args=[contract.pk])
        picks = self.picks(self.supply)
        page = self.page_form(url).fill(place="Симферополь", amount="175000").answer(picks)
        response = self.client.post(url, page.data())
        self.assertEqual(response.status_code, 302)
        self.assertFieldsNotOnPageKept(contract)
        self.assertEqual((contract.place, contract.amount), ("Симферополь", 175000))
        self.assertAnswersShown(self.client.get(url), picks)

    def test_error_fix_and_save_keep_name_and_comment(self):
        contract = self.contract_with_fields_not_on_page()
        url = reverse("contract_edit", args=[contract.pk])
        picks = self.picks(self.supply)
        page = self.page_form(url).fill(place="Симферополь", valid_from="2026-12-10", valid_to="2026-12-01")
        response = self.client.post(url, page.answer(picks).data())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].errors["valid_to"], ["Дата окончания раньше даты начала"])
        self.assertFieldsNotOnPageKept(contract)
        self.assertEqual(contract.place, "Севастополь")
        # исправление на странице с ошибкой — те же поля, что на ней есть
        page = FormSubmission(response.content.decode(), "contract-form").fill(valid_to="2027-12-10")
        self.assertFalse(set(NOT_ON_PAGE) & page.names)
        response = self.client.post(url, page.data())
        self.assertEqual(response.status_code, 302)
        self.assertFieldsNotOnPageKept(contract)
        self.assertEqual((contract.place, str(contract.valid_to)), ("Симферополь", "2027-12-10"))
        self.assertAnswersShown(self.client.get(url), picks)

    def test_new_contract_gets_model_defaults(self):
        page = self.page_form(reverse("contract_create")).fill(counterparty=self.party.pk)
        response = self.client.post(reverse("contract_create"), page.data())
        self.assertEqual(response.status_code, 302)
        contract = Contract.objects.get()
        for name in ("name", "comment", "place", "subject", "amount", "valid_from", "valid_to", "is_perpetual",
                     "auto_renew", "penalty_rate", "penalty_cap_percent", "claim_days", "warranty_months",
                     "goods_condition", "goods_details"):
            self.assertEqual(getattr(contract, name), Contract._meta.get_field(name).get_default(), name)
        self.assertEqual((contract.penalty_rate, contract.penalty_cap_percent, contract.claim_days),
                         (Decimal("0.1"), Decimal("10"), 10))
        self.assertEqual((contract.organization, contract.counterparty, contract.date),
                         (self.org, self.party, timezone.localdate()))
        self.assertTrue(contract.number)
        self.assertFalse(contract.scan)
        self.assertEqual(contract.answers.count(), contract.template.questions.count())

    def test_unchanged_page_keeps_every_field(self):
        """Остальные поля формы: сохранение страницы без правок не меняет ни одного поля договора."""
        second = Organization.objects.create(name="Вторая организация")
        contract = Contract.objects.create(
            counterparty=self.party, organization=second, template=self.supply, number="Д-17/2026",
            date=date(2026, 11, 3), place="Ялта", subject="поставка станков\nи оснастки",
            valid_from=date(2026, 11, 3), valid_to=date(2027, 11, 2), is_perpetual=True, auto_renew=True,
            amount=Decimal("1234567.89"), payment_delay_days=21, prepayment_percent=Decimal("30.50"),
            delivery_place="склад покупателя", delivery_days=14, warranty_months=24,
            penalty_rate=Decimal("0.250"), penalty_cap_percent=Decimal("15.00"), claim_days=20,
            goods_condition=Contract.CONDITION_USED, goods_details="Станок 1К62\nзав. № 123", **NOT_ON_PAGE)
        contract.scan.save("signed.pdf", ContentFile(PDF))
        sync_answers(contract)

        def snapshot():
            contract.refresh_from_db()
            return {field.name: getattr(contract, field.attname) for field in Contract._meta.concrete_fields}

        before, answers = snapshot(), self.answers_in_db(contract)
        url = reverse("contract_edit", args=[contract.pk])
        response = self.client.post(url, self.page_form(url).data())
        self.assertEqual(response.status_code, 302)
        after = snapshot()
        self.assertEqual({name: (before[name], after[name]) for name in before if before[name] != after[name]}, {})
        self.assertEqual(self.answers_in_db(contract), answers)

    def test_contract_of_switched_off_kind_is_not_changed_silently(self):
        """Вид договора отключён (как «старая версия» после обновления типового вида) — в списке
        видов его нет. Сохранение страницы без выбора вида не проходит и ничего не меняет.
        Так было и до этого этапа: сохранить договор можно, только выбрав действующий вид."""
        contract = self.contract_with_fields_not_on_page()
        answers = self.answers_in_db(contract)
        ContractTemplate.objects.filter(pk=self.supply.pk).update(is_active=False)
        url = reverse("contract_edit", args=[contract.pk])
        page = self.page_form(url)
        self.assertNotIn(str(self.supply.pk), page.options["template"])
        response = self.client.post(url, page.fill(place="Симферополь").data())
        self.assertEqual(response.status_code, 200)
        self.assertIn("template", response.context["form"].errors)
        self.assertFieldsNotOnPageKept(contract)
        self.assertEqual((contract.template, contract.place), (self.supply, "Севастополь"))
        self.assertEqual(self.answers_in_db(contract), answers)


class AdminContractFieldsTests(TestCase):
    """Название и комментарий договора правятся в администрировании (карточка контрагента →
    договоры): там их можно задать и явно очистить. Данные — со страницы администрирования."""

    def setUp(self):
        org = Organization.objects.create(name="Организация", is_default=True)
        self.party = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_BOTH)
        self.template = ContractTemplate.objects.get(kind="supply", is_builtin=True, is_active=True)
        self.contract = Contract.objects.create(counterparty=self.party, organization=org, template=self.template,
                                                date=date(2026, 12, 6), place="Севастополь", **NOT_ON_PAGE)
        sync_answers(self.contract)
        self.client.force_login(User.objects.create_superuser("admin", password="pass12345"))
        self.url = reverse("admin:partners_counterparty_change", args=[self.party.pk])

    def save_in_admin(self, **fields):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        page = FormSubmission(response.content.decode(), "counterparty_form")
        page.fill(**{f"contracts-0-{name}": value for name, value in fields.items()}).press("_save")
        response = self.client.post(self.url, page.data())
        self.assertEqual(response.status_code, 302, response.context and response.context.get("errors"))
        self.contract.refresh_from_db()

    def test_admin_sets_and_clears_name_and_comment(self):
        number, answers = self.contract.number, self.contract.answers.count()
        self.save_in_admin(name="Новое название", comment="Новый комментарий")
        self.assertEqual((self.contract.name, self.contract.comment), ("Новое название", "Новый комментарий"))
        self.save_in_admin(name="", comment="")
        self.assertEqual((self.contract.name, self.contract.comment), ("", ""))
        self.assertEqual((self.contract.number, self.contract.place, self.contract.template),
                         (number, "Севастополь", self.template))
        self.assertEqual(self.contract.answers.count(), answers)
