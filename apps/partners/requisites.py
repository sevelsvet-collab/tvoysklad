"""Реквизиты сторон для документов: какой банковский счёт контрагента взять и чего не хватает договору.

Банковский счёт (ACC-02). Явного выбора счёта в документе пока нет (ACC-01), поэтому: единственный «Основной» →
единственный счёт карточки → ничего. Несколько счетов без единственного основного — неоднозначность: наугад счёт
не подставляется, сотрудник видит предупреждение. Правило одно для договора, ТОРГ-12 и диагностики.

Полнота. Проверяются только те реквизиты, которые выбранный шаблон с выбранными условиями действительно печатает, и
только нужные стороне этой формы: у предпринимателя нет КПП, у гражданина не требуются ИНН, ОГРН и банк, а
руководитель нужен юридическому лицу. Телефон — необязательный. Проверка ничего не запрещает и не меняет.
"""
from dataclasses import dataclass, field

from .contracts import PLACEHOLDER_RE, REQUISITE_KEYS, _PARTY_ROLES

LEGAL, ENTREPRENEUR, PERSON = "legal", "entrepreneur", "person"

NO_BANK, ONE_BANK, NO_MAIN, SEVERAL_MAIN = "none", "one", "no_main", "several_main"


# ---------- банковский счёт

def bank_state(total, main):
    """Однозначен ли счёт: total — сколько счетов в карточке, main — сколько отмечено основными."""
    if not total:
        return NO_BANK
    if total == 1 or main == 1:
        return ONE_BANK
    return SEVERAL_MAIN if main else NO_MAIN


def bank_account(counterparty):
    """(счёт контрагента или None, состояние)."""
    accounts = sorted(counterparty.bank_accounts.all(), key=lambda account: account.pk)      # берёт и заранее прочитанные
    main = [account for account in accounts if account.is_default]
    state = bank_state(len(accounts), len(main))
    return ((main if len(main) == 1 else accounts)[0] if state == ONE_BANK else None), state


# ---------- чего не хватает договору

@dataclass
class Side:
    """Сторона договора. missing — чего нет в карточке; bank — «no_main» или «several_main», если счёт неоднозначен."""

    key: str                    # "organization" | "counterparty"
    name: str = ""
    pk: int | None = None
    missing: list = field(default_factory=list)
    bank: str = ""

    def __bool__(self):
        return bool(self.missing or self.bank)


def form_of(source):
    """Форма стороны. ИНН из 12 цифр при форме «Юридическое лицо» — предприниматель: у юрлица их 10."""
    kind = source.kind
    return ENTREPRENEUR if kind == LEGAL and len((source.inn or "").strip()) == 12 else kind


def placeholders(text):
    return {name.strip() for name in PLACEHOLDER_RE.findall(text or "")}


def used_placeholders(template, texts):
    """Плашки, которые попадут в договор: преамбула, выбранные условия (texts), реквизиты и подписи."""
    used = placeholders(template.intro)
    for text in texts:
        used |= placeholders(text)
    if template.kind in _PARTY_ROLES:                   # таблица реквизитов печатается всегда, вместо текста шаблона
        used |= REQUISITE_KEYS
    else:
        used |= placeholders(template.outro)
    return used


# (что напечатать в предупреждении, поле карточки, плашки нашей стороны, плашки контрагента, кому нужно)
_FIELDS = (
    ("ИНН", "inn", "Наш ИНН", "ИНН контрагента", (LEGAL, ENTREPRENEUR)),
    ("КПП", "kpp", "Наш КПП", "КПП контрагента", (LEGAL,)),
    ("ОГРН", "ogrn", "Наш ОГРН", "ОГРН контрагента", (LEGAL, ENTREPRENEUR)),
    ("юридический адрес", "legal_address", "Наш адрес", "Адрес контрагента", (LEGAL, ENTREPRENEUR, PERSON)),
)
_BANK = (("банк", "bank_name", "Наш банк", "Банк контрагента"),
         ("расчётный счёт", "bank_account", "Наш расчётный счёт", "Расчётный счёт контрагента"),
         ("БИК", "bik", "Наш БИК", "БИК контрагента"),
         ("корреспондентский счёт", "corr_account", "Наш корр. счёт", "Корр. счёт контрагента"))
_NAMES = {(LEGAL, "ОГРН"): "ОГРН", (ENTREPRENEUR, "ОГРН"): "ОГРНИП", (PERSON, "юридический адрес"): "адрес"}


def _common(source, kind, used, place):
    """place — 2 для нашей стороны, 3 для контрагента (место плашки в _FIELDS)."""
    return [_NAMES.get((kind, row[0]), row[0]) for row in _FIELDS
            if kind in row[4] and row[place] in used and not (getattr(source, row[1]) or "").strip()]


def organization_side(org, used):
    side = Side("organization", org.name, org.pk)
    kind = form_of(org)
    side.missing = _common(org, kind, used, 2)
    side.missing += [label for label, name, our, _ in _BANK if our in used and not (getattr(org, name) or "").strip()]
    in_person = "Мы в лице" in used
    if in_person or "Наш руководитель" in used:
        if not (org.director_name or "").strip():
            side.missing.append("руководитель" if kind == LEGAL else "ФИО предпринимателя (поле «Руководитель»)")
        elif in_person:
            if kind == LEGAL and not (org.director_position or "").strip():
                side.missing.append("должность руководителя")
            if kind == ENTREPRENEUR and (org.signatory_basis or "Устава").strip().lower() == "устава":
                side.missing.append("основание полномочий предпринимателя (сейчас — «Устава»)")
    return side


def counterparty_side(party, used):
    side = Side("counterparty", party.name, party.pk)
    kind = form_of(party)
    side.missing = _common(party, kind, used, 3)
    if any(their in used for *_, their in _BANK):
        account, state = bank_account(party)
        if account:
            values = {"bank_account": account.account, "bank_name": account.bank_name, "bik": account.bik,
                      "corr_account": account.corr_account}
            side.missing += [label for label, name, _, their in _BANK if their in used and not values[name].strip()]
        elif state != NO_BANK:
            side.bank = state
        elif kind != PERSON:
            side.missing.append("банковский счёт")
    if kind == LEGAL and used & {"Контрагент в лице", "Руководитель контрагента"} and not (party.director_name or "").strip():
        side.missing.append("руководитель")
    return side


def contract_gaps(template, texts, organization, counterparty):
    """Стороны, реквизитов которых не хватает этому договору: [Side]. Сторона не выбрана — её здесь нет."""
    if template is None:
        return []
    used = used_placeholders(template, texts)
    sides = [organization_side(organization, used)] if organization else []
    sides += [counterparty_side(counterparty, used)] if counterparty else []
    return [side for side in sides if side]
