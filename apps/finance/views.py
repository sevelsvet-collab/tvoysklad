from decimal import Decimal
from functools import cached_property
from urllib.parse import urlsplit

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, F, ProtectedError, Sum
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import Resolver404, resolve, reverse, reverse_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import CreateView, ListView, UpdateView

from apps.core import return_to, roles, submit_once
from apps.core.constants import DOC_STATUS_CHOICES
from apps.core.bulk import bulk_delete_view
from apps.core.listing import (
    ChoiceFilter, FilteredListMixin, PeriodFilter, TextFilter, delete_action, document_sort_fields, organizations,
)
from apps.core.permissions import RoleRequiredMixin, role_required
from apps.core.protection import concurrent_reason, protected_reason
from apps.sales.models import Invoice

from . import debt as debts
from . import payment_keys, refunds, settlements
from .forms import (
    AccountBalanceForm, AccountCorrectionForm, AccountForm, PaymentForm, RefundRowFormSet, RefundSourcesForm,
    SettlementCorrectionForm, refund_rows_of,
)
from .models import Account, AccountCorrection, LegacyRefund, Payment, RefundAllocationEvent, SettlementCorrection
from .services import PaymentError

MONEY_ROLES = [roles.ROLE_ADMIN, roles.ROLE_ACCOUNTANT, roles.ROLE_MANAGER]
NOTHING_TO_PAY = {
    debts.PAID: "уже оплачен полностью",
    debts.OVERPAID: "уже оплачен полностью",
    debts.CLOSED: "закрыт с учётом возврата товара или отмены заказа",
    debts.FREE: "на нулевую сумму",
}


# ---------- Счета и кассы ----------

class AccountListView(RoleRequiredMixin, ListView):
    allowed_roles = MONEY_ROLES
    model = Account
    template_name = "finance/account_list.html"
    context_object_name = "accounts"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["total"] = sum((a.balance for a in ctx["accounts"]), Decimal("0"))
        return ctx


class AccountCreateView(RoleRequiredMixin, CreateView):
    allowed_roles = [roles.ROLE_ADMIN, roles.ROLE_ACCOUNTANT]
    model = Account
    form_class = AccountForm
    template_name = "finance/account_form.html"
    success_url = reverse_lazy("account_list")


class AccountUpdateView(RoleRequiredMixin, UpdateView):
    allowed_roles = [roles.ROLE_ADMIN, roles.ROLE_ACCOUNTANT]
    model = Account
    form_class = AccountForm
    template_name = "finance/account_form.html"
    success_url = reverse_lazy("account_list")


# ---------- Платежи ----------

def _accounts():
    return Account.objects.filter(is_active=True).values_list("pk", "name")


def _by_refund(qs, value):
    """Отбор по распределению возвратов покупателям."""
    if value not in dict(REFUND_STATES):
        return qs
    qs = qs.filter(kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_CUSTOMER_REFUND)
    allocated = Coalesce(Sum("refund_rows__amount"), refunds.ZERO, output_field=DecimalField())
    if value == "all":
        return qs
    if value == "old":
        return qs.filter(legacy_refund__closed_at__isnull=True, legacy_refund__isnull=False)
    return qs.annotate(refund_allocated=allocated).exclude(refund_allocated=F("amount"))


REFUND_STATES = [("all", "Все возвраты покупателям"), ("rest", "Распределены не полностью"),
                 ("old", "Старые: исходная оплата не указана полностью")]


class PaymentListView(FilteredListMixin, RoleRequiredMixin, ListView):
    allowed_roles = MONEY_ROLES
    model = Payment
    template_name = "finance/payment_list.html"
    context_object_name = "payments"
    search_fields = ("number", "counterparty__name", "purpose")
    search_placeholder = "Номер, контрагент, назначение"
    list_filters = [
        PeriodFilter(),
        ChoiceFilter("kind", "Вид", choices=Payment.KIND_CHOICES),
        ChoiceFilter("settlement_purpose", "Назначение для взаиморасчётов", choices=Payment.PURPOSE_CHOICES),
        TextFilter("partner", "Контрагент", "counterparty__name", placeholder="Наименование"),
        ChoiceFilter("status", "Статус", choices=DOC_STATUS_CHOICES),
        ChoiceFilter("organization", "Организация", "organization_id", organizations),
        ChoiceFilter("account", "Счёт/касса", "account_id", _accounts),
        ChoiceFilter("refund", "Возвраты покупателям", choices=REFUND_STATES, apply=_by_refund),
    ]
    bulk_actions = [delete_action("payment_bulk_delete", "платежи")]
    # запоминаемое состояние списка и сортировка по столбцам (apps/core/listing.py);
    # карточка, открытая из строки, закрывается в этот же список (back_from_list)
    list_section = "payments"
    sort_fields = document_sort_fields(kind=("kind",), counterparty="counterparty", account="account",
                                       amount=("amount", True))
    default_sort = "-date"

    def get_queryset(self):
        return self.filter_queryset(Payment.objects.select_related("counterparty", "account", "organization"))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ids = [payment.pk for payment in ctx["payments"]]
        ctx["old_refunds"] = set(LegacyRefund.objects.filter(payment_id__in=ids, closed_at__isnull=True)
                                 .values_list("payment_id", flat=True))
        return ctx


def _number(value):
    """id из поля формы (объект, число или строка); не число — 0."""
    text = str(getattr(value, "pk", value) or "")
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else 0


def payment_return_to(request, pk=None):
    """Куда ведёт «Закрыть» платежа (apps/core/return_to.py); pk — сам открытый платёж."""
    return return_to.ReturnTo(request, "payment_list", own=("payment", pk) if pk else None, section="payments")


class PaymentEditBase(RoleRequiredMixin):
    allowed_roles = MONEY_ROLES
    model = Payment
    form_class = PaymentForm
    template_name = "finance/payment_form.html"

    @cached_property
    def return_to(self):
        """Куда ведёт «Закрыть»: место возврата из адреса карточки (apps/core/return_to.py)."""
        return payment_return_to(self.request, self.kwargs.get("pk"))

    def get_success_url(self):
        # после сохранения остаёмся на карточке с тем же местом возврата
        return self.return_to.card_url("payment_edit", self.object.pk)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["posting"] = self.request.method == "POST" and self.request.POST.get("action") == "save_post"
        return kwargs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        kind = self.object.kind if self.object else self.kind
        ctx["is_incoming"] = kind == Payment.KIND_IN
        ctx["kind"] = kind
        ctx["submit_token"] = submit_once.new_token()
        ctx["close_url"] = self.return_to.url
        ctx["return_query"] = self.return_to.query        # для «Провести», «Снять», «Удалить»
        # «Перейти в карточку контрагента»: «Закрыть» контрагента вернёт в этот платёж
        ctx["counterparty_open"] = return_to.counterparty_open(
            self.request.user, ("payment", self.object.pk) if self.object else None, self.return_to.value)
        ctx["refund_errors"] = self.refund_errors
        if kind == Payment.KIND_OUT:
            ctx.update(self._refund_context(ctx["form"]))
        elif self.object:
            ctx["refund_refs"] = self.object.refunded_by.count()        # и черновики: они тоже держат оплату
            ctx["refunded"] = refunds.payment_money([self.object])[self.object.pk]
        return ctx

    # ----- исходные оплаты возврата покупателю

    refund_errors = ()

    @cached_property
    def refund_rows(self):
        """Строки распределения: присланные или записанные. None — запрос их не содержит (тогда
        записанное распределение не трогаем)."""
        if self.request.method == "POST":
            if "refund-TOTAL_FORMS" not in self.request.POST:
                return None
            return RefundRowFormSet(self.request.POST, prefix="refund")
        stored = self.object.refund_rows.all() if self.object else ()
        return RefundRowFormSet(prefix="refund", initial=[
            {"source": row.source_id, "amount": row.amount} for row in stored])

    def _refund_context(self, form):
        rows = self.refund_rows or RefundRowFormSet(prefix="refund")
        pk = self.object.pk if self.object else None
        ids = [_number(form[name].value()) for name in ("organization", "counterparty")]
        sources = refunds.candidates(*ids, pk, show_invoice(self.request.user)) if all(ids) else []
        shown = {source["id"] for source in sources}
        chosen = [(row, _number(row["source"].value())) for row in rows]
        chosen = [(row, number, bool(number) and number not in shown) for row, number in chosen]
        stored = refunds.current_rows(pk) if pk else {}
        saved = Payment.objects.filter(pk=pk).first() if pk else None       # не то, что ввели, а то, что записано
        return {
            "refund_rows": rows, "refund_chosen": chosen, "refund_sources": sources,
            "refund_visible": (form["settlement_purpose"].value() == Payment.PURPOSE_CUSTOMER_REFUND or bool(chosen)
                               or bool(self.refund_errors)),
            "refund_seen": self.request.POST.get("refund_seen") or refunds.rows_token(stored),
            "refund_status": refunds.status_of(saved) if saved else None,
            "refund_events": RefundAllocationEvent.objects.filter(refund_ref=pk).order_by("-pk")[:20] if pk else [],
        }

    def form_valid(self, form):
        """Сохранение, проведение и пересчёт оплаты счетов — одна транзакция:
        при любой ошибке не остаётся ни изменённого платежа, ни старой оплаты."""
        creating = form.instance.pk is None
        rows = self.refund_rows if form.instance.kind == Payment.KIND_OUT else None
        if rows is not None and not rows.is_valid():
            self.refund_errors = [*rows.non_form_errors()] or ["Исправьте строки исходных оплат"]
            return self.form_invalid(form)
        try:
            with transaction.atomic():
                return self._save(form, rows)
        except PaymentError as exc:
            self.refund_errors = [text for field, text in exc.errors.items() if field == refunds.ROWS]
            for field, text in exc.errors.items():
                if field != refunds.ROWS:
                    form.add_error(field if field in form.fields else None, text)
            if creating:
                form.instance.pk = None      # сохранение откатилось — платежа в базе нет
                self.object = None
            return self.form_invalid(form)

    def _save(self, form, rows=None):
        creating = form.instance.pk is None
        if creating:
            duplicate = submit_once.claim(self.request)
            if duplicate:
                return duplicate   # повторная отправка — платёж уже создан
        if rows is None:
            response = super().form_valid(form)
        else:
            response = self._save_refund(form, refund_rows_of(rows))
        if self.request.POST.get("action") == "save_post":
            self.object.post()
            messages.success(self.request, f"{self.object} — проведён")
        else:
            messages.success(self.request, f"{self.object} — сохранён")
        if creating:
            submit_once.remember(self.request, self.get_success_url())
        return response


    def _save_refund(self, form, rows):
        """Исходящий платёж и его исходные оплаты — вместе. Если изменились только строки, платёж
        не сохраняется вовсе: разбор старого возврата деньги заново не проводит."""
        # у нового платежа чужого распределения быть не может; у записанного без отпечатка — отказ
        seen = self.request.POST.get("refund_seen", "") if form.instance.pk else None
        unchanged = form.instance.pk is not None and Payment.objects.filter(
            pk=form.instance.pk, **{name: form.cleaned_data[name] for name in form.fields}).exists()
        if unchanged:
            refunds.allocate(form.instance.pk, rows, expected=seen)
            self.object = form.instance
            return redirect(self.get_success_url())
        form.instance.plan_refund(rows, expected=seen)
        return super().form_valid(form)


def show_invoice(user):
    """Номер счёта исходной оплаты показывается тем, кому открыта карточка счёта."""
    return return_to.card_opens(user, "invoice")


class PaymentCreateView(PaymentEditBase, CreateView):
    kind = None

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["kind"] = self.kind
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        partner = self.request.GET.get("partner")  # предзаполнение из карточки контрагента
        if partner:
            initial["counterparty"] = partner
        invoice = self.source_invoice
        if invoice is not None:
            initial.update(organization=invoice.organization, counterparty=invoice.customer, invoice=invoice,
                           account=Account.get_default(organization=invoice.organization),
                           settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT, amount=None,
                           purpose=f"Оплата по счёту № {invoice.number} от {invoice.date:%d.%m.%Y}")
        return initial

    @cached_property
    def source_invoice(self):
        """Счёт из адреса (?invoice=…): реквизиты платежа заполняются, сумма — нет. Так открывает форму карточка
        счёта, по которому требуется сверка: сколько получено, знает только сотрудник."""
        number = _number(self.request.GET.get("invoice"))
        if self.kind != Payment.KIND_IN or not number:
            return None
        return Invoice.objects.filter(pk=number, status=Invoice.STATUS_ISSUED).select_related(
            "organization", "customer").first()

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {"source_invoice": self.source_invoice}

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.instance.kind = self.kind  # серия номеров входящих и исходящих своя
        return form

    def form_valid(self, form):
        form.instance.kind = self.kind
        return super().form_valid(form)


class PaymentUpdateView(PaymentEditBase, UpdateView):
    def get_context_data(self, **kwargs):
        self.kind = self.object.kind
        return super().get_context_data(**kwargs)


@require_POST
@role_required(*MONEY_ROLES)
def payment_post(request, pk):
    payment = get_object_or_404(Payment, pk=pk)
    back = payment_return_to(request, pk)
    try:
        payment.post()
    except PaymentError as exc:
        messages.error(request, f"Платёж не проведён: {exc}")
        return redirect(back.card_url("payment_edit", pk))
    messages.success(request, f"{payment} — проведён")
    return redirect(back.card_url("payment_edit", pk))


@require_POST
@role_required(*MONEY_ROLES)
def payment_unpost(request, pk):
    payment = get_object_or_404(Payment, pk=pk)
    try:
        payment.unpost()
    except PaymentError as exc:             # по оплате оформлен возврат покупателю
        messages.error(request, f"Платёж не снят с проведения: {exc}")
    else:
        messages.info(request, f"{payment} — снят с проведения")
    return redirect(payment_return_to(request, pk).card_url("payment_edit", pk))


@require_POST
@role_required(*MONEY_ROLES)
def payment_delete(request, pk):
    payment = get_object_or_404(Payment, pk=pk)
    back = payment_return_to(request, pk)
    try:
        payment.delete()    # оплату счёта пересчитывает сам платёж, в той же транзакции
    except ProtectedError as exc:
        messages.error(request, protected_reason(exc, "Платёж не удалён"))
        return redirect(back.card_url("payment_edit", pk))
    except IntegrityError:                  # связь появилась одновременно с удалением
        messages.error(request, concurrent_reason("Платёж не удалён"))
        return redirect(back.card_url("payment_edit", pk))
    messages.info(request, "Платёж удалён")
    return redirect(back.url)                # туда, откуда открыт платёж (или в список)


@require_GET
@never_cache
@role_required(*MONEY_ROLES)
def refund_sources(request):
    """Оплаты клиента, по которым можно вернуть деньги, — для карточки возврата. Только чтение.
    Карточек счетов не открывает: номер счёта видит тот, кому она открыта."""
    form = RefundSourcesForm(request.GET)
    if not form.is_valid():
        return JsonResponse({"error": "Выберите организацию и клиента"}, status=400)
    data = form.cleaned_data
    return JsonResponse({"sources": refunds.candidates(data["organization"], data["counterparty"], data["refund"],
                                                       show_invoice(request.user))})


class RefundHistoryView(FilteredListMixin, RoleRequiredMixin, ListView):
    """История распределения возвратов — в том числе удалённых платежей."""

    allowed_roles = MONEY_ROLES
    model = RefundAllocationEvent
    template_name = "finance/refund_history.html"
    context_object_name = "events"
    search_fields = ("refund_label", "actor_name")
    search_placeholder = "Возврат или сотрудник"
    list_filters = [PeriodFilter("period", "Когда", "created_at__date"),
                    ChoiceFilter("action", "Действие", choices=RefundAllocationEvent.ACTION_CHOICES)]

    def get_queryset(self):
        return self.filter_queryset(RefundAllocationEvent.objects.order_by("-created_at", "-pk"))


@require_GET
@never_cache
@role_required(*MONEY_ROLES)
def invoice_payment_key(request, pk, account_kind=Account.KIND_BANK):
    """Ключ действия «платёж из счёта» — тем же ролям, что и само действие.

    Бухгалтеру действие разрешено, а карточка счёта, где ключи лежат в кнопках, закрыта:
    без этого адреса обязательность ключа отняла бы у него право. Ответ — только ключ:
    номера, покупателя и сумм счёта в нём нет. Ключ не даёт прав: создание проверяет
    роль, CSRF и ключ заново. Ничего не записывает."""
    invoice = get_object_or_404(Invoice, pk=pk)
    return JsonResponse({payment_keys.FIELD: payment_keys.issue(request.user, invoice, account_kind)})


@require_POST
@role_required(*MONEY_ROLES)
def invoice_to_payment(request, pk, account_kind=Account.KIND_BANK):
    """Платёж по счёту: на расчётный счёт или наличными в кассу (приходный ордер).

    Одно нажатие — один черновик (apps/finance/payment_keys.py). Ключ кнопки
    проверяется до записи; забирается в одной транзакции с созданием платежа.
    Повтор того же ключа ведёт к уже созданному платежу и ничего не меняет.
    Права (role_required) и ключ проверяются при каждом запросе, в том числе
    повторном.

    Кнопка несёт место возврата счёта (?back=…): «Закрыть» платежа ведёт в этот счёт,
    а «Закрыть» счёта — туда же, куда вело до создания платежа (apps/core/return_to.py)."""
    invoice = get_object_or_404(Invoice, pk=pk)
    source = return_to.card_return(request, "invoice", invoice.pk)     # место возврата самого счёта
    # после отказа по ключу — в карточку счёта, если пользователь может её открыть, иначе в платежи
    back = return_to.card_or_list(request.user, "invoice", invoice.pk, "payment_list", source.query)
    payment_back = return_to.query_for(return_to.nest("invoice", invoice.pk, source.value))
    try:
        token = payment_keys.check(request.POST.get(payment_keys.FIELD), request.user, invoice, account_kind)
    except payment_keys.PaymentKeyError as exc:
        messages.error(request, exc.message)
        return redirect(back)
    what = "приходный ордер" if account_kind == Account.KIND_CASH else "входящий платёж"
    try:
        return _create_invoice_payment(request, pk, account_kind, token, what, source, back, payment_back)
    except PaymentError as exc:     # счёт удалили или сменили его стороны, пока платёж ждал блокировку: всё отменено
        messages.error(request, f"{what.capitalize()} не создан: {exc}")
        return redirect(return_to.card_or_list(request.user, "invoice", pk, "payment_list", source.query))


def _create_invoice_payment(request, pk, account_kind, token, what, source, back, payment_back):
    with transaction.atomic():
        claimed, done = submit_once.claim_token(token)
        if not claimed:
            return _repeated_payment(request, done, what, back, payment_back)
        # ключ мог ждать другой запрос: оплату счёта читаем заново, иначе сумма черновика была бы
        # остатком на момент до ожидания
        invoice = get_object_or_404(Invoice, pk=pk)
        # счёт или касса — только организации, выставившей счёт; нет — заводится для неё
        account, created = Account.ensure_default(account_kind, invoice.organization)
        if account is None:
            transaction.set_rollback(True)              # ключ не израсходован: платёж не создан
            messages.error(request, "Сначала заведите организацию в настройках")
            return redirect(reverse("invoice_edit", args=[pk]) + source.query)     # как раньше
        debt = invoice.debt
        if not debt.owed:
            # нулевой платёж «на всякий случай» и сомнительную сумму не подставляем; что бухгалтер
            # знает точнее программы, оформляется вручную обычным входящим платежом
            transaction.set_rollback(True)
            if debt.unknown:
                messages.warning(request, f"{what.capitalize()} не создан: по счёту требуется сверка — "
                                          f"{'; '.join(debt.hints)}. Если деньги действительно получены, создайте "
                                          "входящий платёж вручную и укажите фактическую сумму")
            else:
                messages.info(request, f"{invoice} {NOTHING_TO_PAY[debt.state]} — неоплаченного остатка нет. "
                                       "Если нужна оплата сверх суммы счёта, создайте входящий платёж вручную")
            return redirect(back)
        payment = Payment.objects.create(
            kind=Payment.KIND_IN, organization=invoice.organization,
            account=account, counterparty=invoice.customer, invoice=invoice,
            amount=debt.left,
            purpose=f"Оплата по счёту № {invoice.number} от {invoice.date:%d.%m.%Y}",
            settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT,     # счёт — продажа
        )
        # «Закрыть» в платеже вернёт в этот счёт, а из него — по месту возврата счёта
        url = reverse("payment_edit", args=[payment.pk]) + payment_back
        submit_once.remember_token(token, url)
    if created:
        messages.info(request, f"Создана «{account.name}» — проверьте реквизиты "
                               "в разделе «Деньги → Счета и кассы»")
    messages.success(request, f"Создан {what} № {payment.number} — проверьте и проведите")
    return redirect(url)


def _repeated_payment(request, done, what, back, payment_back):
    """Повтор уже выполненного нажатия: ведём к созданному платежу, ничего не меняя.
    Если тот платёж удалён — понятный отказ, нового не создаём.

    Запись ключа хранит адрес до 512 знаков (длинное место возврата в неё не пишется),
    поэтому место возврата — из адреса повторного запроса, как у первого (payment_back)."""
    url = done.url if done else ""
    try:
        match = resolve(urlsplit(url).path) if url else None
    except Resolver404:
        match = None
    if match and match.url_name == "payment_edit" and Payment.objects.filter(pk=match.kwargs["pk"]).exists():
        messages.info(request, f"Этот {what} уже создан этим нажатием — открыт он, новый не создан")
        return redirect(reverse("payment_edit", args=[match.kwargs["pk"]]) + payment_back)
    messages.error(request, f"{what.capitalize()}, созданный этим нажатием, уже удалён — новый не создан. "
                            "Чтобы создать платёж, обновите страницу счёта и нажмите кнопку ещё раз")
    return redirect(back)


# ---------- Взаиморасчёты ----------

class SettlementsView(RoleRequiredMixin, ListView):
    """Взаиморасчёты: строки — пары «организация + контрагент», расчёт —
    apps/finance/settlements.py (тот же, что в карточке контрагента).
    Только чтение."""

    allowed_roles = MONEY_ROLES
    template_name = "finance/settlements.html"
    context_object_name = "rows"

    def get_queryset(self):
        return settlements.settlement_pairs()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["totals"] = settlements.totals(ctx["rows"])
        return ctx


# ---------- Корректировки ----------

class CorrectionListView(RoleRequiredMixin, ListView):
    allowed_roles = MONEY_ROLES
    template_name = "finance/correction_list.html"
    context_object_name = "rows"

    def get_queryset(self):
        rows = []
        for c in AccountCorrection.objects.select_related("account", "organization"):
            kind_label = "Остаток в кассе" if c.account.kind == Account.KIND_CASH else "Остаток на счёте"
            rows.append({
                "number": c.number, "date": c.date, "type_label": kind_label,
                "target": c.account.name, "amount": c.amount, "comment": c.comment,
                "is_posted": c.is_posted, "url": reverse("account_correction_edit", args=[c.pk]),
                "sort": (c.date, c.pk),
            })
        for c in SettlementCorrection.objects.select_related("counterparty", "organization"):
            rows.append({
                "number": c.number, "date": c.date, "type_label": "Взаиморасчёты",
                "target": c.counterparty.name, "amount": c.signed_amount, "comment": c.comment,
                "is_posted": c.is_posted, "url": reverse("settlement_correction_edit", args=[c.pk]),
                "sort": (c.date, c.pk),
            })
        rows.sort(key=lambda r: r["sort"], reverse=True)
        return rows


class _CorrectionEditMixin(RoleRequiredMixin):
    allowed_roles = MONEY_ROLES

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["submit_token"] = submit_once.new_token()
        return ctx

    def post(self, request, *args, **kwargs):
        # Повторная отправка той же формы создания — корректировка уже есть
        with transaction.atomic():
            creating = "pk" not in kwargs
            if creating:
                duplicate = submit_once.claim(request)
                if duplicate:
                    return duplicate
            response = super().post(request, *args, **kwargs)
            if creating:
                if getattr(self, "object", None) is not None and self.object.pk:
                    submit_once.remember(request, self.get_success_url())
                else:
                    # форма с ошибкой: ничего не создано — токен не расходуется, иначе исправленная
                    # форма, отправленная со старой страницы, молча пропала бы как «повтор»
                    transaction.set_rollback(True)
            return response

    def form_valid(self, form):
        response = super().form_valid(form)
        if self.request.POST.get("action") == "save_post":
            self.object.post()
            messages.success(self.request, f"{self.object} — проведена")
        else:
            messages.success(self.request, f"{self.object} — сохранена")
        return response


class AccountCorrectionEditBase(_CorrectionEditMixin):
    model = AccountCorrection
    form_class = AccountCorrectionForm
    template_name = "finance/account_correction_form.html"

    def get_success_url(self):
        return reverse("account_correction_edit", args=[self.object.pk])

    def form_valid(self, form):
        # Расчётный остаток и разницу считает сама модель при сохранении и
        # проведении — по истории кассы на момент документа (правило «остаток
        # на момент»). Отказ модели (касса другой организации — например, её
        # успели передать после проверки формы) откатывает всё сохранение.
        creating = form.instance.pk is None
        try:
            with transaction.atomic():
                self.object = form.save()
                if self.request.POST.get("action") == "save_post":
                    self.object.post()
        except PaymentError as exc:
            for field, text in exc.errors.items():
                form.add_error(field if field in form.fields else None, text)
            if creating:
                form.instance.pk = None      # сохранение откатилось — корректировки в базе нет
                self.object = None
            return self.form_invalid(form)
        if self.request.POST.get("action") == "save_post":
            messages.success(self.request, f"{self.object} — проведена")
        else:
            messages.success(self.request, f"{self.object} — сохранена")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["account_kind"] = self.account_kind
        ctx["is_cash"] = self.account_kind == Account.KIND_CASH
        base = ctx["form"].base()               # учётный остаток; на изменение полей — account_balance_before
        ctx["base"], ctx["base_raw"] = base, "" if base is None else f"{base:f}"
        return ctx


class AccountCorrectionCreateView(AccountCorrectionEditBase, CreateView):
    account_kind = None  # задаётся в urls (cash/bank)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["account_kind"] = self.account_kind
        return kwargs


class AccountCorrectionUpdateView(AccountCorrectionEditBase, UpdateView):
    @property
    def account_kind(self):
        return self.object.account.kind if self.object else None


class SettlementCorrectionEditBase(_CorrectionEditMixin):
    model = SettlementCorrection
    form_class = SettlementCorrectionForm
    template_name = "finance/settlement_correction_form.html"

    def get_success_url(self):
        return reverse("settlement_correction_edit", args=[self.object.pk])


class SettlementCorrectionCreateView(SettlementCorrectionEditBase, CreateView):
    pass


class SettlementCorrectionUpdateView(SettlementCorrectionEditBase, UpdateView):
    pass


@require_GET
@never_cache
@role_required(*MONEY_ROLES)
def account_balance_before(request):
    """Учётный остаток кассы или счёта на дату и время — для показа в форме корректировки.
    Только чтение. При сохранении сервер считает его заново, присланному не верит."""
    form = AccountBalanceForm(request.GET)
    if not form.is_valid():
        return JsonResponse({"error": "Выберите кассу или счёт, дату и время"}, status=400)
    return JsonResponse({"balance": f"{form.balance():f}"})


@require_POST
@role_required(*MONEY_ROLES)
def account_correction_post(request, pk):
    obj = get_object_or_404(AccountCorrection, pk=pk)
    try:
        obj.post()
    except PaymentError as exc:
        messages.error(request, f"Не удалось провести: {exc}")
        return redirect("account_correction_edit", pk=pk)
    messages.success(request, f"{obj} — проведена")
    return redirect("account_correction_edit", pk=pk)


@require_POST
@role_required(*MONEY_ROLES)
def account_correction_unpost(request, pk):
    obj = get_object_or_404(AccountCorrection, pk=pk)
    try:
        obj.unpost()
    except PaymentError as exc:                  # удалена или перенесена в другую кассу одновременно
        messages.error(request, f"Не удалось снять с проведения: {exc}")
        return redirect("account_correction_edit", pk=pk)
    messages.info(request, f"{obj} — снята с проведения")
    return redirect("account_correction_edit", pk=pk)


@require_POST
@role_required(*MONEY_ROLES)
def account_correction_delete(request, pk):
    get_object_or_404(AccountCorrection, pk=pk).delete()
    messages.info(request, "Корректировка удалена")
    return redirect("correction_list")


@require_POST
@role_required(*MONEY_ROLES)
def settlement_correction_post(request, pk):
    obj = get_object_or_404(SettlementCorrection, pk=pk)
    obj.post()
    messages.success(request, f"{obj} — проведена")
    return redirect("settlement_correction_edit", pk=pk)


@require_POST
@role_required(*MONEY_ROLES)
def settlement_correction_unpost(request, pk):
    obj = get_object_or_404(SettlementCorrection, pk=pk)
    obj.unpost()
    messages.info(request, f"{obj} — снята с проведения")
    return redirect("settlement_correction_edit", pk=pk)


@require_POST
@role_required(*MONEY_ROLES)
def settlement_correction_delete(request, pk):
    get_object_or_404(SettlementCorrection, pk=pk).delete()
    messages.info(request, "Корректировка удалена")
    return redirect("correction_list")


# ---------- Удаление отмеченных в списках ----------

payment_bulk_delete = bulk_delete_view(Payment, "payment_list", MONEY_ROLES, "платежей")
