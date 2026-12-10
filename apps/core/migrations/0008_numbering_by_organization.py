"""Нумерация документов по организациям (п. 13, docs/organization-numbering-plan.md): схема.

Только новые таблицы: режим вида (NumberingSetting), общий счётчик (SharedDocumentNumber), учёт
использованных номеров (UsedNumber), журнал настройки (NumberingChange). Таблицы документов и
счётчиков организаций (core_documentnumber) не меняются, номера и даты документов не
переписываются. Заполнение учёта и отказ отката — sales.0012.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0007_return_context'),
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
                ('last_number', models.PositiveIntegerField(default=0, verbose_name='Последний номер')),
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
                ('value', models.PositiveIntegerField(blank=True, null=True, verbose_name='Числовое значение')),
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
    ]
