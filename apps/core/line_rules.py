"""Правила строк документа: количество, цена, скидка и ставка НДС — одни для форм, проведения и кода.

Значения (все документы): количество больше нуля, цена не меньше нуля, скидка от 0 до 100 %. Черновик с
другими значениями тоже не сохраняется.

Нулевая стоимость (только счёт покупателю и отгрузка): черновик сохранить можно, выставить счёт и провести
отгрузку — нет. Строка бесплатная, если цена 0, скидка 100 % или сумма после округления 0,00 ₽ — иначе
запрет обходился бы скидкой. Поступления, возвраты и складские документы с ценой 0 проводятся, как раньше.

Без позиций (те же счёт и отгрузка): черновик сохранить можно, выставить и провести — нет. Пустые и отмеченные на
удаление строки формы позициями не считаются. Из проведённого документа нельзя убрать последнюю позицию.

Записанное раньше не пересматривается. Строка проведённого документа, в которой товар, количество, цена и
скидка те же, что в базе, не проверяется: старый документ с нулевой ценой открывается, печатается, а его
комментарий сохраняется. Проверяются новые и изменённые строки. Так же и с проведённым раньше пустым
документом. Но снятый с проведения старый документ снова проводится только по общим правилам — об этом
пользователь предупреждён заранее (repost_warning).

Ставка НДС. Организация без НДС выставить налог не может, поэтому новая строка и строка с заменённым
товаром получают «Без НДС» — с сообщением пользователю. Сохранённая строка свою ставку не теряет:
программа её не меняет, а менять на другую ненулевую ставку или на организацию без НДС не даёт.
"""
from apps.inventory.services import StockError

from .constants import VAT_CHOICES, line_total

NO_VAT = "none"
VAT_TITLES = dict(VAT_CHOICES)
SHOWN = 5                                       # строк в одном сообщении
VALUES = ("product_id", "quantity", "price", "discount")
POST, ISSUE = "провести документ", "выставить счёт"                 # чего нельзя сделать: check(), require_rows()
NEEDS_LINES = {
    ISSUE: "Чтобы выставить счёт, добавьте хотя бы одну позицию с указанной стоимостью",
    POST: "Для проведения документа добавьте хотя бы одну позицию с указанной стоимостью",
}
LAST_LINE = "В {} должна остаться хотя бы одна позиция с указанной стоимостью"


class LinesRefused(StockError):
    """Документ с такими строками не проводится. problems — [(номер строки, товар, причина)]."""

    def __init__(self, message, problems):
        super().__init__(message)
        self.problems = problems


# ---------- одна строка ----------

def value_problems(quantity, price=None, discount=None):
    """Недопустимые значения: {поле: причина}. None — поля у строки нет или его ошибку уже показала форма."""
    problems = {}
    if quantity is not None and quantity <= 0:
        problems["quantity"] = "Количество должно быть больше нуля"
    if price is not None and price < 0:
        problems["price"] = "Цена не может быть отрицательной"
    if discount is not None and discount < 0:
        problems["discount"] = "Скидка не может быть отрицательной"
    elif discount is not None and discount > 100:
        problems["discount"] = "Скидка не может быть больше 100 %"
    return problems


def free_problem(quantity, price, discount):
    """Почему строка бесплатная: (поле, причина) или None. Значения уже проверены value_problems."""
    if not price:
        return "price", "Цена 0 ₽ — укажите цену"
    if discount and discount >= 100:
        return "discount", "Скидка 100 % — строка получается бесплатной"
    if not line_total(quantity, price, discount or 0):
        return "price", "Сумма строки после округления — 0,00 ₽: проверьте количество, цену и скидку"
    return None


# ---------- строки документа ----------

def _values(line):
    return tuple(getattr(line, name, None) for name in VALUES)


def snapshot(document):
    """Строки, записанные в базе, — {id: значения}: с ними сравниваются строки проведённого документа."""
    return {line.pk: _values(line) for line in document.lines.all()}


def _stored_lines(document):
    """Строки из базы, по порядку: прочитанные раньше (prefetch) могли устареть."""
    return type(document).lines.rel.related_model._base_manager.filter(
        **{type(document).lines.rel.field.name: document}).select_related("product").order_by("pk")


def stored_problems(document, before=None, forbid_free=False):
    """Недопустимые строки сохранённого документа: [(номер, товар, причина)]. before — snapshot() до
    правки: не изменившиеся строки не проверяются."""
    found = []
    for number, line in enumerate(_stored_lines(document), start=1):
        if before is not None and before.get(line.pk) == _values(line):
            continue
        values = (line.quantity, getattr(line, "price", None), getattr(line, "discount", None))
        texts = list(value_problems(*values).values())
        if not texts and forbid_free:
            problem = free_problem(*values)
            texts = [problem[1]] if problem else []
        found += [(number, line.product.name, text) for text in texts]
    return found


def problems_text(problems):
    parts = [f"строка {number} «{name}» — {text[:1].lower()}{text[1:]}" for number, name, text in problems[:SHOWN]]
    more = f"; ещё строк: {len(problems) - SHOWN}" if len(problems) > SHOWN else ""
    return "; ".join(parts) + more


def check(document, what, before=None, forbid_free=False):
    """Проверка перед проведением: what — чего нельзя сделать (POST, ISSUE). forbid_free — документ продажи:
    нужна хотя бы одна позиция, бесплатных быть не должно. before — строки уже проведённого документа до правки."""
    problems = stored_problems(document, before, forbid_free)
    if problems:
        raise LinesRefused(f"С такими строками нельзя {what}: {problems_text(problems)}", problems)
    if forbid_free and before != {} and not _stored_lines(document).exists():       # {} — был проведён пустым
        raise LinesRefused(NEEDS_LINES[what] if before is None else last_line_text(document), [])


def last_line_text(document):
    return LAST_LINE.format("выставленном счёте" if document.DOC_TYPE == "invoice" else "проведённом документе")


def free_note(document):
    """Предупреждение о черновике, который пока не провести: нет позиций или они бесплатные. Иначе — пусто."""
    before = "Перед выставлением" if document.DOC_TYPE == "invoice" else "Перед проведением"
    if not _stored_lines(document).exists():
        return f"В документе нет ни одной позиции. {before} добавьте товары или услуги."
    problems = [(n, name, "цена 0 ₽ или нулевая сумма") for n, name, _ in stored_problems(document, forbid_free=True)]
    return f"Нулевая стоимость: {problems_text(problems)}. {before} укажите цену." if problems else ""


def repost_warning(document):
    """Для проведённого документа: почему после снятия с проведения его нельзя будет провести снова. Пусто — можно."""
    if not (getattr(document, "FORBID_FREE_LINES", False) and document.is_posted):
        return ""
    if not _stored_lines(document).exists():
        what = "нет ни одной позиции"
    else:
        problems = stored_problems(document, forbid_free=True)
        if not problems:
            return ""
        what = f"есть позиции с нулевой стоимостью или неверными значениями: {problems_text(problems)}"
    again = "выставить этот счёт снова" if document.DOC_TYPE == "invoice" else "провести этот документ снова"
    return f"В документе {what}. Если вернуть его в черновики, {again} можно будет только после исправления."


def vat_note(document):
    """Предупреждение: организация не выставляет НДС, а строки — со ставкой (перенесены из документа-основания)."""
    organization = document.organization
    if organization.charges_vat:
        return ""
    rates = {line.vat_rate for line in document.lines.all()} - {NO_VAT}
    if not rates:
        return ""
    return (f"Ставки НДС перенесены из документа-основания ({titles(rates)}), а организация «{organization}» НДС "
            "сейчас не выставляет. Программа их не меняла — проверьте ставки в строках.")


def titles(rates):
    return ", ".join(VAT_TITLES[rate] for rate, _ in VAT_CHOICES if rate in rates)


# ---------- строки формы ----------

def filled_forms(formset):
    """Строки, которые запишет форма, с номерами, как на странице: без удалённых и пустых."""
    rows = []
    for form in formset.forms:
        data = getattr(form, "cleaned_data", {})
        if data.get("DELETE") or not (form.data.get(form.add_prefix("product")) or "").strip():
            continue
        rows.append((len(rows) + 1, form))
    return rows


def error_rows(formset):
    """Номера строк с ошибками — для сводки над документом."""
    return [number for number, form in filled_forms(formset) if form.errors]


def values_changed(form):
    """Строка новая или в ней изменены товар, количество, цена или скидка."""
    return not form.instance.pk or bool({"product", "quantity", "price", "discount"} & set(form.changed_data))


def require_rows(formset, document, what):
    """Документ продажи без позиций не проводится, а у проведённого последнюю не убрать. Ошибка — у таблицы.
    what — POST или ISSUE."""
    if filled_forms(formset):
        return
    if not (document.pk and document.is_posted):
        formset.non_form_errors().append(NEEDS_LINES[what])
    elif _stored_lines(document).exists():                      # старый пустой документ остаётся как есть
        formset.non_form_errors().append(last_line_text(document))


def forbid_free_rows(formset, every=False):
    """Документ продажи: строки не могут быть бесплатными. У проведённого проверяются новые и изменённые; every —
    документ сейчас проводят, проверяются все."""
    for _, form in filled_forms(formset):
        data = form.cleaned_data
        if (every or values_changed(form)) and {"quantity", "price"} <= set(data) and not value_problems(
                data["quantity"], data["price"], data.get("discount")):
            problem = free_problem(data["quantity"], data["price"], data.get("discount"))
            if problem:
                form.add_error(*problem)


def apply_vat(formset, organization):
    """Ставки строк документа организации без НДС (см. начало модуля). Возвращает номера строк, где ставка
    заменена на «Без НДС»; спорные строки получают ошибку."""
    if organization is None or organization.charges_vat or "vat_rate" not in formset.form.base_fields:
        return []
    replaced = []
    for number, form in filled_forms(formset):
        rate = form.cleaned_data.get("vat_rate")
        if rate in (None, NO_VAT):
            continue
        if not form.instance.pk or "product" in form.changed_data:
            form.instance.vat_rate = NO_VAT
            replaced.append(number)
        elif "vat_rate" in form.changed_data:
            form.add_error("vat_rate", f"Организация «{organization}» не выставляет НДС: оставьте прежнюю ставку "
                                       "или выберите «Без НДС»")
        elif _organization_changed(formset, organization):
            form.add_error("vat_rate", f"В строке ставка {VAT_TITLES[rate]}, а организация «{organization}» НДС не "
                                       "выставляет: выберите «Без НДС» или верните прежнюю организацию")
    return replaced


def _organization_changed(formset, organization):
    stored = type(formset.instance)._base_manager.filter(pk=formset.instance.pk).values_list(
        "organization_id", flat=True).first()
    return stored != organization.pk
