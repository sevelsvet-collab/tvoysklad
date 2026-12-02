"""Экраны заказов. Права, состояния и оплату проверяет services на каждый запрос.
GET ничего не меняет: открытие карточки никого не назначает и работу не начинает."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from apps.core import submit_once
from apps.core.listing import ChoiceFilter, FilteredListMixin, PeriodFilter, TextFilter
from apps.core.models import SubmitToken
from apps.core.permissions import RoleRequiredMixin, role_required
from apps.finance.models import Payment
from apps.tasks.access import ORDER_ROLES, viewer_for
from apps.tasks.models import TaskEvent

from . import access, payment, services
from .forms import OrderForm, OrderLineFormSet, ResponsibleForm, forged_fields, lines_of
from .models import Order, OrderEvent, lines_total

FEED_PAGE = 50
CHOICES = 100           # сколько счетов и возвратов предложить для связи


def _order(pk):
    order = (Order.objects.select_related("organization", "customer", "author", "responsible", "condition_owner",
                                          "condition_done_by").filter(pk=pk).first())
    if order is None:
        raise Http404("Заказ не найден")
    return order


def _fail(request, exc, pk):
    if isinstance(exc, services.OrderNotFound):
        raise Http404(exc.message)
    if isinstance(exc, services.OrderForbidden):
        raise PermissionDenied(exc.message)
    messages.error(request, exc.message)
    return redirect("order_detail", pk=pk)


def _forged(request, extra=()):
    names = forged_fields(request.POST, extra)
    if names:
        return HttpResponseBadRequest("Запрос отклонён: эти поля заказа так не меняются — " + ", ".join(names))
    return None


# ---------- список

def _by_show(qs, value):
    if value == "closed":
        return qs.filter(status__in=Order.FINAL)
    if value == "all":
        return qs
    return qs.filter(status__in=Order.ACTIVE)


def payment_lost_ids():
    """Заказы, по которым работы начинались, а подтверждённой оплаты сейчас нет."""
    orders = list(Order.objects.filter(status__in=Order.ACTIVE, work_started_at__isnull=False))
    paid = payment.for_orders(orders)
    return [order.pk for order in orders if not paid[order.pk].ok]


def _by_attention(qs, value):
    today = timezone.localdate()
    if value == "payment":
        return qs.filter(pk__in=payment_lost_ids())
    if value == "next":
        return qs.filter(next_action_date__lte=today, status__in=Order.ACTIVE)
    if value == "condition":
        return qs.exclude(condition="").filter(condition_done_at__isnull=True)
    if value == "condition_due":
        return qs.filter(condition_due__lte=today, condition_done_at__isnull=True)
    if value == "responsible":
        return qs.exclude(responsible__in=access.order_staff().values("pk"))
    return qs


def _people():
    from django.contrib.auth import get_user_model

    users = (get_user_model().objects.filter(Q(pk__in=access.order_staff().values("pk"))
                                             | Q(pk__in=Order.objects.values("responsible_id")))
             .order_by("first_name", "last_name", "username"))
    return [(u.pk, u.display_name if u.is_active else f"{u.display_name} (отключён)") for u in users]


class OrderListView(FilteredListMixin, RoleRequiredMixin, ListView):
    allowed_roles = ORDER_ROLES
    model = Order
    template_name = "orders/order_list.html"
    context_object_name = "orders"
    search_fields = ("number", "title", "description", "customer__name")
    search_placeholder = "Номер, название или клиент"

    def get_list_filters(self):
        return [
            ChoiceFilter("show", "Показывать", choices=[("active", "Активные"), ("closed", "Завершённые и отменённые"),
                                                        ("all", "Все")],
                         default="active", empty_label=None, apply=_by_show),
            ChoiceFilter("mine", "Чьи", choices=[("1", "Мои")],
                         apply=lambda qs, value: qs.filter(responsible=self.request.user) if value == "1" else qs),
            ChoiceFilter("status", "Состояние", choices=Order.STATUS_CHOICES),
            ChoiceFilter("responsible", "Ответственный", "responsible_id", _people),
            TextFilter("customer", "Клиент", "customer__name", placeholder="Наименование"),
            ChoiceFilter("attention", "Внимание", choices=[
                ("payment", "Работы начаты, оплаты нет"), ("next", "Действие сегодня или просрочено"),
                ("condition", "Условие не выполнено"), ("condition_due", "Срок условия наступил"),
                ("responsible", "Ответственный отключён или без прав")], apply=_by_attention),
            PeriodFilter("desired", "Желаемый срок", "desired_date"),
            PeriodFilter("next", "Следующее действие", "next_action_date"),
        ]

    def get_queryset(self):
        qs = (Order.objects.select_related("customer", "organization", "responsible")
              .order_by(F("next_action_date").asc(nulls_last=True), "-pk"))
        return self.filter_queryset(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        orders = list(ctx["orders"])
        paid = payment.for_orders(orders)
        today = timezone.localdate()
        for order in orders:
            order.paid = paid[order.pk]
            order.payment_lost = order.work_started and order.is_active and not order.paid.ok
            order.next_overdue = bool(order.is_active and order.next_action_date and order.next_action_date < today)
        ctx["orders"] = orders
        ctx["lost_count"] = len(payment_lost_ids())
        return ctx


# ---------- карточка

class OrderDetailView(RoleRequiredMixin, TemplateView):
    allowed_roles = ORDER_ROLES
    template_name = "orders/order_detail.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        order = _order(kwargs["pk"])
        viewer = viewer_for(self.request)
        paid = payment.for_order(order)
        can_manage = access.can_manage(viewer, order)
        lines = list(order.lines.select_related("product__unit"))
        total, unknown = lines_total(lines)
        invoices = [link.invoice for link in order.invoice_links.select_related("invoice").prefetch_related(
            "invoice__lines")]
        all_tasks = order.tasks.all()
        tasks = list(all_tasks.filter(viewer.visible_q()).select_related("assignee", "order").order_by("-pk"))
        started = {}
        for event in TaskEvent.objects.filter(task__in=tasks, action=TaskEvent.STARTED).select_related("author"):
            started[event.task_id] = event          # по возрастанию времени — останется последнее «взял в работу»
        for task in tasks:
            task.taken = started.get(task.pk)
        events = order.events.select_related("author", "old_user", "new_user", "task")
        paginator = Paginator(events.order_by("created_at", "pk"), FEED_PAGE)
        feed = paginator.get_page(self.request.GET.get("history") or paginator.num_pages)
        ctx.update({
            "order": order, "paid": paid, "can_manage": can_manage, "is_active": order.is_active,
            "can_edit": can_manage and order.is_active,
            "can_mark": order.condition and access.can_mark_condition(viewer, order),
            "can_add_task": order.is_active,
            "payment_lost": order.work_started and order.is_active and not paid.ok,
            "lines": lines, "lines_total": total, "lines_unknown": unknown,
            "invoices": invoices, "refunds": _refunds(order),
            "invoice_choices": services.invoice_choices(order)[:CHOICES] if can_manage and order.is_active else [],
            "refund_choices": services.refund_choices(order)[:CHOICES] if can_manage else [],
            "tasks": tasks, "hidden_tasks": all_tasks.count() - len(tasks),
            "active_work": services.active_tasks(order, work=True).count(),
            "active_tasks": services.active_tasks(order).count(),
            "transitions": [(name, services.TRANSITIONS[name])
                            for name in services.allowed_transitions(viewer, order)],
            "feed": feed, "responsible_form": ResponsibleForm(), "submit_token": submit_once.new_token(),
            "unread": _unread(viewer, order), "today": timezone.localdate(),
        })
        return ctx


def _refunds(order):
    refunds = []
    for link in order.refund_links.select_related("payment"):
        refund = link.payment
        refund.unrelated = link.unrelated
        refunds.append(refund)
        # платёж после отнесения могли изменить: отметка больше не действует
        refund.counted = (refund.kind == Payment.KIND_OUT
                          and refund.settlement_purpose in payment.MAYBE_REFUND
                          and refund.organization_id == order.organization_id
                          and refund.counterparty_id == order.customer_id)
    return refunds


def _unread(viewer, order):
    from apps.tasks.services import visible_notifications

    return visible_notifications(viewer).filter(order_event__order=order, read_at__isnull=True).count()


# ---------- создание и правка

def _lines_formset(post=None, order=None):
    if post is not None:
        return OrderLineFormSet(post, prefix="lines")
    initial = [] if order is None else [
        {"product": line.product_id, "quantity": f"{line.quantity.normalize():f}", "price": line.price}
        for line in order.lines.select_related("product")]
    return OrderLineFormSet(prefix="lines", initial=initial)


class OrderFormBase(RoleRequiredMixin, TemplateView):
    allowed_roles = ORDER_ROLES
    template_name = "orders/order_form.html"

    def render_form(self, form, formset, status=200, **extra):
        ctx = self.get_context_data(form=form, formset=formset, **extra)
        return self.render_to_response(ctx, status=status)

    def parse(self, form, formset):
        """(OrderData | None): обе части проверены, архивный товар — только прежний."""
        ok = form.is_valid()
        ok = formset.is_valid() and ok
        if not ok:
            return None
        lines = lines_of(formset)
        kept = set(form.order.lines.values_list("product_id", flat=True)) if form.order else set()
        for product, _, _ in lines:
            if not product.is_active and product.pk not in kept:
                form.add_error(None, f"Товар «{product}» в архиве — выберите другой")
                return None
        return form.order_data(lines)


class OrderCreateView(OrderFormBase):
    def get(self, request, *args, **kwargs):
        initial = {}
        customer = request.GET.get("customer", "")
        if customer.isascii() and customer.isdigit() and len(customer) <= 18:
            initial["customer"] = int(customer)
        return self.render_form(OrderForm(user=request.user, initial=initial), _lines_formset(), creating=True,
                                submit_token=submit_once.new_token())

    def post(self, request, *args, **kwargs):
        forged = _forged(request, ("version",))
        if forged:
            return forged
        token = request.POST.get(submit_once.FIELD, "").strip()[:64]
        # повтор узнаём до проверки полей; токен остаётся тем же и после ошибки: из одной открытой
        # формы получается один заказ, даже если ответ потерялся и форму поправили
        done = SubmitToken.objects.filter(token=token).first() if token else None
        if done and done.url:
            messages.info(request, "Этот заказ уже сохранён — новый не создан")
            return redirect(done.url)
        form = OrderForm(request.POST, user=request.user)
        formset = _lines_formset(request.POST)
        data = self.parse(form, formset)
        if not token:
            form.add_error(None, "Заказ не сохранён: в форме нет ключа отправки. Проверьте данные и сохраните ещё раз")
            data, token = None, submit_once.new_token()
        if data is not None:
            try:
                with transaction.atomic():
                    duplicate = submit_once.claim(request)
                    if duplicate:
                        return duplicate
                    order = services.create_order(request.user, data)
                    url = reverse("order_detail", args=[order.pk])
                    submit_once.remember(request, url)
            except services.OrderForbidden as exc:
                raise PermissionDenied(exc.message)
            except services.OrderError as exc:
                form.add_error(exc.field if exc.field in form.fields else None, exc.message)
            else:
                messages.success(request, f"Заказ № {order.number} создан")
                return redirect(url)
        return self.render_form(form, formset, creating=True, submit_token=token)


class OrderEditView(OrderFormBase):
    def load(self, request, pk):
        order = _order(pk)
        if not access.can_manage(viewer_for(request), order):
            raise PermissionDenied("Менять заказ может ответственный или администратор")
        return order

    def get(self, request, pk):
        order = self.load(request, pk)
        if order.status in Order.FINAL:
            messages.info(request, "Завершённый или отменённый заказ сначала возобновите")
            return redirect("order_detail", pk=pk)
        return self.render_form(OrderForm(order=order), _lines_formset(order=order), creating=False, order=order)

    def post(self, request, pk):
        forged = _forged(request, ("responsible", "responsible_id"))
        if forged:
            return forged
        order = self.load(request, pk)
        form = OrderForm(request.POST, order=order)
        formset = _lines_formset(request.POST)
        data = self.parse(form, formset)
        status = 200
        if data is not None:
            try:
                order, changed = services.update_order(request.user, pk, form.cleaned_data["version"], data)
            except services.OrderConflict as exc:
                form.add_error(None, exc.message)
                status = 409
            except (services.OrderNotFound, services.OrderForbidden) as exc:
                return _fail(request, exc, pk)
            except services.OrderError as exc:
                form.add_error(exc.field if exc.field in form.fields else None, exc.message)
            else:
                messages.success(request, "Заказ сохранён" if changed else "Изменений нет")
                return redirect("order_detail", pk=pk)
        return self.render_form(form, formset, status=status, creating=False, order=order)


# ---------- действия на карточке

def _action(request, pk, operation, done, same):
    """Выполнить операцию services: сообщение и возврат на карточку."""
    try:
        _, changed = operation()
    except services.OrderError as exc:
        return _fail(request, exc, pk)
    (messages.success if changed else messages.info)(request, done if changed else same)
    return redirect("order_detail", pk=pk)


@require_POST
@role_required(*ORDER_ROLES)
def order_action(request, pk, name):
    rule = services.TRANSITIONS.get(name)
    if rule is None:
        raise Http404("Неизвестное действие")
    response = _action(request, pk, lambda: services.transition(request.user, pk, name, request.POST.get("text", "")),
                       f"{rule.title}: готово", "Уже выполнено")
    if name in ("cancel", "complete"):
        order = Order.objects.filter(pk=pk, status__in=Order.FINAL).first()
        unfinished = services.active_tasks(order).count() if order else 0
        if unfinished:
            messages.warning(request, f"Незавершённых задач по заказу: {unfinished}. Они остались как есть — "
                                      "завершите или отмените их сами")
    return response


@require_POST
@role_required(*ORDER_ROLES)
def order_responsible(request, pk):
    form = ResponsibleForm(request.POST)
    if not form.is_valid():
        _order(pk)
        messages.error(request, "Выберите нового ответственного и укажите причину")
        return redirect("order_detail", pk=pk)
    data = form.cleaned_data
    return _action(request, pk, lambda: services.set_responsible(request.user, pk, data["responsible"], data["reason"]),
                   f"Ответственный: {data['responsible'].display_name}", "Этот сотрудник уже ответственный")


def _posted_id(request, name):
    raw = request.POST.get(name, "")
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else 0


@require_POST
@role_required(*ORDER_ROLES)
def order_invoice_link(request, pk):
    return _action(request, pk, lambda: services.link_invoice(request.user, pk, _posted_id(request, "invoice")),
                   "Счёт связан с заказом", "Этот счёт уже связан с заказом")


@require_POST
@role_required(*ORDER_ROLES)
def order_invoice_unlink(request, pk):
    return _action(request, pk, lambda: services.unlink_invoice(request.user, pk, _posted_id(request, "invoice")),
                   "Счёт отвязан", "Этот счёт уже не связан с заказом")


@require_POST
@role_required(*ORDER_ROLES)
def order_refund_link(request, pk):
    unrelated = request.POST.get("unrelated") == "1"
    return _action(request, pk,
                   lambda: services.link_refund(request.user, pk, _posted_id(request, "payment"), unrelated),
                   "Отмечено: платёж к заказам не относится" if unrelated else "Возврат отнесён к заказу",
                   "Об этом платеже уже решено")


@require_POST
@role_required(*ORDER_ROLES)
def order_refund_unlink(request, pk):
    return _action(request, pk, lambda: services.unlink_refund(request.user, pk, _posted_id(request, "payment")),
                   "Возврат отвязан", "Этот возврат уже не отнесён к заказу")


@require_POST
@role_required(*ORDER_ROLES)
def order_condition(request, pk):
    done = request.POST.get("done") == "1"
    return _action(request, pk, lambda: services.mark_condition(request.user, pk, done),
                   "Условие отмечено выполненным" if done else "Отметка выполнения снята", "Уже отмечено")


@require_POST
@role_required(*ORDER_ROLES)
def order_comment(request, pk):
    target = reverse("order_detail", args=[pk]) + "#feed-end"
    try:
        with transaction.atomic():
            duplicate = submit_once.claim(request)
            if duplicate:
                return duplicate            # повторная отправка — комментарий уже добавлен
            services.add_comment(request.user, pk, request.POST.get("text", ""))
            submit_once.remember(request, target)
    except services.OrderError as exc:
        return _fail(request, exc, pk)
    return redirect(target)


@require_POST
@role_required(*ORDER_ROLES)
def order_read(request, pk):
    from apps.tasks.models import Notification
    from apps.tasks.services import visible_notifications

    _order(pk)
    ids = visible_notifications(viewer_for(request)).filter(order_event__order_id=pk, read_at__isnull=True)
    Notification.objects.filter(pk__in=list(ids.values_list("pk", flat=True))).update(read_at=timezone.now())
    return redirect("order_detail", pk=pk)


assert {code for code, _ in OrderEvent.ACTION_CHOICES} >= {rule.event for rule in services.TRANSITIONS.values()}
