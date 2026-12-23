"""Документы, которые держат счёт покупателю: платежи и отгрузки (WH-01).

Payment.invoice и Shipment.invoice — SET_NULL: раньше удаление счёта молча обрывало эти связи. По отгрузке
после этого не видно, что она оплачена, по платежу — за что он. Правило:
    * счёт со связанным платежом или отгрузкой, проведёнными или черновиками, не удаляется;
    * выставленный счёт не возвращается в черновики, пока по нему есть проведённый платёж или
      проведённая отгрузка. Связанные черновики возврату не мешают: связь сохраняется.
Сама программа ничего не отвязывает — это делает пользователь в карточках документов.

Правило действует в модели (Invoice.delete(), Invoice.save() и массовые InvoiceQuerySet), поэтому одинаково для
карточки, списка, административной панели и кода. Задачи, заказы и распределения возвратов держат счёт сами
(PROTECT).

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

SHOWN = 5           # документов в одном сообщении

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
        super().__init__("Счёт не удалён: с ним связаны платежи или отгрузки", [*self.documents, *self.others])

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
    for label in ("finance.Payment", "sales.Shipment"):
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
    """Что ещё не даст удалить счета: сообщить обо всём сразу. Иначе пользователь отвязал бы платежи, а
    счёт всё равно не удалился бы из-за задачи."""
    model = apps.get_model("sales", "Invoice")
    try:
        Collector(using=connection.alias).collect(model._base_manager.filter(pk__in=ids))
    except ProtectedError as exc:
        return exc.protected_objects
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


def documents_text(user, documents, back=""):
    """«Входящий платёж № 3 от 01.02.2026 (проведён), Отгрузка № 5 …» — со ссылками на карточки. back —
    место возврата: «Закрыть» открытого документа вернёт в счёт. Документы, карточку которых пользователь
    открыть не может, только считаются: ни номера, ни даты, ни вида."""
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
    return format_html_join(", ", "{}", ((part,) for part in parts))


def _advice(documents):
    kinds = {doc._meta.model_name for doc in documents}
    steps = []
    if "payment" in kinds:
        steps.append("платёж отвяжите от счёта в его карточке или удалите")
    if "shipment" in kinds:
        steps.append("отгрузку удалите: без счёта она не остаётся")
    return "Чтобы удалить счёт, сначала " + "; ".join(steps) + "."


def delete_refusal(user, exc, back="", refused="Счёт не удалён"):
    """Почему счёт (или отмеченные счета) не удалён."""
    text = format_html("{}: связь с другими документами пропала бы. Связаны: {}.", refused,
                       documents_text(user, exc.documents, back))
    if exc.others:
        # без совета отвязать документы: счёт всё равно не удалится
        return format_html("{} Кроме того, {}", text, protected_details(ProtectedError("", exc.others)))
    return format_html("{} {}", text, _advice(exc.documents))


def unpost_refusal(user, exc, back=""):
    return format_html("{} — {}. Сначала снимите их с проведения.", str(exc), documents_text(user, exc.documents, back))


def drafts_note(user, invoice, back=""):
    """Счёт вернулся в черновики, а с ним связаны черновики документов: связь сохранена. Нет таких — пусто."""
    documents = linked([invoice.pk])
    if not documents:
        return mark_safe("")
    return format_html("Со счётом остались связаны черновики: {}. Они созданы по прежним данным — после правки "
                       "счёта проверьте их.", documents_text(user, documents, back))
