"""Ключ действия «создать платёж из счёта» (приходный ордер или входящий платёж).

Одно действие — один платёж. Повтор того же действия (двойной клик,
повторная отправка после сбоя сети, одновременная обработка двумя процессами)
ведёт к уже созданному платежу и ничего не меняет. Новое осознанное
действие — например, на заново открытой странице счёта — получает новый ключ
и создаёт ещё один платёж. Дубли не угадываются по сумме, контрагенту или
времени: несколько платежей по одному счёту по-прежнему возможны.

Ключ выдают карточка счёта (в кнопках) и адрес раздела «Деньги»
(views.invoice_payment_key) — тем же ролям, которым разрешено действие. В ключе
подписаны (django.core.signing) пользователь, счёт, операция (касса или
расчётный счёт) и случайное число. Прав ключ не даёт: роль и CSRF проверяются
при создании. Подпись не даёт
подделать ключ или перенести его на другой счёт, другую операцию или другому
пользователю. Ключ действует сутки (MAX_AGE): страница счёта, открытая
раньше, считается устаревшей.

Ключ «забирается» записью SubmitToken (apps/core/submit_once.py) с уникальным
индексом — в той же транзакции, что и создание платежа. Одновременный второй
запрос ждёт фиксации первого и получает конфликт. Забранные токены хранятся
двое суток (submit_once.KEEP) — дольше срока жизни ключа, поэтому принятый
ключ не может «потеряться» и создать платёж второй раз.
"""
import uuid
from datetime import timedelta

from django.core import signing

from apps.core.submit_once import KEEP

from .models import Account

FIELD = "payment_key"
SALT = "finance.invoice-payment"
MAX_AGE = timedelta(days=1)
OPERATIONS = {Account.KIND_CASH: "cash", Account.KIND_BANK: "bank"}
MAX_KEY = 1000

assert MAX_AGE < KEEP, "ключ должен истекать раньше, чем удаляется запись о нём"


class PaymentKeyError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def issue(user, invoice, account_kind):
    """Новый ключ для кнопки страницы счёта."""
    return signing.dumps({"u": user.pk, "i": invoice.pk, "op": OPERATIONS[account_kind],
                          "n": uuid.uuid4().hex}, salt=SALT, compress=False)


def check(raw, user, invoice, account_kind):
    """Проверяет ключ запроса; возвращает имя токена для SubmitToken.
    Отказ — PaymentKeyError с текстом для пользователя; платёж не создаётся."""
    raw = (raw or "").strip()
    refresh = "обновите страницу счёта и нажмите кнопку ещё раз"
    if not raw:
        raise PaymentKeyError(f"Платёж не создан: нет ключа действия — {refresh}.")
    if len(raw) > MAX_KEY:
        raise PaymentKeyError(f"Платёж не создан: ключ действия не подходит — {refresh}.")
    try:
        data = signing.loads(raw, salt=SALT, max_age=MAX_AGE)
    except signing.SignatureExpired:
        raise PaymentKeyError(f"Платёж не создан: страница счёта устарела (открыта больше суток назад) — {refresh}.")
    except signing.BadSignature:
        raise PaymentKeyError(f"Платёж не создан: ключ действия не подходит — {refresh}.")
    if not isinstance(data, dict) or not isinstance(data.get("n"), str) or len(data["n"]) != 32:
        raise PaymentKeyError(f"Платёж не создан: ключ действия не подходит — {refresh}.")
    if (data.get("u"), data.get("i"), data.get("op")) != (user.pk, invoice.pk, OPERATIONS[account_kind]):
        raise PaymentKeyError("Платёж не создан: ключ действия выдан для другого счёта, другой операции "
                              f"или другого пользователя — {refresh}.")
    return f"invoice-payment:{data['n']}"
