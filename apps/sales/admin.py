from django.contrib import admin, messages
from django.db import transaction
from django.http import HttpResponseRedirect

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


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    """Выставленный счёт — только просмотр, как проведённые складские документы: статус и строки меняет
    программа, со своими проверками. «Оплачено» ведут платежи. Удаление — по правилу модели
    (invoice_links): счёт со связанными платежами или отгрузками не удаляется."""

    list_display = ("number", "date", "customer", "status", "paid_amount")
    list_filter = ("status",)
    readonly_fields = ("status", "paid_amount")
    inlines = [InvoiceLineInline]

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.is_posted:
            return False
        return super().has_change_permission(request, obj)

    def get_deleted_objects(self, objs, request):
        """Связанные платежи и отгрузки — среди того, что мешает удалению: страница подтверждения
        показывает их и не предлагает удалить."""
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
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
    # основание в ТОРГ-12 меняется в карточке отгрузки — с проверкой пустого текста
    readonly_fields = ("torg12_basis",)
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
