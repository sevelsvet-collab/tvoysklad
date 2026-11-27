"""Помощники тестов модуля «Деньги»."""
from django.contrib.auth import SESSION_KEY, get_user_model
from django.urls import reverse

from . import payment_keys
from .models import Account


def press_payment(client, invoice, account_kind=Account.KIND_BANK, **kwargs):
    """Нажатие «Входящий платёж» (по умолчанию) или «Приходный ордер» в карточке счёта —
    с ключом действия для вошедшего пользователя, как его отправляет браузер.
    invoice — счёт или его id."""
    from apps.sales.models import Invoice

    if not hasattr(invoice, "pk"):
        invoice = Invoice.objects.get(pk=invoice)       # передан id счёта
    user = get_user_model().objects.get(pk=client.session[SESSION_KEY])
    url_name = "invoice_to_cash_order" if account_kind == Account.KIND_CASH else "invoice_to_payment"
    data = {payment_keys.FIELD: payment_keys.issue(user, invoice, account_kind)}
    return client.post(reverse(url_name, args=[invoice.pk]), data, **kwargs)
