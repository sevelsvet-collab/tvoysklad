"""Бухгалтерская диагностика: только чтение (docs/accounting-diagnostics.md).

    python manage.py accounting_report --expected-database sklad_diag --output /папка/вне/проекта

Работает только на отдельной копии базы: её имя указывают явно, и в нём должна быть отметка копии.
Ничего не исправляет и ключей исправления не имеет. Коды завершения: 0 — выполнено полностью,
1 — непредвиденная ошибка, 2 — неверные ключи или папка, 3 — защита не подтверждена, анализ не начат,
4 — часть проверок не выполнена, 5 — прервано.
"""
import signal
import threading

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.reports.accounting import output
from apps.reports.accounting.guard import GuardError, ReadOnlyGuard
from apps.reports.accounting.runner import run

BAD_ARGUMENTS, NOT_PROTECTED, PARTIAL, INTERRUPTED = 2, 3, 4, 5


def _stop(signum, frame):
    raise KeyboardInterrupt


class Command(BaseCommand):
    help = "Бухгалтерская диагностика копии базы. Только чтение, ничего не исправляет."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--expected-database", required=True, metavar="ИМЯ",
                            help="Имя базы, которую вы собираетесь проверить (у SQLite — имя файла)")
        parser.add_argument("--output", metavar="ПАПКА",
                            help="Куда сохранить TXT и JSON — вне репозитория. Без ключа — только сводка на экране")
        parser.add_argument("--name", metavar="ИМЯ", help="Имя отчёта. Обычно — дата и время")
        parser.add_argument("--overwrite", action="store_true", help="Заменить отчёт с тем же именем")
        parser.add_argument("--with-ids", action="store_true",
                            help="Добавить внутренние id записей: для локального разбора и сравнения отчётов")
        parser.add_argument("--examples", type=int, default=20, metavar="N",
                            help="Сколько примеров id показать у проверки (обычно 20). Подсчёт не ограничивается")
        parser.add_argument("--chunk", type=int, default=500, metavar="N", help="Документов в одной порции (обычно 500)")
        parser.add_argument("--commit", metavar="ХЕШ", help="Версия программы, если git недоступен (в контейнере)")

    def handle(self, *args, **options):
        if not 1 <= options["chunk"] <= 5000 or not 0 <= options["examples"] <= 1000:
            raise CommandError("--chunk — от 1 до 5000, --examples — от 0 до 1000.", returncode=BAD_ARGUMENTS)
        started = timezone.localtime()
        name = options["name"] or f"accounting-report-{started:%Y%m%d-%H%M%S}"
        try:
            paths = output.targets(options["output"], name, options["overwrite"]) if options["output"] else None
            commit = output.program_commit(options["commit"])
        except output.OutputError as error:
            raise CommandError(f"Диагностика не начата: {error}.", returncode=BAD_ARGUMENTS) from None

        previous = None
        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGTERM, _stop)         # остановка контейнера — как Ctrl+C
        try:
            report = self._analyse(options, started, commit)
        except GuardError as error:
            raise CommandError(f"Диагностика не начата или отменена: {error}.", returncode=NOT_PROTECTED) from None
        except KeyboardInterrupt:
            raise CommandError("Диагностика прервана до начала анализа.", returncode=INTERRUPTED) from None
        except Exception as error:              # текст ошибки может содержать данные — показываем только её вид
            raise CommandError(f"Диагностика не выполнена: ошибка {type(error).__name__}.") from None
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)

        for line in output.summary(report):
            self.stdout.write(output.console_safe(line))
        if paths:
            try:
                for path, text in zip(paths, (output.as_text(report), output.as_json(report))):
                    output.save(path, text, options["overwrite"])
            except (OSError, output.OutputError):
                raise CommandError("Анализ выполнен, но отчёт сохранить не удалось.", returncode=BAD_ARGUMENTS) from None
            self.stdout.write("")
            self.stdout.write(output.console_safe(f"Отчёты: {paths[0]}"))
            self.stdout.write(output.console_safe(f"        {paths[1]}"))
        if report["status"] == "interrupted":
            raise CommandError("Диагностика прервана: выполнены не все проверки.", returncode=INTERRUPTED)
        if report["status"] == "partial":
            raise CommandError("Часть проверок не выполнена, см. отчёт.", returncode=PARTIAL)

    def _analyse(self, options, started, commit):
        with ReadOnlyGuard(options["expected_database"]) as guard:
            self.stderr.write("Защита подтверждена: база доступна только на чтение.")
            outcome = run(guard, options["chunk"], options["with_ids"],
                          lambda text: self.stderr.write(output.console_safe(text)))
            guard.confirm_unchanged()
            return output.build(outcome, guard, started=started, finished=timezone.localtime(), commit=commit,
                                with_ids=options["with_ids"], examples=options["examples"])
