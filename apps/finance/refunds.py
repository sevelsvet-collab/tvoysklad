"""Возврат покупателю и его исходные оплаты (docs/customer-refund-allocation.md).

Деньги двигает платёж; строка распределения (RefundAllocation) только говорит, какую
входящую оплату вернули. Второго движения она не создаёт: кассы, «Оплачено» и
взаиморасчёты здесь не читаются и не пишутся.

Правила проверяются по состоянию базы ПОСЛЕ записи, в той же транзакции и под
блокировками (services.lock_payments): платёж и все исходные оплаты его возвратов —
прежние и новые — одним запросом по возрастанию id. Поэтому сумма проведённых
возвратов по оплате до конца транзакции не меняется, а недопустимый итог откатывает
операцию целиком. Вызывают их Payment.save()/delete() и PaymentQuerySet — обойти
правила из формы, админки, списка или массовой операцией нельзя.

Ничего не подбирается автоматически: строки задаёт пользователь.
"""
import hashlib
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.core import actor as actors
from apps.core.constants import DOC_POSTED

from . import services
from .models import LegacyRefund, Payment, RefundAllocation, RefundAllocationEvent
from .settlements import money

ZERO = Decimal("0.00")
CENTS = Decimal("0.01")
ROWS_MAX = 100
ROWS = "refund"             # ключ ошибки распределения: раздел «Исходные оплаты» карточки
FIELDS = ("number", "date", *services.LINK_FIELDS)


class RefundError(services.PaymentError):
    """Операция оставила бы распределение возвратов недействительным. errors — {поле: текст}."""


# ---------- что чем является

def is_refund(values):
    return (values["kind"] == Payment.KIND_OUT
            and values["settlement_purpose"] == Payment.PURPOSE_CUSTOMER_REFUND)


def is_source(values):
    """Подходящая исходная оплата — кроме проведения, которое проверяется отдельно."""
    return (values["kind"] == Payment.KIND_IN
            and values["settlement_purpose"] == Payment.PURPOSE_CUSTOMER_PAYMENT)


def label(values):
    """«Исходящий платёж № 00005 от 01.12.2026» — так же, как Payment.__str__."""
    return f"{dict(Payment.KIND_CHOICES)[values['kind']]} № {values['number']} от {values['date']:%d.%m.%Y}"


# ---------- задание на распределение

@dataclass(frozen=True)
class Plan:
    """Что записать: строки (id оплаты, сумма) и какое распределение видел пользователь.

    expected=None — не сверять (вызов из программы)."""

    rows: tuple
    expected: object = None
    actor: object = None

    @classmethod
    def of(cls, rows, expected=None, actor=None):
        cleaned = []
        for source, amount in rows:
            amount = Decimal(amount)
            if amount != amount.quantize(CENTS):
                raise RefundError({ROWS: "Сумма возврата по оплате — не точнее копейки"})
            cleaned.append((getattr(source, "pk", source), amount.quantize(CENTS)))
        return cls(tuple(cleaned), expected, actor)

    @property
    def source_ids(self):
        return {pk for pk, _ in self.rows}


def current_rows(refund_id):
    return dict(RefundAllocation.objects.filter(refund_id=refund_id).values_list("source_id", "amount"))


def rows_token(rows):
    """Отпечаток распределения: страница возвращает его, чтобы не затереть чужое изменение."""
    text = ";".join(f"{pk}:{amount:.2f}" for pk, amount in sorted(rows.items()))
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def source_ids(payment_ids):
    """Исходные оплаты, на которые ссылаются возвраты из payment_ids."""
    return set(RefundAllocation.objects.filter(refund_id__in=list(payment_ids)).values_list("source_id", flat=True))


def invoice_ids(payment_ids):
    """Счета исходных оплат: блокируются на своём уровне, чтобы удаление счёта дождалось записи."""
    return set(Payment._base_manager.filter(pk__in=list(payment_ids), invoice__isnull=False)
               .values_list("invoice_id", flat=True))


def posted_totals(payment_ids, exclude_refund=None):
    """{id оплаты: сумма строк проведённых возвратов}."""
    rows = RefundAllocation.objects.filter(source_id__in=list(payment_ids), refund__status=DOC_POSTED)
    if exclude_refund:
        rows = rows.exclude(refund_id=exclude_refund)
    totals = rows.order_by().values_list("source_id").annotate(total=Sum("amount"))
    return defaultdict(lambda: ZERO, {pk: total.quantize(CENTS) for pk, total in totals})


# ---------- история

def _rows_text(rows, payments):
    return [{"source": pk, "label": label(payments[pk]) if pk in payments else f"платёж id {pk}", "amount": f"{amount:.2f}"}
            for pk, amount in sorted(rows.items())]


def _payments(ids):
    return {row["pk"]: row for row in Payment._base_manager.filter(pk__in=list(ids)).values("pk", *FIELDS)}


def record(action, values, before=None, after=None, text="", actor=None):
    """Запись истории. На платёж — номером и подписью: удаление платежа её не уничтожает."""
    user = actor or actors.current_user()
    before, after = before or {}, after or {}
    payments = _payments(set(before) | set(after))
    RefundAllocationEvent.objects.create(
        refund_ref=values["pk"], refund_label=label(values), refund_amount=values["amount"],
        refund_posted=values["status"] == DOC_POSTED, organization_ref=values["organization_id"],
        counterparty_ref=values["counterparty_id"], action=action,
        before=_rows_text(before, payments), after=_rows_text(after, payments), text=text,
        actor=user, actor_name=user.display_name if user is not None else "",
    )


# ---------- запись строк (под блокировками; проверка — settle)

def _write_rows(values, plan):
    """Заменить строки возврата строками плана. Возвращает, изменилось ли что-нибудь."""
    before, after = current_rows(values["pk"]), dict(plan.rows)
    if len(after) != len(plan.rows):
        raise RefundError({ROWS: "Одна и та же оплата указана дважды — объедините строки"})
    if before == after:
        return False
    if plan.expected is not None and plan.expected != rows_token(before):
        raise RefundError({ROWS: "Распределение изменили, пока страница была открыта. Ваши строки не сохранены: "
                                 "обновите страницу и внесите их заново"})
    if len(after) > ROWS_MAX:
        raise RefundError({ROWS: f"В распределении не более {ROWS_MAX} оплат"})
    if any(amount <= 0 for amount in after.values()):
        raise RefundError({ROWS: "Сумма возврата по оплате должна быть больше нуля"})
    sources = _payments(after)
    if set(sources) != set(after):
        raise RefundError({ROWS: "Исходная оплата не найдена — возможно, её удалили"})
    for pk in after:
        if not is_source(sources[pk]):
            raise RefundError({ROWS: _unsuitable(sources[pk])})
    taken = posted_totals(after, exclude_refund=values["pk"])
    for pk, amount in after.items():
        available = sources[pk]["amount"] - taken[pk]
        if amount > available:
            raise RefundError({ROWS: f"{label(sources[pk])}: доступно к возврату {money(max(ZERO, available))}, "
                                     f"указано {money(amount)}"})
    existing = {row.source_id: row for row in RefundAllocation.objects.filter(refund_id=values["pk"])}
    for pk, row in existing.items():
        if pk not in after:
            row.delete()
    for pk, amount in after.items():
        if pk not in existing:
            RefundAllocation.objects.create(refund_id=values["pk"], source_id=pk, amount=amount,
                                            source_invoice_id=sources[pk]["invoice_id"])
        elif existing[pk].amount != amount:
            existing[pk].amount = amount
            existing[pk].save(update_fields=["amount"])
    record(RefundAllocationEvent.CHANGED, values, before, after, actor=plan.actor)
    return True


def allocate(refund_id, rows, expected=None, actor=None):
    """Распределение уже записанного возврата — только строки и история: сам платёж не
    сохраняется и заново не проводится, кассы, счета и взаиморасчёты не затрагиваются.
    Возвращает, изменилось ли что-нибудь."""
    plan = Plan.of(rows, expected, actor)
    with transaction.atomic():
        services.lock_payments([refund_id], plan.source_ids)
        services.lock_invoices(invoice_ids(plan.source_ids))
        stored = _payments([refund_id])
        if refund_id not in stored:
            raise RefundError({ROWS: "Платёж не найден — возможно, его удалили"})
        changed = _write_rows(stored[refund_id], plan)
        if changed:
            settle(stored)
    return changed


# ---------- проверка итога операции

def settle(before, plan=None, unposting=False):
    """Проверить платежи после записи: before — {id: прежняя строка или None}. Вызывать под
    блокировками в той же транзакции. unposting — записано только снятие с проведения:
    возвраты при этом не проверяются (снять возврат можно всегда), исходные оплаты — да."""
    after = _payments(before)
    if plan is not None:
        for values in after.values():               # план бывает только у одного платежа
            _write_rows(values, plan)
    rows = list(RefundAllocation.objects.filter(Q(refund_id__in=list(after)) | Q(source_id__in=list(after)))
                .order_by("pk"))
    by_refund, by_source = defaultdict(list), defaultdict(list)
    for row in rows:
        by_refund[row.refund_id].append(row)
        by_source[row.source_id].append(row)
    others = _payments({row.source_id for row in rows} | {row.refund_id for row in rows})
    totals = posted_totals({row.source_id for row in rows})
    legacy = {item.payment_id: item for item in LegacyRefund.objects.filter(payment_id__in=list(after))}
    for pk in sorted(after):
        values, old = after[pk], before[pk]
        item = legacy.get(pk)
        if item is not None:
            _check_legacy(item, values, sum((row.amount for row in by_refund[pk]), ZERO))
        if not (unposting or _unposted(old, values)):
            _check_refund(values, by_refund[pk], others, totals, item)
        if by_source[pk]:
            _check_source(values, by_source[pk], others, totals, was_posted=old is None or old["status"] == DOC_POSTED)
        if old is not None and old["status"] != values["status"] and (by_refund[pk] or item is not None):
            state = {row.source_id: row.amount for row in by_refund[pk]}
            record(RefundAllocationEvent.POSTED if values["status"] == DOC_POSTED else RefundAllocationEvent.UNPOSTED,
                   values, state, state)


def _unposted(old, values):
    """Изменилось только одно: платёж снят с проведения (например, пакетом bulk_update)."""
    return (old is not None and old["status"] == DOC_POSTED and values["status"] != DOC_POSTED
            and all(old[name] == values[name] for name in services.LINK_FIELDS if name != "status"))


def _check_legacy(item, values, allocated):
    """Отметка старого возврата действует, пока он остался тем же и распределён не полностью."""
    if not item.active:
        return
    if not item.matches(values):
        _close_legacy(item, LegacyRefund.CHANGED, values,
                      "Изменены сумма, клиент, организация, касса, дата или назначение: дальше — правила нового возврата")
    elif allocated == values["amount"]:
        _close_legacy(item, LegacyRefund.ALLOCATED, values, "Старый возврат распределён полностью")


def _close_legacy(item, reason, values, text):
    item.close(reason)
    record(RefundAllocationEvent.LEGACY_CLOSED, values, text=text)


def _unsuitable(source):
    return f"{label(source)} не подходит: нужен входящий платёж с назначением «Оплата от покупателя»"


def _check_refund(values, rows, others, totals, legacy):
    if not is_refund(values):
        if rows:
            raise RefundError({ROWS: "Распределение по исходным оплатам бывает только у исходящего платежа с назначением "
                                     "«Возврат покупателю». Уберите строки или верните назначение"})
        return
    posted = values["status"] == DOC_POSTED
    allocated = sum((row.amount for row in rows), ZERO)
    for row in rows:
        source = others[row.source_id]
        name = label(source)
        if not is_source(source):
            raise RefundError({ROWS: _unsuitable(source)})
        if source["status"] != DOC_POSTED:
            raise RefundError({ROWS: f"{name} не проведён: вернуть можно только полученные деньги"})
        if source["organization_id"] != values["organization_id"]:
            raise RefundError({ROWS: f"{name} — другой нашей организации"})
        if source["counterparty_id"] != values["counterparty_id"]:
            raise RefundError({ROWS: f"{name} — от другого клиента"})
        if row.amount <= 0:
            raise RefundError({ROWS: "Сумма возврата по оплате должна быть больше нуля"})
    if allocated > values["amount"]:
        raise RefundError({ROWS: f"Распределено {money(allocated)} — больше суммы возврата {money(values['amount'])}"})
    if not posted:
        return
    for row in rows:
        source = others[row.source_id]
        if totals[row.source_id] > source["amount"]:
            available = source["amount"] - (totals[row.source_id] - row.amount)
            raise RefundError({ROWS: f"{label(source)}: доступно к возврату {money(max(ZERO, available))}, "
                                     f"указано {money(row.amount)}"})
    if allocated == values["amount"] or (legacy is not None and legacy.active):
        return
    if legacy is not None and legacy.closed_reason == LegacyRefund.CHANGED and not rows:
        raise RefundError({ROWS: "Это старый возврат без исходной оплаты: сумму, клиента, организацию, кассу, дату и "
                                 "назначение можно изменить только вместе с полным распределением"})
    raise RefundError({ROWS: f"Возврат распределён не полностью: указано {money(allocated)} из "
                             f"{money(values['amount'])}. Выберите исходные оплаты на всю сумму"})


def _check_source(values, rows, others, totals, was_posted=True):
    """На оплату ссылаются возвраты (и черновики): изменение не должно сделать их недействительными.

    was_posted=False — оплата уже не проведена (так мог сделать прежний код): её можно исправлять
    и черновиком, провести — по всем правилам."""
    names = ", ".join(sorted({label(others[row.refund_id]) for row in rows})[:3])
    hint = f"По этой оплате оформлен возврат ({names}). Сначала уберите её из его распределения"
    if not is_source(values):
        raise RefundError({"settlement_purpose": f"{hint}: назначение и вид такой оплаты не меняются"})
    if values["status"] != DOC_POSTED and was_posted:
        raise RefundError({"__all__": f"{hint} — иначе возврат остался бы без полученных денег"})
    for row in rows:
        refund = others[row.refund_id]
        for name, field in (("organization_id", "organization"), ("counterparty_id", "counterparty")):
            if refund[name] != values[name]:
                raise RefundError({field: f"{hint}: клиент и организация оплаты и возврата должны совпадать"})
    if totals[values["pk"]] > values["amount"]:
        raise RefundError({"amount": f"По этой оплате уже возвращено {money(totals[values['pk']])} ({names}) — сумма не "
                                     "может быть меньше"})
    largest = max(row.amount for row in rows)
    if largest > values["amount"]:
        raise RefundError({"amount": f"{hint}: в нём указано {money(largest)}"})
    for row in rows:
        if row.source_invoice_id == values["invoice_id"]:
            continue
        if row.source_invoice_id is not None:
            raise RefundError({"invoice": f"{hint}: счёт такой оплаты не меняется — возврат перешёл бы на другую покупку"})
        row.source_invoice_id = values["invoice_id"]        # счёт указан впервые: покупка стала известна
        row.save(update_fields=["source_invoice"])
        record(RefundAllocationEvent.INVOICE_SET, others[row.refund_id], current_rows(row.refund_id),
               current_rows(row.refund_id), text=f"У исходной оплаты впервые указан счёт: {label(values)}")


def before_delete(payment_ids):
    """Перед удалением (под блокировками): что было распределено, остаётся в истории. Удалить
    исходную оплату не даст внешний ключ (ProtectedError)."""
    stored = _payments(payment_ids)
    rows = defaultdict(dict)
    for refund_id, source_id, amount in RefundAllocation.objects.filter(refund_id__in=list(stored)).values_list(
            "refund_id", "source_id", "amount"):
        rows[refund_id][source_id] = amount
    old = set(LegacyRefund.objects.filter(payment_id__in=list(stored)).values_list("payment_id", flat=True))
    for pk in sorted(set(rows) | old):
        record(RefundAllocationEvent.DELETED, stored[pk], rows[pk],
               text="Старый возврат без полного распределения" if pk in old else "")


def preview_errors(payment):
    """Ошибки для формы без записи и блокировок (административная панель): окончательно решает settle."""
    values = {name: getattr(payment, name) for name in FIELDS} | {"pk": payment.pk}
    rows = list(RefundAllocation.objects.filter(refund_id=payment.pk)) if payment.pk else []
    sources = list(RefundAllocation.objects.filter(source_id=payment.pk)) if payment.pk else []
    ids = {row.source_id for row in rows} | {row.source_id for row in sources} | {row.refund_id for row in sources}
    others, totals = _payments(ids), posted_totals({row.source_id for row in rows + sources})
    stored = Payment._base_manager.filter(pk=payment.pk).values_list("status", flat=True).first() if payment.pk else None
    if values["status"] == DOC_POSTED and rows:
        if stored != DOC_POSTED:            # ещё не проведён — своих строк в сумме нет
            for row in rows:
                totals[row.source_id] += row.amount
    legacy = LegacyRefund.objects.filter(payment_id=payment.pk).first() if payment.pk else None
    if legacy is not None and legacy.active and not legacy.matches(values):
        legacy.closed_at, legacy.closed_reason = timezone.now(), LegacyRefund.CHANGED      # только для проверки
    try:
        _check_refund(values, rows, others, totals, legacy)
        if sources:
            # счёт, указанный впервые, запишет settle: здесь строки без счёта с ним не сверяются
            fixed = [row for row in sources if row.source_invoice_id is not None]
            checked = values if fixed else {**values, "invoice_id": None}
            _check_source(checked, fixed or sources, others, totals, was_posted=stored == DOC_POSTED)
    except RefundError as exc:
        return {name if name != ROWS else "__all__": text for name, text in exc.errors.items()}
    return {}


# ---------- что показать

@dataclass(frozen=True)
class Status:
    """Распределение возврата для карточки и списка."""

    amount: Decimal
    allocated: Decimal
    posted: bool
    legacy: bool

    @property
    def rest(self):
        return self.amount - self.allocated

    @property
    def full(self):
        return self.rest == 0 and self.amount > 0

    @property
    def text(self):
        if self.legacy:
            return ("Старый возврат: исходная оплата указана частично" if self.allocated
                    else "Старый возврат: исходная оплата не указана")
        if self.full:
            return "Распределён полностью"
        if not self.posted:
            return "Черновик: распределён не полностью"
        return "Распределение неверно — проверьте исходные оплаты"


def status_of(payment):
    """Status или None — платёж не «Возврат покупателю»."""
    if not is_refund(services.link_values(payment)):
        return None
    allocated = RefundAllocation.objects.filter(refund_id=payment.pk).aggregate(total=Sum("amount"))["total"] or ZERO
    legacy = LegacyRefund.objects.filter(payment_id=payment.pk, closed_at__isnull=True).exists()
    return Status(payment.amount, allocated, payment.status == DOC_POSTED, legacy)


def unresolved(queryset=None):
    """Проведённые возвраты, исходная оплата которых указана не полностью: [(платёж, распределено, старый?)]."""
    rows = Payment.objects.all() if queryset is None else queryset
    rows = (rows.filter(kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_CUSTOMER_REFUND, status=DOC_POSTED)
            .annotate(allocated=Sum("refund_rows__amount")).select_related("counterparty", "organization").order_by("pk"))
    old = set(LegacyRefund.objects.filter(closed_at__isnull=True).values_list("payment_id", flat=True))
    rows = [(payment, (payment.allocated or ZERO).quantize(CENTS), payment.pk in old) for payment in rows]
    return [row for row in rows if row[1] != row[0].amount]


def candidates(organization_id, counterparty_id, refund_id=None, show_invoice=False):
    """Проведённые оплаты этого клиента этой организации, по которым есть что вернуть (и уже
    выбранные в этом возврате). Счёт — номером, только если show_invoice; иначе лишь «есть счёт»."""
    chosen = set(current_rows(refund_id)) if refund_id else set()
    payments = list(Payment.objects.filter(
        kind=Payment.KIND_IN, settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT, status=DOC_POSTED,
        organization_id=organization_id, counterparty_id=counterparty_id,
    ).select_related("invoice").order_by("-date", "-time", "-pk"))
    taken = posted_totals([payment.pk for payment in payments], exclude_refund=refund_id)
    result = []
    for payment in payments:
        available = payment.amount - taken[payment.pk]
        if available <= 0 and payment.pk not in chosen:
            continue
        invoice = ""
        if payment.invoice_id:
            invoice = str(payment.invoice) if show_invoice else "есть счёт"
        result.append({
            "id": payment.pk, "number": payment.number, "date": f"{payment.date:%d.%m.%Y}",
            "amount": f"{payment.amount:.2f}", "refunded": f"{taken[payment.pk]:.2f}", "available": f"{available:.2f}",
            "invoice": invoice,
            "text": (f"№ {payment.number} от {payment.date:%d.%m.%Y} — {money(payment.amount)}, возвращено "
                     f"{money(taken[payment.pk])}, доступно {money(available)}" + (f" · {invoice}" if invoice else "")),
        })
    return result


# ---------- расчёт для последующей CRM

@dataclass(frozen=True)
class Money:
    """Что известно о деньгах оплаты или счёта. uncertain — есть проведённые возвраты этого клиента
    этой организации, исходная оплата которых указана не полностью: часть «осталось» могла быть
    возвращена. Что при этом запрещать, здесь не решается."""

    received: Decimal = ZERO
    refunded: Decimal = ZERO
    unresolved: Decimal = ZERO          # сумма возвратов без исходной оплаты
    unclassified_out: Decimal = ZERO    # исходящие «Не распределено»: не возвраты, но назначение могли не указать

    @property
    def left(self):
        return self.received - self.refunded

    @property
    def uncertain(self):
        return self.unresolved > 0


def _pair_unknown(pairs):
    """{(организация, контрагент): (неуказанная часть возвратов, исходящие «не распределено»)}."""
    scope = dict(organization_id__in={org for org, _ in pairs}, counterparty_id__in={party for _, party in pairs})
    unknown = defaultdict(lambda: [ZERO, ZERO])
    for payment, allocated, _ in unresolved(Payment.objects.filter(**scope)):
        unknown[payment.organization_id, payment.counterparty_id][0] += max(ZERO, payment.amount - allocated)
    rows = Payment.objects.filter(kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_UNALLOCATED,
                                  status=DOC_POSTED, **scope)
    for org, party, total in rows.order_by().values_list("organization_id", "counterparty_id").annotate(
            total=Sum("amount")):
        unknown[org, party][1] += total
    return unknown


def payment_money(payments):
    """{id входящей оплаты: Money}. Не проведённая или не «Оплата от покупателя» — поступило 0."""
    payments = list(payments)
    if not payments:
        return {}
    taken = posted_totals([payment.pk for payment in payments])
    unknown = _pair_unknown({(payment.organization_id, payment.counterparty_id) for payment in payments})
    result = {}
    for payment in payments:
        good = payment.status == DOC_POSTED and is_source(services.link_values(payment))
        rest, other = unknown[payment.organization_id, payment.counterparty_id]
        result[payment.pk] = Money(payment.amount if good else ZERO, taken[payment.pk], rest, other)
    return result


def invoice_money(invoices):
    """{id счёта: Money} — по проведённым оплатам с теми же организацией и клиентом, что у счёта.
    «Оплачено» счёта (Invoice.paid_amount) не меняется и здесь не используется."""
    invoices = list(invoices)
    if not invoices:
        return {}
    by_pk = {invoice.pk: invoice for invoice in invoices}
    owner = {}
    received = defaultdict(lambda: ZERO)
    for pk, invoice_id, org, party, amount in Payment.objects.filter(
            invoice_id__in=list(by_pk), kind=Payment.KIND_IN, status=DOC_POSTED,
            settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT).values_list(
            "pk", "invoice_id", "organization_id", "counterparty_id", "amount"):
        invoice = by_pk[invoice_id]
        if (org, party) == (invoice.organization_id, invoice.customer_id):
            owner[pk] = invoice_id
            received[invoice_id] += amount
    refunded = defaultdict(lambda: ZERO)
    for pk, total in posted_totals(owner).items():
        refunded[owner[pk]] += total
    unknown = _pair_unknown({(invoice.organization_id, invoice.customer_id) for invoice in invoices})
    return {pk: Money(received[pk], refunded[pk], *unknown[invoice.organization_id, invoice.customer_id])
            for pk, invoice in by_pk.items()}


# ---------- диагностика (только чтение)

def problems():
    """Недействительные распределения: [(платёж, текст)]. Старые возвраты без распределения сюда не
    входят (unresolved). Ничего не меняет."""
    rows = list(RefundAllocation.objects.select_related("refund", "source").order_by("refund_id", "pk"))
    legacy = {item.payment_id: item for item in LegacyRefund.objects.filter(closed_at__isnull=True)}
    found, allocated = [], defaultdict(lambda: ZERO)
    for row in rows:
        refund, source = row.refund, row.source
        allocated[refund.pk] += row.amount

        def bad(text, payment=refund):
            found.append((payment, text))

        if not is_refund(services.link_values(refund)):
            bad("распределение у платежа, который не «Возврат покупателю»")
        if not is_source(services.link_values(source)):
            bad(f"исходная оплата «{source}» — не «Оплата от покупателя»")
        if source.status != DOC_POSTED:
            bad(f"исходная оплата «{source}» не проведена")
        if source.organization_id != refund.organization_id:
            bad(f"исходная оплата «{source}» — другой организации")
        if source.counterparty_id != refund.counterparty_id:
            bad(f"исходная оплата «{source}» — другого контрагента")
        if row.source_invoice_id != source.invoice_id:
            bad(f"у исходной оплаты «{source}» сменился счёт-основание")
        if row.amount <= 0:
            bad(f"недопустимая сумма распределения {row.amount:f}")
    totals = posted_totals({row.source_id for row in rows})
    sources = {row.source_id: row.source for row in rows}
    for pk in sorted(totals):
        if totals[pk] > sources[pk].amount:
            found.append((sources[pk], f"возвращено {totals[pk]:f} — больше суммы оплаты {sources[pk].amount:f}"))
    refunds = {row.refund_id: row.refund for row in rows}
    for pk, total in sorted(allocated.items()):
        refund = refunds[pk]
        if total > refund.amount:
            found.append((refund, f"распределено {total:f} — больше суммы возврата {refund.amount:f}"))
    for payment, total, old in unresolved():
        item = legacy.get(payment.pk)
        if total > payment.amount or (old and item.matches(services.link_values(payment) | {"date": payment.date})):
            continue                        # первое уже показано, второе — не ошибка, а старый возврат
        found.append((payment, f"проведён, распределено {total:f} из {payment.amount:f}"
                      + (" (изменён после отметки «старый возврат»)" if old else "")))
    return found
