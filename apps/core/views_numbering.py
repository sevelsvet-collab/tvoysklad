"""«Настройки → Нумерация документов» (п. 13, docs/organization-numbering-plan.md).

Только роль «Администратор» (и суперпользователь): остальным пункт меню не виден, адреса — 403.
Изменения — в два шага: «Проверить» показывает последствия без записи, «Применить» повторяет
расчёт под блокировкой ряда (apps/core/numbering.py). Отличается от показанного — ничего не
применяется, показывается новый предпросмотр. Каждое изменение — в журнале.

Здесь меняется автоматическая нумерация: режим и следующий номер новых документов. Номер
отдельного документа меняется в его карточке — туда можно вписать и меньший свободный номер.
Меньшее значение следующего номера — не ошибка, а частый вопрос: ответ — на той же странице,
рядом с таблицей, введённое остаётся в поле (_settings_page).
"""
from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from . import numbering, roles
from .models import NumberingChange, NumberingSetting, Organization
from .permissions import RoleRequiredMixin, role_required

ADMIN_ROLES = [roles.ROLE_ADMIN]
JOURNAL_SIZE = 30


def _series(request):
    series = numbering.SERIES.get(request.POST.get("doc_type") or request.GET.get("doc_type") or "invoice")
    if series is None:
        raise Http404("Вид документа не настраивается")
    return series


def _year(request, series):
    raw = request.POST.get("year") or request.GET.get("year") or ""
    years = numbering.years_of(series)
    try:
        year = int(raw)
    except ValueError:
        return timezone.localdate().year
    return year if year in years else timezone.localdate().year


def _settings_url(year):
    return f"{reverse('numbering_settings')}?year={year}"


class NumberingSettingsView(RoleRequiredMixin, TemplateView):
    allowed_roles = ADMIN_ROLES
    template_name = "core/numbering_settings.html"

    def get_context_data(self, **kwargs):
        series = numbering.SERIES["invoice"]
        return {**super().get_context_data(**kwargs), **_settings_context(series, _year(self.request, series))}


def _settings_context(series, year):
    setting = NumberingSetting.objects.filter(doc_type=series.doc_type).select_related("changed_by").first()
    info = numbering.overview(series, year)
    found = numbering.coincidences(series, year)
    return {
        "series": series, "year": year, "years": numbering.years_of(series), "setting": setting, "info": info,
        "mode_label": dict(NumberingSetting.MODE_CHOICES)[info["mode"]], "target_mode": (
            NumberingSetting.MODE_ORGANIZATION if info["shared"] else NumberingSetting.MODE_SHARED),
        "coincidences": len(found), "duplicates": numbering.duplicates(series, year),
        "other_series": numbering.OTHER_SERIES, "max_value": numbering.MAX_VALUE,
        "journal": NumberingChange.objects.select_related("user", "organization")[:JOURNAL_SIZE],
    }


def _settings_page(request, series, year, organization, value, text):
    """Страница настройки с пояснением: ничего не изменено, введённое значение — в том же поле."""
    return render(request, NumberingSettingsView.template_name, {
        **_settings_context(series, year), "notice": text, "entered_value": value,
        "entered_for": organization.pk if organization else None})


@require_POST
@role_required(*ADMIN_ROLES)
def numbering_mode(request):
    """Переключение режима: step=preview — последствия без записи; step=apply — применить, если
    состояние то же, что в показанном предпросмотре (digest)."""
    series = _series(request)
    year = _year(request, series)
    target = request.POST.get("mode", "")
    if target not in dict(NumberingSetting.MODE_CHOICES):
        messages.error(request, "Неизвестный режим нумерации — ничего не изменено")
        return redirect(_settings_url(year))
    if request.POST.get("step") == "apply":
        try:
            numbering.switch_mode(series, target, year, request.POST.get("digest", ""), request.user)
        except numbering.Stale as exc:
            return _mode_confirm(request, series, target, exc.args[0], stale=True)
        except numbering.Refused as exc:
            messages.error(request, str(exc))
            return redirect(_settings_url(year))
        label = dict(NumberingSetting.MODE_CHOICES)[target]
        messages.success(request, f"{series.plural}: нумерация — «{label}». Уже выданные номера не изменились; "
                                  "новые номера выдаются по новому режиму")
        return redirect(_settings_url(year))
    return _mode_confirm(request, series, target, numbering.mode_preview(series, target, year))


def _mode_confirm(request, series, target, preview, stale=False):
    return render(request, "core/numbering_confirm.html", {
        "action": "mode", "series": series, "preview": preview, "target": target, "stale": stale,
        "target_label": dict(NumberingSetting.MODE_CHOICES)[target],
        "current_label": dict(NumberingSetting.MODE_CHOICES)[numbering.current_mode(series.doc_type)],
        "shared": target == NumberingSetting.MODE_SHARED,
    })


@require_POST
@role_required(*ADMIN_ROLES)
def numbering_next(request):
    """Повышение следующего автоматического номера области (организации или общей) за год.
    step=preview — что изменится; step=apply — применить с проверкой под блокировкой ряда."""
    series = _series(request)
    year = _year(request, series)
    organization = None
    raw_org = request.POST.get("organization", "")
    if raw_org:
        organization = Organization.objects.filter(pk=raw_org if raw_org.isdigit() else 0).first()
        if organization is None:
            messages.error(request, "Организация не найдена — ничего не изменено")
            return redirect(_settings_url(year))
    raw = (request.POST.get("value") or "").strip()
    value = numbering.number_key(raw)[1] if raw else None
    mode = numbering.current_mode(series.doc_type)
    shared = mode == NumberingSetting.MODE_SHARED
    if shared != (organization is None):
        messages.error(request, "Режим нумерации изменился — проверьте настройку ещё раз; ничего не изменено")
        return redirect(_settings_url(year))
    if value is None or value < 1:
        return _settings_page(request, series, year, organization, raw[:64], (
            f"Следующий автоматический номер — целое число от 1 до {numbering.spaced(numbering.MAX_VALUE)}, "
            "например 00100. Номер с буквами можно вписать в карточке счёта. Ничего не изменено."))
    area = numbering.Area(series.doc_type, year, None if shared else organization.pk, shared)
    label = numbering.area_label(area, organization.name if organization else None)
    if request.POST.get("step") == "apply":
        try:
            current = numbering.raise_next(series, organization, year, value, request.user)
        except numbering.Refused as exc:
            return _settings_page(request, series, year, organization, raw[:64], str(exc))
        messages.success(request, f"{series.title} — {label}: следующий автоматический номер "
                                  f"{numbering.format_number(value)} (был {numbering.format_number(current)})")
        return redirect(_settings_url(year))
    current, stopped = numbering.next_or_reason(area)
    text = None
    if current is None:
        text = f"{series.title}: {stopped}. Следующий номер не изменён"
    elif value < int(current):
        text = numbering.lower_text(series, area, value, int(current))
    elif value == int(current):
        text = f"Следующий автоматический номер уже {current} — менять нечего."
    if text:
        return _settings_page(request, series, year, organization, raw[:64], text)
    return render(request, "core/numbering_confirm.html", {
        "action": "next", "series": series, "year": area.year, "label": label, "organization": organization,
        "value": value, "value_text": numbering.format_number(value), "current": current,
        "skipped_to": numbering.format_number(value - 1),
    })
