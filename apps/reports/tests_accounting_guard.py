"""Защита диагностики от записи, запуск команды, отчёты и сохранность данных.

Всё — на одноразовой тестовой базе с вымышленными данными. TransactionTestCase: защита открывает свою
транзакцию, внутри чужой она обязана отказать.
"""
import hashlib
import io
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.apps import apps
from django.conf import settings
from django.core import mail
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection, connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from apps.partners.models import Counterparty

from .accounting import guard as guard_module
from .accounting import output
from .accounting.guard import GuardError, ReadOnlyGuard, WriteRefused, database_name
from .accounting.registry import CHECKS, NOT_DONE
from .accounting.runner import run
from .accounting.testing import SECRETS, Data

POSTGRES = connection.vendor == "postgresql"


def expected():
    """Имя тестовой базы: у PostgreSQL в нём всегда есть «test», у SQLite в памяти отметка не нужна."""
    return database_name(connection)


def fill():
    """Немного данных с ошибками во всех разделах."""
    d = Data()
    old = d.invoice((d.goods, 2, "4242.42", 5, "20"), (d.goods, 1, 100, 0, "0"))
    paid = d.payment(4000, old)
    d.refund(50, (paid, 50))
    d.refund(10, old=True, party=d.party(accounts=2))
    d.shipment((d.goods, 5, "4242.42"), invoice=old)
    d.shipment()
    d.shipment()
    d.shipment((d.goods, -1, 5), (d.goods, 1, 5, 0, "СЕК"))
    d.payment(-7)
    d.payment(10, purpose="Оплата по счёту № СЕКРЕТ-77 от 01.02.2025")
    d.contract(d.template("Банк [Банк контрагента], [Ставка НДС]"), d.party(accounts=2))
    d.order(d.invoice(), party=d.party())
    d.invoice(contract=d.contract(party=d.party()))
    return d


def table_state():
    """{таблица: отпечаток всех строк} и последовательности — всё, что могла бы изменить запись."""
    state = {}
    with connection.cursor() as cursor:
        for table in sorted(connection.introspection.table_names(cursor)):
            cursor.execute(f"SELECT * FROM {connection.ops.quote_name(table)}")
            rows = sorted(repr(row) for row in cursor.fetchall())
            state[table] = len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest()
        if POSTGRES:
            cursor.execute("SELECT schemaname, sequencename, last_value FROM pg_sequences ORDER BY 1, 2")
        else:
            cursor.execute("SELECT name, seq FROM sqlite_sequence ORDER BY 1")
        state["последовательности"] = cursor.fetchall()
    return state


class ReportTestCase(TransactionTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def report(self, code=0, **options):
        """Запуск команды: (экран, ошибки, JSON, TXT)."""
        out, err = io.StringIO(), io.StringIO()
        values = dict(expected_database=expected(), output=str(self.folder), name="report", overwrite=True,
                      commit="0123abc")
        try:
            call_command("accounting_report", stdout=out, stderr=err, **values | options)
        except CommandError as error:
            self.assertEqual(error.returncode, code, error)
            self.assertIsNone(error.__cause__)
            err.write(str(error))
        else:
            self.assertEqual(code, 0, "ожидался отказ")
        found = self.folder / "report.json"
        data = json.loads(found.read_text(encoding="utf-8")) if found.exists() else None
        text = (self.folder / "report.txt").read_text(encoding="utf-8") if found.exists() else ""
        return out.getvalue(), err.getvalue(), data, text


class SafetyTests(ReportTestCase):
    """Полный запуск ничего не меняет и ничего не делает, кроме чтения."""

    def test_nothing_changes(self):
        fill()
        before = table_state()
        # соединение с PostgreSQL открывает libpq, а не socket: запрет сети ему не мешает
        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("сеть")):
            for with_ids in (False, True):
                _, _, data, _ = self.report(with_ids=with_ids)
                self.assertEqual(data["status"], "complete")
        self.assertEqual(table_state(), before)
        self.assertGreater(len(before), 60)                 # сверялись все таблицы, а не пустой перечень
        self.assertEqual(before["sales_invoice"][0], 3)
        self.assertEqual(mail.outbox, [])

    def test_program_can_write_again(self):
        """После диагностики — и удачной, и отказавшей — соединение снова обычное."""
        self.report()
        Counterparty.objects.create(name="Вымышленный")
        with self.assertRaises(GuardError), ReadOnlyGuard("sklad"):
            pass
        with self.assertRaises(ZeroDivisionError), ReadOnlyGuard(expected()):
            1 / 0
        Counterparty.objects.create(name="Вымышленный")
        self.assertEqual(Counterparty.objects.count(), 2)

    def test_only_reading_is_sent(self):
        """Перечень всех запросов прогона: только чтение, точки сохранения и режим."""
        fill()
        seen = []

        def spy(execute, sql, params, many, context):
            seen.append(sql)
            return execute(sql, params, many, context)

        with ReadOnlyGuard(expected()) as guard, connection.execute_wrapper(spy):
            outcome = run(guard)
            guard.confirm_unchanged()
        self.assertTrue(outcome.complete)
        self.assertEqual({sql.split()[0].upper() for sql in seen} - {"SELECT", "PRAGMA", "SHOW", "SAVEPOINT", "RELEASE"},
                         set())
        self.assertFalse([sql for sql in seen if "FOR UPDATE" in sql or "NEXTVAL" in sql.upper()])

    def test_same_data_same_report(self):
        fill()
        first, second = self.report(with_ids=True)[2], self.report(with_ids=True)[2]
        for data in (first, second):
            for key in ("started_at", "finished_at", "seconds"):
                del data[key]
            for step in data["steps"]:
                del step["seconds"]
        self.assertEqual(first, second)


class RefusalTests(ReportTestCase):
    """Защита не подтвердилась — анализ не начинается, отчёта нет."""

    def refused(self, part, **options):
        with mock.patch("apps.reports.management.commands.accounting_report.run") as analysis:
            _, errors, data, _ = self.report(3, **options)
        analysis.assert_not_called()
        self.assertIsNone(data)
        self.assertIn(part, errors)
        return errors

    def test_wrong_name(self):
        self.refused("не та база", expected_database="sklad_diag")

    def test_working_database(self):
        """Имя рабочей базы, даже указанное верно, не подходит: в нём нет отметки копии."""
        with mock.patch.object(guard_module, "database_name", return_value="sklad"), \
                mock.patch.object(guard_module, "in_memory", return_value=False):
            errors = self.refused("нет отметки копии", expected_database="sklad")
        self.assertNotIn(str(connection.settings_dict["NAME"]), errors)

    def test_copy_mark(self):
        for name, good in (("sklad", False), ("sklad_diag", True), ("sklad_check", True), ("test_sklad", True),
                           ("sklad-copy-2", True), ("latest", False), ("contest", False), ("checkout", False),
                           ("diag.sqlite3", True), ("db.sqlite3", False)):
            self.assertEqual(bool(guard_module.COPY_MARK.search(name)), good, name)

    def test_second_database_router_and_pool(self):
        with mock.patch.dict(connections.settings, other=connections.settings["default"]):
            self.refused("несколько баз")
        with mock.patch.object(guard_module, "settings", SimpleNamespace(DATABASE_ROUTERS=["apps.other.Router"])):
            self.refused("несколько баз")
        with mock.patch.dict(connection.settings_dict, OPTIONS={"pool": True}):
            self.refused("пул соединений")

    def test_other_dbms(self):
        with mock.patch.object(connection, "vendor", "mysql"):
            self.refused("не предусмотрена")

    def test_open_transaction(self):
        with transaction.atomic():
            self.refused("транзакция уже открыта")

    def test_mode_is_not_confirmed(self):
        """База ответила, что запись возможна, — например, защиту молча не приняла."""
        real = ReadOnlyGuard._rows

        def answer(guard, sql):
            rows = real(guard, sql)
            if "transaction_read_only" in sql:
                return [(rows[0][0], "off", *rows[0][2:])]
            return [(0,)] if sql == "PRAGMA query_only" else rows

        with mock.patch.object(ReadOnlyGuard, "_rows", answer):
            self.refused("не подтвердила режим")

    @skipUnless(POSTGRES, "у SQLite базу определяет файл")
    def test_server_opened_another_database(self):
        """Имя сверяется ещё раз — уже по ответу сервера."""
        real = ReadOnlyGuard._rows

        def answer(guard, sql):
            rows = real(guard, sql)
            return [("sklad", *rows[0][1:])] if "current_database" in sql else rows

        with mock.patch.object(ReadOnlyGuard, "_rows", answer):
            self.refused("открыл не ту базу")

    def test_other_schema(self):
        """Миграции не применены или неизвестны программе: команда их не выполняет, а отказывается."""
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO django_migrations (app, name, applied) VALUES ('sales', '9999_later', %s)",
                           ["2026-01-01 00:00:00+00:00"])
        self.addCleanup(self._forget, "9999_later")
        self.refused("неизвестных программе — 1")
        self._forget("9999_later")
        last = sorted(name for app, name in guard_module.MigrationLoader(connection).disk_migrations if app == "sales")[-1]
        self._forget(last)
        self.addCleanup(self._remember, last)
        self.refused("не применено миграций — 1")
        self.assertNotIn(last, self._applied())

    def _forget(self, name):
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM django_migrations WHERE app = 'sales' AND name = %s", [name])

    def _remember(self, name):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO django_migrations (app, name, applied) VALUES ('sales', %s, %s)",
                           [name, "2026-01-01 00:00:00+00:00"])

    def _applied(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT name FROM django_migrations WHERE app = 'sales'")
            return {row[0] for row in cursor.fetchall()}

    def test_written_data_cancels_the_report(self):
        """После анализа база сообщила о записи — отчёт не сохраняется."""
        real = ReadOnlyGuard._rows

        def answer(guard, sql):
            if "txid_current_if_assigned" in sql:
                return [("on", 777)]
            return real(guard, sql)

        def dirty(guard, *args):
            guard._changes = -1
            return run(guard, *args)

        with mock.patch.object(ReadOnlyGuard, "_rows", answer), \
                mock.patch("apps.reports.management.commands.accounting_report.run", dirty):
            _, errors, data, _ = self.report(3)
        self.assertIn("не подтвердила, что диагностика ничего не записала", errors)
        self.assertIsNone(data)


class WriteAttemptTests(TransactionTestCase):
    """Запись внутри диагностики отклоняют и программа, и сама база."""

    def test_program_layer(self):
        Counterparty.objects.create(name="Придуманный")
        with ReadOnlyGuard(expected()):
            for attempt in (lambda: Counterparty.objects.create(name="Вымышленный"),
                            lambda: Counterparty.objects.update(name="Вымышленный"),
                            lambda: Counterparty.objects.all().delete(),
                            lambda: Counterparty.objects.bulk_create([Counterparty(name="Вымышленный")])):
                with self.assertRaises(WriteRefused), transaction.atomic():
                    attempt()
        self.assertEqual(list(Counterparty.objects.values_list("name", flat=True)), ["Придуманный"])

    def test_database_layer(self):
        """Первый слой отключён: отказывает уже база."""
        statements = ["INSERT INTO partners_counterparty (name) VALUES ('x')", "DELETE FROM partners_counterparty",
                      "UPDATE partners_counterparty SET name = 'x'", "CREATE TABLE leak (id integer)",
                      "DROP TABLE partners_bankaccount"]
        if POSTGRES:
            statements += ["SELECT nextval('partners_counterparty_id_seq')",
                           "SELECT setval('partners_counterparty_id_seq', 999)", "CREATE TEMP TABLE ok (id integer)",
                           "SELECT 1 FROM partners_counterparty FOR UPDATE", "TRUNCATE partners_counterparty CASCADE",
                           "SET TRANSACTION READ WRITE"]
        else:
            statements += ["PRAGMA query_only = OFF", "PRAGMA user_version = 5", "ATTACH DATABASE ':memory:' AS other",
                           "CREATE TEMP TABLE leak (id integer)"]
        before = table_state()
        with mock.patch.object(ReadOnlyGuard, "_only_reading",
                               lambda guard, execute, sql, params, many, context: execute(sql, params, many, context)):
            with ReadOnlyGuard(expected()):
                for sql in statements:
                    if sql.startswith("CREATE TEMP") and POSTGRES:
                        continue                                # временная таблица PostgreSQL базу не меняет
                    with self.subTest(sql), self.assertRaises(DatabaseError), transaction.atomic(), \
                            connection.cursor() as cursor:
                        cursor.execute(sql)
        self.assertEqual(table_state(), before)

    @skipUnless(POSTGRES, "база в памяти одна на все соединения")
    def test_every_new_connection_is_protected(self):
        """Соединение другого потока тоже получает режим «только чтение»."""
        result = []

        def work():
            other = connections["default"]
            try:
                with other.cursor() as cursor:
                    cursor.execute("INSERT INTO partners_counterparty (name) VALUES ('x')")
            except DatabaseError as error:
                result.append(type(error.__cause__).__name__)
            finally:
                other.close()

        with ReadOnlyGuard(expected()):
            thread = threading.Thread(target=work)
            thread.start()
            thread.join()
        self.assertEqual(result, ["ReadOnlySqlTransaction"])

    @skipUnless(POSTGRES, "роли есть только в PostgreSQL")
    def test_role_that_may_only_read(self):
        """Рекомендованная для копии роль с одними правами на чтение: всё нужное ей доступно."""
        fill()
        owner = {key: connection.settings_dict[key] for key in ("USER", "PASSWORD")}
        with connection.cursor() as cursor:
            cursor.execute("DROP ROLE IF EXISTS diag_reader")
            cursor.execute("CREATE ROLE diag_reader LOGIN PASSWORD 'diag-reader-test'")
            cursor.execute("GRANT USAGE ON SCHEMA public TO diag_reader")
            cursor.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO diag_reader")
        try:
            connection.close()
            connection.settings_dict.update(USER="diag_reader", PASSWORD="diag-reader-test")
            with ReadOnlyGuard(expected()) as guard:
                outcome = run(guard)
                guard.confirm_unchanged()
            self.assertEqual(outcome.failures, {})
        finally:
            connection.close()
            connection.settings_dict.update(owner)
            with connection.cursor() as cursor:
                cursor.execute("DROP OWNED BY diag_reader")
                cursor.execute("DROP ROLE diag_reader")


class InterruptionTests(ReportTestCase):
    def test_interrupted_in_the_middle(self):
        """Прерывание: готовое сохраняется, остальное честно помечается, код завершения — 5."""
        fill()
        before = table_state()
        self._patched_steps("goods_back", KeyboardInterrupt)
        self.assertEqual(table_state(), before)

    def _patched_steps(self, name, error):
        from dataclasses import replace

        from .accounting import runner

        def fail(world, out):
            raise error("СЕКРЕТ 4242.42")

        steps = tuple(replace(step, run=fail) if step.name == name else step for step in runner.STEPS)
        with mock.patch("apps.reports.management.commands.accounting_report.run",
                        lambda guard, *args: run(guard, *args, steps=steps)):
            screen, errors, data, text = self.report(5 if error is KeyboardInterrupt else 4)
        failed = {check["id"] for check in data["checks"] if check["status"] == NOT_DONE}
        self.assertIn("D-LINK-01", failed)
        self.assertNotIn("СЕКРЕТ", screen + errors + text + json.dumps(data, ensure_ascii=False))
        for check in data["checks"]:
            if check["id"] in failed:
                self.assertEqual((check["cases"], check["checked"], check["category"]), (None, None, NOT_DONE))
        self.assertIn("ПРОВЕРКА НЕ ВЫПОЛНЕНА", text)
        return data, failed

    def test_interruption_stops_the_rest(self):
        data, failed = self._patched_steps("goods_back", KeyboardInterrupt)
        self.assertEqual(data["status"], "interrupted")
        self.assertGreaterEqual(failed, {"D-LINK-01", "D-BANK-01", "D-BANK-05", "D-LINK-08"})
        self.assertNotIn("D-PAY-01", failed)

    def test_technical_error_does_not_stop_the_rest(self):
        data, failed = self._patched_steps("goods_back", ValueError)
        self.assertEqual(data["status"], "partial")
        self.assertEqual(failed, {"D-LINK-01", "D-LINK-02", "D-LINK-03", "D-CALC-07", "D-TAX-09"})
        reason = next(check["failure"] for check in data["checks"] if check["id"] == "D-LINK-01")
        self.assertEqual(reason, "техническая ошибка ValueError, шаг «возвраты товара»")

    def test_error_in_the_database_keeps_the_transaction(self):
        """Ошибка запроса откатывает только свой шаг: у PostgreSQL иначе не прошёл бы ни один следующий."""
        from dataclasses import replace

        from .accounting import runner

        def broken(world, out):
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table")

        steps = tuple(replace(step, run=broken) if step.name == "products" else step for step in runner.STEPS)
        with ReadOnlyGuard(expected()) as guard:
            outcome = run(guard, steps=steps)
            guard.confirm_unchanged()
        self.assertEqual(set(outcome.failures), {"D-TAX-05", "D-TAX-06", "D-TAX-07"})

    def test_stop_signal(self):
        """Остановка контейнера (SIGTERM) — то же прерывание; после команды обработчик прежний."""
        before = signal.getsignal(signal.SIGTERM)

        def analysis(guard, *args):
            signal.raise_signal(signal.SIGTERM)

        with mock.patch("apps.reports.management.commands.accounting_report.run", analysis):
            _, errors, data, _ = self.report(5)
        self.assertIsNone(data)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_unexpected_error_hides_its_text(self):
        with mock.patch("apps.reports.management.commands.accounting_report.run",
                        side_effect=RuntimeError("СЕКРЕТ host=db password=x")):
            screen, errors, data, _ = self.report(1)
        self.assertIn("RuntimeError", errors)
        self.assertNotIn("СЕКРЕТ", screen + errors)


class PrivacyTests(ReportTestCase):
    def test_standard_report_has_no_personal_data(self):
        fill()
        for with_ids in (False, True):
            screen, errors, data, text = self.report(with_ids=with_ids)
            everything = screen + errors + text + json.dumps(data, ensure_ascii=False)
            for secret in SECRETS:
                self.assertNotIn(secret, everything, secret)
            for value in self._stored_texts():
                self.assertNotIn(value, everything)

    def _stored_texts(self):
        """Все содержательные тексты базы: реквизиты, номера, назначения, комментарии."""
        from django.db.models import CharField, TextField

        found = set()
        for model in apps.get_models():
            if model._meta.app_label not in ("core", "partners", "sales", "finance", "orders", "catalog", "purchases"):
                continue
            for field in model._meta.concrete_fields:
                if isinstance(field, (CharField, TextField)) and not field.choices:
                    found |= {str(value) for value in model._base_manager.values_list(field.attname, flat=True) if value}
        self.assertGreater(len(found), 30)
        return {value for value in found if len(value) > 4}

    def test_standard_report_has_no_ids(self):
        fill()
        _, _, data, text = self.report()
        self.assertFalse([check["id"] for check in data["checks"] if "ids" in check or "examples" in check])
        self.assertNotIn("population_ids", data)
        self.assertNotIn("id, ", text)

    def test_connection_parameters_are_not_shown(self):
        _, _, data, text = self.report()
        everything = json.dumps(data, ensure_ascii=False) + text
        for key in ("HOST", "PORT", "PASSWORD", "NAME", "USER"):
            value = str(connection.settings_dict[key])
            if value:
                self.assertNotIn(value, everything, key)

    def test_queries_are_not_logged(self):
        """DEBUG включён, журнал запросов — тоже: значения всё равно не попадают."""
        fill()
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger("django.db.backends")
        logger.addHandler(handler)
        level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with override_settings(DEBUG=True):
                self.report()
        finally:
            logger.removeHandler(handler)
            logger.setLevel(level)
        self.assertEqual(stream.getvalue(), "")


class OutputTests(ReportTestCase):
    def test_counts_are_complete_examples_are_not(self):
        d = Data()
        payments = [d.payment(-1) for _ in range(7)]
        _, _, data, text = self.report(with_ids=True, examples=3)
        check = next(check for check in data["checks"] if check["id"] == "D-PAY-13")
        self.assertEqual((check["cases"], check["objects"]), (7, {"payment": 7}))
        self.assertEqual(check["examples"], {"payment": [payment.pk for payment in payments[:3]]})
        self.assertEqual(check["ids"], {"payment": f"{payments[0].pk}-{payments[-1].pk}"})
        self.assertIn("и ещё 4", text)

    def test_structure(self):
        fill()
        screen, _, data, text = self.report()
        self.assertEqual(set(data), {
            "format", "format_version", "tool_version", "program_commit", "database", "started_at", "finished_at",
            "seconds", "queries", "status", "with_ids", "protection", "population", "rates", "affected_documents",
            "checks", "steps", "limits"})
        self.assertEqual([check["id"] for check in data["checks"]], [check.id for check in CHECKS])
        self.assertEqual(data["program_commit"], "0123abc")
        self.assertEqual(data["database"]["vendor"], connection.vendor)
        for check in CHECKS:
            self.assertIn(check.id, text)
        for part in ("Только чтение", "Что найдено", "Главное"):
            self.assertIn(part, screen)

    def test_nothing_is_overwritten(self):
        self.report()
        before = (self.folder / "report.json").read_bytes()
        _, errors, _, _ = self.report(2, overwrite=False)
        self.assertIn("уже есть", errors)
        self.assertEqual((self.folder / "report.json").read_bytes(), before)
        self.report(overwrite=False, name="second")
        self.assertEqual({path.name for path in self.folder.iterdir()},
                         {"report.json", "report.txt", "second.json", "second.txt"})

    def test_folder(self):
        for folder in (settings.BASE_DIR, Path(settings.BASE_DIR) / "docs"):
            _, errors, _, _ = self.report(2, output=str(folder))
            self.assertIn("в репозитории", errors)
        self.assertIn("не найдена", self.report(2, output=str(self.folder / "нет"))[1])
        (self.folder / ".git").mkdir()
        self.assertIn("в репозитории", self.report(2)[1])

    def test_name_cannot_leave_the_folder(self):
        for name in ("../report", "a/b", "a\\b", ".hidden", "", "C:x"):
            if name:
                self.report(2, name=name)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_arguments(self):
        self.report(2, chunk=0)
        self.report(2, examples=-1)
        self.report(2, commit="не хеш")
        with self.assertRaises(CommandError):
            call_command("accounting_report")

    def test_no_repair_options(self):
        """Ключей исправления нет и быть не может."""
        from .management.commands.accounting_report import Command

        options = {option for action in Command().create_parser("manage.py", "accounting_report")._actions
                   for option in action.option_strings}
        self.assertFalse([option for option in options if re.match("--?(fix|repair|apply|write|update|delete)", option)])

    def test_screen_only(self):
        screen, _, data, _ = self.report(output=None)
        self.assertIn("Диагностика выполнена полностью", screen)
        self.assertIsNone(data)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_unfinished_file_is_not_left(self):
        with mock.patch.object(output.os, "replace", side_effect=OSError):
            _, errors, data, _ = self.report(2)
        self.assertIn("сохранить не удалось", errors)
        self.assertIsNone(data)


@skipUnless(connection.vendor == "sqlite", "отдельный файл SQLite")
class SqliteFileTests(SimpleTestCase):
    """Настоящий запуск отдельным процессом на файле: так команду запустит человек."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name).resolve()
        cls.database = cls.folder / "sklad_diag.sqlite3"
        cls.manage("migrate", "-v0", check=True)

    @classmethod
    def manage(cls, *args, database=None, check=False):
        path = (database or cls.database).as_posix()
        environment = os.environ | {"DATABASE_URL": f"sqlite:///{path}", "PYTHONIOENCODING": "utf-8"}
        return subprocess.run([sys.executable, "manage.py", *args], cwd=settings.BASE_DIR, env=environment, check=check,
                              capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL)

    def test_file_is_not_touched(self):
        before = self.database.read_bytes()
        result = self.manage("accounting_report", "--expected-database", "sklad_diag.sqlite3",
                             "--output", str(self.folder), "--name", "file")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.database.read_bytes(), before)
        data = json.loads((self.folder / "file.json").read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "complete")
        self.assertRegex(data["program_commit"] or "", "^([0-9a-f]{40})?$")
        self.assertEqual({path.name for path in self.folder.iterdir()} - {"file.json", "file.txt"},
                         {"sklad_diag.sqlite3"})

    def test_exit_codes(self):
        run_report = lambda *args, **options: self.manage("accounting_report", *args, **options).returncode     # noqa: E731
        self.assertEqual(run_report(), 2)
        self.assertEqual(run_report("--expected-database", "sklad.sqlite3"), 3)
        self.assertEqual(run_report("--expected-database", "sklad_diag.sqlite3", "--output", str(self.folder / "нет")), 2)

    def test_missing_file_is_not_created(self):
        missing = self.folder / "other_diag.sqlite3"
        result = self.manage("accounting_report", "--expected-database", missing.name, database=missing)
        self.assertEqual(result.returncode, 3)
        self.assertIn("файл базы не найден", result.stderr)
        self.assertFalse(missing.exists())

    def test_working_file_name(self):
        """db.sqlite3 — имя рабочей базы разработчика."""
        working = self.folder / "db.sqlite3"
        working.write_bytes(self.database.read_bytes())
        self.addCleanup(working.unlink)
        result = self.manage("accounting_report", "--expected-database", "db.sqlite3", database=working)
        self.assertEqual(result.returncode, 3)
        self.assertIn("нет отметки копии", result.stderr)

    def test_file_is_opened_for_reading(self):
        """Второй слой без первого: файл открыт с mode=ro, запись отклоняет сама SQLite."""
        code = ("import sqlite3; from django.db import connection; from unittest import mock\n"
                "from apps.reports.accounting import guard\n"
                "with mock.patch.object(guard, '_protect', lambda c: None), "
                "mock.patch.object(guard.ReadOnlyGuard, '_check_mode', lambda g: None), "
                "guard.ReadOnlyGuard('sklad_diag.sqlite3'):\n"
                "    try: connection.connection.execute('CREATE TABLE leak (id integer)')\n"
                "    except sqlite3.OperationalError as error: print(error)\n")
        result = self.manage("shell", "--no-imports", "-c", code)
        self.assertIn("readonly database", result.stdout, result.stderr)
