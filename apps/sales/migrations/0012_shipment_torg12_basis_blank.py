"""Основание ТОРГ-12 «не печатать» (Shipment.torg12_basis_blank).

Вперёд: у всех отгрузок False — печатают как раньше (автоматическое или ручное основание).
Значение по умолчанию остаётся и в базе (db_default): прежняя версия программы, которая поля не
знает, создаёт отгрузки без ошибки.
Назад: прежняя схема не умеет «не печатать» — такие отгрузки после отката печатали бы счёт.
Поэтому откат намеренно запрещён, пока они есть. Признак ради отката не сбрасывается и записи
не удаляются: при таком ограничении — исправление вперёд (docs/document-usability-package.md,
этап 6, «Откат»).

Номер — следующий после установленной sales.0011_torg12_details; до объединения миграция называлась
0011_shipment_torg12_basis_blank и ни к одной постоянной базе не применялась.
"""
from django.db import migrations, models


def refuse_rollback_with_blank_basis(apps, schema_editor):
    Shipment = apps.get_model("sales", "Shipment")
    blank = list(Shipment.objects.filter(torg12_basis_blank=True).order_by("pk").values_list("pk", flat=True)[:20])
    if blank:
        count = Shipment.objects.filter(torg12_basis_blank=True).count()
        raise RuntimeError(
            f"Откат sales.0012 невозможен: отгрузок с основанием ТОРГ-12 «не печатать» — {count} (id: "
            f"{', '.join(map(str, blank))}{' …' if count > len(blank) else ''}). Без поля они печатали бы "
            "счёт-основание, поэтому откат запрещён намеренно. Не сбрасывайте признак и не удаляйте отгрузки "
            "ради отката — исправляйте вперёд (docs/document-usability-package.md, этап 6, «Откат»).")


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0011_torg12_details'),
    ]

    operations = [
        migrations.AddField(
            model_name='shipment',
            name='torg12_basis_blank',
            field=models.BooleanField(db_default=False, default=False, verbose_name='Основание в ТОРГ-12 не печатать'),
        ),
        migrations.AddConstraint(
            model_name='shipment',
            constraint=models.CheckConstraint(condition=models.Q(('torg12_basis_blank', False), ('torg12_basis__isnull', True), _connector='OR'), name='shipment_torg12_basis_blank_without_text'),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_rollback_with_blank_basis, elidable=False),
    ]
