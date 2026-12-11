from django import forms
from django.contrib import admin

from apps.core import numbering
from apps.inventory.admin_guard import StockDocumentAdmin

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
    form = InvoiceAdminForm
    list_display = ("number", "date", "organization", "customer", "status", "paid_amount")
    list_filter = ("status", "organization")
    readonly_fields = ("number",)
    inlines = [InvoiceLineInline]


class ShipmentLineInline(admin.TabularInline):
    model = ShipmentLine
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
    extra = 0


@admin.register(CustomerReturn)
class CustomerReturnAdmin(StockDocumentAdmin):
    list_display = ("number", "date", "customer", "warehouse", "status")
    list_filter = ("status", "warehouse")
    inlines = [CustomerReturnLineInline]
