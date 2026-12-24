"""ACC-11: счёт со связанным платежом не удаляется и на уровне связи Django (PROTECT вместо SET_NULL).

Меняется только описание модели: запросов к базе и изменений данных нет, внешний ключ в базе прежний. Откат
возвращает прежнее описание. Объяснение и первая проверка — apps/sales/invoice_links.py.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('finance', '0008_mark_old_refunds'),
        ('sales', '0014_shipment_invoice_protect'),
    ]

    operations = [
        migrations.AlterField(
            model_name='payment',
            name='invoice',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='payments', to='sales.invoice', verbose_name='Счёт-основание'),
        ),
    ]
