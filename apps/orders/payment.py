"""Оплата заказа — только по проведённым платежам и явным распределениям возвратов.

Своего денежного учёта у заказа нет: каждая сумма считается заново.

    поступило          проведённые входящие «Оплата от покупателя» по счетам заказа — только
                       той же организации и того же клиента, что заказ и счёт;
    возвращено         строки распределения проведённых возвратов покупателю, исходная оплата
                       которых — одна из этих оплат (возврат → оплата → счёт → заказ,
                       apps/finance/refunds.py);
    осталось оплаты    поступило − возвращено (на странице — «получено за вычетом возвратов»: это деньги
                       клиента у нас, а не его долг; долг по счёту — apps/finance/debt.py).

Начать оплачиваемые работы можно, если осталось больше нуля, нет старых возвратов этой пары
«организация + клиент» с нераспределённой суммой и данные не повреждены. Старый возврат без
исходной оплаты ни к какому заказу не приписывается: он блокирует новое начало по всей паре до
разбора (правило владельца от 02.12.2026). Черновики возвратов деньгами не считаются. «Оплачено»
счёта (Invoice.paid_amount) здесь не используется.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from apps.core.constants import DOC_POSTED
from apps.finance import refunds as finance_refunds
from apps.finance import services as finance
from apps.finance.models import Account, Payment, RefundAllocation

from .models import OrderInvoice

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Paid:
    received: Decimal = ZERO
    refunded: Decimal = ZERO
    old_refunds: Decimal = ZERO         # нераспределённая сумма проведённых возвратов этой пары
    problems: tuple = field(default=())  # повреждённые данные: что не так

    @property
    def left(self):
        """Осталось оплаты. Отрицательное — не ноль и не «оплачено»: это повреждённые данные."""
        return self.received - self.refunded

    @property
    def ok(self):
        """Можно начинать оплачиваемые работы."""
        return self.left > 0 and not self.old_refunds and not self.problems

    @property
    def reason(self):
        """Почему нельзя: broken | old_refunds | refunded | none ("" — можно)."""
        if self.problems or self.left < 0:
            return "broken"
        if self.old_refunds:
            return "old_refunds"
        if self.ok:
            return ""
        return "refunded" if self.received > 0 else "none"

    @property
    def problem(self):
        """Причина для тех, кому открыты заказы. Исполнителю — только services.EXECUTOR_REFUSAL."""
        return {
            "broken": "данные оплаты повреждены — " + "; ".join(self.problems or ("возвращено больше, чем поступило",)),
            "old_refunds": "у клиента есть старый возврат без указанной исходной оплаты — требуется разбор",
            "refunded": "оплата по заказу возвращена клиенту",
            "none": "нет предоплаты — проведённого входящего платежа по счетам заказа",
        }.get(self.reason, "")


def for_orders(orders):
    """{id заказа: Paid} — постоянным числом запросов на весь список."""
    orders = {order.pk: order for order in orders}
    if not orders:
        return {}
    problems = defaultdict(list)
    links = OrderInvoice.objects.filter(order_id__in=list(orders)).values_list(
        "invoice_id", "order_id", "invoice__organization_id", "invoice__customer_id")
    owner = {}
    for invoice_id, order_id, organization, customer in links:
        order = orders[order_id]
        if (organization, customer) != (order.organization_id, order.customer_id):
            problems[order_id].append("у связанного счёта другие организация или клиент")
        owner[invoice_id] = order_id

    received, counted = defaultdict(lambda: ZERO), {}
    for pk, invoice_id, kind, purpose, organization, customer, amount in Payment.objects.filter(
            invoice_id__in=list(owner), status=DOC_POSTED).values_list(
            "pk", "invoice_id", "kind", "settlement_purpose", "organization_id", "counterparty_id", "amount"):
        order = orders[owner[invoice_id]]
        if kind != Payment.KIND_IN or purpose != Payment.PURPOSE_CUSTOMER_PAYMENT:
            problems[order.pk].append("по счёту заказа проведён платёж с неподходящим видом или назначением")
        elif (organization, customer) != (order.organization_id, order.customer_id):
            problems[order.pk].append("по счёту заказа проведена оплата другого клиента или организации — не учтена")
        else:
            received[order.pk] += amount
            counted[pk] = order.pk

    refunded = defaultdict(lambda: ZERO)
    for source_id, invoice_id, organization, customer, amount in RefundAllocation.objects.filter(
            source_id__in=list(counted), refund__status=DOC_POSTED).values_list(
            "source_id", "source_invoice_id", "refund__organization_id", "refund__counterparty_id", "amount"):
        order = orders[counted[source_id]]
        refunded[order.pk] += amount
        if (organization, customer) != (order.organization_id, order.customer_id):
            problems[order.pk].append("возврат по оплате заказа оформлен на других организацию или клиента")
        if invoice_id is not None and owner.get(invoice_id) != order.pk:
            problems[order.pk].append("у оплаты, по которой оформлен возврат, сменился счёт")

    pairs = {(order.organization_id, order.customer_id) for order in orders.values()}
    unknown = defaultdict(lambda: ZERO)
    scope = Payment.objects.filter(organization_id__in={org for org, _ in pairs},
                                   counterparty_id__in={party for _, party in pairs})
    for refund, allocated, _ in finance_refunds.unresolved(scope):
        if allocated < refund.amount:               # частичное распределение неопределённость не снимает
            unknown[refund.organization_id, refund.counterparty_id] += refund.amount - allocated

    result = {}
    for pk, order in orders.items():
        found = list(dict.fromkeys(problems[pk]))
        if received[pk] - refunded[pk] < 0:
            found.append("возвращено больше, чем поступило")
        result[pk] = Paid(received[pk], refunded[pk], unknown[order.organization_id, order.customer_id],
                          tuple(found))
    return result


def for_order(order):
    return for_orders([order])[order.pk]


def locked_for_order(order):
    """Оплата под блокировками — для начала работ. Строка заказа уже заблокирована.

    Порядок финансовых сервисов: платежи по счетам заказа (уровень 1) → денежные счета и кассы
    организации (2) → счета покупателям заказа (4). Проведение, отмена, удаление, перенос оплаты и
    проведение возврата по ней берут те же строки: они либо завершились и видны, либо ждут конца
    начала работ. Финансовые операции строки заказов не блокируют — взаимной блокировки нет.

    Разбор старого возврата неопределённость только уменьшает: новый старый возврат программа не
    создаёт, а распределённый полностью обратно не становится частичным."""
    invoice_ids = list(order.invoice_links.values_list("invoice_id", flat=True))
    finance.lock_payments(Payment.objects.filter(invoice_id__in=invoice_ids).values_list("pk", flat=True))
    finance.lock_accounts(Account.objects.filter(organization_id=order.organization_id).values_list("pk", flat=True))
    finance.lock_invoices(invoice_ids)
    return for_order(order)
