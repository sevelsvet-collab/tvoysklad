"""Сбор всех документов, связанных с контрагентом, для его карточки."""
from datetime import date

from django.urls import reverse


def _doc_status(doc):
    return "Проведён" if getattr(doc, "is_posted", False) else "Черновик"


def counterparty_documents(cp):
    """Единый список документов контрагента (счета, отгрузки, приёмки,
    возвраты, платежи, корректировки взаиморасчётов), отсортированный по
    дате — новые сверху. Сумма корректировки — со знаком: «+» — контрагент
    должен нам, «−» — мы должны."""
    docs = []

    def add(items, type_label, icon, url_name, status_fn=_doc_status, amount_attr="total"):
        for d in items:
            docs.append({
                "type_label": type_label,
                "icon": icon,
                "number": d.number,
                # номера документов разных организаций могут совпадать (apps/core/numbering.py)
                "organization": d.organization.name,
                "date": d.date,
                "amount": getattr(d, amount_attr),
                "status": status_fn(d),
                "is_posted": getattr(d, "is_posted", False),
                "url": reverse(url_name, args=[d.pk]),
            })

    add(cp.invoices.select_related("organization").prefetch_related("lines"), "Счёт покупателю", "bi-file-earmark-text",
        "invoice_edit", status_fn=lambda d: "Выставлен" if d.is_posted else "Черновик")
    add(cp.shipments.select_related("organization").prefetch_related("lines"), "Отгрузка", "bi-truck",
        "shipment_edit")
    add(cp.customer_returns.select_related("organization").prefetch_related("lines"), "Возврат покупателя",
        "bi-arrow-return-left", "customer_return_edit")
    add(cp.receipts.select_related("organization").prefetch_related("lines"), "Приёмка", "bi-box-arrow-in-down",
        "receipt_edit")
    add(cp.supplier_returns.select_related("organization").prefetch_related("lines"), "Возврат поставщику",
        "bi-arrow-return-right", "supplier_return_edit")

    for c in cp.contracts.select_related("template", "organization"):
        docs.append({
            "type_label": c.template.name if c.template else (c.name or "Договор"),
            "icon": "bi-file-earmark-ruled",
            "number": c.number,
            "organization": c.organization.name if c.organization else "",
            "date": c.date,
            "amount": c.amount or 0,
            "status": "Истёк" if c.is_expired else "Действует",
            "is_posted": not c.is_expired,
            "url": reverse("contract_edit", args=[c.pk]),
        })

    for p in cp.payments.select_related("account", "organization"):
        docs.append({
            "type_label": "Входящий платёж" if p.kind == "incoming" else "Исходящий платёж",
            "icon": "bi-cash-coin",
            "number": p.number,
            "organization": p.organization.name,
            "date": p.date,
            "amount": p.amount,
            "status": "Проведён" if p.is_posted else "Черновик",
            "is_posted": p.is_posted,
            "url": reverse("payment_edit", args=[p.pk]),
        })

    for c in cp.settlement_corrections.select_related("organization"):
        docs.append({
            "type_label": "Корректировка взаиморасчётов",
            "icon": "bi-arrow-left-right",
            "number": c.number,
            "organization": c.organization.name,
            "date": c.date,
            "amount": c.signed_amount,
            "status": "Проведена" if c.is_posted else "Черновик",
            "is_posted": c.is_posted,
            "url": reverse("settlement_correction_edit", args=[c.pk]),
        })

    docs.sort(key=lambda x: (x["date"] or date.min, x["number"]), reverse=True)
    return docs
