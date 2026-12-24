"""Миграции INT-02.1: core.0010 и core.0011. SQLite и PostgreSQL.

Начальное состояние — развёрнутый проверочный пакет (core.0009 и вся остальная схема). Его пять
миграций уже применены на проверочной базе, поэтому закреплены по содержимому: изменить или
переименовать их нельзя.
"""
import hashlib
import io
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TransactionTestCase

from apps.core import numbering
from apps.core.models import (DocumentNumber, ListPreference, NumberingChange, NumberingSetting, Organization,
                              SectionPreference, UsedNumber, Warehouse)
from apps.partners.models import Counterparty
from apps.sales.models import Invoice

DEPLOYED = [("core", "0009_organization_numbering")]
FIRST = [("core", "0010_section_preference")]
LAST = [("core", "0011_numbering_reuse")]
TABLES = {"core_sectionpreference"}
REUSE_FIELDS = {"number", "document_id", "previous_document_id", "previous_issued_at", "reason"}


def migrate(target):
    with redirect_stdout(io.StringIO()):
        MigrationExecutor(connection).migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps


class DeployedMigrationsTests(SimpleTestCase):
    """Пять миграций второго пакета применены на проверочном сервере: содержимое не меняется."""

    DEPLOYED = {
        ("core", "0009_organization_numbering"):
            "3a107c093388505e0d8189a2f3cff9e6bd69be574e6d46da43a968bc7fdc7a31",
        ("sales", "0012_shipment_torg12_basis_blank"):
            "23fe0e18f2a9e9e13d5b9599dff924697abd98c4b3df3e834886bb53376465ef",
        ("sales", "0013_invoice_organization_numbering"):
            "2111a2496976b55e603e41eb8b5f2901814b9e9640a90e2697f25b671f601511",
        ("sales", "0014_shipment_invoice_protect"):
            "6484199de4c4fcf32814b4ab1373b76b5c2e5a38155ae94c2c8661e194320870",
        ("finance", "0009_payment_invoice_protect"):
            "650fc8461003a3d4ee4740d9949a0ab9829bc387e4b7c01e4307a7c4525f1ee9",
    }

    def test_deployed_files_are_unchanged(self):
        for (app, name), digest in self.DEPLOYED.items():
            text = (Path(settings.BASE_DIR) / "apps" / app / "migrations" / f"{name}.py").read_text(encoding="utf-8")
            with self.subTest(migration=f"{app}.{name}"):
                self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), digest)

    def test_new_migrations_go_last(self):
        loader = MigrationLoader(None)
        self.assertEqual(loader.detect_conflicts(), {})
        self.assertEqual(loader.graph.leaf_nodes("core"), LAST)
        plan = loader.graph.forwards_plan(LAST[0])
        self.assertEqual(plan[-3:], [*DEPLOYED, *FIRST, *LAST])


class StageMigrationTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Альфа", is_default=True)
        self.wh = Warehouse.objects.create(name="Основной")
        self.customer = Counterparty.objects.create(name="Покупатель")
        self.user = get_user_model().objects.create(username="user")
        self.addCleanup(lambda: migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))

    def invoice(self, number=""):
        return Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer, number=number,
                                      date=date(2026, 12, 1))

    def columns(self):
        with connection.cursor() as cursor:
            return {column.name for column in connection.introspection.get_table_description(
                cursor, "core_numberingchange")}

    def fill(self):
        """Данные, которые были на базе до обновления: номера, учёт, журнал, вид списков."""
        for number in ("00007", "56", "А-1", ""):
            self.invoice(number)
        self.invoice("00100").delete()
        numbering.raise_next(numbering.SERIES["invoice"], self.org, 2026, 200, self.user)
        ListPreference.objects.create(user=self.user, section="invoices", query="status=draft&per_page=50")

    def snapshot(self):
        journal = sorted(NumberingChange.objects.values_list(
            "pk", "doc_type", "action", "year", "organization", "scope", "old_value", "new_value", "coincidences", "user",
            "created_at"))
        return [journal, *(sorted(model.objects.values_list()) for model in
                           (Invoice, UsedNumber, DocumentNumber, NumberingSetting, ListPreference))]

    def test_forward_back_and_again_keep_the_data(self):
        self.fill()
        before = self.snapshot()
        SectionPreference.objects.create(user=self.user, section="sales", last="orders")
        old = migrate(DEPLOYED)
        self.assertEqual(TABLES & set(connection.introspection.table_names()), set())
        self.assertEqual(REUSE_FIELDS & self.columns(), set())
        self.assertEqual(old.get_model("core", "UsedNumber").objects.count(), len(before[2]))
        for _ in range(2):
            migrate(LAST)
            self.assertLessEqual(TABLES, set(connection.introspection.table_names()))
            self.assertLessEqual(REUSE_FIELDS, self.columns())
            self.assertEqual(self.snapshot(), before)
            change = NumberingChange.objects.get()
            self.assertEqual((change.number, change.reason, change.document_id, change.previous_issued_at),
                             ("", "", None, None))
            self.assertFalse(SectionPreference.objects.exists())        # пропадает только выбор вкладки
            migrate(DEPLOYED)
        migrate(LAST)
        self.assertEqual(self.invoice().number, "00200")

    def test_previous_version_writes_the_journal_on_the_new_schema(self):
        """Возврат к прежней версии программы без отката базы: её запись в журнал проходит."""
        migrate(DEPLOYED)
        old = MigrationExecutor(connection).loader.project_state(DEPLOYED).apps
        migrate(LAST)
        old.get_model("core", "NumberingChange").objects.create(
            doc_type="invoice", action="next", year=2026, scope="Счета покупателям: «Альфа»", old_value="00001",
            new_value="00010")
        change = NumberingChange.objects.get()
        self.assertEqual((change.number, change.reason, change.document_id), ("", "", None))

    def test_rollback_is_refused_after_a_reuse(self):
        deleted = self.invoice("00005")
        deleted.delete()
        area = numbering.Area("invoice", 2026, self.org.pk, False)
        conflict = numbering.find_conflict(area, "n:5")
        self.user.is_superuser = True
        self.user.save()
        doc = Invoice(organization=self.org, warehouse=self.wh, customer=self.customer, number="5", date=date(2026, 12, 1))
        doc.numbering_reuse = numbering.Reuse(
            self.user, numbering.issue_reuse(area, "n:5", self.org.pk, None, self.user, conflict), "Причина")
        doc.save()
        before = [self.snapshot(), sorted(NumberingChange.objects.values_list())]
        for target in (FIRST, DEPLOYED):
            with self.subTest(target=target), self.assertRaises(RuntimeError) as caught:
                migrate(target)
            self.assertIn("Откат core.0011", str(caught.exception))
            self.assertIn("Ничего не изменено", str(caught.exception))
            self.assertEqual([self.snapshot(), sorted(NumberingChange.objects.values_list())], before)
            self.assertLessEqual(REUSE_FIELDS, self.columns())
            self.assertLessEqual(TABLES, set(connection.introspection.table_names()))
