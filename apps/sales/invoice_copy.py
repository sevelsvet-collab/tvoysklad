"""Копирование счёта покупателю: что попадает в форму нового счёта и ключ её отправки.

Копия — обычная форма нового счёта, заполненная сохранёнными данными исходного.
До «Сохранить» в базе ничего не появляется и номер не расходуется. Переносятся
только поля из HEADER_COPIED и LINE_COPIED; каждое другое поле модели названо
в HEADER_SKIPPED и LINE_SKIPPED — новое поле не попадёт в копию и не потеряется
незаметно (apps/sales/tests_invoice_copy.py сверяет списки с моделью).

Ключ формы: одно открытие формы — один счёт. В ключе подписаны
(django.core.signing) пользователь, исходный счёт и случайное число; прав он не
даёт. Ключ «забирается» записью SubmitToken (apps/core/submit_once.py) в одной
транзакции с созданием счёта. Ключ сохраняется и после ошибки заполнения: счёт
из этой формы будет один, даже если первый ответ потерялся, а форму поправили
и отправили снова. Принимается ключ не старше суток; запись о нём хранится
дольше (submit_once.KEEP), поэтому принятый ключ не создаст второй счёт.
"""
import uuid
from datetime import timedelta

from django.core import signing

from apps.core import line_rules
from apps.core.submit_once import KEEP

from .forms import customers

HEADER_COPIED = ("organization", "warehouse", "customer", "comment")
HEADER_SKIPPED = (
    "id", "number", "date", "time",         # у копии свои: номер при сохранении, дата и время — текущие
    "contract", "due_date",                 # условия исходного счёта
    "status", "paid_amount", "created_at",  # служебные
)
LINE_COPIED = ("product", "quantity", "price", "discount", "vat_rate")
LINE_SKIPPED = (
    "id", "invoice",
    "serial_numbers",                       # конкретные экземпляры исходной продажи
)

SALT = "sales.invoice-copy"
MAX_AGE = timedelta(days=1)
MAX_KEY = 1000

assert MAX_AGE < KEEP, "ключ должен истекать раньше, чем удаляется запись о нём"


def source_lines(source):
    """Строки исходного счёта в порядке документа."""
    return list(source.lines.select_related("product__unit").order_by("pk"))


def header_values(source):
    """Значения шапки для формы копии. Недействующая организация, склад или покупатель
    не подставляются: поле остаётся пустым, причина — в problems()."""
    values = {name: getattr(source, name) for name in HEADER_COPIED}
    for name in ("organization", "warehouse"):
        if not values[name].is_active:
            values[name] = None
    if not customers().filter(pk=source.customer_id).exists():
        values["customer"] = None
    return values


def line_values(lines):
    return [{name: getattr(line, name) for name in LINE_COPIED} for line in lines]


def problems(source, lines):
    """Что в исходном счёте нельзя взять в копию как есть — для показа над формой."""
    found = []
    if not source.organization.is_active:
        found.append(f"Организация «{source.organization}» в архиве — выберите действующую.")
    if not source.warehouse.is_active:
        found.append(f"Склад «{source.warehouse}» в архиве — выберите действующий.")
    if not source.customer.is_active:
        found.append(f"Покупатель «{source.customer}» в архиве — выберите другого.")
    elif not customers().filter(pk=source.customer_id).exists():
        found.append(f"Контрагент «{source.customer}» больше не отмечен как покупатель — выберите другого.")
    for number, line in enumerate(lines, start=1):
        if not line.product.is_active:
            found.append(f"Строка {number}: {archived_product(line.product)}")
        free = line_rules.free_problem(line.quantity, line.price, line.discount)
        if free:
            found.append(f"Строка {number}: {free[1][:1].lower()}{free[1][1:]}. Черновик сохранится, но выставить "
                         "счёт с такой строкой нельзя.")
    if source.organization.is_active and not source.organization.charges_vat \
            and any(line.vat_rate != "none" for line in lines):
        found.append(f"Организация «{source.organization}» сейчас не выставляет НДС: "
                     "при сохранении ставки в строках станут «Без НДС».")
    return found


def archived_product(product):
    return f"товар «{product}» в архиве — замените его или удалите строку."


# ---------- Ключ формы ----------

class CopyKeyError(Exception):
    """Отказ по ключу: счёт не создан, текст — для пользователя."""


def issue_key(user, source_pk):
    return signing.dumps({"u": user.pk, "i": source_pk, "n": uuid.uuid4().hex}, salt=SALT, compress=False)


def read_key(raw, user, source_pk):
    """Проверяет ключ формы: (имя токена для SubmitToken, устарел ли ключ)."""
    again = "Проверьте данные и нажмите «Сохранить» ещё раз"
    raw = (raw or "").strip()
    if not raw:
        raise CopyKeyError(f"Счёт не сохранён: в отправленной форме нет ключа. {again}.")
    try:
        if len(raw) > MAX_KEY:
            raise signing.BadSignature
        data = signing.loads(raw, salt=SALT)
    except signing.BadSignature:
        raise CopyKeyError(f"Счёт не сохранён: ключ формы не подходит. {again}.")
    nonce = data.get("n") if isinstance(data, dict) else None
    if not isinstance(nonce, str) or len(nonce) != 32:
        raise CopyKeyError(f"Счёт не сохранён: ключ формы не подходит. {again}.")
    if (data.get("u"), data.get("i")) != (user.pk, source_pk):
        raise CopyKeyError("Счёт не сохранён: ключ формы выдан для копии другого счёта "
                           f"или другому пользователю. {again}.")
    try:
        signing.loads(raw, salt=SALT, max_age=MAX_AGE)
        stale = False
    except signing.SignatureExpired:
        stale = True
    return f"invoice-copy:{nonce}", stale
