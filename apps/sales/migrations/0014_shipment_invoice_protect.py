"""ACC-11: счёт со связанной отгрузкой не удаляется и на уровне связи Django (PROTECT вместо SET_NULL).

Меняется только описание модели: запросов к базе и изменений данных нет, внешний ключ в базе прежний. Откат
возвращает прежнее описание. Объяснение и первая проверка — apps/sales/invoice_links.py.
"""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0013_invoice_organization_numbering'),
    ]

    operations = [
        migrations.AlterField(
            model_name='shipment',
            name='invoice',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='shipments', to='sales.invoice', verbose_name='Счёт-основание'),
        ),
    ]
