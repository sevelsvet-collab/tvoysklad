"""Распределение возвратов покупателям по исходным оплатам: строки, отметки старых возвратов, история.

Таблица платежей не меняется. Обратная миграция отказывает, если распределение уже есть.
"""
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

from apps.finance.migrations_guard import nothing, refuse_if_refunds_allocated


class Migration(migrations.Migration):

    dependencies = [
        ('finance', '0006_account_correction_input_mode'),
        ('sales', '0009_line_base_manager'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='LegacyRefund',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('organization_ref', models.BigIntegerField()),
                ('counterparty_ref', models.BigIntegerField()),
                ('account_ref', models.BigIntegerField()),
                ('amount', models.DecimalField(decimal_places=2, max_digits=15)),
                ('date', models.DateField()),
                ('marked_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('closed_at', models.DateTimeField(blank=True, null=True)),
                ('closed_reason', models.CharField(blank=True, choices=[('allocated', 'Распределён полностью'), ('changed', 'Платёж изменён')], max_length=16)),
                ('payment', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='legacy_refund', to='finance.payment')),
            ],
            options={
                'verbose_name': 'Старый возврат покупателю',
                'verbose_name_plural': 'Старые возвраты покупателям',
            },
        ),
        migrations.CreateModel(
            name='RefundAllocationEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('refund_ref', models.BigIntegerField(db_index=True, verbose_name='Id платежа')),
                ('refund_label', models.CharField(max_length=255, verbose_name='Возврат')),
                ('refund_amount', models.DecimalField(decimal_places=2, max_digits=15, verbose_name='Сумма возврата')),
                ('refund_posted', models.BooleanField(default=False, verbose_name='Проведён')),
                ('organization_ref', models.BigIntegerField()),
                ('counterparty_ref', models.BigIntegerField()),
                ('action', models.CharField(choices=[('changed', 'Изменено распределение'), ('posted', 'Возврат проведён'), ('unposted', 'Возврат снят с проведения'), ('deleted', 'Возврат удалён'), ('legacy_closed', 'Закрыта отметка старого возврата'), ('invoice_set', 'У исходной оплаты указан счёт')], max_length=16, verbose_name='Действие')),
                ('before', models.JSONField(default=list, verbose_name='Было')),
                ('after', models.JSONField(default=list, verbose_name='Стало')),
                ('text', models.TextField(blank=True, verbose_name='Пояснение')),
                ('actor_name', models.CharField(blank=True, max_length=255, verbose_name='Кто')),
                ('created_at', models.DateTimeField(db_index=True, default=django.utils.timezone.now, verbose_name='Когда')),
                ('actor', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='Кто')),
            ],
            options={
                'verbose_name': 'История распределения возврата',
                'verbose_name_plural': 'История распределения возвратов',
                'ordering': ['created_at', 'pk'],
            },
        ),
        migrations.CreateModel(
            name='RefundAllocation',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('amount', models.DecimalField(decimal_places=2, max_digits=15, verbose_name='Сумма')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('refund', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='refund_rows', to='finance.payment', verbose_name='Возврат покупателю')),
                ('source', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='refunded_by', to='finance.payment', verbose_name='Исходная оплата')),
                ('source_invoice', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='refund_rows', to='sales.invoice', verbose_name='Счёт исходной оплаты')),
            ],
            options={
                'verbose_name': 'Распределение возврата',
                'verbose_name_plural': 'Распределения возвратов',
                'ordering': ['pk'],
                'constraints': [models.UniqueConstraint(fields=('refund', 'source'), name='finance_refund_source_once'), models.CheckConstraint(condition=models.Q(('amount__gt', 0)), name='finance_refund_amount_positive'), models.CheckConstraint(condition=models.Q(('refund', models.F('source')), _negated=True), name='finance_refund_not_itself')],
            },
        ),
        # при откате выполняется первым: до удаления таблиц
        migrations.RunPython(nothing, refuse_if_refunds_allocated),
    ]
