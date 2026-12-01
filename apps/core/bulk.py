"""Действия с отмеченными строками списка (чекбоксы)."""
import re

from django.contrib import messages
from django.db import transaction
from django.db.backends.base.operations import BaseDatabaseOperations
from django.db.models import ProtectedError
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .permissions import role_required
from .protection import protected_details


class InvalidIds(ValueError):
    """В запросе есть некорректный идентификатор — выполнять его нельзя даже частично."""


_DIGITS = re.compile(r"[0-9]{1,19}")         # только ASCII: «²» и «١» — тоже «цифры», но не числа запроса


def parse_ids(model, raw):
    """Идентификаторы строк из запроса — по типу первичного ключа модели (целый, от 1 до
    предела типа). Повторы убираются, порядок сохраняется. Хотя бы один некорректный —
    InvalidIds: пропустить его и выполнить остальное значило бы сделать не то, что отмечено."""
    _, limit = BaseDatabaseOperations.integer_field_ranges[model._meta.pk.get_internal_type()]
    ids = []
    for value in raw:
        number = int(value) if _DIGITS.fullmatch(value) else 0
        if not 1 <= number <= limit:
            raise InvalidIds(value)
        ids.append(number)
    return list(dict.fromkeys(ids))


def selected_ids(request, model):
    """Отмеченные строки списка (поле ids). Некорректный идентификатор — InvalidIds."""
    return parse_ids(model, request.POST.getlist("ids"))


def refuse_ids(request, list_url_name):
    """Ответ на InvalidIds: ничего не изменено, назад в тот же список."""
    messages.error(request, "Запрос не выполнен: в нём есть некорректный идентификатор. Ничего не изменено. "
                            "Обновите страницу и отметьте строки заново")
    return back(request, reverse(list_url_name))


def back(request, fallback_url):
    """Назад в список с теми же фильтрами и страницей, если это возможно."""
    referer = request.META.get("HTTP_REFERER", "")
    if referer and url_has_allowed_host_and_scheme(referer, allowed_hosts={request.get_host()}):
        return redirect(referer)
    return redirect(fallback_url)


def bulk_delete_view(model, list_url_name, roles, noun="документов"):
    """Представление «удалить отмеченные»: проведённые сначала снимаются
    с проведения. Документ, удаление которого нарушило бы учёт (остаток ушёл
    бы в минус, сломалась бы история серийного номера) или на который ссылаются
    другие, остаётся нетронутым — с объяснением причины."""

    @require_POST
    @role_required(*roles)
    def view(request):
        from apps.finance.services import PaymentError
        from apps.inventory.services import StockError

        try:
            ids = selected_ids(request, model)
        except InvalidIds:
            return refuse_ids(request, list_url_name)
        if not ids:
            messages.warning(request, "Ничего не выбрано")
            return back(request, reverse(list_url_name))
        deleted, failed = 0, []
        for obj in model.objects.filter(pk__in=ids).order_by("pk"):
            try:
                # Каждый документ — своя транзакция и те же правила, что при
                # одиночном удалении: складские документы проверяют остатки
                # и серийные номера в собственном delete().
                with transaction.atomic():
                    if getattr(obj, "is_posted", False) and hasattr(obj, "unpost"):
                        obj.unpost()
                    obj.delete()
                deleted += 1
            except ProtectedError as exc:
                failed.append(f"{obj}: {protected_details(exc)}")
            except (StockError, PaymentError) as exc:
                failed.append(f"{obj}: {exc}")
        if deleted:
            messages.success(request, f"Удалено {noun}: {deleted}")
        for reason in failed[:5]:
            messages.error(request, f"Не удалён — {reason}")
        if len(failed) > 5:
            messages.error(request, f"…и ещё не удалено: {len(failed) - 5}")
        return back(request, reverse(list_url_name))

    return view
