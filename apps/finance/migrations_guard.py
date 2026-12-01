"""Защита обратных миграций от молчаливой потери распределения возвратов."""


def refuse_if_refunds_allocated(apps, schema_editor):
    """Отказ, если есть строки распределения, история или закрытые отметки старых возвратов. Только читает."""
    alias = schema_editor.connection.alias

    def count(name, **filters):
        return apps.get_model("finance", name)._base_manager.using(alias).filter(**filters).count()

    found = {
        "строк распределения": count("RefundAllocation"),
        "записей истории": count("RefundAllocationEvent"),
        "закрытых отметок старых возвратов": count("LegacyRefund", closed_at__isnull=False),
    }
    if any(found.values()):
        details = ", ".join(f"{what} — {number}" for what, number in found.items() if number)
        raise RuntimeError(
            f"Обратная миграция остановлена, ничего не изменено: {details}. Она удалила бы сведения о том, какие "
            "оплаты возвращены покупателям. Исправляйте вперёд на этой же схеме; порядок — "
            "docs/customer-refund-allocation.md, раздел 12."
        )


def nothing(apps, schema_editor):
    """Вперёд делать нечего."""
