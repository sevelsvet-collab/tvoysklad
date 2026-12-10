"""Счёт покупателю из отгрузки (п. 8 пакета удобства документов, docs/document-usability-package.md).

Связь — существующая: Shipment.invoice («Счёт-основание», одна отгрузка — один счёт,
у счёта может быть несколько отгрузок). Вторая связь не вводится. Созданный счёт
записывается в это поле отгрузки — так же связаны отгрузки, созданные из счёта.
Последствия этой связи — те же, что у отгрузки из счёта:
    * «Отгружено» счёта (Invoice.shipped_amount, список счетов) и справочное «отгружено
      по счёту» во взаиморасчётах учитывают отгрузку, когда она проведена;
    * задолженность считается по отгрузкам и платежам (apps/finance/settlements.py) — не
      меняется; «Оплачено» счёта ведут только платежи — у нового счёта 0;
    * заказ покупателя (apps/orders) связан со счетами отдельно (OrderInvoice) — новый
      счёт ни к какому заказу не привязывается;
    * автоматическое основание ТОРГ-12 этой отгрузки — связанный счёт
      (Shipment.torg12_basis_auto): после создания печатается «Счёт № … от …», если
      основание не задано вручную.

Счёт создаётся сразу черновиком одной транзакцией вместе со связью: строка отгрузки
блокируется, связь записывается условно (только если её ещё нет), при любой ошибке
откатываются счёт, строки, номер и связь. Поэтому повторный клик, повтор запроса и
одновременные запросы дают один счёт: второй запрос видит связь и ведёт к уже
созданному счёту. На SQLite блокировки строки нет — там тот же результат даёт
условная запись связи: проигравший запрос откатывает свой счёт.

Переносятся только поля из HEADER_COPIED и LINE_COPIED — сохранённые значения
отгрузки, а не текущие цены справочника. Каждое другое поле отгрузки и её строки
названо в HEADER_SKIPPED и LINE_SKIPPED, поля счёта, которые остаются как у нового
счёта, — в INVOICE_DEFAULTS (apps/sales/tests_invoice_from_shipment.py сверяет списки
с моделями). Номер, дата и время — по правилам нового счёта (assign_document_number,
значения модели по умолчанию).
"""
from django.db import transaction

from apps.core.based_on import LINE_FIELDS, create_based_on

from .forms import customers
from .models import Invoice, InvoiceLine, Shipment

HEADER_COPIED = ("organization", "warehouse", "customer")
HEADER_SKIPPED = (
    "id", "number", "date", "time",     # у счёта свои: номер по правилам нового счёта, дата и время — текущие
    "comment",                          # комментарий о выдаче товара; счёт → отгрузка его тоже не переносит
    "invoice",                          # сама связь — в неё записывается созданный счёт
    "torg12_basis",                     # реквизит печати ТОРГ-12
    "status", "created_at",             # проведение и служебное
)
LINE_COPIED = LINE_FIELDS             # те же поля, что переносит счёт → отгрузка
LINE_SKIPPED = (
    "id", "shipment",
    "cost_price", "cost_open_qty", "cost_amount",   # себестоимость — результат проведения отгрузки
)
# Поля счёта, которые не берутся из отгрузки: как у нового счёта, созданного вручную
INVOICE_DEFAULTS = (
    "id", "number", "date", "time",     # номер — при сохранении, дата и время — текущие
    "contract", "due_date", "comment",  # у отгрузки их нет
    "status", "paid_amount", "created_at",  # черновик, без оплат
)


class Refused(Exception):
    """Счёт не создан, ничего не записано; текст — для пользователя."""


class _AlreadyLinked(Exception):
    """Связь появилась между чтением отгрузки и записью — созданный счёт откатывается."""


def problems_before(shipment, lines):
    """Почему счёт по этой отгрузке создать нельзя (пустой список — можно)."""
    found = []
    if not lines:
        found.append("В отгрузке нет позиций — счёт не создан. Добавьте позиции и сохраните отгрузку.")
    if not shipment.customer.is_active:
        found.append(f"Покупатель «{shipment.customer}» в архиве — счёт не создан: новый счёт выставляется "
                     "только действующему покупателю. Верните контрагента из архива и повторите.")
    elif not customers().filter(pk=shipment.customer_id).exists():
        found.append(f"Контрагент «{shipment.customer}» больше не отмечен как покупатель — счёт не создан. "
                     "Отметьте его покупателем в карточке контрагента и повторите.")
    return found


def notices_after(shipment, lines):
    """Что в созданном счёте стоит проверить — счёт создан, это не ошибки."""
    found = []
    if not shipment.organization.is_active:
        found.append(f"Организация «{shipment.organization}» в архиве — счёт создан от её имени, как отгрузка.")
    if not shipment.warehouse.is_active:
        found.append(f"Склад «{shipment.warehouse}» в архиве — в счёте он остался, как в отгрузке.")
    archived = [line.product.name for line in lines if not line.product.is_active]
    if archived:
        names = ", ".join(f"«{name}»" for name in dict.fromkeys(archived))
        found.append(f"Товары в архиве: {names} — перенесены в счёт, как в отгрузке.")
    if not shipment.organization.charges_vat and any(line.vat_rate != "none" for line in lines):
        found.append(f"Организация «{shipment.organization}» сейчас не выставляет НДС — "
                     "ставки в строках счёта «Без НДС».")
    return found


def locked_shipment(pk):
    """Отгрузка под блокировкой строки до конца транзакции (на PostgreSQL; SQLite не блокирует).
    Одновременный запрос по той же отгрузке ждёт здесь и затем видит записанную связь."""
    return (Shipment.objects.select_for_update(of=("self",))
            .select_related("organization", "warehouse", "customer").filter(pk=pk).first())


def source_lines(shipment):
    """Строки отгрузки в порядке документа (карточка показывает их по pk)."""
    return list(shipment.lines.select_related("product").order_by("pk"))


def create(shipment_pk):
    """Создаёт черновик счёта по отгрузке и связывает их.

    Возвращает (счёт, создан ли, замечания). Отгрузка уже связана со счётом —
    (этот счёт, False, []): новый не создаётся. Отгрузки нет — (None, False, []).
    Refused — счёт создать нельзя (problems_before). Любая другая ошибка откатывает
    всё, что успело записаться, и уходит вызывающему.
    """
    try:
        with transaction.atomic():
            shipment = locked_shipment(shipment_pk)
            if shipment is None:
                return None, False, []
            if shipment.invoice_id is not None:
                return Invoice.objects.filter(pk=shipment.invoice_id).first(), False, []
            lines = source_lines(shipment)
            refused = problems_before(shipment, lines)
            if refused:
                raise Refused(" ".join(refused))
            rows = [{name: getattr(line, name) for name in LINE_COPIED} for line in lines]
            if not shipment.organization.charges_vat:
                for row in rows:
                    row["vat_rate"] = "none"            # как при сохранении любого счёта такой организации
            invoice = create_based_on(shipment, Invoice, InvoiceLine, "invoice",
                                      {name: getattr(shipment, name) for name in HEADER_COPIED}, rows=rows)
            # Условная запись: связь появилась между чтением и записью (SQLite без блокировки строки) —
            # этот счёт откатывается, ведём к уже связанному.
            if not Shipment.objects.filter(pk=shipment.pk, invoice__isnull=True).update(invoice=invoice):
                raise _AlreadyLinked
            return invoice, True, notices_after(shipment, lines)
    except _AlreadyLinked:
        linked = Shipment.objects.filter(pk=shipment_pk).values_list("invoice_id", flat=True).first()
        return (Invoice.objects.filter(pk=linked).first() if linked else None), False, []
