"""Сравнение двух отчётов: что исправлено, что появилось, что изменилось в составе данных.

Работает только с файлами JSON, базы не касается. По обычным отчётам видны лишь числа: «было 5, стало 5»
может означать и пять прежних, и пять новых случаев. Отчёты с --with-ids сравниваются по записям:

* исправлено          — запись была в списке, осталась в базе, но больше не находится;
* удалено             — записи в базе больше нет;
* новая проблема      — запись была в базе и раньше, но попала в список только сейчас;
* в новых документах  — запись появилась после первого отчёта.
"""
import json
from pathlib import Path

from . import FORMAT, FORMAT_VERSION
from .registry import CATEGORIES, INFO, NOT_DONE
from .results import KINDS, parse_ranges


class CompareError(Exception):
    """Файлы нельзя сравнить."""


def load(path):
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CompareError("файл не читается или это не JSON") from None
    if not isinstance(report, dict) or report.get("format") != FORMAT:
        raise CompareError("это не отчёт accounting_report")
    if report.get("format_version") != FORMAT_VERSION:
        raise CompareError("формат отчёта другой версии: запустите диагностику заново")
    return report


def compare(before, after):
    lines = [f"Было:  {before['started_at']}, программа {_version(before)}",
             f"Стало: {after['started_at']}, программа {_version(after)}"]
    if before["finished_at"] > after["started_at"]:
        lines.append("ВНИМАНИЕ: первый отчёт новее второго. Возможно, файлы перепутаны.")
    if before["database"]["vendor"] != after["database"]["vendor"]:
        lines.append("ВНИМАНИЕ: отчёты сделаны на разных СУБД. SQLite считает дроби приближённо, D-PAY-02 может отличаться.")
    for name, report in (("Первый", before), ("Второй", after)):
        if report["status"] != "complete":
            lines.append(f"ВНИМАНИЕ: {name.lower()} отчёт неполный, невыполненные проверки не сравниваются.")
    lines += ["", "Состав данных:"]
    for kind in sorted(set(before["population"]) | set(after["population"])):
        was, now = (report["population"].get(kind, {}).get("всего") for report in (before, after))
        lines.append(f"  {KINDS.get(kind, kind)}: {_number(was)} → {_number(now)}{_difference(was, now)}"
                     + _population_change(before, after, kind))
    by_ids = before["with_ids"] and after["with_ids"]
    lines += ["", "Проверки:" if by_ids else "Проверки (без id видны только числа, не состав случаев):"]
    old = {check["id"]: check for check in before["checks"]}
    new = {check["id"]: check for check in after["checks"]}
    same = 0
    for check_id in sorted(set(old) | set(new), key=lambda key: (key.split("-")[1], key)):
        text = _check(old.get(check_id), new.get(check_id), before, after, by_ids)
        if text:
            lines += text
        else:
            same += 1
    lines.append(f"  Без изменений: {same}")
    return lines


def _version(report):
    return (report["program_commit"] or "не указана")[:12]


def _number(value):
    return "нет данных" if value is None else str(value)


def _difference(was, now):
    return f" ({now - was:+d})" if None not in (was, now) and was != now else ""


def _population_change(before, after, kind):
    if not (before["with_ids"] and after["with_ids"]):
        return ""
    was, now = (parse_ranges(report["population_ids"].get(kind, "")) for report in (before, after))
    return f"; удалено {len(was - now)}, добавлено {len(now - was)}" if was != now else ""


def _check(was, now, before, after, by_ids):
    """Строки о проверке или пусто, если ничего не изменилось."""
    if was is None or now is None:
        return [f"  {(was or now)['id']}: проверка есть только {'в первом' if now is None else 'во втором'} отчёте"]
    head = f"  {now['id']} {now['title']}"
    if NOT_DONE in (was["status"], now["status"]):
        return [f"{head}: сравнить нельзя, проверка выполнена не в обоих отчётах"]
    if was["rule"] != now["rule"]:
        return [f"{head}: правило изменилось, {was['cases']} и {now['cases']} несопоставимы"]
    changes = _by_ids(was, now, before, after) if by_ids and now["category"] != INFO else []
    if was["cases"] == now["cases"] and was["objects"] == now["objects"] and not changes:
        return []
    return [f"{head} ({CATEGORIES[now['category']]}): {was['cases']} → {now['cases']}"
            + _difference(was["cases"], now["cases"]), *changes]


def _by_ids(was, now, before, after):
    lines = []
    for kind in sorted(set(was.get("ids", {})) | set(now.get("ids", {}))):
        old, new = (parse_ranges(check.get("ids", {}).get(kind, "")) for check in (was, now))
        existed, exists = (parse_ranges(report["population_ids"].get(kind, "")) for report in (before, after))
        parts = [("исправлено", len((old - new) & exists)), ("удалено", len(old - new - exists)),
                 ("новая проблема у прежних", len((new - old) & existed)), ("в новых", len(new - old - existed)),
                 ("осталось", len(old & new))]
        if old != new:
            lines.append(f"      {KINDS[kind]}: " + ", ".join(f"{text} {number}" for text, number in parts if number))
    return lines
