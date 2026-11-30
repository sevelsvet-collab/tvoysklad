"""Права на заказы — по ролям на момент запроса.

Видят заказы администратор и менеджер — те же роли, что открывают счёт покупателю.
Управляет заказом ответственный или администратор. Роль потеряна — заказ закрыт,
даже если пользователь его автор или ответственный. Назначенная задача права на
заказ не даёт (apps/tasks/access.py).
"""
from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.tasks.access import ORDER_ROLES, Viewer


def can_open(viewer):
    """Раздел «Заказы» и любая карточка заказа."""
    return viewer.order_allowed


def can_manage(viewer, order):
    """Правка, состояния, счета и возвраты, ответственный."""
    return can_open(viewer) and (viewer.is_admin or order.responsible_id == viewer.pk)


def can_mark_condition(viewer, order):
    return can_manage(viewer, order) or (can_open(viewer) and order.condition_owner_id == viewer.pk)


def order_staff():
    """Кого можно сделать ответственным: действующие сотрудники с правом на заказы."""
    User = get_user_model()
    return (User.objects.filter(is_active=True)
            .filter(Q(is_superuser=True) | Q(groups__name__in=ORDER_ROLES))
            .distinct().order_by("first_name", "last_name", "username"))


def is_order_staff(user):
    if user is None:
        return False
    fresh = get_user_model().objects.filter(pk=user.pk).first()
    return fresh is not None and can_open(Viewer(fresh))
