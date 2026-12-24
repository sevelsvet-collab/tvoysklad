"""Нумерация счетов: миграции core.0009 и sales.0013, откат (п. 13,
docs/organization-numbering-plan.md — «Установка» и «Откат»). SQLite и PostgreSQL.

Обратный ход допускается только из доказанно безопасного состояния; в остальных отказ ничего
не меняет — учёт, журнал, режимы и счета остаются как были. Воспроизводят дефект аудита
(docs/organization-numbering-audit.md, раздел 4): после отката sales.0013 новая версия писала
историю, а откат core.0009 молча удалял её.
"""
import io
from contextlib import redirect_stdout
from datetime import date

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TransactionTestCase

from apps.core import numbering
from apps.core.models import DocumentNumber, NumberingChange, NumberingSetting, UsedNumber

from .models import Invoice, Shipment
from .tests_numbering import D, SHARED, NumberingWorld

BEFORE = [("core", "0008_organization_okpo_signers"), ("sales", "0012_shipment_torg12_basis_blank")]
SALES_BEFORE = [("sales", "0012_shipment_torg12_basis_blank")]
CORE_BEFORE = [("core", "0008_organization_okpo_signers")]
# вперёд — вместе с последней миграцией core: проверки ниже выполняет текущая программа, ей нужна вся схема
AFTER = [("sales", "0013_invoice_organization_numbering"), ("core", "0011_numbering_reuse")]
NEW_TABLES = {"core_numberingsetting", "core_shareddocumentnumber", "core_usednumber", "core_numberingchange"}
SERIES = numbering.SERIES["invoice"]
INT_MAX = 2_147_483_647


def migrate(target):
    out = io.StringIO()
    with redirect_stdout(out):
        MigrationExecutor(connection).migrate(target)
    return MigrationExecutor(connection).loader.project_state(target).apps, out.getvalue()


class InstalledMigrationsTests(SimpleTestCase):
    """Миграции пакета — только поверх уже установленных. Установленную нельзя переименовать, удалить или
    поставить после новой: база, где она применена, перестала бы обновляться (InconsistentMigrationHistory)."""

    INSTALLED = {("core", "0008_organization_okpo_signers"), ("sales", "0011_torg12_details"),
                 ("finance", "0008_mark_old_refunds")}
    PACKAGE = {("core", "0009_organization_numbering"), ("sales", "0012_shipment_torg12_basis_blank"),
               ("sales", "0013_invoice_organization_numbering"), ("sales", "0014_shipment_invoice_protect"),
               ("finance", "0009_payment_invoice_protect")}

    def test_package_goes_after_installed_migrations(self):
        loader = MigrationLoader(None)
        self.assertEqual(loader.detect_conflicts(), {})
        self.assertLessEqual(self.INSTALLED | self.PACKAGE, set(loader.graph.nodes))
        before = {node for installed in self.INSTALLED for node in loader.graph.forwards_plan(installed)}
        self.assertEqual(before & self.PACKAGE, set())
        for app, name in self.INSTALLED:
            first = min(number for number in self.PACKAGE if number[0] == app)
            self.assertIn((app, name), loader.graph.forwards_plan(first))
        # учёт номеров (таблицы core) — раньше заполнения из счетов; PROTECT платежа — после PROTECT отгрузки
        plan = loader.graph.forwards_plan(("finance", "0009_payment_invoice_protect"))
        self.assertLess(plan.index(("core", "0009_organization_numbering")),
                        plan.index(("sales", "0013_invoice_organization_numbering")))
        self.assertIn(("sales", "0014_shipment_invoice_protect"), plan)


class MigrationTests(NumberingWorld, TransactionTestCase):
    def setUp(self):
        self.make_world()
        self.addCleanup(lambda: migrate(MigrationExecutor(connection).loader.graph.leaf_nodes()))

    def tables(self):
        return {name for name in connection.introspection.table_names() if name in NEW_TABLES}

    def counter_type(self):
        if connection.vendor != "postgresql":
            return None
        with connection.cursor() as cursor:
            cursor.execute("SELECT data_type FROM information_schema.columns WHERE table_name = 'core_documentnumber' "
                           "AND column_name = 'last_number'")
            return cursor.fetchone()[0]

    def old_data(self, counter=40):
        """Счета и счётчики, записанные прежней версией (схема до нумерации по организациям)."""
        old_apps, _ = migrate(BEFORE)
        OldInvoice = old_apps.get_model("sales", "Invoice")
        OldCounter = old_apps.get_model("core", "DocumentNumber")
        values = {"warehouse_id": self.wh.pk, "customer_id": self.customer.pk}
        self.old = {}
        for name, org, number, day in (("a1", self.alfa, "00001", D), ("a7", self.alfa, "00007", D),
                                       ("a7b", self.alfa, "7", D), ("sup", self.alfa, "²", D),
                                       ("b1", self.beta, "00001", D), ("y3", self.alfa, "00003", date(2025, 2, 2))):
            self.old[name] = OldInvoice.objects.create(organization_id=org.pk, number=number, date=day, **values).pk
        OldCounter.objects.create(organization_id=self.alfa.pk, doc_type="invoice", year=2026, last_number=counter)
        return self.snapshot()

    def snapshot(self):
        state = [list(Invoice.objects.order_by("pk").values_list("pk", "number", "date", "organization_id")),
                 list(DocumentNumber.objects.order_by("pk").values_list("organization_id", "doc_type", "year",
                                                                        "last_number"))]
        if self.tables() == NEW_TABLES:
            state += [list(UsedNumber.objects.order_by("pk").values_list("pk", "organization_id", "year", "key",
                                                                         "doc_id")),
                      list(NumberingChange.objects.order_by("pk").values_list("pk", "action", "new_value")),
                      list(NumberingSetting.objects.order_by("pk").values_list("doc_type", "mode", "changed_at"))]
        return state

    # ----- вперёд

    def test_forward_keeps_numbers_reports_and_counts(self):
        before = self.old_data(counter=INT_MAX)                 # наибольший, что помещался в прежнее поле
        self.assertEqual(self.tables(), set())
        _, out = migrate(AFTER)
        self.assertEqual(self.snapshot()[:2], before)           # номера, даты, счётчики — как были
        self.assertEqual(self.counter_type(), "bigint" if connection.vendor == "postgresql" else None)
        self.assertIn("повторы номера счёта внутри организации и года — 1 (счетов: 2)", out)
        self.assertIn(f"id {self.old['a7']} «00007», id {self.old['a7b']} «7»", out)
        self.assertIn("совпадения номеров счетов у разных организаций — 1", out)
        self.assertEqual(NumberingSetting.objects.get(doc_type="invoice").mode, NumberingSetting.MODE_ORGANIZATION)
        used = sorted(UsedNumber.objects.values_list("organization_id", "year", "key", "doc_id"))
        self.assertEqual(used, sorted([(self.alfa.pk, 2026, "n:1", self.old["a1"]), (self.alfa.pk, 2026, "n:7", self.old["a7"]),
                                       (self.alfa.pk, 2026, "t:²", self.old["sup"]), (self.beta.pk, 2026, "n:1", self.old["b1"]),
                                       (self.alfa.pk, 2025, "n:3", self.old["y3"])]))
        self.assertEqual(self.invoice(self.alfa).number, "2147483648")      # bigint: дальше прежнего предела
        Invoice.objects.get(pk=self.old["y3"]).delete()
        self.assertEqual(self.invoice(self.alfa, day=date(2025, 3, 3)).number, "00004")
        self.assertEqual(self.edit(Invoice.objects.get(pk=self.old["a7b"]), comment="повтор сохраняется").status_code,
                         302)

    def test_forward_reports_values_beyond_range(self):
        self.old_data()
        old_apps, _ = migrate(BEFORE)
        OldInvoice = old_apps.get_model("sales", "Invoice")
        big = OldInvoice.objects.create(organization_id=self.beta.pk, number="1234567890123456789", date=D,
                                        warehouse_id=self.wh.pk, customer_id=self.customer.pk)
        if connection.vendor == "sqlite":                       # прежнее поле на SQLite вмещало и такие счётчики
            old_apps.get_model("core", "DocumentNumber").objects.filter(organization_id=self.alfa.pk).update(
                last_number=5 * 10 ** 18)
        _, out = migrate(AFTER)
        self.assertIn("значения больше 18 значащих цифр", out)
        self.assertIn(f"«Бета»: счёт id {big.pk} «1234567890123456789»", out)
        self.assertEqual(Invoice.objects.get(pk=big.pk).number, "1234567890123456789")
        with self.assertRaisesMessage(numbering.NumberingError, "остановлена"):
            self.invoice(self.beta)
        if connection.vendor == "sqlite":
            self.assertIn(f"«Альфа»: счётчик {5 * 10 ** 18}", out)
            with self.assertRaisesMessage(numbering.NumberingError, "остановлена"):
                self.invoice(self.alfa)
            self.assertEqual(DocumentNumber.objects.get(organization=self.alfa).last_number, 5 * 10 ** 18)

    # ----- назад

    def test_rollback_right_after_migration_and_again_forward(self):
        before = self.old_data()
        migrate(AFTER)
        used = sorted(UsedNumber.objects.values_list("organization_id", "year", "key", "doc_id"))
        migrate(SALES_BEFORE)                                    # промежуточное состояние: схема core есть
        self.assertEqual(self.tables(), NEW_TABLES)
        self.assertFalse(UsedNumber.objects.exists())            # учёт счетов выводим из счетов — удалён
        self.assertFalse(NumberingSetting.objects.exists())      # строка режима по умолчанию — тоже
        migrate(BEFORE)
        self.assertEqual(self.tables(), set())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.counter_type(), "integer" if connection.vendor == "postgresql" else None)
        migrate(AFTER)
        self.assertEqual(sorted(UsedNumber.objects.values_list("organization_id", "year", "key", "doc_id")), used)

    def assert_refused(self, change, reason):
        self.old_data()
        migrate(AFTER)
        change()
        state = self.snapshot()
        with self.assertRaises(RuntimeError) as caught:
            migrate(BEFORE)
        text = str(caught.exception)
        self.assertNotIn("откатывайте код", text)               # прежний неверный совет (аудит, п. 4)
        self.assertIn("исправляйте вперёд", text)
        self.assertIn("Ничего не изменено", text)
        self.assertIn(reason, text)
        self.assertEqual(self.tables(), NEW_TABLES)
        self.assertEqual(self.snapshot(), state)                 # учёт, журнал, режим, счета — как были
        return caught.exception

    def test_rollback_refused_after_create_and_delete(self):
        def change():
            doc = self.invoice(self.alfa)
            doc.delete()

        self.assert_refused(change, "номеров, которых нет у существующих счетов")

    def test_rollback_refused_after_number_change(self):
        def change():
            doc = Invoice.objects.get(pk=self.old["a1"])
            doc.number = "00002"
            doc.save()

        self.assert_refused(change, "номеров, которых нет у существующих счетов")

    def test_rollback_refused_after_organization_change(self):
        def change():
            doc = Invoice.objects.get(pk=self.old["sup"])
            doc.organization = self.beta
            doc.save()

        error = self.assert_refused(change, "перенесённые в другую организацию или год")
        self.assertIn(f"документы id {self.old['sup']})", str(error))

    def test_rollback_refused_after_year_change(self):
        def change():
            doc = Invoice.objects.get(pk=self.old["a7"])
            doc.date = date(2025, 6, 1)
            doc.save()

        self.assert_refused(change, "перенесённые в другую организацию или год")

    def test_rollback_refused_after_shared_mode_on_and_back(self):
        def change():
            for mode in (SHARED, NumberingSetting.MODE_ORGANIZATION):
                digest = numbering.mode_preview(SERIES, mode, 2026)["digest"]
                numbering.switch_mode(SERIES, mode, 2026, digest, self.people["admin"])

        error = self.assert_refused(change, "режим нумерации менялся (invoice)")
        self.assertIn("в журнале нумерации 2 записей", str(error))
        self.assertIn("небезопасна (и в раздельном режиме)", str(error))

    def test_rollback_refused_after_raising_next(self):
        self.assert_refused(lambda: numbering.raise_next(SERIES, self.alfa, 2026, 100, self.people["admin"]),
                            "в журнале нумерации 1 записей")

    def test_blank_basis_stops_package_rollback_before_anything_is_undone(self):
        """«Не печатать» запрещает откат sales.0012, а sales.0013 откатывается раньше неё. Отказ — уже на 0013:
        иначе учёт номеров и режим были бы стёрты, хотя откат не состоялся."""
        self.old_data()
        migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        shipment = Shipment.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer,
                                           torg12_basis_blank=True)
        before = self.snapshot()
        with self.assertRaisesMessage(RuntimeError, "отгрузок с основанием ТОРГ-12 «не печатать» — 1") as refused:
            migrate([("sales", "0011_torg12_details")])
        self.assertIn("Откат sales.0013", str(refused.exception))
        self.assertIn("Ничего не изменено", str(refused.exception))
        self.assertEqual(self.snapshot(), before)
        migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        self.assertEqual(self.snapshot(), before)
        # без таких отгрузок откат всего пакета проходит, документы на месте
        Shipment.objects.filter(pk=shipment.pk).update(torg12_basis_blank=False)
        migrate([("sales", "0011_torg12_details"), ("core", "0008_organization_okpo_signers")])
        self.assertEqual(self.tables(), set())
        self.assertEqual(self.snapshot(), before[:2])

    def test_gap_between_sales_and_core_rollback(self):
        """sales.0013 откатана (можно — сразу после установки), новая версия продолжила писать:
        удалённый счёт оставил номер в учёте. Откат core.0009 проверяет таблицы сам и отказывает —
        история не удаляется; исправление вперёд восстанавливает учёт."""
        self.old_data()
        migrate(AFTER)
        migrate(SALES_BEFORE)
        doc = self.invoice(self.alfa)
        deleted_pk, deleted_number = doc.pk, doc.number
        doc.delete()
        state = self.snapshot()
        with self.assertRaisesMessage(RuntimeError, "в учёте использованных номеров 1 записей (invoice)") as caught:
            migrate(CORE_BEFORE)
        self.assertIn("Если sales.0013 уже откатана", str(caught.exception))
        self.assertEqual(self.tables(), NEW_TABLES)
        self.assertEqual(self.snapshot(), state)
        migrate(AFTER)                                           # исправление вперёд
        row = UsedNumber.objects.get(doc_id=deleted_pk)
        self.assertEqual((row.organization_id, row.number), (self.alfa.pk, deleted_number))
        with self.assertRaises(numbering.NumberTaken):
            self.invoice(self.alfa, deleted_number)

    def test_counter_beyond_old_field(self):
        """Ручной номер больше 2 147 483 647 поднял счётчик. На PostgreSQL прежнее поле (integer) его
        не вмещает: откат core.0009 отказывает, sales.0013 к этому моменту откатана без потерь —
        исправление вперёд восстанавливает учёт. На SQLite integer 64-битный — откат проходит."""
        self.old_data()
        migrate(AFTER)
        self.invoice(self.alfa, "3000000000")
        if connection.vendor == "postgresql":
            with self.assertRaisesMessage(RuntimeError, f"счётчики больше {INT_MAX} не поместятся в прежнее поле"):
                migrate(BEFORE)
            self.assertEqual(self.tables(), NEW_TABLES)
            self.assertEqual(DocumentNumber.objects.get(organization=self.alfa, doc_type="invoice").last_number,
                             3_000_000_000)
            migrate(AFTER)
        else:
            migrate(BEFORE)
            self.assertEqual(self.tables(), set())
            migrate(AFTER)
        self.assertEqual(self.invoice(self.alfa).number, "3000000001")
        self.assertTrue(UsedNumber.objects.filter(key="n:3000000000").exists())
