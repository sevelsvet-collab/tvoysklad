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
    * автоматическое основание ТОРГ-12 — связанный счёт (Shipment.torg12_basis_auto).
      Чтобы создание счёта не меняло печать отгрузки, прежнее основание закрепляется той же
      записью, что и связь (Shipment.torg12_basis_kept): у отгрузки без счёта — «не печатать»;
      текст вручную и «не печатать» не трогаются. Отгрузки, созданные из счёта, печатают свой
      счёт автоматически, как и раньше.

Ставки НДС переносятся как есть. Если организация сейчас не выставляет НДС, а в строках
отгрузки есть ставки НДС (отгрузку оформили, когда выставляла), счёт не создаётся: любое
сохранение счёта такой организации переводит все строки в «Без НДС»
(LineDocumentMixin._apply_organization_vat), и исторические ставки незаметно пропали бы.
Ставка, которой нет среди ставок счёта (VAT_CHOICES), — тоже отказ.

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
from typing import NamedTuple

from django.db import transaction

from apps.core.based_on import LINE_FIELDS, create_based_on
from apps.core.constants import VAT_CHOICES, VAT_NONE

from .forms import customers
from .models import Invoice, InvoiceLine, Shipment

HEADER_COPIED = ("organization", "warehouse", "customer")
HEADER_SKIPPED = (
    "id", "number", "date", "time",     # у счёта свои: номер по правилам нового счёта, дата и время — текущие
    "comment",                          # комментарий о выдаче товара; счёт → отгрузка его тоже не переносит
    "invoice",                          # сама связь — в неё записывается созданный счёт
    "torg12_basis", "torg12_basis_blank",   # основание ТОРГ-12 — остаётся у отгрузки (закрепляется прежним)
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


class _Changed(Exception):
    """Связь или основание ТОРГ-12 изменились между чтением отгрузки и записью — созданный счёт
    откатывается."""


class Result(NamedTuple):
    invoice: object             # созданный или уже связанный счёт; None — отгрузки нет или она только что изменилась
    created: bool
    notices: list               # что проверить в созданном счёте
    basis_kept: str | None = None   # основание ТОРГ-12 закреплено прежним: что печатается ("" — ничего)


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
    found.extend(vat_conflicts(shipment, lines))
    return found


def vat_conflicts(shipment, lines):
    """Ставки строк, которые счёт этой организации сохранить не может (см. описание модуля)."""
    known = dict(VAT_CHOICES)
    unknown = list(dict.fromkeys(line.vat_rate for line in lines if line.vat_rate not in known))
    if unknown:
        return [f"В строках отгрузки ставки НДС, которых нет среди ставок счёта: {', '.join(unknown)} — "
                "счёт не создан."]
    taxed = list(dict.fromkeys(known[line.vat_rate] for line in lines if line.vat_rate != VAT_NONE))
    if taxed and not shipment.organization.charges_vat:
        return [f"Организация «{shipment.organization}» сейчас не выставляет НДС, а в строках отгрузки есть "
                f"ставки НДС ({', '.join(taxed)}) — счёт не создан. Счёт этой организации сохраняется только "
                "«Без НДС», ставки отгрузки в нём не сохранились бы. Отгрузка не изменилась; если нужен счёт "
                "без НДС, создайте его вручную."]
    return []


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
    """Создаёт черновик счёта по отгрузке, связывает их и закрепляет прежнее основание ТОРГ-12.

    Возвращает Result. Отгрузка уже связана со счётом — Result(этот счёт, False, []):
    новый не создаётся, основание не трогается. Отгрузки нет — Result(None, False, []).
    Refused — счёт создать нельзя (problems_before). Любая другая ошибка откатывает
    всё, что успело записаться (счёт, строки, номер, связь, основание), и уходит вызывающему.
    """
    try:
        with transaction.atomic():
            shipment = locked_shipment(shipment_pk)
            if shipment is None:
                return Result(None, False, [])
            if shipment.invoice_id is not None:
                return Result(Invoice.objects.filter(pk=shipment.invoice_id).first(), False, [])
            lines = source_lines(shipment)
            refused = problems_before(shipment, lines)
            if refused:
                raise Refused(" ".join(refused))
            rows = [{name: getattr(line, name) for name in LINE_COPIED} for line in lines]
            invoice = create_based_on(shipment, Invoice, InvoiceLine, "invoice",
                                      {name: getattr(shipment, name) for name in HEADER_COPIED}, rows=rows)
            kept = shipment.torg12_basis_kept()
            # Условная запись связи и основания одним UPDATE: только если связи всё ещё нет, а основание
            # всё ещё автоматическое (SQLite без блокировки строки). Иначе этот счёт откатывается.
            unchanged = {"pk": shipment.pk, "invoice__isnull": True}
            if kept:
                unchanged.update(torg12_basis__isnull=True, torg12_basis_blank=False)
            if not Shipment.objects.filter(**unchanged).update(invoice=invoice, **kept):
                raise _Changed
            basis = (kept.get("torg12_basis") or "") if kept else None
            return Result(invoice, True, notices_after(shipment, lines), basis)
    except _Changed:
        linked = Shipment.objects.filter(pk=shipment_pk).values_list("invoice_id", flat=True).first()
        return Result(Invoice.objects.filter(pk=linked).first() if linked else None, False, [])
