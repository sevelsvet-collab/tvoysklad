"""Понятный отказ в удалении объекта, на который ссылаются другие записи.

Внешние ключи с запретом удаления (PROTECT) не дают удалить документ, на
который ссылаются задачи или другие документы: Django отклоняет удаление
ProtectedError ещё до записи, транзакция откатывается целиком. Здесь — текст
для пользователя. Заголовки задач в нём не раскрываются: удаляющий может не
иметь к ним доступа.
"""


def protected_reason(exc, refused="Документ не удалён"):
    return f"{refused} — {protected_details(exc)}"


def protected_details(exc, names=True):
    """Причина отказа без начала фразы: «есть связанные задачи (2). …». names=False — номера возвратов не называть:
    сообщение увидит и тот, кому платежи закрыты."""
    objects = list(getattr(exc, "protected_objects", ()) or ())
    tasks = sum(1 for obj in objects if obj._meta.label == "tasks.Task")
    refunds = {obj.refund_id: str(obj.refund) for obj in objects if obj._meta.label == "finance.RefundAllocation"}
    orders = sum(1 for obj in objects if obj._meta.app_label == "orders")
    reasons = []
    if tasks:
        reasons.append(f"есть связанные задачи ({tasks})")
    if refunds and not names:
        reasons.append("по оплате оформлен возврат покупателю")
    elif refunds:
        numbers = ", ".join(sorted(refunds.values())[:3])
        reasons.append(f"по оплате оформлен возврат покупателю ({numbers}): сначала уберите её из его распределения")
    if orders:
        reasons.append("есть связь с заказом покупателя")
    known = ("tasks.Task", "finance.RefundAllocation")
    if any(obj._meta.label not in known and obj._meta.app_label != "orders" for obj in objects) or not objects:
        reasons.append("есть ссылки из других документов")
    text = f"{', '.join(reasons)}."
    if tasks:
        text += (" Задачи хранят историю работы, поэтому объект, с которым они связаны, удалить нельзя — "
                 "даже если задачи завершены или отменены.")
    return text


def concurrent_reason(refused="Документ не удалён"):
    """Связь появилась одновременно с удалением: база отклонила удаление при записи."""
    return (f"{refused} — пока шло удаление, появилась ссылка из другой записи (например, "
            "поставили задачу). Обновите страницу.")
