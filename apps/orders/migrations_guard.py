"""Защита обратных миграций заказов и задач заказов от молчаливой потери данных.

Отказ — до любых изменений: проверка стоит последней операцией каждой миграции, поэтому при
откате она выполняется первой, а в плане из нескольких миграций — в первой же откатываемой.
"""


def _count(apps, alias, app, model, **filters):
    """Число строк; 0 — модели или поля в этом состоянии схемы ещё нет."""
    try:
        model = apps.get_model(app, model)
    except LookupError:
        return 0
    names = {field.name for field in model._meta.get_fields()}
    if any(key.split("__")[0] not in names for key in filters):
        return 0
    return model._base_manager.using(alias).filter(**filters).count()


def _refuse(found):
    if any(found.values()):
        details = ", ".join(f"{what} — {number}" for what, number in found.items() if number)
        raise RuntimeError(
            f"Обратная миграция остановлена, ничего не изменено: {details}. Она удалила бы заказы, их историю, "
            "задачи по заказам или уведомления о них. После появления рабочих данных исправляйте вперёд на этой же "
            "схеме; порядок — docs/crm-2.1-orders.md, раздел «Миграции и откат»."
        )


def refuse_if_orders(apps, schema_editor):
    """Для миграций заказов и tasks.0002: заказы, их история, задачи и уведомления. tasks.0002 тоже
    смотрит на заказы: в плане «откатить заказы» она откатывается первой, и иначе план успел бы
    частично выполниться до отказа следующей миграции."""
    alias = schema_editor.connection.alias
    _refuse({
        "заказов": _count(apps, alias, "orders", "Order"),
        "записей истории заказов": _count(apps, alias, "orders", "OrderEvent"),
        "задач заказов": _count(apps, alias, "tasks", "Task", order__isnull=False),
        "уведомлений по заказам": _count(apps, alias, "tasks", "Notification", order_event__isnull=False),
    })


def refuse_before_removing_orders_step(apps, schema_editor):
    """Для orders.0002: она зависит от finance.0008, поэтому в плане отката финансового этапа
    откатывается первой — и проверяет за него распределение возвратов, чтобы план не выполнился
    частично."""
    from apps.finance.migrations_guard import refuse_if_refunds_allocated

    refuse_if_orders(apps, schema_editor)
    refuse_if_refunds_allocated(apps, schema_editor)


def refuse_if_old_refund_decisions(apps, schema_editor):
    """orders.0002 вперёд: в промежуточной тестовой схеме первой версии CRM-2.1 могли остаться
    решения по возвратам («отнесён к заказу», «к заказам не относится»). В итоговой модели их нет,
    молча выбросить их нельзя."""
    number = _count(apps, schema_editor.connection.alias, "orders", "OrderRefund")
    if number:
        raise RuntimeError(
            f"Миграция остановлена, ничего не изменено: в базе {number} решений об отнесении возвратов к заказам из "
            "первой версии CRM-2.1. В итоговой модели принадлежность возврата задаёт только его распределение по "
            "исходной оплате. Это тестовая база: пересоздайте её или удалите эти строки вручную, сохранив их, если они "
            "нужны для разбора."
        )


def nothing(apps, schema_editor):
    """Вперёд делать нечего."""
