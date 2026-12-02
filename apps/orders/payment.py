"""Подтверждённая оплата заказа — только по проведённым платежам finance.Payment.

Своего денежного учёта у заказа нет: каждая сумма считается заново. Черновики,
корректировки взаиморасчётов и остатков, «Оплачено» из запроса и ручные отметки
не участвуют.

    поступило     проведённые входящие платежи по счетам заказа;
    возвращено    проведённые исходящие платежи клиенту, отнесённые к заказу;
    под вопросом  проведённые исходящие платежи той же пары «организация + контрагент»
                  («Возврат покупателю» или «Не распределено») не раньше первой оплаты
                  заказа, которые никто не отнёс к заказу и не отметил «к заказам не
                  относится»;
    подтверждено  поступило − возвращено − под вопросом.

Почему «под вопросом»: финансовая модель не связывает возврат покупателю со счётом
(docs/crm-2.1-orders.md, раздел 2), поэтому такой платёж мог вернуть деньги именно
этого заказа. Другие деньги клиента вопроса не снимают — его снимает ответственный.
Платёж раньше первой оплаты вернуть её не мог. Если у отнесённого или отмеченного
платежа сменили клиента или организацию, отметка больше не действует.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Min, Sum

from apps.core.constants import DOC_POSTED
from apps.finance import services as finance
from apps.finance.models import Account, Payment

from .models import OrderInvoice, OrderRefund

ZERO = Decimal("0.00")
CUSTOMER_MONEY = (Payment.PURPOSE_CUSTOMER_PAYMENT, Payment.PURPOSE_UNALLOCATED)
MAYBE_REFUND = (Payment.PURPOSE_CUSTOMER_REFUND, Payment.PURPOSE_UNALLOCATED)


@dataclass(frozen=True)
class Paid:
    received: Decimal = ZERO
    refunded: Decimal = ZERO
    doubtful: Decimal = ZERO

    @property
    def confirmed(self):
        return self.received - self.refunded - self.doubtful

    @property
    def ok(self):
        """Можно начинать работы: подтверждена положительная оплата."""
        return self.confirmed > 0

    @property
    def problem(self):
        """Почему начинать нельзя — без сумм: текст видит и исполнитель без права на деньги."""
        if self.ok:
            return ""
        if self.received <= 0:
            return "нет подтверждённой оплаты — проведённого входящего платежа по счетам заказа"
        if self.received - self.refunded <= 0:
            return "оплата по заказу возвращена клиенту"
        return ("есть исходящие платежи этому клиенту, не отнесённые к заказам: оплата под вопросом. "
                "Отнесите платёж к заказу, по которому вернули деньги, или отметьте, что к заказам он не относится")


def for_orders(orders):
    """{id заказа: Paid} — четырьмя запросами на весь список."""
    orders = list(orders)
    if not orders:
        return {}
    pairs = dict(organization_id__in={order.organization_id for order in orders},
                 counterparty_id__in={order.customer_id for order in orders})
    posted = Payment.objects.filter(status=DOC_POSTED).order_by()

    invoice_order = dict(OrderInvoice.objects.filter(order__in=[order.pk for order in orders])
                         .values_list("invoice_id", "order_id"))
    received, first_paid = defaultdict(lambda: ZERO), {}
    incoming = (posted.filter(kind=Payment.KIND_IN, settlement_purpose__in=CUSTOMER_MONEY,
                              invoice_id__in=list(invoice_order))
                .values_list("invoice_id").annotate(total=Sum("amount"), first=Min("date")))
    for invoice_id, total, first in incoming:
        order_id = invoice_order[invoice_id]
        received[order_id] += total
        first_paid[order_id] = min(first, first_paid.get(order_id, first))

    assigned = {
        payment_id: (order_id, unrelated, (organization, customer))
        for payment_id, order_id, unrelated, organization, customer in OrderRefund.objects.filter(
            payment__organization_id__in=pairs["organization_id__in"],
            payment__counterparty_id__in=pairs["counterparty_id__in"],
        ).values_list("payment_id", "order_id", "unrelated", "order__organization_id", "order__customer_id")}
    refunded, unlinked = defaultdict(lambda: ZERO), defaultdict(list)
    outgoing = (posted.filter(kind=Payment.KIND_OUT, settlement_purpose__in=MAYBE_REFUND, **pairs)
                .values_list("pk", "organization_id", "counterparty_id", "amount", "date"))
    for payment_id, organization, customer, amount, date in outgoing:
        order_id, unrelated, pair = assigned.get(payment_id, (None, False, None))
        if pair != (organization, customer):        # не отнесён либо отнесён к другой паре
            unlinked[organization, customer].append((date, amount))
        elif not unrelated:
            refunded[order_id] += amount

    result = {}
    for order in orders:
        got, back, first = received[order.pk], refunded[order.pk], first_paid.get(order.pk)
        doubtful = ZERO
        if first is not None:
            doubtful = sum((amount for date, amount in unlinked[order.organization_id, order.customer_id]
                            if date >= first), ZERO)
        result[order.pk] = Paid(got, back, min(doubtful, max(ZERO, got - back)))
    return result


def for_order(order):
    return for_orders([order])[order.pk]


def locked_for_order(order):
    """Оплата под блокировками — для начала работ. Строка заказа уже заблокирована.

    Порядок финансовых сервисов: денежные счета и кассы (уровень 2) → счета покупателям
    (уровень 4). Любое проведение, отмена, удаление и перенос платежа этой организации
    берёт те же блокировки: оно либо завершилось и видно, либо ждёт конца начала работ.
    Кассы нужны из-за возвратов: со счётом покупателю они не связаны."""
    finance.lock_accounts(Account.objects.filter(organization_id=order.organization_id).values_list("pk", flat=True))
    finance.lock_invoices(order.invoice_links.values_list("invoice_id", flat=True))
    return for_order(order)
