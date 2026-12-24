"""Нумерация счетов по организациям (п. 13, docs/organization-numbering-plan.md): данные.

Вперёд:
    * режим счетов — «раздельная» (как работало до сих пор): номера дальше выдаются так же,
      по организациям, но по году даты счёта и с учётом использованных номеров;
    * учёт использованных номеров (core.UsedNumber) заполняется номерами СУЩЕСТВУЮЩИХ счетов.
      Номера удалённых раньше счетов восстановить нельзя: отсутствие счёта не доказывает, что
      номер не использовался. Их защищают только счётчики (core_documentnumber) — они не
      меняются. Выдуманная история не создаётся;
    * исторические повторы номера внутри организации и года (точные и «7»/«00007») поддерживаются
      явно: счета не перенумеровываются, в учёт попадает одна запись (за счётом с меньшим id),
      оба счёта открываются и сохраняются как есть; новые назначения занятого номера запрещены;
      повтор разрешается действием пользователя в карточке счёта;
    * отчёт в выводе migrate: повторы внутри организации и года — с id счетов; совпадения
      у разных организаций — отдельно (в раздельном режиме это не конфликт); значения больше
      18 значащих цифр — их ряды не получат автоматических номеров до решения. Полный список —
      manage.py numbering_report.
    Номера и даты счетов не меняются.

Назад — только из доказанно безопасного состояния и при остановленной записи (план, «Откат»).
check_rollback проверяет текущее состояние под блокировкой таблиц и отказывает, если откат
потерял бы данные или незаметно изменил поведение: общая нумерация действует или режим
менялся, есть журнал или общие счётчики, в учёте есть запись, которую нельзя восстановить из
существующих счетов (номер удалённого, перенумерованного, перенесённого в другую организацию
или год). Иначе удаляет только то, что прямой ход восстановит из счетов: записи учёта текущих
номеров и неизменённую строку режима. Журнал, режимы и историю ради отката не удалять.
"""
from django.db import migrations

BATCH = 1000
MAX_DIGITS = 18
SHOW = 20


def number_key(number):
    """Как apps/core/numbering.number_key на момент миграции (копия: миграция не меняется вместе
    с кодом). Значение — до 18 значащих цифр; длиннее — None, ключ остаётся числовым."""
    text = (number or "").strip()
    if text and text.isascii() and text.isdigit():
        digits = text.lstrip("0") or "0"
        return "n:" + digits, int(digits) if len(digits) <= MAX_DIGITS else None
    return "t:" + text, None


def fill_used_numbers(apps, schema_editor):
    Invoice = apps.get_model("sales", "Invoice")
    UsedNumber = apps.get_model("core", "UsedNumber")
    NumberingSetting = apps.get_model("core", "NumberingSetting")
    NumberingSetting.objects.get_or_create(doc_type="invoice", defaults={"mode": "organization"})
    groups, batch = {}, []
    rows = Invoice.objects.exclude(number="").order_by("pk").values_list("pk", "number", "organization_id", "date")
    for pk, number, organization_id, date in rows.iterator(chunk_size=BATCH):
        key, value = number_key(number)
        place = (date.year, organization_id, key)
        if place in groups:
            groups[place].append((pk, number))
            continue
        groups[place] = [(pk, number)]
        batch.append(UsedNumber(doc_type="invoice", year=date.year, organization_id=organization_id, key=key,
                                value=value, number=number.strip()[:64], doc_id=pk))
        if len(batch) >= BATCH:
            UsedNumber.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        UsedNumber.objects.bulk_create(batch, ignore_conflicts=True)
    for line in report_lines(apps, groups):
        print(line)


def report_lines(apps, groups):
    """Отчёт о данных счетов после заполнения учёта (печатается в выводе migrate)."""
    names = dict(apps.get_model("core", "Organization").objects.values_list("pk", "name"))
    conflicts = sorted((place, docs) for place, docs in groups.items() if len(docs) > 1)
    owners = {}
    for year, organization_id, key in groups:
        owners.setdefault((year, key), set()).add(organization_id)
    shared = sum(1 for orgs in owners.values() if len(orgs) > 1)
    oversized = sorted((place, docs) for place, docs in groups.items()
                       if place[2].startswith("n:") and len(place[2]) - 2 > MAX_DIGITS)
    counters = list(apps.get_model("core", "DocumentNumber").objects.filter(
        doc_type="invoice", last_number__gt=10 ** MAX_DIGITS - 1).order_by("year", "organization_id")
        .values_list("year", "organization_id", "last_number"))
    lines = []
    if conflicts:
        total = sum(len(docs) for _, docs in conflicts)
        lines += ["", f"  sales.0013: повторы номера счёта внутри организации и года — {len(conflicts)} "
                      f"(счетов: {total}). Счета не перенумерованы и сохраняются как есть; новые назначения занятых "
                      "номеров запрещены; повтор разрешается в карточке счёта («Получить новый номер» или "
                      "свободный номер вручную). Запись учёта — за счётом с меньшим id:"]
        for (year, organization_id, _), docs in conflicts[:SHOW]:
            items = ", ".join(f"id {pk} «{number}»" for pk, number in docs)
            lines.append(f"    {year}, «{names.get(organization_id, organization_id)}» (id {organization_id}): {items}")
        if len(conflicts) > SHOW:
            lines.append(f"    … и ещё {len(conflicts) - SHOW}")
    if shared:
        lines += ["", f"  sales.0013: совпадения номеров счетов у разных организаций — {shared}. В раздельном режиме "
                      "это не конфликт; общий режим их покажет до включения."]
    if oversized or counters:
        lines += ["", "  sales.0013: значения больше 18 значащих цифр (до установки). Не изменены и остаются занятыми; "
                      "автоматическая выдача их рядов остановлена до решения администратора, общий режим не "
                      "включится:"]
        for (year, organization_id, _), docs in oversized[:SHOW]:
            items = ", ".join(f"id {pk} «{number.strip()}»" for pk, number in docs)
            lines.append(f"    {year}, «{names.get(organization_id, organization_id)}»: счёт {items}")
        for year, organization_id, value in counters[:SHOW]:
            lines.append(f"    {year}, «{names.get(organization_id, organization_id)}»: счётчик {value}")
    if lines:
        lines.append("  Подробности: manage.py numbering_report")
    return lines


def lock_tables(apps, schema_editor):
    """PostgreSQL: запрет записи в счета и таблицы нумерации до конца транзакции миграции —
    проверка и удаление видят одно и то же. Чтение не блокируется."""
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    models_ = [apps.get_model("sales", "Invoice")] + [apps.get_model("core", name) for name in (
        "UsedNumber", "NumberingSetting", "NumberingChange", "SharedDocumentNumber")]
    tables = ", ".join(connection.ops.quote_name(model._meta.db_table) for model in models_)
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN EXCLUSIVE MODE")


def check_rollback(apps, schema_editor):
    """Отказ, если откат потерял бы данные или изменил поведение; иначе — обратный ход заполнения."""
    lock_tables(apps, schema_editor)
    Invoice = apps.get_model("sales", "Invoice")
    UsedNumber = apps.get_model("core", "UsedNumber")
    NumberingSetting = apps.get_model("core", "NumberingSetting")
    reasons = []
    shared = list(NumberingSetting.objects.filter(mode="shared").values_list("doc_type", flat=True))
    if shared:
        reasons.append(f"действует общая нумерация ({', '.join(shared)}) — прежняя версия выдавала бы номера по "
                       "организациям")
    changed = list(NumberingSetting.objects.filter(changed_at__isnull=False).values_list("doc_type", flat=True))
    if changed:
        reasons.append(f"режим нумерации менялся ({', '.join(changed)})")
    changes = apps.get_model("core", "NumberingChange").objects.count()
    if changes:
        reasons.append(f"в журнале нумерации {changes} записей — журнал и повышенные следующие номера пропали бы")
    counters = apps.get_model("core", "SharedDocumentNumber").objects.count()
    if counters:
        reasons.append(f"общих счётчиков {counters}")
    current = {pk: (organization_id, date.year, number_key(number)[0]) for pk, number, organization_id, date in
               Invoice.objects.exclude(number="").values_list("pk", "number", "organization_id", "date").iterator()}
    history = [doc_id for doc_id, organization_id, year, key in
               UsedNumber.objects.filter(doc_type="invoice").values_list("doc_id", "organization_id", "year", "key")
               .iterator() if current.get(doc_id) != (organization_id, year, key)]
    if history:
        reasons.append(f"в учёте {len(history)} номеров, которых нет у существующих счетов (удалённые, "
                       "перенумерованные, перенесённые в другую организацию или год; документы id "
                       f"{', '.join(map(str, sorted(set(history))[:10]))}) — после отката их можно было бы выдать повторно")
    blank = apps.get_model("sales", "Shipment").objects.filter(torg12_basis_blank=True).count()
    if blank:
        # откат пакета идёт дальше, к sales.0012, и там был бы отклонён — но учёт номеров к тому времени уже очищен
        reasons.append(f"отгрузок с основанием ТОРГ-12 «не печатать» — {blank}: прежняя версия печатала бы в них "
                       "счёт (sales.0012)")
    if reasons:
        raise RuntimeError(
            "Откат sales.0013 (нумерация счетов по организациям) запрещён: " + "; ".join(reasons) + ". Ничего не "
            "изменено. Данные ради отката не удаляйте и не сбрасывайте. Прежняя версия программы на этой схеме "
            "небезопасна (и в раздельном режиме): она не ведёт учёт использованных номеров и нарушает новые правила. "
            "Остановите запись, проверьте состояние (manage.py numbering_report) и исправляйте вперёд. "
            "Восстановление резервной копии — только по отдельному плану сохранения данных, внесённых после неё "
            "(docs/organization-numbering-plan.md, «Откат»).")
    # каждая запись учёта счетов — номер существующего счёта: прямой ход восстановит её из счетов
    UsedNumber.objects.filter(doc_type="invoice").delete()
    NumberingSetting.objects.filter(doc_type="invoice", mode="organization", changed_at__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0009_organization_numbering'),
        ('sales', '0012_shipment_torg12_basis_blank'),
    ]

    operations = [
        migrations.RunPython(fill_used_numbers, check_rollback, elidable=False),
    ]
