"""Отчёты: сводка в терминал, подробный TXT, JSON для сравнения.

По умолчанию обезличены: числа, названия проверок и таблиц. С --with-ids добавляются внутренние id
записей — и только они: без названий, номеров документов, сумм и текстов.
"""
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from django.conf import settings

from . import FORMAT, FORMAT_VERSION, TOOL_VERSION
from .registry import (CATEGORIES, CHECKS, ERROR, INFO, LIMITS, MANUAL, NOT_DONE, ORIGINS, RISK, SECTIONS, SEVERITIES,
                       UNKNOWN)
from .results import KINDS, affected, ranges

COMMIT = re.compile(r"[0-9a-f]{7,40}")
STATE = {"complete": "полностью", "partial": "не полностью: часть проверок не выполнена", "interrupted": "прервано"}
WIDTH = 100
COUNTED = (ERROR, RISK, MANUAL, UNKNOWN)        # наблюдения в сводку не входят


class OutputError(Exception):
    """Папку или имя отчёта использовать нельзя."""


# ---------- куда писать

def targets(folder, name, overwrite):
    """Пути (txt, json) — проверка до анализа, чтобы долгий прогон не пропал из-за папки."""
    if not re.fullmatch(r"[\w.-]{1,80}", name) or name.startswith("."):
        raise OutputError("имя отчёта — буквы, цифры, точка, дефис и подчёркивание, до 80 знаков")
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise OutputError("папка для отчётов не найдена. Создайте её заранее")
    project = Path(settings.BASE_DIR).resolve()
    if folder == project or project in folder.parents or any((parent / ".git").exists()
                                                             for parent in (folder, *folder.parents)):
        raise OutputError("папка для отчётов находится в репозитории. Укажите папку вне проекта")
    if not os.access(folder, os.W_OK):
        raise OutputError("в папку для отчётов нельзя записать")
    paths = tuple(folder / f"{name}.{kind}" for kind in ("txt", "json"))
    if not overwrite and any(path.exists() for path in paths):
        raise OutputError("отчёт с таким именем уже есть. Укажите другое имя --name или разрешите замену --overwrite")
    return paths


def save(path, text, overwrite):
    """Сначала рядом, потом на место: прерванная запись не оставит половину отчёта и не испортит прежний."""
    draft = path.with_name(f"{path.name}.part")
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # читает только владелец
    with open(descriptor, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)
    if not overwrite and path.exists():
        draft.unlink()
        raise OutputError("отчёт с таким именем появился во время работы — не заменён")
    os.replace(draft, path)


def program_commit(given=None):
    """Версия программы. В рабочем образе git нет — тогда её указывают ключом --commit."""
    if given:
        if not COMMIT.fullmatch(given):
            raise OutputError("--commit — хеш из 7–40 знаков 0-9a-f")
        return given
    try:
        found = subprocess.run(["git", "rev-parse", "HEAD"], cwd=settings.BASE_DIR, capture_output=True, text=True,
                               timeout=10, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return found if COMMIT.fullmatch(found) else None


# ---------- содержание

def _ordered(by_kind):
    """Виды объектов — всегда в одном порядке: счета, отгрузки, возвраты…"""
    return sorted(by_kind.items(), key=lambda item: list(KINDS).index(item[0]))


def build(outcome, guard, *, started, finished, commit, with_ids, examples):
    """Отчёт одним словарём: из него делаются JSON, TXT и сводка."""
    collector = outcome.collector
    checks = []
    for check in CHECKS:
        found, done = collector.found[check.id], outcome.statuses[check.id] != NOT_DONE
        row = {
            "id": check.id, "rule": check.rule, "section": check.section, "title": check.title,
            "category": check.category if done else NOT_DONE, "severity": check.severity, "origin": check.origin,
            "status": "done" if done else NOT_DONE, "tasks": list(check.tasks),
            "unit": check.unit, "case": check.cases,
            "reason": check.reason, "impact": check.impact, "action": check.action,
            "checked": found.checked if done else None, "cases": found.cases if done else None,
            "objects": {kind: len(ids) for kind, ids in _ordered(found.objects)} if done else {},
            "details": dict(sorted(found.details.items())) if done else {},
        }
        if not done:
            row["failure"] = outcome.failures[check.id]
        elif with_ids and found.cases and check.category != INFO:
            row["examples"] = {kind: sorted(ids)[:examples] for kind, ids in _ordered(found.objects)}
            row["ids"] = {kind: ranges(ids) for kind, ids in _ordered(found.objects)}
        checks.append(row)
    rates = {}
    for (kind, rate, unit), number in sorted(collector.rates.items()):
        rates.setdefault(kind, {}).setdefault(rate, {})[unit] = number
    rates = dict(_ordered(rates))
    report = {
        "format": FORMAT, "format_version": FORMAT_VERSION, "tool_version": TOOL_VERSION, "program_commit": commit,
        "database": {"vendor": guard.connection.vendor, "version": guard.server_version},
        "started_at": started.isoformat(timespec="seconds"), "finished_at": finished.isoformat(timespec="seconds"),
        "seconds": round((finished - started).total_seconds(), 1), "queries": guard.queries,
        "status": "interrupted" if outcome.interrupted else "complete" if outcome.complete else "partial",
        "with_ids": with_ids, "protection": list(guard.confirmed),
        "population": {kind: dict(numbers) for kind, numbers in _ordered(collector.population)},
        "rates": rates, "affected_documents": affected(collector, outcome.statuses),
        "checks": checks, "steps": outcome.steps, "limits": list(LIMITS),
    }
    if with_ids:
        report["population_ids"] = {kind: ranges(ids) for kind, ids in _ordered(collector.population_ids)}
    return report


def as_json(report):
    return json.dumps(report, ensure_ascii=False, indent=1) + "\n"


# ---------- текст

def _wrap(text, indent):
    lines, current = [], ""
    for word in text.split():
        if current and len(indent) + len(current) + 1 + len(word) > WIDTH:
            lines.append(indent + current)
            current = word
        else:
            current = f"{current} {word}".strip()
    return lines + [indent + current]


def _objects(objects):
    return ", ".join(f"{KINDS[kind]} — {number}" for kind, number in objects.items())


def _counts(report):
    rows = {category: [0, 0] for category in COUNTED}
    for check in report["checks"]:
        if check["category"] in rows and check["cases"]:
            rows[check["category"]][0] += 1
            rows[check["category"]][1] += check["cases"]
    return rows


def summary(report):
    """Краткая сводка — одна и та же в терминале и в начале TXT."""
    lines = [f"Диагностика выполнена {STATE[report['status']]}. Только чтение, данные не изменены.", ""]
    population = report["population"]
    lines += _wrap("Проверено: " + (", ".join(
        f"{KINDS[kind]} — {numbers['всего']}" for kind, numbers in population.items()) or "ничего"), "")
    lines += ["", "Что найдено                                      проверок   случаев   документов без повторов"]
    for category, (checks, cases) in _counts(report).items():
        documents = sum(report["affected_documents"].get(category, {}).values())
        lines.append(f"  {CATEGORIES[category]:<46} {checks:>8} {cases:>9} {documents:>12}")
    origins = Counter(check["origin"] for check in report["checks"] if check["category"] in COUNTED and check["cases"])
    if origins:
        lines += ["", "Откуда это, проверок:"]
        lines += [f"  {text:<46} {origins[origin]:>8}" for origin, text in ORIGINS.items() if origins[origin]]
    failed = [check["id"] for check in report["checks"] if check["status"] == NOT_DONE]
    if failed:
        lines += ["", f"Не выполнено проверок: {len(failed)} — {', '.join(failed)}"]
    important = [check for check in report["checks"]
                 if check["cases"] and check["category"] in (ERROR, RISK, MANUAL) and check["severity"] in ("P0", "P1")]
    if important:
        lines += ["", "Главное:"]
        order = {ERROR: 0, RISK: 1, MANUAL: 2}
        for check in sorted(important, key=lambda row: (row["severity"], order[row["category"]], row["id"])):
            lines.append(f"  {check['severity']}  {check['id']:<11} {check['title']}: {check['cases']} "
                         f"({CATEGORIES[check['category']]})")
    return lines


def as_text(report):
    database = {"postgresql": "PostgreSQL", "sqlite": "SQLite"}[report["database"]["vendor"]]
    lines = ["БУХГАЛТЕРСКАЯ ДИАГНОСТИКА", "",
             f"Начало:            {report['started_at']}", f"Длительность:      {report['seconds']} с, "
             f"запросов к базе — {report['queries']}",
             f"Версия программы:  {report['program_commit'] or 'не указана'}",
             f"Версия инструмента: {report['tool_version']}, формат отчёта {report['format_version']}",
             f"База:              {database} {report['database']['version']}",
             "Записи:            " + ("показаны внутренние id — отчёт только для локального разбора"
                                       if report["with_ids"] else "обезличено, без id"), "", "Защита данных:"]
    lines += [f"  - {text}" for text in report["protection"]]
    lines += ["", "=" * WIDTH, "СВОДКА", "=" * WIDTH, *summary(report)]
    for code, title in SECTIONS.items():
        checks = [check for check in report["checks"] if check["section"] == code]
        lines += ["", "=" * WIDTH, title.upper(), "=" * WIDTH]
        for check in checks:
            if check["status"] == NOT_DONE or check["cases"]:
                lines += ["", *_check_text(check)]
        clean = [check for check in checks if check["status"] != NOT_DONE and not check["cases"]]
        if clean:
            lines += ["", "Не найдено:"]
            lines += [f"  {check['id']:<11} {check['title']} — проверено {check['checked']}" for check in clean]
        if code == "TAX" and report["rates"]:
            lines += ["", *_rates_text(report["rates"])]
    lines += ["", "=" * WIDTH, "ЧТО УСТАНОВИТЬ НЕЛЬЗЯ", "=" * WIDTH]
    for text in report["limits"]:
        lines += _wrap(f"- {text}", "")
    lines += ["", "Серьёзность: " + "; ".join(f"{code} — {text}" for code, text in SEVERITIES.items() if code) + "."]
    return "\n".join(lines) + "\n"


def _check_text(check):
    lines = [f"{check['id']}  {check['title']}"]
    if check["status"] == NOT_DONE:
        return lines + [f"    ПРОВЕРКА НЕ ВЫПОЛНЕНА: {check['failure']}"]
    level = f", {check['severity']}" if check["severity"] else ""
    lines.append(f"    {CATEGORIES[check['category']]}{level}; задача: {', '.join(check['tasks'])}")
    lines.append(f"    Откуда: {ORIGINS[check['origin']]}")
    lines.append(f"    Проверено {check['unit']}: {check['checked']}. Найдено {check['case']}: {check['cases']}")
    if check["objects"]:
        lines.append(f"    Без повторов: {_objects(check['objects'])}")
    if check["details"]:
        lines += _wrap("Подробно: " + "; ".join(f"{text} — {number}" for text, number in check["details"].items()), "    ")
    lines += _wrap(f"Причина: {check['reason']}.", "    ")
    lines += _wrap(f"Последствия: {check['impact']}.", "    ")
    lines += _wrap(f"Что делать: {check['action']}.", "    ")
    for kind, ids in check.get("examples", {}).items():
        more = check["objects"][kind] - len(ids)
        lines += _wrap(f"id, {KINDS[kind]}: {', '.join(map(str, ids))}" + (f" и ещё {more}" if more > 0 else ""), "    ")
    return lines


def _rates_text(rates):
    lines = ["Ставки: строк / документов, у карточек — карточек"]
    for kind, by_rate in rates.items():
        parts = [f"{rate}: {' / '.join(str(number) for _, number in sorted(units.items(), reverse=True))}"
                 for rate, units in by_rate.items()]
        lines += _wrap(f"{KINDS[kind]} — {'; '.join(parts)}", "  ")
    return lines


def console_safe(text):
    """Терминал Windows бывает не в UTF-8: незнакомый знак не должен оборвать готовый отчёт."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, "replace").decode(encoding, "replace")
