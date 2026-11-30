"""Заказ покупателя (CRM-2.1, docs/crm-2.1-orders.md).

Заказ — центр работы с клиентом: потребность, ответственный, связанные счета и
задачи. Он не документ учёта: не двигает склад, деньги и взаиморасчёты, не
объявляет себя оплаченным или отгруженным. Оплата каждый раз считается по
проведённым платежам (payment.py).

Записи меняются операциями services.py: в одной транзакции с блокировкой строки
заказа меняется заказ, пишется история и уведомления. Заказ и история не
удаляются; автор не меняется.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.constants import line_total
from apps.tasks.models import AppendOnly


class OrderIntegrityError(Exception):
    """Запись мимо правил заказа (удаление, смена автора)."""


class OrderQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if "author" in kwargs or "author_id" in kwargs:
            raise OrderIntegrityError("Автора заказа менять нельзя")
        return super().update(**kwargs)

    def delete(self):
        raise OrderIntegrityError("Заказы не удаляются: отмените заказ — история сохранится")


STATUS_CODES = ["new", "agreement", "ready", "in_progress", "done", "cancelled"]


class Order(models.Model):
    DOC_TYPE = "customer_order"

    NEW = "new"
    AGREEMENT = "agreement"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (NEW, "Новый"),
        (AGREEMENT, "Согласование"),
        (READY, "Готов к работе"),
        (IN_PROGRESS, "В работе"),
        (DONE, "Завершён"),
        (CANCELLED, "Отменён"),
    ]
    ACTIVE = (NEW, AGREEMENT, READY, IN_PROGRESS)
    FINAL = (DONE, CANCELLED)
    BEFORE_WORK = (NEW, AGREEMENT, READY)

    number = models.CharField("Номер", max_length=32, blank=True)
    date = models.DateField("Дата", default=timezone.localdate)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="orders_authored",
                               verbose_name="Автор")
    organization = models.ForeignKey("core.Organization", on_delete=models.PROTECT, verbose_name="Организация")
    customer = models.ForeignKey("partners.Counterparty", on_delete=models.PROTECT, related_name="orders",
                                 verbose_name="Клиент")
    title = models.CharField("Название", max_length=200)
    description = models.TextField("Описание потребности", blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                    related_name="orders_responsible", verbose_name="Ответственный")
    desired_date = models.DateField("Желаемый срок", null=True, blank=True)
    next_action = models.CharField("Следующее действие", max_length=300, blank=True)
    next_action_date = models.DateField("Дата следующего действия", null=True, blank=True)
    status = models.CharField("Состояние", max_length=16, choices=STATUS_CHOICES, default=NEW)
    status_reason = models.TextField("Причина отмены", blank=True)

    condition = models.CharField("Дополнительное условие", max_length=500, blank=True)
    condition_owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                        related_name="+", verbose_name="Ответственный за условие")
    condition_due = models.DateField("Срок напоминания", null=True, blank=True)
    condition_done_at = models.DateTimeField("Условие выполнено", null=True, blank=True)
    condition_done_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                          related_name="+")

    work_started_at = models.DateTimeField("Работы впервые начаты", null=True, blank=True)
    completed_at = models.DateTimeField("Завершён", null=True, blank=True)
    cancelled_at = models.DateTimeField("Отменён", null=True, blank=True)
    created_at = models.DateTimeField("Создан", default=timezone.now)
    updated_at = models.DateTimeField("Изменён", default=timezone.now)
    version = models.PositiveIntegerField("Версия", default=1)

    objects = OrderQuerySet.as_manager()

    class Meta:
        verbose_name = "Заказ покупателя"
        verbose_name_plural = "Заказы покупателей"
        ordering = ["-pk"]
        indexes = [
            models.Index(fields=["responsible", "status"], name="orders_responsible_status"),
            models.Index(fields=["status", "next_action_date"], name="orders_status_next"),
            models.Index(fields=["organization", "customer"], name="orders_pair"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(status__in=STATUS_CODES), name="orders_order_status_known"),
            models.CheckConstraint(
                condition=~Q(condition="") | (Q(condition_owner__isnull=True) & Q(condition_due__isnull=True)
                                              & Q(condition_done_at__isnull=True)),
                name="orders_order_condition_fields",
            ),
        ]

    def __str__(self):
        return f"Заказ № {self.number} от {self.date:%d.%m.%Y}"

    @property
    def is_active(self):
        return self.status in self.ACTIVE

    @property
    def work_started(self):
        """Работы по заказу когда-либо начинались: с этого момента основание оплаты закреплено."""
        return self.work_started_at is not None

    @property
    def condition_open(self):
        return bool(self.condition) and self.condition_done_at is None

    @property
    def condition_overdue(self):
        return bool(self.condition_open and self.condition_due and self.condition_due < timezone.localdate())

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            author_id = type(self)._base_manager.filter(pk=self.pk).values_list("author_id", flat=True).first()
            if author_id is not None and author_id != self.author_id:
                raise OrderIntegrityError("Автора заказа менять нельзя")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise OrderIntegrityError("Заказы не удаляются: отмените заказ — история сохранится")


class OrderLine(models.Model):
    """Предварительная позиция: на долг и склад не влияет. price=None — цена не согласована."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, verbose_name="Товар или услуга")
    quantity = models.DecimalField("Количество", max_digits=15, decimal_places=3, default=1)
    price = models.DecimalField("Цена", max_digits=15, decimal_places=2, null=True, blank=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Позиция заказа"
        verbose_name_plural = "Позиции заказа"
        ordering = ["position", "pk"]
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name="orders_line_quantity_positive"),
            models.CheckConstraint(condition=Q(price__isnull=True) | Q(price__gte=0), name="orders_line_price_valid"),
        ]

    def __str__(self):
        return f"{self.product} × {self.quantity}"

    @property
    def total(self):
        return None if self.price is None else line_total(self.quantity, self.price)


def lines_total(lines):
    """(сумма позиций с ценой, есть ли позиции без согласованной цены)."""
    known = [line.total for line in lines if line.price is not None]
    return sum(known, Decimal("0.00")), any(line.price is None for line in lines)


class OrderInvoice(models.Model):
    """Счёт заказа. У счёта не больше одного заказа — одна оплата не открывает два заказа."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="invoice_links")
    invoice = models.OneToOneField("sales.Invoice", on_delete=models.PROTECT, related_name="order_link")
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Счёт заказа"
        verbose_name_plural = "Счета заказов"
        ordering = ["pk"]


class OrderRefund(models.Model):
    """К какому заказу относится возврат денег покупателю. Сам возврат — обычный исходящий
    платёж; в финансовой модели он со счётом не связывается.

    unrelated — отметка «к заказам не относится», сделанная из карточки этого заказа: платёж
    не возвращает ничью предоплату по заказам."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="refund_links")
    payment = models.OneToOneField("finance.Payment", on_delete=models.PROTECT, related_name="order_link")
    unrelated = models.BooleanField("Не относится к заказам", default=False)
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Возврат денег по заказу"
        verbose_name_plural = "Возвраты денег по заказам"
        ordering = ["pk"]


class OrderEvent(AppendOnly):
    """Запись истории заказа: кто, когда, что сделал. Не правится и не удаляется."""

    CREATED = "created"
    EDITED = "edited"
    PARTIES = "parties"
    LINES = "lines"
    RESPONSIBLE = "responsible"
    STATUS = "status"
    STARTED = "started"
    CANCELLED = "cancelled"
    REOPENED = "reopened"
    COMPLETED = "completed"
    INVOICE_LINKED = "invoice_linked"
    INVOICE_UNLINKED = "invoice_unlinked"
    REFUND_LINKED = "refund_linked"
    REFUND_UNRELATED = "refund_unrelated"
    REFUND_UNLINKED = "refund_unlinked"
    CONDITION = "condition"
    CONDITION_DONE = "condition_done"
    CONDITION_UNDONE = "condition_undone"
    COMMENTED = "commented"
    ACTION_CHOICES = [
        (CREATED, "Заказ создан"),
        (EDITED, "Изменён заказ"),
        (PARTIES, "Изменены организация или клиент"),
        (LINES, "Изменены предварительные позиции"),
        (RESPONSIBLE, "Сменён ответственный"),
        (STATUS, "Изменено состояние"),
        (STARTED, "Начата работа"),
        (CANCELLED, "Заказ отменён"),
        (REOPENED, "Заказ возобновлён"),
        (COMPLETED, "Заказ завершён"),
        (INVOICE_LINKED, "Связан счёт"),
        (INVOICE_UNLINKED, "Отвязан счёт"),
        (REFUND_LINKED, "Отнесён возврат денег"),
        (REFUND_UNRELATED, "Возврат денег отмечен: к заказам не относится"),
        (REFUND_UNLINKED, "Возврат денег отвязан"),
        (CONDITION, "Изменено дополнительное условие"),
        (CONDITION_DONE, "Дополнительное условие выполнено"),
        (CONDITION_UNDONE, "Снята отметка выполнения условия"),
        (COMMENTED, "Комментарий"),
    ]

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="events")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+",
                               verbose_name="Автор")
    created_at = models.DateTimeField(default=timezone.now)
    action = models.CharField("Действие", max_length=32, choices=ACTION_CHOICES)
    field = models.CharField("Что изменено", max_length=64, blank=True)
    old_value = models.TextField("Было", blank=True)
    new_value = models.TextField("Стало", blank=True)
    text = models.TextField("Причина, комментарий или пояснение", blank=True)
    old_status = models.CharField(max_length=16, blank=True, choices=Order.STATUS_CHOICES)
    new_status = models.CharField(max_length=16, blank=True, choices=Order.STATUS_CHOICES)
    old_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name="+")
    new_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name="+")
    task = models.ForeignKey("tasks.Task", on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        verbose_name = "Событие заказа"
        verbose_name_plural = "События заказов"
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["order", "created_at"], name="orders_event_order_time")]

    def __str__(self):
        return f"{self.get_action_display()} ({self.order_id})"


assert [code for code, _ in Order.STATUS_CHOICES] == STATUS_CODES
