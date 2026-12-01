"""Отметки старых возвратов покупателям: проведены до появления распределения по исходным оплатам.

Отмечаются проведённые исходящие платежи «Возврат покупателю» со снимком того, что было. Строки
платежей не меняются; ничего не распределяется. Черновики не отмечаются: их проведут по новым правилам.

Обратная миграция отказывает до любых действий, если уже есть распределение, история или закрытая
отметка: она молча удалила бы решения о принадлежности денег.
"""
from django.db import migrations

from apps.finance.migrations_guard import refuse_if_refunds_allocated


def mark_old_refunds(apps, schema_editor):
    alias = schema_editor.connection.alias
    payments = apps.get_model("finance", "Payment")._base_manager.using(alias)
    legacy = apps.get_model("finance", "LegacyRefund")
    marked = set(legacy._base_manager.using(alias).values_list("payment_id", flat=True))
    rows = payments.filter(kind="outgoing", settlement_purpose="customer_refund", status="posted").order_by("pk")
    legacy._base_manager.using(alias).bulk_create([
        legacy(payment_id=pk, organization_ref=organization, counterparty_ref=counterparty, account_ref=account,
               amount=amount, date=date)
        for pk, organization, counterparty, account, amount, date in rows.values_list(
            "pk", "organization_id", "counterparty_id", "account_id", "amount", "date")
        if pk not in marked
    ], batch_size=500)


def unmark_old_refunds(apps, schema_editor):
    refuse_if_refunds_allocated(apps, schema_editor)
    apps.get_model("finance", "LegacyRefund")._base_manager.using(schema_editor.connection.alias).all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ("finance", "0007_refund_allocation"),
    ]

    operations = [
        migrations.RunPython(mark_old_refunds, unmark_old_refunds),
    ]
