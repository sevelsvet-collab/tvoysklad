"""Сравнение отчётов: исправлено, появилось, изменился состав данных. Базы команда не касается."""
import copy
import io
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from .accounting import output
from .accounting.registry import CHECKS, NOT_DONE
from .accounting.results import Collector, affected, parse_ranges, ranges


def report(hits=(), population=(1, 2, 3, 4, 5), with_ids=True, day=1, failed=()):
    """Отчёт без базы: hits — [(проверка, id счёта)]."""
    collector = Collector()
    collector.population["invoice"] = {"всего": len(population), "проведено": len(population)}
    collector.population_ids["invoice"] = set(population)
    for check_id, pk in hits:
        collector.hit(check_id, "invoice", pk)
    outcome = SimpleNamespace(
        collector=collector, statuses={check.id: NOT_DONE if check.id in failed else "done" for check in CHECKS},
        failures=dict.fromkeys(failed, "прервано"), steps=[], interrupted=False, complete=not failed)
    guard = SimpleNamespace(connection=SimpleNamespace(vendor="sqlite"), server_version="3", queries=1, confirmed=[])
    moment = datetime(2026, 1, day, tzinfo=timezone.utc)
    return output.build(outcome, guard, started=moment, finished=moment, commit="0123abc", with_ids=with_ids, examples=5)


class CompareTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def compare(self, before, after):
        paths = []
        for name, content in (("before", before), ("after", after)):
            path = self.folder / f"{name}.json"
            path.write_text(content if isinstance(content, str) else output.as_json(content), encoding="utf-8")
            paths.append(str(path))
        out = io.StringIO()
        call_command("accounting_report_compare", *paths, stdout=out)
        return out.getvalue()

    def test_same(self):
        hits = [("D-PAY-01", 1), ("D-PAY-01", 2)]
        text = self.compare(report(hits), report(hits, day=2))
        self.assertIn(f"Без изменений: {len(CHECKS)}", text)
        self.assertIn("счета: 5 → 5\n", text)

    def test_fixed_deleted_new(self):
        """Было 1, 2, 3; счёт 1 исправили, 2 удалили, 3 остался; 4 испортился, 6 — новый счёт с ошибкой."""
        before = report([("D-PAY-01", pk) for pk in (1, 2, 3)])
        after = report([("D-PAY-01", pk) for pk in (3, 4, 6)], population=(1, 3, 4, 5, 6), day=2)
        text = self.compare(before, after)
        self.assertIn("счета: исправлено 1, удалено 1, новая проблема у прежних 1, в новых 1, осталось 1", text)
        self.assertIn("счета: 5 → 5; удалено 1, добавлено 1", text)
        self.assertIn(f"Без изменений: {len(CHECKS) - 1}", text)

    def test_numbers_only(self):
        """Без id одинаковое число не доказывает, что случаи те же, — об этом сказано."""
        before, after = (report([("D-PAY-01", 1)], with_ids=False), report([("D-PAY-01", 2)] * 3, with_ids=False, day=2))
        text = self.compare(before, after)
        self.assertIn("видны только числа", text)
        self.assertIn("1 → 3 (+2)", text)
        self.assertNotIn("исправлено", text)

    def test_unfinished_and_changed_rules(self):
        before, after = report([("D-PAY-01", 1), ("D-PAY-02", 1)]), report([("D-PAY-02", 1)], day=2, failed=["D-PAY-01"])
        after["checks"][next(i for i, check in enumerate(CHECKS) if check.id == "D-PAY-02")]["rule"] = 2
        text = self.compare(before, after)
        self.assertIn("второй отчёт неполный", text)
        self.assertRegex(text, "D-PAY-01 .*сравнить нельзя")
        self.assertRegex(text, "D-PAY-02 .*правило изменилось")

    def test_added_check(self):
        before, after = report(), report(day=2)
        before["checks"] = [check for check in before["checks"] if check["id"] != "D-PAY-01"]
        self.assertIn("D-PAY-01: проверка есть только во втором отчёте", self.compare(before, after))

    def test_order_of_files(self):
        self.assertIn("файлы перепутаны", self.compare(report(day=5), report(day=2)))

    def test_different_databases(self):
        other = report(day=2)
        other["database"]["vendor"] = "postgresql"
        self.assertIn("на разных СУБД", self.compare(report(), other))
        self.assertNotIn("на разных СУБД", self.compare(report(), report(day=2)))

    def test_wrong_files(self):
        other = copy.deepcopy(report())
        other["format_version"] = 99
        for content, message in (("не JSON", "не JSON"), ("[]", "не отчёт"), (json.dumps({"format": "x"}), "не отчёт"),
                                 (other, "другой версии")):
            with self.assertRaisesMessage(CommandError, message) as caught:
                self.compare(content, report())
            self.assertEqual(caught.exception.returncode, 2)
        with self.assertRaises(CommandError):
            call_command("accounting_report_compare", "нет.json", "нет.json", stdout=io.StringIO())


class ResultsTests(SimpleTestCase):
    def test_ranges(self):
        for ids, text in ((set(), ""), ({5}, "5"), ({1, 2, 3, 7, 9, 10}, "1-3,7,9-10")):
            self.assertEqual(ranges(ids), text)
            self.assertEqual(parse_ranges(text), ids)

    def test_affected_counts_each_document_once(self):
        collector = Collector()
        for check_id, kind, pk in (("D-PAY-01", "invoice", 1), ("D-PAY-01", "invoice", 2), ("D-PAY-02", "invoice", 2),
                                   ("D-BANK-04", "counterparty", 1), ("D-PAY-05", "payment", 1)):
            collector.hit(check_id, kind, pk)
        statuses = dict.fromkeys(collector.found, "done")
        self.assertEqual(affected(collector, statuses)["error"], {"invoice": 2, "payment": 1})
        self.assertEqual(affected(collector, statuses | {"D-PAY-01": NOT_DONE})["error"], {"invoice": 1, "payment": 1})

    def test_registry(self):
        """Номер — по разделу; у ошибки есть серьёзность, у наблюдения её нет; у каждой проверки — задача."""
        for check in CHECKS:
            self.assertRegex(check.id, r"^D-(TAX|CALC|PAY|REF|SHIP|BANK|PRINT|LINK)-\d\d$")
            self.assertEqual(check.severity == "", check.category == "info", check.id)
            self.assertTrue(check.tasks, check.id)

    def test_documentation_lists_every_check(self):
        """docs/accounting-diagnostics.md: номер, название, тяжесть и задача — те же, что в программе."""
        document = Path(settings.BASE_DIR) / "docs" / "accounting-diagnostics.md"
        if not document.exists():
            self.skipTest("в образе программы документации нет")
        rows = {cells[1]: cells for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| D-")
                for cells in [[cell.strip() for cell in line.split("|")]]}
        self.assertEqual({key: (row[2], row[4], row[5]) for key, row in rows.items()},
                         {check.id: (check.title, check.severity or "—", ", ".join(check.tasks)) for check in CHECKS})
