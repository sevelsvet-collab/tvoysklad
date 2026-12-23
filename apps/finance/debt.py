"""Сколько покупатель должен по счёту и можно ли это назвать точно — один расчёт для всей программы.

Им пользуются карточка и список счетов, печатный счёт и QR-код, письмо со счётом, кнопки «Входящий платёж» и
«Приходный ордер», просроченные счета, карточка заказа и диагностика. Второй формулы быть не должно — ни в
шаблонах, ни в JavaScript. Поступления и возвраты денег считает refunds.invoice_money, сумму счёта — сам документ
(округлённые суммы строк). Счета, платежи и возвраты расчёт не меняет: только чтение.

Правило владельца от 23.12.2026: возврат денег сам по себе новой задолженности не создаёт.

    получено       поступило по счёту − возвращено по этим оплатам
    обязательство  сумма счёта; если по отгрузкам счёта вернули товар — не больше стоимости того, что осталось у
                   покупателя (отгружено − возвращено)

    получено ≥ обязательства                         долга нет
    получено меньше, денег не возвращали             долг = обязательство − получено
    получено меньше, а деньги возвращали             «Требуется сверка»: за что вернули и ждать ли новую
                                                     оплату, в программе не записано

Используются только связи, которые есть в базе: оплата → счёт, возврат денег → оплата, возврат товара → отгрузка →
счёт, счёт → заказ. По совпадению сумм, дат и контрагентов ничего не подбирается. Что могло изменить долг, но со
счётом не связано (старый возврат без исходной оплаты, возврат товара без отгрузки, корректировка в пользу
покупателя), — тоже «Требуется сверка»: сумму не угадываем.

Давность операции сама по себе не довод. Не связанная со счётом операция исключается, только если программа и не
позволила бы её с ним связать: возврат товара — если он стоит в хронологии раньше всех отгрузок счёта. Корректировка
использована или нет, по базе узнать нельзя: ни связи, ни истории у неё нет, а нулевой баланс бывает и тогда, когда
прежний долг ещё заплатят отдельно. Поэтому она держит в сверке и новые счета, пока её не свяжут с обязательством
явно (ACC-10, ACC-12 в docs/master-roadmap.md).

Публичная страница счёта (feature/document-sharing: apps/sharing/page.py, _paid; purpose.py) держит свою копию
прежнего правила. При объединении веток она должна перейти на invoice_debt (docs/accounting-fixes-a.md).
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.apps import apps
from django.db.models import Exists, OuterRef, Q

from apps.core.constants import DOC_POSTED, line_total
from apps.inventory.return_limits import chronology_key

from . import refunds
from .models import Payment, SettlementCorrection

ZERO = Decimal("0.00")
CHRONOLOGY = ("date", "time", "created_at")

NOT_PAID, PARTIAL, PAID, OVERPAID = "not_paid", "partial", "paid", "overpaid"
CLOSED = "closed"           # получено меньше суммы счёта, но платить больше не за что: товар вернули, заказ отменили
FREE = "free"               # сумма счёта — ноль: платить нечего
UNKNOWN = "unknown"         # сумму нельзя назвать точно

TITLES = {
    NOT_PAID: "Не оплачен",
    PARTIAL: "Оплачен частично",
    PAID: "Оплачен",
    OVERPAID: "Оплачен, есть переплата",
    CLOSED: "Задолженности нет",
    FREE: "Сумма счёта — ноль",
    UNKNOWN: "Требуется сверка",
}

# Причины неизвестной задолженности. Тексты видит сотрудник и отчёт диагностики: названий, номеров и сумм в них нет.
NO_TOTAL = "сумма счёта не больше нуля"
FOREIGN = "по счёту проведён чужой платёж"
OLD_REFUND = "возврат покупателю без полной исходной оплаты"
NO_PURPOSE = "исходящий платёж покупателю без назначения"
OVER_REFUND = "возвращено больше, чем получено"
REFUND = "деньги возвращены, основание возврата не видно"
PART_SHIPPED = "часть товара возвращена, счёт отгружен не полностью"
LOOSE_RETURN = "возврат товара без указанной отгрузки"
CORRECTION = "корректировка в пользу покупателя, не связанная со счётом"
CANCELLED = "заказ отменён, расчёты по счёту не закрыты"

# То же — подробнее, для сотрудника: что проверить
HINTS = {
    NO_TOTAL: "сумма счёта — ноль или меньше, а по нему есть деньги",
    FOREIGN: "по счёту проведён платёж другого вида, другой организации или другого контрагента",
    OLD_REFUND: "у покупателя есть возврат денег, для которого указана не вся исходная оплата",
    NO_PURPOSE: "покупателю проведён исходящий платёж без назначения — возможно, это возврат",
    OVER_REFUND: "по оплатам счёта возвращено больше, чем получено",
    REFUND: "покупателю вернули деньги, а по документам не видно, за что и нужно ли ждать новую оплату",
    PART_SHIPPED: "часть товара вернули, а счёт отгружен не полностью — неизвестно, будет ли замена",
    LOOSE_RETURN: "у покупателя есть возврат товара без указанной отгрузки — возможно, по этому счёту",
    CORRECTION: "у покупателя есть корректировка взаиморасчётов в его пользу — она могла закрыть этот счёт",
    CANCELLED: "заказ отменён, а по счёту остались деньги или товар у покупателя",
}


@dataclass(frozen=True)
class Debt:
    """Состояние расчётов по счёту. Три разные величины не смешиваются: received — поступило, refunded —
    возвращено, left — к оплате сейчас. При UNKNOWN paid и left — ноль: сомнительную сумму не показываем."""

    state: str
    total: Decimal = ZERO           # сумма счёта
    paid: Decimal = ZERO            # получено: поступило за вычетом возвратов
    reasons: tuple = ()
    received: Decimal = ZERO
    refunded: Decimal = ZERO
    returned: Decimal = ZERO        # стоимость товара, возвращённого по отгрузкам счёта
    due: Decimal = ZERO             # обязательство покупателя с учётом возврата товара

    @property
    def owed(self):
        """Есть подтверждённая задолженность."""
        return self.state in (NOT_PAID, PARTIAL)

    @property
    def left(self):
        """К оплате. Неизвестно — ноль: подставить сумму наугад нельзя."""
        return self.due - self.paid if self.owed else ZERO

    @property
    def over(self):
        return self.paid - self.due if self.state == OVERPAID else ZERO

    @property
    def percent(self):
        """Доля полученного, %: полоска в списке счетов."""
        if self.owed:
            return int(self.paid / self.due * 100)
        return 100 if self.paid and not self.unknown else 0

    @property
    def credited(self):
        """На сколько возврат товара уменьшил обязательство: сумма счёта − credited − оплачено = осталось."""
        return self.total - self.due if self.returned and self.explained else ZERO

    @property
    def explained(self):
        """В печатном счёте есть что показать, кроме первоначальной суммы. При сверке — нечего: догадок не печатаем."""
        return self.state not in (UNKNOWN, FREE) and (self.paid > 0 or self.due < self.total)

    @property
    def unknown(self):
        return self.state == UNKNOWN

    @property
    def title(self):
        return TITLES[self.state]

    @property
    def hints(self):
        return [HINTS[reason] for reason in self.reasons]


@dataclass(frozen=True)
class Facts:
    """Что ещё записано о счёте, кроме денег."""

    foreign: bool = False           # проведён платёж, который не является оплатой этого счёта
    shipped: Decimal = ZERO
    returned: Decimal = ZERO
    loose_return: bool = False      # есть возврат товара без отгрузки, который мог быть по этому счёту
    correction: bool = False
    cancelled: bool = False         # заказ, к которому привязан счёт, отменён


def foreign(payment, organization_id, customer_id):
    """Проведённый платёж счёта, который не является оплатой его покупателя его организации. payment — словарь."""
    return (payment["status"] == DOC_POSTED
            and (payment["kind"], payment["settlement_purpose"], payment["organization_id"], payment["counterparty_id"])
            != (Payment.KIND_IN, Payment.PURPOSE_CUSTOMER_PAYMENT, organization_id, customer_id))


def assess(total, money, facts=Facts()):
    """Debt по сумме счёта, деньгам (refunds.Money) и остальным фактам. Запросов не делает."""
    amounts = dict(total=total, received=money.received, refunded=money.refunded, returned=facts.returned)
    if total == 0 and not money.received and not facts.foreign:
        return Debt(FREE, **amounts)

    broken = []
    if total <= 0:
        broken.append(NO_TOTAL)
    if facts.foreign:
        broken.append(FOREIGN)
    if money.received > 0:                  # вернуть можно только полученное: без оплат счёт чужой возврат не задевает
        if money.uncertain:
            broken.append(OLD_REFUND)
        if money.unclassified_out > 0:
            broken.append(NO_PURPOSE)
    if money.left < 0:
        broken.append(OVER_REFUND)
    if broken:
        return Debt(UNKNOWN, reasons=tuple(broken), **amounts)

    paid, due = money.left, total
    kept = max(ZERO, facts.shipped - facts.returned)        # товара осталось у покупателя
    if facts.returned and facts.shipped >= total:
        due = min(total, kept)
    if paid < due:
        if facts.cancelled and not kept and not paid:
            due = ZERO
        elif reasons := _doubts(money, facts, total):
            return Debt(UNKNOWN, reasons=reasons, **amounts)
    if paid > due:
        state = OVERPAID
    elif paid == due:
        state = PAID if due == total else CLOSED
    else:
        state = PARTIAL if paid else NOT_PAID
    return Debt(state, paid=paid, due=due, **amounts)


def _doubts(money, facts, total):
    """Почему недостающую сумму нельзя назвать задолженностью."""
    return tuple(reason for reason, found in (
        (CANCELLED, facts.cancelled),
        (REFUND, money.refunded > 0),
        (PART_SHIPPED, facts.returned > 0 and facts.shipped < total),
        (LOOSE_RETURN, facts.loose_return and facts.shipped > 0),       # вернуть можно только отгруженное
        (CORRECTION, facts.correction),
    ) if found)


def invoice_debt(invoices, totals=None):
    """{id счёта: Debt} постоянным числом запросов. totals — {id счёта: сумма}, если строки уже прочитаны: печатная
    форма считает остаток от той же суммы, которую печатает. Иначе сумма берётся у самого счёта (Invoice.total)."""
    invoices = list(invoices)
    if not invoices:
        return {}
    money, facts, totals = refunds.invoice_money(invoices), _facts(invoices), totals or {}
    return {invoice.pk: assess(totals[invoice.pk] if invoice.pk in totals else invoice.total, money[invoice.pk],
                               facts[invoice.pk]) for invoice in invoices}


def _facts(invoices):
    ids = [invoice.pk for invoice in invoices]
    payments = defaultdict(list)
    for payment in Payment.objects.filter(invoice_id__in=ids, status=DOC_POSTED).values(
            "invoice_id", "status", "kind", "settlement_purpose", "organization_id", "counterparty_id"):
        payments[payment["invoice_id"]].append(payment)
    parties = {"organization_id__in": {invoice.organization_id for invoice in invoices}}
    customers = {invoice.customer_id for invoice in invoices}

    returned = _amounts(apps.get_model("sales", "CustomerReturnLine"), "document__shipment__invoice_id", ids,
                        document__status=DOC_POSTED)
    loose = _loose_returns(invoices, customer_id__in=customers, **parties)
    corrections = set(SettlementCorrection.objects.filter(
        ~Q(side=SettlementCorrection.SIDE_PURCHASES), status=DOC_POSTED, amount__gt=0,
        direction=SettlementCorrection.DIR_WE_OWE, counterparty_id__in=customers, **parties).order_by().values_list(
        "organization_id", "counterparty_id").distinct())
    cancelled = set(apps.get_model("orders", "OrderInvoice").objects.filter(
        invoice_id__in=ids, order__status="cancelled").values_list("invoice_id", flat=True))
    shipped = _amounts(apps.get_model("sales", "ShipmentLine"), "shipment__invoice_id", ids, shipment__status=DOC_POSTED)

    result = {}
    for invoice in invoices:
        pair = invoice.organization_id, invoice.customer_id
        result[invoice.pk] = Facts(
            foreign=any(foreign(payment, *pair) for payment in payments[invoice.pk]),
            shipped=shipped[invoice.pk], returned=returned[invoice.pk], loose_return=invoice.pk in loose,
            correction=pair in corrections, cancelled=invoice.pk in cancelled)
    return result


def _loose_returns(invoices, **parties):
    """id счетов, товар которых мог вернуться возвратом без указанной отгрузки.

    Отгрузка-основание обязана стоять в хронологии раньше возврата — иначе программа её не примет (return_limits,
    правило 6). Возврат, который старше всех отгрузок счёта, вернуть его товар не мог. У возврата одних услуг этот
    порядок не проверяется, поэтому он остаётся доводом для любого отгруженного счёта."""
    CustomerReturn, CustomerReturnLine = (apps.get_model("sales", name) for name in ("CustomerReturn", "CustomerReturnLine"))
    Product, Shipment = apps.get_model("catalog", "Product"), apps.get_model("sales", "Shipment")
    goods = CustomerReturnLine.objects.filter(document=OuterRef("pk")).exclude(product__item_type=Product.TYPE_SERVICE)
    latest, undated = {}, set()
    for doc in CustomerReturn.objects.filter(status=DOC_POSTED, shipment__isnull=True, **parties).annotate(
            has_goods=Exists(goods)).order_by().only("organization_id", "customer_id", *CHRONOLOGY):
        pair, place = (doc.organization_id, doc.customer_id), chronology_key(doc)
        if not doc.has_goods:
            undated.add(pair)
        elif pair not in latest or place > latest[pair]:
            latest[pair] = place
    pairs = {invoice.pk: (invoice.organization_id, invoice.customer_id) for invoice in invoices}
    result = {pk for pk, pair in pairs.items() if pair in undated}
    ids = [pk for pk, pair in pairs.items() if pair in latest and pk not in result]
    if ids:
        for doc in Shipment.objects.filter(invoice_id__in=ids, status=DOC_POSTED).order_by().only("invoice_id", *CHRONOLOGY):
            if chronology_key(doc) < latest[pairs[doc.invoice_id]]:
                result.add(doc.invoice_id)
    return result


def _amounts(lines, owner, ids, **posted):
    """{id счёта: сумма строк проведённых документов} — каждая строка округлена, как в самом документе."""
    result = defaultdict(lambda: ZERO)
    for invoice_id, quantity, price, discount in lines.objects.filter(**{f"{owner}__in": ids}, **posted).order_by(
            ).values_list(owner, "quantity", "price", "discount"):
        result[invoice_id] += line_total(quantity, price, discount)
    return result
