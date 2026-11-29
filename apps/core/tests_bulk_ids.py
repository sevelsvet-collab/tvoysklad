"""Действия с отмеченными строками: разбор идентификаторов запроса (apps/core/bulk.py).

Некорректный идентификатор — отказ всему запросу до любых изменений: корректная
часть не удаляется и не архивируется, плохое значение не пропускается молча.
Было: «²» — ошибка 500, нечисловые и отрицательные значения пропускались, а
остальное удалялось.
"""
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse

from apps.core import bulk
from apps.core.tests_security import ACCOUNTANT, ADMIN, MANAGER, STOREKEEPER, SecurityBase
from apps.partners.models import Contract, Counterparty
from apps.purchases.models import Receipt
from apps.sales.models import Invoice, InvoiceLine, Shipment
from apps.tasks.models import Task

MAX_ID = 2 ** 63 - 1        # BigAutoField
BAD = ["²", "١", "abc", "-1", "+1", "0", "00", "", " ", "1.5", "1,5", "1e3", "1 ", " 1", "1_0", "0x1", "1\x00", "\x00",
       "None", "[1]", "1;2", "1 000", "1\xa0000", str(MAX_ID + 1), "-" + str(MAX_ID), "9" * 40, "9" * 5000]


def texts(response):
    return " | ".join(str(m) for m in get_messages(response.wsgi_request))


class BulkIdsTests(SecurityBase):
    def setUp(self):
        self.client = self.as_role(ADMIN)

    def actions(self):
        """(название, адрес, объект, страница списка)."""
        return [
            ("invoice", reverse("invoice_bulk_delete"), self.make_invoice(), "invoice_list"),
            ("shipment", reverse("shipment_bulk_delete"), self.shipment, "shipment_list"),
            ("customer_return", reverse("customer_return_bulk_delete"), self.customer_return, "customer_return_list"),
            ("receipt", reverse("receipt_bulk_delete"), self.receipt, "receipt_list"),
            ("supplier_return", reverse("supplier_return_bulk_delete"), self.supplier_return, "supplier_return_list"),
            ("transfer", reverse("transfer_bulk_delete"), self.transfer, "transfer_list"),
            ("adjustment", reverse("adjustment_bulk_delete"), self.adjustment, "adjustment_list_income"),
            ("payment", reverse("payment_bulk_delete"), self.payment, "payment_list"),
            ("contract", reverse("contract_bulk_delete"), self.contract, "contract_list"),
            ("counterparty archive", reverse("counterparty_bulk", args=["archive"]), self.customer, "counterparty_list"),
            ("counterparty restore", reverse("counterparty_bulk", args=["restore"]), self.customer, "counterparty_list"),
            ("product archive", reverse("product_bulk", args=["archive"]), self.product, "product_list"),
            ("product restore", reverse("product_bulk", args=["restore"]), self.product, "product_list"),
            ("product delete", reverse("product_bulk", args=["delete"]), self.serial_product, "product_list"),
        ]

    def make_invoice(self):
        invoice = Invoice.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        invoice.lines.create(product=self.product, quantity=1, price=10)
        return invoice

    # ----- некорректные идентификаторы

    def test_bad_id_alone_is_refused(self):
        for name, url, _, _ in self.actions():
            before = self.snapshot()
            for bad in BAD:
                with self.subTest(action=name, id=bad[:12]):
                    response = self.client.post(url, {"ids": [bad]})
                    self.assertEqual(response.status_code, 302)
                    self.assertIn("некорректный идентификатор", texts(response))
                    self.assertEqual(self.snapshot(), before)

    def test_mixed_request_changes_nothing(self):
        """Корректная часть смешанного запроса не удаляется и не архивируется."""
        for name, url, obj, _ in self.actions():
            before = self.snapshot()
            for bad in BAD:
                for ids in ([obj.pk, bad], [bad, obj.pk], [obj.pk, bad, obj.pk]):
                    response = self.client.post(url, {"ids": ids})
                    self.assertEqual(response.status_code, 302, (name, bad[:12]))
                    self.assertIn("некорректный идентификатор", texts(response), (name, bad[:12]))
                    self.assertNotIn("Удален", texts(response), (name, bad[:12]))
                    self.assertEqual(self.snapshot(), before, (name, bad[:12]))

    def test_refusal_returns_to_the_same_list(self):
        for name, url, obj, page in self.actions():
            referer = "http://testserver" + reverse(page) + "?q=x&page=2"
            response = self.client.post(url, {"ids": [obj.pk, "²"]}, headers={"referer": referer})
            self.assertEqual(response["Location"], referer, name)
            response = self.client.post(url, {"ids": ["²"]}, headers={"referer": "https://evil.example/"})
            self.assertTrue(response["Location"].startswith("/"), name)

    def test_refused_action_does_not_unpost_documents(self):
        """Проведённый документ при отказе не снимается с проведения и остаток не меняется."""
        receipt = Receipt.objects.create(organization=self.org, warehouse=self.wh, supplier=self.supplier)
        receipt.lines.create(product=self.product, quantity=5, price=10)
        receipt.post()
        before = self.snapshot()
        self.client.post(reverse("receipt_bulk_delete"), {"ids": [receipt.pk, "²"]})
        self.assertEqual(self.snapshot(), before)

    def test_copy_selected_refuses_the_same_values(self):
        before = self.snapshot()
        for bad in BAD:
            response = self.client.post(reverse("invoice_copy_selected"), {"ids": [bad]})
            self.assertEqual(response.status_code, 302, bad[:12])
            self.assertEqual(response["Location"], reverse("invoice_list"), bad[:12])
        self.assertEqual(self.snapshot(), before)

    # ----- корректные запросы — по прежним правилам

    def test_nothing_selected(self):
        actions = self.actions()
        before = self.snapshot()
        for name, url, _, _ in actions:
            response = self.client.post(url)
            self.assertIn("выбрано", texts(response).lower(), name)
        self.assertEqual(self.snapshot(), before)

    def test_repeated_id_is_one_object(self):
        invoices = [self.make_invoice() for _ in range(3)]
        self.client.post(reverse("invoice_bulk_delete"), {"ids": [invoices[0].pk] * 3})
        self.assertEqual(set(Invoice.objects.filter(pk__in=[i.pk for i in invoices])), set(invoices[1:]))
        shipments = [Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
                     for _ in range(2)]
        response = self.client.post(reverse("shipment_bulk_delete"),
                                    {"ids": [shipments[0].pk, shipments[0].pk, f"0{shipments[0].pk}"]})
        self.assertIn("Удалено отгрузок: 1", texts(response))
        self.assertTrue(Shipment.objects.filter(pk=shipments[1].pk).exists())

    def test_missing_objects_are_ignored_as_before(self):
        """Корректный id, которого нет (удалён другим пользователем): остальное выполняется."""
        for missing in (10 ** 9, MAX_ID):
            for name, url, obj, _ in self.actions():
                before = self.snapshot()
                response = self.client.post(url, {"ids": [missing]})
                self.assertEqual(response.status_code, 302, name)
                self.assertEqual(self.snapshot(), before, name)
        receipt = self.receipt
        response = self.client.post(reverse("receipt_bulk_delete"), {"ids": [10 ** 9, receipt.pk]})
        self.assertIn("Удалено приёмок: 1", texts(response))
        self.assertFalse(Receipt.objects.filter(pk=receipt.pk).exists())

    def test_protected_documents_keep_partial_rule(self):
        """Правила защищённых связей прежние: складские списки удаляют остальное и называют
        причину, список счетов — всё или ничего."""
        manager = self.users[MANAGER]
        kept = self.shipment
        Task.objects.create(title="Позвонить", creator=manager, assignee=manager, link_type="shipment", shipment=kept)
        free = Shipment.objects.create(organization=self.org, warehouse=self.wh, customer=self.customer)
        response = self.client.post(reverse("shipment_bulk_delete"), {"ids": [kept.pk, free.pk]})
        self.assertIn("Удалено отгрузок: 1", texts(response))
        self.assertIn("Не удалён", texts(response))
        self.assertEqual((Shipment.objects.filter(pk=kept.pk).exists(), Shipment.objects.filter(pk=free.pk).exists()),
                         (True, False))
        guarded, other = self.make_invoice(), self.make_invoice()
        Task.objects.create(title="Позвонить", creator=manager, assignee=manager, link_type="invoice", invoice=guarded)
        self.client.post(reverse("invoice_bulk_delete"), {"ids": [guarded.pk, other.pk]})
        self.assertEqual(Invoice.objects.filter(pk__in=[guarded.pk, other.pk]).count(), 2)
        response = self.client.post(reverse("product_bulk", args=["delete"]), {"ids": [self.product.pk]})
        self.assertIn("не удалены", texts(response))

    def test_ordinary_deletion_works(self):
        invoice = self.make_invoice()
        self.client.post(reverse("invoice_bulk_delete"), {"ids": [invoice.pk]})
        self.assertFalse(Invoice.objects.filter(pk=invoice.pk).exists()
                         or InvoiceLine.objects.filter(invoice_id=invoice.pk).exists())
        contract = Contract.objects.create(counterparty=self.customer, organization=self.org)
        self.client.post(reverse("contract_bulk_delete"), {"ids": [contract.pk]})
        self.assertFalse(Contract.objects.filter(pk=contract.pk).exists())
        self.client.post(reverse("counterparty_bulk", args=["archive"]), {"ids": [self.supplier.pk]})
        self.assertFalse(Counterparty.objects.get(pk=self.supplier.pk).is_active)

    # ----- права и CSRF

    def test_rights_are_checked_before_ids(self):
        denied = {"transfer": MANAGER, "adjustment": MANAGER, "counterparty archive": STOREKEEPER,
                  "counterparty restore": STOREKEEPER, "contract": STOREKEEPER, "invoice": STOREKEEPER,
                  "payment": STOREKEEPER}
        for name, url, obj, _ in self.actions():
            before = self.snapshot()
            client = self.as_role(denied.get(name, ACCOUNTANT))
            for ids in ([obj.pk], ["²"], [obj.pk, "²"]):
                self.assertEqual(client.post(url, {"ids": ids}).status_code, 403, (name, ids))
            guest = Client().post(url, {"ids": [obj.pk, "²"]})
            self.assertIn(reverse("login"), guest["Location"], name)
            csrf = Client(enforce_csrf_checks=True)
            csrf.force_login(self.users[ADMIN])
            self.assertEqual(csrf.post(url, {"ids": [obj.pk]}).status_code, 403, name)
            self.assertEqual(self.client.get(url).status_code, 405, name)
            self.assertEqual(self.snapshot(), before, name)

    def test_deletion_still_asks_for_confirmation(self):
        for page in ("invoice_list", "shipment_list", "receipt_list", "payment_list", "contract_list"):
            self.assertRegex(self.client.get(reverse(page)).content.decode(), r'bulk-delete/"[^>]*data-confirm=', page)


class ParseIdsTests(SecurityBase):
    def test_values(self):
        self.assertEqual(bulk.parse_ids(Invoice, ["3", "1", "3", "01", str(MAX_ID)]), [3, 1, MAX_ID])
        self.assertEqual(bulk.parse_ids(Invoice, []), [])
        for bad in BAD:
            with self.assertRaises(bulk.InvalidIds, msg=bad[:12]):
                bulk.parse_ids(Invoice, ["1", bad])

    def test_limit_follows_primary_key_type(self):
        """Предел — по типу ключа модели, а не «любое число»."""
        from django.contrib.auth.models import Group

        self.assertEqual(type(Group._meta.pk).__name__, "AutoField")
        self.assertEqual(bulk.parse_ids(Group, [str(2 ** 31 - 1)]), [2 ** 31 - 1])
        with self.assertRaises(bulk.InvalidIds):
            bulk.parse_ids(Group, [str(2 ** 31)])
