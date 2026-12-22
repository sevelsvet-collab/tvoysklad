"""Общее соединение SQLite в тестах с живым сервером: обращения по очереди.

Базу в памяти Django отдаёт всем потокам живого сервера одним соединением. Два запроса страницы сразу могли
остановить весь процесс тестов навсегда:

* первый поток внутри SQLite держит его мьютекс и ждёт GIL — ему нужно вызвать функцию на Python (поиск по
  кириллице — наш LIKE из sqlite_compat; у Django такие же функции для дат и регулярных выражений);
* второй держит GIL и ждёт этот мьютекс — передаёт параметры запроса или читает строку ответа.

Срок ожидания внутри процесса не помогает: без GIL не работает ни один поток. Поэтому параметры и строки
передаются под общим замком: ожидая его, поток отдаёт GIL. commit, rollback и закрытие курсора сами отдают
GIL на время вызова SQLite и в замке не нуждаются.

Только для тестов. PostgreSQL и файловая база SQLite не меняются: у каждого потока там своё соединение.
"""
import contextlib
import threading
from unittest import mock

from django.db.backends.sqlite3.base import SQLiteCursorWrapper

_lock = threading.RLock()


class SerialCursor(SQLiteCursorWrapper):
    """Курсор Django, у которого каждое обращение к SQLite — под общим замком."""

    def execute(self, *args, **kwargs):
        with _lock:
            return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        with _lock:
            return super().executemany(*args, **kwargs)

    def fetchone(self):
        with _lock:
            return super().fetchone()

    def fetchmany(self, *args, **kwargs):
        with _lock:
            return super().fetchmany(*args, **kwargs)

    def fetchall(self):
        with _lock:
            return super().fetchall()

    def __next__(self):
        with _lock:
            return super().__next__()


@contextlib.contextmanager
def serial_access(connections):
    """Соединения с базой SQLite в памяти на время блока отдают SerialCursor; остальные не меняются."""
    with contextlib.ExitStack() as stack:
        for connection in connections:
            if connection.vendor == "sqlite" and connection.is_in_memory_db():
                stack.enter_context(mock.patch.object(
                    connection, "create_cursor",
                    lambda name=None, connection=connection: connection.connection.cursor(factory=SerialCursor)))
        yield
