"""Счета: платежи, возвраты денег, отгрузки. Один проход по счетам, на порцию — постоянное число запросов."""
from collections import defaultdict
from types import SimpleNamespace

from apps.core.constants import DOC_POSTED
from apps.finance import refunds
from apps.finance.models import Payment, RefundAllocation
from apps.orders.models import OrderInvoice
from apps.reports.services import overdue_invoices
from apps.sales.models import CustomerReturnLine, Invoice, Shipment
from apps.tasks.models import Task

from .world import KINDS, SMALL, ZERO, by_product, chunks, lines_of, total_of


def scan(world, out):
    fields = ("organization_id", "customer_id", "status", "paid_amount", "contract_id")
    for rows in chunks(Invoice.objects, fields, world.chunk):
        invoices = [SimpleNamespace(pk=pk, organization_id=org, customer_id=customer, paid=paid,
                                    issued=status == Invoice.STATUS_ISSUED)
                    for pk, org, customer, status, paid, _ in rows]
        ids = [invoice.pk for invoice in invoices]
        lines = lines_of(KINDS["invoice"], ids)
        payments = defaultdict(list)
        for payment in Payment.objects.filter(invoice_id__in=ids).order_by("pk").values(
                "invoice_id", "kind", "status", "settlement_purpose", "organization_id", "counterparty_id", "amount"):
            payments[payment["invoice_id"]].append(payment)
        money = refunds.invoice_money(invoices)
        locked = _locked(ids)
        shipments = _shipments(ids)
        for invoice in invoices:
            invoice.lines = lines.get(invoice.pk, [])
            invoice.total = total_of(invoice.lines)
            invoice.payments = payments.get(invoice.pk, [])
            invoice.money = money[invoice.pk]
            invoice.locked = invoice.pk in locked
            invoice.shipments = shipments.get(invoice.pk, [])
            _payments(out, invoice)
            _debt(world, out, invoice)
            _shipped(out, invoice)


def _locked(ids):
    """Счета, которые не даст удалить внешний ключ: заказ, задача, распределение возврата."""
    return (set(OrderInvoice.objects.filter(invoice_id__in=ids).values_list("invoice_id", flat=True))
            | set(Task.objects.filter(invoice_id__in=ids).values_list("invoice_id", flat=True))
            | set(RefundAllocation.objects.filter(source_invoice_id__in=ids).values_list("source_invoice_id", flat=True)))


def _shipments(ids):
    """{id счёта: отгрузки со строками и возвращённым количеством}."""
    result, by_pk = defaultdict(list), {}
    for pk, invoice_id, org, customer, status in Shipment.objects.filter(invoice_id__in=ids).order_by("pk").values_list(
            "pk", "invoice_id", "organization_id", "customer_id", "status"):
        shipment = SimpleNamespace(pk=pk, organization_id=org, customer_id=customer, posted=status == DOC_POSTED,
                                   returned=defaultdict(lambda: ZERO))
        by_pk[pk] = shipment
        result[invoice_id].append(shipment)
    lines = lines_of(KINDS["shipment"], by_pk)
    for pk, shipment in by_pk.items():
        shipment.lines = lines.get(pk, [])
    for shipment_id, product, quantity in CustomerReturnLine.objects.filter(
            document__shipment_id__in=list(by_pk), document__status=DOC_POSTED).values_list(
            "document__shipment_id", "product_id", "quantity"):
        by_pk[shipment_id].returned[product] += quantity
    return result


# ---------- платежи счёта

def _payments(out, invoice):
    pk, linked = invoice.pk, invoice.payments
    posted = [payment for payment in linked if payment["status"] == DOC_POSTED]
    received = sum((payment["amount"] for payment in posted if payment["kind"] == Payment.KIND_IN), ZERO)
    for check_id in ("D-PAY-01", "D-PAY-03", "D-PAY-04"):
        out.checked(check_id)
    if invoice.paid != received:                                # services.paid_amount_differences
        out.hit("D-PAY-01", "invoice", pk)
    if 0 < invoice.paid < invoice.total:
        out.hit("D-PAY-03", "invoice", pk)
    elif invoice.paid > max(invoice.total, ZERO):
        out.hit("D-PAY-04", "invoice", pk)
    if not invoice.issued:
        out.checked("D-PAY-06")
        out.checked("D-PAY-07")
        if posted:
            out.hit("D-PAY-06", "invoice", pk)
        elif linked:
            out.hit("D-PAY-07", "invoice", pk)
    if linked:
        out.checked("D-PAY-08")
        if invoice.locked:
            out.detail("D-PAY-08", "защищены заказом, задачей или распределением возврата")
        else:
            out.hit("D-PAY-08", "invoice", pk, detail="с проведёнными платежами" if posted else "только с черновиками")


def _debt(world, out, invoice):
    pk, money = invoice.pk, invoice.money
    if money.received or money.refunded:
        out.checked("D-REF-09")
        if ZERO < abs(invoice.total - money.left) <= SMALL and money.left > 0:
            out.hit("D-REF-09", "invoice", pk)
    if money.refunded:
        out.checked("D-REF-07")
        if invoice.paid != money.left:
            out.hit("D-REF-07", "invoice", pk)
    goods = any(quantity > 0 for shipment in invoice.shipments if shipment.posted
                for quantity in shipment.returned.values())
    if money.received and (goods or money.refunded):
        out.checked("D-REF-10")
        if goods and not money.refunded:
            out.hit("D-REF-10", "invoice", pk, detail="товар вернули, деньги нет")
        elif money.refunded and not goods:
            out.hit("D-REF-10", "invoice", pk, detail="деньги вернули, товар нет")
    if not invoice.issued:
        return

    out.checked("D-REF-06")
    out.checked("D-PRINT-05")
    out.checked("D-PRINT-06")
    reasons = debt_unknown(invoice)
    if reasons:
        out.hit("D-REF-06", "invoice", pk)
        for reason in reasons:
            out.detail("D-REF-06", reason)
    elif invoice.organization_id in world.with_qr:
        if money.left >= invoice.total:
            out.hit("D-PRINT-06", "invoice", pk, detail="переплачен" if money.left > invoice.total else "оплачен полностью")
        elif money.left > 0:
            out.hit("D-PRINT-05", "invoice", pk)


def debt_unknown(invoice):
    """Почему задолженность по счёту нельзя назвать точно. Пусто — можно.

    Условия те же, что у публичной страницы счёта в feature/document-sharing (apps/sharing/page.py, _paid):
    при переносе QR-кода правило должно остаться одно."""
    money, reasons = invoice.money, []
    if invoice.total <= 0:
        reasons.append("сумма счёта не больше нуля")
    own = (Payment.KIND_IN, Payment.PURPOSE_CUSTOMER_PAYMENT, invoice.organization_id, invoice.customer_id)
    if any((payment["kind"], payment["settlement_purpose"], payment["organization_id"], payment["counterparty_id"]) != own
           for payment in invoice.payments if payment["status"] == DOC_POSTED):
        reasons.append("по счёту проведён чужой платёж")
    if money.uncertain:
        reasons.append("возврат покупателю без полной исходной оплаты")
    if money.unclassified_out > 0:
        reasons.append("исходящий платёж покупателю без назначения")
    if money.left < 0:
        reasons.append("возвращено больше, чем получено")
    return reasons


# ---------- отгрузки по счёту

def _shipped(out, invoice):
    pk, shipments = invoice.pk, invoice.shipments
    out.checked("D-SHIP-01")
    out.checked("D-SHIP-03")
    posted = [shipment for shipment in shipments if shipment.posted]
    drafts = [shipment for shipment in shipments if not shipment.posted]
    if len(posted) > 1:
        out.hit("D-SHIP-01", "invoice", pk, detail="две" if len(posted) == 2 else "три и больше")
    if len(drafts) > 1:
        out.hit("D-SHIP-03", "invoice", pk)
    if not shipments:
        return
    out.checked("D-LINK-05")
    if invoice.locked:
        out.detail("D-LINK-05", "защищены заказом, задачей или распределением возврата")
    else:
        out.hit("D-LINK-05", "invoice", pk)
    out.checked("D-SHIP-07", len(shipments))
    for shipment in shipments:
        if shipment.organization_id != invoice.organization_id:
            out.hit("D-SHIP-07", "shipment", shipment.pk, detail="организация")
        elif shipment.customer_id != invoice.customer_id:
            out.hit("D-SHIP-07", "shipment", shipment.pk, detail="покупатель")
    for check_id in ("D-SHIP-02", "D-SHIP-04", "D-SHIP-05", "D-SHIP-06", "D-SHIP-12"):
        out.checked(check_id)
    if posted and not invoice.issued:
        out.hit("D-SHIP-12", "invoice", pk)
    _quantities(out, invoice, posted, drafts)
    _terms(out, invoice, posted)


def _quantities(out, invoice, posted, drafts):
    pk = invoice.pk
    ordered = by_product(invoice.lines)
    given, planned = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for shipment in posted:
        for product, quantity in by_product(shipment.lines).items():
            given[product] += quantity - shipment.returned.get(product, ZERO)       # возвращённое отгружают снова
    for shipment in drafts:
        for product, quantity in by_product(shipment.lines).items():
            planned[product] += quantity
    if posted and any(given.get(product, ZERO) < quantity for product, quantity in ordered.items()):
        out.hit("D-SHIP-02", "invoice", pk)
    foreign = sum(given[product] > 0 for product in given if product not in ordered)
    over = sum(given[product] > ordered[product] for product in given if product in ordered)
    ahead = sum(given.get(product, ZERO) <= ordered[product] < given.get(product, ZERO) + quantity
                for product, quantity in planned.items() if product in ordered)
    if foreign:
        out.hit("D-SHIP-06", "invoice", pk, foreign)
    if over:
        out.hit("D-SHIP-04", "invoice", pk, over)
    if ahead:
        out.hit("D-SHIP-05", "invoice", pk, ahead)


def _terms(out, invoice, posted):
    """Цена, скидка и ставка отгрузки против счёта. Строку счёта отгрузка не хранит: подходит любая
    строка этого товара; если строк с разными ценами несколько и ни одна не подошла — сравнить не с чем."""
    terms, rates = defaultdict(set), defaultdict(set)
    for line in invoice.lines:
        terms[line.product].add(line.terms)
        rates[line.product].add(line.rate)
    for shipment in posted:
        for line in shipment.lines:
            if line.product not in terms:
                continue
            out.checked("D-SHIP-08")
            out.checked("D-SHIP-09")
            out.checked("D-TAX-09")
            if line.terms not in terms[line.product]:
                single = len(terms[line.product]) == 1
                out.hit("D-SHIP-08" if single else "D-SHIP-09", "shipment", shipment.pk)
            if line.rate not in rates[line.product]:
                out.hit("D-TAX-09", "shipment", shipment.pk, detail="отгрузка и счёт")


# ---------- список просроченных

def overdue(world, out):
    """Счета из отчёта «Просроченные», у которых округлённая сумма уже оплачена."""
    listed = dict(overdue_invoices().values_list("pk", "paid_amount"))
    out.checked("D-PAY-02", len(listed))
    ids = sorted(listed)
    for start in range(0, len(ids), world.chunk):
        part = ids[start:start + world.chunk]
        lines = lines_of(KINDS["invoice"], part)
        for pk in part:
            if total_of(lines.get(pk, [])) <= listed[pk]:
                out.hit("D-PAY-02", "invoice", pk)
