"""Операции с заказами — единственный путь их изменения.

Каждая операция в одной транзакции блокирует строку заказа, перечитывает её, проверяет
право по текущим ролям и состояние, меняет заказ, пишет историю и уведомления — всё или
ничего. Правка содержания сверяет версию формы. Переходы состояний защищает проверка
текущего состояния: повторное нажатие второго события не создаёт.

Порядок блокировок: задача → заказ → денежные счета организации → счета покупателям.
Операции заказа строки задач не блокируют (только читают их состояние), поэтому взятие
задачи в работу, которое держит задачу и ждёт заказ, с ними не зацикливается.

Склад, деньги, взаиморасчёты и проведение документов здесь не затрагиваются.
"""
from dataclasses import dataclass, field

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.core.models import Organization, assign_document_number
from apps.finance.models import Payment
from apps.sales.forms import customers
from apps.sales.models import Invoice
from apps.tasks.access import Viewer
from apps.tasks.models import Notification, Task

from . import access, payment
from .models import Order, OrderEvent, OrderInvoice, OrderLine, OrderRefund

TITLE_MAX = 200
TEXT_MAX = 10000
REASON_MAX = 2000
COMMENT_MAX = 5000
CONDITION_MAX = 500
ACTION_MAX = 300
LINES_MAX = 100


class OrderError(Exception):
    """Отказ операции; message — текст для пользователя, field — поле формы."""

    def __init__(self, message, field=None):
        super().__init__(message)
        self.message = message
        self.field = field


class OrderNotFound(OrderError):
    """Заказа нет."""


class OrderForbidden(OrderError):
    """Действие пользователю не разрешено (403)."""


class OrderConflict(OrderError):
    """Заказ изменили после открытия формы."""


class OrderStateError(OrderError):
    """Действие не подходит к состоянию заказа."""


class OrderPaymentError(OrderStateError):
    """Работу нельзя начать: оплата не подтверждена."""


# ---------- оформление значений истории

def status_label(code):
    return dict(Order.STATUS_CHOICES).get(code, code)


def date_label(value):
    return value.strftime("%d.%m.%Y") if value else "не указано"


def user_label(user):
    return user.display_name if user is not None else "не назначен"


def line_label(line):
    price = "цена не согласована" if line.price is None else f"по {line.price:.2f}"
    return f"{line.product.name} × {line.quantity.normalize():f}, {price}"


def _text(value, limit, what, field=None, required=False):
    value = (value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()
    if required and not value:
        raise OrderError(f"Укажите {what}", field)
    if len(value) > limit:
        raise OrderError(f"Слишком длинный текст: {what} — не более {limit} знаков", field)
    return value


def _line(value, limit, what, field, required=False):
    return _text(" ".join((value or "").split()), limit, what, field, required)


# ---------- общие шаги

def _viewer(actor):
    viewer = Viewer(actor)
    if not access.can_open(viewer):
        raise OrderForbidden("Заказы покупателей открыты администратору и менеджеру")
    return viewer


def _locked(order_id):
    """Строка заказа под блокировкой. no_key: задачи и история ссылаются на заказ и не ждут."""
    order = Order.objects.select_for_update(no_key=True).filter(pk=order_id).first()
    if order is None:
        raise OrderNotFound("Заказ не найден")
    return order


def _require_manager(viewer, order, what):
    if not access.can_manage(viewer, order):
        raise OrderForbidden(f"{what} может ответственный за заказ или администратор")


def _event(order, actor, action, **values):
    return OrderEvent.objects.create(order=order, author=actor, action=action, **values)


def _notify(event, users):
    """Не более одного уведомления на событие; автор себе не пишет; отключённым не пишем.
    Видно только тем, кому заказы открыты сейчас (apps/tasks/services.visible_notifications)."""
    people = {user.pk: user for user in users if user is not None and user.is_active}
    people.pop(event.author_id, None)
    Notification.objects.bulk_create(
        [Notification(recipient_id=pk, order_event=event) for pk in sorted(people)], ignore_conflicts=True)


def _touch(order):
    order.version += 1
    order.updated_at = timezone.now()
    order.save()


def _require_responsible(user, field="responsible"):
    if not access.is_order_staff(user):
        raise OrderError("Ответственным может быть действующий администратор или менеджер", field)


def _check_parties(organization, customer):
    if organization is None or not Organization.objects.filter(pk=organization.pk, is_active=True).exists():
        raise OrderError("Выберите действующую организацию", "organization")
    if customer is None or not customers().filter(pk=customer.pk).exists():
        raise OrderError("Выберите действующего клиента-покупателя", "customer")


def _check_lines(lines):
    """Позиции: [(товар, количество, цена | None)]. Пустая цена — «не согласована», не ноль."""
    if len(lines) > LINES_MAX:
        raise OrderError(f"В заказе не более {LINES_MAX} позиций", "lines")
    for product, quantity, price in lines:
        if quantity is None or quantity <= 0:
            raise OrderError(f"«{product}»: количество должно быть больше нуля", "lines")
        if price is not None and price < 0:
            raise OrderError(f"«{product}»: цена не может быть отрицательной", "lines")


def _write_lines(order, lines):
    OrderLine.objects.filter(order=order).delete()
    OrderLine.objects.bulk_create([
        OrderLine(order=order, product=product, quantity=quantity, price=price, position=index)
        for index, (product, quantity, price) in enumerate(lines, 1)])


def _lines_text(order):
    return "\n".join(line_label(line) for line in order.lines.select_related("product")) or "нет позиций"


# ---------- создание и правка

@dataclass
class OrderData:
    organization: object
    customer: object
    title: str
    responsible: object
    description: str = ""
    desired_date: object = None
    next_action: str = ""
    next_action_date: object = None
    condition: str = ""
    condition_owner: object = None
    condition_due: object = None
    lines: list = field(default_factory=list)


def _clean(data):
    values = dict(
        title=_line(data.title, TITLE_MAX, "название заказа", "title", required=True),
        description=_text(data.description, TEXT_MAX, "описание", "description"),
        desired_date=data.desired_date,
        next_action=_line(data.next_action, ACTION_MAX, "следующее действие", "next_action"),
        next_action_date=data.next_action_date,
        condition=_line(data.condition, CONDITION_MAX, "дополнительное условие", "condition"),
        condition_owner=data.condition_owner, condition_due=data.condition_due,
    )
    if values["next_action_date"] and not values["next_action"]:
        raise OrderError("Укажите, что нужно сделать к этой дате", "next_action")
    if not values["condition"]:
        values["condition_owner"] = values["condition_due"] = None
    return values


def create_order(actor, data):
    """Новый заказ. Автор — всегда actor; ответственный — указанный (по умолчанию в форме — автор)."""
    viewer = _viewer(actor)
    values = _clean(data)
    _check_parties(data.organization, data.customer)
    _require_responsible(data.responsible)
    if values["condition"]:
        values["condition_owner"] = values["condition_owner"] or data.responsible
        _require_responsible(values["condition_owner"], "condition_owner")
    _check_lines(data.lines)
    with transaction.atomic():
        now = timezone.now()
        order = Order(organization=data.organization, customer=data.customer, author=viewer.user,
                      responsible=data.responsible, created_at=now, updated_at=now, **values)
        assign_document_number(order, Order.DOC_TYPE)
        order.save()
        _write_lines(order, data.lines)
        event = _event(order, actor, OrderEvent.CREATED, new_status=Order.NEW, new_user=data.responsible,
                       new_value=user_label(data.responsible))
        _notify(event, [data.responsible])
        if order.condition:
            _condition_event(order, actor, "", order.condition, None)
    return order


def _condition_event(order, actor, old, new, old_owner):
    event = _event(order, actor, OrderEvent.CONDITION, old_value=old, new_value=new, old_user=old_owner,
                   new_user=order.condition_owner,
                   text=f"Ответственный: {user_label(order.condition_owner)}; срок: {date_label(order.condition_due)}"
                   if new else "")
    if order.condition_owner_id != (old_owner.pk if old_owner else None):
        _notify(event, [order.condition_owner])


EDITED = (("title", "Название"), ("description", "Описание"), ("desired_date", "Желаемый срок"),
          ("next_action", "Следующее действие"), ("next_action_date", "Дата следующего действия"))


def update_order(actor, order_id, version, data):
    """Содержание заказа; ответственный и состояние меняются отдельными действиями.

    Возвращает (заказ, изменилось ли что-нибудь)."""
    viewer = _viewer(actor)
    values = _clean(data)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Менять заказ")
        if order.status in Order.FINAL:
            raise OrderStateError("Завершённый или отменённый заказ сначала возобновите")
        changes = [(name, label, getattr(order, name), values[name]) for name, label in EDITED
                   if getattr(order, name) != values[name]]
        parties = (data.organization.pk if data.organization else None, data.customer.pk if data.customer else None)
        parties_changed = parties != (order.organization_id, order.customer_id)
        owner = values["condition_owner"]
        if values["condition"] and owner is None:
            owner = order.condition_owner or order.responsible
        condition = (values["condition"], owner.pk if owner else None, values["condition_due"])
        condition_changed = condition != (order.condition, order.condition_owner_id, order.condition_due)
        old_lines = [(line.product_id, line.quantity, line.price) for line in order.lines.all()]
        lines_changed = old_lines != [(product.pk, quantity, price) for product, quantity, price in data.lines]
        if not (changes or parties_changed or condition_changed or lines_changed):
            return order, False
        if version != order.version:
            raise OrderConflict("Заказ изменили, пока страница была открыта. Ваши изменения не сохранены: "
                                "обновите страницу и внесите их заново")
        if parties_changed:
            _check_parties(data.organization, data.customer)
            if order.work_started or order.invoice_links.exists() or order.refund_links.exists():
                raise OrderError("Организацию и клиента нельзя менять: работы по заказу уже начинались или с ним "
                                 "связаны счета либо возвраты денег — они остались бы от другого клиента", "customer")
            old = f"{order.organization}, {order.customer}"
            order.organization, order.customer = data.organization, data.customer
            _event(order, actor, OrderEvent.PARTIES, old_value=old, new_value=f"{order.organization}, {order.customer}")
        if condition_changed and values["condition"]:
            _require_responsible(owner, "condition_owner")
        _check_lines(data.lines)
        for name, label, old, new in changes:
            setattr(order, name, new)
            text = date_label if name.endswith("date") else (lambda value: value or "—")
            _event(order, actor, OrderEvent.EDITED, field=label, old_value=text(old), new_value=text(new))
        if condition_changed:
            old_text, old_owner = order.condition, order.condition_owner
            order.condition, order.condition_owner, order.condition_due = values["condition"], owner, condition[2]
            if old_text != order.condition:         # другое условие выполненным не считается
                order.condition_done_at = order.condition_done_by = None
            _condition_event(order, actor, old_text, order.condition, old_owner)
        if lines_changed:
            before = _lines_text(order)
            _write_lines(order, data.lines)
            _event(order, actor, OrderEvent.LINES, old_value=before, new_value=_lines_text(order))
        _touch(order)
    return order, True


def set_responsible(actor, order_id, user, reason):
    """Смена ответственного — с причиной. Прежний и новый получают уведомление."""
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Сменить ответственного")
        if user is not None and user.pk == order.responsible_id:
            return order, False
        _require_responsible(user)
        reason = _text(reason, REASON_MAX, "причину смены ответственного", "reason", required=True)
        old = order.responsible
        event = _event(order, actor, OrderEvent.RESPONSIBLE, old_user=old, new_user=user,
                       old_value=user_label(old), new_value=user_label(user), text=reason)
        order.responsible = user
        _touch(order)
        _notify(event, [old, user])
    return order, True


# ---------- состояния

@dataclass(frozen=True)
class Transition:
    sources: tuple
    target: str
    title: str
    event: str = OrderEvent.STATUS
    text: str = ""          # что спросить


TRANSITIONS = {
    "agree": Transition((Order.NEW, Order.READY), Order.AGREEMENT, "На согласование"),
    "ready": Transition((Order.NEW, Order.AGREEMENT), Order.READY, "Готов к работе"),
    "start": Transition(Order.BEFORE_WORK, Order.IN_PROGRESS, "Начать работу", OrderEvent.STARTED),
    "complete": Transition((Order.IN_PROGRESS,), Order.DONE, "Завершить заказ", OrderEvent.COMPLETED),
    "cancel": Transition(Order.ACTIVE, Order.CANCELLED, "Отменить заказ", OrderEvent.CANCELLED, "причину отмены"),
    "reopen": Transition(Order.FINAL, Order.AGREEMENT, "Возобновить", OrderEvent.REOPENED,
                         "причину возобновления"),
}


def allowed_transitions(viewer, order):
    if not access.can_manage(viewer, order):
        return []
    return [name for name, rule in TRANSITIONS.items() if order.status in rule.sources]


def active_tasks(order, work=None):
    tasks = order.tasks.filter(status__in=Task.ACTIVE)
    return tasks if work is None else tasks.filter(is_work=work)


def _require_payment(order, viewer):
    paid = payment.locked_for_order(order)
    if not paid.ok:
        # исполнителю без права на заказы подробности денег клиента не раскрываются
        problem = paid.problem if access.can_open(viewer) else "оплата заказа не подтверждена"
        raise OrderPaymentError(f"Начать работу по заказу № {order.number} нельзя: {problem}. "
                                "Подготовку, согласование и назначение исполнителей можно продолжать")


def _enter_work(order, actor, task=None):
    old = order.status
    order.status = Order.IN_PROGRESS
    if order.work_started_at is None:
        order.work_started_at = timezone.now()
    _touch(order)
    event = _event(order, actor, OrderEvent.STARTED, old_status=old, new_status=Order.IN_PROGRESS, task=task,
                   text=f"Взята в работу задача № {task.number}" if task is not None else "")
    _notify(event, [order.responsible])


def transition(actor, order_id, name, text=""):
    """Возвращает (заказ, изменилось ли что-нибудь). Повтор выполненного — без изменений."""
    rule = TRANSITIONS.get(name)
    if rule is None:
        raise OrderError("Неизвестное действие")
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, f"Действие «{rule.title}» выполнить")
        if order.status not in rule.sources:
            if order.status == rule.target:
                return order, False
            raise OrderStateError(f"Действие «{rule.title}» недоступно: заказ сейчас в состоянии "
                                  f"«{status_label(order.status)}». Обновите страницу")
        value = _text(text, REASON_MAX, rule.text, "text", required=True) if rule.text else ""
        if name == "start":
            _require_payment(order, viewer)
            _enter_work(order, actor)
            return order, True
        if name == "complete":
            unfinished = active_tasks(order, work=True).count()
            if unfinished:
                raise OrderStateError(f"Не завершены задачи выполнения работ: {unfinished}. Завершите или отмените "
                                      "их — сами они не закрываются")
        now = timezone.now()
        old = order.status
        order.status = rule.target
        order.status_reason = value if name == "cancel" else ""
        if name == "complete":
            order.completed_at = now
        elif name == "cancel":
            order.cancelled_at = now
        elif name == "reopen":
            order.completed_at = order.cancelled_at = None
        _touch(order)
        event = _event(order, actor, rule.event, old_status=old, new_status=rule.target, text=value)
        if name in ("cancel", "reopen", "complete"):
            _notify(event, [order.responsible, order.condition_owner])
    return order, True


# ---------- связь с задачами (вызывает apps/tasks/services.py; строка задачи уже заблокирована)

def lock_for_new_task(viewer, order_id):
    """Заказ для новой задачи: право ставить задачи заказа и незавершённое состояние."""
    if not access.can_open(viewer):
        raise OrderForbidden("Ставить задачи по заказу могут администратор и менеджер")
    order = _locked(order_id)
    if order.status in Order.FINAL:
        raise OrderStateError("Заказ завершён или отменён: сначала возобновите его")
    return order


def start_work(actor, task):
    """Начало выполнения работ по задаче заказа: проверка оплаты под блокировками в той же
    транзакции, что и переход задачи. Первая такая задача переводит заказ в «В работе»."""
    order = _locked(task.order_id)
    if order.status in Order.FINAL:
        raise OrderStateError(f"Заказ № {order.number} в состоянии «{status_label(order.status)}»: начать работу "
                              "по нему нельзя")
    _require_payment(order, Viewer(actor))
    if order.status != Order.IN_PROGRESS:
        _enter_work(order, actor, task)


# ---------- счета и возвраты

def invoice_choices(order):
    """Счета той же организации и клиента, ещё не связанные ни с одним заказом."""
    return (Invoice.objects.filter(organization_id=order.organization_id, customer_id=order.customer_id,
                                   order_link__isnull=True).order_by("-date", "-time", "-pk"))


def link_invoice(actor, order_id, invoice_id):
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Связать счёт")
        if order.status in Order.FINAL:
            raise OrderStateError("Заказ завершён или отменён: сначала возобновите его")
        # та же блокировка, что у смены организации и покупателя счёта (Invoice.save) и у его удаления
        invoice = Invoice.objects.select_for_update().filter(pk=invoice_id).first()
        if invoice is None:
            raise OrderError("Счёт не найден — возможно, его удалили", "invoice")
        link = OrderInvoice.objects.select_related("order").filter(invoice=invoice).first()
        if link is not None:
            if link.order_id == order.pk:
                return order, False
            raise OrderError(f"{invoice} уже связан с заказом № {link.order.number}: один счёт не может быть "
                             "основанием оплаты двух заказов", "invoice")
        if invoice.organization_id != order.organization_id or invoice.customer_id != order.customer_id:
            raise OrderError("Организация и клиент счёта и заказа должны совпадать", "invoice")
        try:
            with transaction.atomic():
                OrderInvoice.objects.create(order=order, invoice=invoice, added_by=actor)
        except IntegrityError:
            raise OrderError(f"{invoice} только что связали с другим заказом", "invoice")
        _touch(order)
        _event(order, actor, OrderEvent.INVOICE_LINKED, new_value=str(invoice))
    return order, True


def unlink_invoice(actor, order_id, invoice_id):
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Отвязать счёт")
        link = order.invoice_links.select_related("invoice").filter(invoice_id=invoice_id).first()
        if link is None:
            return order, False
        if order.work_started:
            raise OrderStateError("Отвязать счёт нельзя: по заказу уже начинались работы на основании оплаты. Иначе "
                                  "одна и та же оплата открывала бы работу по нескольким заказам")
        if order.status in Order.FINAL:
            raise OrderStateError("Заказ завершён или отменён: сначала возобновите его")
        link.delete()
        _touch(order)
        _event(order, actor, OrderEvent.INVOICE_UNLINKED, old_value=str(link.invoice))
    return order, True


def refund_choices(order):
    """Исходящие платежи этому клиенту от этой организации, о которых ещё ничего не решено."""
    return (Payment.objects.filter(kind=Payment.KIND_OUT, settlement_purpose__in=payment.MAYBE_REFUND,
                                   organization_id=order.organization_id, counterparty_id=order.customer_id,
                                   order_link__isnull=True).order_by("-date", "-time", "-pk"))


def link_refund(actor, order_id, payment_id, unrelated=False):
    """Отнести возврат денег к заказу или отметить, что к заказам он не относится."""
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Отнести возврат к заказу")
        refund = Payment.objects.select_for_update().filter(pk=payment_id).first()
        if refund is None:
            raise OrderError("Платёж не найден — возможно, его удалили", "payment")
        link = OrderRefund.objects.select_related("order").filter(payment=refund).first()
        if link is not None:
            if link.order_id == order.pk:
                return order, False
            raise OrderError(f"Об этом платеже уже решено в карточке заказа № {link.order.number}", "payment")
        if (refund.kind != Payment.KIND_OUT or refund.settlement_purpose not in payment.MAYBE_REFUND
                or refund.organization_id != order.organization_id or refund.counterparty_id != order.customer_id):
            raise OrderError("К заказу относится только исходящий платёж этому клиенту от этой организации: «Возврат "
                             "покупателю» или «Не распределено»", "payment")
        try:
            with transaction.atomic():
                OrderRefund.objects.create(order=order, payment=refund, unrelated=unrelated, added_by=actor)
        except IntegrityError:
            raise OrderError("Этот возврат только что отнесли к другому заказу", "payment")
        _touch(order)
        _event(order, actor, OrderEvent.REFUND_UNRELATED if unrelated else OrderEvent.REFUND_LINKED,
               new_value=f"{refund}, {refund.amount:.2f} ₽")
    return order, True


def unlink_refund(actor, order_id, payment_id):
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        _require_manager(viewer, order, "Отвязать возврат")
        link = order.refund_links.select_related("payment").filter(payment_id=payment_id).first()
        if link is None:
            return order, False
        link.delete()
        _touch(order)
        _event(order, actor, OrderEvent.REFUND_UNLINKED, old_value=f"{link.payment}, {link.payment.amount:.2f} ₽")
    return order, True


# ---------- дополнительное условие и комментарии

def mark_condition(actor, order_id, done):
    """Отметка выполнения дополнительного условия. На работы и завершение не влияет."""
    viewer = _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        if not access.can_mark_condition(viewer, order):
            raise OrderForbidden("Отмечает ответственный за условие, ответственный за заказ или администратор")
        if not order.condition:
            raise OrderStateError("Дополнительного условия у заказа нет. Обновите страницу")
        done = bool(done)
        if (order.condition_done_at is not None) == done:
            return order, False
        order.condition_done_at = timezone.now() if done else None
        order.condition_done_by = actor if done else None
        _touch(order)
        event = _event(order, actor, OrderEvent.CONDITION_DONE if done else OrderEvent.CONDITION_UNDONE,
                       text=order.condition)
        _notify(event, [order.responsible])
    return order, True


def add_comment(actor, order_id, text):
    _viewer(actor)
    with transaction.atomic():
        order = _locked(order_id)
        text = _text(text, COMMENT_MAX, "текст комментария", "text", required=True)
        event = _event(order, actor, OrderEvent.COMMENTED, text=text)
        _notify(event, [order.responsible])
    return event
