"""Архив печатных форм выбранных документов: каждый документ — отдельный PDF в одном ZIP.

Правило — весь пакет или понятная ошибка: архив собирается целиком до начала ответа, поэтому
неполный архив не выдаётся ни при какой ошибке (ArchiveError — сообщение пользователю, ответ без
файла). PDF — те же, что при печати из карточки (views.PrintForm, views.form_pdf). Документы только
читаются: ничего не записывается, не проводится и не нумеруется.

Пределы. PDF собирает процесс, который отвечает на запрос: фоновых задач в программе нет. На
сервере три таких процесса (gunicorn, sync), и запрос дольше 120 с обрывается вместе с процессом.
Поэтому:
  • документов — не больше MAX_DOCUMENTS. На проверочной версии (WeasyPrint 70.0) короткий документ
    занимал до 2 с, 40–45 строк — около 2 с, 105–120 строк — 2–8 с. По этой оценке двадцать
    обычных — до 40 с, двадцать длинных могут не уложиться в MAX_SECONDS и получат отказ;
  • формирование — не дольше MAX_SECONDS: столько же остаётся на последний PDF и передачу файла;
  • файл — не больше MAX_BYTES, чтобы успеть его передать;
  • одновременно — один архив на сервер (_slot), остальные процессы обслуживают программу.
Размер страницы списка (20/50/100) с пределом не связан.

Память: в ней один PDF; архив пишется во временный файл без имени в папке (на Linux — удалён сразу
после создания), вне media. Файл и место освобождаются, когда ответ передан или оборвался, а если
процесс убит — системой.
"""
import logging
import tempfile
import time
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.core.files import locks
from django.http import FileResponse
from django.utils import timezone

from apps.core.bulk import InvalidIds, parse_ids

from . import views
from .filenames import archive_names, content_disposition

logger = logging.getLogger(__name__)

MAX_DOCUMENTS = 20
MAX_SECONDS = 60
MAX_BYTES = 25 * 1024 * 1024
SHOWN = 5                 # столько документов называет сообщение об ошибке

NOT_CREATED = "Архив не создан, документы не изменились."


class ArchiveError(Exception):
    """Архива не будет: message — пользователю, documents — названия документов, о которых речь."""

    def __init__(self, message, status, documents=()):
        super().__init__(message)
        self.message, self.status, self.documents = message, status, list(documents)


@dataclass(frozen=True)
class Choice:
    """Форма, доступная в архиве: сама форма, имя архива и пояснение в окне."""

    form: views.PrintForm
    plural: str
    note: str
    nothing: str               # чего не хватает документу, к которому форма неприменима

    @property
    def code(self):
        return self.form.code

    @property
    def title(self):
        return self.form.kind


@dataclass(frozen=True)
class Section:
    """Список, из которого скачивают: документы одного вида и их печатные формы."""

    url_name: str
    choices: tuple
    default: str = ""          # форма, выбранная в окне сразу; пусто — пользователь выбирает сам

    @property
    def model(self):
        return self.choices[0].form.model

    @property
    def limit(self):
        return MAX_DOCUMENTS

    def action(self):
        """Действие списка (FilteredListMixin.bulk_actions): открывает окно documents/_archive_dialog.html."""
        return {"label": "Скачать PDF (ZIP)…", "url": self.url_name, "icon": "bi-file-earmark-zip",
                "dialog": "archive-dialog"}


INVOICES = Section("print_invoices_archive", (
    Choice(views.INVOICE_PAYMENT, "Счета на оплату", "без QR-кода — как «Счёт на оплату (PDF)» в карточке",
           "нет строк"),
    Choice(views.INVOICE_PAYMENT_QR, "Счета на оплату с QR-кодом",
           "QR-код — на остаток к оплате. У оплаченных и требующих сверки счетов его не будет, как и в карточке",
           "нет строк"),
), default="invoice")
SHIPMENTS = Section("print_shipments_archive", (
    Choice(views.TORG12, "ТОРГ-12", "только товары, услуги отгрузки не печатаются", "нет товаров"),
    Choice(views.UPD, "УПД", "все строки отгрузки", "нет строк"),
    Choice(views.ACT, "Акты", "только услуги, товары отгрузки не печатаются", "нет услуг"),
    Choice(views.SALES_RECEIPT, "Товарные чеки", "все строки отгрузки, не кассовый чек", "нет строк"),
))


def label(document):
    """«№ 00012 от 03.12.2026 — ООО «Ромашка»» — документ в сообщении тому, кому он доступен."""
    return f"№ {document.number} от {document.date:%d.%m.%Y} — {document.organization.name}"


# ---------- Запрос ----------

def choose(section, user, data):
    """Форма и документы из запроса. Всё, что можно проверить до формирования, — здесь."""
    choice = next((item for item in section.choices if item.code == data.get("form", "")), None)
    if choice is None:
        raise ArchiveError("Выберите печатную форму.", 400)
    try:
        ids = parse_ids(section.model, data.getlist("ids"))
    except InvalidIds:
        raise ArchiveError("В запросе есть некорректный идентификатор. Обновите страницу и отметьте строки заново. "
                           + NOT_CREATED, 400) from None
    if not ids:
        raise ArchiveError("Не выбрано ни одного документа. Отметьте строки списка.", 400)
    if len(ids) > MAX_DOCUMENTS:
        raise ArchiveError(f"Выбрано документов: {len(ids)}, а в одном архиве — не больше {MAX_DOCUMENTS}. "
                           f"Скачайте их частями. {NOT_CREATED}", 400)
    # по дате, от ранних к поздним: порядок не зависит от сортировки списка и порядка отметок
    documents = list(choice.form.documents(user).filter(pk__in=ids).prefetch_related("lines__product")
                     .order_by("date", "time", "pk"))
    if len(documents) != len(ids):
        raise _unavailable()
    empty = [document for document in documents
             if not any(choice.form.prints(line.product) for line in document.lines.all())]
    if empty:
        raise _inapplicable(choice, empty)
    return choice, documents


def _unavailable():
    # какой документ и почему — не говорим: он может быть закрыт для этого пользователя
    return ArchiveError("Часть выбранных документов недоступна: возможно, они удалены. Обновите страницу и "
                        f"отметьте строки заново. {NOT_CREATED}", 404)


def _inapplicable(choice, documents):
    return ArchiveError(f"Форма «{choice.title}» не подходит — печатать нечего, {choice.nothing}. Снимите отметку с "
                        f"этих документов или выберите другую форму. {NOT_CREATED}", 409, map(label, documents))


# ---------- Формирование ----------

@contextmanager
def _slot():
    """Право формировать архив — одно на сервер. Блокировка файла, а не строки базы: её держит
    процесс, и система снимает её, даже если процесс убит. Процессы gunicorn работают в одном
    контейнере; в разных контейнерах права были бы разными."""
    name = f"sklad-archive-{zlib.crc32(str(settings.BASE_DIR).encode()):08x}.lock"
    with open(Path(tempfile.gettempdir()) / name, "ab") as handle:
        if not locks.lock(handle, locks.LOCK_EX | locks.LOCK_NB):
            raise ArchiveError("Сейчас формируется другой архив — ваш прежний или другого пользователя. "
                               "Подождите минуту и повторите. Документы не изменились.", 429)
        try:
            yield
        finally:
            locks.unlock(handle)


class ArchiveResponse(FileResponse):
    """Готовый архив. Временный файл и право формирования — до конца передачи: медленная передача
    тоже занимает процесс сервера."""

    def __init__(self, file, filename, slot):
        self._slot = slot
        super().__init__(file, content_type="application/zip")
        self["Content-Disposition"] = content_disposition(filename, attachment=True)
        self["Cache-Control"] = "private, no-store"

    def close(self):
        try:
            super().close()                  # закрывает временный файл — он удаляется
        finally:
            self._slot.close()


def respond(request, choice, documents):
    """Ответ с полным архивом или ArchiveError. До возврата ответа пользователь не получает ни байта."""
    with ExitStack() as slot, ExitStack() as opened:
        slot.enter_context(_slot())
        file = opened.enter_context(tempfile.TemporaryFile(prefix="sklad-archive-"))
        note = _write(request, choice, documents, file)
        file.seek(0)
        filename = f"{choice.plural} — {len(documents)} шт. — {timezone.localtime():%d.%m.%Y %H-%M}.zip"
        # при ошибке выше файл и право закрываются здесь, дальше за них отвечает ответ
        response = ArchiveResponse(file, filename, slot.pop_all())
        if note:
            response["X-Archive-Note"] = quote(note)        # показывает окно списка (static/js/archive-download.js)
        opened.pop_all()
    return response


def _write(request, choice, documents, file):
    """Собирает архив. Возвращает замечание пользователю о готовом архиве или пусто."""
    started = time.monotonic()
    written_at = timezone.localtime().timetuple()[:6]
    # название — то же, что у одиночной печати: счёт, в котором QR-кода не будет, его и не обещает
    titles = [choice.form.title(document) for document in documents]
    names = archive_names((title, document.organization.name, document.pk)
                          for title, document in zip(titles, documents))
    # PDF уже сжаты: повторное сжатие почти ничего не даёт
    with zipfile.ZipFile(file, "w", zipfile.ZIP_STORED) as archive:
        for done, (chosen, title, name) in enumerate(zip(documents, titles, names)):
            if time.monotonic() - started > MAX_SECONDS:
                logger.warning("Архив «%s»: за %s с готово %s из %s", choice.title, MAX_SECONDS, done, len(documents))
                raise ArchiveError(f"Не успели сформировать архив за {MAX_SECONDS} секунд: готово {done} из "
                                   f"{len(documents)}. Скачайте документы частями. {NOT_CREATED}", 503)
            entry = zipfile.ZipInfo(name, written_at)
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, _pdf(request, choice, chosen, title))
            if file.tell() > MAX_BYTES:
                raise ArchiveError(f"Архив больше {MAX_BYTES // 1024 ** 2} МБ: такой файл сервер может не успеть "
                                   f"передать. Скачайте документы частями. {NOT_CREATED}", 413)
    return _qr_note(choice, documents, titles)


def _qr_note(choice, documents, titles):
    """Выбрана форма с QR-кодом, а в части счетов его нет: сколько таких и как их узнать."""
    without = sum(not title.startswith(choice.form.kind) for title in titles)
    if not without:
        return ""
    return (f"Без QR-кода — {without} из {len(documents)}: по счёту нечего оплачивать, нужна сверка расчётов или у "
            "организации не заполнены банковские реквизиты. Такие файлы названы просто «Счёт на оплату».")


def _pdf(request, choice, chosen, title):
    """PDF одного документа — по данным на этот момент, как при печати из карточки."""
    form = choice.form
    document = form.documents(request.user).filter(pk=chosen.pk).first()
    if document is None:
        raise _unavailable()
    try:
        context = form.context(document)
        # в имени файла уже записаны номер, дата, организация и то, есть ли в счёте QR-код: счёт могли
        # изменить или оплатить, пока формировались предыдущие PDF
        if document.organization_id != chosen.organization_id or form.title(document, context) != title:
            raise ArchiveError(f"Документ изменили, пока формировался архив. Повторите. {NOT_CREATED}", 409,
                               [label(chosen)])
        if not context["rows"]:
            raise _inapplicable(choice, [document])
        pdf = views.form_pdf(request, form, document, context)
        if not pdf.startswith(b"%PDF-"):
            raise ValueError("движок вернул не PDF")
        return pdf
    except ArchiveError:
        raise
    except Exception:
        logger.exception("Архив «%s»: не собран PDF документа id %s", choice.title, document.pk)
        raise ArchiveError("Не удалось сформировать PDF документа. Повторите; если ошибка повторится, снимите с него "
                           f"отметку и сообщите администратору. {NOT_CREATED}", 500, [label(document)]) from None
