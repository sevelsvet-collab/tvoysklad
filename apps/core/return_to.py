"""Куда вернуться по кнопке «Закрыть» карточки документа.

Место возврата передаётся в адресе самой карточки — параметром back. У каждой
вкладки свой адрес, поэтому две вкладки не перезаписывают друг другу место
возврата. Сессия, история браузера и заголовок Referer не используются.

Значение back — не адрес, а ссылка из явного списка. Шаг — одно из:
    list[?<фильтры>]                собственный список карточки — с фильтрами и страницей;
    list:<раздел>[@<id>][?<фильтры>] список раздела из SECTIONS; @<id> — строка, откуда
                                    открыта карточка (к ней список прокрутит);
    list@<id>[?<фильтры>]            собственный список и строка;
    <вид>:<id>                      карточка документа из CARDS (invoice:15).
Шаги соединяются «;» — цепочка возврата: invoice:15;list?status=draft значит
«в счёт 15, а из него — в его список с этими фильтрами». Не больше MAX_STEPS
шагов, список — только последним. Адрес строит сервер (reverse): внешний адрес
или произвольный путь получить нельзя. В карточку возвращаемся, только если
пользователь вправе её открыть (роли её представления) и документ существует;
в список раздела — если вправе открыть список. Иначе, а также при пустом или
неверном значении, «Закрыть» ведёт в собственный список документа.

Возврат в собственный список ведёт к строке открытой карточки (#row-<id>);
строку подсвечивает static/js/list.js. Строки нет (документ удалён или больше
не подходит под фильтр) — список остаётся с теми же фильтрами и страницей.

Контекст только навигационный: в форму он не попадает и документ не меняет.
Обычное открытие карточки (без back) возвращает в список.
"""
import re
from urllib.parse import parse_qsl, urlencode

from django.urls import Resolver404, resolve, reverse

PARAM = "back"
LIST = "list"
SEP = ";"
MAX_STEPS = 3
# вид → маршрут карточки, куда можно вернуться
CARDS = {"invoice": "invoice_edit", "shipment": "shipment_edit", "payment": "payment_edit"}
# раздел → маршрут списка, куда можно вернуться из другой карточки (контрагента)
SECTIONS = {"invoices": "invoice_list", "shipments": "shipment_list", "payments": "payment_list"}
LIST_KEY = re.compile(r"^[a-z_]{1,32}$")
LIST_DROP = {"next", PARAM}                     # не переносим в адрес списка
MAX_RAW = 1500                                  # кириллица в фильтрах занимает по 6 знаков на букву
_LIST_STEP = re.compile(r"^list(?::(?P<section>[a-z_]{1,32}))?(?:@(?P<row>[0-9]{1,12}))?(?:\?(?P<query>.*))?$",
                        re.S | re.A)
_CARD_STEP = re.compile(r"^(?P<kind>[a-z_]{1,32}):(?P<pk>[0-9]{1,12})$", re.A)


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
    return own_list_value(request.GET.urlencode())


def own_list_value(query):
    """list?<фильтры> — возврат в собственный список карточки (длинное — просто list)."""
    query = clean_list_query(query)
    value = f"{LIST}?{query}" if query else LIST
    return value if len(value) <= MAX_RAW else LIST     # обрезанные фильтры показали бы другой список


def section_list_value(section, row, query):
    """list:<раздел>@<строка>?<фильтры> — из строки списка в карточку другого вида (контрагента)."""
    assert section in SECTIONS
    head = f"{LIST}:{section}@{int(row)}"
    query = clean_list_query(query)
    value = f"{head}?{query}" if query else head
    return value if len(value) <= MAX_RAW else head     # без фильтров список откроется как из меню


def nest(kind, pk, inner=""):
    """Цепочка из карточки: «в карточку kind:pk, а из неё — по inner». Слишком длинная — только карточка."""
    head = card_value(kind, pk)
    if not inner:
        return head
    value = f"{head}{SEP}{inner}"
    parsed = _parse(value)
    return value if parsed and len(value) <= MAX_RAW else head


def _parse(raw):
    """Шаги значения back без проверки прав: [(тип, …)]; None — значение неверно."""
    steps = raw.split(SEP)
    if not raw or len(steps) > MAX_STEPS:
        return None
    parsed = []
    for index, step in enumerate(steps):
        match = _LIST_STEP.match(step)
        if match:
            if index != len(steps) - 1:
                return None                             # после списка возвращаться некуда
            section = match["section"]
            if section is not None and section not in SECTIONS:
                return None
            parsed.append(("list", section, int(match["row"]) if match["row"] else None,
                           clean_list_query(match["query"] or "")))
            continue
        match = _CARD_STEP.match(step)
        if match and match["kind"] in CARDS:
            parsed.append(("card", match["kind"], int(match["pk"]), ""))
            continue
        return None
    return parsed


def _format(parsed):
    out = []
    for kind, name, number, query in parsed:
        if kind == "list":
            text = LIST + (f":{name}" if name else "") + (f"@{number}" if number else "")
            out.append(f"{text}?{query}" if query else text)
        else:
            out.append(f"{name}:{number}")
    return SEP.join(out)


def _view_roles(url_name, args=()):
    view = resolve(reverse(url_name, args=args)).func.view_class
    return tuple(getattr(view, "allowed_roles", ()) or ())


def _roles_allow(user, allowed):
    return not allowed or user.has_role(*allowed)


def page_opens(user, url_name, needs_pk=False):
    """Пускает ли представление страницы пользователя (роли представления)."""
    return _roles_allow(user, _view_roles(url_name, [1] if needs_pk else []))


def _card_opens(user, url):
    try:
        match = resolve(url)
    except Resolver404:
        return False
    view = getattr(match.func, "view_class", None)
    if view is None:
        return False
    if not _roles_allow(user, tuple(getattr(view, "allowed_roles", ()) or ())):
        return False
    model = getattr(view, "model", None)
    return model is not None and model._default_manager.filter(pk=match.kwargs.get("pk")).exists()


def card_opens(user, kind):
    """Открыта ли пользователю карточка документа этого вида (роли её представления)."""
    return page_opens(user, CARDS[kind], needs_pk=True)


def card_or_list(user, kind, pk, list_url_name):
    """Карточка документа, если пользователь может её открыть, иначе список —
    куда вести после отказа операции, начатой из карточки."""
    url = reverse(CARDS[kind], args=[int(pk)])
    return url if _card_opens(user, url) else reverse(list_url_name)


def counterparty_open(user, card=None, inner=""):
    """Ссылка «Перейти в карточку контрагента» из карточки документа (templates/documents/_ac_field.html).

    card=(вид, id) — сохранённый документ: «Закрыть» контрагента вернёт в него, а из него —
    по inner (его собственному месту возврата). Несохранённый документ (card=None) —
    ссылка открывается в новой вкладке, чтобы не потерять заполненную форму.
    None — карточка контрагента пользователю недоступна, ссылки нет."""
    if not page_opens(user, "counterparty_edit", needs_pk=True):
        return None
    value = nest(card[0], card[1], inner) if card else ""
    return {"url_name": "counterparty_edit", "base": reverse("counterparty_edit", args=[0]),
            "query": query_for(value), "new_tab": card is None}


class ReturnTo:
    """Место возврата карточки: url — куда ведёт «Закрыть», query — что дописать
    к адресам, которые остаются на карточке (сохранение, проведение, отмена).

    own=(вид, id) — сама открытая карточка: вернуться в неё же нельзя, «Закрыть»
    ведёт в список; возврат в собственный список ведёт к её строке.
    section — раздел собственного списка (list:<раздел> — тоже собственный список)."""

    def __init__(self, request, list_url_name, own=None, section=None):
        self.list_url = reverse(list_url_name)
        self.own = card_value(*own) if own and own[1] else ""
        self.own_pk = int(own[1]) if own and own[1] else None
        self.section = section
        raw = (request.GET.get(PARAM) or "").strip()
        if len(raw) > MAX_RAW:
            head = raw.split(SEP, 1)[0]
            raw = LIST if raw.startswith(LIST + "?") else (head if _CARD_STEP.match(head) else "")
        self.url, self.value = self._resolve(request.user, raw)

    def _resolve(self, user, raw):
        parsed = _parse(raw) if raw else None
        if not parsed:
            return self.list_url, ""
        kind, name, number, query = parsed[0]
        if kind == "list":
            if name is None or name == self.section:          # собственный список
                base, row = self.list_url, number or self.own_pk
            elif page_opens(user, SECTIONS[name]):
                base, row = reverse(SECTIONS[name]), number
            else:
                return self.list_url, ""
            url = (f"{base}?{query}" if query else base) + (f"#row-{row}" if row else "")
            return url, _format(parsed[:1])
        if card_value(name, number) == self.own:
            return self.list_url, ""
        url = reverse(CARDS[name], args=[number])
        if not _card_opens(user, url):
            return self.list_url, ""
        return url + query_for(_format(parsed[1:])), _format(parsed)

    @property
    def query(self):
        return query_for(self.value)

    def card_url(self, url_name, pk):
        return reverse(url_name, args=[pk]) + self.query
