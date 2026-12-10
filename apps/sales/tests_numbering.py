"""Нумерация счетов по организациям (п. 13, apps/core/numbering.py, docs/organization-numbering-plan.md).

Счета создаются и меняются теми же путями, что у пользователя: карточка (поля — из разметки
страницы, PageForm), копия, «Создать → Счёт» из отгрузки, админка, код. Конкурентные
сценарии — tests_numbering_concurrency.py (PostgreSQL), браузер — tests_browser_numbering.py.
"""
import io
import re
from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import numbering, roles
from apps.core.models import (
    DocumentNumber,
    NumberingChange,
    NumberingSetting,
    Organization,
    SharedDocumentNumber,
    UsedNumber,
    Warehouse,
)
from apps.finance.models import Account, Payment
from apps.orders import services as order_services
from apps.partners.models import Counterparty

from . import invoice_from_shipment
from .models import Invoice, Shipment, ShipmentLine
from .tests_invoice_copy import PageForm, html, texts


def flat(response):
    """Текст страницы с пробелами, сведёнными к одному: переносы строк в шаблоне не важны."""
    return re.sub(r"\s+", " ", html(response))

User = get_user_model()
D = date(2026, 12, 1)
SHARED, SEPARATE = NumberingSetting.MODE_SHARED, NumberingSetting.MODE_ORGANIZATION


class NumberKeyTests(SimpleTestCase):
    """Правила сравнения номеров: число — без ведущих нулей, остальное — текст как есть."""

    def test_numbers_without_leading_zeros(self):
        self.assertEqual(numbering.number_key("120"), numbering.number_key("00120"))
        self.assertEqual(numbering.number_key("120"), ("n:120", 120))
        self.assertEqual(numbering.number_key(" 00007 "), ("n:7", 7))
        self.assertEqual(numbering.number_key("0"), numbering.number_key("00000"))
        self.assertEqual(numbering.number_key("000000000123"), ("n:123", 123))

    def test_text_and_unicode_digits(self):
        self.assertEqual(numbering.number_key("А-15"), ("t:А-15", None))
        self.assertEqual(numbering.number_key("²"), ("t:²", None))            # str.isdigit, но не 0–9
        self.assertEqual(numbering.number_key("١٢"), ("t:١٢", None))          # арабские цифры
        self.assertNotEqual(numbering.number_key("Б-7"), numbering.number_key("б-7"))   # регистр учитывается
        self.assertEqual(numbering.number_key(" Б-7 "), numbering.number_key("Б-7"))   # пробелы по краям — нет

    def test_large_numbers_compare_but_do_not_count(self):
        self.assertEqual(numbering.number_key("3000000000"), ("n:3000000000", None))
        self.assertEqual(numbering.number_key("03000000000"), numbering.number_key("3000000000"))
        self.assertEqual(numbering.number_key("999999999"), ("n:999999999", numbering.MAX_VALUE))

    def test_format(self):
        self.assertEqual(numbering.format_number(7), "00007")
        self.assertEqual(numbering.format_number(123456), "123456")


class NumberingWorld:
    def make_world(self):
        self.alfa = Organization.objects.create(name="Альфа", is_default=True)
        self.beta = Organization.objects.create(name="Бета")
        self.wh = Warehouse.objects.create(name="Основной", is_default=True)
        self.customer = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.unit = Unit.objects.create(name="шт")
        self.product = Product.objects.create(name="Товар", unit=self.unit, sale_price=100)
        groups = {name: Group.objects.get_or_create(name=name)[0] for name in roles.ALL_ROLES}
        self.people = {}
        for name, role in (("admin", roles.ROLE_ADMIN), ("manager", roles.ROLE_MANAGER),
                           ("accountant", roles.ROLE_ACCOUNTANT), ("keeper", roles.ROLE_STOREKEEPER)):
            user = self.people[name] = User.objects.create(username=name)
            user.groups.add(groups[role])
        self.client = self.as_user("manager")

    def as_user(self, name):
        client = Client()
        client.force_login(self.people[name])
        return client

    def invoice(self, org, number="", day=D, **fields):
        return Invoice.objects.create(organization=org, warehouse=self.wh, customer=self.customer, number=number,
                                      date=day, **fields)

    def numbers(self, org, year=2026):
        return sorted(Invoice.objects.filter(organization=org, date__year=year).values_list("number", flat=True))

    def create_data(self, org, number="", day="2026-12-01", **extra):
        data = {"date": day, "time": "", "number": number, "organization": org.pk, "warehouse": self.wh.pk,
                "customer": self.customer.pk, "contract": "", "due_date": "", "comment": "", "action": "save",
                "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "0",
                "lines-MAX_NUM_FORMS": "1000", "lines-0-product": self.product.pk, "lines-0-quantity": "1",
                "lines-0-price": "100", "lines-0-vat_rate": "none"}
        data.update(extra)
        return data

    def create_via_form(self, org, number="", day="2026-12-01", **extra):
        return self.client.post(reverse("invoice_create"), self.create_data(org, number, day, **extra))

    def card_data(self, invoice, client=None):
        page = (client or self.client).get(reverse("invoice_edit", args=[invoice.pk]))
        return PageForm(html(page)).values

    def edit(self, invoice, client=None, **changes):
        """Сохранить карточку счёта с изменёнными полями (как браузер: поля — из страницы)."""
        data = self.card_data(invoice, client)
        data.update({name: (value.pk if hasattr(value, "pk") else value) for name, value in changes.items()})
        data.setdefault("action", "save")
        return (client or self.client).post(reverse("invoice_edit", args=[invoice.pk]), data)

    def switch(self, mode, year=2026, client=None):
        """Переключение режима в настройке: «Проверить» → «Применить» с тем, что показано."""
        client = client or self.as_user("admin")
        page = client.post(reverse("numbering_mode"), {"doc_type": "invoice", "mode": mode, "year": year,
                                                        "step": "preview"})
        digest = re.search(r'name="digest" value="([0-9a-f]+)"', html(page)).group(1)
        done = client.post(reverse("numbering_mode"), {"doc_type": "invoice", "mode": mode, "year": year,
                                                        "step": "apply", "digest": digest})
        assert done.status_code == 302, html(done)[:2000]
        return page

    def next_for(self, org, year=2026):
        return numbering.preview_next("invoice", org.pk if org else None, year)


class NumberingTestCase(NumberingWorld, TestCase):
    def setUp(self):
        self.make_world()


# ---------- раздельный режим (как работало), правила ручного номера и учёта

class SeparateModeTests(NumberingTestCase):
    def test_after_migration_mode_is_separate(self):
        self.assertEqual(numbering.current_mode("invoice"), SEPARATE)
        self.assertEqual([self.invoice(o).number for o in (self.alfa, self.beta, self.alfa)],
                         ["00001", "00001", "00002"])

    def test_lower_free_manual_number_does_not_move_counter_back(self):
        """Пример согласования: следующий — 00156; ручной 00120 допустим; следующий остаётся 00156."""
        self.invoice(self.alfa, "00155")
        self.assertEqual(self.next_for(self.alfa), "00156")
        response = self.create_via_form(self.alfa, "00120")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.next_for(self.alfa), "00156")
        self.assertEqual(self.invoice(self.alfa).number, "00156")
        self.assertEqual(DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice", year=2026)
                         .last_number, 156)

    def test_higher_manual_number_continues_auto_numbering(self):
        self.invoice(self.alfa)
        self.create_via_form(self.alfa, "500")
        self.assertEqual(self.invoice(self.alfa).number, "00501")
        self.assertEqual(self.numbers(self.alfa), ["00001", "00501", "500"])

    def test_seven_and_zero_padded_seven_are_one_number(self):
        self.invoice(self.alfa, "00007")
        response = self.create_via_form(self.alfa, "7")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "«7» и «00007» — один номер")
        self.assertContains(response, 'value="7"')                         # введённое сохранилось
        with self.assertRaises(numbering.NumberTaken):
            self.invoice(self.alfa, "007")                                   # и в коде, не только в форме
        self.assertEqual(self.create_via_form(self.beta, "7").status_code, 302)   # у другой организации — можно

    def test_previous_year_has_its_own_series(self):
        """Счёт прошлого года нумеруется в ряду прошлого года и счётчик текущего не двигает."""
        self.invoice(self.alfa)
        old = self.invoice(self.alfa, day=date(2025, 6, 1))
        self.assertEqual(old.number, "00001")
        self.invoice(self.alfa, "00050", day=date(2025, 6, 2))
        self.assertEqual(self.invoice(self.alfa).number, "00002")
        self.assertEqual(self.invoice(self.alfa, day=date(2025, 7, 1)).number, "00051")
        self.assertFalse(DocumentNumber.objects.filter(organization=self.alfa, year=2026, last_number__gt=2).exists())

    def test_date_and_number_are_independent(self):
        """Прошлая дата не требует меньшего номера: номер — любой свободный в ряду."""
        self.invoice(self.alfa, day=date(2026, 12, 5))
        self.assertEqual(self.create_via_form(self.alfa, "00010", day="2026-01-15").status_code, 302)
        self.assertEqual(self.invoice(self.alfa, day=date(2026, 1, 10)).number, "00011")

    def test_deleted_number_is_not_given_again(self):
        first, second = self.invoice(self.alfa), self.invoice(self.alfa)
        self.client.post(reverse("invoice_delete", args=[second.pk]))
        self.assertFalse(Invoice.objects.filter(pk=second.pk).exists())
        self.assertEqual(self.invoice(self.alfa).number, "00003")             # автоматически — нет
        response = self.create_via_form(self.alfa, "00002")
        self.assertEqual(response.status_code, 200)                           # вручную — тоже нет
        self.assertContains(response, "уже использовался в 2026 году у «Альфа»: такой документ удалён")
        self.assertEqual(self.create_via_form(self.beta, "00002").status_code, 302)   # у Беты — свой ряд
        self.assertEqual(first.number, "00001")

    def test_bulk_delete_keeps_numbers_too(self):
        docs = [self.invoice(self.alfa) for _ in range(3)]
        self.client.post(reverse("invoice_bulk_delete"), {"ids": [d.pk for d in docs]})
        self.assertEqual(self.invoice(self.alfa).number, "00004")
        self.assertEqual(set(UsedNumber.objects.filter(organization=self.alfa).values_list("number", flat=True)),
                         {"00001", "00002", "00003", "00004"})

    def test_changed_number_stays_used(self):
        doc = self.invoice(self.alfa)
        self.assertEqual(self.edit(doc, number="00020").status_code, 302)
        response = self.create_via_form(self.alfa, "1")
        self.assertContains(response, "получил другой номер, организацию или год")
        doc.refresh_from_db()
        self.assertEqual(self.edit(doc, number="00001").status_code, 302)     # свой прежний номер — можно
        doc.refresh_from_db()
        self.assertEqual(doc.number, "00001")

    def test_invoice_written_without_registry_is_remembered_on_delete(self):
        """Счёт, записанный без учёта номеров (прежней версией программы): номер попадает
        в учёт при удалении новой версией."""
        doc = self.invoice(self.alfa)
        doc_pk = doc.pk
        UsedNumber.objects.filter(doc_id=doc_pk).delete()
        self.client.post(reverse("invoice_delete", args=[doc_pk]))
        self.assertEqual(list(UsedNumber.objects.values_list("number", "doc_id")), [("00001", doc_pk)])
        self.assertContains(self.create_via_form(self.alfa, "1"), "такой документ удалён")

    def test_number_changed_on_invoice_without_registry_stays_used(self):
        doc = self.invoice(self.alfa, "00007")
        UsedNumber.objects.filter(doc_id=doc.pk).delete()            # записан прежней версией
        self.assertEqual(self.edit(doc, number="00008").status_code, 302)
        self.assertContains(self.create_via_form(self.alfa, "7"), "получил другой номер, организацию или год")

    def test_resave_with_same_number_does_not_conflict(self):
        doc = self.invoice(self.alfa, "00005")
        self.assertEqual(self.edit(doc, comment="Новый комментарий").status_code, 302)
        Invoice.objects.filter(pk=self.invoice(self.alfa).pk).update(number="00005")   # повтор в обход проверок
        twin = Invoice.objects.exclude(pk=doc.pk).get(number="00005")
        self.assertEqual(self.edit(twin, comment="Сохраняется как есть").status_code, 302)
        self.assertEqual(Invoice.objects.filter(organization=self.alfa, number="00005").count(), 2)

    def test_rolled_back_number_is_given_to_next(self):
        self.invoice(self.alfa)
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.assertEqual(self.invoice(self.alfa).number, "00002")
                raise RuntimeError("сбой в той же транзакции")
        second = self.invoice(self.alfa)
        self.assertEqual(second.number, "00002")
        self.assertEqual(list(UsedNumber.objects.filter(organization=self.alfa).order_by("pk")
                              .values_list("number", "doc_id")), [("00001", Invoice.objects.get(number="00001").pk),
                                                                  ("00002", second.pk)])

    def test_unusual_numbers_save_without_errors(self):
        for number in ("²", "١٢", "3000000000", "Б-7", "2026/15"):
            response = self.create_via_form(self.alfa, number)
            self.assertEqual(response.status_code, 302, number)
        self.assertEqual(self.invoice(self.alfa).number, "00001")             # счётчики не сдвинулись
        self.assertEqual(self.create_via_form(self.alfa, "03000000000").status_code, 200)   # то же число
        self.assertEqual(self.create_via_form(self.alfa, "б-7").status_code, 302)           # другой регистр
        self.assertEqual(self.create_via_form(self.alfa, "Б-7").status_code, 200)
        self.assertEqual(self.create_via_form(self.alfa, "x" * 33).status_code, 200)        # длиннее поля — ошибка

    def test_exhausted_series_is_an_error_not_500(self):
        DocumentNumber.objects.create(organization=self.alfa, doc_type="invoice", year=2026,
                                      last_number=numbering.MAX_VALUE)
        response = self.create_via_form(self.alfa)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "исчерпан")
        self.assertEqual(self.create_via_form(self.alfa, "00001").status_code, 302)    # вручную — можно

    def test_save_without_number_changes_does_not_lock_series(self):
        doc = self.invoice(self.alfa)
        for action in (lambda: self.edit(doc, comment="Только комментарий"), doc.post, doc.unpost):
            with CaptureQueriesContext(connection) as queries:
                action()
            self.assertFalse([q for q in queries if "core_numberingsetting" in q["sql"]], action)


# ---------- общий режим и переключения

class SharedModeTests(NumberingTestCase):
    def test_example_from_plan_two_organizations(self):
        """docs/organization-numbering-plan.md, 2.9 — те же номера."""
        for _ in range(40):
            self.invoice(self.alfa)
        deleted = Invoice.objects.get(organization=self.alfa, number="00038")
        deleted_pk = deleted.pk
        deleted.delete()
        UsedNumber.objects.filter(doc_id=deleted_pk).delete()      # удалён до учёта номеров (до миграции)
        for _ in range(12):
            self.invoice(self.beta)
        self.invoice(self.beta, "00015")
        self.invoice(self.beta, "Б-7")
        admin = self.as_user("admin")

        preview = self.switch(SHARED)                                          # 15.12
        self.assertContains(preview, "<b>13</b> номер(ов) в 2026 году уже совпадают")
        self.assertContains(preview, "Следующий номер в 2026 году — <b>00041</b>")
        refused = admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026, "organization": "",
                                                          "value": "00030", "step": "apply"})
        self.assertContains(refused, "не может быть меньше 00041")
        day = date(2026, 12, 15)
        self.assertEqual([self.invoice(o, day=day).number for o in (self.beta, self.alfa, self.beta)],
                         ["00041", "00042", "00043"])
        draft = Invoice.objects.get(organization=self.alfa, number="00042")
        self.assertEqual(self.edit(draft, organization=self.beta).status_code, 302)    # 16.12
        draft.refresh_from_db()
        self.assertEqual((draft.organization, draft.number), (self.beta, "00042"))

        preview = self.switch(SEPARATE)                                        # 20.12
        self.assertContains(preview, "«Альфа» — следующий <b>00043</b>")
        self.assertContains(preview, "«Бета» — следующий <b>00044</b>")
        day = date(2026, 12, 20)
        self.assertEqual([self.invoice(self.alfa, day=day).number for _ in range(2)], ["00043", "00044"])
        self.assertEqual([self.invoice(self.beta, day=day).number for _ in range(2)], ["00044", "00045"])

        moving = Invoice.objects.get(organization=self.alfa, number="00044")   # 21.12
        response = self.edit(moving, organization=self.beta)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Номер 00044 уже занят: счёт № 00044 от 20.12.2026 — «Бета»")
        self.assertContains(response, 'id="number-renew"')
        self.assertIn("в ряду «Бета», 2026 год: сейчас это 00046.", flat(response))
        response = self.edit(moving, organization=self.beta, number_action="new")
        self.assertEqual(response.status_code, 302)
        moving.refresh_from_db()
        self.assertEqual((moving.organization, moving.number), (self.beta, "00046"))
        self.assertIn("Номер присвоен при сохранении: 00046", texts(response))

        preview = self.switch(SHARED)                                          # 28.12
        self.assertContains(preview, "<b>14</b> номер(ов)")
        self.assertContains(preview, "<b>00047</b>")
        day = date(2026, 12, 28)
        self.assertEqual([self.invoice(o, day=day).number for o in (self.alfa, self.beta)], ["00047", "00048"])
        day = date(2027, 1, 1)                                                 # новый год — новый ряд
        self.assertEqual([self.invoice(o, day=day).number for o in (self.beta, self.alfa)], ["00001", "00002"])

        self.assertEqual(self.create_via_form(self.alfa, "00038").status_code, 302)   # удалён до учёта
        self.assertEqual(list(NumberingChange.objects.order_by("pk").values_list("action", "new_value")),
                         [("mode", "Общая для всех организаций"),
                          ("mode", "Раздельная: свой ряд у каждой организации"),
                          ("mode", "Общая для всех организаций")])

    def test_shared_manual_number_is_checked_in_all_organizations(self):
        self.invoice(self.beta, "00010")
        self.invoice(self.alfa)
        self.switch(SHARED)
        response = self.create_via_form(self.alfa, "10")
        self.assertContains(response, "уже занят: счёт № 00010 от 01.12.2026 — «Бета»")
        self.assertContains(response, "общая для всех организаций")
        self.create_via_form(self.alfa, "50")
        self.assertEqual(self.invoice(self.beta).number, "00051")
        self.switch(SEPARATE)
        # до переключения номер был у другой организации — в раздельном режиме он Альфе не мешает
        self.assertEqual(self.create_via_form(self.alfa, "00010").status_code, 302)
        self.assertEqual(self.create_via_form(self.beta, "50").status_code, 302)      # «50» был у Альфы
        self.assertEqual(self.create_via_form(self.beta, "51").status_code, 200)      # выданный Бете — занят
        self.assertEqual(self.invoice(self.beta).number, "00052")

    def test_historical_coincidence_saves_without_renumbering(self):
        alfa_doc, beta_doc = self.invoice(self.alfa), self.invoice(self.beta)
        self.switch(SHARED)
        for doc in (alfa_doc, beta_doc):
            self.assertEqual(self.edit(doc, comment="Без перенумерации").status_code, 302)
            doc.refresh_from_db()
            self.assertEqual(doc.number, "00001")
        response = self.edit(alfa_doc, number="00001 ")                       # тот же номер — не изменение
        self.assertEqual(response.status_code, 302)

    def test_repeated_switches_keep_counters(self):
        self.invoice(self.alfa)
        self.switch(SHARED)
        admin = self.as_user("admin")
        admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026, "organization": "",
                                                "value": "100", "step": "apply"})
        self.assertEqual(self.next_for(None), "00100")
        self.switch(SEPARATE)
        self.assertEqual(self.next_for(self.beta), "00001")                   # раздельный ряд Беты не тронут
        self.switch(SHARED)
        self.assertEqual(self.invoice(self.beta).number, "00100")             # повышение общего ряда сохранилось
        self.switch(SEPARATE)
        self.assertEqual(self.invoice(self.beta).number, "00101")
        self.assertEqual(SharedDocumentNumber.objects.get(doc_type="invoice", year=2026).last_number, 100)

    def test_raise_next_number_only_up(self):
        self.invoice(self.alfa, "00009")
        admin = self.as_user("admin")
        page = admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026,
                                                       "organization": self.alfa.pk, "value": "00100",
                                                       "step": "preview"})
        self.assertContains(page, "Сейчас следующий — <b>00010</b>, станет — <b>00100</b>")
        self.assertEqual(self.next_for(self.alfa), "00010")                   # предпросмотр ничего не меняет
        admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026, "organization": self.alfa.pk,
                                                "value": "00100", "step": "apply"})
        self.assertEqual(self.next_for(self.alfa), "00100")
        for value in ("00050", "00100", "abc", "1000000000", "0"):
            page = admin.post(reverse("numbering_next"), {"doc_type": "invoice", "year": 2026,
                                                           "organization": self.alfa.pk, "value": value,
                                                           "step": "apply"}, follow=True)
            self.assertEqual(self.next_for(self.alfa), "00100", value)
            self.assertNotContains(page, "станет", status_code=200)
        self.assertEqual(self.create_via_form(self.alfa, "00050").status_code, 302)   # вручную — можно
        self.assertEqual(self.invoice(self.alfa).number, "00100")
        change = NumberingChange.objects.get(action="next")
        self.assertEqual((change.old_value, change.new_value, change.organization, change.user),
                         ("00010", "00100", self.alfa, self.people["admin"]))

    def test_stale_preview_is_not_applied(self):
        self.invoice(self.alfa)
        admin = self.as_user("admin")
        page = admin.post(reverse("numbering_mode"), {"doc_type": "invoice", "mode": SHARED, "year": 2026,
                                                       "step": "preview"})
        digest = re.search(r'name="digest" value="([0-9a-f]+)"', html(page)).group(1)
        self.invoice(self.beta)                                               # пока страница открыта
        response = admin.post(reverse("numbering_mode"), {"doc_type": "invoice", "mode": SHARED, "year": 2026,
                                                           "step": "apply", "digest": digest})
        self.assertContains(response, "данные изменились")
        self.assertEqual(numbering.current_mode("invoice"), SEPARATE)
        self.assertFalse(NumberingChange.objects.exists())


# ---------- смена организации и года

class OrganizationAndYearChangeTests(NumberingTestCase):
    def test_organization_change_keeps_number_or_explains_conflict(self):
        doc = self.invoice(self.alfa)
        self.invoice(self.alfa)
        response = self.edit(doc, organization=self.beta)
        self.assertEqual(response.status_code, 302)
        self.assertIn("Номер 00001 сохранён: ряд — «Бета», 2026 год", texts(response))
        doc.refresh_from_db()
        self.assertEqual((doc.organization, doc.number), (self.beta, "00001"))
        self.assertEqual(self.invoice(self.alfa).number, "00003")              # 00001 Альфы — использован
        self.assertEqual(self.create_via_form(self.alfa, "1").status_code, 200)
        other = Invoice.objects.get(organization=self.alfa, number="00002")
        response = self.edit(other, organization=self.beta, number="00001")
        self.assertContains(response, "уже занят")
        other.refresh_from_db()
        self.assertEqual((other.organization, other.number), (self.alfa, "00002"))   # ничего не записано

    def test_year_change_uses_new_year_series(self):
        doc = self.invoice(self.alfa, day=date(2026, 1, 5))
        self.invoice(self.alfa, day=date(2025, 3, 1))
        response = self.edit(doc, date="2025-12-30")
        self.assertContains(response, "уже занят: счёт № 00001 от 01.03.2025")
        response = self.edit(doc, date="2025-12-30", number_action="new")
        doc.refresh_from_db()
        self.assertEqual((doc.date, doc.number), (date(2025, 12, 30), "00002"))
        self.assertIn("ряд — «Альфа», 2025 год", texts(response))
        self.assertIn("Прежний номер 00001 остаётся использованным", texts(response))
        self.assertEqual(self.invoice(self.alfa, day=date(2026, 2, 1)).number, "00002")   # 00001 за 2026 — занят

    def test_renew_on_new_invoice_explains_assignment(self):
        self.invoice(self.alfa, "00005")
        response = self.create_via_form(self.alfa, "5")
        self.assertContains(response, "Номер заранее не резервируется")
        response = self.create_via_form(self.alfa, "5", number_action="new")
        self.assertEqual(response.status_code, 302)
        self.assertIn("Номер присвоен при сохранении: 00006", texts(response))

    def test_shared_mode_year_change_is_checked_in_code(self):
        """Смена года в общем режиме: номер проверяется по всем организациям и без формы
        (индекс учёта здесь не поможет — повтор у другой организации)."""
        self.switch(SHARED)
        doc = self.invoice(self.alfa, "00005")
        self.invoice(self.beta, "00005", day=date(2025, 5, 5))
        doc.date = date(2025, 6, 1)
        with self.assertRaises(numbering.NumberTaken):
            doc.save()
        doc.refresh_from_db()
        self.assertEqual(doc.date, D)
        doc.date = date(2025, 6, 1)
        doc.organization = self.beta
        with self.assertRaises(numbering.NumberTaken):
            doc.save(update_fields=["date", "organization"])

    def test_new_mechanism_does_not_bypass_existing_restrictions(self):
        """Со счётом связан платёж — организацию не сменить и через «Получить новый номер»."""
        doc = self.invoice(self.alfa)
        doc.post()
        account = Account.objects.create(organization=self.alfa, name="Касса", kind=Account.KIND_CASH, is_default=True)
        Payment.objects.create(kind=Payment.KIND_IN, organization=self.alfa, account=account, invoice=doc,
                               counterparty=self.customer, amount=10)
        response = self.edit(doc, organization=self.beta, number_action="new")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Со счётом связаны платежи")
        doc.refresh_from_db()
        self.assertEqual((doc.organization, doc.number), (self.alfa, "00001"))


# ---------- все пути создания и изменения

class CreationPathTests(NumberingTestCase):
    def test_copy_gets_number_of_its_series(self):
        source = self.invoice(self.beta, "00007")
        self.invoice(self.alfa)
        page = self.client.get(reverse("invoice_copy", args=[source.pk]))
        data = PageForm(html(page)).values
        self.assertEqual(data["number"], "")                                  # номер не копируется
        response = self.client.post(reverse("invoice_copy", args=[source.pk]), {**data, "action": "save"})
        self.assertEqual(response.status_code, 302)
        copy = Invoice.objects.exclude(pk=source.pk).get(organization=self.beta)
        self.assertEqual(copy.number, "00008")

    def test_copy_with_taken_number_keeps_form_and_key(self):
        source = self.invoice(self.alfa)
        page = self.client.get(reverse("invoice_copy", args=[source.pk]))
        data = {**PageForm(html(page)).values, "number": "1", "action": "save"}
        response = self.client.post(reverse("invoice_copy", args=[source.pk]), data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "уже занят")
        response = self.client.post(reverse("invoice_copy", args=[source.pk]), {**data, "number_action": "new"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002"])

    def test_invoice_from_shipment_numbered_in_shipment_organization(self):
        self.invoice(self.beta)
        self.invoice(self.beta, day=date(2025, 5, 5))
        shipment = Shipment.objects.create(organization=self.beta, warehouse=self.wh, customer=self.customer)
        ShipmentLine.objects.create(shipment=shipment, product=self.product, quantity=1, price=100, vat_rate="none")
        invoice, created, _, _ = invoice_from_shipment.create(shipment.pk)
        self.assertTrue(created)
        from django.utils import timezone

        today = timezone.localdate()
        expected = "00002" if today.year == 2026 else "00001"
        self.assertEqual((invoice.organization, invoice.date, invoice.number), (self.beta, today, expected))
        self.assertTrue(UsedNumber.objects.filter(doc_id=invoice.pk, organization=self.beta).exists())

    def test_programmatic_create_and_update_fields(self):
        doc = Invoice.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer, date=D)
        self.assertEqual(doc.number, "00001")
        other = self.invoice(self.beta)
        other.organization = self.alfa
        with self.assertRaises(numbering.NumberTaken):
            other.save(update_fields=["organization"])
        other.refresh_from_db()
        self.assertEqual(other.organization, self.beta)
        doc.number = ""
        doc.save(update_fields=["comment"])                                  # номер не пишется — не трогается
        doc.refresh_from_db()
        self.assertEqual(doc.number, "00001")

    def test_admin_add_and_organization_change(self):
        admin = Client()
        admin.force_login(User.objects.create_superuser("root", "root@example.com", "x"))
        taken = self.invoice(self.beta, "00001")
        data = {"date": "01.12.2026", "time": "10:00:00", "organization": self.alfa.pk, "warehouse": self.wh.pk,
                "customer": self.customer.pk, "contract": "", "due_date": "", "comment": "", "status": "draft",
                "paid_amount": "0", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000"}
        response = admin.post(reverse("admin:sales_invoice_add"), data)
        self.assertEqual(response.status_code, 302)
        doc = Invoice.objects.get(organization=self.alfa)
        self.assertEqual(doc.number, "00001")
        page = admin.get(reverse("admin:sales_invoice_change", args=[doc.pk]))
        self.assertNotContains(page, 'name="number"')                         # номер — только просмотр
        response = admin.post(reverse("admin:sales_invoice_change", args=[doc.pk]),
                              {**data, "organization": self.beta.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "уже занят")
        doc.refresh_from_db()
        self.assertEqual(doc.organization, self.alfa)
        taken_pk = taken.pk
        taken.delete()
        self.assertTrue(UsedNumber.objects.filter(doc_id=taken_pk).exists())
        UsedNumber.objects.filter(doc_id=taken_pk).delete()                 # как удалённый до учёта номеров
        response = admin.post(reverse("admin:sales_invoice_change", args=[doc.pk]),
                              {**data, "organization": self.beta.pk})
        self.assertEqual(response.status_code, 302)
        doc.refresh_from_db()
        self.assertEqual((doc.organization, doc.number), (self.beta, "00001"))

    def test_counters_are_read_only_in_admin(self):
        admin = Client()
        admin.force_login(User.objects.create_superuser("root", "root@example.com", "x"))
        self.invoice(self.alfa)
        counter = DocumentNumber.objects.get(organization=self.alfa)
        self.assertEqual(admin.get(reverse("admin:core_documentnumber_changelist")).status_code, 200)
        admin.post(reverse("admin:core_documentnumber_change", args=[counter.pk]),
                   {"organization": self.alfa.pk, "doc_type": "invoice", "year": 2026, "last_number": 0})
        admin.post(reverse("admin:core_documentnumber_delete", args=[counter.pk]), {"post": "yes"})
        counter.refresh_from_db()
        self.assertEqual(counter.last_number, 1)

    def test_crm_links_invoice_without_touching_numbers(self):
        """Заказ CRM счетов не создаёт — только связывает существующие той же организации и клиента."""
        doc = self.invoice(self.alfa)
        order = order_services.create_order(self.people["admin"], order_services.OrderData(
            organization=self.alfa, customer=self.customer, title="Заказ", responsible=self.people["admin"]))
        before = (list(UsedNumber.objects.values_list("pk", flat=True)),
                  list(DocumentNumber.objects.filter(doc_type="invoice").values_list("last_number", flat=True)))
        self.assertEqual(list(order_services.invoice_choices(order)), [doc])
        order_services.link_invoice(self.people["admin"], order.pk, doc.pk)
        doc.refresh_from_db()
        self.assertEqual(doc.number, "00001")
        self.assertEqual((list(UsedNumber.objects.values_list("pk", flat=True)),
                          list(DocumentNumber.objects.filter(doc_type="invoice").values_list("last_number", flat=True))),
                         before)

    def test_other_documents_keep_old_rules_without_crash(self):
        """Остальные виды — как раньше; общее исправление: «²» и большие числа не роняют сохранение."""
        for number in ("²", "١٢", "3000000000"):
            shipment = Shipment.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer,
                                               number=number)
            self.assertEqual(shipment.number, number)
        self.assertEqual(Shipment.objects.create(organization=self.alfa, warehouse=self.wh,
                                                 customer=self.customer).number, "00001")
        self.assertFalse(UsedNumber.objects.exclude(doc_type="invoice").exists())


# ---------- различимость одинаковых номеров

class DistinguishTests(NumberingTestCase):
    def test_payment_invoice_choice_shows_organization_and_customer(self):
        for org in (self.alfa, self.beta):
            self.invoice(org).post()
        for name in ("manager", "accountant"):
            page = self.as_user(name).get(reverse("payment_create_in"))
            self.assertContains(page, "Счёт № 00001 от 01.12.2026 — «Альфа», Покупатель")
            self.assertContains(page, "Счёт № 00001 от 01.12.2026 — «Бета», Покупатель")

    def test_counterparty_card_and_dashboard_show_organization(self):
        for org in (self.alfa, self.beta):
            doc = self.invoice(org, due_date=date(2026, 1, 1))
            doc.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
            doc.post()
        card = self.client.get(reverse("counterparty_edit", args=[self.customer.pk]))
        self.assertContains(card, "<th>Организация</th>")
        self.assertContains(card, '<td class="text-muted">Бета</td>')
        dashboard = self.as_user("accountant").get(reverse("dashboard"))
        self.assertContains(dashboard, '<td class="text-muted">Альфа</td>')
        self.assertContains(dashboard, '<td class="text-muted">Бета</td>')
        listing = self.client.get(reverse("invoice_list"))
        self.assertContains(listing, 'title="Бета">00001</td>')


# ---------- права настройки

class SettingsAccessTests(NumberingTestCase):
    def test_only_administrator(self):
        url = reverse("numbering_settings")
        self.assertEqual(self.as_user("admin").get(url).status_code, 200)
        self.assertContains(self.as_user("admin").get(reverse("organization_list")), "Нумерация документов")
        for name in ("manager", "accountant", "keeper"):
            client = self.as_user(name)
            self.assertEqual(client.get(url).status_code, 403, name)
            for action in ("numbering_mode", "numbering_next"):
                response = client.post(reverse(action), {"doc_type": "invoice", "mode": SHARED, "year": 2026,
                                                         "value": "100", "step": "apply"})
                self.assertEqual(response.status_code, 403, (name, action))
            self.assertNotContains(client.get(reverse("dashboard"), follow=True), "Нумерация документов")
        self.assertEqual(numbering.current_mode("invoice"), SEPARATE)
        self.assertEqual(Client().get(url).status_code, 302)                   # гость — на вход

    def test_settings_page_shows_mode_year_and_next_numbers(self):
        self.invoice(self.alfa)
        self.invoice(self.beta)
        self.invoice(self.beta, "00009")
        doubles = [self.invoice(self.alfa, "00020"), self.invoice(self.alfa, "00021")]
        Invoice.objects.filter(pk=doubles[1].pk).update(number="20")      # «20» и «00020» — до этой версии
        page = self.as_user("admin").get(reverse("numbering_settings") + "?year=2026")
        self.assertContains(page, "Раздельная: свой ряд у каждой организации")
        self.assertContains(page, '<option value="2026" selected>')
        rows = re.findall(r'data-organization="\d+">\s*<td>(\S+)</td>.*?data-next>([^<]+)<', html(page), re.S)
        self.assertEqual(rows, [("Альфа", "00022"), ("Бета", "00010")])
        self.assertContains(page, "Повторы номера внутри одной организации в 2026 году: 1")
        self.assertContains(page, "Номера, совпадающие у разных организаций в 2026 году: <b>1</b>")


# ---------- отчёт (только чтение)

class ReportTests(NumberingTestCase):
    def test_report_lists_problems_and_writes_nothing(self):
        self.invoice(self.alfa, "00007")
        extra = self.invoice(self.alfa, "00008")
        Invoice.objects.filter(pk=extra.pk).update(number="7")
        self.invoice(self.alfa, "00011")
        twin = self.invoice(self.alfa, "00012")
        Invoice.objects.filter(pk=twin.pk).update(number="00011")
        self.invoice(self.alfa, "²")
        self.invoice(self.alfa, "3000000000")
        self.invoice(self.beta, "00007")
        out = io.StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command("numbering_report", "--doc-type", "invoice", stdout=out)
        text = out.getvalue()
        self.assertIn("Точные повторы внутри организации и года: 1", text)
        self.assertIn("Числовые совпадения внутри организации и года («7» и «00007»): 1", text)
        self.assertIn("Нестандартные номера (не из цифр 0–9): сравниваются как текст: 1", text)
        self.assertIn("Числа больше 9 значащих цифр: счётчики не двигают: 1", text)
        self.assertIn("Совпадения номеров у разных организаций (допустимы): 2026 — 1", text)
        self.assertIn("Ничего не исправлялось", text)
        writes = [q["sql"] for q in queries if re.match(r"\s*(INSERT|UPDATE|DELETE)", q["sql"], re.I)]
        self.assertEqual(writes, [])

    def test_report_covers_all_series(self):
        out = io.StringIO()
        call_command("numbering_report", stdout=out)
        self.assertEqual(out.getvalue().count("\n== "), 14)


# ---------- миграция и откат

BEFORE = [("core", "0007_return_context"), ("sales", "0011_shipment_torg12_basis_blank")]
AFTER = [("sales", "0012_invoice_numbering")]
NEW_TABLES = {"core_numberingsetting", "core_shareddocumentnumber", "core_usednumber", "core_numberingchange"}


def migrate(target):
    MigrationExecutor(connection).migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


class MigrationTests(NumberingWorld, TransactionTestCase):
    def setUp(self):
        self.make_world()
        self.addCleanup(lambda: migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))

    def tables(self):
        return {name for name in connection.introspection.table_names() if name in NEW_TABLES}

    def old_data(self):
        """Счета и счётчики, записанные прежней версией (схема до нумерации по организациям)."""
        old_apps = migrate(BEFORE)
        OldInvoice = old_apps.get_model("sales", "Invoice")
        OldCounter = old_apps.get_model("core", "DocumentNumber")
        values = {"warehouse_id": self.wh.pk, "customer_id": self.customer.pk}
        for org, number, day in ((self.alfa, "00001", D), (self.alfa, "00007", D), (self.alfa, "7", D),
                                 (self.alfa, "²", D), (self.beta, "00001", D), (self.alfa, "00003", date(2025, 2, 2))):
            OldInvoice.objects.create(organization_id=org.pk, number=number, date=day, **values)
        OldCounter.objects.create(organization_id=self.alfa.pk, doc_type="invoice", year=2026, last_number=40)
        return list(Invoice.objects.order_by("pk").values_list("pk", "number", "date", "organization_id"))

    def test_forward_keeps_numbers_and_counters(self):
        before = self.old_data()
        self.assertEqual(self.tables(), set())
        migrate(AFTER)
        self.assertEqual(list(Invoice.objects.order_by("pk").values_list("pk", "number", "date", "organization_id")),
                         before)
        self.assertEqual(list(DocumentNumber.objects.values_list("organization_id", "year", "last_number")),
                         [(self.alfa.pk, 2026, 40)])
        self.assertEqual(NumberingSetting.objects.get(doc_type="invoice").mode, SEPARATE)
        used = sorted(UsedNumber.objects.values_list("organization_id", "year", "key"))
        self.assertEqual(used, sorted([(self.alfa.pk, 2026, "n:1"), (self.alfa.pk, 2026, "n:7"),
                                       (self.alfa.pk, 2026, "t:²"), (self.beta.pk, 2026, "n:1"),
                                       (self.alfa.pk, 2025, "n:3")]))       # «7» и «00007» — одна запись
        self.assertEqual(self.invoice(self.alfa).number, "00041")            # счётчик удалённых сохранился
        # прежняя версия двигала счётчик только текущего года: у 2025 года счётчика нет, а номер
        # удалённого после установки счёта всё равно не выдаётся — он в учёте
        Invoice.objects.get(number="00003").delete()
        self.assertEqual(self.invoice(self.alfa, day=date(2025, 3, 3)).number, "00004")
        twin = Invoice.objects.get(number="7")
        self.assertEqual(self.edit(twin, comment="исторический повтор сохраняется").status_code, 302)

    def test_rollback_allowed_only_without_losses(self):
        self.old_data()
        migrate(AFTER)
        migrate(BEFORE)                                                      # сразу после установки — можно
        self.assertEqual(self.tables(), set())
        migrate(AFTER)
        doc = self.invoice(self.alfa)
        doc_pk = doc.pk
        doc.delete()                                                          # в учёте — номер удалённого
        with self.assertRaisesRegex(RuntimeError, "номеров удалённых или перенумерованных счетов"):
            migrate(BEFORE)
        self.assertEqual(self.tables(), NEW_TABLES)
        UsedNumber.objects.filter(doc_id=doc_pk).delete()
        NumberingSetting.objects.filter(doc_type="invoice").update(mode=SHARED)
        with self.assertRaisesRegex(RuntimeError, "действует общая нумерация"):
            migrate(BEFORE)
        NumberingSetting.objects.filter(doc_type="invoice").update(mode=SEPARATE)
        NumberingChange.objects.create(doc_type="invoice", action="next", old_value="1", new_value="5")
        with self.assertRaisesRegex(RuntimeError, "в журнале нумерации 1 изменений"):
            migrate(BEFORE)
        self.assertEqual(self.tables(), NEW_TABLES)
