"""Кто выполняет текущий запрос — для записей истории, которые делает не представление, а модель
(проведение, удаление, админка, массовые действия). Прав не даёт и ничего не проверяет."""
from contextvars import ContextVar

_request = ContextVar("sklad_request", default=None)


def current_user():
    """Вошедший пользователь текущего запроса; вне запроса (команда, тест модели) — None."""
    user = getattr(_request.get(), "user", None)
    return user if user is not None and user.is_authenticated else None


class ActorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _request.set(request)
        try:
            return self.get_response(request)
        finally:
            _request.reset(token)
