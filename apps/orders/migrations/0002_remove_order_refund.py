"""Первая версия CRM-2.1 относила возвраты к заказам напрямую (OrderRefund). Владелец это отменил:
принадлежность возврата задаёт только его распределение по исходной оплате (finance.0007).

Путь с main: 0001 создаёт пустую таблицу, 0002 её удаляет. Промежуточная тестовая схема с решениями по
возвратам не обновляется молча — миграция отказывает. Обратная миграция отказывает, если есть заказы.
"""
from django.db import migrations, models

from apps.orders.migrations_guard import nothing, refuse_before_removing_orders_step, refuse_if_old_refund_decisions


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0001_initial'),
        # расчёт оплаты заказа опирается на распределение возвратов: откат финансового этапа
        # потребует сначала откатить эту миграцию — с её проверкой
        ('finance', '0008_mark_old_refunds'),
    ]

    operations = [
        migrations.RunPython(refuse_if_old_refund_decisions, nothing),
        migrations.AlterField(
            model_name='orderevent',
            name='action',
            field=models.CharField(choices=[('created', 'Заказ создан'), ('edited', 'Изменён заказ'), ('parties', 'Изменены организация или клиент'), ('lines', 'Изменены предварительные позиции'), ('responsible', 'Сменён ответственный'), ('status', 'Изменено состояние'), ('started', 'Начата работа'), ('cancelled', 'Заказ отменён'), ('reopened', 'Заказ возобновлён'), ('completed', 'Заказ завершён'), ('invoice_linked', 'Связан счёт'), ('invoice_unlinked', 'Отвязан счёт'), ('condition', 'Изменено дополнительное условие'), ('condition_done', 'Дополнительное условие выполнено'), ('condition_undone', 'Снята отметка выполнения условия'), ('commented', 'Комментарий')], max_length=32, verbose_name='Действие'),
        ),
        migrations.DeleteModel(
            name='OrderRefund',
        ),
        # при откате выполняется первым: до любых изменений
        migrations.RunPython(nothing, refuse_before_removing_orders_step),
    ]
