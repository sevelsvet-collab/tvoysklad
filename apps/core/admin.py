from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import (
    DocumentNumber,
    NumberingChange,
    NumberingSetting,
    Organization,
    SharedDocumentNumber,
    UsedNumber,
    User,
    Warehouse,
)


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (
        ("Дополнительно", {"fields": ("middle_name", "phone")}),
    )


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "inn", "kpp", "vat_payer", "is_default", "is_active")


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ("name", "address", "is_default", "is_active")


class ReadOnlyAdmin(admin.ModelAdmin):
    """Только просмотр. Счётчики номеров здесь не меняются: понижение или удаление счётчика
    повторно выдало бы номера удалённых документов. Режим и следующий номер счетов —
    «Настройки → Нумерация документов» (с проверкой и журналом)."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DocumentNumber)
class DocumentNumberAdmin(ReadOnlyAdmin):
    list_display = ("organization", "doc_type", "year", "last_number")
    list_filter = ("doc_type", "year")


@admin.register(SharedDocumentNumber)
class SharedDocumentNumberAdmin(ReadOnlyAdmin):
    list_display = ("doc_type", "year", "last_number")


@admin.register(NumberingSetting)
class NumberingSettingAdmin(ReadOnlyAdmin):
    list_display = ("doc_type", "mode", "changed_at", "changed_by")


@admin.register(UsedNumber)
class UsedNumberAdmin(ReadOnlyAdmin):
    list_display = ("doc_type", "year", "organization", "number", "doc_id", "created_at")
    list_filter = ("doc_type", "year", "organization")
    search_fields = ("number",)


@admin.register(NumberingChange)
class NumberingChangeAdmin(ReadOnlyAdmin):
    list_display = ("created_at", "doc_type", "action", "year", "scope", "old_value", "new_value", "user")
