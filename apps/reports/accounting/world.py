"""Чтение данных порциями и небольшие справочники, общие для шагов.

Документы читаются по возрастанию id порциями, строки — одним запросом на порцию: в памяти только
текущая порция и id найденных документов. Правила денег берутся из программы (line_total, vat_amount,
Organization.charges_vat, refunds.invoice_money, build_payment_payload), здесь они не повторяются.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from functools import cached_property
from types import SimpleNamespace

from django.db.models import Count, Q

from apps.catalog.models import Product
from apps.core.constants import DOC_POSTED, VAT_NONE, VAT_RATES, line_total
from apps.core.models import Organization
from apps.documents.qr import build_payment_payload
from apps.partners import requisites
from apps.partners.models import BankAccount
from apps.purchases.models import Receipt, ReceiptLine, SupplierReturn, SupplierReturnLine
from apps.sales.models import CustomerReturn, CustomerReturnLine, Invoice, InvoiceLine, Shipment, ShipmentLine

ZERO = Decimal("0")
CENTS = Decimal("0.01")
SMALL = Decimal("0.05")                 # «копейки»: такой остаток объясняется округлением
NEW_RATE_DATE = date(2026, 1, 1)        # с этого дня основная ставка — 22 %


@dataclass(frozen=True)
class Kind:
    """Вид документа со строками."""

    key: str
    model: type
    lines: type
    fk: str                 # поле строки, которое ссылается на документ
    posted: str = DOC_POSTED


KINDS = {
    "invoice": Kind("invoice", Invoice, InvoiceLine, "invoice", Invoice.STATUS_ISSUED),
    "shipment": Kind("shipment", Shipment, ShipmentLine, "shipment"),
    "customer_return": Kind("customer_return", CustomerReturn, CustomerReturnLine, "document"),
    "receipt": Kind("receipt", Receipt, ReceiptLine, "receipt"),
    "supplier_return": Kind("supplier_return", SupplierReturn, SupplierReturnLine, "document"),
}


@dataclass(frozen=True)
class Line:
    product: int
    quantity: Decimal
    price: Decimal
    discount: Decimal
    rate: str
    is_service: bool = False
    pk: int = 0
    total: Decimal = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "total", line_total(self.quantity, self.price, self.discount))

    @property
    def exact(self):
        """Сумма до округления — та же формула, что в line_total (совпадение держит тест)."""
        return self.quantity * self.price * (1 - self.discount / 100)

    @property
    def terms(self):
        return self.price, self.discount


def half_up(value):
    return value.quantize(CENTS, rounding=ROUND_HALF_UP)


def chunks(queryset, fields, size):
    """Строки выборки по возрастанию id, порциями: [(id, поле, …), …]."""
    last = 0
    while True:
        rows = list(queryset.filter(pk__gt=last).order_by("pk").values_list("pk", *fields)[:size])
        if not rows:
            return
        yield rows
        last = rows[-1][0]


def lines_of(kind, ids):
    """{id документа: [Line]}."""
    result = defaultdict(list)
    rows = kind.lines._base_manager.filter(**{f"{kind.fk}__in": list(ids)}).order_by("pk").values_list(
        kind.fk, "product_id", "quantity", "price", "discount", "vat_rate", "product__item_type", "pk")
    for owner, product, quantity, price, discount, rate, item_type, pk in rows:
        result[owner].append(Line(product, quantity, price, discount, rate, item_type == Product.TYPE_SERVICE, pk))
    return result


def total_of(lines):
    return sum((line.total for line in lines), ZERO)


def by_product(lines):
    """{товар: количество}: строки одного товара складываются."""
    totals = defaultdict(lambda: ZERO)
    for line in lines:
        totals[line.product] += line.quantity
    return totals


def taxed(lines):
    """Есть ли в документе налог — так же решают печатные формы (documents.views._lines_payload)."""
    return any(line.rate != VAT_NONE and VAT_RATES.get(line.rate) for line in lines)


class World:
    """Справочники, которые помещаются в память целиком, и настройки прогона."""

    def __init__(self, chunk=500, with_ids=False):
        self.chunk = chunk
        self.with_ids = with_ids

    @cached_property
    def organizations(self):
        return Organization.objects.in_bulk()

    @cached_property
    def with_qr(self):
        """Организации, у счетов которых печатается QR-код: реквизитов хватает банку."""
        sample = SimpleNamespace(number="0", date=NEW_RATE_DATE)
        return {pk for pk, org in self.organizations.items() if build_payment_payload(org, sample, None)}

    @cached_property
    def bank_states(self):
        """{контрагент: (счетов, из них основных)} — только контрагенты со счетами."""
        rows = BankAccount.objects.order_by().values_list("counterparty_id").annotate(
            total=Count("pk"), main=Count("pk", filter=Q(is_default=True)))
        return {pk: (total, main) for pk, total, main in rows}

    def bank_unclear(self, counterparty_id):
        """Счетов несколько, а единственного основного нет — правило печатных форм (requisites.bank_state)."""
        return requisites.bank_state(*self.bank_states.get(counterparty_id, (0, 0))) in (
            requisites.NO_MAIN, requisites.SEVERAL_MAIN)
