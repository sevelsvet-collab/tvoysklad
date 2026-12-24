from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import ProtectedError, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils.cache import add_never_cache_headers
from django.utils.functional import cached_property
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import CreateView, ListView, UpdateView

from apps.core import line_rules, numbering, return_to, roles, submit_once
from apps.core.based_on import create_based_on, create_return
from apps.core.bulk import InvalidIds, bulk_delete_view, parse_ids, refuse_ids, selected_ids
from apps.core.document_edit import LineDocumentMixin
from apps.core.listing import FilteredListMixin, delete_action, document_filters, document_sort_fields
from apps.core.models import SubmitToken
from apps.core.permissions import RoleRequiredMixin, role_required
from apps.core.protection import concurrent_reason, protected_reason
from apps.documents import archive
from apps.finance.debt import invoice_debt
from apps.inventory.services import StockError

from . import invoice_copy, invoice_from_shipment, invoice_links
from .forms import (
    CustomerReturnForm,
    CustomerReturnLineFormSet,
    InvoiceCopyForm,
    InvoiceCopyLineFormSet,
    InvoiceForm,
    InvoiceLineFormSet,
    ShipmentForm,
    ShipmentLineFormSet,
    Torg12BasisForm,
)
from .models import CustomerReturn, CustomerReturnLine, Invoice, Shipment, ShipmentLine
from .torg12_details import Torg12Section

SALES_ROLES = [roles.ROLE_ADMIN, roles.ROLE_MANAGER]
SHIP_ROLES = [roles.ROLE_ADMIN, roles.ROLE_MANAGER, roles.ROLE_STOREKEEPER]


# ---------- Счета покупателям ----------

class InvoiceListView(FilteredListMixin, RoleRequiredMixin, ListView):
    # список — тем же ролям, что открывают карточку (apps/core/tests_list_print_roles.py)
    allowed_roles = SALES_ROLES
    model = Invoice
    template_name = "sales/invoice_list.html"
    context_object_name = "invoices"
    search_fields = ("number", "customer__name", "comment")
    search_placeholder = "Номер, покупатель или комментарий"
    list_filters = document_filters("customer", "Покупатель", status_choices=Invoice.STATUS_CHOICES)
    bulk_actions = [
        {"label": "Копировать", "url": "invoice_copy_selected", "icon": "bi-files", "single": True, "back": True},
        archive.INVOICES.action(),
        delete_action("invoice_bulk_delete", "счета"),
    ]
    extra_context = {"archive": archive.INVOICES}        # окно «Скачать PDF (ZIP)»
    # запоминаемое состояние списка и сортировка по столбцам (apps/core/listing.py)
    list_section = "invoices"
    sort_fields = document_sort_fields(customer="customer", organization="organization", warehouse="warehouse")
    default_sort = "-date"

    def get_queryset(self):
        qs = Invoice.objects.select_related("customer", "warehouse", "organization").prefetch_related(
            "lines", "shipments__lines")
        return self.filter_queryset(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        _zero = Decimal("0")
        totals = {inv.pk: sum((line.total for line in inv.lines.all()), _zero) for inv in ctx["invoices"]}
        debts = invoice_debt(ctx["invoices"], totals)       # тот же расчёт, что у карточки, QR-кода и платежа
        for inv in ctx["invoices"]:
            total, inv.row_debt = totals[inv.pk], debts[inv.pk]
            shipped = sum(
                sum((line.total for line in s.lines.all()), _zero)
                for s in inv.shipments.all() if s.status == "posted"
            )
            inv.row_total = total
            inv.row_shipped = shipped
            inv.row_unpaid = inv.row_debt.left
            inv.row_paid_pct = inv.row_debt.percent
            inv.row_shipped_pct = int(min(100, float(shipped / total * 100))) if total > 0 else 0
        return ctx


def invoice_return_to(request, pk=None):
    """Куда ведёт «Закрыть» счёта (apps/core/return_to.py); pk — сам открытый счёт."""
    return return_to.ReturnTo(request, "invoice_list", own=("invoice", pk) if pk else None, section="invoices")


def shipment_return_to(request, pk=None):
    """Куда ведёт «Закрыть» отгрузки (apps/core/return_to.py); pk — сама открытая отгрузка."""
    return return_to.ReturnTo(request, "shipment_list", own=("shipment", pk) if pk else None, section="shipments")


class ReturnToMixin:
    """Карточка документа с местом возврата: «Закрыть», сохранение и действия остаются
    в той же цепочке возврата; «Перейти в карточку контрагента» вернётся в документ."""

    card_kind = card_url_name = None

    def make_return_to(self):
        raise NotImplementedError

    @cached_property
    def return_to(self):
        return self.make_return_to()

    def get_edit_url(self):
        # после сохранения остаёмся на карточке с тем же местом возврата
        return self.return_to.card_url(self.card_url_name, self.object.pk)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["close_url"] = self.return_to.url
        ctx["return_query"] = self.return_to.query        # для «Провести», «Снять», «Удалить»
        saved = self.object.pk if self.object is not None and self.object.pk else None
        ctx["counterparty_open"] = return_to.counterparty_open(
            self.request.user, (self.card_kind, saved) if saved else None, self.return_to.value)
        return ctx


class InvoiceEditBase(RoleRequiredMixin, ReturnToMixin, LineDocumentMixin):
    allowed_roles = SALES_ROLES
    model = Invoice
    form_class = InvoiceForm
    formset_class = InvoiceLineFormSet
    template_name = "sales/invoice_form.html"
    card_kind, card_url_name = "invoice", "invoice_edit"

    def make_return_to(self):
        return invoice_return_to(self.request, self.kwargs.get("pk"))

    def get_success_url(self):
        return reverse("invoice_list")

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.number_user = self.request.user
        return form

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        form = ctx["form"]
        ctx["number_preview"] = self.suggest_number(form) or self.number_preview(form)
        return ctx

    def suggest_number(self, form):
        """Предложенный номер — в поле новой карточки и вместо прежнего предложенного, если форма
        не сохранилась из-за другого поля. Не резервируется. Возвращает подсказку, только когда
        предложить нечего: ряд исчерпан или остановлен."""
        if form.is_bound:
            if not form.number_automatic:
                return None
            data = getattr(form, "cleaned_data", {})
            organization, day = data.get("organization"), data.get("date")
        else:
            if form.instance.pk:
                return None
            organization, day = (form.get_initial_for_field(form.fields[name], name) for name in ("organization", "date"))
        offered = numbering.suggestion(Invoice(), organization, day)
        if offered is None:             # организация или дата не выбраны — подберётся после выбора
            form.show_number(form.data.get(form.NUMBER_SUGGESTED, "") if form.is_bound else "")
            return None
        form.show_number(offered["number"])
        return None if offered["number"] else {**offered, "css": NUMBER_PREVIEW_CLASS["stopped"]}

    def number_preview(self, form):
        """Подсказка о номере на странице после неудачного сохранения — сразу в разметке, без фонового
        запроса (static/js/number-preview.js запрашивает её только после правки поля). Не выводится,
        если причина у самого номера уже показана: номер занят или не принят."""
        if form is None or not form.is_bound or getattr(form, "number_conflict", None) or form.has_error("number"):
            return None
        if form.number_automatic:
            return None
        data = getattr(form, "cleaned_data", {})
        pk = self.object.pk if self.object is not None else None
        stored = Invoice.objects.filter(pk=pk).first() if pk else None     # форма уже переписала self.object
        result = numbering.manual_preview(stored or Invoice(), data.get("number", ""), data.get("organization"),
                                          data.get("date"))
        if result:
            result["css"] = NUMBER_PREVIEW_CLASS.get(result["kind"], "text-muted")
        return result


class InvoiceCreateView(InvoiceEditBase, CreateView):
    """Новый счёт. Повторная отправка уже сохранённой формы ведёт на созданный счёт — и когда номер
    вписан вручную: повтор узнаётся до проверки полей, иначе номер этого же счёта был бы «занят»."""

    def post(self, request, *args, **kwargs):
        repeated = self.repeated_submit()
        if repeated:
            return repeated
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            # не сохранился — возможно, пока шла проверка, завершилась первая отправка этой же формы
            return self.repeated_submit() or response
        return response

    def repeated_submit(self):
        done = submit_once.done(self.request)
        if done is None or not done.url:
            return None
        match = resolve(done.url.split("?")[0])
        if match.url_name == "invoice_edit" and not Invoice.objects.filter(pk=match.kwargs["pk"]).exists():
            messages.error(self.request, "Счёт, сохранённый из этой формы, уже удалён — новый не создан. "
                                         "Чтобы создать ещё один, откройте новый счёт")
            return redirect(self.return_to.url)
        return redirect(done.url)


class InvoiceCopyView(InvoiceCreateView):
    """Форма нового счёта, заполненная сохранёнными данными исходного (apps/sales/invoice_copy.py).

    Открытие ничего не записывает. Первое сохранение создаёт черновик — без проведения,
    какой бы кнопкой форму ни отправили. Одна открытая форма — один счёт: ключ формы
    забирается в одной транзакции с созданием, повтор ведёт к созданной копии.
    Исходный счёт в адресе — source_pk, а не pk: CreateView не примет его за
    редактируемый объект."""

    form_class = InvoiceCopyForm
    formset_class = InvoiceCopyLineFormSet
    http_method_names = ["get", "head", "options", "post"]
    copy_token = None           # имя токена проверенного ключа формы
    keep_key = False            # ключ действителен: после ошибки заполнения остаётся в форме

    @cached_property
    def source(self):
        return (Invoice.objects.select_related("organization", "warehouse", "customer")
                .filter(pk=self.kwargs["source_pk"]).first())

    @cached_property
    def source_lines(self):
        return invoice_copy.source_lines(self.source)

    def get(self, request, *args, **kwargs):
        if self.source is None:
            messages.error(request, "Копировать нечего: исходный счёт не найден — возможно, он удалён")
            return redirect(self.return_to.url)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        try:
            self.copy_token, stale = invoice_copy.read_key(
                request.POST.get(submit_once.FIELD), request.user, self.kwargs["source_pk"])
        except invoice_copy.CopyKeyError as exc:
            return self._refuse(str(exc))
        # Повтор узнаём до проверки полей: номер уже созданной копии для неё «занят»
        repeated = self._already_saved()
        if repeated:
            return repeated
        if stale:
            return self._refuse("Счёт не сохранён: форма открыта больше суток назад. "
                                "Проверьте данные и нажмите «Сохранить» ещё раз.")
        self.keep_key = True
        if self.source is None:
            return self._refuse("Счёт не сохранён: исходный счёт удалён, копировать больше нечего. "
                                "Создайте обычный новый счёт.")
        response = super().post(request, *args, **kwargs)
        if response.status_code == 200:
            # Форма не прошла проверку. Одновременный повтор мог завершиться, пока она шла
            # (например, занял введённый номер) — тогда это не ошибка, а уже сохранённая копия.
            return self._already_saved() or response
        return response

    def _refuse(self, text):
        self.object = None
        form = self.get_form()
        form.is_valid()
        form.add_error(None, text)
        return self.form_invalid(form)

    # ----- заполнение формы

    def get_initial(self):
        return {} if self.request.method == "POST" else invoice_copy.header_values(self.source)

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        if not form.is_bound and form.initial["customer"] is not None:
            form.instance.customer = form.initial["customer"]       # название — сразу в странице
        return form

    def get_formset(self, data=None):
        if self.request.method == "POST":
            return super().get_formset(self.request.POST)
        formset = self.formset_class(prefix=self.formset_prefix, initial=invoice_copy.line_values(self.source_lines))
        formset.extra = len(self.source_lines)
        formset.max_num = max(formset.max_num, formset.extra)       # строки не обрезаются
        for form, line in zip(formset.forms, self.source_lines, strict=True):
            form.instance.product = line.product                    # ссылка на товар вместо поля поиска
        return formset

    def _document_organization(self):
        organization = super()._document_organization()
        if organization is None and self.source is not None and self.source.organization.is_active:
            return self.source.organization
        return organization

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["draft_only"] = True
        ctx["copy_source"] = self.source
        if self.request.method != "POST":
            ctx["copy_problems"] = invoice_copy.problems(self.source, self.source_lines)
        return ctx

    # ----- одна форма — один счёт

    def new_submit_token(self):
        if self.keep_key:
            return self.request.POST[submit_once.FIELD]
        return invoice_copy.issue_key(self.request.user, self.kwargs["source_pk"])

    def claim_submit(self):
        claimed, done = submit_once.claim_token(self.copy_token)
        return None if claimed else self._repeated(done)

    def remember_submit(self, url):
        # без места возврата: повтор пришлёт своё, а длина адреса в записи ограничена
        submit_once.remember_token(self.copy_token, reverse("invoice_edit", args=[self.object.pk]))

    def posts_on_save(self):
        return False

    def _already_saved(self):
        done = SubmitToken.objects.filter(token=self.copy_token).first()
        return self._repeated(done) if done else None

    def _repeated(self, done):
        """Повтор сохранённой формы: ведём к созданной копии, ничего в ней не меняя."""
        try:
            match = resolve(done.url) if done and done.url else None
        except Resolver404:
            match = None
        copy = None
        if match and match.url_name == "invoice_edit":
            copy = Invoice.objects.filter(pk=match.kwargs["pk"]).first()
        if copy is None:
            messages.error(self.request, "Копия, сохранённая из этой формы, уже удалена — новая не создана. "
                                         "Чтобы сделать ещё одну, нажмите «Копировать» заново")
            return redirect(self.return_to.url)
        messages.info(self.request, f"Эта копия уже сохранена: {copy}. Новый счёт не создан, "
                                    "повторно отправленные данные не применены")
        return redirect(self.return_to.card_url("invoice_edit", copy.pk))


class InvoiceUpdateView(InvoiceEditBase, UpdateView):
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Ключи кнопок «Входящий платёж» и «Приходный ордер»: каждое открытие страницы —
        # новые ключи, повтор одного нажатия не создаст второй платёж (finance/payment_keys.py)
        from apps.finance import payment_keys
        from apps.finance.models import Account

        if self.object is not None and self.object.pk:
            ctx["unpost_warning"] = line_rules.repost_warning(self.object)
            # «Закрыть» в копии вернёт в этот счёт, а из него — по месту возврата счёта
            ctx["copy_url"] = (reverse("invoice_copy", args=[self.object.pk]) + return_to.query_for(
                return_to.nest("invoice", self.object.pk, self.return_to.value)))
            ctx["payment_keys"] = {
                "bank": payment_keys.issue(self.request.user, self.object, Account.KIND_BANK),
                "cash": payment_keys.issue(self.request.user, self.object, Account.KIND_CASH),
            }
            # состояние расчётов — из базы, а не из присланной формы: одно для карточки, QR-кода и платежа
            stored = Invoice.objects.get(pk=self.object.pk) if self.request.method == "POST" else self.object
            ctx["debt"] = debt = stored.debt
            # какая сумма будет в QR-коде печатного счёта и почему его может не быть
            from apps.documents.views import qr_state

            ctx["qr"] = qr_state(stored, debt)
            if debt.unknown:            # сумму подставить нельзя: обычная форма платежа, сумму вводит сотрудник
                ctx["manual_payment_url"] = (reverse("payment_create_in") + return_to.query_for(return_to.nest(
                    "invoice", self.object.pk, self.return_to.value)) + f"&invoice={self.object.pk}")
        return ctx


@require_POST
@role_required(*SALES_ROLES)
def invoice_copy_selected(request):
    """«Копировать» в списке: ровно один отмеченный счёт → та же форма копии, что из карточки.
    Ничего не записывает; место возврата — список с фильтрами и страницей."""
    back = invoice_return_to(request)
    ids = request.POST.getlist("ids")
    if len(ids) != 1:
        messages.error(request, f"Для копирования отметьте один счёт — сейчас отмечено: {len(ids)}")
        return redirect(back.url)
    try:
        source = Invoice.objects.filter(pk__in=parse_ids(Invoice, ids)).first()
    except InvalidIds:
        source = None
    if source is None:
        messages.error(request, "Копировать нечего: отмеченный счёт не найден — возможно, он удалён")
        return redirect(back.url)
    return redirect(reverse("invoice_copy", args=[source.pk]) + return_to.query_for(back.value or return_to.LIST))


def lines_anchor(exc):
    """Отказ из-за позиций: карточка открывается сразу на их таблице (static/js/doc-lines.js)."""
    return "#doc-lines" if isinstance(exc, line_rules.LinesRefused) else ""


# оформление подсказки — как в static/js/number-preview.js (STYLE)
NUMBER_PREVIEW_CLASS = {"exhaust": "text-warning-emphasis", "stopped": "text-warning-emphasis",
                        "used": "text-warning-emphasis", "taken": "text-danger", "invalid": "text-danger",
                        "keep": "text-success-emphasis", "raise": "text-success-emphasis",
                        "free": "text-success-emphasis"}


@require_GET
@role_required(*SALES_ROLES)
def invoice_number_preview(request):
    """Подсказка карточки счёта до сохранения (apps/core/numbering.py): свободен ли введённый номер
    и что будет с автоматической выдачей (manual_preview); suggest=1 — подобрать следующий свободный
    номер (suggestion). Учитывает организацию, год даты и режим; только чтение — номер не
    резервируется, при сохранении всё проверяется заново под блокировкой ряда. О занявшем номер
    счёте сообщается только дата (и организация в общем ряду); роли — те же, что у карточки счёта.
    Значения в ответе — строки: 18-значный номер в JavaScript Number теряет точность."""
    from apps.core.models import Organization

    params = request.GET
    raw_doc, raw_org = params.get("doc", ""), params.get("organization", "")
    doc = (Invoice.objects.filter(pk=raw_doc).first() if raw_doc.isascii() and raw_doc.isdigit() else None) or Invoice()
    organization = (Organization.objects.filter(pk=raw_org).first()
                    if raw_org.isascii() and raw_org.isdigit() else None)
    try:
        day = date.fromisoformat(params.get("date", ""))
    except ValueError:
        day = None
    if params.get("suggest"):
        result = numbering.suggestion(doc, organization, day)
    else:
        result = numbering.manual_preview(doc, params.get("number", ""), organization, day)
    response = JsonResponse(result or numbering.nothing_to_hint())
    add_never_cache_headers(response)
    return response


@require_POST
@role_required(*SALES_ROLES)
def invoice_post(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        invoice.post()
    except StockError as exc:
        messages.error(request, str(exc))
        return redirect(invoice_return_to(request, pk).card_url("invoice_edit", pk) + lines_anchor(exc))
    messages.success(request, f"{invoice} — выставлен")
    return redirect(invoice_return_to(request, pk).card_url("invoice_edit", pk))


@require_POST
@role_required(*SALES_ROLES)
def invoice_unpost(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    back = invoice_return_to(request, pk)
    here = return_to.nest("invoice", pk, back.value)        # «Закрыть» связанного документа вернёт в этот счёт
    try:
        invoice.unpost()
    except invoice_links.InvoiceRefused as exc:
        messages.error(request, invoice_links.unpost_refusal(request.user, exc, here))
        return redirect(back.card_url("invoice_edit", pk))
    messages.info(request, f"{invoice} — возвращён в черновики")
    drafts = invoice_links.drafts_note(request.user, invoice, here)
    if drafts:
        messages.warning(request, drafts)
    return redirect(back.card_url("invoice_edit", pk))


@require_POST
@role_required(*SALES_ROLES)
def invoice_bulk_delete(request):
    try:
        ids = selected_ids(request, Invoice)
    except InvalidIds:
        return refuse_ids(request, "invoice_list")
    if ids:
        # всё или ничего: один счёт со связанным документом или задачей не даёт удалить отмеченные
        try:
            with transaction.atomic():
                deleted, _ = Invoice.objects.filter(pk__in=ids).delete()
        except invoice_links.InvoiceInUse as exc:
            messages.error(request, invoice_links.bulk_delete_refusal(
                request.user, exc, Invoice.objects.in_bulk({doc.invoice_id for doc in exc.documents})))
            return redirect("invoice_list")
        except ProtectedError as exc:
            messages.error(request, protected_reason(exc, "Удаление счетов невозможно"))
            return redirect("invoice_list")
        except IntegrityError:
            messages.error(request, concurrent_reason("Отмеченные счета не удалены"))
            return redirect("invoice_list")
        messages.success(request, f"Удалено счетов: {deleted}")
    else:
        messages.warning(request, "Не выбрано ни одного счёта")
    return redirect("invoice_list")


@require_POST
@role_required(*SALES_ROLES)
def invoice_delete(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    back = invoice_return_to(request, pk)
    try:
        with transaction.atomic():
            invoice.delete()
    except invoice_links.InvoiceInUse as exc:
        messages.error(request, invoice_links.delete_refusal(
            request.user, exc, return_to.nest("invoice", pk, back.value)))
        return redirect(back.card_url("invoice_edit", pk))
    except ProtectedError as exc:
        messages.error(request, protected_reason(exc, invoice_links.REFUSED))
        return redirect(back.card_url("invoice_edit", pk))
    except IntegrityError:
        messages.error(request, concurrent_reason("Счёт не удалён"))
        return redirect(back.card_url("invoice_edit", pk))
    messages.info(request, "Счёт удалён")
    return redirect(back.url)                # туда, откуда открыт счёт (или в список)


@require_POST
@role_required(*SHIP_ROLES)
def invoice_to_shipment(request, pk):
    """Создать отгрузку на основании счёта (копирует шапку и строки).

    Кнопка несёт место возврата счёта (?back=…): «Закрыть» отгрузки ведёт в этот счёт,
    а «Закрыть» счёта — туда же, куда вело до создания отгрузки (apps/core/return_to.py)."""
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        shipment = create_based_on(invoice, Shipment, ShipmentLine, "shipment", {
            "organization": invoice.organization, "warehouse": invoice.warehouse,
            "customer": invoice.customer, "invoice": invoice,
        })
    except StockError:                      # счёт удалили, пока создавалась отгрузка
        messages.error(request, "Отгрузка не создана: счёт удалён другим пользователем")
        return redirect("invoice_list" if request.user.has_role(*SALES_ROLES) else "shipment_list")
    messages.success(request, f"Создана отгрузка № {shipment.number} — проверьте и проведите")
    for note in (line_rules.free_note(shipment), line_rules.vat_note(shipment)):
        if note:
            messages.warning(request, note)
    return redirect(reverse("shipment_edit", args=[shipment.pk])
                    + return_to.query_for(return_to.created_from(request, "invoice", invoice.pk)))


# ---------- Отгрузки ----------

class ShipmentListView(FilteredListMixin, RoleRequiredMixin, ListView):
    # список — тем же ролям, что открывают карточку (apps/core/tests_list_print_roles.py)
    allowed_roles = SHIP_ROLES
    model = Shipment
    template_name = "sales/shipment_list.html"
    context_object_name = "shipments"
    search_fields = ("number", "customer__name", "comment")
    search_placeholder = "Номер, покупатель или комментарий"
    list_filters = document_filters("customer", "Покупатель")
    bulk_actions = [archive.SHIPMENTS.action(), delete_action("shipment_bulk_delete", "отгрузки")]
    extra_context = {"archive": archive.SHIPMENTS}       # окно «Скачать PDF (ZIP)»
    # запоминаемое состояние списка и сортировка по столбцам (apps/core/listing.py)
    list_section = "shipments"
    sort_fields = document_sort_fields(customer="customer", warehouse="warehouse")
    default_sort = "-date"

    def get_queryset(self):
        qs = Shipment.objects.select_related("customer", "warehouse", "organization").prefetch_related("lines")
        return self.filter_queryset(qs)


class ShipmentEditBase(RoleRequiredMixin, ReturnToMixin, LineDocumentMixin):
    allowed_roles = SHIP_ROLES
    model = Shipment
    form_class = ShipmentForm
    formset_class = ShipmentLineFormSet
    template_name = "sales/shipment_form.html"
    card_kind, card_url_name = "shipment", "shipment_edit"

    def make_return_to(self):
        return shipment_return_to(self.request, self.kwargs.get("pk"))

    def get_success_url(self):
        return reverse("shipment_list")


class ShipmentCreateView(ShipmentEditBase, CreateView):
    pass


class ShipmentUpdateView(ShipmentEditBase, UpdateView):
    """Карточка отгрузки. Основание в ТОРГ-12 — отдельная форма карточки (окно «Основание в
    ТОРГ-12», шаблон sales/shipment_form.html): записываются только поля основания
    (Shipment.torg12_basis, torg12_basis_blank), без перепроведения, и у проведённой отгрузки тоже.
    Строки, суммы, связь со счётом, проведение и движения не меняются. Права — те же, что у карточки
    (SHIP_ROLES).

    Так же, отдельной формой и без перепроведения, записываются дополнительные реквизиты ТОРГ-12
    (torg12_details.py). Страница отправляет их сама (static/js/torg12-details.js) и получает обратно
    один раздел: несохранённые изменения отгрузки при этом не теряются."""

    DETAILS_FORM = "torg12_details"
    BASIS_FORM = "torg12_basis"
    BASIS_AUTO = "torg12_basis_auto"        # «Вернуть автоматическое»

    def post(self, request, *args, **kwargs):
        if request.POST.get("form_name") == self.BASIS_FORM:
            self.object = self.get_object()
            return self.save_torg12_basis()
        if request.POST.get("form_name") == self.DETAILS_FORM:
            self.object = self.get_object()
            return self.save_torg12_details()
        return super().post(request, *args, **kwargs)

    def save_torg12_details(self):
        section = Torg12Section(self.object, self.request.POST)
        saved = section.save()
        if self.request.headers.get("X-Requested-With") == "fetch":
            if saved:
                section = Torg12Section(self.object)
            return render(self.request, "sales/_torg12_details.html",
                          {"object": self.object, "torg12_section": section, "torg12_saved": saved},
                          status=200 if saved else 422)
        if saved:
            messages.success(self.request, "Дополнительные реквизиты ТОРГ-12 сохранены. Документ не перепроводился")
            return redirect(self.get_edit_url())
        messages.error(self.request, "Дополнительные реквизиты ТОРГ-12 не сохранены — исправьте ошибки в разделе")
        header = self.get_form_class()(initial=self.get_initial(), prefix=self.get_prefix(), instance=self.object)
        return self.render_to_response(self.get_context_data(form=header, formset=self.get_formset(None),
                                                             torg12_section=section))

    def save_torg12_basis(self):
        shipment = self.object
        if self.request.POST.get("action") == self.BASIS_AUTO:
            values = {"torg12_basis": None, "torg12_basis_blank": False}
        else:
            form = Torg12BasisForm(self.request.POST, shipment=shipment)
            if not form.is_valid():
                # окно остаётся открытым с введённым текстом и ошибкой; шапка и строки — как в базе
                messages.error(self.request, "Основание в ТОРГ-12 не сохранено — исправьте ошибку в окне основания")
                header = self.get_form_class()(initial=self.get_initial(), prefix=self.get_prefix(), instance=shipment)
                return self.render_to_response(self.get_context_data(
                    form=header, formset=self.get_formset(None), basis_form=form))
            values = form.basis()
        for name, value in values.items():
            setattr(shipment, name, value)
        shipment.save(update_fields=list(values))     # только основание: без нумерации и перепроведения
        mode = shipment.torg12_basis_mode
        if mode == Shipment.TORG12_AUTO:
            auto = shipment.torg12_basis_auto
            messages.success(self.request, f"Основание в ТОРГ-12 — снова автоматическое: «{auto}»" if auto else
                             "Основание в ТОРГ-12 — снова автоматическое: отгрузка без счёта, поле останется пустым")
        elif mode == Shipment.TORG12_BLANK:
            messages.success(self.request, "Основание в ТОРГ-12 не печатается — поле останется пустым, даже если у "
                                           "отгрузки есть счёт. Документ не перепроводился")
        else:
            messages.success(self.request, "Основание в ТОРГ-12 сохранено. Документ не перепроводился")
        return redirect(self.get_edit_url())

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if "basis_form" not in ctx:
            # основание не входит в форму документа: у объекта оно всегда как в базе
            ctx["basis_form"] = Torg12BasisForm(shipment=self.object)
        # чего не хватит в акте и УПД — до печати. Печатается сохранённая отгрузка: после отказа в форме у
        # объекта могут стоять незаписанные организация и покупатель
        from apps.documents.closing import print_notes

        ctx["unpost_warning"] = line_rules.repost_warning(self.object)
        ctx["print_notes"] = print_notes(Shipment.objects.select_related("organization").get(pk=self.object.pk))
        if "torg12_section" not in ctx:
            ctx["torg12_section"] = Torg12Section(self.object)
        ctx["invoice_menu"] = self.invoice_menu()
        return ctx

    def invoice_menu(self):
        """«Создать → Счёт» карточки: только тем, кто создаёт и открывает счета. Уже связан со
        счётом — вместо создания ссылка на него (с цепочкой «Закрыть» через эту отгрузку)."""
        user, shipment = self.request.user, self.object
        if not (user.has_role(*SALES_ROLES) and return_to.card_opens(user, "invoice")):
            return None
        if shipment.invoice_id is None:
            return {"create": reverse("shipment_to_invoice", args=[shipment.pk]) + self.return_to.query}
        invoice = shipment.invoice
        back = return_to.nest("shipment", shipment.pk, self.return_to.value)
        return {"open": reverse("invoice_edit", args=[invoice.pk]) + return_to.query_for(back),
                "label": f"Счёт № {invoice.number} от {invoice.date:%d.%m.%Y}"}


@require_POST
@role_required(*SHIP_ROLES)
def shipment_post(request, pk):
    shipment = get_object_or_404(Shipment, pk=pk)
    card = shipment_return_to(request, pk).card_url("shipment_edit", pk)
    try:
        shipment.post()
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"Не удалось провести: {exc}")
        return redirect(card + lines_anchor(exc))
    messages.success(request, f"{shipment} — проведена")
    return redirect(card)


@require_POST
@role_required(*SHIP_ROLES)
def shipment_unpost(request, pk):
    shipment = get_object_or_404(Shipment, pk=pk)
    card = shipment_return_to(request, pk).card_url("shipment_edit", pk)
    try:
        shipment.unpost()
    except StockError as exc:
        messages.error(request, f"Не удалось снять с проведения: {exc}")
        return redirect(card)
    messages.info(request, f"{shipment} — снята с проведения")
    return redirect(card)


@require_POST
@role_required(*SHIP_ROLES)
def shipment_delete(request, pk):
    shipment = get_object_or_404(Shipment, pk=pk)
    back = shipment_return_to(request, pk)
    try:
        shipment.delete()   # проведённый снимается с проведения — с проверкой остатков
    except StockError as exc:
        messages.error(request, f"Не удалось удалить: {exc}")
        return redirect(back.card_url("shipment_edit", pk))
    except ProtectedError as exc:       # проведение снятое при удалении откатилось вместе с ним
        messages.error(request, protected_reason(exc, "Отгрузка не удалена"))
        return redirect(back.card_url("shipment_edit", pk))
    messages.info(request, "Отгрузка удалена")
    return redirect(back.url)                # туда, откуда открыта отгрузка (или в список)


@require_POST
@role_required(*SHIP_ROLES)          # видит отгрузку
@role_required(*SALES_ROLES)         # создаёт счета
def shipment_to_invoice(request, pk):
    """«Создать → Счёт» в карточке отгрузки: черновик счёта по сохранённым данным отгрузки,
    связанный с ней (apps/sales/invoice_from_shipment.py). Отгрузка уже связана со счётом —
    новый не создаётся, открывается связанный. Кнопка несёт место возврата отгрузки (?back=…):
    «Закрыть» счёта ведёт в отгрузку, её «Закрыть» — туда, куда вело до создания счёта."""
    back = shipment_return_to(request, pk)
    card = back.card_url("shipment_edit", pk)
    try:
        invoice, created, notices, basis_kept = invoice_from_shipment.create(pk)
    except invoice_from_shipment.Refused as exc:
        messages.error(request, str(exc))
        return redirect(card)
    except numbering.NumberingError as exc:
        # номер не выдан: ряд исчерпан или остановлен — повтор не поможет; откатилось всё
        messages.error(request, f"Счёт не создан: {exc.text}. Отгрузка не изменилась")
        return redirect(card)
    except (DatabaseError, ValidationError):
        messages.error(request, "Счёт не создан: не удалось записать данные. Отгрузка не изменилась — "
                                "попробуйте ещё раз")
        return redirect(card)
    if invoice is None:
        if not Shipment.objects.filter(pk=pk).exists():
            messages.error(request, "Счёт не создан: отгрузка не найдена — возможно, она удалена")
            return redirect(back.url)
        messages.error(request, "Счёт не создан: отгрузка только что изменилась (связь со счётом или основание "
                                "ТОРГ-12). Откройте отгрузку заново и повторите")
        return redirect(card)
    target = (reverse("invoice_edit", args=[invoice.pk])
              + return_to.query_for(return_to.created_from(request, "shipment", pk)))
    title = f"№ {invoice.number} от {invoice.date:%d.%m.%Y}"
    if not created:
        if not return_to.card_opens(request.user, "invoice"):
            messages.warning(request, "Отгрузка уже связана со счётом. Новый счёт не создан")
            return redirect(card)
        messages.info(request, f"Отгрузка уже связана со счётом {title}. Новый счёт не создан — открыт существующий")
        return redirect(target)
    messages.success(request, f"Создан счёт {title} — черновик по данным отгрузки. Проверьте и выставьте счёт")
    for text in notices:
        messages.warning(request, text)
    if basis_kept is not None:
        messages.info(request, f"Основание в ТОРГ-12 отгрузки не изменилось: «{basis_kept}»." if basis_kept else
                      "Основание в ТОРГ-12 отгрузки не изменилось: поле «Основание» остаётся пустым. "
                      "Изменить — в карточке отгрузки")
    return redirect(target)


# ---------- Возвраты покупателей ----------

class CustomerReturnListView(FilteredListMixin, RoleRequiredMixin, ListView):
    # список — тем же ролям, что открывают карточку (apps/core/tests_list_print_roles.py)
    allowed_roles = SHIP_ROLES
    model = CustomerReturn
    template_name = "sales/customer_return_list.html"
    context_object_name = "returns"
    search_fields = ("number", "customer__name", "comment")
    search_placeholder = "Номер, покупатель или комментарий"
    list_filters = document_filters("customer", "Покупатель")
    bulk_actions = [delete_action("customer_return_bulk_delete", "возвраты")]

    def get_queryset(self):
        qs = CustomerReturn.objects.select_related("customer", "warehouse", "organization").prefetch_related("lines")
        return self.filter_queryset(qs)


class CustomerReturnCreateView(RoleRequiredMixin, LineDocumentMixin, CreateView):
    allowed_roles = SHIP_ROLES
    model = CustomerReturn
    form_class = CustomerReturnForm
    formset_class = CustomerReturnLineFormSet
    template_name = "sales/customer_return_form.html"

    def get_success_url(self):
        return reverse("customer_return_list")

    def get_edit_url(self):
        return reverse("customer_return_edit", args=[self.object.pk])


class CustomerReturnUpdateView(RoleRequiredMixin, LineDocumentMixin, UpdateView):
    allowed_roles = SHIP_ROLES
    model = CustomerReturn
    form_class = CustomerReturnForm
    formset_class = CustomerReturnLineFormSet
    template_name = "sales/customer_return_form.html"

    def get_success_url(self):
        return reverse("customer_return_list")

    def get_edit_url(self):
        return reverse("customer_return_edit", args=[self.object.pk])


@require_POST
@role_required(*SHIP_ROLES)
def customer_return_post(request, pk):
    doc = get_object_or_404(CustomerReturn, pk=pk)
    try:
        doc.post()
        messages.success(request, f"{doc} — проведён")
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"Не удалось провести: {exc}")
    return redirect("customer_return_edit", pk=pk)


@require_POST
@role_required(*SHIP_ROLES)
def customer_return_unpost(request, pk):
    doc = get_object_or_404(CustomerReturn, pk=pk)
    try:
        doc.unpost()
    except StockError as exc:
        messages.error(request, f"Не удалось снять с проведения: {exc}")
        return redirect("customer_return_edit", pk=pk)
    messages.info(request, f"{doc} — снят с проведения")
    return redirect("customer_return_edit", pk=pk)


@require_POST
@role_required(*SHIP_ROLES)
def customer_return_delete(request, pk):
    doc = get_object_or_404(CustomerReturn, pk=pk)
    try:
        doc.delete()   # проведённый снимается с проведения — с проверкой остатков
    except StockError as exc:
        messages.error(request, f"Не удалось удалить: {exc}")
        return redirect("customer_return_edit", pk=pk)
    except ProtectedError as exc:       # проведение снятое при удалении откатилось вместе с ним
        messages.error(request, protected_reason(exc, "Возврат покупателя не удалён"))
        return redirect("customer_return_edit", pk=pk)
    messages.info(request, "Возврат покупателя удалён")
    return redirect("customer_return_list")


@require_POST
@role_required(*SHIP_ROLES)
def shipment_to_return(request, pk):
    """Создать возврат покупателя на основании отгрузки (копирует шапку и строки)."""
    shipment = get_object_or_404(Shipment, pk=pk)
    # Переносим то, что ещё не возвращено, с теми же ценами, скидками и НДС;
    # из серийных номеров — только ещё не возвращённые.
    doc, nothing_left = create_return(shipment, CustomerReturn, CustomerReturnLine, {
        "organization": shipment.organization, "warehouse": shipment.warehouse,
        "customer": shipment.customer, "shipment": shipment,
    })
    if doc is None:
        messages.warning(request, nothing_left)
        return redirect("shipment_edit", pk=shipment.pk)
    messages.success(request, f"Создан возврат покупателя № {doc.number} — проверьте и проведите")
    return redirect("customer_return_edit", pk=doc.pk)


# ---------- Удаление отмеченных в списках ----------

shipment_bulk_delete = bulk_delete_view(Shipment, "shipment_list", SHIP_ROLES, "отгрузок")
customer_return_bulk_delete = bulk_delete_view(CustomerReturn, "customer_return_list", SHIP_ROLES, "возвратов")
