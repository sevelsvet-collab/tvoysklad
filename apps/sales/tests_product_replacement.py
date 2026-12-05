"""Цена строки счёта и отгрузки при сохранении: сервер берёт цену из формы, справочник не подмешивает.

Замену товара в строке делает страница (static/js/doc-lines.js, браузерные тесты —
tests_browser_product_replacement). Здесь — сторона сервера: пустая цена после замены
на товар без цены отклоняется, явный 0 сохраняется, сохранение без замены не меняет
историческую цену строки на цену из карточки товара. Форма отправляется так, как её
отправил бы браузер: поля берутся из разметки страницы (PageForm).
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import Product, Unit
from apps.core import roles
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty

from .models import Invoice, InvoiceLine, Shipment, ShipmentLine
from .tests_invoice_copy import PageForm, html

User = get_user_model()
KINDS = {"invoice": (Invoice, InvoiceLine), "shipment": (Shipment, ShipmentLine)}


class LinePriceOnSaveTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Организация", is_default=True)
        self.wh = Warehouse.objects.create(name="Склад", is_default=True)
        unit = Unit.objects.create(name="шт", okei_code="796")
        self.party = Counterparty.objects.create(name="Покупатель", partner_type=Counterparty.TYPE_CUSTOMER)
        self.old = Product.objects.create(name="Прежний", unit=unit, sale_price=100)
        self.unpriced = Product.objects.create(name="Без цены продажи", unit=unit, sale_price=0, purchase_price=70)
        group, _ = Group.objects.get_or_create(name=roles.ROLE_MANAGER)
        user = User.objects.create_user("m", password="pass12345")
        user.groups.add(group)
        self.client.force_login(user)

    def make(self, kind):
        model, line_model = KINDS[kind]
        doc = model.objects.create(organization=self.org, warehouse=self.wh, customer=self.party)
        line_model.objects.create(**{kind: doc}, product=self.old, quantity=Decimal("3"), price=Decimal("95.50"))
        return doc

    def form(self, kind, doc):
        url = reverse(f"{kind}_edit", args=[doc.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        return url, PageForm(html(page)).values

    def lines(self, doc):
        return [(line.product_id, line.quantity, line.price) for line in doc.lines.order_by("pk")]

    def test_empty_price_after_replacement_is_refused(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind)
                url, values = self.form(kind, doc)
                values.update({"lines-0-product": str(self.unpriced.pk), "lines-0-price": ""})
                response = self.client.post(url, {**values, "action": "save"})
                self.assertEqual(response.status_code, 200)
                self.assertIn("Цена: Обязательное поле", html(response))
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("3"), Decimal("95.50"))])

    def test_explicit_zero_price_is_saved(self):
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind)
                url, values = self.form(kind, doc)
                values.update({"lines-0-product": str(self.unpriced.pk), "lines-0-price": "0"})
                response = self.client.post(url, {**values, "action": "save"})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.lines(doc), [(self.unpriced.pk, Decimal("3"), Decimal("0"))])

    def test_saving_without_replacement_keeps_historical_price(self):
        """Цена в карточке изменилась: страница показывает цену документа, сохранение её не трогает."""
        for kind in KINDS:
            with self.subTest(kind):
                doc = self.make(kind)
                Product.objects.filter(pk=self.old.pk).update(sale_price=Decimal("130"))
                url, values = self.form(kind, doc)
                self.assertEqual(values["lines-0-price"], "95.50")
                values.update({"comment": "Только комментарий", "lines-0-quantity": "4"})
                response = self.client.post(url, {**values, "action": "save"})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.lines(doc), [(self.old.pk, Decimal("4"), Decimal("95.50"))])
                Product.objects.filter(pk=self.old.pk).update(sale_price=Decimal("100"))

    def test_replacement_rule_is_switched_on_only_in_invoice_and_shipment(self):
        """Возврат покупателя и закупочные документы ведут себя по-прежнему."""
        marker = 'data-replace-price="product"'
        for name, expected in (("invoice_create", True), ("shipment_create", True),
                               ("customer_return_create", False), ("receipt_create", False),
                               ("supplier_return_create", False)):
            with self.subTest(name):
                page = self.client.get(reverse(name))
                self.assertEqual(page.status_code, 200)
                self.assertEqual(marker in html(page), expected)
