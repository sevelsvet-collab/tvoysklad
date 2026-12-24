"""Нумерация документов по организациям (п. 13, docs/organization-numbering-plan.md).

По этим правилам пока нумеруются только счета покупателям (SERIES). Остальные виды — как
раньше (models.assign_document_number): их подключение — следующие этапы плана.

Понятия
    * Ряд номеров — вид документа + год ДАТЫ документа + область. Область — организация
      в раздельном режиме или все организации в общем (NumberingSetting.mode). Документ
      прошлого года нумеруется в ряду прошлого года и счётчик текущего года не двигает.
    * Номер для сравнения (number_key). Номер из одних цифр 0–9 — число: ведущие нули и пробелы
      по краям не различаются, «120», «00120» и « 120 » — один номер. Остальное — текст как есть
      после обрезки пробелов по краям, регистр учитывается: «А-15», «²», «١٢». Хранимый номер
      не переписывается: «00120» остаётся «00120».
    * Диапазон чисел — до MAX_DIGITS (18) значащих цифр, то есть до MAX_VALUE
      (999 999 999 999 999 999); ведущие нули цифр не добавляют. Счётчики и учёт — bigint на
      PostgreSQL и SQLite (до 9 223 372 036 854 775 807): MAX_VALUE + 1 тоже помещается, переполнения
      нет. НОВЫЙ числовой номер больше MAX_VALUE отклоняется до записи (NumberingError) — текстом
      он не становится. Номер длиннее поля документа — тоже отказ до записи.
    * Значения вне диапазона, записанные раньше (прежней версией или в обход): номер документа
      больше MAX_VALUE, такой же номер в учёте, счётчик больше MAX_VALUE. Они остаются как есть,
      заняты и сравниваются как числа, но автоматическую выдачу их ряда останавливают
      (beyond_range → NumberingError) до решения администратора; общий режим при них не
      включается. Ручной свободный номер в таком ряду можно. Отчёт — manage.py numbering_report.
    * Занятость. Номер занят в ряду, если в области за год есть ДРУГОЙ документ этого вида
      с тем же номером для сравнения или номер записан в учёте использованных (UsedNumber)
      за другим документом: удалённым или сменившим номер, организацию или год.
    * Следующий автоматический номер области = наибольшее из (счётчики области, наибольший
      номер в учёте, наибольший номер существующих документов) + 1. Считается только под
      блокировкой ряда — не «MAX + 1» без защиты. В общем режиме область — все организации:
      учитываются общий счётчик и счётчики всех организаций. Счётчики не уменьшаются.
    * Ручной номер: любой свободный в ряду, в том числе меньше следующего автоматического —
      счётчик назад не двигается. Число выше счётчика поднимает счётчик организации (и общий
      в общем режиме), поэтому автоматическая выдача продолжится после него; ручной MAX_VALUE
      исчерпывает ряд (дальше — только вручную). Порога «слишком большой» нет: карточка заранее
      показывает, каким станет следующий автоматический номер (manual_preview, без резерва),
      после сохранения — фактический (numbering_note).

Когда номер проверяется и записывается
    Создание документа; изменение номера для сравнения, организации или года даты сохранённого
    документа (пустой номер — выдать следующий). Номер прежний, если совпадают организация,
    год и номер для сравнения (same_number): « 13» → «13» и «7» → «00007» у того же документа —
    только другое написание, нумерацию не трогает. Сохранение без этих изменений блокировку ряда
    не берёт: документ с историческим повтором сохраняется как есть, чужую запись учёта не
    получает. Прежний номер документа при изменении остаётся в учёте — повторно не выдаётся.

Блокировки — один порядок для всех путей:
    строка самого документа (если он уже сохранён) → строка режима вида (NumberingSetting,
    SELECT … FOR UPDATE) → счётчики → учёт использованных.
    Счёт из отгрузки: строка отгрузки → затем то же. Путей «ряд счетов → строка счёта или
    отгрузки» нет. Проверка, расчёт, запись документа и учёта — в одной транзакции:
    откат транзакции откатывает и номер (он достанется следующему документу).

Гарантии (docs/organization-numbering-plan.md, «Защита»):
    * База: уникальный индекс учёта (вид, год, организация, номер). Номер документа
      записывается в учёт в той же транзакции; строка с тем же номером за ДРУГИМ документом —
      отказ (after_save), даже если блокировка ряда была обойдена: одновременная вставка того же
      ключа ждёт на индексе завершения первой транзакции. Так новый повтор внутри организации
      и года не записывается через save() в обоих режимах.
    * Сервис под блокировкой ряда: уникальность по всем организациям в общем режиме, следующий
      номер, счётчики, переключение режима и повышение следующего номера. Этого ограничение базы
      не гарантирует: уникального индекса по всем организациям сейчас нет (исторические
      совпадения разных организаций сохраняются; возможное усиление — отдельный реестр новых
      назначений, план, «Защита»).
    * Мимо обеих гарантий: запись без Invoice.save() — QuerySet.update/bulk_create, загрузка
      фикстур, SQL, прежняя версия программы. Учёт не ведётся, общий режим не проверяется.

На SQLite (локальная разработка) SELECT … FOR UPDATE не блокирует; запись в файл базы
последовательна — одновременная запись получает «database is locked», а не дубль.
"""
import hashlib
import json
from dataclasses import dataclass, field

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import BigIntegerField, Count, Max, Q
from django.db.models.functions import Cast, Trim
from django.utils import timezone

MAX_DIGITS = 18
MAX_VALUE = 10 ** MAX_DIGITS - 1          # 999 999 999 999 999 999; bigint на обеих базах — до 9,22·10^18
NUMBERING_FIELDS = ("number", "organization", "date")


def spaced(value):
    """Число с пробелами между разрядами — для сообщений: «999 999 999 999 999 999»."""
    return f"{value:,}".replace(",", " ")


# ---------- номер для сравнения

def number_key(number):
    """(ключ сравнения, числовое значение или None).

    Только цифры 0–9 — число: «n:» + цифры без ведущих нулей; значение — если значащих цифр не
    больше MAX_DIGITS (иначе None: число вне диапазона, но ключ остаётся числовым — «0…05» и «5»
    по-прежнему один номер). Иначе текст: «t:» + номер без пробелов по краям."""
    text = (number or "").strip()
    if text and text.isascii() and text.isdigit():
        digits = text.lstrip("0") or "0"
        return "n:" + digits, int(digits) if len(digits) <= MAX_DIGITS else None
    return "t:" + text, None


def format_number(value):
    """Автоматический номер: «00001»; после 99 999 — шесть цифр и больше, как раньше."""
    return f"{value:05d}"


def _number_q(key):
    """Документы с этим номером для сравнения (существующие строки документов)."""
    if key.startswith("n:"):
        digits = key[2:]
        pattern = r"^\s*0+\s*$" if digits == "0" else rf"^\s*0*{digits}\s*$"
        return Q(number__regex=pattern)
    return Q(number=key[2:])


NUMERIC_NUMBER = rf"^\s*0*[0-9]{{1,{MAX_DIGITS}}}\s*$"          # число со значением не больше MAX_VALUE
OVERSIZED_NUMBER = rf"^\s*0*[1-9][0-9]{{{MAX_DIGITS},}}\s*$"   # число больше MAX_VALUE


def same_number(stored, number, organization_id, year):
    """Номер документа прежний: та же организация, год и номер для сравнения — « 13» и «13»,
    «7» и «00007» у одного документа отличаются только написанием."""
    return ((organization_id, year) == (stored.organization_id, stored.date.year)
            and number_key(number)[0] == number_key(stored.number)[0])


def invalid_number(series, number):
    """Почему новый номер нельзя записать (текст) или None. Проверяется до записи: в базу не
    попадает ни документ, ни учёт, счётчики не меняются."""
    limit = series.model._meta.get_field("number").max_length
    if len(number) > limit:
        return f"Номер длиннее {limit} знаков — укажите номер короче. Документ не сохранён"
    key, value = number_key(number)
    if key.startswith("n:") and value is None:
        return (f"Номер {number} не принят: числовой номер — не больше {MAX_DIGITS} значащих цифр "
                f"(наибольший {spaced(MAX_VALUE)}; ведущие нули не считаются). Текстом такой номер не "
                "сохраняется — укажите меньшее число. Документ не сохранён")
    return None


# ---------- виды документов по новым правилам

@dataclass(frozen=True)
class Series:
    doc_type: str           # ключ ряда: DocumentNumber.doc_type, UsedNumber.doc_type
    model_label: str
    title: str              # «Счёт покупателю»
    plural: str             # «Счета покупателям»
    noun: str               # «счёт» — в тексте сообщений
    card_url: str

    @property
    def model(self):
        return apps.get_model(self.model_label)


SERIES = {
    "invoice": Series("invoice", "sales.Invoice", "Счёт покупателю", "Счета покупателям", "счёт", "invoice_edit"),
}

# Остальные ряды — по действующим счётчикам (docs/organization-numbering-plan.md, 1.2): пока
# раздельная нумерация, как раньше. Порядок — как в плане.
OTHER_SERIES = [
    ("shipment", "Отгрузки"), ("customer_return", "Возвраты покупателей"), ("receipt", "Приёмки"),
    ("supplier_return", "Возвраты поставщикам"), ("transfer", "Перемещения"),
    ("adjustment_income", "Оприходования"), ("adjustment_expense", "Списания"),
    ("payment_incoming", "Входящие платежи"), ("payment_outgoing", "Исходящие платежи"),
    ("account_correction", "Корректировки остатков денег"),
    ("settlement_correction", "Корректировки взаиморасчётов"),
    ("customer_order", "Заказы покупателей"), ("contract", "Договоры"),
]


def series_for(model_or_doc):
    """Ряд по новым правилам для модели или документа; None — вид нумеруется как раньше."""
    label = model_or_doc._meta.label
    return next((series for series in SERIES.values() if series.model_label == label), None)


def _model(name):
    return apps.get_model("core", name)


# ---------- ошибки

class NumberTaken(ValidationError):
    """Номер занят в ряду документа. Текст — для поля номера; conflict — что его занимает."""

    def __init__(self, text, conflict=None, area=None):
        super().__init__({"number": [text]})
        self.text = text
        self.conflict = conflict
        self.area = area


class NumberingError(ValidationError):
    """Номер не выдан (ряд исчерпан и т. п.). Текст — для поля номера."""

    def __init__(self, text):
        super().__init__({"number": [text]})
        self.text = text


# ---------- режим и блокировка ряда

def current_mode(doc_type):
    """Режим без блокировки — для подсказок и предпросмотра (не для решения о номере)."""
    setting = _model("NumberingSetting").objects.filter(doc_type=doc_type).first()
    return setting.mode if setting else _model("NumberingSetting").MODE_ORGANIZATION


def lock_series(doc_type):
    """Строка режима вида под блокировкой до конца текущей транзакции.

    Создаётся при первом обращении (миграция создаёт её для счетов, но тесты с живым сервером
    очищают базу): одновременное создание — уникальный индекс, проигравший перечитывает."""
    if not connection.in_atomic_block:
        raise RuntimeError("Нумерация документов: блокировка ряда только внутри транзакции")
    setting_model = _model("NumberingSetting")
    rows = setting_model.objects.filter(doc_type=doc_type)
    if connection.features.has_select_for_update:
        rows = rows.select_for_update()
    setting = rows.first()
    if setting is None:
        try:
            with transaction.atomic():
                setting_model.objects.create(doc_type=doc_type)
        except IntegrityError:
            pass
        setting = rows.all().first()
    return setting


# ---------- области и расчёт следующего номера

@dataclass(frozen=True)
class Area:
    """Ряд: вид, год и область (organization_id — организация в раздельном режиме; None — общий)."""
    doc_type: str
    year: int
    organization_id: int | None
    shared: bool

    @property
    def series(self):
        return SERIES[self.doc_type]


def area_for(doc_type, mode, organization_id, year):
    shared = mode == _model("NumberingSetting").MODE_SHARED
    return Area(doc_type, year, None if shared else organization_id, shared)


def _organization_name(organization_id):
    organization = _model("Organization").objects.filter(pk=organization_id).first()
    return organization.name if organization else f"организация {organization_id}"


def area_label(area, organization_name=None):
    if area.shared:
        return f"все организации, {area.year} год"
    name = organization_name or _organization_name(area.organization_id)
    return f"«{name}», {area.year} год"


def _documents(area):
    rows = area.series.model.objects.filter(date__year=area.year)
    return rows if area.shared else rows.filter(organization_id=area.organization_id)


def counters_max(area):
    """Наибольший из счётчиков области: в общем — общий и всех организаций за год."""
    counters = _model("DocumentNumber").objects.filter(doc_type=area.doc_type, year=area.year)
    if area.shared:
        own = counters.aggregate(m=Max("last_number"))["m"] or 0
        shared = (_model("SharedDocumentNumber").objects.filter(doc_type=area.doc_type, year=area.year)
                  .values_list("last_number", flat=True).first() or 0)
        return max(own, shared)
    return (counters.filter(organization_id=area.organization_id).values_list("last_number", flat=True).first()
            or 0)


def used_max(area):
    rows = _model("UsedNumber").objects.filter(doc_type=area.doc_type, year=area.year, value__isnull=False)
    if not area.shared:
        rows = rows.filter(organization_id=area.organization_id)
    return rows.aggregate(m=Max("value"))["m"] or 0


def documents_max(area):
    """Наибольший номер-число существующих документов области (значение до MAX_VALUE)."""
    value = (_documents(area).filter(number__regex=NUMERIC_NUMBER)
             .aggregate(m=Max(Cast(Trim("number"), BigIntegerField())))["m"])
    return value or 0


def last_used(area):
    """Наибольшее из счётчиков и использованных номеров области — «выдано до»."""
    return max(counters_max(area), used_max(area), documents_max(area))


def beyond_range(area, limit=3):
    """Значения области больше MAX_VALUE, записанные раньше (прежней версией или в обход): номера
    документов, номера в учёте, счётчики. Список описаний; пусто — таких нет. Новая версия такие
    значения не записывает (invalid_number, MAX_VALUE в счётчиках)."""
    found = []
    counters = _model("DocumentNumber").objects.filter(doc_type=area.doc_type, year=area.year,
                                                        last_number__gt=MAX_VALUE).select_related("organization")
    if not area.shared:
        counters = counters.filter(organization_id=area.organization_id)
    found += [f"счётчик «{row.organization.name}» — {row.last_number}" for row in counters.order_by("pk")[:limit]]
    if area.shared:
        found += [f"общий счётчик — {value}" for value in _model("SharedDocumentNumber").objects.filter(
            doc_type=area.doc_type, year=area.year, last_number__gt=MAX_VALUE).values_list("last_number", flat=True)]
    found += [f"{area.series.noun} id {pk} № {number.strip()}" for pk, number in _documents(area).filter(
        number__regex=OVERSIZED_NUMBER).order_by("pk").values_list("pk", "number")[:limit]]
    used = _model("UsedNumber").objects.filter(doc_type=area.doc_type, year=area.year, key__startswith="n:",
                                               value__isnull=True)
    if not area.shared:
        used = used.filter(organization_id=area.organization_id)
    found += [f"использованный номер {number} (документ id {doc_id})"
              for number, doc_id in used.order_by("pk").values_list("number", "doc_id")[:limit]]
    return found


def stopped_text(area, found):
    return (f"Автоматическая выдача в ряду {area_label(area)} остановлена: есть значения больше "
            f"{spaced(MAX_VALUE)}, записанные раньше ({'; '.join(found)}). Они не изменены и остаются занятыми; "
            "выдача возобновится после решения администратора (отчёт: manage.py numbering_report). "
            "Свободный номер можно вписать вручную")


def next_value(area):
    """Следующий автоматический номер области. Под блокировкой ряда — решение; без неё —
    только подсказка (не резервирует номер). NumberingError — выдача невозможна: ряд исчерпан
    или в нём есть значения вне диапазона (beyond_range). Повтор этого не меняет."""
    found = beyond_range(area)
    if found:
        raise NumberingError(stopped_text(area, found))
    value = last_used(area) + 1
    if value > MAX_VALUE:
        raise NumberingError(f"Ряд номеров {area_label(area)} исчерпан: следующий автоматический номер был бы "
                             f"больше {spaced(MAX_VALUE)} ({MAX_DIGITS} цифр). Автоматическая выдача в этом ряду "
                             "невозможна — повторное сохранение не поможет. Впишите свободный номер вручную")
    return value


def preview_next(doc_type, organization_id, year):
    """Подсказка «следующий будет» без блокировки: номер не резервируется."""
    area = area_for(doc_type, current_mode(doc_type), organization_id, year)
    try:
        return format_number(next_value(area))
    except NumberingError:
        return None


# ---------- занятость

@dataclass
class Conflict:
    number: str             # как записан у занявшего
    organization: str
    document: object = None     # существующий документ; None — номер в учёте использованных
    deleted: bool = False       # в учёте за документом, которого больше нет


def find_conflict(area, key, exclude_pk=None):
    """Что занимает номер в ряду (None — свободен). exclude_pk — сам документ: его записи и
    его прежние номера ему не мешают."""
    documents = _documents(area).filter(_number_q(key))
    if exclude_pk:
        documents = documents.exclude(pk=exclude_pk)
    document = documents.select_related("organization").order_by("pk").first()
    if document is not None:
        return Conflict(document.number, document.organization.name, document)
    rows = _model("UsedNumber").objects.filter(doc_type=area.doc_type, year=area.year, key=key)
    if not area.shared:
        rows = rows.filter(organization_id=area.organization_id)
    if exclude_pk:
        rows = rows.exclude(doc_id=exclude_pk)
    row = rows.select_related("organization").order_by("pk").first()
    if row is None:
        return None
    exists = area.series.model.objects.filter(pk=row.doc_id).exists()
    return Conflict(row.number, row.organization.name, None, deleted=not exists)


def conflict_text(area, number, conflict):
    series = area.series
    if conflict.document is not None:
        doc = conflict.document
        text = (f"Номер {number} уже занят: {series.noun} № {doc.number} от {doc.date:%d.%m.%Y} — "
                f"«{conflict.organization}».")
        if doc.number.strip() != number:
            text += f" «{number}» и «{doc.number.strip()}» — один номер: ведущие нули не различаются."
    else:
        reason = ("такой документ удалён" if conflict.deleted
                  else "документ, у которого он был, получил другой номер, организацию или год")
        text = (f"Номер {number} уже использовался в {area.year} году у «{conflict.organization}»: {reason}. "
                "Использованные номера повторно не выдаются.")
    if area.shared:
        text += f" Нумерация «{series.plural.lower()}» общая для всех организаций: номер должен быть свободен у всех."
    return text + " Укажите другой номер или нажмите «Получить новый номер»."


# ---------- сохранение документа

@dataclass
class Stored:
    """Сохранённые номер, организация и дата документа (из базы, под блокировкой строки)."""
    number: str
    organization_id: int
    date: object


def stored_for_update(doc, fields=None):
    """Сохранённые значения нумерации документа под блокировкой его строки — первая блокировка
    в порядке. None — документ новый (или его строки нет). "skip" — сохранение не пишет ни
    номер, ни организацию, ни дату: нумерация не нужна, блокировки не берутся."""
    if not doc.pk or doc._state.adding:
        return None
    if fields is not None and not set(NUMBERING_FIELDS) & set(fields):
        return "skip"
    rows = type(doc).objects.filter(pk=doc.pk)
    if connection.features.has_select_for_update:
        rows = rows.select_for_update()
    values = rows.values("number", "organization_id", "date").first()
    return Stored(**values) if values else None


@dataclass
class Pending:
    """Номер проверен или выдан под блокировкой ряда; записи учёта — после записи документа."""
    series: Series
    doc: object
    key: str
    value: int | None
    stored: Stored | None
    organization_id: int
    date: object
    extra_fields: list = field(default_factory=list)


def _effective(doc, stored, fields, name):
    """Что будет записано: поле из списка update_fields — из документа, иначе — сохранённое."""
    if stored is None or fields is None or name in fields:
        return getattr(doc, "organization_id" if name == "organization" else name)
    return getattr(stored, "organization_id" if name == "organization" else name)


def before_save(doc, stored, fields=None):
    """Проверяет или выдаёт номер документа в его ряду. Вызывается из save() внутри
    транзакции, после блокировки строки документа (stored_for_update). Возвращает Pending для
    after_save или None — нумерация не менялась. NumberTaken — номер занят (транзакция
    откатывается, документ не записан)."""
    series = series_for(doc)
    if series is None or stored == "skip":
        return None
    number = (_effective(doc, stored, fields, "number") or "").strip()
    organization_id = _effective(doc, stored, fields, "organization")
    date = _effective(doc, stored, fields, "date") or timezone.localdate()
    if organization_id is None:
        return None             # без организации документ не запишется (поле обязательно)
    if stored is not None and same_number(stored, number, organization_id, date.year):
        return None             # номер (для сравнения), организация и год прежние — проверять нечего
    if number:
        problem = invalid_number(series, number)
        if problem:
            raise NumberingError(problem)       # до блокировок и записи: ничего не изменено
    setting = lock_series(series.doc_type)
    area = area_for(series.doc_type, setting.mode, organization_id, date.year)
    renew = getattr(doc, "numbering_renew", False)
    extra = []
    if number:
        key, value = number_key(number)
        conflict = find_conflict(area, key, exclude_pk=doc.pk if stored is not None else None)
        if conflict is not None:
            raise NumberTaken(conflict_text(area, number, conflict), conflict, area)
        effect = _counter_effect(area, value)
        notes = []
        if stored is not None and key == number_key(stored.number)[0]:
            notes.append(f"Номер {number} сохранён: ряд — {area_label(area)}. В прежнем ряду он остаётся "
                         "использованным и повторно не выдаётся")
        elif effect:
            notes.append(f"Номер {number} сохранён")
        if effect:
            notes.append(effect)
        if notes:
            doc.numbering_note = ". ".join(notes)
    else:
        value = next_value(area)
        number = format_number(value)
        key = number_key(number)[0]
        if stored is not None or renew:
            note = f"Номер присвоен при сохранении: {number} (ряд — {area_label(area)})"
            if stored is not None and stored.number:
                note += f". Прежний номер {stored.number} остаётся использованным и повторно не выдаётся"
            doc.numbering_note = note
        if fields is not None and "number" not in fields:
            extra.append("number")
    doc.number = number
    _raise_counters(area, organization_id, value)
    return Pending(series, doc, key, value, stored, organization_id, date, extra)


def _counter_effect(area, value, organization_name=None):
    """Как ручной номер value изменит автоматическую выдачу ряда; считается до подъёма счётчиков
    (под блокировкой ряда — фактически, без неё — предварительно). None — не изменит: текст или
    меньший свободный номер (счётчик назад не двигается)."""
    if value is None:
        return None
    found = beyond_range(area)
    if found:
        return stopped_text(area, found)
    if value <= last_used(area):
        return None
    label = area_label(area, organization_name)
    if value >= MAX_VALUE:
        return (f"Номер — наибольший допустимый: ряд {label} исчерпан, автоматическая выдача в нём невозможна, "
                "следующие номера — только вручную")
    return (f"Номер больше прежнего счётчика: следующий автоматический номер в ряду {label} — "
            f"{format_number(value + 1)}")


def _raise_counters(area, organization_id, value):
    """Число выше счётчика поднимает счётчик организации, в общем режиме — и общий.
    Под блокировкой ряда: одновременной записи этих строк нет."""
    if value is None:
        return
    rows = [(_model("DocumentNumber"), {"organization_id": organization_id})]
    if area.shared:
        rows.append((_model("SharedDocumentNumber"), {}))
    for model, scope in rows:
        counter, _ = model.objects.get_or_create(doc_type=area.doc_type, year=area.year, **scope)
        if value > counter.last_number:
            model.objects.filter(pk=counter.pk).update(last_number=value)


def _used_row(series, doc_id, number, organization_id, date):
    key, value = number_key(number)
    return _model("UsedNumber")(doc_type=series.doc_type, year=date.year, organization_id=organization_id,
                                key=key, value=value, number=number.strip()[:64], doc_id=doc_id)


def after_save(pending):
    """Записывает номер документа в учёт использованных; прежний номер (если он менялся)
    остаётся там же — повторно его не выдадут. Строка этого номера уже есть за самим
    документом — ничего не делается. За другим документом — NumberTaken, транзакция
    откатывается: так уникальный индекс учёта защищает ряд организации и там, где проверка
    под блокировкой ряда не выполнялась."""
    if pending is None:
        return
    doc, stored = pending.doc, pending.stored
    used = _model("UsedNumber")
    rows = [_used_row(pending.series, doc.pk, doc.number, pending.organization_id, pending.date)]
    if stored is not None and stored.number:
        rows.append(_used_row(pending.series, doc.pk, stored.number, stored.organization_id, stored.date))
    used.objects.bulk_create(rows, ignore_conflicts=True)
    owner = (used.objects.filter(doc_type=pending.series.doc_type, year=pending.date.year,
                                 organization_id=pending.organization_id, key=pending.key)
             .values_list("doc_id", flat=True).first())
    if owner != doc.pk:
        raise NumberTaken(f"Номер {doc.number} уже использован в ряду «{_organization_name(pending.organization_id)}», "
                          f"{pending.date.year} год, другим документом (сохранён одновременно). Документ не "
                          "сохранён: укажите другой номер или оставьте поле пустым")


def remember_deleted(doc):
    """Удаление документа: номер остаётся в учёте (для документов, записанных без учёта, —
    например, прежней версией программы)."""
    series = series_for(doc)
    if series is None or not doc.number or not doc.organization_id or doc.date is None:
        return
    _model("UsedNumber").objects.bulk_create(
        [_used_row(series, doc.pk, doc.number, doc.organization_id, doc.date)], ignore_conflicts=True)


# ---------- проверка в форме (без блокировки) и под блокировкой (админка)

@dataclass
class FormProblem:
    text: str
    next_number: str | None
    area_label: str
    kind: str = "taken"         # taken — номер занят («Получить новый номер»); refused — номер не принят или не выдан


def check(doc, number, organization, date, lock=False):
    """Ошибка номера для формы или None. Без блокировки — предварительная проверка (при
    сохранении повторяется под блокировкой ряда). lock=True — внутри транзакции: сначала
    строка документа, затем ряд (порядок блокировок) — блокировки держатся до записи.
    Пустой номер, который будет выдан, тоже проверяется: ряд исчерпан или остановлен — ошибка
    формы, а не ошибка при записи."""
    series = series_for(doc)
    if series is None or organization is None or date is None:
        return None
    number = (number or "").strip()
    stored = None
    if doc.pk and not doc._state.adding:
        stored = stored_for_update(doc) if lock else Stored(doc.number, doc.organization_id, doc.date)
        if stored is not None and same_number(stored, number, organization.pk, date.year):
            return None
    if number:
        problem = invalid_number(series, number)
        if problem:
            return FormProblem(problem, None, "", kind="refused")
    mode = lock_series(series.doc_type).mode if lock else current_mode(series.doc_type)
    area = area_for(series.doc_type, mode, organization.pk, date.year)
    label = area_label(area, organization.name)
    if not number:
        try:
            next_value(area)
        except NumberingError as exc:
            return FormProblem(exc.text, None, label, kind="refused")
        return None
    conflict = find_conflict(area, number_key(number)[0], exclude_pk=doc.pk if stored is not None else None)
    if conflict is None:
        return None
    return FormProblem(conflict_text(area, number, conflict), safe_next(area), label)


def manual_preview(doc, number, organization, date):
    """Подсказка карточки до сохранения: как введённый номер повлияет на автоматическую выдачу.

    Без блокировки и без записи — номер не резервируется. Учитывает организацию, год даты
    и действующий режим. Значения — строки (номер в 18 цифр в JavaScript Number не помещается).
    None — подсказывать нечего: номер пустой или прежний. Иначе {"kind", "text", "next"}:
    raise — номер поднимет счётчик; keep — меньший свободный, счётчик не изменится; exhaust —
    наибольший допустимый; stopped — выдача ряда остановлена или исчерпана; taken — занят;
    invalid — не будет принят."""
    series = series_for(doc)
    number = (number or "").strip()
    if series is None or organization is None or date is None or not number:
        return None
    stored = None
    if doc.pk and not doc._state.adding:
        stored = Stored(doc.number, doc.organization_id, doc.date)
        if same_number(stored, number, organization.pk, date.year):
            return None
    problem = invalid_number(series, number)
    if problem:
        return {"kind": "invalid", "text": problem, "next": ""}
    area = area_for(series.doc_type, current_mode(series.doc_type), organization.pk, date.year)
    key, value = number_key(number)
    conflict = find_conflict(area, key, exclude_pk=doc.pk if stored is not None else None)
    if conflict is not None:
        return {"kind": "taken", "text": conflict_text(area, number, conflict), "next": ""}
    if value is None:
        return None             # текст: счётчик не меняется
    label = area_label(area, organization.name)
    unreserved = (" Это предварительный расчёт: номер не резервируется и может измениться, если другие "
                  "документы ряда будут сохранены раньше.")
    try:
        upcoming = next_value(area)
    except NumberingError as exc:
        return {"kind": "stopped", "text": f"{exc.text}. Введённый номер {number} сохранить можно.", "next": ""}
    if value < upcoming:
        return {"kind": "keep", "text": f"Счётчик не изменится: следующий автоматический номер в ряду {label} "
                                        f"останется {format_number(upcoming)}." + unreserved,
                "next": format_number(upcoming)}
    if value >= MAX_VALUE:
        return {"kind": "exhaust", "text": f"Номер {number} — наибольший допустимый: после сохранения ряд {label} "
                                           "будет исчерпан, автоматическая выдача в нём станет невозможной, "
                                           "следующие номера — только вручную." + unreserved, "next": ""}
    return {"kind": "raise", "text": f"Номер больше текущего счётчика: после сохранения следующий автоматический "
                                     f"номер в ряду {label} станет {format_number(value + 1)} (сейчас — "
                                     f"{format_number(upcoming)})." + unreserved, "next": format_number(value + 1)}


# ---------- обзор, совпадения, отчёт

def years_of(series):
    """Годы, по которым есть документы, счётчики или учёт вида, и текущий — по убыванию."""
    years = {timezone.localdate().year}
    years.update(d.year for d in series.model.objects.dates("date", "year"))
    years.update(_model("DocumentNumber").objects.filter(doc_type=series.doc_type)
                 .values_list("year", flat=True))
    years.update(_model("SharedDocumentNumber").objects.filter(doc_type=series.doc_type)
                 .values_list("year", flat=True))
    years.update(_model("UsedNumber").objects.filter(doc_type=series.doc_type).values_list("year", flat=True))
    return sorted(years, reverse=True)


def documents_by_key(series, year, organization_id=None):
    """{номер для сравнения: [документы]} существующих документов года."""
    rows = series.model.objects.filter(date__year=year).exclude(number="").select_related("organization")
    if organization_id is not None:
        rows = rows.filter(organization_id=organization_id)
    found = {}
    for doc in rows.order_by("pk"):
        found.setdefault(number_key(doc.number)[0], []).append(doc)
    return found


def coincidences(series, year):
    """Номера, которые есть у документов нескольких организаций за год (исторические совпадения):
    [(ключ, [документы])] по возрастанию номера."""
    found = [(key, docs) for key, docs in documents_by_key(series, year).items()
             if len({doc.organization_id for doc in docs}) > 1]
    return sorted(found, key=_key_order)


def duplicates(series, year):
    """Номера, которые повторяются внутри одной организации за год (точные и «7»/«00007»)."""
    found = []
    for key, docs in documents_by_key(series, year).items():
        by_org = {}
        for doc in docs:
            by_org.setdefault(doc.organization_id, []).append(doc)
        found.extend((key, group) for group in by_org.values() if len(group) > 1)
    return sorted(found, key=_key_order)


def _key_order(item):
    key = item[0]
    if key.startswith("n:"):
        return (0, len(key), key)
    return (1, 0, key)


def organizations_for(series, year):
    """Организации для настройки: действующие и те, у кого за год есть документы или счётчики."""
    organization = _model("Organization")
    ids = set(organization.objects.filter(is_active=True).values_list("pk", flat=True))
    ids.update(series.model.objects.filter(date__year=year).values_list("organization_id", flat=True))
    ids.update(_model("DocumentNumber").objects.filter(doc_type=series.doc_type, year=year)
               .values_list("organization_id", flat=True))
    return list(organization.objects.filter(pk__in=ids).order_by("-is_default", "name"))


def overview(series, year, mode=None):
    """Состояние ряда за год для настройки и предпросмотра (без блокировки)."""
    mode = mode or current_mode(series.doc_type)
    counts = dict(series.model.objects.filter(date__year=year).values_list("organization_id")
                  .annotate(n=Count("pk")).values_list("organization_id", "n"))
    rows = []
    for organization in organizations_for(series, year):
        area = Area(series.doc_type, year, organization.pk, False)
        counter, used = counters_max(area), max(used_max(area), documents_max(area))
        upcoming, stop = next_or_reason(area)
        rows.append({"organization": organization, "documents": counts.get(organization.pk, 0),
                     "counter": counter, "used": used, "last": max(counter, used), "next": upcoming,
                     "stopped": stop or ""})
    shared_area = Area(series.doc_type, year, None, True)
    shared_next, shared_stopped = next_or_reason(shared_area)
    shared = mode == _model("NumberingSetting").MODE_SHARED
    stopped = [shared_stopped] if shared and shared_stopped else [row["stopped"] for row in rows if row["stopped"]]
    return {"year": year, "mode": mode, "shared": shared, "stopped": stopped,
            "rows": rows, "shared_next": shared_next, "shared_stopped": shared_stopped or "",
            "shared_counter": counters_max(shared_area),
            "documents": sum(counts.values())}


def safe_next(area):
    return next_or_reason(area)[0]


def next_or_reason(area):
    """(следующий номер строкой, None) или (None, почему выдачи нет) — без блокировки."""
    try:
        return format_number(next_value(area)), None
    except NumberingError as exc:
        return None, exc.text


def beyond_range_any(series, limit=5):
    """Значения вида больше MAX_VALUE за все годы (см. beyond_range) — описания; пусто — нет.
    Пока они есть, общий режим не включается: остановилась бы выдача всех организаций их года."""
    found = [f"{row.year}: счётчик «{row.organization.name}» — {row.last_number}" for row in
             _model("DocumentNumber").objects.filter(doc_type=series.doc_type, last_number__gt=MAX_VALUE)
             .select_related("organization").order_by("year", "pk")[:limit]]
    found += [f"{year}: общий счётчик — {value}" for year, value in _model("SharedDocumentNumber").objects.filter(
        doc_type=series.doc_type, last_number__gt=MAX_VALUE).order_by("year").values_list("year", "last_number")[:limit]]
    found += [f"{day.year}: {series.noun} id {pk} № {number.strip()}" for pk, number, day in series.model.objects.filter(
        number__regex=OVERSIZED_NUMBER).order_by("pk").values_list("pk", "number", "date")[:limit]]
    found += [f"{year}: использованный номер {number} (документ id {doc_id})" for year, number, doc_id in
              _model("UsedNumber").objects.filter(doc_type=series.doc_type, key__startswith="n:", value__isnull=True)
              .order_by("pk").values_list("year", "number", "doc_id")[:limit]]
    return found[:limit]


# ---------- переключение режима и следующий номер (настройка)

class Stale(Exception):
    """Данные изменились после предпросмотра — ничего не применено."""


class Refused(Exception):
    """Изменение не применено; текст — для администратора."""


def mode_preview(series, target_mode, year):
    """Что будет после переключения (без записи): совпадения за год, следующие номера."""
    info = overview(series, year, mode=target_mode)
    found = coincidences(series, year)
    info.update(target_mode=target_mode, coincidences=len(found), coincidence_examples=found[:20],
                duplicates=duplicates(series, year),
                beyond=beyond_range_any(series) if target_mode == _model("NumberingSetting").MODE_SHARED else [])
    info["digest"] = _digest(series, target_mode, info)
    return info


def _digest(series, target_mode, info):
    data = {"doc_type": series.doc_type, "mode": target_mode, "year": info["year"],
            "shared_next": info["shared_next"], "coincidences": info["coincidences"],
            "rows": [(row["organization"].pk, row["next"]) for row in info["rows"]]}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:32]


def switch_mode(series, target_mode, year, digest, user):
    """Переключает режим, если состояние то же, что в показанном предпросмотре.

    Под блокировкой ряда: одновременное создание документа ждёт (или переключение ждёт его),
    расчёт повторяется по свежим данным. Отличается от показанного — Stale(новый предпросмотр),
    ничего не записано. Номера документов не меняются; новые выдаются по новому режиму."""
    setting_model = _model("NumberingSetting")
    if target_mode not in dict(setting_model.MODE_CHOICES):
        raise Refused("Неизвестный режим нумерации")
    with transaction.atomic():
        setting = lock_series(series.doc_type)
        if setting.mode == target_mode:
            raise Refused("Этот режим уже действует — ничего не изменено")
        preview = mode_preview(series, target_mode, year)
        if preview["beyond"]:
            raise Refused(f"Общая нумерация не включена: есть номера или счётчики больше {spaced(MAX_VALUE)}, "
                          f"записанные раньше ({'; '.join(preview['beyond'])}). В общем режиме они остановили бы "
                          "автоматическую выдачу всех организаций своего года. Значения не изменены; нужно отдельное "
                          "решение (отчёт: manage.py numbering_report)")
        if preview["digest"] != digest:
            raise Stale(preview)
        old = setting.mode
        setting.mode = target_mode
        setting.changed_at = timezone.now()
        setting.changed_by = user
        setting.save(update_fields=["mode", "changed_at", "changed_by"])
        labels = dict(setting_model.MODE_CHOICES)
        _model("NumberingChange").objects.create(
            doc_type=series.doc_type, action="mode", year=year, scope=series.plural,
            old_value=labels[old][:100], new_value=labels[target_mode][:100],
            coincidences=preview["coincidences"], user=user)
    return preview


def raise_next(series, organization, year, value, user):
    """Повышает следующий автоматический номер области действующего режима.

    organization — организация в раздельном режиме, None — общая область. Под блокировкой ряда
    проверяется: не меньше следующего по данным (счётчики, учёт, документы) — Refused
    с объяснением. Понижения нет: иначе снова выдались бы номера удалённых документов."""
    if not isinstance(value, int) or value < 1 or value > MAX_VALUE:
        raise Refused(f"Следующий номер — целое число от 1 до {spaced(MAX_VALUE)}")
    with transaction.atomic():
        setting = lock_series(series.doc_type)
        shared = setting.mode == _model("NumberingSetting").MODE_SHARED
        if shared != (organization is None):
            raise Refused("Режим нумерации изменился — обновите страницу настройки")
        area = Area(series.doc_type, year, None if shared else organization.pk, shared)
        try:
            current = next_value(area)
        except NumberingError as exc:
            raise Refused(f"{series.title}: {exc.text}. Следующий номер не изменён")
        label = area_label(area, organization.name if organization else None)
        if value < current:
            raise Refused(f"{series.title} — {label}: следующий номер не может быть меньше "
                          f"{format_number(current)}: номера до {format_number(current - 1)} уже использовались "
                          "или выдавались. Счётчик не понижается — иначе повторно выдались бы номера удалённых "
                          "документов. Меньший свободный номер можно вписать вручную в карточке документа")
        if value == current:
            raise Refused(f"{series.title} — {label}: следующий номер уже {format_number(current)} — ничего не изменено")
        if shared:
            model, scope = _model("SharedDocumentNumber"), {}
        else:
            model, scope = _model("DocumentNumber"), {"organization": organization}
        counter, _ = model.objects.get_or_create(doc_type=series.doc_type, year=year, **scope)
        model.objects.filter(pk=counter.pk).update(last_number=value - 1)
        _model("NumberingChange").objects.create(
            doc_type=series.doc_type, action="next", year=year, organization=organization,
            scope=f"{series.plural}: {label}"[:300], old_value=format_number(current),
            new_value=format_number(value), user=user)
    return current
