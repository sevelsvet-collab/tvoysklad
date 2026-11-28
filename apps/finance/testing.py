"""Помощники тестов модуля «Деньги».

Ключ действия «платёж из счёта» получают настоящим запросом вошедшего пользователя:
key_from_card — из кнопки карточки счёта (администратор, менеджер), key_from_money —
по адресу раздела «Деньги» (все, кому разрешено действие, в том числе бухгалтер).
Подписывать ключ самим (payment_keys.issue) можно только в низкоуровневых тестах
проверки ключа: доступность действия пользователю это не доказывает.
"""
import re
from html import unescape

from django.urls import reverse

from . import payment_keys
from .models import Account

ACTION = {Account.KIND_CASH: "invoice_to_cash_order", Account.KIND_BANK: "invoice_to_payment"}
KEY = {Account.KIND_CASH: "invoice_cash_order_key", Account.KIND_BANK: "invoice_payment_key"}


def _pk(invoice):
    return getattr(invoice, "pk", invoice)          # счёт или его id


def key_from_card(client, invoice, account_kind=Account.KIND_BANK):
    """Ключ из кнопки карточки счёта — то значение, которое отправит браузер."""
    page = client.get(reverse("invoice_edit", args=[_pk(invoice)]))
    assert page.status_code == 200, f"карточка счёта не открылась: {page.status_code}"
    action = re.escape(reverse(ACTION[account_kind], args=[_pk(invoice)]))
    button = re.search(rf'<button[^>]*formaction="{action}"[^>]*>', page.content.decode())
    assert button, "в карточке счёта нет кнопки создания платежа"
    value = re.search(rf'name="{payment_keys.FIELD}" value="([^"]+)"', button.group(0))
    assert value, "у кнопки нет ключа действия"
    return unescape(value.group(1))


def key_from_money(client, invoice, account_kind=Account.KIND_BANK):
    """Ключ по адресу раздела «Деньги» (карточка счёта для этого не нужна)."""
    response = client.get(reverse(KEY[account_kind], args=[_pk(invoice)]))
    assert response.status_code == 200, f"ключ не выдан: {response.status_code}"
    return response.json()[payment_keys.FIELD]


def send_key(client, invoice, key, account_kind=Account.KIND_BANK, **kwargs):
    """Запрос создания платежа с указанным ключом."""
    return client.post(reverse(ACTION[account_kind], args=[_pk(invoice)]), {payment_keys.FIELD: key}, **kwargs)


def press_payment(client, invoice, account_kind=Account.KIND_BANK, **kwargs):
    """Создание платежа из счёта вошедшим пользователем: получить ключ и отправить запрос."""
    return send_key(client, invoice, key_from_money(client, invoice, account_kind), account_kind, **kwargs)
