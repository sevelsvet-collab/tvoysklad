"""Общий набор данных для тестов заказов: сотрудники и документы задач (TaskWorld) плюс
заказы, счета и деньги, созданные обычными методами программы."""
from decimal import Decimal

from apps.finance.models import Payment
from apps.partners.models import Counterparty
from apps.sales.models import Invoice
from apps.tasks import services as task_services
from apps.tasks.testing import TaskWorld, accounting_state

from . import services
from .models import Order

# номера заказов берутся из общего ряда номеров документов — к учёту это не относится
NOT_ACCOUNTING = ("core.DocumentNumber",)


def money_state():
    return {label: rows for label, rows in accounting_state().items() if label not in NOT_ACCOUNTING}


class OrderWorld(TaskWorld):
    def make_orders(self):
        """Счёт и платёж TaskWorld остаются «вне заказов» у self.customer; заказы тестов — у своего клиента."""
        self.make_world()
        self.client_a = Counterparty.objects.create(name="Клиент А", partner_type=Counterparty.TYPE_CUSTOMER)
        self.client_b = Counterparty.objects.create(name="Клиент Б", partner_type=Counterparty.TYPE_CUSTOMER)

    def data(self, **values):
        base = dict(organization=self.org, customer=self.client_a, title="Касса и ФН", responsible=self.manager)
        base.update(values)
        return services.OrderData(**base)

    def new_order(self, actor=None, **values):
        return services.create_order(actor or self.manager, self.data(**values))

    def new_invoice(self, customer=None, amount=100, organization=None):
        invoice = Invoice.objects.create(organization=organization or self.org, warehouse=self.wh,
                                         customer=customer or self.client_a)
        invoice.lines.create(product=self.product, quantity=1, price=amount, vat_rate="none")
        invoice.post()
        return invoice

    def pay(self, invoice=None, amount=10, post=True, customer=None, account=None, **values):
        payment = Payment.objects.create(
            kind=Payment.KIND_IN, organization=self.org, account=account or self.account,
            counterparty=customer or (invoice.customer if invoice else self.client_a), invoice=invoice,
            amount=Decimal(amount), **{"settlement_purpose": Payment.PURPOSE_CUSTOMER_PAYMENT, **values})
        if post:
            payment.post()
        return payment

    def refund(self, amount, *sources, post=True, customer=None, **values):
        """Возврат покупателю; sources — (исходная оплата, сумма). Без них проводится только старый возврат."""
        payment = Payment(
            kind=Payment.KIND_OUT, counterparty=customer or self.client_a, amount=Decimal(amount),
            **{"settlement_purpose": Payment.PURPOSE_CUSTOMER_REFUND, "organization": self.org,
               "account": self.account, **values})
        payment.plan_refund(list(sources))
        payment.save()
        if post:
            payment.post()
        return Payment.objects.get(pk=payment.pk)

    def old_refund(self, amount, customer=None, **values):
        """Возврат, проведённый прежней версией программы без исходной оплаты, — так его отмечает миграция."""
        from unittest import mock

        from django.apps import apps
        from django.db import connection, models

        from apps.finance.tests_refund_allocation import mark_old_refunds

        payment = self.refund(amount, post=False, customer=customer, **values)
        models.QuerySet.update(Payment.objects.filter(pk=payment.pk), status="posted")
        mark_old_refunds(apps, mock.Mock(connection=connection))
        return Payment.objects.get(pk=payment.pk)

    def linked_order(self, paid=None, **values):
        """Заказ со связанным счётом; paid — проведённый платёж по нему."""
        order = self.new_order(**values)
        invoice = self.new_invoice(order.customer)
        services.link_invoice(self.admin, order.pk, invoice.pk)
        if paid is not None:
            order.paid_by = self.pay(invoice, paid)
        order.invoice = invoice
        return order

    def order_task(self, order, assignee=None, work=True, actor=None, **values):
        data = task_services.NewTask(title=values.pop("title", "Настроить кассу"), assignee=assignee or self.keeper,
                                     order_id=order.pk, is_work=work, **values)
        return task_services.create_task(actor or self.manager, data)

    def status(self, order):
        return Order.objects.get(pk=order.pk).status
