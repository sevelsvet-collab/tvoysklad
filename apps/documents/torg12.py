"""Данные печатной формы ТОРГ-12 (ОКУД 0330212, постановление Госкомстата России от 25.12.1998 № 132).

Здесь — только то, чего нет в общих данных печати отгрузки (apps/documents/views.py): блоки четырёх
участников, основание с номером и датой, цена без НДС, итог количества, числа прописью, подписанты. Суммы, НДС и
порядок строк не пересчитываются: берутся готовые строки печати. Форма ничего не меняет в документах.

Цена за единицу (графа 11) выводится из готовых сумм строки: сама строка отгрузки и её суммы не меняются.

Правило для всех полей: нет данных — поле остаётся незаполненным. ИНН и КПП не подставляются вместо
ОКПО, количество товара — вместо упаковки и мест, руководитель — вместо главного бухгалтера.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import F
from num2words import num2words

from apps.core.constants import VAT_RATES, line_total
from apps.sales.models import Torg12Details, Torg12LineDetails

NBSP = "\u00a0"


def _text(value):
    """Значение реквизита одной строкой; запятая или пробел по краям не дают в печати «, ,»."""
    return " ".join(str(value or "").split()).strip(" ,;")


def _labelled(label, value):
    """«ИНН 7700000000»; нет значения — нет и подписи."""
    value = _text(value)
    return f"{label}{NBSP}{value}" if value else ""


# ---------- Участники ----------

def counterparty_bank(counterparty):
    """Счёт контрагента для печати: единственный «Основной», иначе — единственный счёт карточки.
    Счетов несколько, а основной не отмечен (или отмечено несколько) — None: выбирать наугад нельзя."""
    accounts = list(counterparty.bank_accounts.order_by("pk"))
    main = [account for account in accounts if account.is_default]
    if len(main) == 1:
        return main[0]
    return accounts[0] if len(accounts) == 1 else None


def party(source, account="", bank_name="", bik="", corr_account=""):
    """Участник: реквизиты по порядку и ОКПО для блока кодов. source — организация или контрагент.
    parts: [(текст, код)] — код (ИНН, номер счёта…) печатается без переноса внутри; пустых частей нет."""
    account = _text(account)
    parts = [
        (_text(source.full_name) or _text(source.name), False),
        (_labelled("ИНН", source.inn), True),
        (_labelled("КПП", source.kpp), True),
        (_text(source.legal_address) or _text(source.actual_address), False),
        (_labelled("тел.:", source.phone), True),
    ]
    if account:             # банк без номера счёта — не банковские реквизиты
        parts += [(_labelled("р/с", account), True), (_labelled("в банке", bank_name), False),
                  (_labelled("БИК", bik), True), (_labelled("к/с", corr_account), True)]
    return {"parts": [part for part in parts if part[0]], "okpo": _text(source.okpo)}


def parties(organization, counterparty):
    """Четыре блока бланка. В программе отправитель и поставщик — организация документа, получатель и
    плательщик — покупатель: реквизиты повторяются полностью в каждом блоке."""
    own = party(organization, organization.bank_account, organization.bank_name, organization.bik,
                organization.corr_account)
    bank = counterparty_bank(counterparty)
    other = party(counterparty, bank.account, bank.bank_name, bank.bik, bank.corr_account) if bank else party(counterparty)
    return {"sender": own, "supplier": own, "consignee": other, "payer": other}


# ---------- Основание ----------

def basis(shipment):
    """Основание. Номер и дата в блоке кодов — только у автоматического: они берутся из полей
    счёта-основания. Из текста, введённого вручную, номер и дата не извлекаются."""
    text = shipment.torg12_basis_print
    result = {"text": text, "number": "", "date": None}
    if text and not shipment.torg12_basis_is_manual and shipment.invoice_id:
        result.update(number=shipment.invoice.number, date=shipment.invoice.date)
    return result


# ---------- Цена ----------

PRICE_DIGITS = 8                    # столько знаков хватает для количества до миллиона единиц в строке


def unit_price(row):
    """Графа 11: фактическая цена единицы без НДС, после скидки. row — строка печати (views._lines_payload).

    Знаков после запятой — два, а если «количество × цена» с округлением до копеек не даёт сумму графы 12, то
    больше: наименьшее число, при котором даёт. Подбирается только показ цены: сумма, НДС и итог строки остаются
    как в отгрузке. Сначала проверяется цена отгрузки за вычетом скидки и НДС — без скидки и НДС она печатается
    без изменений; из-за округления налога строки она может не подойти — тогда цена равна графе 12, делённой на
    количество."""
    quantity, amount = row["quantity"], row["total_without_vat"]
    actual = row["price"] * (1 - row["discount"] / 100) / (1 + VAT_RATES.get(row["vat_code"], Decimal("0")))
    candidates = [actual, amount / quantity] if quantity else [actual]
    for digits in range(2, PRICE_DIGITS + 1):
        for candidate in candidates:
            price = candidate.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
            if line_total(quantity, price) == amount:       # округление — то же, что у суммы строки отгрузки
                return price
    return price                                            # количество больше миллиона: возможна разница в копейках


def price_width(rows):
    """Ширина графы 11, пт. Обычная — 58: цена из 9 цифр помещается и со шрифтом шире Arial; длиннее — по знакам."""
    longest = max((len(f"{row['unit_price']:f}") - 1 for row in rows), default=0)
    return 58 + 6 * max(0, longest - 9)


# ---------- Количество и числа прописью ----------

def quantity_totals(rows):
    """Итог графы 10: [(количество, единица)]. Складываются только одинаковые единицы. Единица одна —
    одно число без обозначения; единиц несколько — итог по каждой, штуки с килограммами не складываются."""
    totals = {}
    for row in rows:
        unit = row["unit"]
        totals[unit.pk] = (totals.get(unit.pk, (Decimal("0"),))[0] + row["quantity"], unit.name)
    if len(totals) == 1:
        return [(quantity, "") for quantity, _unit in totals.values()]
    return list(totals.values())


def _capital(words):
    return words[:1].upper() + words[1:]


def count_words(number, gender="m", case="n"):
    """Целое прописью: 1 → «Один»; для «мест» gender="n" («Одно»), для «на … листах» case="p" («Двух»)."""
    if not number:
        return ""
    return _capital(num2words(int(number), lang="ru", gender=gender, case=case))


def mass_words(kilograms):
    """Масса прописью: 12.500 → «Двенадцать кг 500 г»."""
    if not kilograms:
        return ""
    whole = int(kilograms)
    grams = int((kilograms - whole) * 1000)
    return _capital(num2words(whole, lang="ru")) + " кг" + (f" {grams} г" if grams else "")


# ---------- Дополнительные реквизиты (карточка отгрузки) ----------

def packing(shipment):
    """{id строки: Torg12LineDetails}. Сведения о прежнем товаре строки не печатаются."""
    found = Torg12LineDetails.objects.filter(line__shipment=shipment, product=F("line__product"))
    return {details.line_id: details for details in found}


def full_sum(rows, name):
    """Сумма сведений по строкам — только если они указаны во всех строках: неполный итог ввёл бы в
    заблуждение. Иначе None."""
    values = [getattr(row["packing"], name, None) for row in rows]
    return sum(values) if values and None not in values else None


def extra(shipment, rows):
    """Реквизиты всей накладной. Масса брутто — указанная для накладной, иначе сумма по строкам; масса
    нетто — только указанная: количество товара бывает и не в килограммах."""
    details = Torg12Details.objects.filter(shipment=shipment).first() or Torg12Details()
    places = full_sum(rows, "places")
    gross = details.gross_mass if details.gross_mass is not None else full_sum(rows, "gross_mass")
    return {
        "places": places,
        "places_words": count_words(places, gender="n"),
        "gross": gross,
        "gross_words": mass_words(gross),
        "net": details.net_mass,
        "net_words": mass_words(details.net_mass),
        "attachments_words": count_words(details.attachment_sheets, case="p"),
        "certificates_words": count_words(details.certificate_sheets, case="p"),
        "waybill_number": details.waybill_number,
        "waybill_date": details.waybill_date,
        "proxy_number": details.proxy_number,
        "proxy_date": details.proxy_date,
        "proxy_people": ", ".join(filter(None, (_text(details.proxy_issued_by), _text(details.proxy_issued_to)))),
    }


# ---------- Подписанты ----------

SOLE_PROPRIETOR = "Индивидуальный предприниматель"


def is_entrepreneur(organization):
    """ИП: отмечен вид «ИП» или ИНН из 12 цифр (у юридических лиц — 10)."""
    return organization.kind == organization.KIND_ENTREPRENEUR or len(_text(organization.inn)) == 12


def director_position(organization):
    """Должность руководителя. «Генеральный директор» — значение поля по умолчанию; у ИП такой должности
    нет, поэтому нетронутое (или пустое) значение печатается у ИП как «Индивидуальный предприниматель»."""
    position = _text(organization.director_position)
    default = organization._meta.get_field("director_position").default
    if is_entrepreneur(organization) and position in ("", default):
        return SOLE_PROPRIETOR
    return position


def _same_person(one, other):
    """«Иванов И. И.» и «Иванов И.И.» — одно лицо; «Иванов И.И.» и «Иванов Иван Иванович» — не доказано."""
    def key(name):
        return "".join(name.lower().replace("ё", "е").replace(".", " ").split())
    return key(one) == key(other)


def signers(organization, signature=""):
    """Подписанты отправителя — из карточки организации (ОКПО, ТОРГ-12 и подписи настраиваются там один раз).

    Отпуск разрешил — тот, кто указан в карточке; не указан — руководитель. signature — картинка подписи
    руководителя: в строке другого лица она не ставится. Главный бухгалтер или отпустивший груз не
    указан — его строка пустая, у ИП тоже."""
    director, allowed = _text(organization.director_name), _text(organization.release_allowed_name)
    if allowed and not (director and _same_person(allowed, director)):
        permit = {"position": _text(organization.release_allowed_position), "name": allowed, "signature": ""}
    else:
        position = _text(organization.release_allowed_position) if allowed else ""
        permit = {"position": (position or director_position(organization)) if director else "",
                  "name": director, "signature": signature}
    return {
        "allowed": permit,
        "accountant": {"name": _text(organization.accountant_name)},
        "released": {"position": _text(organization.released_by_position),
                     "name": _text(organization.released_by_name)},
    }


def torg12_context(shipment, rows, signature=""):
    """Дополнение к данным печати отгрузки. rows — строки печати (views._lines_payload), только товары;
    в каждую добавляются packing — упаковка и масса строки или None — и цена графы 11."""
    known = packing(shipment)
    for row in rows:
        row["packing"] = known.get(row["line_id"])
        row["unit_price"] = unit_price(row)
        row["unit_price_digits"] = -row["unit_price"].as_tuple().exponent
    additional = extra(shipment, rows)
    return {
        "extra": additional,
        "packed": bool(known) or additional["gross"] is not None,      # графы 6–9 заполнены — им нужна ширина
        "price_width": price_width(rows),
        "parties": parties(shipment.organization, shipment.customer),
        "basis": basis(shipment),
        "quantity_totals": quantity_totals(rows),
        "records_words": count_words(len(rows)),
        "signers": signers(shipment.organization, signature),
    }
