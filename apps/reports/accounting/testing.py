"""Вымышленные данные для проверок диагностики.

Документы записываются мимо проверок программы (raw): диагностика ищет как раз то, что программа
сейчас создать не даст, но в старых данных быть могло. Остатки и движения при этом не ведутся —
диагностика их не читает.

SECRETS — приметные значения всех полей, которых в отчёте быть не может.
"""
from datetime import date, time, timedelta
from decimal import Decimal

from django.db.models import QuerySet
from django.utils import timezone

from apps.catalog.models import Product, Unit
from apps.core.constants import DOC_DRAFT, DOC_POSTED
from apps.core.models import Organization, User, Warehouse
from apps.finance.models import Account, LegacyRefund, Payment, RefundAllocation
from apps.orders.models import Order, OrderInvoice
from apps.partners.models import (BankAccount, Contract, ContractAnswer, ContractQuestion, ContractTemplate,
                                  Counterparty)
from apps.sales.models import Invoice

from .world import KINDS, total_of

DAY = date(2025, 6, 10)
SECRETS = ("Вымышленный", "Придуманов", "Несуществующая", "79990000000", "example.test", "7700000019", "770000000027",
           "40702810000000000019", "044525019", "30101810000000000019", "СЕКРЕТ", "4242.42")


def raw(model, **fields):
    """Запись как есть: без save(), проверок, номеров и пересчётов."""
    obj = model(**fields)
    QuerySet(model).bulk_create([obj])
    return obj


def change(obj, **fields):
    """Изменение мимо проверок."""
    QuerySet(type(obj)).filter(pk=obj.pk).update(**fields)
    obj.refresh_from_db()
    return obj


class Data:
    """Небольшой склад: организация на УСН без НДС, товар, услуга, покупатель и поставщик."""

    def __init__(self):
        self.number = 0
        self.org = self.organization()
        self.warehouse = raw(Warehouse, name="Вымышленный склад", address="Несуществующая улица, 1")
        self.unit = raw(Unit, name="шт")
        self.goods = self.product()
        self.service = self.product(item_type=Product.TYPE_SERVICE)
        self.customer = self.party()
        self.supplier = self.party(partner_type=Counterparty.TYPE_SUPPLIER)
        self.accounts = {}

    def _next(self):
        self.number += 1
        return f"СЕКРЕТ-{self.number}"

    # ---------- карточки

    def organization(self, **fields):
        values = dict(name="Вымышленный Север", full_name="ООО «Вымышленный Север»", inn="7700000019",
                      kpp="770001001", ogrn="1237700000019", legal_address="Несуществующая улица, 1",
                      phone="79990000000", email="north@example.test", bank_name="Вымышленный банк",
                      bank_account="40702810000000000019", bik="044525019", corr_account="30101810000000000019",
                      director_name="Придуманов Иван Иванович", vat_payer=False, default_vat_rate="none")
        return raw(Organization, **values | fields)

    def product(self, **fields):
        values = dict(name=f"Вымышленный товар {self._next()}", unit=self.unit, vat_rate="none")
        return raw(Product, **values | fields)

    def party(self, accounts=1, main=0, **fields):
        """Контрагент; accounts — сколько банковских счетов, main — сколько из них основных."""
        values = dict(name=f"Вымышленный покупатель {self._next()}", inn="7700000019", kpp="770001001",
                      ogrn="1237700000019", legal_address="Несуществующая улица, 2", phone="79990000000", email="buyer@example.test",
                      director_name="Придуманов Пётр Петрович", partner_type=Counterparty.TYPE_CUSTOMER)
        party = raw(Counterparty, **values | fields)
        for index in range(accounts):
            raw(BankAccount, counterparty=party, bank_name="Вымышленный банк", bik="044525019",
                account=f"4070281000000000{index:04d}", corr_account="30101810000000000019", is_default=index < main)
        return party

    def user(self):
        user = User.objects.filter(username="diagnostics").first()
        return user or raw(User, username="diagnostics", first_name="Придуманов", email="staff@example.test")

    # ---------- документы

    def document(self, key, *lines, posted=True, org=None, party=None, day=DAY, **fields):
        """Документ со строками. Строка: (товар, количество, цена[, скидка[, ставка]]) или {поля}."""
        kind = KINDS[key]
        partner = "customer" if key in ("invoice", "shipment", "customer_return") else "supplier"
        default = self.customer if partner == "customer" else self.supplier
        status = (kind.posted if posted else DOC_DRAFT)
        document = raw(kind.model, number=self._next(), date=day, time=time(12), organization=org or self.org,
                       warehouse=self.warehouse, comment="СЕКРЕТ комментарий", status=status,
                       **{partner: party or default}, **fields)
        document.rows = [self.line(key, document, line) for line in lines]
        return document

    def line(self, key, document, line):
        if not isinstance(line, dict):
            product, quantity, price, *rest = line
            discount, rate = (*rest, *("0", "none")[len(rest):])
            line = dict(product=product, quantity=quantity, price=price, discount=discount, vat_rate=rate)
        for name in ("quantity", "price", "discount"):
            line[name] = Decimal(str(line.get(name, 0)))
        kind = KINDS[key]
        return raw(kind.lines, **{kind.fk: document}, **line)

    def invoice(self, *lines, **fields):
        return self.document("invoice", *(lines or [(self.goods, 2, 100)]), **fields)

    def shipment(self, *lines, **fields):
        return self.document("shipment", *(lines or [(self.goods, 2, 100)]), **fields)

    def give_back(self, shipment, *lines, day=DAY + timedelta(days=5), **fields):
        return self.document("customer_return", *lines, day=day, **{"shipment": shipment, "org": shipment.organization,
                                                                    "party": shipment.customer} | fields)

    def give_back_loose(self, party, *lines, **fields):
        """Возврат, в котором отгрузка не указана."""
        return self.document("customer_return", *lines, day=DAY + timedelta(days=5), party=party, **fields)

    # ---------- деньги

    def account(self, org=None):
        org = org or self.org
        if org.pk not in self.accounts:
            self.accounts[org.pk] = raw(Account, organization=org, name="Вымышленный счёт", bank_account="СЕКРЕТ")
        return self.accounts[org.pk]

    def payment(self, amount, invoice=None, *, posted=True, org=None, party=None, **fields):
        """Платёж. Проведённое поступление по счёту прибавляется к «Оплачено», как в программе."""
        org = org or (invoice.organization if invoice else self.org)
        values = dict(kind=Payment.KIND_IN, settlement_purpose=Payment.PURPOSE_CUSTOMER_PAYMENT, purpose="СЕКРЕТ")
        payment = raw(Payment, **dict(
            number=self._next(), date=DAY, time=time(13), organization=org, account=self.account(org),
            counterparty=party or (invoice.customer if invoice else self.customer), invoice=invoice,
            amount=Decimal(str(amount)), status=DOC_POSTED if posted else DOC_DRAFT) | values | fields)
        if invoice and posted and payment.kind == Payment.KIND_IN:
            change(invoice, paid_amount=Invoice.objects.get(pk=invoice.pk).paid_amount + payment.amount)
        return payment

    def refund(self, amount, *sources, old=False, **fields):
        """Возврат денег покупателю. sources: (оплата, сумма); old — отметка «старый возврат»."""
        payment = self.payment(amount, **dict(kind=Payment.KIND_OUT, date=DAY + timedelta(days=6),
                                              settlement_purpose=Payment.PURPOSE_CUSTOMER_REFUND) | fields)
        for source, part in sources:
            raw(RefundAllocation, refund=payment, source=source, amount=Decimal(str(part)),
                source_invoice_id=source.invoice_id)
        if old:
            raw(LegacyRefund, payment=payment, organization_ref=payment.organization_id,
                counterparty_ref=payment.counterparty_id, account_ref=payment.account_id, amount=payment.amount,
                date=payment.date)
        return payment

    # ---------- заказ и договор

    def order(self, invoice, org=None, party=None):
        user = self.user()
        order = raw(Order, number=self._next(), date=DAY, author=user, responsible=user,
                    organization=org or invoice.organization, customer=party or invoice.customer)
        raw(OrderInvoice, order=order, invoice=invoice, added_by=user)
        return order

    def template(self, *texts, kind=ContractTemplate.KIND_SUPPLY, **fields):
        template = raw(ContractTemplate, name="Вымышленный шаблон", kind=kind, **fields)
        template.asked = [raw(ContractQuestion, template=template, title="Вопрос", order=index)
                          for index in range(len(texts))]
        template.texts = texts
        return template

    def contract(self, template=None, party=None, org="own", **fields):
        party = party or self.customer
        contract = raw(Contract, counterparty=party, organization=self.org if org == "own" else org,
                       template=template, number=self._next(), date=DAY, comment="СЕКРЕТ", **fields)
        if template is not None:
            for question, text in zip(template.asked, template.texts):
                raw(ContractAnswer, contract=contract, question=question, body_snapshot=text)
        QuerySet(Contract).filter(pk=contract.pk).update(created_at=party.updated_at)
        return contract


def total(document):
    """Сумма документа по записанным строкам."""
    kind = next(kind for kind in KINDS.values() if kind.model is type(document))
    from .world import lines_of

    return total_of(lines_of(kind, [document.pk]).get(document.pk, []))


def now_minus(minutes):
    return timezone.now() - timedelta(minutes=minutes)
