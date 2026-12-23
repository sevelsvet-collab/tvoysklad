"""Уведомление о незаполненных реквизитах договора в настоящем браузере (Chromium, Playwright).

Главное: «Заполнить реквизиты» открывает карточку в окне поверх договора, и всё, что заполнено на странице, — поля,
выбранные условия, свой текст, место прокрутки — остаётся на месте, а уведомление обновляется само.
Условия запуска — как в documents.tests_browser_product_create (tag browser).
"""
from django.urls import reverse

from apps.partners.models import BankAccount, Contract, Counterparty
from apps.partners.tests_browser_contract_form import ContractBrowserWorld
from apps.partners.tests_contract_form import nonstandard_answers
from apps.partners.tests_contract_requisites import ACCOUNT, ORG, PARTY


class RequisitesBrowserTests(ContractBrowserWorld):
    def setUp(self):
        super().setUp()
        for name, value in ORG.items():
            setattr(self.org, name, value)
        self.org.save()
        for name, value in PARTY.items():
            setattr(self.party, name, value)
        self.party.director_name = ""
        self.party.save()
        BankAccount.objects.create(counterparty=self.party, is_default=True, **ACCOUNT)

    def note(self):
        return self.page.locator("#requisites-note")

    def choose_party(self):
        """Выбор контрагента подсказкой — как это делает сотрудник."""
        field = self.page.locator(".ac", has=self.page.locator('input[name="counterparty"]')).locator(".ac-input")
        field.fill(self.party.name)
        self.page.locator(".ac-menu .ac-item, .ac-list .ac-item", has_text=self.party.name).first.click()

    def card(self):
        return self.page.frame_locator("#entityModal .entity-frame")

    def test_card_is_filled_without_losing_the_contract(self):
        picks = nonstandard_answers(self.supply)
        self.open("contract_create")
        self.fill_main(place="Вымышленск", number="17-А", amount="1500.50")
        self.choose_party()
        self.note().get_by_text("не указаны — руководитель").wait_for()
        self.answer(picks)
        self.note().scroll_into_view_if_needed()
        place = self.page.evaluate("window.scrollY")

        self.note().get_by_role("link", name="Заполнить реквизиты").click()
        self.card().locator("[name=director_name]").fill("Несуществующая Анна Ивановна")
        self.card().locator("button[type=submit]", has_text="Сохранить").first.click()
        self.card().get_by_text("Контрагент сохранён").wait_for()
        self.assertEqual(self.document_posts and [url for url in self.document_posts if "contracts" in url], [])
        self.page.locator("#entityModal .btn-close").click()
        self.note().wait_for(state="detached")                          # всё заполнено — уведомление ушло само

        self.assertEqual(Counterparty.objects.get(pk=self.party.pk).director_name, "Несуществующая Анна Ивановна")
        self.assertAnswers(picks)
        for name, value in (("place", "Вымышленск"), ("number", "17-А"), ("amount", "1500.50")):
            self.assertEqual(self.page.locator(f"#id_{name}").input_value(), value)
        self.assertLessEqual(self.page.evaluate("window.scrollY"), place)       # страница не ушла вниз и не перезагрузилась
        self.assertEqual(Contract.objects.count(), 0)

        self.save()                                                      # и договор сохраняется с этими условиями
        contract = Contract.objects.get()
        self.assertEqual((contract.number, contract.place), ("17-А", "Вымышленск"))
        self.assertAnswers(picks)
        self.assertEqual(self.note().count(), 0)

    def test_closing_the_card_changes_nothing(self):
        self.open("contract_create")
        self.choose_party()
        self.note().wait_for()
        self.page.locator("#id_place").fill("Вымышленск")
        self.note().get_by_role("link", name="Заполнить реквизиты").click()
        self.card().locator("[name=director_name]").fill("Не сохранено")
        self.page.locator("#entityModal .btn-close").click()
        self.page.locator(".modal-backdrop").wait_for(state="detached")
        self.note().get_by_text("руководитель").wait_for()
        self.assertEqual(self.page.locator("#id_place").input_value(), "Вымышленск")
        self.assertEqual(Counterparty.objects.get(pk=self.party.pk).director_name, "")

    def test_notice_follows_the_chosen_wording_and_kind(self):
        """Короткий договор реквизитов не печатает — пока в условие не вписали адрес контрагента."""
        Counterparty.objects.filter(pk=self.party.pk).update(legal_address="")
        self.open("contract_create")
        self.choose_party()
        self.note().get_by_text("юридический адрес").wait_for()
        self.switch_to(self.small)
        self.processed(self.small)
        self.note().wait_for(state="detached")
        question = self.small.questions.get()
        self.page.locator(f"#custom{question.pk}").check()
        self.page.locator(f"#ctext{question.pk}").fill("Письма — [Адрес контрагента]")
        self.page.locator("#id_place").click()                           # уход из поля
        self.note().get_by_text("не указаны — юридический адрес").wait_for()

    def test_lost_connection_keeps_the_notice_and_the_page(self):
        self.open("contract_create")
        self.choose_party()
        self.note().wait_for()
        self.context.route("**/contracts/requisites/", lambda route: route.abort())
        with self.page.expect_event("requestfailed"):
            self.page.locator("#id_organization").dispatch_event("change")
        self.assertTrue(self.note().is_visible())

    def test_phone(self):
        contract = Contract.objects.create(template=self.supply, organization=self.org, counterparty=self.party, number="5",
                                           date="2026-12-01")
        self.open("contract_edit", contract.pk)
        self.page.set_viewport_size({"width": 375, "height": 800})
        self.assertTrue(self.note().is_visible())
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 375)
        self.assertIn(reverse("counterparty_edit", args=[self.party.pk]),
                      self.note().get_by_role("link").get_attribute("href"))
