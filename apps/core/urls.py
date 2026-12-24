from django.urls import path

from . import views, views_numbering, views_sections

urlpatterns = [
    path("", views.DashboardView.as_view(), name="dashboard"),

    # Раздел верхнего меню: вкладку выбирает сервер (apps/core/sections.py)
    path("section/<slug:code>/", views_sections.section_home, name="section_home"),
    path("section/<slug:code>/start/", views_sections.section_start, name="section_start"),

    # Публичные страницы — открыты без входа
    path("about/", views.AboutView.as_view(), name="about"),
    path("privacy/", views.PrivacyView.as_view(), name="privacy"),
    path("robots.txt", views.robots_txt, name="robots_txt"),

    path("settings/organizations/", views.OrganizationListView.as_view(), name="organization_list"),
    path("settings/organizations/new/", views.OrganizationCreateView.as_view(), name="organization_create"),
    path("settings/organizations/<int:pk>/", views.OrganizationUpdateView.as_view(), name="organization_edit"),

    path("settings/warehouses/", views.WarehouseListView.as_view(), name="warehouse_list"),
    path("settings/warehouses/new/", views.WarehouseCreateView.as_view(), name="warehouse_create"),
    path("settings/warehouses/<int:pk>/", views.WarehouseUpdateView.as_view(), name="warehouse_edit"),

    path("settings/users/", views.UserListView.as_view(), name="user_list"),

    # Нумерация документов по организациям (apps/core/numbering.py): только администратор
    path("settings/numbering/", views_numbering.NumberingSettingsView.as_view(), name="numbering_settings"),
    path("settings/numbering/mode/", views_numbering.numbering_mode, name="numbering_mode"),
    path("settings/numbering/next/", views_numbering.numbering_next, name="numbering_next"),
]
