"""Сколько покупатель должен по счёту и можно ли это назвать точно (РЕШ-03, VAT-P2-5).

Второго способа расчёта здесь нет: поступления и возвраты считает refunds.invoice_money, сумму счёта —
сам документ (округлённые суммы строк). «Оплачено» счёта (Invoice.paid_amount) не используется: возвраты его
не уменьшают.

Правило «задолженность неизвестна» — одно для печатного счёта, карточки и диагностики (D-REF-06). Условия те же,
что у публичной страницы счёта в feature/document-sharing (apps/sharing/page.py, _paid): при объединении веток
страница должна перейти на unknown_reasons, а не держать свою копию.

Только чтение.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from apps.core.constants import DOC_POSTED

from . import refunds
from .models import Payment

ZERO = Decimal("0.00")

NOT_PAID, PARTIAL, PAID, OVERPAID = "not_paid", "partial", "paid", "overpaid"
FREE = "free"               # сумма счёта — ноль: платить нечего
UNKNOWN = "unknown"         # сумму нельзя назвать точно

# Причины неизвестной задолженности. Тексты видит сотрудник и отчёт диагностики: названий, номеров и сумм в них нет.
NO_TOTAL = "сумма счёта не больше нуля"
FOREIGN = "по счёту проведён чужой платёж"
OLD_REFUND = "возврат покупателю без полной исходной оплаты"
NO_PURPOSE = "исходящий платёж покупателю без назначения"
OVER_REFUND = "возвращено больше, чем получено"

# То же — подробнее, для сотрудника: что проверить
HINTS = {
    FOREIGN: "по счёту проведён платёж другого вида, другой организации или другого контрагента",
    OLD_REFUND: "у покупателя есть возврат денег, для которого указана не вся исходная оплата",
    NO_PURPOSE: "покупателю проведён исходящий платёж без назначения — возможно, это возврат",
    OVER_REFUND: "по оплатам счёта возвращено больше, чем получено",
}


@dataclass(frozen=True)
class Debt:
    """total — сумма счёта, paid — поступило за вычетом возвратов. При UNKNOWN paid показывать нельзя."""

    state: str
    total: Decimal = ZERO
    paid: Decimal = ZERO
    reasons: tuple = ()

    @property
    def left(self):
        """К оплате. Неизвестно — ноль: подставить сумму наугад нельзя."""
        return max(ZERO, self.total - self.paid) if self.state in (NOT_PAID, PARTIAL) else ZERO

    @property
    def over(self):
        return self.paid - self.total if self.state == OVERPAID else ZERO

    @property
    def hints(self):
        return [HINTS[reason] for reason in self.reasons if reason in HINTS]


def foreign(payment, organization_id, customer_id):
    """Проведённый платёж счёта, который не является оплатой его покупателя его организации. payment — словарь."""
    return (payment["status"] == DOC_POSTED
            and (payment["kind"], payment["settlement_purpose"], payment["organization_id"], payment["counterparty_id"])
            != (Payment.KIND_IN, Payment.PURPOSE_CUSTOMER_PAYMENT, organization_id, customer_id))


def unknown_reasons(total, money, has_foreign):
    """Почему задолженность нельзя назвать точно. Пусто — можно. money — refunds.Money счёта."""
    reasons = []
    if total <= 0:
        reasons.append(NO_TOTAL)
    if has_foreign:
        reasons.append(FOREIGN)
    if money.uncertain:
        reasons.append(OLD_REFUND)
    if money.unclassified_out > 0:
        reasons.append(NO_PURPOSE)
    if money.left < 0:
        reasons.append(OVER_REFUND)
    return reasons


def invoice_debt(invoices, totals=None):
    """{id счёта: Debt}. totals — {id счёта: сумма}, если строки уже прочитаны: печатная форма считает остаток от той
    же суммы, которую печатает. Иначе сумма берётся у самого счёта (Invoice.total)."""
    invoices = list(invoices)
    if not invoices:
        return {}
    payments = defaultdict(list)
    for payment in Payment.objects.filter(invoice_id__in=[invoice.pk for invoice in invoices], status=DOC_POSTED).values(
            "invoice_id", "status", "kind", "settlement_purpose", "organization_id", "counterparty_id"):
        payments[payment["invoice_id"]].append(payment)
    money = refunds.invoice_money(invoices)
    totals = totals or {}
    return {invoice.pk: _debt(invoice, totals[invoice.pk] if invoice.pk in totals else invoice.total,
                              money[invoice.pk], payments[invoice.pk]) for invoice in invoices}


def _debt(invoice, total, money, payments):
    reasons = unknown_reasons(total, money, any(
        foreign(payment, invoice.organization_id, invoice.customer_id) for payment in payments))
    if reasons == [NO_TOTAL] and total == 0 and money.received == 0:
        return Debt(FREE, total)
    if reasons:
        return Debt(UNKNOWN, total, reasons=tuple(reasons))
    if money.left == 0:
        state = NOT_PAID
    elif money.left < total:
        state = PARTIAL
    else:
        state = PAID if money.left == total else OVERPAID
    return Debt(state, total, money.left)
