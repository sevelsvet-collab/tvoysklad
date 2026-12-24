"""Основание в ТОРГ-12 (п. 5 пакета «Удобство работы с документами»; режим «Не печатать» — этап 6).

Автоматическое основание — счёт-основание, как печаталось всегда; ручное — текст из окна
«Основание в ТОРГ-12» карточки отгрузки; «Не печатать» — поле «Основание» пустое, даже если у
отгрузки есть счёт (Shipment.torg12_basis_blank). Ручное хранится отдельно (Shipment.torg12_basis) и
записывается без перепроведения: связь со счётом, строки, суммы, проведение и движения
остаются прежними, и у проведённой отгрузки тоже. Права — те же, что у карточки.
"""
import datetime
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.constants import DOC_POSTED
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty
from apps.purchases.models import Receipt

from .forms import Torg12BasisForm
from .models import Invoice, Shipment

User = get_user_model()
DAY = datetime.date(2026, 12, 3)
AUTO_ROW = '<td colspan="2" class="fill t12-basis">Счёт № 00057 от 03.12.2026</td>'
OPEN_ON_LOAD = 'aria-hidden="true" data-show-on-load>'
BASIS = "Договор поставки № 12/П от 01.11.2026, спецификация № 3"


def rows(table, where="", params=()):
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {table} {where} ORDER BY id", params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


class BasisWorld:
    def setUp(self):
        self.unit = Unit.objects.create(name="шт", okei_code="796")
        self.org = Organization.objects.create(name='ООО "Пример"', inn="7712345678", is_default=True)
        self.wh = Warehouse.objects.create(name="Основной", is_default=True)
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_BOTH)
        self.product = Product.objects.create(name="Товар", unit=self.unit)
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.customer,
                                         date=DAY - datetime.timedelta(days=1))
        receipt.lines.create(product=self.product, quantity=100, price=100)
        receipt.post()
        self.invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                              number="00057", date=DAY)
        self.invoice.lines.create(product=self.product, quantity=6, price=150, vat_rate="20")
        self.shipment = self.make_shipment(invoice=self.invoice, number="00009")
        self.user = self.login(roles.ROLE_MANAGER, "m")

    def make_shipment(self, post=True, **fields):
        shipment = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer,
                                           date=DAY, **fields)
        shipment.lines.create(product=self.product, quantity=6, price=150, vat_rate="20")
        if post:
            shipment.post()
        return shipment

    def login(self, role, name):
        user = User.objects.create_user(name, password="pass12345")
        user.groups.add(Group.objects.get(name=role))
        self.client.force_login(user)
        return user

    # ----- действия и просмотр

    def card_url(self, shipment=None, query=""):
        return reverse("shipment_edit", args=[(shipment or self.shipment).pk]) + query

    def save_basis(self, text=None, mode="manual", action="torg12_basis", shipment=None, query="", **extra):
        data = {"form_name": "torg12_basis", "action": action, "basis-mode": mode, **extra}
        if text is not None:
            data["basis-text"] = text
        return self.client.post(self.card_url(shipment, query), data)

    def torg12(self, shipment=None, **params):
        return self.client.get(reverse("print_shipment_torg12", args=[(shipment or self.shipment).pk]),
                               {"fmt": "html", **params})

    def basis_row(self, shipment=None):
        """Основание в печатной форме ТОРГ-12; None — не напечатано: поле бланка есть, но оно пустое."""
        html = self.torg12(shipment).content.decode()
        cell = html.split("Основание:</td>", 1)[1].split("</td>", 1)[0]
        return cell.split(">", 1)[1] or None

    def stored(self, shipment=None):
        return Shipment.objects.get(pk=(shipment or self.shipment).pk).torg12_basis

    def blank(self, shipment=None):
        return Shipment.objects.get(pk=(shipment or self.shipment).pk).torg12_basis_blank

    def snapshot(self):
        """Всё, что не должно меняться от основания: отгрузка (кроме основания), её строки,
        движения, остатки, счёт и его строки — строками базы, с id."""
        shipment = rows("sales_shipment", "WHERE id = %s", [self.shipment.pk])
        for row in shipment:
            row.pop("torg12_basis")
            row.pop("torg12_basis_blank")
        return {
            "shipment": shipment,
            "lines": rows("sales_shipmentline", "WHERE shipment_id = %s", [self.shipment.pk]),
            "movements": rows("inventory_stockmovement"),
            "balances": rows("inventory_stockbalance"),
            "invoice": rows("sales_invoice"),
            "invoice_lines": rows("sales_invoiceline"),
        }


class AutomaticBasisTests(BasisWorld, TestCase):
    def test_existing_shipment_prints_invoice_as_before(self):
        self.assertIsNone(self.stored())
        self.assertContains(self.torg12(), AUTO_ROW, html=False)
        self.assertEqual(self.shipment.torg12_basis_print, "Счёт № 00057 от 03.12.2026")

    def test_shipment_without_invoice_prints_no_basis(self):
        alone = self.make_shipment(number="00010")
        self.assertIsNone(self.basis_row(alone))
        self.assertEqual(alone.torg12_basis_print, "")

    def test_card_shows_automatic_basis(self):
        response = self.client.get(self.card_url())
        self.assertContains(response, "Основание в ТОРГ-12:")
        self.assertContains(response, "автоматически, по счёту")
        self.assertContains(response, '<b>Счёт № 00057 от 03.12.2026</b>', html=False)
        self.assertContains(response, 'id="basis-mode-auto" value="auto" checked', html=False)
        self.assertNotContains(response, "Вернуть автоматическое")
        self.assertNotContains(response, OPEN_ON_LOAD, html=False)

    def test_card_without_invoice_says_basis_is_not_printed(self):
        alone = self.make_shipment(number="00010")
        response = self.client.get(self.card_url(alone))
        self.assertContains(response, "не печатается — отгрузка без счёта")

    def test_act_and_upd_keep_invoice(self):
        """Ручное основание — только для ТОРГ-12: Акт и УПД печатают счёт, как и раньше."""
        self.save_basis(BASIS)
        for name in ("print_shipment_act", "print_shipment_upd"):
            html = self.client.get(reverse(name, args=[self.shipment.pk]), {"fmt": "html"}).content.decode()
            self.assertIn("Счёт № 00057 от 03.12.2026", html, name)
            self.assertNotIn("Договор поставки", html, name)


class ManualBasisTests(BasisWorld, TestCase):
    def test_manual_basis_is_saved_and_printed(self):
        response = self.save_basis(BASIS)
        self.assertRedirects(response, self.card_url(), fetch_redirect_response=False)
        self.assertEqual(self.stored(), BASIS)
        self.assertEqual(self.basis_row(), BASIS)
        self.assertNotContains(self.torg12(), "Счёт № 00057")

        card = self.client.get(self.card_url())
        self.assertContains(card, "Основание в ТОРГ-12 сохранено")
        self.assertContains(card, ">вручную</span>", html=False)
        self.assertContains(card, 'id="basis-mode-manual" value="manual" checked', html=False)
        self.assertContains(card, f"\n{BASIS}</textarea>", html=False)
        self.assertContains(card, "Вернуть автоматическое")

    def test_manual_basis_without_invoice(self):
        alone = self.make_shipment(number="00010")
        self.save_basis("Заказ покупателя № 4", shipment=alone)
        self.assertEqual(self.basis_row(alone), "Заказ покупателя № 4")

    def test_manual_basis_in_pdf(self):
        """PDF (просмотр и скачивание) строится из того же шаблона — текст основания в нём."""
        try:
            from pypdf import PdfReader
        except ImportError:
            self.skipTest("pypdf не установлен — текст PDF не извлечь")
        import io

        self.save_basis("Договор № 77 от 01.12.2026")
        for params in ({}, {"download": "1"}):
            response = self.client.get(reverse("print_shipment_torg12", args=[self.shipment.pk]), params)
            self.assertEqual(response["Content-Type"], "application/pdf")
            text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages)
            self.assertIn("Договор № 77 от 01.12.2026", " ".join(text.split()))
            self.assertNotIn("Счёт № 00057", text)

    def test_return_to_automatic_by_button(self):
        self.save_basis(BASIS)
        response = self.save_basis(action="torg12_basis_auto", mode="manual", text=BASIS)
        self.assertRedirects(response, self.card_url(), fetch_redirect_response=False)
        self.assertIsNone(self.stored())
        self.assertContains(self.torg12(), AUTO_ROW, html=False)
        card = self.client.get(self.card_url())
        self.assertContains(card, "снова автоматическое: «Счёт № 00057 от 03.12.2026»")
        self.assertNotContains(card, "Вернуть автоматическое")

    def test_return_to_automatic_by_choice(self):
        self.save_basis(BASIS)
        self.save_basis(mode="auto", text=BASIS)          # текст в окне остался — выбран «Автоматически»
        self.assertIsNone(self.stored())
        self.assertContains(self.torg12(), AUTO_ROW, html=False)

    def test_return_to_automatic_without_invoice(self):
        alone = self.make_shipment(number="00010")
        self.save_basis("Заказ № 4", shipment=alone)
        self.save_basis(action="torg12_basis_auto", shipment=alone)
        self.assertIsNone(self.stored(alone))
        self.assertIsNone(self.basis_row(alone))
        self.assertContains(self.client.get(self.card_url(alone)), "отгрузка без счёта, поле останется пустым")

    def test_unicode_line_breaks_and_html_like_text(self):
        text = "Договор «Ёлка» № 7/Б — ✓ 日本\r\n  Спецификация <b>1</b> & \"2\" <script>x()</script>  \r\n\r\n\tприложение 3"
        self.save_basis(text)
        expected = "Договор «Ёлка» № 7/Б — ✓ 日本\nСпецификация <b>1</b> & \"2\" <script>x()</script>\nприложение 3"
        self.assertEqual(self.stored(), expected)
        self.assertEqual(self.basis_row(), "Договор «Ёлка» № 7/Б — ✓ 日本<br>Спецификация &lt;b&gt;1&lt;/b&gt; &amp; "
                                           "&quot;2&quot; &lt;script&gt;x()&lt;/script&gt;<br>приложение 3")
        card = self.client.get(self.card_url()).content.decode()
        self.assertNotIn("<script>x()", card)
        self.assertIn("&lt;script&gt;x()&lt;/script&gt;", card)

    def test_control_and_invisible_characters_are_dropped(self):
        self.save_basis("Договор‮ № 5​\x07 от 01.12.2026 стр. 2")
        self.assertEqual(self.stored(), "Договор № 5 от 01.12.2026 стр. 2")

    def test_main_save_keeps_manual_basis(self):
        """Основание не входит в форму документа: «Сохранить» отгрузки его не трогает."""
        from apps.inventory.tests_consistency import ConsistencyBase

        self.save_basis(BASIS)
        data = ConsistencyBase.form_data(self, self.shipment, "customer", comment="правка")
        response = self.client.post(self.card_url(), data)
        self.assertEqual(response.status_code, 302)
        shipment = Shipment.objects.get(pk=self.shipment.pk)
        self.assertEqual(shipment.comment, "правка")
        self.assertEqual(shipment.torg12_basis, BASIS)

    def test_return_place_is_kept(self):
        """Карточка, открытая из списка, после сохранения основания закрывается туда же."""
        query = "?" + urlencode({"back": f"list@{self.shipment.pk}?q=00009"})
        response = self.save_basis(BASIS, query=query)
        self.assertRedirects(response, self.card_url(query=query), fetch_redirect_response=False)
        response = self.save_basis("", query=query)
        self.assertIn("q=00009", response.context["close_url"])


class BlankBasisTests(BasisWorld, TestCase):
    """«Не печатать»: поле «Основание» пустое, даже если у отгрузки есть счёт."""

    def test_blank_is_saved_and_nothing_is_printed(self):
        response = self.save_basis(mode="blank", text="")
        self.assertRedirects(response, self.card_url(), fetch_redirect_response=False)
        self.assertEqual((self.stored(), self.blank()), (None, True))
        self.assertIsNone(self.basis_row())                                 # счёт есть, поле пустое
        self.assertEqual(Shipment.objects.get(pk=self.shipment.pk).torg12_basis_print, "")
        card = self.client.get(self.card_url())
        self.assertContains(card, "Основание в ТОРГ-12 не печатается — поле останется пустым, даже если у отгрузки "
                                  "есть счёт")
        self.assertContains(card, ">задано: не печатать</span>", html=False)
        self.assertContains(card, 'id="basis-mode-blank" value="blank" checked', html=False)
        self.assertNotContains(card, 'id="basis-mode-auto" value="auto" checked', html=False)
        self.assertContains(card, "Вернуть автоматическое")

    def test_text_left_in_window_is_not_saved_with_blank(self):
        self.save_basis(BASIS)
        self.save_basis(mode="blank", text=BASIS)
        self.assertEqual((self.stored(), self.blank()), (None, True))
        self.assertIsNone(self.basis_row())

    def test_from_blank_to_manual_and_back_to_automatic(self):
        self.save_basis(mode="blank")
        self.save_basis(BASIS)
        self.assertEqual((self.stored(), self.blank(), self.basis_row()), (BASIS, False, BASIS))
        self.save_basis(mode="blank")
        self.save_basis(action="torg12_basis_auto")
        self.assertEqual((self.stored(), self.blank()), (None, False))
        self.assertContains(self.torg12(), AUTO_ROW, html=False)

    def test_blank_by_auto_choice_returns_to_automatic(self):
        self.save_basis(mode="blank")
        self.save_basis(mode="auto")
        self.assertEqual((self.stored(), self.blank()), (None, False))
        self.assertContains(self.torg12(), AUTO_ROW, html=False)

    def test_blank_of_posted_shipment_changes_nothing_else(self):
        before = self.snapshot()
        self.save_basis(mode="blank")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(Shipment.objects.get(pk=self.shipment.pk).status, DOC_POSTED)

    def test_database_rejects_blank_with_text(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Shipment.objects.filter(pk=self.shipment.pk).update(torg12_basis=BASIS, torg12_basis_blank=True)

    def test_storekeeper_may_choose_blank_accountant_may_not(self):
        self.login(roles.ROLE_ACCOUNTANT, "a")
        self.assertEqual(self.save_basis(mode="blank").status_code, 403)
        self.assertFalse(self.blank())
        self.login(roles.ROLE_STOREKEEPER, "s")
        self.assertEqual(self.save_basis(mode="blank").status_code, 302)
        self.assertTrue(self.blank())


class ValidationTests(BasisWorld, TestCase):
    def assert_rejected(self, response, entered, error, before):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Основание в ТОРГ-12 не сохранено")
        self.assertContains(response, error)
        self.assertContains(response, OPEN_ON_LOAD, html=False)     # окно открыто с ошибкой
        self.assertContains(response, 'id="basis-mode-manual" value="manual" checked', html=False)
        self.assertIn(f"\n{entered}</textarea>", response.content.decode())      # введённое не пропало
        self.assertEqual(self.stored(), before)
        # форма документа — как в базе, без ошибок: основание отправлялось отдельно
        self.assertFalse(response.context["form"].is_bound)
        self.assertFalse(response.context["formset"].is_bound)

    def test_empty_manual_basis_is_rejected(self):
        for entered in ("", "   ", " \r\n\t \r\n ", "​‮"):
            with self.subTest(entered=entered):
                response = self.save_basis(entered)
                self.assert_rejected(response, entered, "пустое основание не сохраняется", None)

    def test_empty_text_does_not_replace_saved_manual_basis(self):
        self.save_basis(BASIS)
        response = self.save_basis("  ")
        self.assert_rejected(response, "  ", "пустое основание не сохраняется", BASIS)

    def test_missing_text_field(self):
        response = self.save_basis(None)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "пустое основание не сохраняется")
        self.assertIsNone(self.stored())

    def test_length_limit(self):
        longest = "Д" * Torg12BasisForm.MAX_LENGTH
        response = self.save_basis(longest + "1")
        self.assert_rejected(response, longest + "1", "Не длиннее 300 знаков (сейчас 301)", None)
        self.save_basis(longest)
        self.assertEqual(self.stored(), longest)

    def test_lines_limit(self):
        six = "\r\n".join(f"строка {n}" for n in range(1, 7))
        response = self.save_basis(six)
        self.assert_rejected(response, six, "Не больше 5 строк", None)
        five = "\r\n".join(f"строка {n}" for n in range(1, 6))
        self.save_basis(five)
        self.assertEqual(self.stored().count("\n"), 4)

    def test_null_character_is_rejected(self):
        response = self.save_basis("Договор\x00 1")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.stored())

    def test_unknown_mode_is_rejected(self):
        response = self.save_basis(BASIS, mode="other")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Основание в ТОРГ-12 не сохранено")
        self.assertIsNone(self.stored())

    def test_database_rejects_empty_manual_basis(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Shipment.objects.filter(pk=self.shipment.pk).update(torg12_basis="")


class PostedShipmentTests(BasisWorld, TestCase):
    def test_basis_of_posted_shipment_changes_nothing_else(self):
        self.assertEqual(self.shipment.status, DOC_POSTED)
        before = self.snapshot()
        self.assertTrue(before["movements"])
        self.save_basis(BASIS)
        self.assertEqual(self.stored(), BASIS)
        self.assertEqual(self.snapshot(), before)
        self.save_basis(action="torg12_basis_auto")
        self.assertIsNone(self.stored())
        self.assertEqual(self.snapshot(), before)

    def test_no_reposting(self):
        from unittest import mock

        with mock.patch.object(Shipment, "post", side_effect=AssertionError("перепроведение")), \
                mock.patch.object(Shipment, "editing", side_effect=AssertionError("правка документа")):
            response = self.save_basis(BASIS)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.stored(), BASIS)

    def test_draft_shipment_stays_draft(self):
        draft = self.make_shipment(number="00012", post=False)
        self.save_basis(BASIS, shipment=draft)
        draft.refresh_from_db()
        self.assertEqual(draft.torg12_basis, BASIS)
        self.assertNotEqual(draft.status, DOC_POSTED)
        self.assertFalse(rows("inventory_stockmovement", "WHERE doc_type = %s AND doc_id = %s",
                              ["shipment", draft.pk]))


class RightsTests(BasisWorld, TestCase):
    def test_storekeeper_may_change_basis(self):
        self.login(roles.ROLE_STOREKEEPER, "s")
        self.assertEqual(self.save_basis(BASIS).status_code, 302)
        self.assertEqual(self.stored(), BASIS)

    def test_roles_without_shipments_may_not(self):
        for role in (roles.ROLE_ACCOUNTANT,):
            with self.subTest(role=role):
                self.login(role, f"u-{role}")
                self.assertEqual(self.save_basis(BASIS).status_code, 403)
                self.assertEqual(self.save_basis(action="torg12_basis_auto").status_code, 403)
                self.assertIsNone(self.stored())

    def test_anonymous_is_sent_to_login(self):
        self.client.logout()
        response = self.save_basis(BASIS)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assertIsNone(self.stored())


class MigrationTests(TransactionTestCase):
    """Отгрузки, записанные до поля основания, после миграции печатаются по-прежнему."""

    BEFORE = [("sales", "0009_line_base_manager")]
    AFTER = [("sales", "0010_shipment_torg12_basis")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_old_shipments_keep_automatic_basis(self):
        old = self.migrate(self.BEFORE)
        org = old.get_model("core", "Organization").objects.create(name="Орг")
        wh = old.get_model("core", "Warehouse").objects.create(name="Склад")
        party = old.get_model("partners", "Counterparty").objects.create(name="Покупатель")
        invoice = old.get_model("sales", "Invoice").objects.create(
            organization=org, warehouse=wh, customer=party, number="00057", date=DAY)
        OldShipment = old.get_model("sales", "Shipment")
        with_invoice = OldShipment.objects.create(organization=org, warehouse=wh, customer=party, invoice=invoice,
                                                  number="00009", date=DAY, status=DOC_POSTED)
        alone = OldShipment.objects.create(organization=org, warehouse=wh, customer=party, number="00010", date=DAY)

        after = self.migrate(self.AFTER).get_model("sales", "Shipment")
        self.assertEqual(after.objects.get(pk=with_invoice.pk).torg12_basis, None)
        # печать проверяется на текущей схеме (дальше по цепочке — sales.0012, режим «не печатать»)
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        self.assertEqual(Shipment.objects.get(pk=with_invoice.pk).torg12_basis_print, "Счёт № 00057 от 03.12.2026")
        self.assertEqual(Shipment.objects.get(pk=with_invoice.pk).status, DOC_POSTED)
        self.assertEqual(Shipment.objects.get(pk=alone.pk).torg12_basis_print, "")

        # откат миграции убирает поле, данные отгрузок остаются
        self.migrate(self.BEFORE)
        self.assertEqual(OldShipment.objects.filter(pk__in=[with_invoice.pk, alone.pk]).count(), 2)


class BlankMigrationTests(TransactionTestCase):
    """sales.0012 («не печатать»): старые отгрузки печатают как раньше; откат проходит, пока «не печатать»
    нет ни у одной отгрузки, и отказывает без изменений, если есть."""

    BEFORE = [("sales", "0011_torg12_details")]
    AFTER = [("sales", "0012_shipment_torg12_basis_blank")]

    def migrate(self, target):
        MigrationExecutor(connection).migrate(target)
        return MigrationExecutor(connection).loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def make_old(self):
        old = self.migrate(self.BEFORE)
        org = old.get_model("core", "Organization").objects.create(name="Орг")
        wh = old.get_model("core", "Warehouse").objects.create(name="Склад")
        party = old.get_model("partners", "Counterparty").objects.create(name="Покупатель")
        invoice = old.get_model("sales", "Invoice").objects.create(
            organization=org, warehouse=wh, customer=party, number="00057", date=DAY)
        OldShipment = old.get_model("sales", "Shipment")
        common = {"organization": org, "warehouse": wh, "customer": party, "date": DAY}
        self.common = common
        self.old = {
            "auto": OldShipment.objects.create(invoice=invoice, number="00009", status=DOC_POSTED, **common).pk,
            "alone": OldShipment.objects.create(number="00010", **common).pk,
            "manual": OldShipment.objects.create(invoice=invoice, number="00011", torg12_basis="Договор № 5",
                                                 **common).pk,
        }
        return OldShipment

    def printed(self):
        """Печатаемое основание (Shipment.torg12_basis_print — его выводит шаблон ТОРГ-12) и режим."""
        return {name: (s.torg12_basis_print, s.torg12_basis_mode)
                for name, s in ((name, Shipment.objects.get(pk=pk)) for name, pk in self.old.items())}

    def test_old_shipments_print_as_before_and_rollback_without_blank_passes(self):
        OldShipment = self.make_old()
        self.migrate(self.AFTER)
        self.assertEqual(self.printed(), {"auto": ("Счёт № 00057 от 03.12.2026", "auto"),
                                          "alone": ("", "auto"),
                                          "manual": ("Договор № 5", "manual")})
        self.assertFalse(Shipment.objects.filter(torg12_basis_blank=True).exists())
        self.assertEqual(Shipment.objects.get(pk=self.old["auto"]).status, DOC_POSTED)
        # прежняя версия программы (модель без поля) после миграции создаёт отгрузку без ошибки: db_default
        written_by_old = OldShipment.objects.create(number="00012", **self.common).pk
        self.assertEqual(Shipment.objects.get(pk=written_by_old).torg12_basis_mode, "auto")
        self.migrate(self.BEFORE)
        self.assertEqual(dict(OldShipment.objects.filter(pk__in=self.old.values()).values_list("number", "torg12_basis")),
                         {"00009": None, "00010": None, "00011": "Договор № 5"})

    def test_rollback_is_refused_while_blank_basis_exists(self):
        self.make_old()
        self.migrate(self.AFTER)
        Shipment.objects.filter(pk=self.old["alone"]).update(torg12_basis_blank=True)
        with self.assertRaisesMessage(RuntimeError, "Откат sales.0012 невозможен: отгрузок с основанием ТОРГ-12 "
                                                    f"«не печатать» — 1 (id: {self.old['alone']})") as refused:
            self.migrate(self.BEFORE)
        # сообщение не предлагает сбросить признак ради отката — только исправление вперёд
        self.assertIn("откат запрещён намеренно", str(refused.exception))
        self.assertIn("исправляйте вперёд", str(refused.exception))
        # ничего не откатилось: поле и выбор на месте, печать прежняя
        self.assertEqual(self.printed()["alone"], ("", "blank"))
        # условие отказа — только наличие «не печатать»: без таких отгрузок откат проходит
        Shipment.objects.filter(pk=self.old["alone"]).update(torg12_basis_blank=False)
        self.migrate(self.BEFORE)
