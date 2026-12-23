import base64
import mimetypes
from decimal import Decimal

from django.contrib import messages
from django.core.mail import EmailMessage
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone

from apps.core import roles
from apps.core.constants import VAT_NONE, VAT_RATES, vat_amount
from apps.core.constants import line_total as line_total_amount
from apps.core.permissions import role_required
from apps.finance import debt as debts
from apps.inventory.serials import parse as parse_serials
from apps.sales.models import Invoice, Shipment

from . import closing
from .filenames import content_disposition, document_title, pdf_filename
from .forms import InvoiceEmailForm
from .money import amount_to_words
from .pdf import render_pdf
from .qr import invoice_qr_data_uri, missing_bank_details
from .torg12 import torg12_context


# Печать и отправка — тем же ролям, что открывают карточку документа: печатная форма
# раскрывает документ целиком. Совпадение с карточками держит apps/core/tests_list_print_roles.py.
INVOICE_ROLES = [roles.ROLE_ADMIN, roles.ROLE_MANAGER]                         # apps.sales.views.SALES_ROLES
SHIPMENT_ROLES = [roles.ROLE_ADMIN, roles.ROLE_MANAGER, roles.ROLE_STOREKEEPER]  # apps.sales.views.SHIP_ROLES
PAYMENT_ROLES = [roles.ROLE_ADMIN, roles.ROLE_ACCOUNTANT, roles.ROLE_MANAGER]   # apps.finance.views.MONEY_ROLES


def _image_data_uri(field):
    """Картинка ImageField → data:URI (встраивается в HTML, работает в обоих PDF-движках)."""
    if not field:
        return ""
    try:
        with field.open("rb") as fh:
            data = fh.read()
    except (FileNotFoundError, ValueError):
        return ""
    mime = mimetypes.guess_type(field.name)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _card_order(lines):
    """Строки документа для печати — в порядке его карточки. Карточка показывает строки inline-формсетом
    без своего порядка, а Django упорядочивает такой формсет по pk. Без явного порядка PostgreSQL отдаёт
    строки в порядке хранения, и после изменений строк печать расходилась с карточкой."""
    return lines.select_related("product", "product__unit").order_by("pk")


def _lines_payload(lines, only_products=False, only_services=False):
    """Готовит строки таблицы: сумма, НДС по строке, флаг наличия НДС.

    only_products=True — только товары (ТОРГ-12).
    only_services=True — только услуги (Акт).
    """
    rows = []
    total = Decimal("0")
    vat_total = Decimal("0")
    has_vat = False
    n = 0
    for line in lines:
        if only_products and line.product.is_service:
            continue
        if only_services and not line.product.is_service:
            continue
        n += 1
        line_total = line.total
        line_vat = vat_amount(line_total, line.vat_rate)
        # сумма без скидки — так же округлена до копеек, как сумма строки (line_total):
        # «цена × количество − скидка = сумма» сходится в печати до копейки
        line_gross = line_total_amount(line.quantity, line.price)
        if line.vat_rate != VAT_NONE and VAT_RATES.get(line.vat_rate):
            has_vat = True
        total += line_total
        vat_total += line_vat
        rows.append({
            "n": n,
            "line_id": line.pk,
            "product": line.product,
            "quantity": line.quantity,
            "unit": line.product.unit,
            "price": line.price,
            "vat_code": line.vat_rate,
            "vat_rate": line.get_vat_rate_display(),
            "vat_amount": line_vat,
            "total": line_total,
            "total_without_vat": line_total - line_vat,
            "discount": line.discount,                      # в процентах, как хранится в строке
            "discount_amount": line_gross - line_total,     # в рублях
            # серийные номера — печатаются под названием товара (ТОРГ-12, УПД)
            "serials": parse_serials(getattr(line, "serial_numbers", "")) if line.product.track_serials else [],
        })
    return rows, total, vat_total, has_vat


def _discounts(rows, total):
    """Скидка для печати: процент строки и итоги. Колонка скидки нужна, только если скидка изменила сумму."""
    for row in rows:
        # процент скидки без лишних нулей: 7,5 %, 33,333 %, 10 %
        row["discount_percent"] = format(row["discount"].normalize(), "f").replace(".", ",")
    discount = sum((row["discount_amount"] for row in rows), Decimal("0"))
    return {"has_discount": any(row["discount_amount"] for row in rows), "discount_total": discount,
            "gross_total": total + discount}


def _base_context(document, organization, counterparty):
    return {
        "org": organization,
        "counterparty": counterparty,
        "org_signature": _image_data_uri(organization.signature),
        "org_stamp": _image_data_uri(organization.stamp),
        "org_logo": _image_data_uri(organization.logo),
    }


def _respond(request, template, context, title):
    """fmt=html → предпросмотр в браузере; иначе PDF-файл.

    title — название документа («ТОРГ-12 № 00009 от 03.12.2026», filenames.document_title):
    заголовок HTML-страницы и имя PDF-файла. download=1 — скачать, иначе открыть в браузере."""
    html = render_to_string(template, {**context, "print_title": title}, request=request)
    if request.GET.get("fmt") == "html":
        return HttpResponse(html)
    pdf, engine = render_pdf(html, base_url=request.build_absolute_uri("/"))
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = content_disposition(pdf_filename(title),
                                                          attachment=bool(request.GET.get("download")))
    return response


# ---------- Счёт на оплату (из счёта покупателю) ----------

def _invoice_payment_context(invoice, with_qr=False):
    """Контекст для печатной формы счёта на оплату. with_qr — форма с QR-кодом и сведениями об оплате:
    QR — на фактический остаток на момент печати, у оплаченного счёта его нет (РЕШ-03, apps/finance/debt.py).
    Форма без QR показывает первоначальный счёт и от оплаты не зависит."""
    rows, total, vat_total, has_vat = _lines_payload(_card_order(invoice.lines))
    context = _base_context(invoice, invoice.organization, invoice.customer)
    context.update({
        "doc": invoice,
        "rows": rows,
        "total": total,
        "vat_total": vat_total,
        "has_vat": has_vat,
        "total_words": amount_to_words(total),
        "count": len(rows),
        **_discounts(rows, total),
    })
    if with_qr:
        debt = debts.invoice_debt([invoice], {invoice.pk: total})[invoice.pk]
        context.update({"debt": debt, "debt_date": timezone.localdate()})
        if debt.left > 0:
            # QR по ГОСТ Р 56042-2014: банк подставит реквизиты при сканировании.
            context["payment_qr"] = invoice_qr_data_uri(invoice.organization, invoice, debt.left)
    return context, total


QR_NOTES = {
    debts.UNKNOWN: "требуется сверка расчётов",
    debts.FREE: "сумма счёта — ноль",
    debts.PAID: "счёт оплачен полностью",
    debts.OVERPAID: "счёт переплачен",
    debts.CLOSED: "задолженности по счёту нет",
}


def qr_state(invoice, debt=None):
    """Что будет в счёте с QR-кодом — для сотрудника: {"left": сумма QR или None, "note": почему QR-кода нет,
    "warn": нужно ли внимание, "hints": что проверить}. Правила — те же, что у самой печатной формы. debt — если
    расчёт по счёту уже есть."""
    debt = debt or invoice.debt
    state = {"left": None, "note": "", "warn": False, "hints": [], "partial": debt.owed and debt.left < debt.total}
    if not debt.owed:
        state.update(note=QR_NOTES[debt.state], warn=debt.unknown, hints=debt.hints)
    elif missing := missing_bank_details(invoice.organization):
        state.update(warn=True, note="в карточке организации не заполнены: " + ", ".join(missing))
    else:
        state["left"] = debt.left
    return state


def _invoice_title(invoice, with_qr=False):
    kind = "Счёт на оплату с QR-кодом" if with_qr else "Счёт на оплату"
    return document_title(kind, invoice.number, invoice.date)


def _invoice_pdf(request, invoice, with_qr=False):
    """Готовый (pdf_bytes, filename) счёта — для вложения в письмо."""
    context, _ = _invoice_payment_context(invoice, with_qr)
    title = _invoice_title(invoice, bool(context.get("payment_qr")))     # нет QR-кода — нет его и в имени файла
    html = render_to_string("documents/print/invoice_payment.html", {**context, "print_title": title},
                            request=request)
    pdf, _engine = render_pdf(html, base_url=request.build_absolute_uri("/"))
    return pdf, pdf_filename(title)


@role_required(*INVOICE_ROLES)
def invoice_payment(request, pk, with_qr=False):
    invoice = get_object_or_404(Invoice.objects.select_related("organization", "customer"), pk=pk)
    context, _ = _invoice_payment_context(invoice, with_qr)
    return _respond(request, "documents/print/invoice_payment.html", context,
                    _invoice_title(invoice, bool(context.get("payment_qr"))))


# ---------- Отправка счёта на email ----------

def _email_defaults(invoice, with_qr):
    """Тема и текст письма по умолчанию (редактируются в окне отправки). with_qr — QR-код действительно будет."""
    org = invoice.organization
    date = invoice.date.strftime("%d.%m.%Y")
    subject = f"Счёт на оплату № {invoice.number} от {date}"
    kind = "с QR-кодом для оплаты " if with_qr else ""
    message = (
        "Здравствуйте!\n\n"
        f"Направляем счёт на оплату № {invoice.number} от {date}. "
        f"Документ {kind}во вложении.\n\n"
        "С уважением,\n"
        f"{org.full_name or org.name}"
    )
    return {"to_email": invoice.customer.email, "subject": subject, "message": message}


@role_required(*INVOICE_ROLES)
def invoice_send_email(request, pk, with_qr=False):
    invoice = get_object_or_404(Invoice.objects.select_related("organization", "customer"), pk=pk)

    if request.method == "POST":
        form = InvoiceEmailForm(request.POST)
        if form.is_valid():
            pdf, filename = _invoice_pdf(request, invoice, with_qr)
            email = EmailMessage(
                subject=form.cleaned_data["subject"],
                body=form.cleaned_data["message"],
                to=form.cleaned_data["to_email"],
            )
            email.attach(filename, pdf, "application/pdf")
            try:
                email.send()
            except Exception as exc:  # noqa: BLE001 — любая ошибка SMTP → сообщение пользователю
                messages.error(request, f"Не удалось отправить письмо: {exc}")
            else:
                recipients = ", ".join(form.cleaned_data["to_email"])
                messages.success(request, f"Письмо со счётом отправлено: {recipients}")
            return redirect("invoice_edit", pk=pk)
        # Форма невалидна — вернуть окно с ошибками.
        return render(request, "documents/_email_modal.html",
                      {"form": form, "invoice": invoice, "with_qr": with_qr,
                       "qr": qr_state(invoice) if with_qr else None})

    state = qr_state(invoice) if with_qr else None
    form = InvoiceEmailForm(initial=_email_defaults(invoice, bool(state and state["left"])))
    return render(request, "documents/_email_modal.html",
                  {"form": form, "invoice": invoice, "with_qr": with_qr, "qr": state})


# ---------- Формы из отгрузки: ТОРГ-12, Акт, УПД ----------

def _shipment_context(request, shipment, only_products=False, only_services=False):
    rows, total, vat_total, has_vat = _lines_payload(_card_order(shipment.lines), only_products=only_products,
                                                     only_services=only_services)
    context = _base_context(shipment, shipment.organization, shipment.customer)
    context.update({
        "doc": shipment,
        "rows": rows,
        "total": total,
        "total_without_vat": total - vat_total,
        "vat_total": vat_total,
        "has_vat": has_vat,
        "total_words": amount_to_words(total),
        "vat_words": amount_to_words(vat_total),
        "count": len(rows),
        **_discounts(rows, total),
    })
    return context


@role_required(*PAYMENT_ROLES)
def payment_cash_order(request, pk):
    """Приходный кассовый ордер (форма КО-1) по наличному платежу."""
    from apps.finance.models import Payment

    payment = get_object_or_404(
        Payment.objects.select_related("organization", "counterparty", "account", "invoice"), pk=pk,
    )
    context = _base_context(payment, payment.organization, payment.counterparty)
    context.update({"doc": payment, "amount_words": amount_to_words(payment.amount)})
    return _respond(request, "documents/print/cash_order.html", context,
                    document_title("Приходный кассовый ордер", payment.number, payment.date))


@role_required(*SHIPMENT_ROLES)
def shipment_torg12(request, pk):
    shipment = get_object_or_404(Shipment.objects.select_related("organization", "customer", "invoice"), pk=pk)
    context = _shipment_context(request, shipment, only_products=True)
    context.update(torg12_context(shipment, context["rows"], signature=context["org_signature"]))
    return _respond(request, "documents/print/torg12.html", context,
                    document_title("ТОРГ-12", shipment.number, shipment.date))


@role_required(*SHIPMENT_ROLES)
def shipment_act(request, pk):
    shipment = get_object_or_404(Shipment.objects.select_related("organization", "customer"), pk=pk)
    context = _shipment_context(request, shipment, only_services=True)
    context.update(closing.signers_context(shipment))
    return _respond(request, "documents/print/act.html", context, document_title("Акт", shipment.number, shipment.date))


@role_required(*SHIPMENT_ROLES)
def shipment_upd(request, pk):
    shipment = get_object_or_404(Shipment.objects.select_related("organization", "customer"), pk=pk)
    context = _shipment_context(request, shipment)
    context.update(closing.upd_context(shipment, context["rows"]))
    return _respond(request, "documents/print/upd.html", context, document_title("УПД", shipment.number, shipment.date))


@role_required(*SHIPMENT_ROLES)
def shipment_sales_receipt(request, pk):
    """Товарный чек A4 по отгрузке — печатная форма, не кассовый чек.

    Все строки отгрузки (товары и услуги) с их ценами, скидками и ставками НДС, как они записаны
    в отгрузке: итог совпадает с отгрузкой. Только чтение — документов, платежей и движений
    не создаёт. Об оплате ничего не печатает: отгрузка её не подтверждает."""
    shipment = get_object_or_404(Shipment.objects.select_related("organization", "customer"), pk=pk)
    context = _shipment_context(request, shipment)
    return _respond(request, "documents/print/sales_receipt.html", context,
                    document_title("Товарный чек", shipment.number, shipment.date))
