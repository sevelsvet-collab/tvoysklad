"""Защита от повторной отправки формы создания документа (двойной клик).

В форму кладётся одноразовый токен. Первый запрос «забирает» токен, второй
с тем же токеном документ не создаёт и ведёт на уже созданный. Уникальный
индекс в БД срабатывает даже при одновременных запросах: второй ждёт, пока
первый завершит транзакцию, и получает конфликт.

claim_token / remember_token — то же для токена, который вызывающий код
получил и проверил сам (ключ действия «платёж из счёта»,
apps/finance/payment_keys.py). Забирать токен нужно в той же транзакции, что
и создание документа: при откате токен освобождается вместе с документом.
"""
import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.utils import timezone

from .models import SubmitToken

FIELD = "submit_token"
KEEP = timedelta(days=2)        # сколько хранятся забранные токены


def new_token():
    return uuid.uuid4().hex


def claim_token(token):
    """Забирает токен. Возвращает (True, None), если забрал этот запрос, или
    (False, запись) — токен уже забран раньше (запись может быть None, если её
    успели удалить как устаревшую)."""
    try:
        with transaction.atomic():
            SubmitToken.objects.create(token=token)
    except IntegrityError:
        return False, SubmitToken.objects.filter(token=token).first()
    # попутно чистим старые токены
    SubmitToken.objects.filter(created_at__lt=timezone.now() - KEEP).delete()
    return True, None


def remember_token(token, url):
    """Запоминает, куда ведёт токен, — туда отправим повторный запрос. Адрес с длинным
    местом возврата (фильтры списка) в поле не помещается — запоминаем саму карточку."""
    if len(url) > SubmitToken._meta.get_field("url").max_length:
        url = url.split("?")[0]
    SubmitToken.objects.filter(token=token).update(url=url)


def claim(request):
    """Забирает токен запроса. Если его уже забрали — ответ-переадресация
    на созданный документ, иначе None (можно сохранять)."""
    token = request.POST.get(FIELD, "").strip()[:64]
    if not token:
        return None
    claimed, done = claim_token(token)
    if claimed:
        return None
    return redirect(done.url if done and done.url else request.path)


def done(request):
    """Запись о форме, которую этим токеном уже сохранили, или None. Только чтение: узнать о
    повторе раньше проверки полей — номер созданного документа для неё уже «занят»."""
    token = request.POST.get(FIELD, "").strip()[:64]
    return SubmitToken.objects.filter(token=token).first() if token else None


def remember(request, url):
    """Запоминает, куда ведёт токен, — туда отправим повторный запрос."""
    token = request.POST.get(FIELD, "").strip()[:64]
    if token:
        remember_token(token, url)
