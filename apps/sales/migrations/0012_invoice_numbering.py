"""Нумерация счетов по организациям (п. 13, docs/organization-numbering-plan.md): данные.

Вперёд:
    * режим счетов — «раздельная» (как работало до сих пор): номера дальше выдаются так же,
      по организациям, но по году даты счёта и с учётом использованных номеров;
    * учёт использованных номеров (core.UsedNumber) заполняется номерами СУЩЕСТВУЮЩИХ счетов.
      Номера удалённых раньше счетов восстановить нельзя: отсутствие счёта не доказывает, что
      номер не использовался. Их защищают только счётчики (core_documentnumber) — они не
      меняются. Выдуманная история не создаётся;
    * повторы номера внутри организации и года (точные и «7»/«00007») не исправляются: в учёт
      попадает один номер, оба счёта остаются как есть. Отчёт — manage.py numbering_report.
    Номера и даты счетов не меняются.

Назад (откат схемы): запрещён, если пропали бы данные или незаметно изменилось поведение —
действует общая нумерация, в журнале есть изменения или в учёте есть номера удалённых и
перенумерованных счетов. Прежняя версия программы работает и на новой схеме: откатывать код
можно без отката миграций (docs/organization-numbering-plan.md, «Откат»).
"""
from django.db import migrations

BATCH = 1000


def number_key(number):
    """Как apps/core/numbering.number_key на момент миграции (копия: миграция не меняется вместе
    с кодом)."""
    text = (number or "").strip()
    if text and text.isascii() and text.isdigit():
        digits = text.lstrip("0") or "0"
        return "n:" + digits, int(digits) if len(digits) <= 9 else None
    return "t:" + text, None


def fill_used_numbers(apps, schema_editor):
    Invoice = apps.get_model("sales", "Invoice")
    UsedNumber = apps.get_model("core", "UsedNumber")
    NumberingSetting = apps.get_model("core", "NumberingSetting")
    NumberingSetting.objects.get_or_create(doc_type="invoice", defaults={"mode": "organization"})
    seen, repeats, batch = {}, 0, []
    rows = Invoice.objects.exclude(number="").order_by("pk").values_list("pk", "number", "organization_id", "date")
    for pk, number, organization_id, date in rows.iterator(chunk_size=BATCH):
        key, value = number_key(number)
        place = (date.year, organization_id, key)
        if place in seen:
            repeats += 1
            continue
        seen[place] = pk
        batch.append(UsedNumber(doc_type="invoice", year=date.year, organization_id=organization_id, key=key,
                                value=value, number=number.strip()[:64], doc_id=pk))
        if len(batch) >= BATCH:
            UsedNumber.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        UsedNumber.objects.bulk_create(batch, ignore_conflicts=True)
    if repeats:
        print(f"\n  sales.0012: повторов номера счёта внутри организации и года — {repeats}; они не исправлялись. "
              "Подробности: manage.py numbering_report")


def refuse_rollback(apps, schema_editor):
    """Откат удалил бы режим, журнал и учёт: отказ, если это теряет данные или меняет поведение."""
    Invoice = apps.get_model("sales", "Invoice")
    UsedNumber = apps.get_model("core", "UsedNumber")
    NumberingSetting = apps.get_model("core", "NumberingSetting")
    NumberingChange = apps.get_model("core", "NumberingChange")
    reasons = []
    shared = list(NumberingSetting.objects.filter(mode="shared").values_list("doc_type", flat=True))
    if shared:
        reasons.append(f"действует общая нумерация ({', '.join(shared)}) — после отката номера снова выдавались "
                       "бы по организациям; сначала переключите на раздельную в «Настройки → Нумерация документов»")
    changes = NumberingChange.objects.count()
    if changes:
        reasons.append(f"в журнале нумерации {changes} изменений — журнал и повышенные следующие номера пропали бы")
    current = {pk: (organization_id, date.year, number_key(number)[0]) for pk, number, organization_id, date in
               Invoice.objects.exclude(number="").values_list("pk", "number", "organization_id", "date").iterator()}
    history = sum(1 for doc_id, organization_id, year, key in
                  UsedNumber.objects.filter(doc_type="invoice").values_list("doc_id", "organization_id", "year",
                                                                           "key").iterator()
                  if current.get(doc_id) != (organization_id, year, key))
    if history:
        reasons.append(f"в учёте {history} номеров удалённых или перенумерованных счетов — после отката их можно "
                       "было бы выдать повторно")
    if reasons:
        raise RuntimeError(
            "Откат sales.0012 (нумерация счетов по организациям) запрещён: " + "; ".join(reasons) + ". "
            "Данные ради отката не удаляйте. Прежняя версия программы работает и на новой схеме — откатывайте "
            "код без отката миграций (docs/organization-numbering-plan.md, «Откат»).")


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0008_numbering_by_organization'),
        ('sales', '0011_shipment_torg12_basis_blank'),
    ]

    operations = [
        migrations.RunPython(fill_used_numbers, refuse_rollback, elidable=False),
    ]
