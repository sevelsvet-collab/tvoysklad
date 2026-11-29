"""Что введено в корректировке остатка: фактический остаток или сумма.

Все существующие корректировки получают «фактический остаток» — их расчёт не
меняется. Значение по умолчанию хранится и в базе: прежняя версия программы
(откат кода без отката миграции) продолжает создавать корректировки.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("finance", "0005_settlement_constraints"),
    ]

    operations = [
        migrations.AddField(
            model_name="accountcorrection",
            name="input_mode",
            field=models.CharField(
                choices=[("actual", "Фактический остаток"), ("amount", "Сумма корректировки")],
                db_default="actual", default="actual", max_length=8, verbose_name="Что введено",
            ),
        ),
        migrations.AddConstraint(
            model_name="accountcorrection",
            constraint=models.CheckConstraint(
                condition=models.Q(input_mode__in=["actual", "amount"]),
                name="finance_accountcorrection_input_mode_valid",
                violation_error_message="Укажите, что введено: фактический остаток или сумма корректировки",
            ),
        ),
    ]
