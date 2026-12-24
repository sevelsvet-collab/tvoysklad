"""Счёт со связанными документами: удаление и возврат в черновики (WH-01, apps/sales/invoice_links.py)."""
import re
from unittest import mock

from django.contrib.auth.models import Group, Permission
from django.db import IntegrityError, connection, transaction
from django.db.models import PROTECT, ProtectedError, QuerySet
from django.db.models.deletion import Collector
from django.test import TestCase
from django.urls import reverse
from django.utils.html import strip_tags

from apps.core import roles
from apps.core.models import User
from apps.finance.models import Payment
from apps.finance.services import PaymentError
from apps.inventory.services import StockError
from apps.partners.models import Counterparty
from apps.reports.accounting.testing import Data

from . import invoice_links
from .models import CustomerReturn, Invoice, Shipment


def make_user(username, role):
    user = User.objects.create_user(username, password="pass12345")
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    return user


class LinksWorld(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.data = data = Data()
        data.org.allow_negative_stock = True
        data.org.save()
        cls.manager = make_user("links-manager", roles.ROLE_MANAGER)
        cls.keeper = make_user("links-keeper", roles.ROLE_STOREKEEPER)
        cls.boss = User.objects.create_superuser("links-boss", password="pass12345")

    def setUp(self):
        self.client.force_login(self.manager)

    def invoice(self, **fields):
        return self.data.invoice((self.data.service, 2, 100), **fields)

    def linked(self, kind, posted):
        """Счёт и один связанный с ним документ."""
        invoice = self.invoice()
        if kind == "payment":
            return invoice, self.data.payment(50, invoice, posted=posted)
        return invoice, self.data.shipment((self.data.service, 1, 100), invoice=invoice, posted=posted)

    def every_link(self):
        return [(*self.linked(kind, posted), posted) for kind in ("payment", "shipment") for posted in (True, False)]

    def texts(self, response):
        """Сообщения этого запроса (прежние, ещё не показанные, не считаются)."""
        return [str(message) for message in response.wsgi_request._messages._queued_messages]

    def assertKept(self, invoice, document):
        document.refresh_from_db()
        self.assertEqual(document.invoice_id, invoice.pk)
        self.assertTrue(Invoice.objects.filter(pk=invoice.pk).exists())
        self.assertEqual(invoice.lines.count(), 1)


class DeleteTests(LinksWorld):
    def test_model_and_querysets_refuse(self):
        for invoice, document, _ in self.every_link():
            for name, delete in {
                "объект": lambda: invoice.delete(),
                "выборка": lambda: Invoice.objects.filter(pk=invoice.pk).delete(),
                "менеджер покупателя": lambda: self.data.customer.invoices.filter(pk=invoice.pk).delete(),
            }.items():
                with self.subTest(name), self.assertRaises(ProtectedError) as caught:
                    delete()
                self.assertEqual(caught.exception.documents, [document])
                self.assertKept(invoice, document)

    def test_one_linked_invoice_keeps_the_whole_selection(self):
        free, (invoice, document) = self.invoice(), self.linked("shipment", False)
        with self.assertRaises(ProtectedError):
            Invoice.objects.filter(pk__in=[free.pk, invoice.pk]).delete()
        self.assertKept(invoice, document)
        self.assertTrue(Invoice.objects.filter(pk=free.pk).exists())

    def test_button_refuses_and_names_documents(self):
        for invoice, document, posted in self.every_link():
            response = self.client.post(reverse("invoice_delete", args=[invoice.pk]) + "?back=list%3Fstatus%3Ddraft")
            self.assertRedirects(response, reverse("invoice_edit", args=[invoice.pk]) + "?back=list%3Fstatus%3Ddraft",
                                 fetch_redirect_response=False)
            text, = self.texts(response)
            self.assertKept(invoice, document)
            self.assertIn(f"№ {document.number} от {document.date:%d.%m.%Y}", text)
            self.assertRegex(text, r"\(провед(ён|ена)\)" if posted else r"\(черновик\)")
            self.assertNotIn("50", strip_tags(text).replace(str(document.number), ""))         # сумм нет
            # ссылка ведёт в документ, его «Закрыть» — в счёт, а из счёта — в список с теми же фильтрами
            href = re.search(r'href="([^"]+)"', text)[1].replace("&amp;", "&")
            kind = document._meta.model_name
            self.assertTrue(href.startswith(reverse(f"{kind}_edit", args=[document.pk]) + "?back=invoice%3A"), href)
            page = self.client.get(href)
            self.assertEqual(page.context["close_url"], response["Location"])

    def test_list_refuses_everything_and_explains_each_invoice(self):
        free, (first, payment), (second, shipment) = (
            self.invoice(), self.linked("payment", True), self.linked("shipment", False))
        response = self.client.post(reverse("invoice_bulk_delete"), {"ids": [free.pk, first.pk, second.pk]})
        text, = self.texts(response)                            # одно сообщение, а не по одному на счёт
        self.assertIn("<strong>Удаление счетов невозможно</strong>", text)
        self.assertIn("Ни один из отмеченных счетов не удалён", text)
        for invoice, document in ((first, payment), (second, shipment)):
            self.assertKept(invoice, document)
            self.assertIn(f"<li>{invoice}: <a ", text)
            self.assertIn(f"№ {document.number}", text)
        self.assertTrue(Invoice.objects.filter(pk=free.pk).exists())
        self.assertNotIn(str(free), text)

    def test_text_of_the_owner(self):
        """Формулировка владельца; удалить или отвязать финансовый документ программа не советует."""
        for kind, posted in (("payment", True), ("payment", False), ("shipment", True), ("shipment", False)):
            invoice, _ = self.linked(kind, posted)
            for url, data in ((reverse("invoice_delete", args=[invoice.pk]), {}),
                              (reverse("invoice_bulk_delete"), {"ids": [invoice.pk]})):
                text, = self.texts(self.client.post(url, data))
                plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))
                for part in ("Удаление счет" if data else "Удаление счёта невозможно",
                             "связаны платежи или отгрузки. Удаление может нарушить взаиморасчёты и историю документов.",
                             "Проверьте связанные документы или обратитесь к администратору."):
                    self.assertIn(part, plain)
                    self.assertEqual(plain.count(part), 1)
                self.assertNotRegex(plain.lower(), "отвяж|удалите|снимите|сначала")

    def test_refusal_keeps_what_others_may_not_see(self):
        """Возврат по оплате и задача: в отказе нет ни номера возврата, ни названия задачи."""
        invoice, payment = self.linked("payment", True)
        refund = self.data.refund(5, (payment, 5))
        text, = self.texts(self.client.post(reverse("invoice_delete", args=[invoice.pk])))
        self.assertIn("оформлен возврат покупателю", text)
        self.assertNotIn(refund.number, text)

    def test_many_documents_are_counted(self):
        invoice = self.invoice()
        for _ in range(7):
            self.data.payment(1, invoice, posted=False)
        text, = self.texts(self.client.post(reverse("invoice_delete", args=[invoice.pk])))
        self.assertEqual((text.count("<a "), "ещё 2" in text), (5, True))

    def test_invoice_without_documents_is_deleted_as_before(self):
        for posted in (True, False):
            for url, data in (("invoice_delete", {}), ("invoice_bulk_delete", {"ids": "pk"})):
                invoice = self.invoice(posted=posted)
                args = [] if data else [invoice.pk]
                self.client.post(reverse(url, args=args), {"ids": [invoice.pk]} if data else {})
                self.assertFalse(Invoice.objects.filter(pk=invoice.pk).exists(), (url, posted))

    def test_unlinked_payment_and_deleted_shipment_free_the_invoice(self):
        invoice, payment = self.linked("payment", True)
        shipment = self.data.shipment((self.data.service, 1, 100), invoice=invoice, posted=False)
        payment = Payment.objects.get(pk=payment.pk)
        payment.invoice = None
        payment.settlement_purpose = ""
        payment.save()
        Shipment.objects.get(pk=shipment.pk).delete()
        Invoice.objects.get(pk=invoice.pk).delete()
        self.assertTrue(Payment.objects.filter(pk=payment.pk, amount=50).exists())

    def test_task_and_order_are_named_together_with_documents(self):
        """Все причины — в одном сообщении."""
        invoice, _ = self.linked("payment", True)
        self.data.order(invoice)
        text, = self.texts(self.client.post(reverse("invoice_delete", args=[invoice.pk])))
        self.assertIn("<li>Есть связь с заказом покупателя.</li>", text)

    def test_direct_requests_by_role(self):
        """Прямой запрос: администратору — тот же отказ, остальным — ни удаления, ни сведений о счёте и связанном."""
        invoice, payment = self.linked("payment", True)
        shipment = self.data.shipment((self.data.service, 1, 100), invoice=invoice)
        Counterparty.objects.filter(pk=invoice.customer_id).update(name="Вымышленный покупатель")
        requests = [(reverse(name, args=[invoice.pk]), {}) for name in ("invoice_delete", "invoice_unpost", "invoice_edit")]
        requests.append((reverse("invoice_bulk_delete"), {"ids": [invoice.pk]}))
        self.client.force_login(make_user("links-admin", roles.ROLE_ADMIN))
        for url, data in (requests[0], requests[3]):
            text, = self.texts(self.client.post(url, data))
            self.assertIn(payment.number, text)
        secrets = (f"№ {payment.number}", f"№ {shipment.number}", f"№ {invoice.number}", "Вымышленный покупатель",
                   reverse("payment_edit", args=[payment.pk]))
        for user in (self.keeper, make_user("links-accountant", roles.ROLE_ACCOUNTANT),
                     User.objects.create_user("links-nobody", password="x")):
            self.client.force_login(user)
            for url, data in requests:
                with self.subTest(user=user.username, url=url):
                    page = self.client.post(url, data)
                    self.assertEqual(page.status_code, 403)
                    for secret in secrets:
                        self.assertNotIn(secret, page.content.decode())
                    self.assertEqual(self.texts(page), [])
        self.client.logout()
        for url, data in requests:
            self.assertIn("/login", self.client.post(url, data)["Location"])
        self.assertKept(invoice, payment)
        self.assertKept(invoice, shipment)

    def test_hidden_documents_are_only_counted(self):
        """Кому карточка платежа закрыта, тот не увидит ни номера, ни даты, ни вида документа."""
        invoice, payment = self.linked("payment", True)
        shipment = self.data.shipment((self.data.service, 1, 100), invoice=invoice)
        text = invoice_links.documents_text(self.keeper, [payment, shipment])
        self.assertIn(shipment.number, text)
        self.assertNotIn(payment.number, text)
        self.assertNotIn("латёж", text)
        self.assertIn("к которым у вас нет доступа: 1", text)

    def test_admin_does_not_delete(self):
        self.client.force_login(self.boss)
        for invoice, document, _ in self.every_link():
            url = reverse("admin:sales_invoice_delete", args=[invoice.pk])
            self.assertContains(self.client.get(url), f"{document}</li>", count=1)      # документ — один раз
            self.client.post(url, {"post": "yes"})
            self.assertKept(invoice, document)
            self.client.post(reverse("admin:sales_invoice_changelist"), {
                "action": "delete_selected", "_selected_action": [invoice.pk], "post": "yes"})
            self.assertKept(invoice, document)
        free = self.invoice()
        self.client.post(reverse("admin:sales_invoice_delete", args=[free.pk]), {"post": "yes"})
        self.assertFalse(Invoice.objects.filter(pk=free.pk).exists())

    def test_admin_does_not_show_closed_documents(self):
        """Сотрудник панели может удалять счета, но платежи и отгрузки ему закрыты: номеров нет."""
        clerk = User.objects.create_user("links-clerk", password="x", is_staff=True)
        clerk.user_permissions.add(*Permission.objects.filter(codename__in=("view_invoice", "delete_invoice",
                                                                            "delete_invoiceline")))
        self.client.force_login(clerk)
        for invoice, document, _ in self.every_link():
            page = self.client.get(reverse("admin:sales_invoice_delete", args=[invoice.pk]))
            self.assertContains(page, f"{document._meta.verbose_name} (нет доступа)</li>", count=1)
            self.assertNotContains(page, document.number)
            self.client.post(reverse("admin:sales_invoice_delete", args=[invoice.pk]), {"post": "yes"})
            self.assertKept(invoice, document)

    def test_return_of_the_buyer_keeps_its_shipment(self):
        invoice, shipment = self.linked("shipment", True)
        back = self.data.give_back(shipment, (self.data.service, 1, 100))
        with self.assertRaises(ProtectedError):
            invoice.delete()
        self.assertEqual(CustomerReturn.objects.get(pk=back.pk).shipment.invoice, invoice)


class SecondLineTests(LinksWorld):
    """ACC-11: PROTECT у Payment.invoice и Shipment.invoice — на случай удаления мимо проверок модели."""

    def test_links_are_protected(self):
        for model in (Payment, Shipment):
            field = model._meta.get_field("invoice")
            self.assertIs(field.remote_field.on_delete, PROTECT, model)
            self.assertTrue(field.null and field.blank)         # документ без счёта по-прежнему возможен

    def test_plain_queryset_and_collector_refuse(self):
        """Обычная выборка Django: InvoiceQuerySet.delete() не вызывается, отказывает сама связь."""
        for invoice, document, _ in self.every_link():
            ids = [self.invoice().pk, invoice.pk]
            for name, delete in {
                "выборка Django": lambda: QuerySet(Invoice).filter(pk__in=ids).delete(),
                "сборщик": lambda: _collect(Invoice, ids),
                "без первой проверки": lambda: _without_check(invoice.delete),
            }.items():
                with self.subTest(name), self.assertRaises(ProtectedError) as caught, transaction.atomic():
                    delete()
                self.assertEqual(list(caught.exception.protected_objects), [document])
                self.assertKept(invoice, document)
                self.assertEqual(Invoice.objects.filter(pk__in=ids).count(), 2)

    def test_deleting_the_buyer_or_organization_does_not_reach_documents(self):
        for invoice, document, _ in self.every_link():
            for owner in (invoice.customer, invoice.organization, invoice.warehouse):
                with self.assertRaises(ProtectedError), transaction.atomic():
                    type(owner)._base_manager.filter(pk=owner.pk).delete()
                self.assertKept(invoice, document)

    def test_raw_sql_is_stopped_by_the_foreign_key_only(self):
        """PROTECT запросов SQL не видит. Отказывает внешний ключ базы — он был и раньше."""
        for invoice, document, _ in self.every_link():
            with self.assertRaises(IntegrityError), transaction.atomic():
                invoice.lines.all()._raw_delete("default")
                QuerySet(Invoice).filter(pk=invoice.pk)._raw_delete("default")
                connection.check_constraints()              # отложенная проверка — сейчас, а не при фиксации
            self.assertKept(invoice, document)

    def test_refusal_names_each_document_once(self):
        """Связь отклоняет удаление вместе с первой проверкой — в сообщении документ по-прежнему один раз и нет
        общей фразы о «других документах»."""
        invoice, payment = self.linked("payment", True)
        self.data.order(invoice)
        with self.assertRaises(invoice_links.InvoiceInUse) as caught:
            invoice.delete()
        self.assertEqual((caught.exception.documents, [item._meta.label for item in caught.exception.others]),
                         ([payment], ["orders.OrderInvoice"]))
        text, = self.texts(self.client.post(reverse("invoice_delete", args=[invoice.pk])))
        self.assertEqual(text.count(f"№ {payment.number}"), 1)
        self.assertNotIn("ссылки из других документов", text)


def _collect(model, ids):
    collector = Collector(using="default")
    collector.collect(model._base_manager.filter(pk__in=ids))
    collector.delete()


def _without_check(delete):
    with mock.patch.object(invoice_links, "check_delete"):
        delete()


class UnpostTests(LinksWorld):
    def test_posted_documents_keep_the_invoice_issued(self):
        for kind in ("payment", "shipment"):
            invoice, document = self.linked(kind, True)
            response = self.client.post(reverse("invoice_unpost", args=[invoice.pk]) + "?back=list")
            text, = self.texts(response)
            self.assertIn(f"№ {document.number}", text)
            self.assertIn("back=invoice%3A", text)
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, Invoice.STATUS_ISSUED, kind)
            self.assertKept(invoice, document)

    def test_every_way_of_writing_the_status_is_checked(self):
        invoice, _ = self.linked("payment", True)

        def by_hand(**kwargs):
            def run(obj):
                obj.status = Invoice.STATUS_DRAFT
                obj.save(**kwargs)
            return run

        for change in (lambda obj: obj.unpost(), by_hand(), by_hand(update_fields=["status"])):
            loaded = Invoice.objects.get(pk=invoice.pk)
            with self.assertRaises(invoice_links.InvoiceRefused):
                change(loaded)
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)
        free = self.invoice()
        with self.assertRaises(invoice_links.InvoiceRefused):
            Invoice.objects.filter(pk__in=[free.pk, invoice.pk]).update(status=Invoice.STATUS_DRAFT)
        self.assertEqual(Invoice.objects.filter(status=Invoice.STATUS_DRAFT).count(), 0)
        self.assertEqual(Invoice.objects.filter(pk=free.pk).update(status=Invoice.STATUS_DRAFT), 1)
        loaded = Invoice.objects.get(pk=invoice.pk)
        with self.assertRaises(invoice_links.InvoiceRefused):
            loaded.unpost()
        self.assertEqual(loaded.status, Invoice.STATUS_ISSUED)      # объект не расходится с базой

    def test_drafts_do_not_stop_and_stay_linked(self):
        for kind in ("payment", "shipment"):
            invoice, document = self.linked(kind, False)
            response = self.client.post(reverse("invoice_unpost", args=[invoice.pk]))
            info, note = self.texts(response)
            self.assertIn("возвращён в черновики", info)
            self.assertIn(f"№ {document.number}", note)
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, Invoice.STATUS_DRAFT)
            self.assertKept(invoice, document)

    def test_lonely_invoice_goes_back_and_forth(self):
        invoice = self.invoice()
        response = self.client.post(reverse("invoice_unpost", args=[invoice.pk]))
        self.assertEqual(len(self.texts(response)), 1)
        self.client.post(reverse("invoice_post", args=[invoice.pk]))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)

    def test_other_fields_of_a_paid_invoice_are_saved(self):
        invoice, _ = self.linked("payment", True)
        invoice.comment = "новый комментарий"
        invoice.save()
        invoice.due_date = invoice.date
        invoice.save(update_fields=["due_date"])
        invoice.refresh_from_db()
        self.assertEqual((invoice.comment, invoice.due_date, invoice.status),
                         ("новый комментарий", invoice.date, Invoice.STATUS_ISSUED))

    def test_admin_shows_issued_invoice_and_status_only_for_reading(self):
        self.client.force_login(self.boss)
        invoice, _ = self.linked("payment", True)
        url = reverse("admin:sales_invoice_change", args=[invoice.pk])
        self.assertNotContains(self.client.get(url), 'name="_save"')
        self.assertEqual(self.client.post(url, {"status": "draft"}).status_code, 403)
        draft = self.invoice(posted=False)
        page = self.client.get(reverse("admin:sales_invoice_change", args=[draft.pk]))
        self.assertContains(page, 'name="_save"')
        self.assertNotContains(page, 'name="status"')
        self.assertNotContains(page, 'name="paid_amount"')


class GoneInvoiceTests(LinksWorld):
    """Счёт удалили между открытием страницы и записью документа: понятный отказ, документа нет."""

    def test_documents_are_not_saved_with_a_deleted_invoice(self):
        invoice = self.invoice()
        gone = Invoice.objects.get(pk=invoice.pk)
        Invoice.objects.filter(pk=invoice.pk).delete()
        header = dict(organization=self.data.org, warehouse=self.data.warehouse, customer=self.data.customer)
        for create in (lambda: Shipment.objects.create(invoice=gone, **header),
                       lambda: Shipment.objects.bulk_create([Shipment(invoice=gone, number="X-1", **header)])):
            with self.assertRaisesMessage(StockError, "удалён другим пользователем"):
                create()
        free = self.data.shipment((self.data.service, 1, 100), posted=False)
        with self.assertRaises(StockError):
            Shipment.objects.filter(pk=free.pk).update(invoice=gone)
        free = Shipment.objects.get(pk=free.pk)
        free.invoice_id = gone.pk
        with self.assertRaises(StockError):
            Shipment.objects.bulk_update([free], ["invoice"])
        with self.assertRaisesMessage(PaymentError, "удалён другим пользователем"):
            Payment.objects.create(kind="incoming", organization=self.data.org, account=self.data.account(),
                                   counterparty=self.data.customer, invoice=gone, amount=5)
        self.assertEqual((Shipment.objects.filter(invoice__isnull=False).count(), Payment.objects.count()), (0, 0))
