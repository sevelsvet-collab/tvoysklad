"""Общее соединение SQLite: одновременные запросы не останавливают процесс тестов (sqlite_testing).

Зависание здесь — остановка всего процесса вместе с его часами, поэтому обращения выполняет отдельный процесс, а
срок отмеряет этот. База — в памяти того процесса; настройки проекта, .env и базы не читаются. Проверка одинакова
при любой базе основного прогона.
"""
import os
import pathlib
import subprocess
import sys
import threading

from django.db import connection
from django.test import SimpleTestCase, tag

from apps.documents.tests_browser_product_create import BrowserWorld

from .sqlite_testing import SerialCursor, serial_access

ROOT = pathlib.Path(__file__).resolve().parents[2]
LIMIT = 60      # с: запас на загруженный компьютер, сами обращения занимают WORK
WORK = 3        # с: без замка процесс останавливается в первые доли секунды
SCRIPT = """
import contextlib, sys, threading, time
import django
from django.conf import settings
settings.configure(DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
django.setup()
from django.db import connections
from django.db.backends.signals import connection_created
from apps.core.sqlite_compat import install_unicode_like
from apps.core.sqlite_testing import serial_access

connection_created.connect(install_unicode_like)
shared = connections["default"]           # как в живом сервере: одно соединение на все потоки
shared.inc_thread_sharing()
with serial_access([shared]) if sys.argv[1] == "serial" else contextlib.nullcontext():
    with shared.cursor() as cursor:
        cursor.execute("CREATE TABLE party (id integer PRIMARY KEY, name text)")
        cursor.executemany("INSERT INTO party (name) VALUES (%s)", [(f"Тест покупатель {n}",) for n in range(50)])
    print("начато", flush=True)
    end, done, errors = time.monotonic() + float(sys.argv[2]), [0] * 4, []

    def work(n):
        try:
            while time.monotonic() < end:
                with shared.cursor() as cursor:
                    if n == 0:
                        cursor.execute("SELECT id FROM party WHERE name LIKE %s", ["%ПОКУПАТЕЛЬ%"])
                        rows = [row for part in iter(lambda: cursor.fetchmany(7), []) for row in part]
                    elif n == 1:
                        cursor.execute("SELECT id FROM party WHERE name LIKE %s", ["%покуп%"])
                        rows = list(cursor)
                    elif n == 2:
                        cursor.execute("SELECT id FROM party WHERE id <= %s", [50])
                        rows = cursor.fetchall()
                    else:
                        cursor.execute("SELECT id FROM party WHERE id = %s", [7])
                        rows = [cursor.fetchone()] * 50
                assert len(rows) == 50, rows
                done[n] += 1
        except Exception as exc:
            errors.append(repr(exc))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
assert not errors, errors
assert all(done), done
print("закончено", flush=True)
"""


def run(mode, limit):
    """(завис ли процесс, его вывод). mode "plain" — без замка: сценарий зависает, так проверяли сам тест."""
    process = subprocess.Popen(
        [sys.executable, "-c", SCRIPT, mode, str(WORK)], cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    try:
        return False, process.communicate(timeout=limit)[0].decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        process.kill()
        return True, process.communicate()[0].decode("utf-8", "replace")


class SharedConnectionTests(SimpleTestCase):
    def test_parallel_queries_do_not_stop_the_process(self):
        hung, output = run("serial", LIMIT)
        self.assertFalse(hung, f"процесс остановился: взаимная блокировка GIL и SQLite; вывод: {output}")
        self.assertEqual(output.split(), ["начато", "закончено"], output)


@tag("browser")
class BrowserWorldUsesSerialAccessTests(BrowserWorld):
    def test_live_server_shares_only_serial_cursors(self):
        """Замок стоит на том соединении, которое получает живой сервер; у базы не в памяти его нет."""
        shared = self.server_thread.connections_override
        for conn in shared.values():
            with conn.cursor() as cursor:
                self.assertIsInstance(cursor.cursor, SerialCursor)
        if not shared:
            with connection.cursor() as cursor:
                self.assertNotIsInstance(cursor.cursor, SerialCursor)


class SerialAccessTests(SimpleTestCase):
    databases = {"default"}

    def test_cursor_is_restored(self):
        def kind():
            with connection.cursor() as cursor:
                return isinstance(cursor.cursor, SerialCursor)

        shared = connection.vendor == "sqlite" and connection.is_in_memory_db()
        with serial_access([connection]):
            self.assertEqual(kind(), shared)
        self.assertFalse(kind())
