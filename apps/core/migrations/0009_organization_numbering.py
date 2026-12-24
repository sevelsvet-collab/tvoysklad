"""Нумерация документов по организациям (п. 13, docs/organization-numbering-plan.md): схема.

Вперёд:
    * новые таблицы: режим вида (NumberingSetting), общий счётчик (SharedDocumentNumber), учёт
      использованных номеров (UsedNumber), журнал настройки (NumberingChange);
    * счётчики организаций (core_documentnumber.last_number) — bigint вместо integer: числовые
      номера до 18 значащих цифр (apps/core/numbering.py, MAX_VALUE) и следующий за ними
      помещаются на PostgreSQL и SQLite. Значения не меняются; таблицы документов не меняются.
    Заполнение учёта и отчёт о данных — sales.0013.

Назад — только из доказанно безопасного состояния и при остановленной записи (план, «Откат»).
Последняя операция (check_rollback) при откате выполняется первой, в той же транзакции, что
удаление таблиц, и проверяет их ТЕКУЩЕЕ содержимое — не полагается на то, что sales.0013 уже
проверила своё: между откатами sales и core новая версия программы могла записать историю.
Отказ, если удаление стёрло бы данные: учёт, журнал, общие счётчики, изменённый режим, или
счётчик не помещается в прежнее поле. Ничего не удаляется и не сбрасывается ради отката.

Номер миграции — следующий после установленной core.0008_organization_okpo_signers (ТОРГ-12). До
объединения она называлась 0008_organization_numbering (раньше — 0008_numbering_by_organization) и
ни к одной постоянной базе не применялась. Проверочная база с прежним именем не считается
обновлённой: migrate остановится на «таблица уже есть» (docs/release-document-package-2.md,
«Миграции»).
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

GUARDED = ("UsedNumber", "NumberingChange", "SharedDocumentNumber", "NumberingSetting", "DocumentNumber")


def lock_tables(apps, schema_editor, names):
    """PostgreSQL: запрет записи в таблицы до конца транзакции миграции — проверка и удаление
    видят одно и то же. Чтение не блокируется. SQLite пишет в файл последовательно."""
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    tables = ", ".join(connection.ops.quote_name(apps.get_model("core", name)._meta.db_table) for name in names)
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN EXCLUSIVE MODE")


def check_rollback(apps, schema_editor):
    """Откат схемы удалил бы таблицы нумерации и сузил счётчики: отказ, если пропали бы данные."""
    lock_tables(apps, schema_editor, GUARDED)
    used = apps.get_model("core", "UsedNumber").objects
    reasons = []
    if used.exists():
        kinds = ", ".join(sorted(set(used.values_list("doc_type", flat=True))))
        reasons.append(f"в учёте использованных номеров {used.count()} записей ({kinds}) — номера удалённых и "
                       "перенумерованных документов снова стали бы свободными. Если sales.0013 уже откатана, эти "
                       "записи сделала новая версия программы после её отката")
    changes = apps.get_model("core", "NumberingChange").objects.count()
    if changes:
        reasons.append(f"в журнале нумерации {changes} записей")
    shared = apps.get_model("core", "SharedDocumentNumber").objects.count()
    if shared:
        reasons.append(f"общих счётчиков {shared} — их значения пропали бы")
    modes = list(apps.get_model("core", "NumberingSetting").objects.filter(
        models.Q(mode="shared") | models.Q(changed_at__isnull=False)).values_list("doc_type", "mode"))
    if modes:
        reasons.append("режим нумерации включался или менялся (" + ", ".join(f"{d}: {m}" for d, m in modes) + ")")
    limit = schema_editor.connection.ops.integer_field_range("PositiveIntegerField")[1]
    big = list(apps.get_model("core", "DocumentNumber").objects.filter(last_number__gt=limit)
               .values_list("doc_type", "year", "last_number")[:5])
    if big:
        reasons.append(f"счётчики больше {limit} не поместятся в прежнее поле: "
                       + ", ".join(f"{d} {y} — {v}" for d, y, v in big))
    if reasons:
        raise RuntimeError(
            "Откат core.0009 (нумерация по организациям) запрещён: " + "; ".join(reasons) + ". Ничего не изменено. "
            "Данные ради отката не удаляйте и не сбрасывайте. Остановите запись, проверьте состояние "
            "(manage.py numbering_report) и исправляйте вперёд: установите версию с этой схемой и выполните migrate. "
            "Восстановление резервной копии — только по отдельному плану сохранения данных, внесённых после неё "
            "(docs/organization-numbering-plan.md, «Откат»).")


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0008_organization_okpo_signers'),
    ]

    operations = [
        migrations.CreateModel(
            name='NumberingChange',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('doc_type', models.CharField(max_length=32, verbose_name='Вид документа')),
                ('action', models.CharField(choices=[('mode', 'Режим'), ('next', 'Следующий номер')], max_length=8, verbose_name='Действие')),
                ('year', models.PositiveIntegerField(blank=True, null=True, verbose_name='Год')),
                ('scope', models.CharField(blank=True, max_length=300, verbose_name='Область')),
                ('old_value', models.CharField(blank=True, max_length=100, verbose_name='Было')),
                ('new_value', models.CharField(blank=True, max_length=100, verbose_name='Стало')),
                ('coincidences', models.PositiveIntegerField(blank=True, null=True, verbose_name='Совпадений у разных организаций')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('organization', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='core.organization', verbose_name='Организация')),
                ('user', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Пользователь')),
            ],
            options={
                'verbose_name': 'Изменение нумерации',
                'verbose_name_plural': 'Журнал нумерации',
                'ordering': ['-created_at', '-id'],
            },
        ),
        migrations.CreateModel(
            name='SharedDocumentNumber',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('doc_type', models.CharField(max_length=32, verbose_name='Вид документа')),
                ('year', models.PositiveIntegerField(verbose_name='Год')),
                ('last_number', models.PositiveBigIntegerField(default=0, verbose_name='Последний номер')),
            ],
            options={
                'verbose_name': 'Общий нумератор документов',
                'verbose_name_plural': 'Общие нумераторы документов',
                'constraints': [models.UniqueConstraint(fields=('doc_type', 'year'), name='uniq_shared_doc_number')],
            },
        ),
        migrations.CreateModel(
            name='NumberingSetting',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('doc_type', models.CharField(max_length=32, unique=True, verbose_name='Вид документа')),
                ('mode', models.CharField(choices=[('organization', 'Раздельная: свой ряд у каждой организации'), ('shared', 'Общая для всех организаций')], default='organization', max_length=16, verbose_name='Режим')),
                ('changed_at', models.DateTimeField(blank=True, null=True, verbose_name='Изменён')),
                ('changed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Кем изменён')),
            ],
            options={
                'verbose_name': 'Режим нумерации',
                'verbose_name_plural': 'Режимы нумерации',
                'constraints': [models.CheckConstraint(condition=models.Q(('mode__in', ['organization', 'shared'])), name='numbering_setting_mode_valid')],
            },
        ),
        migrations.CreateModel(
            name='UsedNumber',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('doc_type', models.CharField(max_length=32, verbose_name='Вид документа')),
                ('year', models.PositiveIntegerField(verbose_name='Год')),
                ('key', models.CharField(max_length=40, verbose_name='Номер для сравнения')),
                ('value', models.PositiveBigIntegerField(blank=True, null=True, verbose_name='Числовое значение')),
                ('number', models.CharField(max_length=64, verbose_name='Номер')),
                ('doc_id', models.PositiveBigIntegerField(verbose_name='Документ (id)')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='+', to='core.organization', verbose_name='Организация')),
            ],
            options={
                'verbose_name': 'Использованный номер',
                'verbose_name_plural': 'Использованные номера',
                'indexes': [models.Index(fields=['doc_type', 'year', 'key'], name='used_number_shared'), models.Index(fields=['doc_type', 'doc_id'], name='used_number_doc')],
                'constraints': [models.UniqueConstraint(fields=('doc_type', 'year', 'organization', 'key'), name='uniq_used_number')],
            },
        ),
        migrations.AlterField(
            model_name='documentnumber',
            name='last_number',
            field=models.PositiveBigIntegerField(default=0, verbose_name='Последний номер'),
        ),
        # последней: при откате выполняется первой, до удаления таблиц и сужения счётчиков
        migrations.RunPython(migrations.RunPython.noop, check_rollback, elidable=False),
    ]
