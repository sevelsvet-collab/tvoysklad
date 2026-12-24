"""Документы, которые держат счёт покупателю: платежи и отгрузки (WH-01).

Раньше удаление счёта молча обрывало эти связи (SET_NULL). По отгрузке после этого не видно, что она оплачена, по
платежу — за что он. Правило:
    * счёт со связанным платежом или отгрузкой, проведёнными или черновиками, не удаляется;
    * выставленный счёт не возвращается в черновики, пока по нему есть проведённый платёж или
      проведённая отгрузка. Связанные черновики возврату не мешают: связь сохраняется.
Сама программа ничего не отвязывает — это делает пользователь в карточках документов.

Правило действует в модели (Invoice.delete(), Invoice.save() и массовые InvoiceQuerySet), поэтому одинаково для
карточки, списка, административной панели и кода. Задачи, заказы и распределения возвратов держат счёт сами
(PROTECT).

Второй рубеж (ACC-11): Payment.invoice и Shipment.invoice — тоже PROTECT. Если удаление пойдёт мимо InvoiceQuerySet
(обычная выборка Django, каскад от другой записи), Django откажет сам. Это проверка Django, а не базы: удаление
запросом SQL или QuerySet._raw_delete() она не видит — там остаётся внешний ключ, он не даёт оставить ссылку на
несуществующий счёт. Понятный текст пользователю даёт только проверка здесь, поэтому она и осталась первой.

Одновременные операции. Строка счёта блокируется до проверки. Ту же строку блокируют сохранение платежа
(finance.services, уровень 4) и отгрузки (Shipment.before_write) — у них это последняя блокировка. Кто
первый, того и результат: либо удаление видит новый документ и отклоняется, либо документ видит, что счёта
больше нет. В SQLite блокировок строк нет: запись там идёт по одной транзакции.
"""
from django.apps import apps
from django.db import connection
from django.db.models import ProtectedError
from django.db.models.deletion import Collector
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from apps.core import return_to
from apps.core.constants import DOC_POSTED
from apps.core.protection import protected_details
from apps.inventory.services import StockError

LINKED_MODELS = ("finance.Payment", "sales.Shipment")
SHOWN = 5           # документов в одном сообщении

# Текст владельца от 23.12.2026. Удалить или отвязать платёж программа не советует: это обход защиты
REFUSED = "Удаление счёта невозможно"
LINKED = ("С этим счётом связаны платежи или отгрузки. Удаление может нарушить взаиморасчёты и историю документов.")
WHAT_TO_DO = "Проверьте связанные документы или обратитесь к администратору."

INVOICE_GONE = "Счёт-основание удалён другим пользователем — документ не сохранён. Обновите страницу"


class InvoiceRefused(StockError):
    """Действие со счётом отклонено, ничего не изменено. documents — документы, которые мешают."""

    def __init__(self, message, documents=()):
        super().__init__(message)
        self.documents = list(documents)


class InvoiceInUse(ProtectedError):
    """Счёт нельзя удалить: documents — платежи и отгрузки, others — остальные ссылки (задачи, заказ,
    распределение возврата), которые тоже не дают его удалить."""

    def __init__(self, documents, others=()):
        self.documents, self.others = list(documents), list(others)
        super().__init__(f"{REFUSED}. {LINKED} {WHAT_TO_DO}", [*self.documents, *self.others])

    def __str__(self):
        return self.args[0]


def lock(invoice_ids):
    """Блокирует строки счетов по возрастанию id до конца транзакции. Возвращает id существующих счетов."""
    ids = sorted({int(pk) for pk in invoice_ids if pk})
    if not ids:
        return []
    rows = apps.get_model("sales", "Invoice")._base_manager.filter(pk__in=ids).order_by("pk")
    if connection.features.has_select_for_update:
        rows = rows.select_for_update()
    return list(rows.values_list("pk", flat=True))


def require(invoice_ids):
    """Счета-основания сохраняемых документов: блокирует и проверяет, что они ещё есть."""
    ids = {int(pk) for pk in invoice_ids if pk}
    if ids - set(lock(ids)):
        raise StockError(INVOICE_GONE)


def linked(invoice_ids, posted_only=False):
    """Платежи и отгрузки счетов: сначала платежи, внутри — по id."""
    found = []
    for label in LINKED_MODELS:
        rows = apps.get_model(label)._base_manager.filter(invoice_id__in=list(invoice_ids)).order_by("pk")
        found += rows.filter(status=DOC_POSTED) if posted_only else rows
    return found


def check_delete(invoice_ids):
    """Перед удалением, внутри его транзакции."""
    ids = lock(invoice_ids)
    documents = linked(ids)
    if documents:
        raise InvoiceInUse(documents, _other_links(ids))


def _other_links(ids):
    """Что ещё, кроме платежей и отгрузок, не даст удалить счета: сообщить обо всём сразу. Иначе, разобравшись с
    платежом, пользователь получил бы новый отказ — из-за задачи."""
    model = apps.get_model("sales", "Invoice")
    try:
        Collector(using=connection.alias).collect(model._base_manager.filter(pk__in=ids))
    except ProtectedError as exc:
        return [item for item in exc.protected_objects if item._meta.label not in LINKED_MODELS]
    return []


def check_unpost(invoice_ids):
    """Перед возвратом в черновики. Строки счетов уже заблокированы."""
    documents = linked(invoice_ids, posted_only=True)
    if documents:
        raise InvoiceRefused("Счёт не возвращён в черновики: по нему есть проведённые документы", documents)


# ---------- Сообщения ----------

def _title(document):
    if document._meta.model_name == "payment":
        return document.get_kind_display()
    return document._meta.verbose_name


def _status(document):
    posted = document.status == DOC_POSTED
    if document._meta.model_name == "payment":
        return "проведён" if posted else "черновик"
    return "проведена" if posted else "черновик"


def _document_parts(user, documents, back):
    """Документы по одному — см. documents_text."""
    opens = {kind: return_to.card_opens(user, kind) for kind in ("payment", "shipment")}
    shown = [doc for doc in documents if opens[doc._meta.model_name]]
    parts = [format_html(
        '<a class="alert-link" href="{}{}">{} № {} от {}</a> ({})',
        reverse(return_to.CARDS[doc._meta.model_name], args=[doc.pk]), return_to.query_for(back),
        _title(doc), doc.number, f"{doc.date:%d.%m.%Y}", _status(doc)) for doc in shown[:SHOWN]]
    if len(shown) > SHOWN:
        parts.append(f"ещё {len(shown) - SHOWN}")
    hidden = len(documents) - len(shown)
    if hidden:
        parts.append(f"документы, к которым у вас нет доступа: {hidden}")
    return parts


def documents_text(user, documents, back=""):
    """«Входящий платёж № 3 от 01.02.2026 (проведён), Отгрузка № 5 …» — со ссылками на карточки. back —
    место возврата: «Закрыть» открытого документа вернёт в счёт. Документы, карточку которых пользователь
    открыть не может, только считаются: ни номера, ни даты, ни вида."""
    return format_html_join(", ", "{}", ((part,) for part in _document_parts(user, documents, back)))


def delete_refusal(user, exc, back=""):
    """Почему счёт не удалён: одно сообщение со списком документов, которые пользователь может открыть."""
    parts = _document_parts(user, exc.documents, back)
    if exc.others:
        parts.append(_others_text(exc.others))
    return _refusal(REFUSED, LINKED, parts)


def bulk_delete_refusal(user, exc, invoices):
    """То же для отмеченных в списке счетов — invoices: {id: счёт}. Не удалён ни один, даже свободный."""
    own = {}
    for document in exc.documents:
        own.setdefault(document.invoice_id, []).append(document)
    found = [pk for pk in sorted(own) if pk in invoices]
    parts = [format_html("{}: {}", invoices[pk], documents_text(user, own[pk], return_to.card_value("invoice", pk)))
             for pk in found[:SHOWN]]
    if len(found) > SHOWN:
        parts.append(f"ещё счетов со связанными документами: {len(found) - SHOWN}")
    if exc.others:
        parts.append(_others_text(exc.others))
    return _refusal("Удаление счетов невозможно",
                    "Ни один из отмеченных счетов не удалён. " + LINKED.replace("этим счётом", "некоторыми из них"), parts)


def _others_text(others):
    """Задачи, заказ и возвраты — без номеров: открыть их может не каждый, кто удаляет счёт."""
    text = protected_details(ProtectedError("", others), names=False)
    return text[0].upper() + text[1:]


def _refusal(title, why, parts):
    return format_html('<strong>{}</strong><div>{}</div><div>{}</div><ul class="mb-0 mt-1 ps-3">{}</ul>',
                       title, why, WHAT_TO_DO, format_html_join("", "<li>{}</li>", ((part,) for part in parts)))


def unpost_refusal(user, exc, back=""):
    return format_html("{} — {}. Сначала снимите их с проведения.", str(exc), documents_text(user, exc.documents, back))


def drafts_note(user, invoice, back=""):
    """Счёт вернулся в черновики, а с ним связаны черновики документов: связь сохранена. Нет таких — пусто."""
    documents = linked([invoice.pk])
    if not documents:
        return mark_safe("")
    return format_html("Со счётом остались связаны черновики: {}. Они созданы по прежним данным — после правки "
                       "счёта проверьте их.", documents_text(user, documents, back))
