"""Куда вернуться по кнопке «Закрыть» карточки документа.

Место возврата передаётся в адресе самой карточки — параметром back. У каждой
вкладки свой адрес, поэтому две вкладки не перезаписывают друг другу место
возврата. Сессия, история браузера и заголовок Referer не используются.

Значение back — не адрес, а ссылка из явного списка. Шаг — одно из:
    list[?<фильтры>]                собственный список карточки — с фильтрами и страницей;
    list:<раздел>[@<id>][?<фильтры>] список раздела из SECTIONS; @<id> — строка, откуда
                                    открыта карточка (к ней список прокрутит);
    list@<id>[?<фильтры>]            собственный список и строка;
    list…~<ссылка>                  то же, но фильтры не поместились в адрес (длиннее
                                    MAX_INLINE): они на сервере, в core.ReturnContext
                                    пользователя, в адресе — только ссылка на них;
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

Фильтры в адресе — до MAX_INLINE знаков: цепочка из трёх шагов тогда не длиннее
MAX_RAW, и адрес карточки проходит рабочий сервер (строка запроса gunicorn — до 4094
байт). Длиннее — например, поиск и отбор по контрагенту по 200 букв кириллицей —
фильтры сохраняются на сервере целиком (store_context), в адресе — ~<ссылка>. Ссылка
действует только для своего пользователя; запись не меняется, поэтому вкладки друг
другу не мешают. Ссылки нет (чужая, удалена за давностью, неверная) — «Закрыть» ведёт
в список раздела без этих фильтров, то есть в запомненный вид, к той же строке.

Действие, начатое из карточки (платёж или отгрузка из счёта, копия счёта), передаёт
новой карточке цепочку «в эту карточку, а из неё — по её месту возврата» (nest):
«Закрыть» созданного документа ведёт в исходную карточку, её «Закрыть» — в исходный
список с теми же фильтрами, страницей и строкой.

Контекст только навигационный: в форму он не попадает и документ не меняет.
Обычное открытие карточки (без back) возвращает в список.
"""
import hashlib
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode

from django.db import IntegrityError, transaction
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone

PARAM = "back"
LIST = "list"
SEP = ";"
MAX_STEPS = 3
# вид → маршрут карточки, куда можно вернуться
CARDS = {"invoice": "invoice_edit", "shipment": "shipment_edit", "payment": "payment_edit"}
# раздел → маршрут списка, куда можно вернуться из другой карточки (контрагента)
SECTIONS = {"invoices": "invoice_list", "shipments": "shipment_list", "payments": "payment_list"}
# вид карточки → (маршрут её списка, раздел) — место возврата карточки в действиях из неё
CARD_LISTS = {"invoice": ("invoice_list", "invoices"), "shipment": ("shipment_list", "shipments"),
              "payment": ("payment_list", "payments")}
LIST_KEY = re.compile(r"^[a-z_]{1,32}$")
LIST_DROP = {"next", PARAM}                     # не переносим в адрес списка
MAX_RAW = 1500                                  # кириллица в фильтрах занимает по 6 знаков на букву
# фильтры длиннее — на сервере (ReturnContext). Запас — на два шага-карточки и голову шага
# списка: «shipment:<12 цифр>;» дважды и «list:shipments@<12 цифр>» — цепочка не длиннее MAX_RAW
MAX_INLINE = MAX_RAW - 2 * len("shipment:999999999999;") - len("list:shipments@999999999999?")
KEEP_CONTEXTS = 200                             # сохранённых контекстов у пользователя — не больше
CONTEXT_DAYS = 30                               # неиспользуемые дольше — удаляются
_REF = r"[A-Za-z0-9_-]{16,32}"
_LIST_STEP = re.compile(r"^list(?::(?P<section>[a-z_]{1,32}))?(?:@(?P<row>[0-9]{1,12}))?"
                        r"(?:\?(?P<query>.*)|~(?P<ref>" + _REF + r"))?$", re.S | re.A)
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
    """Значение back для ссылок из списка без запоминаемого состояния: list или
    list?<текущие фильтры> (длинное — просто list)."""
    query = clean_list_query(request.GET.urlencode())
    return f"{LIST}?{query}" if query and len(query) <= MAX_INLINE else LIST


# ---------- Фильтры, которые не помещаются в адрес ----------

def _digest(query):
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


def store_context(user, query):
    """Ссылка на сохранённое состояние списка пользователя (core.ReturnContext).
    То же состояние — та же ссылка. None — состояние длиннее предела хранения (такой
    список рабочий сервер не показывает: строка запроса длиннее его предела)."""
    from .models import ReturnContext

    if not query or len(query) > ReturnContext.MAX_QUERY or not getattr(user, "is_authenticated", False):
        return None
    digest, now = _digest(query), timezone.now()
    found = ReturnContext.objects.filter(user=user, digest=digest).values_list("pk", "token", "used_at").first()
    if found:
        if found[2] < now - timedelta(hours=1):
            ReturnContext.objects.filter(pk=found[0]).update(used_at=now)
        return found[1]
    try:
        with transaction.atomic():
            token = ReturnContext.objects.create(user=user, token=secrets.token_urlsafe(16), digest=digest,
                                                 query=query, used_at=now).token
    except IntegrityError:          # то же состояние только что записала другая вкладка
        return ReturnContext.objects.filter(user=user, digest=digest).values_list("token", flat=True).first()
    mine = ReturnContext.objects.filter(user=user)
    mine.filter(used_at__lt=now - timedelta(days=CONTEXT_DAYS)).delete()
    stale = list(mine.order_by("-used_at", "-pk").values_list("pk", flat=True)[KEEP_CONTEXTS:])
    if stale:
        ReturnContext.objects.filter(pk__in=stale).delete()
    return token


def load_context(user, ref):
    """Состояние списка по ссылке — только своей; нет — None."""
    from .models import ReturnContext

    if not getattr(user, "is_authenticated", False):
        return None
    found = ReturnContext.objects.filter(user=user, token=ref).values_list("pk", "query", "used_at").first()
    if not found:
        return None
    now = timezone.now()
    if found[2] < now - timedelta(hours=1):
        ReturnContext.objects.filter(pk=found[0]).update(used_at=now)
    return clean_list_query(found[1])


def list_tail(user, query):
    """Хвост шага списка: ?<фильтры> — если помещаются в адрес, ~<ссылка> — если длиннее
    (сохраняются на сервере целиком), пусто — фильтров нет или их не сохранить."""
    query = clean_list_query(query)
    if not query:
        return ""
    if len(query) <= MAX_INLINE:
        return f"?{query}"
    ref = store_context(user, query)
    return f"~{ref}" if ref else ""


def own_list_value(tail):
    """list?<фильтры> или list~<ссылка> — возврат в собственный список карточки (tail — list_tail)."""
    return LIST + tail


def section_list_value(section, row, tail):
    """list:<раздел>@<строка>[хвост] — из строки списка в карточку другого вида (контрагента)."""
    assert section in SECTIONS
    return f"{LIST}:{section}@{int(row)}{tail}"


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
            if match["ref"]:
                tail = f"~{match['ref']}"
            else:
                query = clean_list_query(match["query"] or "")
                tail = f"?{query}" if query else ""
            parsed.append(("list", section, int(match["row"]) if match["row"] else None, tail))
            continue
        match = _CARD_STEP.match(step)
        if match and match["kind"] in CARDS:
            parsed.append(("card", match["kind"], int(match["pk"]), ""))
            continue
        return None
    return parsed


def _format(parsed):
    out = []
    for kind, name, number, tail in parsed:
        if kind == "list":
            out.append(LIST + (f":{name}" if name else "") + (f"@{number}" if number else "") + tail)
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


def card_or_list(user, kind, pk, list_url_name, query=""):
    """Карточка документа (query — её место возврата), если пользователь может её открыть,
    иначе список — куда вести после отказа операции, начатой из карточки."""
    url = reverse(CARDS[kind], args=[int(pk)])
    return url + query if _card_opens(user, url) else reverse(list_url_name)


def card_return(request, kind, pk):
    """Место возврата карточки kind:pk — из адреса запроса действия, начатого в ней
    (кнопки карточки несут её ?back=…). Значение проверено как у самой карточки."""
    list_url_name, section = CARD_LISTS[kind]
    return ReturnTo(request, list_url_name, own=(kind, pk), section=section)


def created_from(request, kind, pk):
    """Значение back для документа, созданного из карточки kind:pk: «в эту карточку,
    а из неё — по её месту возврата» (платёж или отгрузка из счёта, копия счёта)."""
    return nest(kind, pk, card_return(request, kind, pk).value)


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
        self.stale = False          # фильтры по ссылке не найдены — возврат без них
        raw = (request.GET.get(PARAM) or "").strip()
        if len(raw) > MAX_RAW:
            head = raw.split(SEP, 1)[0]
            raw = LIST if raw.startswith(LIST + "?") else (head if _CARD_STEP.match(head) else "")
        self.url, self.value = self._resolve(request.user, raw)

    def _resolve(self, user, raw):
        parsed = _parse(raw) if raw else None
        if not parsed:
            return self.list_url, ""
        kind, name, number, tail = parsed[0]
        if kind == "list":
            if name is None or name == self.section:          # собственный список
                base, row = self.list_url, number or self.own_pk
            elif page_opens(user, SECTIONS[name]):
                base, row = reverse(SECTIONS[name]), number
            else:
                return self.list_url, ""
            query = tail[1:]
            if tail.startswith("~"):
                query = load_context(user, query)
                if query is None:                               # ссылки нет — список без этих фильтров
                    self.stale = True
                    parsed = [(kind, name, number, "")]
                    query = ""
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
