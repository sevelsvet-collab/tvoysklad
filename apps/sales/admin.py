from django import forms
from django.apps import apps
from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils.text import capfirst

from apps.core import numbering
from apps.core.forms import LineAdminForm
from apps.inventory.admin_guard import StockDocumentAdmin

from . import invoice_links
from .models import (
    CustomerReturn,
    CustomerReturnLine,
    Invoice,
    InvoiceLine,
    Shipment,
    ShipmentLine,
)


class InvoiceLineInline(admin.TabularInline):
    model = InvoiceLine
    form = LineAdminForm
    extra = 0


class InvoiceAdminForm(forms.ModelForm):
    """Форма счёта в админке. Номер здесь не вводится (только просмотр): новый счёт получает
    следующий номер ряда, вписать или сменить номер можно в карточке счёта. Смена организации
    или даты на другой год оставляет номер — он проверяется в новом ряду (apps/core/numbering.py).
    Админка проверяет и сохраняет форму в одной транзакции, поэтому проверка здесь берёт
    блокировки в общем порядке (строка счёта → ряд) и держит их до записи: одновременно занять
    этот номер никто не успеет, ошибка показывается у поля, а не ошибкой сервера."""

    class Meta:
        model = Invoice
        exclude = ("number",)

    def clean(self):
        cleaned = super().clean()
        organization, date = cleaned.get("organization"), cleaned.get("date")
        problem = numbering.check(self.instance, self.instance.number, organization, date, lock=True)
        if problem is not None and self.instance.pk is None:
            # новый счёт: номер не выдаётся (ряд исчерпан или остановлен) — ошибка формы, не ошибка сервера
            self.add_error(None, f"{problem.text}. В админке номер не вводится: создайте счёт в разделе «Счета "
                                 "покупателям» и впишите свободный номер вручную.")
        elif problem is not None:
            target = "organization" if "organization" in self.changed_data else "date"
            self.add_error(target, f"{problem.text} В админке номер не меняется: смените номер в карточке "
                                   "счёта или верните прежнюю организацию и год даты.")
        return cleaned


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    """Выставленный счёт — только просмотр, как проведённые складские документы: статус и строки меняет
    программа, со своими проверками. «Оплачено» ведут платежи. Номер — только просмотр (InvoiceAdminForm).
    Удаление — по правилу модели (invoice_links): счёт со связанными платежами или отгрузками не удаляется."""

    form = InvoiceAdminForm
    list_display = ("number", "date", "organization", "customer", "status", "paid_amount")
    list_filter = ("status", "organization")
    readonly_fields = ("number", "status", "paid_amount")
    inlines = [InvoiceLineInline]

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_posted:
            return False
        return super().has_change_permission(request, obj)

    def get_deleted_objects(self, objs, request):
        """Связанные платежи и отгрузки — среди того, что мешает удалению: страница подтверждения
        показывает их и не предлагает удалить. Django находит их и сам (PROTECT), но показывает номер и тому, кому
        документ закрыт, а при проведённом документе вместо списка пишет о нехватке прав на его удаление —
        поэтому здесь только список invoice_links."""
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        names = {str(apps.get_model(label)._meta.verbose_name) for label in invoice_links.LINKED_MODELS}
        protected = [item for item in protected if not str(item).startswith(tuple(f"{capfirst(name)}: " for name in names))]
        perms_needed = {name for name in perms_needed if str(name) not in names}
        for document in invoice_links.linked([invoice.pk for invoice in objs]):
            options = document._meta
            allowed = request.user.has_perm(f"{options.app_label}.view_{options.model_name}")
            protected.append(str(document) if allowed else f"{options.verbose_name} (нет доступа)")
        return to_delete, model_count, perms_needed, protected

    def delete_view(self, request, object_id, extra_context=None):
        return self._refused(request, lambda: super(InvoiceAdmin, self).delete_view(request, object_id, extra_context))

    def changelist_view(self, request, extra_context=None):
        return self._refused(request, lambda: super(InvoiceAdmin, self).changelist_view(request, extra_context))

    def _refused(self, request, view):
        """Документ связали со счётом между подтверждением и удалением: сообщение, а не ошибка 500."""
        try:
            with transaction.atomic():
                return view()
        except invoice_links.InvoiceInUse as exc:
            self.message_user(request, str(exc), messages.ERROR)
            return HttpResponseRedirect(request.path)


class ShipmentLineInline(admin.TabularInline):
    model = ShipmentLine
    form = LineAdminForm
    extra = 0


@admin.register(Shipment)
class ShipmentAdmin(StockDocumentAdmin):
    list_display = ("number", "date", "customer", "warehouse", "status")
    list_filter = ("status", "warehouse")
    # основание в ТОРГ-12 меняется в карточке отгрузки — с проверкой пустого текста и режима
    readonly_fields = ("torg12_basis", "torg12_basis_blank")
    inlines = [ShipmentLineInline]


class CustomerReturnLineInline(admin.TabularInline):
    model = CustomerReturnLine
    form = LineAdminForm
    extra = 0


@admin.register(CustomerReturn)
class CustomerReturnAdmin(StockDocumentAdmin):
    list_display = ("number", "date", "customer", "warehouse", "status")
    list_filter = ("status", "warehouse")
    inlines = [CustomerReturnLineInline]
