"""Скачивание печатных форм отмеченных в списке документов одним архивом (apps/documents/archive.py)."""
import logging

from django.http import JsonResponse
from django.views.decorators.http import require_POST

from apps.core.permissions import role_required

from . import archive
from .views import INVOICE_ROLES, SHIPMENT_ROLES

logger = logging.getLogger(__name__)


def _archive(request, section):
    """Архив (application/zip) или причина отказа — JSON для окна списка (static/js/archive-download.js).
    Ответ с ошибкой страницу не меняет: отметки, фильтры и прокрутка остаются."""
    try:
        choice, documents = archive.choose(section, request.user, request.POST)
        return archive.respond(request, choice, documents)
    except archive.ArchiveError as exc:
        error = exc
    except OSError:                          # временный файл: нет места или доступа
        logger.exception("Архив не записан во временный файл")
        error = archive.ArchiveError(f"Серверу не удалось записать архив. Сообщите администратору. {archive.NOT_CREATED}", 500)
    return JsonResponse({"error": error.message, "documents": error.documents[:archive.SHOWN],
                         "more": max(0, len(error.documents) - archive.SHOWN)}, status=error.status)


@require_POST
@role_required(*INVOICE_ROLES)
def invoices_archive(request):
    return _archive(request, archive.INVOICES)


@require_POST
@role_required(*SHIPMENT_ROLES)
def shipments_archive(request):
    return _archive(request, archive.SHIPMENTS)
