"""Сравнение двух отчётов accounting_report — только файлы, базы не касается.

    python manage.py accounting_report_compare ДО.json ПОСЛЕ.json

Точное сравнение по записям — если оба отчёта сделаны с ключом --with-ids.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.reports.accounting import output
from apps.reports.accounting.compare import CompareError, compare, load


class Command(BaseCommand):
    help = "Сравнивает два JSON-отчёта accounting_report: исправлено, появилось, изменился состав данных."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("before", help="Первый отчёт, JSON")
        parser.add_argument("after", help="Второй отчёт, JSON")

    def handle(self, *args, **options):
        try:
            before, after = load(options["before"]), load(options["after"])
        except CompareError as error:
            raise CommandError(f"Сравнение не выполнено: {error}.", returncode=2) from None
        for line in compare(before, after):
            self.stdout.write(output.console_safe(line))
