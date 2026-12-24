"""Списки как в МойСклад: быстрый поиск, панель фильтров, пагинация снизу
и действия с отмеченными строками.

Представление объявляет, по каким полям искать, какие фильтры показать
и какие действия доступны для отмеченных строк. Шаблон выводит всё это
общими блоками partials/_list_toolbar.html и partials/_pagination.html.

Прежние параметры адреса (q, status, kind, type, per_page, page) работают
как раньше — старые ссылки и закладки не ломаются.

Запоминаемое состояние (list_section у представления — счета, отгрузки, платежи):
    • адрес списка — состояние вкладки: фильтры, поиск, сортировка (sort), размер
      (per_page) и номер страницы. Адрес с per_page — полное состояние: чего в нём
      нет, того нет (фильтр не задан, сортировка по умолчанию). Все ссылки списка
      (страницы, сортировка, фильтр, «Очистить», строки) несут per_page — поэтому
      вкладка не зависит от того, что пользователь делает в другой вкладке;
    • вид списка — фильтры, поиск, сортировка, размер страницы — запоминается для
      пользователя и раздела (core.ListPreference) при каждом показе списка с полным
      состоянием в адресе. Без per_page в адресе (меню, ссылка снаружи) список
      дополняется запомненным: фильтры и поиск — если в адресе нет ни одного,
      сортировка — если её нет; размер — запомненный. Если запомненное что-то
      добавило, список переадресует на полный адрес;
    • приоритет: явные параметры ссылки → место возврата карточки (back, тоже
      полный адрес) → запомненный вид → по умолчанию (без фильтров, сортировка
      default_sort, 20 строк);
    • размер страницы — 20 / 50 / 100, по умолчанию 20 (per_page_from); номер
      страницы за пределами — последняя, неверный — первая;
    • «Очистить» сбрасывает фильтры и поиск (и запомненные — следующий показ их
      запоминает пустыми), сортировка и размер страницы остаются;
    • ответ не кэшируется: «Назад» в браузере загружает список заново;
    • значение фильтра или поиска — до MAX_VALUE знаков (поля списка не дают ввести
      больше); такое состояние помещается и в запомненный вид, и в место возврата
      карточки: если фильтры не помещаются в адрес карточки, они хранятся на сервере
      (return_to.list_tail, core.ReturnContext).
Прокрутку и строку, откуда открыта карточка, восстанавливает static/js/list.js —
отдельно для каждого посещения списка в истории вкладки.
"""
from datetime import date
from urllib.parse import parse_qsl, urlencode

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import QueryDict
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.functional import cached_property

from . import return_to, sections
from .constants import DOC_STATUS_CHOICES
from .pagination import PageSizeMixin

# ---------- Запоминаемое состояние списка ----------

PER_PAGE_OPTIONS = (20, 50, 100)
PER_PAGE_DEFAULT = 20
SEARCH, SORT, SIZE, PAGE = "q", "sort", "per_page", "page"
MAX_VALUE = 200                 # как в адресе возврата (apps/core/return_to.py); maxlength полей списка


def per_page_from(raw):
    """Размер страницы: 20 / 50 / 100. Прежние значения (10, 25, 250, 500 из старых ссылок)
    — ближайший не меньший вариант, больше 100 — 100. Не число, ноль, отрицательное —
    None: размер по умолчанию."""
    raw = str(raw or "").strip()
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 9:
        return None
    value = int(raw)
    if value <= 0:
        return None
    return next((option for option in PER_PAGE_OPTIONS if value <= option), PER_PAGE_OPTIONS[-1])


def page_number(raw, num_pages):
    """Номер страницы: не число или меньше 1 — первая, за пределами — последняя."""
    raw = str(raw or "").strip()
    if raw == "last":
        return num_pages
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 9:
        return 1
    return min(max(int(raw), 1), num_pages)


class TextFilter:
    """Текстовое поле: «содержит» без учёта регистра."""

    kind = "text"

    def __init__(self, name, label, field=None, placeholder=""):
        self.name, self.label = name, label
        self.field = field or name
        self.placeholder = placeholder

    def raw(self, params):
        return params.get(self.name, "").strip()

    def apply(self, qs, params):
        value = self.raw(params)
        return qs.filter(**{f"{self.field}__icontains": value}) if value else qs

    def bind(self, params):
        value = self.raw(params)
        return {"f": self, "value": value, "active": bool(value)}


class ChoiceFilter(TextFilter):
    """Выпадающий список. choices — пары (значение, подпись) или функция,
    которая их возвращает (для справочников: организации, склады…)."""

    kind = "select"

    def __init__(self, name, label, field=None, choices=(), empty_label="Все", default="", apply=None):
        super().__init__(name, label, field)
        self._choices = choices
        self.empty_label = empty_label
        self.default = default
        self._apply = apply

    def choices(self):
        items = self._choices() if callable(self._choices) else self._choices
        return [(str(value), label) for value, label in items]

    def raw(self, params):
        return params.get(self.name, self.default).strip()

    def apply(self, qs, params):
        value = self.raw(params)
        if not value:
            return qs
        if self._apply:
            return self._apply(qs, value)
        if value not in dict(self.choices()):
            return qs  # постороннее значение из адресной строки — не фильтруем
        return qs.filter(**{self.field: value})

    def bind(self, params):
        value = self.raw(params)
        return {"f": self, "value": value, "choices": self.choices(),
                "active": value not in ("", self.default)}


class PeriodFilter(TextFilter):
    """Период «с — по»; в панели — быстрые ссылки: вчера, сегодня, неделя, месяц."""

    kind = "period"

    def __init__(self, name="date", label="Период", field="date"):
        super().__init__(name, label, field)

    @staticmethod
    def _date(raw):
        try:
            return date.fromisoformat(raw)
        except (TypeError, ValueError):
            return None

    def apply(self, qs, params):
        start = self._date(params.get(f"{self.name}_from", ""))
        end = self._date(params.get(f"{self.name}_to", ""))
        if start:
            qs = qs.filter(**{f"{self.field}__gte": start})
        if end:
            qs = qs.filter(**{f"{self.field}__lte": end})
        return qs

    def bind(self, params):
        start = params.get(f"{self.name}_from", "")
        end = params.get(f"{self.name}_to", "")
        return {"f": self, "from": start, "to": end,
                "active": bool(self._date(start) or self._date(end))}


# ---------- Справочники для фильтров ----------

def organizations():
    from .models import Organization

    return Organization.objects.filter(is_active=True).values_list("pk", "name")


def warehouses():
    from .models import Warehouse

    return Warehouse.objects.filter(is_active=True).values_list("pk", "name")


def document_filters(partner_field=None, partner_label="Контрагент", status_choices=DOC_STATUS_CHOICES,
                     warehouse_field="warehouse", warehouse_label="Склад"):
    """Типовой набор фильтров документа: период, контрагент, статус,
    организация, склад."""
    filters = [PeriodFilter()]
    if partner_field:
        filters.append(TextFilter("partner", partner_label, f"{partner_field}__name", placeholder="Наименование"))
    filters.append(ChoiceFilter("status", "Статус", choices=status_choices))
    filters.append(ChoiceFilter("organization", "Организация", "organization_id", organizations))
    if warehouse_field:
        filters.append(ChoiceFilter("warehouse", warehouse_label, f"{warehouse_field}_id", warehouses))
    return filters


def document_sort_fields(**columns):
    """Сортировка списка документа по столбцам: №, дата (по убыванию с первого щелчка),
    статус и columns: ключ → поле-ссылка (сортировка по наименованию), (поле,) — по самому
    полю, (поле, True) — по самому полю, первый щелчок по убыванию. При равенстве — по id."""
    fields = {"number": (("number", "id"), False), "date": (("date", "time", "id"), True)}
    for key, spec in columns.items():
        if isinstance(spec, str):
            fields[key] = ((f"{spec}__name", "id"), False)
        else:
            fields[key] = ((spec[0], "id"), bool(spec[1:] and spec[1]))
    fields["status"] = (("status", "id"), False)
    return fields


def delete_action(url_name, what="документы"):
    """Действие «Удалить» для отмеченных документов (с подтверждением)."""
    return {
        "label": "Удалить", "url": url_name, "icon": "bi-trash", "danger": True, "ok": "Удалить",
        "confirm": f"Удалить выбранные {what}? Проведённые сначала будут сняты с проведения. "
                   "Отменить удаление нельзя.",
    }


class FilteredListMixin(PageSizeMixin):
    """Поиск, фильтры и массовые действия для ListView.

    get_queryset представления возвращает self.filter_queryset(базовый_qs).
    list_section — запоминаемое состояние списка (описание в начале модуля).
    """

    search_fields = ()
    list_filters = ()
    # [{"label", "url" (имя маршрута), "kwargs", "confirm", "danger", "icon",
    #   "single" — только для одной отмеченной строки, "back" — передать место возврата в этот список,
    #   "dialog" — id окна: действие открывает его, а не отправляет список}]
    bulk_actions = ()
    keep_params = ()         # параметры, которые не сбрасывает «Очистить» (например, группа товаров)
    search_placeholder = "Поиск"
    list_section = None      # код раздела (return_to.SECTIONS): запоминаемое состояние списка
    sort_fields = {}         # ключ → (поля order_by по возрастанию, первый щелчок — по убыванию)
    default_sort = ""        # «-date»: ключ и направление по умолчанию

    def get_list_filters(self):
        return list(self.list_filters)

    # ----- запоминаемое состояние

    def state_filter_keys(self):
        """Параметры адреса, которые задают отбор: фильтры и поиск."""
        keys = []
        for flt in self.get_list_filters():
            keys += [f"{flt.name}_from", f"{flt.name}_to"] if isinstance(flt, PeriodFilter) else [flt.name]
        return keys + [SEARCH]

    def _valid_sort(self, raw):
        raw = str(raw or "").strip()
        key = raw[1:] if raw.startswith("-") else raw
        return raw if key in self.sort_fields else None

    @cached_property
    def _saved_list(self):
        """Запомненный вид списка (строка параметров) или None."""
        from .models import ListPreference

        return (ListPreference.objects.filter(user=self.request.user, section=self.list_section)
                .values_list("query", flat=True).first())

    @cached_property
    def list_state(self):
        params = self.request.GET
        keys = self.state_filter_keys()
        explicit = SIZE in params
        saved = {} if explicit else dict(parse_qsl(self._saved_list or ""))
        from_saved = False
        if explicit or any(key in params for key in keys):
            source = params
        else:
            source = saved
            from_saved = any(saved.get(key) for key in keys)
        filters = [(key, value) for key in keys
                   if (value := str(source.get(key, "")).strip()) and len(value) <= MAX_VALUE]
        sort = self._valid_sort(params.get(SORT))
        if sort is None and not explicit:
            sort = self._valid_sort(saved.get(SORT))
            from_saved = from_saved or (sort is not None and sort != self.default_sort)
        per_page = per_page_from(params.get(SIZE) if explicit else saved.get(SIZE))
        from_saved = from_saved or (not explicit and per_page not in (None, PER_PAGE_DEFAULT))
        return {"filters": filters, "sort": sort or self.default_sort, "per_page": per_page or PER_PAGE_DEFAULT,
                "explicit": explicit, "from_saved": from_saved}

    def state_pairs(self, page=None, sort=None, saved=False):
        """Параметры адреса списка: полное состояние (saved=True — для запоминания: без
        номера страницы, без значений по умолчанию)."""
        state = self.list_state
        pairs = list(state["filters"])
        sort = sort or state["sort"]
        if sort != self.default_sort:
            pairs.append((SORT, sort))
        if not saved or state["per_page"] != PER_PAGE_DEFAULT:
            pairs.append((SIZE, str(state["per_page"])))
        if not saved:
            pairs += [(key, self.request.GET[key]) for key in self.keep_params if self.request.GET.get(key)]
            if page and page > 1:
                pairs.append((PAGE, str(page)))
        return pairs

    def state_query(self, **kwargs):
        return urlencode(self.state_pairs(**kwargs))

    def _filter_params(self):
        if not self.list_section:
            return self.request.GET
        params = QueryDict(mutable=True)
        for key, value in self.list_state["filters"]:
            params[key] = value
        return params

    def _remember_list(self):
        from .models import ListPreference

        query = self.state_query(saved=True)
        current = self._saved_list
        # длиннее предела — только адрес, который рабочий сервер не пропускает (ListPreference.MAX_QUERY)
        if len(query) > ListPreference.MAX_QUERY or current == query or (current is None and not query):
            return
        try:
            with transaction.atomic():
                ListPreference.objects.update_or_create(user=self.request.user, section=self.list_section,
                                                        defaults={"query": query})
        except IntegrityError:
            pass    # одновременно записала другая вкладка; вид запомнится при следующем показе

    def get(self, request, *args, **kwargs):
        if self.list_section and self.list_state["from_saved"]:
            raw = request.GET.get(PAGE, "")
            page = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else None
            return redirect(f"{request.path}?{self.state_query(page=page)}")
        response = super().get(request, *args, **kwargs)
        if self.list_section:
            add_never_cache_headers(response)       # «Назад» показывает текущие данные, не копию
            if self.list_state["explicit"]:
                self._remember_list()
        sections.remember_visit(request, response)      # последняя открытая вкладка раздела меню
        return response

    def get_paginate_by(self, queryset):
        if self.list_section:
            return self.list_state["per_page"]
        return super().get_paginate_by(queryset)

    def paginate_queryset(self, queryset, page_size):
        if not self.list_section:
            return super().paginate_queryset(queryset, page_size)
        paginator = self.get_paginator(queryset, page_size, orphans=self.get_paginate_orphans(),
                                       allow_empty_first_page=self.get_allow_empty())
        page = paginator.page(page_number(self.request.GET.get(PAGE), paginator.num_pages))
        return paginator, page, page.object_list, page.has_other_pages()

    # ----- отбор

    def filter_queryset(self, qs):
        params = self._filter_params()
        q = params.get("q", "").strip()
        if q and self.search_fields:
            cond = Q()
            for field in self.search_fields:
                cond |= Q(**{f"{field}__icontains": q})
            qs = qs.filter(cond)
        for flt in self.get_list_filters():
            qs = flt.apply(qs, params)
        if self.list_section and self.sort_fields:
            sort = self.list_state["sort"]
            fields, _ = self.sort_fields[sort.lstrip("-")]
            qs = qs.order_by(*[f"-{field}" if sort.startswith("-") else field for field in fields])
        return qs

    def sort_links(self):
        """Столбец → {"url": ссылка «сортировать», "dir": "asc" | "desc" | ""} — для заголовков."""
        current = self.list_state["sort"]
        links = {}
        for key, (_, first_desc) in self.sort_fields.items():
            if current.lstrip("-") == key:
                direction = "desc" if current.startswith("-") else "asc"
                target = key if direction == "desc" else f"-{key}"
            else:
                direction, target = "", f"-{key}" if first_desc else key
            links[key] = {"url": f"?{self.state_query(sort=target)}", "dir": direction}
        return links

    def get_bulk_actions(self, back=None):
        back = return_to.query_for(back if back is not None else return_to.list_value(self.request))
        return [{**a, "url": reverse(a["url"], kwargs=a.get("kwargs")) + (back if a.get("back") else "")}
                for a in self.bulk_actions]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self._filter_params()
        bound = [flt.bind(params) for flt in self.get_list_filters()]
        back = None
        if self.list_section:
            page_obj = ctx.get("page_obj")
            query = self.state_query(page=page_obj.number if page_obj else None)
            # фильтры в адресе карточки или, если не помещаются, ссылка на них (return_to.list_tail)
            tail = return_to.list_tail(self.request.user, query)
            back = return_to.own_list_value(tail)
            filter_keys = set(self.state_filter_keys())
            pairs = self.state_pairs()
            list_params = QueryDict(mutable=True)
            for key, value in pairs:
                list_params[key] = value
            ctx.update({
                "list_section": self.list_section,
                "list_query": query,                  # адрес этого списка — ключ прокрутки (list.js)
                "list_params": list_params,           # состояние без номера страницы — ссылки страниц
                "list_hidden": [pair for pair in pairs if pair[0] not in filter_keys],  # в форме фильтра
                "back_from_list": back,               # карточка из строки закроется в этот список
                "list_back_tail": tail,               # то же для карточки контрагента (list_nav.party_link)
                "list_max_value": MAX_VALUE,          # maxlength поиска и текстовых фильтров
                "per_page_options": PER_PAGE_OPTIONS,
                "list_sorts": self.sort_links(),
                "list_search": params.get(SEARCH, ""),
                # «Очистить»: без фильтров и поиска, сортировка и размер страницы — прежние
                "reset_query": urlencode([pair for pair in pairs if pair[0] not in filter_keys]),
            })
        ctx.update({
            "list_filters": bound,
            "filters_active": sum(1 for b in bound if b["active"]),
            "bulk_actions": self.get_bulk_actions(back),
            "search_placeholder": self.search_placeholder,
            "keep_query": urlencode({k: params[k] for k in self.keep_params if params.get(k)}),
        })
        return ctx
