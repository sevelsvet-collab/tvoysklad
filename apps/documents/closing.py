"""Акт и УПД: статус УПД, подписанты и предупреждения сотруднику перед печатью.

Требования сверены 23.12.2026 (подробно — docs/accounting-fixes-a.md):
— НК РФ, ст. 168, п. 5: продавец на УСН, освобождённый от НДС, счета-фактуры не составляет;
— письмо ФНС России от 21.10.2013 № ММВ-20-3/96@ (рекомендованная форма УПД), приложения № 2 и 3: статус «2» —
  только первичный документ; строка 5 «К платёжно-расчётному документу» и графа 7 не заполняются, у неплательщика
  НДС нет значений и в графе 8;
— Закон № 402-ФЗ, ст. 9, ч. 2: в первичном документе нужны должность, подпись и фамилия подписавшего.

Статус зависит от строк самого документа, а не от настройки организации: переход организации на НДС или
обратно не меняет прежние отгрузки."""
from apps.core.constants import VAT_NONE

from . import torg12

UPD_INVOICE = "1"               # счёт-фактура и передаточный документ (акт)
UPD_TRANSFER = "2"              # передаточный документ (акт)


def upd_status(vat_codes, organization):
    """Статус УПД по ставкам всех строк. «2» — если НДС нет ни в одной строке. Ставка 0 % — это НДС, поэтому
    такая строка, как и любая облагаемая, оставляет статус «1». В пустой отгрузке ставок нет — по организации."""
    codes = set(vat_codes)
    if not codes:
        return UPD_INVOICE if organization.vat_payer else UPD_TRANSFER
    return UPD_TRANSFER if codes == {VAT_NONE} else UPD_INVOICE


def executor(organization):
    """Кто подписывает со стороны организации — руководитель из её карточки. ФИО нет — должность тоже не
    печатается: и то и другое вписывают от руки (так же, как в ТОРГ-12: torg12.signers)."""
    name = torg12._text(organization.director_name)
    return {"name": name, "position": torg12.director_position(organization) if name else ""}


def signers_context(shipment):
    """Подписанты акта и УПД. Кто подписывает за покупателя, программа не знает: его строки пустые. Физическое
    лицо подписывает за себя — строки «должность» у него нет."""
    customer = shipment.customer
    return {"executor": executor(shipment.organization), "customer_is_person": customer.kind == customer.KIND_PERSON}


def upd_context(shipment, rows):
    """Дополнение к данным печати отгрузки. rows — строки печати (views._lines_payload): в каждую добавляется цена
    после скидки, при которой «количество × цена» даёт сумму строки, как в ТОРГ-12."""
    for row in rows:
        row["unit_price"] = torg12.unit_price(row)
        row["unit_price_digits"] = -row["unit_price"].as_tuple().exponent
    status = upd_status([row["vat_code"] for row in rows], shipment.organization)
    longest = max((len(f"{row['unit_price']:f}") - 1 for row in rows), default=0) if status == UPD_TRANSFER else 0
    return {
        "upd_status": status,
        "is_transfer": status == UPD_TRANSFER,
        "has_goods": any(not row["product"].is_service for row in rows) or not rows,
        "price_width": 54 + 5 * max(0, longest - 8),        # обычная цена — до 8 цифр (999 999,99)
        **signers_context(shipment),
    }


def print_notes(shipment):
    """Предупреждения для карточки отгрузки: чего не хватит в акте и УПД. Печать они не запрещают."""
    organization = shipment.organization
    notes = []
    signer = executor(organization)
    if not signer["name"]:
        notes.append(f"В карточке организации «{organization.name}» не указан руководитель: в акте и УПД должность, "
                     "подпись и ФИО исполнителя нужно вписать от руки.")
    elif not signer["position"]:
        notes.append(f"В карточке организации «{organization.name}» не указана должность руководителя: в акте и УПД "
                     "её нужно вписать от руки.")
    codes = list(shipment.lines.order_by().values_list("vat_rate", flat=True).distinct())
    if codes and upd_status(codes, organization) == UPD_INVOICE:
        why = "" if organization.vat_payer else ", хотя организация — не плательщик НДС"
        notes.append(f"В строках отгрузки есть ставка НДС{why}. УПД напечатается со статусом 1, как счёт-фактура, но "
                     "заполняется не полностью: до отправки покупателю проверьте его с бухгалтером.")
    return notes
