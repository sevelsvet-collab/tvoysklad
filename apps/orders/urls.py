from django.urls import path

from . import views

urlpatterns = [
    path("orders/", views.OrderListView.as_view(), name="order_list"),
    path("orders/new/", views.OrderCreateView.as_view(), name="order_create"),
    path("orders/<int:pk>/", views.OrderDetailView.as_view(), name="order_detail"),
    path("orders/<int:pk>/edit/", views.OrderEditView.as_view(), name="order_edit"),
    path("orders/<int:pk>/do/<str:name>/", views.order_action, name="order_action"),
    path("orders/<int:pk>/responsible/", views.order_responsible, name="order_responsible"),
    path("orders/<int:pk>/invoices/link/", views.order_invoice_link, name="order_invoice_link"),
    path("orders/<int:pk>/invoices/unlink/", views.order_invoice_unlink, name="order_invoice_unlink"),
    path("orders/<int:pk>/refunds/link/", views.order_refund_link, name="order_refund_link"),
    path("orders/<int:pk>/refunds/unlink/", views.order_refund_unlink, name="order_refund_unlink"),
    path("orders/<int:pk>/condition/", views.order_condition, name="order_condition"),
    path("orders/<int:pk>/comment/", views.order_comment, name="order_comment"),
    path("orders/<int:pk>/read/", views.order_read, name="order_read"),
]
