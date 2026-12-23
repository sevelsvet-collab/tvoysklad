"""Договор: налоговая формулировка (VAT-P1-11), банковский счёт контрагента (ACC-02) и полнота реквизитов.

Все стороны вымышленные. Страница и окно карточки в браузере — tests_browser_contract_requisites.py.
"""
import re
from datetime import date

from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.core import roles
from apps.core.models import Organization, User
from apps.documents.torg12 import counterparty_bank

from . import requisites
from .contracts import PLACEHOLDER_GROUPS, build_contract_blocks, build_contract_text, build_values
from .models import (
    BankAccount, Contract, ContractAnswer, ContractOption, ContractQuestion, ContractTemplate, Counterparty,
)

ORG = dict(name="ООО «Вымысел»", full_name="Общество «Вымысел»", inn="7700000019", kpp="770001001", ogrn="1027700000019",
           legal_address="Несуществующая улица, 1", bank_name="Придуманный банк", bik="044525019",
           bank_account="40702810000000000019", corr_account="30101810000000000019", director_name="Придуманов Иван Иванович",
           director_position="Генеральный директор", vat_payer=False, default_vat_rate="none")
PARTY = dict(name="ООО «Выдумка»", inn="7700000027", kpp="770002002", ogrn="1027700000027",
             legal_address="Выдуманный проезд, 2", director_name="Несуществующая Анна Ивановна")
ACCOUNT = dict(bank_name="Банк покупателя", bik="044525027", account="40702810000000000027",
               corr_account="30101810000000000027")


class RequisitesWorld:
    def make_world(self):
        self.org = Organization.objects.create(is_default=True, **ORG)
        self.party = Counterparty.objects.create(**PARTY)
        self.account = BankAccount.objects.create(counterparty=self.party, is_default=True, **ACCOUNT)
        self.template = ContractTemplate.objects.create(
            name="Вымышленная поставка", kind=ContractTemplate.KIND_SUPPLY, title="ДОГОВОР ПОСТАВКИ",
            intro="[Наша организация], [Мы в лице], и [Контрагент], [Контрагент в лице], заключили договор.")
        self.question = ContractQuestion.objects.create(template=self.template, section="Цена", title="Цена", order=1)
        self.price = ContractOption.objects.create(question=self.question, label="Цена", is_default=True,
                                                   body="Цена товара указывается [Ставка НДС].")
        self.contract = self.make_contract()

    def make_contract(self, **fields):
        contract = Contract.objects.create(**dict(template=self.template, organization=self.org, number="7",
                                                  counterparty=self.party, date=date(2026, 12, 1)) | fields)
        if contract.template:
            ContractAnswer.objects.create(contract=contract, question=self.question, option=self.price,
                                          body_snapshot=self.price.body)
        return contract

    def set(self, record, **fields):
        for name, value in fields.items():
            setattr(record, name, value)
        record.save()

    def second_account(self, main=False):
        return BankAccount.objects.create(counterparty=self.party, bank_name="Второй банк", bik="044525035",
                                          account="40702810000000000035", corr_account="30101810000000000035",
                                          is_default=main)

    def gaps(self, contract=None):
        """{сторона: (чего нет, неоднозначный счёт)}."""
        contract = Contract.objects.get(pk=(contract or self.contract).pk)
        texts = [answer.text for answer in contract.answers.all()]
        sides = requisites.contract_gaps(contract.template, texts, contract.organization, contract.counterparty)
        return {side.key: (side.missing, side.bank) for side in sides}


class ContractTextTests(RequisitesWorld, TestCase):
    def setUp(self):
        self.make_world()

    def text(self):
        return build_contract_text(Contract.objects.get(pk=self.contract.pk))

    def test_tax_regime_is_not_invented(self):
        text = self.text()
        self.assertIn("Цена товара указывается без НДС.", text)
        self.assertNotIn("упрощённ", text)
        self.assertNotIn("УСН", text)

    def test_payer_keeps_the_rate(self):
        self.set(self.org, vat_payer=True, default_vat_rate="20")
        self.assertIn("указывается с учётом НДС по ставке 20%.", self.text())
        self.set(self.org, default_vat_rate="none")
        self.assertIn("указывается без НДС.", self.text())

    def test_own_wording_of_the_reason_is_kept(self):
        """Причину «без НДС» сотрудник пишет сам — «своим вариантом» пункта."""
        self.contract.answers.update(option=None, custom_text="Цена — [Ставка НДС] на основании пункта 2 статьи 346.11.")
        self.assertIn("Цена — без НДС на основании пункта 2 статьи 346.11.", self.text())

    def test_bank_account_rules(self):
        """Единственный основной → единственный счёт → ничего; первый попавшийся не берётся никогда."""
        def bank():
            values = build_values(Contract.objects.get(pk=self.contract.pk))
            row = [values[name] for name in ("Банк контрагента", "Расчётный счёт контрагента", "БИК контрагента",
                                             "Корр. счёт контрагента")]
            found = counterparty_bank(self.party)
            self.assertEqual(row[1], found.account if found else "")            # то же правило, что в ТОРГ-12
            return row
        first = [ACCOUNT["bank_name"], ACCOUNT["account"], ACCOUNT["bik"], ACCOUNT["corr_account"]]
        self.assertEqual(bank(), first)                                         # один, основной
        self.set(self.account, is_default=False)
        self.assertEqual(bank(), first)                                         # один, основной не отмечен
        second = self.second_account()
        self.assertEqual(bank(), [""] * 4)                                      # два, основного нет
        self.set(second, is_default=True)
        self.assertEqual(bank()[1], second.account)                             # основной — второй
        self.set(self.account, is_default=True)
        self.assertEqual(bank(), [""] * 4)                                      # два основных
        self.party.bank_accounts.all().delete()
        self.assertEqual(bank(), [""] * 4)

    def test_ambiguous_account_leaves_no_label_in_the_table(self):
        self.second_account(main=True)
        party = build_contract_blocks(self.contract)["parties"][1]
        self.assertEqual({label for label, _ in party["rows"]} & {"Банк", "Р/с", "БИК", "К/с"}, set())

    def test_entrepreneur_is_not_a_general_director(self):
        """«Генеральный директор» — значение поля по умолчанию, у предпринимателя такой должности нет."""
        self.set(self.org, kind=Organization.KIND_ENTREPRENEUR, inn="770000000019", signatory_basis="листа записи ЕГРИП")
        text = self.text()
        self.assertIn("в лице Индивидуального предпринимателя Придуманова Ивана Ивановича, действующего на основании "
                      "листа записи ЕГРИП", text)
        self.assertNotIn("Генеральн", text)

    def test_missing_director_is_not_invented(self):
        self.set(self.party, director_name="")
        self.assertNotIn("в лице", self.text().split("Общество «Вымысел»")[1].split("и ООО «Выдумка»")[1].split("\n")[0])
        self.assertEqual(build_contract_blocks(self.contract)["parties"][1]["signer"], "")


class GapTests(RequisitesWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_complete_contract(self):
        self.assertEqual(self.gaps(), {})

    def test_each_requisite_of_the_counterparty(self):
        for name, label in (("inn", "ИНН"), ("kpp", "КПП"), ("ogrn", "ОГРН"), ("legal_address", "юридический адрес"),
                            ("director_name", "руководитель")):
            with self.subTest(name):
                old = getattr(self.party, name)
                self.set(self.party, **{name: "  "})
                self.assertEqual(self.gaps(), {"counterparty": ([label], "")})
                self.set(self.party, **{name: old})
        for name, label in (("bik", "БИК"), ("corr_account", "корреспондентский счёт")):
            with self.subTest(name):
                self.set(self.account, **{name: ""})
                self.assertEqual(self.gaps(), {"counterparty": ([label], "")})
                self.set(self.account, **{name: ACCOUNT[name]})
        self.account.delete()
        self.assertEqual(self.gaps(), {"counterparty": (["банковский счёт"], "")})

    def test_each_requisite_of_the_organization(self):
        labels = {"inn": "ИНН", "kpp": "КПП", "ogrn": "ОГРН", "legal_address": "юридический адрес", "bank_name": "банк",
                  "bank_account": "расчётный счёт", "bik": "БИК", "corr_account": "корреспондентский счёт",
                  "director_name": "руководитель", "director_position": "должность руководителя"}
        for name, label in labels.items():
            with self.subTest(name):
                self.set(self.org, **{name: ""})
                self.assertEqual(self.gaps(), {"organization": ([label], "")})
                self.set(self.org, **{name: ORG[name]})

    def test_optional_details_are_not_demanded(self):
        self.set(self.party, phone="", email="", okpo="", full_name="", actual_address="")
        self.set(self.org, phone="", email="", okpo="", accountant_name="")
        self.assertEqual(self.gaps(), {})

    def test_entrepreneur_needs_neither_kpp_nor_director(self):
        self.set(self.party, kind=Counterparty.KIND_ENTREPRENEUR, kpp="", director_name="", inn="770000000027")
        self.assertEqual(self.gaps(), {})
        self.set(self.party, ogrn="")
        self.assertEqual(self.gaps(), {"counterparty": (["ОГРНИП"], "")})
        # форму не поменяли, но ИНН из 12 цифр — предприниматель: КПП с него не спрашиваем
        self.set(self.party, kind=Counterparty.KIND_LEGAL, ogrn="304770000000027")
        self.assertEqual(self.gaps(), {})

    def test_citizen_needs_only_an_address(self):
        self.account.delete()
        self.set(self.party, kind=Counterparty.KIND_PERSON, inn="", kpp="", ogrn="", director_name="", legal_address="")
        self.assertEqual(self.gaps(), {"counterparty": (["адрес"], "")})

    def test_our_entrepreneur(self):
        self.set(self.org, kind=Organization.KIND_ENTREPRENEUR, inn="770000000019", kpp="", director_position="")
        self.assertEqual(self.gaps(), {"organization": (["основание полномочий предпринимателя (сейчас — «Устава»)"], "")})
        self.set(self.org, signatory_basis="листа записи ЕГРИП")
        self.assertEqual(self.gaps(), {})
        self.set(self.org, director_name="")
        self.assertEqual(self.gaps(), {"organization": (["ФИО предпринимателя (поле «Руководитель»)"], "")})

    def test_ambiguous_accounts(self):
        second = self.second_account()
        self.set(self.account, is_default=False)
        self.assertEqual(self.gaps(), {"counterparty": ([], requisites.NO_MAIN)})
        self.set(self.account, is_default=True)
        self.assertEqual(self.gaps(), {})
        self.set(second, is_default=True)
        self.assertEqual(self.gaps(), {"counterparty": ([], requisites.SEVERAL_MAIN)})

    def test_only_what_the_template_prints(self):
        """Свободный шаблон без реквизитов ничего не требует; упомянутое в выбранном условии — требует."""
        for card in (self.party, self.org):
            self.set(card, inn="", director_name="", legal_address="")
        self.account.delete()
        self.set(self.template, kind=ContractTemplate.KIND_OTHER, intro="[Наша организация] и [Контрагент]", outro="")
        self.assertEqual(self.gaps(), {})
        self.contract.answers.update(option=None, custom_text="Почта — [Адрес контрагента], счёт [Расчётный счёт контрагента].")
        self.assertEqual(self.gaps(), {"counterparty": (["юридический адрес", "банковский счёт"], "")})
        self.contract.answers.update(is_skipped=True)
        self.assertEqual(self.gaps(), {})
        self.set(self.template, outro="ИНН [Наш ИНН]")
        self.assertEqual(self.gaps(), {"organization": (["ИНН"], "")})

    def test_every_checked_placeholder_exists(self):
        known = {name for _, names in PLACEHOLDER_GROUPS for name in names}
        checked = {row[2] for row in requisites._FIELDS} | {row[3] for row in requisites._FIELDS} | {
            name for row in requisites._BANK for name in row[2:]} | {"Мы в лице", "Наш руководитель", "Контрагент в лице",
                                                                     "Руководитель контрагента"}
        self.assertEqual(checked - known, set())


class NoticeTests(RequisitesWorld, TestCase):
    """Уведомление на странице договора: права, ссылки, проверка по несохранённому, ничего не записывается."""

    def setUp(self):
        self.make_world()
        self.login(roles.ROLE_MANAGER)

    def login(self, role):
        user = User.objects.create_user(f"user-{role}", password="x")
        user.groups.add(Group.objects.get(name=role))
        self.client.force_login(user)

    def note(self, html):
        found = re.search(r'id="requisites-note">(.*?)</ul>', html, re.S)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", found.group(1))).strip() if found else None

    def page(self, **query):
        return self.client.get(reverse("contract_edit", args=[self.contract.pk]), query).content.decode()

    def ask(self, **fields):
        data = {"constructor_template": self.template.pk, "template": self.template.pk, "organization": self.org.pk,
                "counterparty": self.party.pk, f"q_{self.question.pk}": self.price.pk} | fields
        response = self.client.post(reverse("contract_requisites"), data)
        self.assertEqual(response.status_code, 200)
        return self.note(response.content.decode())

    def test_complete_contract_has_no_notice(self):
        self.assertIsNone(self.note(self.page()))
        self.assertIsNone(self.ask())

    def test_notice_names_the_gap_and_opens_the_card(self):
        self.set(self.party, director_name="")
        html = self.page()
        self.assertEqual(self.note(html), "Для формирования договора заполнены не все реквизиты Контрагент «ООО «Выдумка»»: "
                                          "не указаны — руководитель. Заполнить реквизиты")
        self.assertIn(f'href="{reverse("counterparty_edit", args=[self.party.pk])}" target="_blank"', html)
        self.assertIn("Скачать PDF", html)                                  # не запрет
        for name in ("contract_pdf", "contract_docx"):
            self.assertEqual(self.client.get(reverse(name, args=[self.contract.pk])).status_code, 200)

    def test_ambiguous_account_is_explained(self):
        self.second_account(main=True)
        self.assertIn("основными отмечены несколько банковских счетов — счёт в договор не подставлен", self.note(self.page()))

    def test_card_of_the_organization_is_for_the_administrator(self):
        self.set(self.org, bik="")
        url = reverse("organization_edit", args=[self.org.pk])
        html = self.page()
        self.assertIn("Заполняет администратор", self.note(html))
        self.assertNotIn(url, html)
        self.login(roles.ROLE_ADMIN)
        self.assertIn(url, self.page())

    def test_notice_follows_the_page_and_writes_nothing(self):
        other = Counterparty.objects.create(name="ООО «Пустая карточка»")
        before = list(Contract.objects.values()), list(ContractAnswer.objects.values())
        self.assertIn("ООО «Пустая карточка»»: не указаны — ИНН, КПП, ОГРН, юридический адрес, банковский счёт, руководитель",
                      self.ask(counterparty=other.pk))
        self.assertIsNone(self.ask(counterparty=""))
        self.assertIsNone(self.ask(counterparty="9" * 9, organization="нет"))
        self.assertIsNone(self.ask(constructor_template="", template=""))
        self.assertEqual((list(Contract.objects.values()), list(ContractAnswer.objects.values())), before)

    def test_unsaved_wording_is_checked(self):
        self.set(self.template, kind=ContractTemplate.KIND_OTHER, intro="", outro="")
        self.set(self.party, legal_address="")
        self.assertIsNone(self.ask())
        custom = {f"q_{self.question.pk}": "custom", f"custom_{self.question.pk}": "Доставка: [Адрес контрагента]"}
        self.assertIn("юридический адрес", self.ask(**custom))

    def test_new_contract_from_the_card(self):
        self.set(self.party, director_name="")
        html = self.client.get(reverse("contract_create"), {"partner": self.party.pk, "template": self.template.pk}).content.decode()
        self.assertIn("руководитель", self.note(html))

    def test_notice_after_a_failed_save_is_about_what_was_sent(self):
        other = Counterparty.objects.create(name="ООО «Пустая карточка»")
        response = self.client.post(reverse("contract_edit", args=[self.contract.pk]), {
            "constructor_template": self.template.pk, "template": self.template.pk, "organization": self.org.pk,
            "counterparty": other.pk, "date": "", "number": "7", f"q_{self.question.pk}": self.price.pk})
        html = response.content.decode()
        self.assertIn("Договор не сохранён", html)
        self.assertIn("«ООО «Пустая карточка»»", self.note(html))

    def test_access(self):
        self.login(roles.ROLE_STOREKEEPER)
        self.assertNotEqual(self.client.post(reverse("contract_requisites")).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.post(reverse("contract_requisites")).status_code, 302)
        self.login(roles.ROLE_ACCOUNTANT)
        self.assertEqual(self.client.get(reverse("contract_requisites")).status_code, 405)

    def test_signed_copy_is_not_confused_with_the_text(self):
        self.assertNotIn("preview-not-signed", self.page())
        Contract.objects.filter(pk=self.contract.pk).update(scan="contracts/вымышленный.pdf")
        self.assertIn("preview-not-signed", self.page())
