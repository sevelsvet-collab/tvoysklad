"""Куда вернуться по кнопке «Закрыть» карточки документа.

Место возврата передаётся в адресе самой карточки — параметром back. У каждой
вкладки свой адрес, поэтому две вкладки не перезаписывают друг другу место
возврата. Сессия, история браузера и заголовок Referer не используются.

Значение back — не адрес, а ссылка из явного списка:
    invoice:<id>        карточка счёта покупателю (откуда создан платёж);
    list[?<фильтры>]    собственный список документа — с фильтрами и страницей.
Адрес строит сервер (reverse): внешний адрес или произвольный путь получить
нельзя. В карточку возвращаемся, только если пользователь вправе её открыть
(роли её представления) и документ существует. Иначе, а также при пустом или
неверном значении, «Закрыть» ведёт в собственный список документа.

Контекст только навигационный: в форму он не попадает и документ не меняет.
Обычное открытие карточки (без back) возвращает в список.
"""
import re
from urllib.parse import parse_qsl, urlencode

from django.urls import Resolver404, resolve, reverse

PARAM = "back"
LIST = "list"
CARDS = {"invoice": "invoice_edit"}             # вид → маршрут карточки, куда можно вернуться
LIST_KEY = re.compile(r"^[a-z_]{1,32}$")
LIST_DROP = {"next", PARAM}                     # не переносим в адрес списка
MAX_RAW = 1500                                  # кириллица в фильтрах занимает по 6 знаков на букву


def card_value(kind, pk):
    """Значение back для возврата в карточку: invoice:15."""
    assert kind in CARDS
    return f"{kind}:{int(pk)}"


def query_for(value):
    """Хвост адреса карточки с местом возврата: ?back=invoice%3A15 (пусто — без возврата)."""
    return f"?{urlencode({PARAM: value})}" if value else ""


def clean_list_query(query):
    """Фильтры и страница списка — только простые имена параметров, без вложенных адресов."""
    pairs = [(key, value) for key, value in parse_qsl(query or "", keep_blank_values=False)
             if LIST_KEY.match(key) and key not in LIST_DROP and len(value) <= 200][:30]
    return urlencode(pairs)


def list_value(request):
    """Значение back для ссылок из списка: list или list?<текущие фильтры>."""
    query = clean_list_query(request.GET.urlencode())
    value = f"{LIST}?{query}" if query else LIST
    return value if len(value) <= MAX_RAW else LIST     # обрезанные фильтры показали бы другой список


def _card_opens(user, url):
    try:
        match = resolve(url)
    except Resolver404:
        return False
    view = getattr(match.func, "view_class", None)
    if view is None:
        return False
    allowed = tuple(getattr(view, "allowed_roles", ()) or ())
    if allowed and not user.has_role(*allowed):
        return False
    model = getattr(view, "model", None)
    return model is not None and model._default_manager.filter(pk=match.kwargs.get("pk")).exists()


def card_opens(user, kind):
    """Открыта ли пользователю карточка документа этого вида (роли её представления)."""
    view = resolve(reverse(CARDS[kind], args=[1])).func.view_class
    allowed = tuple(getattr(view, "allowed_roles", ()) or ())
    return not allowed or user.has_role(*allowed)


def card_or_list(user, kind, pk, list_url_name):
    """Карточка документа, если пользователь может её открыть, иначе список —
    куда вести после отказа операции, начатой из карточки."""
    url = reverse(CARDS[kind], args=[int(pk)])
    return url if _card_opens(user, url) else reverse(list_url_name)


class ReturnTo:
    """Место возврата карточки: url — куда ведёт «Закрыть», query — что дописать
    к адресам, которые остаются на карточке (сохранение, проведение, отмена).

    own=(вид, id) — сама открытая карточка: вернуться в неё же нельзя, «Закрыть»
    ведёт в список."""

    def __init__(self, request, list_url_name, own=None):
        self.list_url = reverse(list_url_name)
        self.own = card_value(*own) if own else ""
        raw = (request.GET.get(PARAM) or "").strip()
        if len(raw) > MAX_RAW:
            raw = LIST if raw.startswith(LIST + "?") else ""
        self.url, self.value = self._resolve(request.user, raw)

    def _resolve(self, user, raw):
        if raw == LIST or raw.startswith(LIST + "?"):
            query = clean_list_query(raw[len(LIST) + 1:])
            return (f"{self.list_url}?{query}" if query else self.list_url), (f"{LIST}?{query}" if query else LIST)
        kind, sep, pk = raw.partition(":")
        # isascii: «²» — тоже digit, но не число
        if sep and kind in CARDS and pk.isascii() and pk.isdigit() and len(pk) <= 12:
            url = reverse(CARDS[kind], args=[int(pk)])
            if card_value(kind, pk) != self.own and _card_opens(user, url):
                return url, card_value(kind, pk)
        return self.list_url, ""

    @property
    def query(self):
        return query_for(self.value)

    def card_url(self, url_name, pk):
        return reverse(url_name, args=[pk]) + self.query
