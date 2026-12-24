"""Повторное использование номера с подтверждения администратора (INT-02.1): поля журнала.

Вперёд: у журнала нумерации — номер, новый и прежний документ, дата прежней записи в учёте и
причина. Записи журнала, учёт номеров, счётчики и документы не меняются. Поля необязательны
или имеют умолчание в базе: прежняя версия программы продолжает писать в журнал.

Назад — только если номера повторно не использовали. Иначе отказ: прежняя выдача номера
записана только здесь (запись учёта перешла к новому документу), и удаление полей стёрло бы её.
Эта миграция — последняя в core, поэтому при откате проверяется раньше любых изменений."""
from django.db import migrations, models


def check_rollback(apps, schema_editor):
    connection = schema_editor.connection
    NumberingChange = apps.get_model("core", "NumberingChange")
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:         # запись в журнал ждёт конца проверки и удаления полей
            cursor.execute(f"LOCK TABLE {connection.ops.quote_name(NumberingChange._meta.db_table)} IN EXCLUSIVE MODE")
    reused = NumberingChange.objects.filter(action="reuse").count()
    if reused:
        raise RuntimeError(
            f"Откат core.0011 (повторное использование номеров) запрещён: в журнале {reused} таких записей. Только в "
            "них сказано, какому документу номер принадлежал раньше, кто и почему разрешил его использовать. Ничего "
            "не изменено. Записи ради отката не удаляйте: остановите запись и исправляйте вперёд — установите версию "
            "с этой схемой и выполните migrate (docs/release-document-package-2.md, «Откат»).")


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0010_section_preference"),
    ]

    operations = [
        migrations.AlterField(
            model_name="numberingchange",
            name="action",
            field=models.CharField(choices=[("mode", "Режим"), ("next", "Следующий номер"),
                                            ("reuse", "Повторное использование номера")],
                                   max_length=8, verbose_name="Действие"),
        ),
        migrations.AddField(
            model_name="numberingchange",
            name="number",
            field=models.CharField(blank=True, db_default="", default="", max_length=64, verbose_name="Номер"),
        ),
        migrations.AddField(
            model_name="numberingchange",
            name="document_id",
            field=models.PositiveBigIntegerField(blank=True, null=True, verbose_name="Новый документ (id)"),
        ),
        migrations.AddField(
            model_name="numberingchange",
            name="previous_document_id",
            field=models.PositiveBigIntegerField(blank=True, null=True, verbose_name="Прежний документ (id)"),
        ),
        migrations.AddField(
            model_name="numberingchange",
            name="previous_issued_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Прежняя запись в учёте"),
        ),
        migrations.AddField(
            model_name="numberingchange",
            name="reason",
            field=models.CharField(blank=True, db_default="", default="", max_length=300, verbose_name="Причина"),
        ),
        # последней: при откате выполняется первой, до удаления полей
        migrations.RunPython(migrations.RunPython.noop, check_rollback, elidable=False),
    ]
