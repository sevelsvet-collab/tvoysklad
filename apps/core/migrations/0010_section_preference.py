"""Что открывает раздел верхнего меню у сотрудника (INT-02.1, apps/core/sections.py).

Новая таблица личных предпочтений. Данных не переносит, остальные таблицы не трогает. Назад —
таблица удаляется: пропадает только выбор вкладки, раздел снова открывается с первой."""
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0009_organization_numbering"),
    ]

    operations = [
        migrations.CreateModel(
            name="SectionPreference",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("section", models.CharField(max_length=40)),
                ("last", models.CharField(blank=True, max_length=40)),
                ("start", models.CharField(blank=True, max_length=40)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name="section_preferences", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "Начальная вкладка раздела",
                "verbose_name_plural": "Начальные вкладки разделов",
                "constraints": [models.UniqueConstraint(fields=("user", "section"),
                                                        name="section_preference_user_section")],
            },
        ),
    ]
