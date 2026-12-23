"""Платежи и возвраты денег, повторные отгрузки, возвраты товара, договоры, банковские счета, целостность."""
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from django.db import connections
from django.db.models import Count, F, Q, Sum

from apps.core.constants import DOC_POSTED, VAT_CHOICES
from apps.finance import refunds, services
from apps.finance.models import Payment, RefundAllocation
from apps.inventory import return_limits
from apps.orders.models import OrderInvoice
from apps.partners import contracts as contract_text
from apps.partners.models import Contract, ContractTemplate, Counterparty
from apps.purchases.models import Receipt
from apps.sales.models import CustomerReturnLine, Invoice, Shipment

from .guard import ALIAS
from .world import KINDS, SMALL, ZERO, by_product, chunks, lines_of, total_of

# Такой текст назначения программа пишет сама, создавая платёж из счёта (apps/finance/views.py)
FROM_INVOICE = re.compile(r"Оплата по счёту № (?P<number>.+) от (?P<date>\d{2}\.\d{2}\.\d{4})")


# ---------- платежи

def payments(world, out):
    total = posted_total = 0
    ids = set()
    fields = ("kind", "status", "settlement_purpose", "organization_id", "counterparty_id", "invoice_id", "amount",
              "purpose", "account__organization_id", "invoice__organization_id", "invoice__customer_id")
    for rows in chunks(Payment.objects, fields, world.chunk):
        lone = []
        for row in rows:
            pk, kind, status, purpose, org, party, invoice_id, amount, text, account_org, invoice_org, customer = row
            posted = status == DOC_POSTED
            total += 1
            posted_total += posted
            if world.with_ids:
                ids.add(pk)
            out.checked("D-PAY-05")
            out.checked("D-PAY-13")
            wrong = _wrong_link(kind, purpose, org, party, invoice_id, account_org, invoice_org, customer)
            if wrong:
                out.hit("D-PAY-05", "payment", pk)
                for reason in wrong:
                    out.detail("D-PAY-05", reason)
            if amount < 0 or (posted and amount == 0):              # services.invalid_amounts
                out.hit("D-PAY-13", "payment", pk, detail="отрицательная" if amount < 0 else "проведён с нулём")
            if kind == Payment.KIND_IN and invoice_id is None:
                lone.append((pk, posted, purpose, org, text))
        _without_invoice(out, lone)
    out.population["payment"] = {"всего": total, "проведено": posted_total}
    if world.with_ids:
        out.population_ids["payment"] = ids


def _wrong_link(kind, purpose, org, party, invoice_id, account_org, invoice_org, customer):
    """Правила services.link_errors без запроса на каждый платёж. Совпадение с ним держит тест."""
    wrong = []
    if account_org != org:
        wrong.append("касса или счёт другой организации")
    if invoice_id is not None:
        if kind != Payment.KIND_IN:
            wrong.append("исходящий платёж у счёта покупателю")
        elif invoice_org != org:
            wrong.append("счёт другой организации")
        elif customer != party:
            wrong.append("счёт другого покупателя")
    if services.purpose_errors({"settlement_purpose": purpose, "kind": kind, "invoice_id": invoice_id}):
        wrong.append("назначение не подходит")
    return wrong


def _without_invoice(out, lone):
    if not lone:
        return
    lost = set(RefundAllocation.objects.filter(source_id__in=[row[0] for row in lone], source_invoice__isnull=False)
               .values_list("source_id", flat=True))
    named = {}
    for pk, _, _, org, text in lone:
        match = FROM_INVOICE.match(text)
        if match:
            try:
                named[pk] = (org, match["number"], datetime.strptime(match["date"], "%d.%m.%Y").date())
            except ValueError:              # «от 99.99.2026» — текст не от программы
                continue
    existing = set(Invoice.objects.filter(number__in={number for _, number, _ in named.values()}).values_list(
        "organization_id", "number", "date")) if named else set()
    for pk, posted, purpose, _, _ in lone:
        state = "проведённые" if posted else "черновики"
        for check_id in ("D-PAY-09", "D-PAY-10", "D-PAY-11", "D-PAY-12"):
            out.checked(check_id)
        if pk in lost:
            out.hit("D-PAY-10", "payment", pk)
        elif pk in named:
            out.hit("D-PAY-11", "payment", pk, detail="счёт с таким номером и датой есть" if named[pk] in existing
                    else "счёта с таким номером и датой нет")
        elif purpose == Payment.PURPOSE_CUSTOMER_PAYMENT:
            out.hit("D-PAY-12", "payment", pk, detail=state)
        else:
            out.hit("D-PAY-09", "payment", pk, detail=state)


# ---------- возвраты денег

PROBLEMS = (                # начало или часть текста refunds.problems() → пояснение без данных
    ("распределение у платежа", "распределение не у возврата"),
    ("— не «Оплата от покупателя»", "исходный платёж — не оплата покупателя"),
    ("не проведена", "исходная оплата не проведена"),
    ("другой организации", "другая организация"),
    ("другого контрагента", "другой контрагент"),
    ("сменился счёт-основание", "у исходной оплаты сменился счёт"),
    ("недопустимая сумма", "недопустимая сумма"),
    ("больше суммы оплаты", "возвращено больше оплаты"),
    ("больше суммы возврата", "распределено больше возврата"),
    ("проведён, распределено", "распределена не вся сумма"),
)


def money_back(world, out):
    posted = Payment.objects.filter(kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_CUSTOMER_REFUND,
                                    status=DOC_POSTED)
    refund_ids = set(posted.values_list("pk", flat=True))
    for check_id in ("D-REF-01", "D-REF-02", "D-REF-03", "D-REF-05"):
        out.checked(check_id, len(refund_ids))
    for pk in refund_ids:
        out.hit("D-REF-01", "payment", pk)
    for payment, allocated, old in refunds.unresolved():
        if allocated > payment.amount:
            continue                                                # это D-REF-04
        detail = "до появления распределения" if old else "нарушение, см. D-REF-04"
        out.hit("D-REF-03" if allocated else "D-REF-02", "payment", payment.pk, detail=detail)

    out.checked("D-REF-04", RefundAllocation.objects.values("refund_id").distinct().count())
    for payment, text in refunds.problems():
        label = next((label for part, label in PROBLEMS if part in text), "другое нарушение")
        out.hit("D-REF-04", "payment", payment.pk, detail=label)

    several = (RefundAllocation.objects.filter(refund_id__in=posted.values("pk")).order_by().values("refund_id")
               .annotate(number=Count("pk")).filter(number__gt=1))
    for pk in several.values_list("refund_id", flat=True):
        out.hit("D-REF-05", "payment", pk, detail="по нескольким оплатам")
    partial = (RefundAllocation.objects.filter(refund__status=DOC_POSTED).order_by().values("source_id")
               .annotate(total=Sum("amount")).filter(total__lt=F("source__amount")))
    for pk in partial.values_list("source_id", flat=True):
        out.hit("D-REF-05", "payment", pk, detail="возвращена часть оплаты")

    unclear = Payment.objects.filter(kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_UNALLOCATED,
                                     status=DOC_POSTED)
    out.checked("D-REF-08", unclear.count())
    for pk in unclear.exclude(counterparty__partner_type=Counterparty.TYPE_SUPPLIER).values_list("pk", flat=True):
        out.hit("D-REF-08", "payment", pk)


# ---------- отгрузки без счёта и повторные

def shipments(world, out):
    posted = Shipment.objects.filter(status=DOC_POSTED)
    number = posted.count()
    out.checked("D-SHIP-10", number)
    out.checked("D-SHIP-11", number)
    for rows in chunks(posted.filter(invoice__isnull=True), (), world.chunk * 4):
        for (pk,) in rows:
            out.hit("D-SHIP-11", "shipment", pk)

    same_day = list(posted.order_by().values_list("organization_id", "customer_id", "date")
                    .annotate(number=Count("pk")).filter(number__gt=1).order_by("date", "organization_id", "customer_id"))
    for start in range(0, len(same_day), 100):
        condition = Q()
        for org, customer, day, _ in same_day[start:start + 100]:
            condition |= Q(organization_id=org, customer_id=customer, date=day)
        found = list(posted.filter(condition).order_by("pk").values_list(
            "pk", "organization_id", "customer_id", "date", "invoice_id"))
        lines = lines_of(KINDS["shipment"], [row[0] for row in found])
        serials = _serials([row[0] for row in found])
        groups = defaultdict(list)
        for pk, org, customer, day, invoice_id in found:
            content = tuple(sorted((line.product, line.quantity, line.price, line.discount) for line in lines.get(pk, [])))
            if content:
                groups[org, customer, day, content, serials.get(pk, "")].append((pk, invoice_id))
        for group in groups.values():
            _repeated(out, group)


def _serials(ids):
    """{отгрузка: серийные номера}: одинаковый товар с разными номерами — разные экземпляры."""
    result = defaultdict(list)
    for pk, text in KINDS["shipment"].lines.objects.filter(shipment_id__in=ids).exclude(serial_numbers="").values_list(
            "shipment_id", "serial_numbers"):
        result[pk].append(text)
    return {pk: "\n".join(sorted(texts)) for pk, texts in result.items()}


def _repeated(out, group):
    """Повтор возможен, если хотя бы одна из одинаковых отгрузок без счёта. Отгрузки со счетами — разные
    покупки или части одного счёта; превышение счёта показывает D-SHIP-04."""
    if len(group) > 1 and any(invoice_id is None for _, invoice_id in group):
        for pk, _ in group:
            out.hit("D-SHIP-10", "shipment", pk, cases=0)
        out.detail("D-SHIP-10", "групп одинаковых отгрузок")
        out.found["D-SHIP-10"].cases += len(group) - 1


# ---------- возвраты товара (правила return_limits.violations без запроса на каждый документ)

def goods_back(world, out):
    for basis_name, (_, model_name) in return_limits.BASES.items():
        config = return_limits.RETURNS[model_name.lower()]
        returns_kind = KINDS["customer_return" if basis_name == "shipment" else "supplier_return"]
        fk, partner = config["basis_fk"], config["partner"]
        posted = returns_kind.model.objects.filter(status=DOC_POSTED, **{f"{fk}__isnull": False})
        basis_ids = sorted(set(posted.values_list(f"{fk}_id", flat=True)))
        fields = ("pk", "status", "organization_id", f"{partner}_id", "date", "time", "created_at")
        for start in range(0, len(basis_ids), world.chunk):
            part = basis_ids[start:start + world.chunk]
            bases = KINDS[basis_name].model.objects.only(*fields).in_bulk(part)
            basis_lines = lines_of(KINDS[basis_name], part)
            returns = defaultdict(list)
            for document in posted.filter(**{f"{fk}_id__in": part}).only(*fields, f"{fk}_id").order_by("pk"):
                returns[getattr(document, f"{fk}_id")].append(document)
            return_lines = lines_of(returns_kind, [document.pk for group in returns.values() for document in group])
            for pk in part:
                _one_basis(out, basis_name, returns_kind.key, partner, bases[pk], basis_lines.get(pk, []),
                           [(document, return_lines.get(document.pk, [])) for document in returns[pk]])
    foreign_line = (CustomerReturnLine.objects.filter(document__status=DOC_POSTED, shipment_line__isnull=False)
                    .filter(Q(document__shipment__isnull=True) | ~Q(shipment_line__shipment_id=F("document__shipment_id"))))
    for pk in foreign_line.values_list("document_id", flat=True):
        out.hit("D-LINK-03", "customer_return", pk, detail="строка из другой отгрузки")
    _return_rates(world, out)


def _one_basis(out, basis_key, return_key, partner, basis, basis_lines, returns):
    is_posted = basis.status == DOC_POSTED
    out.checked("D-LINK-01")
    taken = defaultdict(lambda: ZERO)
    for document, lines in returns:
        out.checked("D-LINK-02")
        out.checked("D-LINK-03")
        for product, quantity in by_product(lines).items():
            taken[product] += quantity
        if (document.organization_id, getattr(document, f"{partner}_id")) != (
                basis.organization_id, getattr(basis, f"{partner}_id")):
            out.hit("D-LINK-02", return_key, document.pk)
        if is_posted and return_limits.chronology_key(document) <= return_limits.chronology_key(basis):
            out.hit("D-LINK-03", return_key, document.pk, detail="возврат раньше документа")
    given = by_product(basis_lines) if is_posted else {}
    over = sum(quantity > given.get(product, ZERO) for product, quantity in taken.items())
    if over:
        out.hit("D-LINK-01", basis_key, basis.pk, over, detail=None if is_posted else "документ не проведён")
    elif basis_key == "shipment" and given and all(taken.get(product, ZERO) == quantity
                                                   for product, quantity in given.items()):
        out.checked("D-CALC-07")
        rest = total_of(basis_lines) - sum((total_of(lines) for _, lines in returns), ZERO)
        if ZERO < abs(rest) <= SMALL:
            out.hit("D-CALC-07", "shipment", basis.pk, detail=f"на {int(abs(rest) * 100)} коп.")


def _return_rates(world, out):
    """Ставка возврата против исходного документа: по строке отгрузки, если она указана, иначе по товару."""
    known = dict(VAT_CHOICES)
    for key, basis_key, fk in (("customer_return", "shipment", "shipment_id"),
                               ("supplier_return", "receipt", "receipt_id")):
        kind = KINDS[key]
        with_basis = kind.model.objects.filter(status=DOC_POSTED, **{f"{fk[:-3]}__isnull": False})
        exact = dict(CustomerReturnLine.objects.filter(document__in=with_basis, shipment_line__isnull=False).values_list(
            "pk", "shipment_line__vat_rate")) if key == "customer_return" else {}
        for rows in chunks(with_basis, (fk,), world.chunk):
            basis_lines = lines_of(KINDS[basis_key], {basis for _, basis in rows})
            for pk, lines in lines_of(kind, [pk for pk, _ in rows]).items():
                rates = defaultdict(set)
                for line in basis_lines.get(dict(rows)[pk], []):
                    rates[line.product].add(line.rate)
                for line in lines:
                    allowed = {exact[line.pk]} if line.pk in exact else rates.get(line.product)
                    if not allowed:
                        continue                                    # товара в исходном документе нет: D-LINK-01
                    out.checked("D-TAX-09")
                    if line.rate not in allowed and line.rate in known:
                        out.hit("D-TAX-09", key, pk, detail="возврат и исходный документ")


# ---------- банковские счета и договоры

BANK_PLACEHOLDERS = {"Банк контрагента", "Расчётный счёт контрагента", "БИК контрагента", "Корр. счёт контрагента"}
VAT_PLACEHOLDER = "Ставка НДС"
OURS = {"Наша организация": "name", "Наш ИНН": "inn", "Наш адрес": "legal_address", "Наш банк": "bank_name",
        "Наш расчётный счёт": "bank_account", "Наш БИК": "bik", "Наш руководитель": "director_name",
        "Мы в лице": "director_name"}
THEIRS = {"ИНН контрагента": "inn", "Адрес контрагента": "legal_address"}


def banks(world, out):
    for pk, org in world.organizations.items():
        if org.is_active:
            out.checked("D-BANK-01")
            if not all((org.bank_name, org.bank_account, org.bik, org.corr_account)):
                out.hit("D-BANK-01", "organization", pk)
    out.population["organization"] = {"всего": len(world.organizations),
                                      "действующих": sum(org.is_active for org in world.organizations.values())}
    total = 0
    ids = set()
    states = Counter()
    for rows in chunks(Counterparty.objects, (), world.chunk * 4):
        for (pk,) in rows:
            total += 1
            if world.with_ids:
                ids.add(pk)
            accounts, main = world.bank_states.get(pk, (0, 0))
            if not accounts:
                out.hit("D-BANK-02", "counterparty", pk)
            elif accounts == 1:
                states["один счёт"] += 1
            elif main == 1:
                states["несколько счетов, основной один"] += 1
            elif main == 0:
                out.hit("D-BANK-03", "counterparty", pk)
            if main > 1:
                out.hit("D-BANK-04", "counterparty", pk)
    for check_id in ("D-BANK-02", "D-BANK-03", "D-BANK-04"):
        out.checked(check_id, total)
    for text, number in states.items():
        out.detail("D-BANK-02", text, number)
    out.population["counterparty"] = {"всего": total}
    if world.with_ids:
        out.population_ids["counterparty"] = ids
        out.population_ids["organization"] = set(world.organizations)


def _placeholders(text):
    return {name.strip() for name in contract_text.PLACEHOLDER_RE.findall(text or "")}


def contracts(world, out):
    """Договоры по шаблону: что подставит печать. Сам текст договора не собирается."""
    templates = {}
    for template in ContractTemplate.objects.all():
        used = _placeholders(template.intro) | _placeholders(template.outro)
        if template.kind in contract_text._PARTY_ROLES:             # таблица реквизитов печатается всегда
            for _, our, their in contract_text._REQUISITE_ROWS:
                used |= {our, their}
            used |= {"Наша организация", "Наш руководитель", "Контрагент", "Руководитель контрагента"}
        templates[template.pk] = used
    total = 0
    ids = set()
    size = max(1, world.chunk // 5)                                 # с договором читаются тексты его пунктов
    contracts_all = Contract.objects.order_by()
    last = 0
    while True:
        part = list(contracts_all.filter(pk__gt=last).order_by("pk").select_related("counterparty")
                    .prefetch_related("answers__option")[:size])
        if not part:
            break
        last = part[-1].pk
        for contract in part:
            total += 1
            if world.with_ids:
                ids.add(contract.pk)
            if contract.template_id is None:                        # без шаблона печатать нечего
                continue
            used = set(templates[contract.template_id])
            for answer in contract.answers.all():
                used |= _placeholders(answer.text)
            _one_contract(world, out, contract, used)
    out.population["contract"] = {"всего": total}
    if world.with_ids:
        out.population_ids["contract"] = ids


def _one_contract(world, out, contract, used):
    pk, party = contract.pk, contract.counterparty
    org = world.organizations.get(contract.organization_id)
    for check_id in ("D-BANK-05", "D-BANK-06", "D-BANK-07", "D-BANK-08"):
        out.checked(check_id)
    if used & BANK_PLACEHOLDERS and world.bank_unclear(party.pk):
        out.hit("D-BANK-05", "contract", pk, detail="основной не отмечен" if world.bank_states[party.pk][1] == 0
                else "основных несколько")
    empty = _empty(used, org, party, world.bank_states.get(party.pk, (0, 0))[0])
    if empty:
        out.hit("D-BANK-06", "contract", pk)
        for side in empty:
            out.detail("D-BANK-06", side)
    if VAT_PLACEHOLDER in used and "упрощённой" in contract_text._vat_label(org):
        out.hit("D-BANK-07", "contract", pk, detail="договор без организации" if org is None else None)
    out.hit("D-BANK-08", "contract", pk)
    if contract.scan:
        out.detail("D-BANK-08", "есть скан подписанного")
    if contract.created_at and party.updated_at > contract.created_at + timedelta(minutes=1):
        out.detail("D-BANK-08", "карточку контрагента меняли после создания договора")


def _empty(used, org, party, accounts):
    """Чего не хватает. Гражданину не нужны ИНН, банковский счёт и руководитель, ИП — руководитель."""
    sides = []
    if org is None:
        if used & set(OURS):
            sides.append("не выбрана организация")
    elif any(not getattr(org, name) for text, name in OURS.items() if text in used):
        sides.append("реквизиты организации")
    needed = dict(THEIRS)
    if party.kind == Counterparty.KIND_PERSON:
        needed.pop("ИНН контрагента")
    missing = any(not getattr(party, name) for text, name in needed.items() if text in used)
    if party.kind != Counterparty.KIND_PERSON and used & BANK_PLACEHOLDERS and not accounts:
        missing = True
    if party.kind == Counterparty.KIND_LEGAL and not party.director_name and used & {
            "Руководитель контрагента", "Контрагент в лице"}:
        missing = True
    if missing:
        sides.append("реквизиты контрагента")
    return sides


# ---------- целостность

def integrity(world, out):
    for key, model, partner in (("invoice", Invoice, "customer_id"), ("receipt", Receipt, "supplier_id")):
        with_contract = model.objects.filter(contract__isnull=False)
        out.checked("D-LINK-06", with_contract.count())
        other_party = with_contract.exclude(contract__counterparty_id=F(partner))
        for pk in other_party.values_list("pk", flat=True):
            out.hit("D-LINK-06", key, pk, detail="другой контрагент")
        other_org = with_contract.filter(contract__counterparty_id=F(partner), contract__organization__isnull=False)
        for pk in other_org.exclude(contract__organization_id=F("organization_id")).values_list("pk", flat=True):
            out.hit("D-LINK-06", key, pk, detail="другая организация")

    out.checked("D-LINK-07", OrderInvoice.objects.count())
    alien = OrderInvoice.objects.exclude(invoice__organization_id=F("order__organization_id"),
                                         invoice__customer_id=F("order__customer_id"))
    for pk in alien.values_list("invoice_id", flat=True):
        out.hit("D-LINK-07", "invoice", pk)
    foreign_keys(out)


def foreign_keys(out):
    """SQLite находит битые ссылки сама. PostgreSQL их не допускает — кроме связей, которые добавили
    без проверки (NOT VALID): тогда число битых строк неизвестно, случаем считается сама связь."""
    connection = connections[ALIAS]
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            cursor.execute("SELECT count(*) FROM sqlite_master WHERE type = 'table' AND sql LIKE '%REFERENCES%'")
            out.checked("D-LINK-08", cursor.fetchone()[0])
            cursor.execute("PRAGMA foreign_key_check")
            broken = Counter(row[0] for row in cursor.fetchall())
        else:
            cursor.execute("SELECT conrelid::regclass::text, convalidated FROM pg_constraint WHERE contype = 'f'")
            rows = cursor.fetchall()
            out.checked("D-LINK-08", len(rows))
            broken = Counter(table for table, valid in rows if not valid)
    out.found["D-LINK-08"].cases += sum(broken.values())
    for table, number in broken.items():
        out.detail("D-LINK-08", f"таблица {table}", number)
