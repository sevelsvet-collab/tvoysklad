import time
from functools import lru_cache

from django.conf import settings
from django.urls import NoReverseMatch, resolve, reverse

from . import roles


def assets(request):
    """В разработке добавляет ?v=... к своим CSS/JS, чтобы браузер не держал старую версию.

    В проде версионирование делает ManifestStaticFilesStorage (хэш в имени файла).
    """
    return {"asset_version": str(int(time.time())) if settings.DEBUG else ""}


def site_owner(request):
    """Организация по умолчанию — для страницы входа и публичных страниц.

    SimpleLazyObject: запрос в базу уйдёт только там, где шаблон её выводит.
    """
    from django.utils.functional import SimpleLazyObject

    from .models import Organization

    return {"site_owner": SimpleLazyObject(Organization.get_default)}


@lru_cache(maxsize=None)
def page_roles(url_name):
    """allowed_roles представления страницы (пусто — любой вошедший; у функций роли
    не читаются, такие пункты меню показываются как раньше)."""
    try:
        view = resolve(reverse(url_name)).func
    except NoReverseMatch:
        return ()
    view_class = getattr(view, "view_class", None)
    return tuple(getattr(view_class, "allowed_roles", ()) or ())


def navigation(request):
    """Верхнее меню в стиле МойСклад: разделы + подменю активного раздела.

    Каждый модуль добавляет сюда свои пункты. Пункт с url=None — модуль ещё не готов.
    """
    if not request.user.is_authenticated:
        return {}

    url_name = request.resolver_match.url_name if request.resolver_match else ""
    user = request.user
    user_roles = set(user.groups.values_list("name", flat=True))

    def opens(sub_url_name):
        """Пункт ведёт на страницу, которую пользователь может открыть: те же роли
        (allowed_roles), что проверяет её представление. Иначе пункт не показывается —
        меню не ведёт на «Недостаточно прав»."""
        allowed = page_roles(sub_url_name)
        return user.is_superuser or not allowed or bool(user_roles & set(allowed))

    def section(code, title, icon, submenu, admin_only=False):
        items = []
        for sub_title, sub_url_name, active_prefixes in submenu:
            if sub_url_name and not opens(sub_url_name):
                continue
            items.append({
                "title": sub_title,
                "url": reverse(sub_url_name) if sub_url_name else None,
                "active": any(url_name.startswith(p) for p in active_prefixes) if active_prefixes else False,
            })
        return {
            "code": code, "title": title, "icon": icon,
            "url": next((i["url"] for i in items if i["url"]), None),
            "active": any(i["active"] for i in items),
            "submenu": items,
            "admin_only": admin_only,
        }

    nav = [
        section("dashboard", "Показатели", "bi-graph-up", [
            ("Показатели", "dashboard", ["dashboard"]),
        ]),
        section("tasks", "Задачи", "bi-check2-square", [
            ("Мне", "task_mine", ["task_mine", "task_detail", "task_edit", "task_create"]),
            ("Порученные мной", "task_delegated", ["task_delegated"]),
            ("На проверке", "task_review", ["task_review"]),
            ("Все задачи", "task_all", ["task_all"]),
            ("Уведомления", "task_notifications", ["task_notifications"]),
        ]),
        section("purchases", "Закупки", "bi-cart-plus", [
            ("Приёмки", "receipt_list", ["receipt_"]),
            ("Возвраты поставщикам", "supplier_return_list", ["supplier_return_"]),
        ]),
        section("sales", "Продажи", "bi-cart-check", [
            ("Заказы", "order_list", ["order_"]),
            ("Счета покупателям", "invoice_list", ["invoice_"]),
            ("Отгрузки", "shipment_list", ["shipment_"]),
            ("Возвраты покупателей", "customer_return_list", ["customer_return_"]),
        ]),
        section("catalog", "Товары", "bi-box-seam", [
            ("Товары и услуги", "product_list", ["product_", "group_"]),
            ("Импорт", "catalog_import", ["catalog_import"]),
        ]),
        section("stock", "Склад", "bi-hdd-stack", [
            ("Остатки", "balance_list", ["balance_"]),
            ("Перемещения", "transfer_list", ["transfer_"]),
            ("Оприходования", "adjustment_list_income", ["adjustment_list_income", "adjustment_create_income"]),
            ("Списания", "adjustment_list_expense", ["adjustment_list_expense", "adjustment_create_expense"]),
        ]),
        section("partners", "Контрагенты", "bi-people", [
            ("Контрагенты", "counterparty_list", ["counterparty_"]),
            ("Договоры", "contract_list", ["contract_list", "contract_edit", "contract_create"]),
            ("Шаблоны договоров", "contract_template_list", ["contract_template_"]),
            ("Импорт", "partners_import", ["partners_import"]),
        ]),
        section("money", "Деньги", "bi-cash-stack", [
            ("Платежи", "payment_list", ["payment_"]),
            ("Счета и кассы", "account_list", ["account_"]),
            ("Взаиморасчёты", "settlements", ["settlements"]),
            ("Корректировки", "correction_list", ["correction_list", "cash_correction_", "bank_correction_", "account_correction_", "settlement_correction_"]),
        ]),
        section("reports", "Отчёты", "bi-bar-chart", [
            ("Продажи и прибыль", "report_sales", ["report_sales"]),
            ("Движение денег", "report_cashflow", ["report_cashflow"]),
            ("Серийные номера", "report_serials", ["report_serial"]),
        ]),
        section("settings", "Настройки", "bi-gear", [
            ("Организации", "organization_list", ["organization_"]),
            ("Склады", "warehouse_list", ["warehouse_"]),
            ("Пользователи", "user_list", ["user_list"]),
            ("Нумерация документов", "numbering_settings", ["numbering_"]),
        ], admin_only=True),
    ]

    if not request.user.has_role(roles.ROLE_ADMIN):
        nav = [s for s in nav if not s["admin_only"]]
        # «Все задачи» — только администратору; без роли задачи недоступны вовсе
        all_tasks = reverse("task_all")
        for s in nav:
            if s["code"] == "tasks":
                s["submenu"] = [i for i in s["submenu"] if i["url"] != all_tasks]
        if not request.user.has_role(*roles.ALL_ROLES):
            nav = [s for s in nav if s["code"] != "tasks"]
    nav = [s for s in nav if s["submenu"]]          # раздел без доступных пунктов не показываем

    active_section = next((s for s in nav if s["active"]), None)
    return {"nav_sections": nav, "nav_active": active_section}
