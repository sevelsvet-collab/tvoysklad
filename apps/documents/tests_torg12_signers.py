"""ОКПО и подписанты ТОРГ-12 в карточке организации: проверка кода, сохранение, печать, миграция.

Все поля необязательные: у организации без них печать и прежние настройки не меняются. Картинка подписи —
подпись руководителя, в строке другого лица она не ставится.
"""
import re
import shutil
import tempfile

from django.contrib.auth.models import Group
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings, tag
from django.urls import reverse

from apps.core import roles
from apps.core.forms import OrganizationForm, okpo_problem
from apps.core.models import Organization
from apps.finance.models import Account, Payment

from . import views
from .tests_browser_product_create import BrowserWorld
from .tests_sales_receipt import DAY
from .tests_torg12_form import Torg12World
from .tests_torg12_pages import _png
from .torg12 import signers

SIGNERS = ("release_allowed_name", "release_allowed_position", "released_by_name", "released_by_position")


def card_data(**extra):
    return {"name": "ООО «Пример»", "inn": "7712345678", "kpp": "771201001", "director_position": "Директор",
            "director_name": "Иванов И. И.", "default_vat_rate": "20", "vat_payer": "on", "is_active": "on", **extra}


class OkpoTests(TestCase):
    def test_codes(self):
        """(ОКПО, ИНН, принят ли): длина — по виду владельца, а его видно по ИНН."""
        for okpo, inn, accepted in (
                ("", "7712345678", True), ("00123456", "7712345678", True), ("12345678901234", "7712345678", True),
                ("0012345678", "770000000001", True), ("00123456", "", True), ("0012345678", "", True),
                ("7712345678", "7712345678", False), ("770000000001", "770000000001", False),
                ("771201001", "7712345678", False), ("00123456", "770000000001", False),
                ("0012345678", "7712345678", False), ("1234567", "", False), ("0012345А", "", False),
                ("٠٠١٢٣٤٥٦", "", False)):
            with self.subTest(okpo=okpo, inn=inn):
                self.assertEqual(okpo_problem(okpo, inn) == "", accepted)

    def test_form_keeps_leading_zeros_and_drops_spaces(self):
        form = OrganizationForm(card_data(okpo=" 00 123 456 "))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(Organization.objects.get(pk=form.save().pk).okpo, "00123456")

    def test_form_refuses_inn_as_okpo(self):
        form = OrganizationForm(card_data(okpo="7712345678"))
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), ["okpo"])

    def test_nothing_is_required(self):
        form = OrganizationForm(card_data())
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        self.assertEqual([getattr(saved, name) for name in ("okpo", *SIGNERS)], [""] * 5)

    def test_position_without_name_is_an_error_only_for_the_one_who_allows(self):
        form = OrganizationForm(card_data(release_allowed_position="Коммерческий директор"))
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), ["release_allowed_name"])
        self.assertTrue(OrganizationForm(card_data(released_by_position="Кладовщик")).is_valid())


class CardPageTests(Torg12World):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user(roles.ROLE_ADMIN))

    def test_card_shows_every_field_once(self):
        """Прежний отбор «имя содержится в списке» выводил «Краткое наименование» трижды."""
        for url in (reverse("organization_create"), reverse("organization_edit", args=[self.org.pk]) + "?embed=1"):
            page = self.client.get(url).content.decode()
            for name in OrganizationForm.Meta.fields:
                with self.subTest(url=url, field=name):
                    self.assertEqual(page.count(f' name="{name}"'), 1)

    def test_saving_new_fields_keeps_the_rest_of_the_card(self):
        before = Organization.objects.filter(pk=self.org.pk).values().get()
        form = OrganizationForm(instance=self.org)
        data = {name: value for name, value in form.initial.items() if value not in (None, "") and value is not False}
        new = {"okpo": "00123456", "release_allowed_name": "Сидоров С. С.",
               "release_allowed_position": "Коммерческий директор", "released_by_name": "Кузнецов К. К.",
               "released_by_position": "Кладовщик"}
        response = self.client.post(reverse("organization_edit", args=[self.org.pk]), {**data, **new})
        self.assertRedirects(response, reverse("organization_list"))
        self.assertEqual(Organization.objects.filter(pk=self.org.pk).values().get(), {**before, **new})

    def test_only_admin_opens_the_card(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(reverse("organization_edit", args=[self.org.pk])).status_code, 403)


class SignersPrintTests(Torg12World):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        self.org.signature.save("signature.png", _png(300, 120, lambda d: d.line(
            [(10, 100), (290, 20)], fill="blue", width=6)))

    def set(self, **values):
        Organization.objects.filter(pk=self.org.pk).update(**values)

    def allowed(self):
        """(должность, ФИО, есть ли картинка подписи) строки «Отпуск груза разрешил»."""
        page = self.print_html(self.control())
        cell = page.split('t12-allowed-sign"', 1)[1].split("</td>", 1)[0]
        self.assertEqual(page.count("<img"), cell.count("<img"), "картинка подписи — в чужой строке")
        return self.field(page, "allowed-position"), self.field(page, "allowed-name"), "<img" in cell

    def test_director_by_default(self):
        self.assertEqual(self.allowed(), ("Генеральный директор", "Иванов И.И.", True))

    def test_other_person_signs_without_directors_picture(self):
        self.set(release_allowed_name="Сидоров С. С.", release_allowed_position="Коммерческий директор")
        self.assertEqual(self.allowed(), ("Коммерческий директор", "Сидоров С. С.", False))

    def test_other_person_without_position_does_not_get_directors_one(self):
        self.set(release_allowed_name="Сидоров С. С.")
        self.assertEqual(self.allowed(), ("", "Сидоров С. С.", False))

    def test_same_person_written_with_spaces_keeps_the_picture(self):
        self.set(release_allowed_name="иванов И. И.")
        self.assertEqual(self.allowed(), ("Генеральный директор", "Иванов И.И.", True))

    def test_pictures_belong_to_the_organization_of_the_document(self):
        """Подпись и печать — только своей организации; нет картинок — нет и чужих."""
        pictures = {}
        for name, color in (("Вторая", "red"), ("Третья", "green")):
            org = Organization.objects.create(name=name, director_name="Орлов О. О.")
            org.signature.save(f"{color}.png", _png(300, 120, lambda d: d.line([(10, 20), (290, 100)], fill=color, width=6)))
            org.stamp.save(f"stamp-{color}.png", _png(300, 300, lambda d: d.ellipse([5, 5, 295, 295], outline=color)))
            pictures[org] = {views._image_data_uri(org.signature), views._image_data_uri(org.stamp)}
        bare = Organization.objects.create(name="Без картинок", director_name="Соколов С. С.")
        pictures[bare] = set()
        pictures[self.org] = {views._image_data_uri(self.org.signature)}        # подпись есть, печати нет
        for org, own in pictures.items():
            with self.subTest(org.name):
                page = self.print_html(self.control(organization=org))
                self.assertEqual(set(re.findall(r'<img src="([^"]+)"', page)), own)

    def test_similar_name_is_not_the_same_person(self):
        self.set(release_allowed_name="Иванов И.П.")
        self.assertEqual(self.allowed()[1:], ("Иванов И.П.", False))

    def test_released_by_default_from_the_card(self):
        self.set(released_by_name="Кузнецов К. К.", released_by_position="Кладовщик")
        page = self.print_html(self.control())
        self.assertEqual((self.field(page, "released-position"), self.field(page, "released-name")),
                         ("Кладовщик", "Кузнецов К. К."))
        self.assertEqual(self.field(page, "accountant-name"), "Петрова А.А.")

    def test_accountant_is_never_filled_from_the_director(self):
        self.set(accountant_name="", kind=Organization.KIND_ENTREPRENEUR)
        self.org.refresh_from_db()
        self.assertEqual(signers(self.org)["accountant"]["name"], "")

    def test_okpo_is_printed_for_sender_and_supplier(self):
        self.set(okpo="00123456")
        page = self.print_html(self.control())
        self.assertEqual([self.field(page, f"{name}-okpo") for name in ("sender", "supplier")], ["00123456"] * 2)

    def test_signers_fit_their_lines(self):
        self.set(okpo="12345678901234", release_allowed_name="Константинопольский А. В.",
                 release_allowed_position="Заместитель генерального директора", released_by_name="Кузнецов К. К.",
                 released_by_position="Заведующий складом готовой продукции")
        for wide in (False, True):
            with self.subTest(wide=wide):
                sheets = self.sheets(self.control(invoice=self.invoice), wide=wide)
                self.assertEqual(len(sheets), 1)
                self.assertEqual(sum(cell.text == "12345678901234" for sheet in sheets for cell in sheet.cells()), 2)
                self.assert_clean(sheets)

    def test_cash_order_prints_the_same_okpo(self):
        """Поле «по ОКПО» в приходном ордере было всегда: теперь у организации есть откуда его взять."""
        account = Account.objects.create(organization=self.org, name="Касса", kind=Account.KIND_CASH)
        payment = Payment.objects.create(organization=self.org, account=account, counterparty=self.customer, date=DAY,
                                         kind=Payment.KIND_IN, amount=100)
        self.client.force_login(self.user(roles.ROLE_ACCOUNTANT))
        url = reverse("print_payment_cash_order", args=[payment.pk])
        cell = '<td>по ОКПО</td><td class="center">%s</td>'
        self.assertContains(self.client.get(url, {"fmt": "html"}), cell % "", html=False)
        self.set(okpo="00123456")
        self.assertContains(self.client.get(url, {"fmt": "html"}), cell % "00123456", html=False)


class MigrationTests(TransactionTestCase):
    """Поля добавляются пустыми; откат убирает только их."""

    BEFORE, AFTER = [("core", "0007_return_context")], [("core", "0008_organization_okpo_signers")]

    def migrate(self, target):
        MigrationExecutor(connection).migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps.get_model("core", "Organization")

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_cards_survive_forward_and_back(self):
        old = self.migrate(self.BEFORE)
        old.objects.create(name="ООО «Прежняя»", inn="7712345678", director_name="Иванов И. И.", accountant_name="Петрова",
                           signature="signatures/a.png")
        before = list(old.objects.values())
        new = self.migrate(self.AFTER)
        self.assertEqual(list(new.objects.values()), [{**before[0], "okpo": "", **dict.fromkeys(SIGNERS, "")}])
        new.objects.update(okpo="00123456")
        self.assertEqual(list(self.migrate(self.BEFORE).objects.values()), before)


@tag("browser")
class CardBrowserTests(BrowserWorld):
    def test_admin_fills_okpo_and_signers(self):
        # живой сервер очищает базу между тестами вместе с группами из миграций
        self.user.groups.set([Group.objects.get_or_create(name=roles.ROLE_ADMIN)[0]])
        self.open("organization_edit", self.org.pk)
        page = self.page
        page.fill("[name=inn]", "7712345678")
        page.fill("[name=okpo]", "7712345678")
        page.get_by_role("button", name="Сохранить").click()
        page.get_by_text("У организации в коде ОКПО 8 цифр").wait_for()
        page.fill("[name=okpo]", "00123456")
        page.fill("[name=released_by_name]", "Кузнецов К. К.")
        page.fill("[name=released_by_position]", "Кладовщик")
        page.get_by_role("button", name="Сохранить").click()
        page.get_by_text("Организация сохранена").wait_for()
        self.org.refresh_from_db()
        self.assertEqual((self.org.okpo, self.org.released_by_name, self.org.released_by_position),
                         ("00123456", "Кузнецов К. К.", "Кладовщик"))
