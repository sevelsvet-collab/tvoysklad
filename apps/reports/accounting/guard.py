"""Защита диагностики от записи. Не подтвердилась — анализ не начинается.

Слои, от внешнего к внутреннему:

1. Настроена одна база, без маршрутизации. Имя совпадает с указанным в команде, и в нём есть отметка
   копии (diag, check, test, copy): рабочую базу так не называют, поэтому случайно на ней не запуститься.
2. Каждое новое соединение, в том числе в другом потоке, сразу получает режим «только чтение».
   PostgreSQL — режим сеанса, SQLite — файл открыт с mode=ro, PRAGMA query_only и запрет на уровне
   разбора запроса (authorizer).
3. Весь анализ — в одной транзакции. PostgreSQL: REPEATABLE READ READ ONLY, все проверки видят одно
   состояние базы. Действующий режим читается из базы до анализа и ещё раз после него.
4. Программа отправляет в базу только чтение; остальное отклоняется до отправки.
5. После анализа база подтверждает, что транзакция ничего не записала, и транзакция откатывается.

Сообщения не содержат имён, адресов и параметров подключения: они попадают в журналы.
"""
import logging
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connections, transaction
from django.db.backends.signals import connection_created
from django.db.migrations.loader import MigrationLoader

ALIAS = "default"
COPY_MARK = re.compile(r"(?<![a-z])(diag|check|test|copy)(?![a-z])", re.IGNORECASE)
READING = re.compile(r"\s*\(*\s*(SELECT|SHOW|SAVEPOINT|RELEASE|ROLLBACK TO|"
                     r"PRAGMA (query_only|database_list|foreign_key_check)\s*$)", re.IGNORECASE)
SQLITE_PRAGMAS = {"query_only", "database_list", "foreign_key_check"}
SQLITE_READING = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
                  sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}


class GuardError(Exception):
    """Защита не подтверждена. Текст безопасен для журнала."""


class WriteRefused(Exception):
    """Попытка записи во время диагностики — ошибка в самой диагностике."""


def _authorize(action, first, second, database, trigger):
    if action in SQLITE_READING:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and first in SQLITE_PRAGMAS and second is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _protect(connection):
    """Режим «только чтение» для всего соединения."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    else:
        connection.connection.execute("PRAGMA query_only = ON")
        connection.connection.set_authorizer(_authorize)


def _on_connect(sender, connection, **kwargs):
    _protect(connection)


def in_memory(connection):
    return connection.vendor == "sqlite" and connection.is_in_memory_db()


def database_name(connection):
    """Имя базы для сверки: у SQLite — имя файла, у базы в памяти — её имя из адреса."""
    name = str(connection.settings_dict["NAME"])
    if connection.vendor != "sqlite":
        return name
    return urlsplit(name).path if name.startswith("file:") else Path(name).name


class ReadOnlyGuard:
    """with ReadOnlyGuard(имя) as guard: внутри база доступна только на чтение.

    guard.queries — число запросов; guard.confirmed — что подтверждено, для отчёта."""

    def __init__(self, expected):
        self.expected = expected
        self.connection = connections[ALIAS]
        self.queries = 0
        self.confirmed = []
        self.server_version = ""

    # ---------- вход: каждый отказ — до первого чтения данных

    def __enter__(self):
        self._check_settings()
        self._saved_name = self.connection.settings_dict["NAME"]
        self._logger = logging.getLogger("django.db.backends")
        self._logger_state = self._logger.disabled
        self._logger.disabled = True            # тексты запросов со значениями не пишутся в журнал
        self._undo = []
        try:
            self._open()
            self._check_mode()
            self._check_schema()
        except BaseException:
            self._close()
            raise
        return self

    def _check_settings(self):
        connection = self.connection
        if len(connections.settings) != 1 or settings.DATABASE_ROUTERS:
            raise GuardError("настроено несколько баз или маршрутизация между ними: защиту всех подключений "
                             "подтвердить нельзя")
        if connection.vendor not in ("postgresql", "sqlite"):
            raise GuardError("для этой СУБД защита от записи не предусмотрена")
        if connection.settings_dict.get("OPTIONS", {}).get("pool"):
            raise GuardError("включён пул соединений: защиту уже открытых соединений подтвердить нельзя")
        name = database_name(connection)
        if name != self.expected:
            raise GuardError("подключена не та база, которая указана в --expected-database")
        if not in_memory(connection) and not COPY_MARK.search(name):
            raise GuardError("в имени базы нет отметки копии (diag, check, test или copy). Диагностика работает только "
                             "на отдельной копии — восстановите её под именем вида sklad_diag")
        if connection.in_atomic_block:
            raise GuardError("транзакция уже открыта: её режим изменить нельзя")
        self.confirmed.append("одна база, имя совпало с указанным и отмечено как копия")

    def _open(self):
        connection = self.connection
        connection_created.connect(_on_connect, weak=False)
        self._undo.append(lambda: connection_created.disconnect(_on_connect))
        if in_memory(connection):
            connection.ensure_connection()
            _protect(connection)
            self._undo.append(self._release_memory)
        else:
            connection.close()                  # прежнее соединение открыто без защиты
            if connection.vendor == "sqlite":
                path = Path(self._saved_name).resolve()
                if not path.is_file():          # иначе SQLite молча создал бы пустой файл
                    raise GuardError("файл базы не найден")
                connection.settings_dict["NAME"] = path.as_uri() + "?mode=ro"
            self._undo.append(connection.close)
            connection.ensure_connection()
        self._atomic = transaction.atomic(using=ALIAS)
        self._atomic.__enter__()
        self._undo.append(self._rollback)
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            self._changes = connection.connection.total_changes
        wrapper = connection.execute_wrapper(self._only_reading)
        wrapper.__enter__()
        self._undo.append(lambda: wrapper.__exit__(None, None, None))

    def _release_memory(self):
        """База в памяти живёт вместе с соединением: закрыть его нельзя, поэтому снимаем запреты."""
        self.connection.connection.set_authorizer(None)
        self.connection.connection.execute("PRAGMA query_only = OFF")

    def _rollback(self):
        transaction.set_rollback(True, using=ALIAS)
        self._atomic.__exit__(None, None, None)

    def _only_reading(self, execute, sql, params, many, context):
        if many or not READING.match(sql):
            raise WriteRefused("диагностика отправляет в базу только чтение")
        self.queries += 1
        return execute(sql, params, many, context)

    def _rows(self, sql):
        with self.connection.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchall()

    def _check_mode(self):
        """Режим — по ответу самой базы, а не по тому, что мы попросили."""
        if self.connection.vendor == "postgresql":
            name, transaction_mode, session_mode, isolation, version = self._rows(
                "SELECT current_database(), current_setting('transaction_read_only'), "
                "current_setting('default_transaction_read_only'), current_setting('transaction_isolation'), "
                "current_setting('server_version')")[0]
            if name != self.expected:
                raise GuardError("сервер открыл не ту базу, которая указана в --expected-database")
            if (transaction_mode, session_mode, isolation) != ("on", "on", "repeatable read"):
                raise GuardError("база не подтвердила режим «только чтение»")
            self.server_version = version.split(" ")[0]
            self.confirmed.append("PostgreSQL подтвердил: транзакция и сеанс только на чтение, снимок данных один")
        else:
            if self._rows("PRAGMA query_only") != [(1,)]:
                raise GuardError("база не подтвердила режим «только чтение»")
            if {row[1] for row in self._rows("PRAGMA database_list")} - {"main", "temp"}:
                raise GuardError("к соединению присоединена другая база")
            self.server_version = sqlite3.sqlite_version
            self.confirmed.append("SQLite подтвердил: соединение только на чтение")

    def _check_schema(self):
        """Код и структура базы — одной версии. Миграции команда не выполняет."""
        loader = MigrationLoader(self.connection)
        missing = len(set(loader.graph.nodes) - set(loader.applied_migrations))
        extra = len(set(loader.applied_migrations) - set(loader.disk_migrations))
        if missing or extra:
            raise GuardError(f"структура базы не соответствует программе: не применено миграций — {missing}, "
                             f"неизвестных программе — {extra}. Запустите диагностику из той версии программы, "
                             "с которой работала эта база. Миграции диагностика не выполняет")
        self.confirmed.append("структура базы соответствует программе")

    # ---------- выход

    def confirm_unchanged(self):
        """После анализа: режим прежний, и эта транзакция ничего не записала."""
        if self.connection.vendor == "postgresql":
            mode, written = self._rows("SELECT current_setting('transaction_read_only'), "
                                       "txid_current_if_assigned()")[0]
            unchanged = mode == "on" and written is None
        else:
            unchanged = (self._rows("PRAGMA query_only") == [(1,)]
                         and self.connection.connection.total_changes == self._changes)
        if not unchanged:
            raise GuardError("база не подтвердила, что диагностика ничего не записала")
        self.confirmed.append("после анализа база подтвердила: записей не было")

    def _close(self):
        while self._undo:
            try:
                self._undo.pop()()
            except Exception:                   # соединение могло оборваться; остальное всё равно вернуть
                pass
        self.connection.settings_dict["NAME"] = self._saved_name
        self._logger.disabled = self._logger_state

    def __exit__(self, *exc):
        self._close()
        return False

