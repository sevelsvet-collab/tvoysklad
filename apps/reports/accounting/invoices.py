"""Счета: платежи, возвраты денег, отгрузки. Один проход по счетам, на порцию — постоянное число запросов."""
from collections import defaultdict
from types import SimpleNamespace

from apps.core.constants import DOC_POSTED
from apps.finance.debt import FREE, OVERPAID, PAID, invoice_debt
from apps.finance.models import Payment
from apps.reports.services import past_due
from apps.sales import invoice_links
from apps.sales.models import CustomerReturnLine, Invoice, Shipment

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
        for invoice in invoices:
            invoice.lines = lines.get(invoice.pk, [])
            invoice.total = total_of(invoice.lines)
        debts = invoice_debt(invoices)              # тот же расчёт, что в карточке счёта, QR-коде и просроченных
        # что видит защита от удаления счёта: она спрашивается сама, правило здесь не повторяется
        guarded = defaultdict(set)
        for document in invoice_links.linked(ids):
            guarded[document.invoice_id].add(document._meta.model_name)
        shipments = _shipments(ids)
        for invoice in invoices:
            invoice.payments = payments.get(invoice.pk, [])
            invoice.debt = debts[invoice.pk]
            invoice.guarded = guarded[invoice.pk]
            invoice.shipments = shipments.get(invoice.pk, [])
            _payments(out, invoice)
            _debt(world, out, invoice)
            _shipped(out, invoice)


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
        if "payment" not in invoice.guarded:
            out.hit("D-PAY-08", "invoice", pk, detail="с проведёнными платежами" if posted else "только с черновиками")


def _debt(world, out, invoice):
    pk, debt = invoice.pk, invoice.debt
    net = debt.received - debt.refunded             # осталось у организации
    if debt.received or debt.refunded:
        out.checked("D-REF-09")
        if ZERO < abs(invoice.total - net) <= SMALL and net > 0:
            out.hit("D-REF-09", "invoice", pk)
    if debt.refunded:
        out.checked("D-REF-07")
        if invoice.paid != net:
            out.hit("D-REF-07", "invoice", pk)
    goods = any(quantity > 0 for shipment in invoice.shipments if shipment.posted
                for quantity in shipment.returned.values())
    if debt.received and (goods or debt.refunded):
        out.checked("D-REF-10")
        if goods and not debt.refunded:
            out.hit("D-REF-10", "invoice", pk, detail="товар вернули, деньги нет")
        elif debt.refunded and not goods:
            out.hit("D-REF-10", "invoice", pk, detail="деньги вернули, товар нет")
    if not invoice.issued:
        return

    for check_id in ("D-REF-06", "D-REF-11", "D-PRINT-05", "D-PRINT-06", "D-PRINT-11"):
        out.checked(check_id)
    _compare(out, invoice, net)
    with_qr = invoice.organization_id in world.with_qr
    if debt.unknown:
        out.hit("D-REF-06", "invoice", pk)
        for reason in debt.reasons:
            out.detail("D-REF-06", reason)
        if with_qr:
            out.hit("D-PRINT-11", "invoice", pk)
    elif with_qr and debt.owed:
        if debt.left < invoice.total:
            out.hit("D-PRINT-05", "invoice", pk)
    elif with_qr and debt.state != FREE:
        out.hit("D-PRINT-06", "invoice", pk, detail=CLOSED_AS.get(debt.state, "товар возвращён или заказ отменён"))


CLOSED_AS = {PAID: "оплачен полностью", OVERPAID: "переплачен"}


def _compare(out, invoice, net):
    """Остаток по прежним правилам и по нынешнему. Раньше их было два: платёж из счёта, список и просроченные вычитали
    «Оплачено», QR-код — ещё и прибавлял возвращённые деньги."""
    debt, pk = invoice.debt, invoice.pk
    by_paid, by_money = max(ZERO, invoice.total - invoice.paid), max(ZERO, invoice.total - net)
    if by_paid == by_money == debt.left and not debt.unknown:
        return
    if not (by_paid or by_money):
        return                                      # долга не было и нет: изменилось только пояснение
    out.hit("D-REF-11", "invoice", pk, detail="теперь требуется сверка" if debt.unknown else
            "остаток другой" if debt.owed else "задолженности больше нет")
    if by_paid != by_money:
        out.detail("D-REF-11", "раньше QR-код и платёж из счёта называли разные суммы")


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
    if "shipment" not in invoice.guarded:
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
    """Счета из отчёта «Просроченные», у которых округлённая сумма уже оплачена, и счета, срок которых прошёл, а
    задолженность не определена: в просроченные они не входят."""
    late, unclear = past_due()
    out.checked("D-PAY-14", len(late) + len(unclear))
    for invoice in unclear:
        out.hit("D-PAY-14", "invoice", invoice.pk)
    listed = {invoice.pk: invoice.paid_amount for invoice in late}
    out.checked("D-PAY-02", len(listed))
    ids = sorted(listed)
    for start in range(0, len(ids), world.chunk):
        part = ids[start:start + world.chunk]
        lines = lines_of(KINDS["invoice"], part)
        for pk in part:
            if total_of(lines.get(pk, [])) <= listed[pk]:
                out.hit("D-PAY-02", "invoice", pk)
