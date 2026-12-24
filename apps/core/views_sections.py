"""Раздел верхнего меню: какую вкладку открыть и личная настройка этого (apps/core/sections.py)."""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from . import sections


def _section(code):
    if code not in sections.SECTIONS:
        raise Http404("Раздел не найден")
    return code


@require_safe
@never_cache
@login_required
def section_home(request, code):
    """Переход в раздел: на выбранную, последнюю открытую или первую доступную вкладку. Ничего не
    записывает; права проверяет и страница списка."""
    tab = sections.target(request.user, _section(code))
    if tab is None:
        raise PermissionDenied("Недостаточно прав для этого раздела")
    return redirect(tab.url_name)


@require_POST
@login_required
def section_start(request, code):
    """Личная настройка «При открытии раздела»: код доступной вкладки или пусто — последняя открытая.
    Принимается только то, что сотруднику показано; меняет запись только его самого."""
    tabs = {tab.code for tab in sections.available(_section(code), sections.opener(request.user))}
    if not tabs:
        raise PermissionDenied("Недостаточно прав для этого раздела")
    start = request.POST.get("start", "")
    saved = start == "" or start in tabs
    if saved:
        sections.set_start(request.user, code, start)
    if "application/json" in request.headers.get("Accept", ""):
        return JsonResponse({"start": start} if saved else {"error": "Этот подраздел недоступен"},
                            status=200 if saved else 400)
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back = "section_home"
    return redirect(back) if back != "section_home" else redirect(back, code=code)
