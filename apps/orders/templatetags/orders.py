"""Заказы в карточках счёта и контрагента — только тем, кому заказы открыты."""
from django import template
from django.urls import reverse

from apps.tasks.access import viewer_for

from ..access import can_open
from ..models import Order

register = template.Library()


def _allowed(context, obj):
    request = context.get("request")
    return (request is not None and request.user.is_authenticated and obj is not None and getattr(obj, "pk", None)
            and can_open(viewer_for(request)))


@register.simple_tag(takes_context=True)
def invoice_order(context, invoice):
    """Заказ, с которым связан счёт, или None."""
    if not _allowed(context, invoice):
        return None
    return Order.objects.filter(invoice_links__invoice=invoice).first()


@register.simple_tag(takes_context=True)
def customer_orders(context, counterparty):
    if not _allowed(context, counterparty):
        return {"enabled": False}
    return {
        "enabled": True,
        "active": Order.objects.filter(customer=counterparty, status__in=Order.ACTIVE).order_by("-pk")[:10],
        "create_url": f"{reverse('order_create')}?customer={counterparty.pk}",
    }
