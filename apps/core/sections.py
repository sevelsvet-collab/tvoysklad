"""Что открывает раздел верхнего меню: вкладки раздела, последняя открытая и выбор сотрудника.

SECTIONS — разделы, у которых это работает; сейчас только «Продажи». Порядок вкладок в SECTIONS —
порядок в меню и порядок выбора «первой доступной». Чтобы так же работал другой раздел,
достаточно перенести сюда его вкладки из context_processors.navigation (дорожная карта).

Пункт раздела в меню ведёт на section_home, и вкладку выбирает сервер в момент щелчка — поэтому
открытая страница сама никуда не переключается, а несколько вкладок браузера не мешают друг другу:
    1. вкладка, выбранная сотрудником в настройке (SectionPreference.start); не выбрана —
       последняя, список которой он открывал (last);
    2. её нет в разделе или она сотруднику недоступна — первая доступная по порядку;
    3. не доступна ни одна — 403 (и сам пункт меню не показывается).
Доступность — те же роли, что проверяет представление списка (page_roles); само представление
проверяет их заново. В базе — только коды из SECTIONS: адрес, фильтры и страница не хранятся,
ими ведает список (apps/core/listing.py).

Открытие списка запоминается после того, как страница построена (remember_visit из
FilteredListMixin): карточки, печать, файлы, переадресации, отказы, фоновые запросы и
предзагрузка последнюю вкладку не меняют.
"""
from dataclasses import dataclass
from functools import lru_cache

from django.db import IntegrityError, transaction
from django.urls import NoReverseMatch, resolve, reverse
from django.utils import timezone


@dataclass(frozen=True)
class Tab:
    code: str               # хранится в SectionPreference — не переименовывать
    title: str
    url_name: str           # страница списка
    prefixes: tuple         # начала имён маршрутов, на которых вкладка подсвечена


SECTIONS = {
    "sales": (
        Tab("invoices", "Счета покупателям", "invoice_list", ("invoice_",)),
        Tab("orders", "Заказы", "order_list", ("order_",)),
        Tab("shipments", "Отгрузки", "shipment_list", ("shipment_",)),
        Tab("returns", "Возвраты покупателей", "customer_return_list", ("customer_return_",)),
    ),
}


@lru_cache(maxsize=None)
def page_roles(url_name):
    """allowed_roles представления страницы (пусто — любой вошедший; у функций роли
    не читаются, такие пункты меню показываются как раньше)."""
    try:
        view = resolve(reverse(url_name)).func
    except NoReverseMatch:
        return ()
    view_class = getattr(view, "view_class", None)
    return tuple(getattr(view_class, "allowed_roles", ()) or ())


def opener(user):
    """Функция «может ли пользователь открыть страницу» — роли читаются из базы один раз."""
    user_roles = set(user.groups.values_list("name", flat=True))

    def opens(url_name):
        allowed = page_roles(url_name)
        return user.is_superuser or not allowed or bool(user_roles & set(allowed))

    return opens


def menu(code):
    """Вкладки раздела в виде, который ждёт context_processors.navigation."""
    return [(tab.title, tab.url_name, tab.prefixes) for tab in SECTIONS[code]]


def available(code, opens):
    return [tab for tab in SECTIONS[code] if opens(tab.url_name)]


def _preference(user, code):
    from .models import SectionPreference

    return SectionPreference.objects.filter(user=user, section=code)


def target(user, code):
    """Вкладка, которую сейчас откроет раздел, или None — нет ни одной доступной."""
    tabs = available(code, opener(user))
    saved = _preference(user, code).first()
    wanted = (saved.start or saved.last) if saved else ""
    return next((tab for tab in tabs if tab.code == wanted), tabs[0] if tabs else None)


def _save(user, code, **values):
    """Меняет только указанные поля: выбор вкладки и последняя открытая записываются независимо."""
    from .models import SectionPreference

    if _preference(user, code).update(updated_at=timezone.now(), **values):
        return
    try:
        with transaction.atomic():
            SectionPreference.objects.create(user=user, section=code, **values)
    except IntegrityError:              # запись только что создала другая вкладка
        _preference(user, code).update(updated_at=timezone.now(), **values)


def set_start(user, code, start):
    _save(user, code, start=start)


def start_setting(user, code, url_name, opens):
    """Настройка «При открытии раздела» для страницы списка раздела или None: на других страницах её
    нет, как и там, где выбирать не из чего. Недоступные вкладки в неё не попадают."""
    tabs = available(code, opens)
    if len(tabs) < 2 or url_name not in {tab.url_name for tab in tabs}:
        return None
    start = _preference(user, code).values_list("start", flat=True).first() or ""
    return {"code": code, "start": start, "tabs": tabs,
            "lost": bool(start) and start not in {tab.code for tab in tabs}}


def _is_page_view(request):
    """Сотрудник сам открыл страницу: не фоновый запрос, не предзагрузка, не вставка в окно."""
    headers = request.headers
    if request.method != "GET" or request.GET.get("embed"):
        return False
    if headers.get("X-Requested-With") or headers.get("HX-Request"):
        return False
    if any("prefetch" in headers.get(name, "").lower() for name in ("Sec-Purpose", "Purpose", "X-Moz")):
        return False
    return (headers.get("Sec-Fetch-Mode", "navigate") == "navigate"
            and headers.get("Sec-Fetch-Dest", "document") == "document")


def remember_visit(request, response):
    """Список открыт — запомнить его вкладку, когда страница построена без ошибок."""
    url_name = request.resolver_match.url_name if request.resolver_match else ""
    found = next(((code, tab.code) for code, tabs in SECTIONS.items() for tab in tabs if tab.url_name == url_name), None)
    if found is None or response.status_code != 200 or not _is_page_view(request):
        return
    code, last = found

    def save(rendered=None):
        if _preference(request.user, code).values_list("last", flat=True).first() != last:
            _save(request.user, code, last=last)

    if hasattr(response, "add_post_render_callback"):
        response.add_post_render_callback(save)
    else:
        save()
