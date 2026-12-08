"""Ссылки списков (apps/core/listing.py): страницы, сортировка по столбцу,
контрагент в строке документа."""
from django import template
from django.urls import reverse
from django.utils.html import format_html

from apps.core import return_to

register = template.Library()

ARIA_SORT = {"asc": "ascending", "desc": "descending"}


@register.simple_tag(takes_context=True)
def page_query(context, number):
    """?…&page=N. Запоминаемый список — его полное состояние (list_params), иначе —
    параметры текущего адреса, как прежде."""
    params = context.get("list_params")
    params = (params if params is not None else context["request"].GET).copy()
    params["page"] = str(number)
    return f"?{params.urlencode()}"


@register.simple_tag(takes_context=True)
def sort_link(context, key, label):
    """Заголовок столбца — ссылка «сортировать». Первый щелчок — по возрастанию
    (даты и суммы — по убыванию), повторный — в обратную сторону; страница — первая."""
    info = (context.get("list_sorts") or {}).get(key)
    if not info:
        return label
    icon = {"asc": "bi-caret-up-fill", "desc": "bi-caret-down-fill"}.get(info["dir"])
    return format_html(
        '<a href="{}" class="list-sort{}" title="{}">{}{}</a>', info["url"], " active" if icon else "",
        "Сортировать в обратном порядке" if icon else "Сортировать", label,
        format_html(' <i class="bi {}" aria-hidden="true"></i>', icon) if icon else "")


@register.simple_tag(takes_context=True)
def sort_aria(context, key):
    """aria-sort для заголовка столбца, по которому отсортирован список."""
    info = (context.get("list_sorts") or {}).get(key)
    direction = ARIA_SORT.get(info["dir"]) if info else None
    return format_html(' aria-sort="{}"', direction) if direction else ""


def _counterparty_opens(request):
    allowed = getattr(request, "_counterparty_opens", None)
    if allowed is None:
        allowed = request._counterparty_opens = return_to.page_opens(
            request.user, "counterparty_edit", needs_pk=True)
    return allowed


@register.simple_tag(takes_context=True)
def party_link(context, party, row_pk):
    """Наименование контрагента в строке списка документов. Есть доступ к карточке
    контрагента — ссылка; «Закрыть» карточки контрагента вернёт в этот список к строке
    row_pk. Нет доступа — просто текст."""
    if party is None:
        return ""
    request = context["request"]
    section = context.get("list_section")
    if not section or not _counterparty_opens(request):
        return party.name
    # фильтры списка — в адресе или ссылкой на сохранённые (return_to.list_tail)
    back = return_to.section_list_value(section, row_pk, context.get("list_back_tail", ""))
    url = reverse("counterparty_edit", args=[party.pk]) + return_to.query_for(back)
    return format_html('<a href="{}" class="list-party-link">{}</a>', url, party.name)
