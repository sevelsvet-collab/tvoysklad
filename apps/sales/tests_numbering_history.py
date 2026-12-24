"""Нумерация счетов: исторические повторы номера внутри организации и года (п. 13,
docs/organization-numbering-plan.md — «Исторические повторы»).

Данные — как оставила прежняя версия: счета записаны мимо правил (bulk_create), учёт заполняет
та же функция, что миграция sales.0013 (fill_used_numbers), с её отчётом. Повторы явно
поддерживаются: старые счета открываются и сохраняются как есть, новые назначения занятых
номеров запрещены, повтор разрешается действием в карточке.

Воспроизводят дефекты аудита (docs/organization-numbering-audit.md, раздел 2): счёт « 13» при
повторе не сохранялся вовсе, пара «7»/«00007» не могла сменить написание своего номера.
"""
import importlib
import io
from contextlib import redirect_stdout
from datetime import date

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.core import numbering
from apps.core.models import UsedNumber

from .models import Invoice
from .tests_numbering import D, SEPARATE, SHARED, NumberingTestCase, flat

MIGRATION = importlib.import_module("apps.sales.migrations.0013_invoice_organization_numbering")


class HistoricalDuplicateTests(NumberingTestCase):
    def setUp(self):
        super().setUp()
        rows = [("a5", self.alfa, "00005", D), ("a5b", self.alfa, "00005", D),          # точный повтор
                ("a7", self.alfa, "7", D), ("a7b", self.alfa, "00007", D),              # «7» и «00007»
                ("a13", self.alfa, "13", D), ("a13b", self.alfa, " 13", D),             # пробел по краю
                ("b5", self.beta, "00005", D),                                          # другая организация
                ("y5", self.alfa, "00005", date(2025, 3, 3))]                           # другой год
        Invoice.objects.bulk_create([Invoice(organization=org, warehouse=self.wh, customer=self.customer,
                                             number=number, date=day, comment=name) for name, org, number, day in rows])
        self.doc = {invoice.comment: invoice for invoice in Invoice.objects.order_by("pk")}
        out = io.StringIO()
        with redirect_stdout(out):
            MIGRATION.fill_used_numbers(django_apps, None)
        self.report = out.getvalue()

    def registry(self):
        return sorted(UsedNumber.objects.values_list("organization_id", "year", "key", "doc_id"))

    def fresh(self, name):
        return Invoice.objects.get(pk=self.doc[name].pk)

    def test_migration_report_and_registry(self):
        d = self.doc
        self.assertIn("повторы номера счёта внутри организации и года — 3 (счетов: 6)", self.report)
        self.assertIn(f"2026, «Альфа» (id {self.alfa.pk}): id {d['a5'].pk} «00005», id {d['a5b'].pk} «00005»",
                      self.report)
        self.assertIn(f"id {d['a7'].pk} «7», id {d['a7b'].pk} «00007»", self.report)
        self.assertIn(f"id {d['a13'].pk} «13», id {d['a13b'].pk} « 13»", self.report)
        self.assertIn("Счета не перенумерованы", self.report)
        # совпадение у другой организации — отдельной строкой и не как конфликт; другой год — не повтор
        self.assertIn("совпадения номеров счетов у разных организаций — 1. В раздельном режиме это не конфликт",
                      self.report)
        self.assertNotIn(f"id {d['b5'].pk} ", self.report)
        self.assertNotIn(f"id {d['y5'].pk} ", self.report)
        self.assertEqual(self.registry(), sorted([
            (self.alfa.pk, 2026, "n:5", d["a5"].pk), (self.alfa.pk, 2026, "n:7", d["a7"].pk),
            (self.alfa.pk, 2026, "n:13", d["a13"].pk), (self.beta.pk, 2026, "n:5", d["b5"].pk),
            (self.alfa.pk, 2025, "n:5", d["y5"].pk)]))                       # одна запись на номер — за меньшим id
        self.assertEqual(list(Invoice.objects.order_by("pk").values_list("number", flat=True)),
                         ["00005", "00005", "7", "00007", "13", " 13", "00005", "00005"])   # номера не менялись

    def test_every_invoice_saves_unchanged_and_with_other_field(self):
        before = self.registry()
        root = Client()
        root.force_login(get_user_model().objects.create_superuser("root", "root@example.com", "x"))
        for name in self.doc:
            doc = self.fresh(name)
            doc.save()                                                          # без изменений — из кода
            doc.comment = f"{name}: код"
            doc.save()
            self.assertEqual(self.edit(doc, comment=f"{name}: карточка").status_code, 302, name)
            self.assertEqual(self.fresh(name).comment, f"{name}: карточка")
            page = root.get(reverse("admin:sales_invoice_change", args=[doc.pk]))
            self.assertEqual(page.status_code, 200)
        doc = self.fresh("a5b")
        data = {"date": "01.12.2026", "time": "10:00:00", "organization": self.alfa.pk, "warehouse": self.wh.pk,
                "customer": self.customer.pk, "contract": "", "due_date": "", "comment": "админка", "status": "draft",
                "paid_amount": "0", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
                "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000"}
        self.assertEqual(root.post(reverse("admin:sales_invoice_change", args=[doc.pk]), data).status_code, 302)
        self.assertEqual(self.registry(), before)                               # записи учёта не менялись
        self.assertEqual(self.fresh("a13b").number, "13")       # форма обрезает пробелы по краям — как и раньше

    def test_representation_change_of_own_number(self):
        before = self.registry()
        for name, number in (("a7b", "7"), ("a7", "007"), ("a13b", "013"), ("a5b", "5")):
            response = self.edit(self.fresh(name), number=number)
            self.assertEqual(response.status_code, 302, f"{name}: {flat(response)[-3000:]}")
            self.assertEqual(self.fresh(name).number, number)
        a7b = self.fresh("a7b")
        a7b.number = "0007"
        a7b.save()                                                              # из кода — так же
        self.assertEqual(self.registry(), before)                               # чужую запись никто не получил

    def test_new_duplicates_are_refused(self):
        for number in ("5", "005", "7", "13", " 13"):
            with self.assertRaises(numbering.NumberTaken, msg=number):
                self.invoice(self.alfa, number)
        response = self.create_via_form(self.alfa, "0013")
        self.assertEqual(response.status_code, 200)
        self.assertIn("уже используется в счёте", flat(response))
        response = self.edit(self.fresh("a5b"), number="7")                      # номер другого повтора — нет
        self.assertEqual(response.status_code, 200)
        self.assertIn("уже используется в счёте", flat(response))
        self.assertEqual(self.edit(self.fresh("a7b"), number="00020").status_code, 302)   # свободный — можно
        response = self.edit(self.fresh("a7b"), number="7")                      # вернуть — нет: «7» у a7
        self.assertEqual(response.status_code, 200)
        owners = dict(UsedNumber.objects.filter(organization=self.alfa, year=2026).values_list("key", "doc_id"))
        self.assertEqual((owners["n:7"], owners["n:20"]), (self.doc["a7"].pk, self.doc["a7b"].pk))
        self.fresh("a7").delete()                       # «7» остаётся использованным и после удаления владельца
        with self.assertRaises(numbering.NumberTaken):
            self.invoice(self.alfa, "7")
        self.assertEqual(self.edit(self.fresh("a7b"), number="7").status_code, 200)

    def test_delete_owner_first_then_twin(self):
        owner, twin = self.fresh("a5"), self.fresh("a5b")
        owner_pk = owner.pk
        owner.delete()
        self.assertEqual(self.edit(twin, comment="после удаления владельца записи").status_code, 302)
        self.fresh("a5b").delete()
        for number in ("5", "00005"):
            with self.assertRaises(numbering.NumberTaken):
                self.invoice(self.alfa, number)
        self.assertEqual(UsedNumber.objects.get(organization=self.alfa, year=2026, key="n:5").doc_id, owner_pk)
        self.assertEqual(self.invoice(self.alfa).number, "00014")

    def test_delete_twin_first_then_owner(self):
        self.fresh("a7b").delete()
        owner = self.fresh("a7")
        owner.save()
        owner.delete()
        for number in ("7", "00007"):
            with self.assertRaises(numbering.NumberTaken):
                self.invoice(self.alfa, number)
        self.assertEqual(UsedNumber.objects.filter(organization=self.alfa, year=2026, key="n:7").count(), 1)

    def test_new_number_for_one_twin(self):
        response = self.edit(self.fresh("a5b"), number_action="new", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Номер присвоен при сохранении: 00014", flat(response))
        self.assertIn("Прежний номер 00005 остаётся использованным", flat(response))
        self.assertEqual((self.fresh("a5").number, self.fresh("a5b").number), ("00005", "00014"))
        self.assertEqual(self.edit(self.fresh("a5"), comment="второй повтор больше не повтор").status_code, 302)
        owners = dict(UsedNumber.objects.filter(organization=self.alfa, year=2026).values_list("key", "doc_id"))
        self.assertEqual((owners["n:5"], owners["n:14"]), (self.doc["a5"].pk, self.doc["a5b"].pk))

    def test_organization_and_year_change(self):
        response = self.edit(self.fresh("a5b"), organization=self.beta)       # у Беты «00005» уже есть
        self.assertEqual(response.status_code, 200)
        self.assertIn("уже используется в счёте", flat(response))
        self.assertEqual(self.fresh("a5b").organization, self.alfa)
        self.assertEqual(self.edit(self.fresh("a7b"), organization=self.beta).status_code, 302)
        response = self.edit(self.fresh("a5"), date="2025-06-01")              # в 2025 «00005» у y5
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.edit(self.fresh("a13b"), date="2025-06-01").status_code, 302)
        owners = {(org, year, key): doc for org, year, key, doc in self.registry()}
        self.assertEqual(owners[(self.beta.pk, 2026, "n:7")], self.doc["a7b"].pk)
        self.assertEqual(owners[(self.alfa.pk, 2026, "n:7")], self.doc["a7"].pk)      # в Альфе — за a7
        self.assertEqual(owners[(self.alfa.pk, 2025, "n:13")], self.doc["a13b"].pk)
        self.assertEqual(owners[(self.alfa.pk, 2026, "n:13")], self.doc["a13"].pk)

    def test_mode_switches(self):
        page = self.switch(SHARED)
        self.assertIn("номер(ов) в 2026 году уже совпадают у разных организаций", flat(page))
        self.assertIn("Повторов номера внутри одной организации в 2026 году: 3", flat(page))
        self.assertEqual(self.invoice(self.beta).number, "00014")              # выше всех номеров всех организаций
        for number in ("13", "7", "00014"):
            with self.assertRaises(numbering.NumberTaken, msg=number):
                self.invoice(self.beta, number)
        for name in self.doc:
            self.assertEqual(self.edit(self.fresh(name), comment="общий режим").status_code, 302, name)
        self.switch(SEPARATE)
        self.assertEqual(self.invoice(self.beta).number, "00015")
        self.assertEqual(self.invoice(self.alfa).number, "00014")              # в раздельном — свой ряд Альфы
        for name in self.doc:
            self.assertEqual(self.edit(self.fresh(name), comment="снова раздельный").status_code, 302, name)
        with self.assertRaises(numbering.NumberTaken):
            self.invoice(self.alfa, "5")
