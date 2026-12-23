"""Строки документов: ставки, расчёты, печатные формы. Один проход по каждому виду документа."""
from collections import Counter
from datetime import timedelta

from django.db.models import Count, Min
from django.db.models.functions import TruncMinute

from apps.catalog.models import Product
from apps.core import line_rules
from apps.core.constants import DOC_POSTED, VAT_0, VAT_20, VAT_CHOICES, VAT_NONE, VAT_RATES, line_total, vat_amount
from apps.documents import closing
from apps.finance.models import Payment

from .world import CENTS, KINDS, NEW_RATE_DATE, SMALL, ZERO, chunks, half_up, lines_of, taxed, total_of

RATES = dict(VAT_CHOICES)
IMPORT_BATCH = 10           # столько карточек за минуту вручную не создают
STATUS = {True: "в проведённых", False: "в черновиках"}
EMPTY = {"invoice": "выставленный счёт", "shipment": "проведённая отгрузка"}


def rate_label(rate):
    """Ставка для отчёта. Неизвестное значение не печатается: в нём может быть что угодно."""
    return RATES.get(rate, "неизвестная" if rate else "пустая")


def scan(world, out, key):
    """Все документы вида key: свойства строк и документа целиком."""
    kind = KINDS[key]
    extra = {"shipment": ("customer_id", "invoice_id"), "invoice": ("customer_id",)}.get(key, ())
    total = posted_total = 0
    ids = set()
    for rows in chunks(kind.model._base_manager, ("organization_id", "date", "status", *extra), world.chunk):
        lines = lines_of(kind, [row[0] for row in rows])
        advances = _advances({row[5] for row in rows if row[5]}) if key == "shipment" else {}
        for pk, organization_id, day, status, *rest in rows:
            posted = status == kind.posted
            total += 1
            posted_total += posted
            if world.with_ids:
                ids.add(pk)
            own = lines.get(pk, [])
            org = world.organizations[organization_id]
            _rates(out, key, pk, own, org, day, posted)
            _amounts(out, key, pk, own, posted)
            if posted and key in ("invoice", "shipment") and own:
                _prints(world, out, key, pk, own, org, rest)
                if key == "shipment":
                    _upd(out, pk, own, org, advance=rest[1] in advances and advances[rest[1]] <= day)
    out.population[key] = {"всего": total, "проведено": posted_total}
    if world.with_ids:
        out.population_ids[key] = ids


def _advances(invoice_ids):
    """{счёт: день первого проведённого поступления} — был ли аванс к дню отгрузки."""
    return dict(Payment.objects.filter(invoice_id__in=invoice_ids, status=DOC_POSTED, kind=Payment.KIND_IN).order_by()
                .values_list("invoice_id").annotate(first=Min("date")))


def _rates(out, key, pk, lines, org, day, posted):
    used = Counter(line.rate for line in lines)
    for rate, number in used.items():
        out.rates[key, rate_label(rate), "строк"] += number
        out.rates[key, rate_label(rate), "документов"] += 1
    known = {rate for rate in used if rate in RATES}
    charged = known - {VAT_NONE}
    for check_id in ("D-TAX-01", "D-TAX-02", "D-TAX-04", "D-TAX-08"):
        out.checked(check_id)
    out.checked("D-TAX-05", len(lines))
    if charged:
        out.hit("D-TAX-01", key, pk)
        if not org.charges_vat:
            out.hit("D-TAX-02", key, pk, detail=STATUS[posted])
            out.detail("D-TAX-02", "строк со ставкой", sum(used[rate] for rate in charged))
    if VAT_0 in known:
        out.hit("D-TAX-04", key, pk)
    if len(used) > 1:
        out.hit("D-TAX-08", key, pk, detail="ставка и «Без НДС» вместе" if VAT_NONE in used else None)
    unknown = sum(number for rate, number in used.items() if rate not in RATES)
    if unknown:
        out.hit("D-TAX-05", key, pk, unknown)
    if key in ("invoice", "shipment", "receipt"):
        out.checked("D-TAX-03")
        if VAT_20 in known and day >= NEW_RATE_DATE:
            out.hit("D-TAX-03", key, pk, detail=STATUS[posted])


def _amounts(out, key, pk, lines, posted):
    quantity = sum(line.quantity <= 0 for line in lines)
    price = sum(line.price < 0 for line in lines)
    discount = sum(not 0 <= line.discount <= 100 for line in lines)
    for check_id, number in (("D-CALC-01", quantity), ("D-CALC-02", price), ("D-CALC-03", discount)):
        out.checked(check_id, len(lines))
        if number:
            out.hit(check_id, key, pk, number, detail=STATUS[posted])

    if KINDS[key].model.FORBID_FREE_LINES:
        out.checked("D-CALC-09", len(lines))
        free = sum(not line_rules.value_problems(line.quantity, line.price, line.discount)
                   and line_rules.free_problem(line.quantity, line.price, line.discount) is not None for line in lines)
        if free:
            out.hit("D-CALC-09", key, pk, free, detail=STATUS[posted])

    for line in lines:
        if line.discount:
            out.checked("D-CALC-06")
            if line.discount != line.discount.quantize(CENTS):
                out.hit("D-CALC-06", key, pk)

    if not lines:
        if posted:
            out.checked("D-LINK-04")
            out.hit("D-LINK-04", key, pk, detail=EMPTY.get(key, "другой документ"))
        return
    total = total_of(lines)
    if posted:
        out.checked("D-LINK-04")
        out.checked("D-CALC-08")
        if total <= 0:
            out.hit("D-CALC-08", key, pk, detail="ровно ноль" if total == 0 else "меньше нуля")

    out.checked("D-CALC-04")
    out.checked("D-CALC-05")
    proposed = sum((half_up(line.exact) for line in lines), ZERO)
    if proposed != total:
        out.hit("D-CALC-04", key, pk, detail=_kopecks(proposed - total))
    tax = sum((vat_amount(line.total, line.rate) for line in lines), ZERO)
    if tax and tax != sum((_tax_half_up(line) for line in lines), ZERO):
        out.detail("D-CALC-04", "документов, где отличался бы НДС")
    shown = half_up(sum((max(line.exact, ZERO) for line in lines), ZERO))      # static/js/doc-lines.js
    if shown != total:
        out.hit("D-CALC-05", key, pk, detail=_kopecks(shown - total))


def _tax_half_up(line):
    rate = VAT_RATES.get(line.rate) or ZERO
    return half_up(line.total * rate / (1 + rate))


def _kopecks(difference):
    difference = abs(difference)
    if difference <= SMALL:
        return f"на {int(difference * 100)} коп."
    return "больше чем на 5 коп."


def _discounted(lines):
    """Колонка скидки в счёте и акте: есть, если скидка изменила сумму (documents.views._discounts)."""
    return any(line.discount and line_total(line.quantity, line.price) != line.total for line in lines)


def _prints(world, out, key, pk, lines, org, rest):
    out.checked("D-PRINT-07")
    if not taxed(lines) and any(line.rate == VAT_0 for line in lines):
        out.hit("D-PRINT-07", key, pk)
    out.checked("D-PRINT-09")
    if org.signature or org.stamp:
        out.hit("D-PRINT-09", key, pk)
    if key == "invoice":
        out.checked("D-PRINT-04")
        if _discounted(lines):
            out.hit("D-PRINT-04", key, pk, detail="в счетах")
        return
    customer_id, _ = rest
    services = [line for line in lines if line.is_service]
    if services:
        out.checked("D-PRINT-03")
        signer = closing.executor(org)
        if not (signer["name"] and signer["position"]):
            out.hit("D-PRINT-03", key, pk, detail="нет должности" if signer["name"] else "нет руководителя")
        out.checked("D-PRINT-04")
        if _discounted(services):
            out.hit("D-PRINT-04", key, pk, detail="в актах")
    if len(services) < len(lines):
        out.checked("D-PRINT-08")
        if world.bank_unclear(customer_id):
            out.hit("D-PRINT-08", key, pk)


def _upd(out, pk, lines, org, advance):
    """УПД отгрузки: статус — тот, который поставит форма (documents/closing.py)."""
    codes = {line.rate for line in lines}
    invoice = closing.upd_status(codes, org) == closing.UPD_INVOICE
    if codes == {VAT_NONE}:
        out.checked("D-PRINT-01")
        if invoice:
            out.hit("D-PRINT-01", "shipment", pk)
    out.checked("D-PRINT-10")
    if invoice:
        out.hit("D-PRINT-10", "shipment", pk)
        out.checked("D-PRINT-02")
        if advance:
            out.hit("D-PRINT-02", "shipment", pk)


def products(world, out):
    """Карточки товаров: ставки и след импорта."""
    charging = any(org.charges_vat for org in world.organizations.values() if org.is_active)
    total = active = 0
    ids = set()
    for rows in chunks(Product.objects, ("vat_rate", "is_active"), world.chunk * 4):
        for pk, rate, is_active in rows:
            total += 1
            active += is_active
            if world.with_ids:
                ids.add(pk)
            out.rates["product", rate_label(rate), "карточек"] += 1
            out.checked("D-TAX-05")
            out.checked("D-TAX-06")
            out.checked("D-TAX-07")
            if rate not in RATES:
                out.hit("D-TAX-05", "product", pk)
            elif rate != VAT_NONE and not charging:
                out.hit("D-TAX-06", "product", pk)
    out.population["product"] = {"всего": total, "действующих": active}
    if world.with_ids:
        out.population_ids["product"] = ids

    batches = (Product.objects.order_by().annotate(minute=TruncMinute("created_at")).values("minute")
               .annotate(number=Count("pk")).filter(number__gte=IMPORT_BATCH))
    for minute in batches.values_list("minute", flat=True):
        same = Product.objects.filter(created_at__gte=minute, created_at__lt=minute + timedelta(minutes=1))
        for pk in same.filter(vat_rate=VAT_20).values_list("pk", flat=True):
            out.hit("D-TAX-07", "product", pk)


def lost_rates(world, out):
    """Документы «Без НДС» организаций, которые сейчас НДС не выставляют, а раньше — выставляли."""
    for kind in KINDS.values():
        now_free = [pk for pk, org in world.organizations.items() if not org.charges_vat]
        with_rate = kind.lines._base_manager.exclude(vat_rate=VAT_NONE)
        for organization_id in now_free:
            documents = kind.model._base_manager.filter(organization_id=organization_id)
            out.checked("D-TAX-10", documents.count())
            if not _was_payer(organization_id):
                continue
            plain = documents.filter(lines__isnull=False).exclude(
                pk__in=with_rate.filter(**{f"{kind.fk}__organization_id": organization_id}).values(kind.fk)).distinct()
            for rows in chunks(plain, (), world.chunk * 4):
                for (pk,) in rows:
                    out.hit("D-TAX-10", kind.key, pk)


def _was_payer(organization_id):
    """У организации есть документ со ставкой 20 % или 10 % — значит, НДС она выставляла."""
    return any(kind.lines._base_manager.filter(**{f"{kind.fk}__organization_id": organization_id})
               .exclude(vat_rate__in=(VAT_NONE, VAT_0, "")).exists() for kind in KINDS.values())
