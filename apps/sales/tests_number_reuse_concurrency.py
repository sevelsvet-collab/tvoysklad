"""Номер счёта: одновременная работа нескольких сотрудников (INT-02.1). Только PostgreSQL.

Повторное использование номера, номер, занятый после проверки, и повторная отправка карточки.
Пересечение доказывается так же, как в tests_numbering_concurrency.py: первая операция стоит в
открытой транзакции, вторая доказанно ждёт её блокировку.
"""
from unittest import skipUnless

from django.db import connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse

from apps.core import numbering
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import NumberingChange, NumberingSetting, UsedNumber

from .models import Invoice
from .tests_invoice_copy import PageForm, html
from .tests_numbering import D, SHARED, NumberingWorld

POSTGRES = connection.vendor == "postgresql"
AFTER_WRITE = (numbering, "after_save")


@skipUnless(POSTGRES, "одновременные операции проверяются только на PostgreSQL")
class ConcurrentReuseTests(NumberingWorld, ConcurrencyMixin, TransactionTestCase):
    def setUp(self):
        self.make_world()
        NumberingSetting.objects.get_or_create(doc_type="invoice")
        for number in ("00001", "00002", "00003"):
            self.invoice(self.alfa, number)
        Invoice.objects.get(number="00002").delete()
        self.people["second"] = type(self.people["admin"]).objects.create(username="second")
        self.people["second"].groups.set(self.people["admin"].groups.all())

    def reuse(self, name, org=None, number="00002"):
        """Сохранение счёта с подтверждением, полученным до начала обеих операций."""
        org, user, key = org or self.alfa, self.people[name], numbering.number_key(number)[0]
        area = numbering.area_for("invoice", numbering.current_mode("invoice"), org.pk, D.year)
        token = numbering.issue_reuse(area, key, org.pk, None, user, numbering.find_conflict(area, key))

        def save():
            doc = Invoice(organization=org, warehouse=self.wh, customer=self.customer, number=number, date=D)
            doc.numbering_reuse = numbering.Reuse(user, token, "Причина")
            doc.save()

        return save

    def make(self, org, number=""):
        return lambda: self.invoice(org, number)

    def journal(self):
        return NumberingChange.objects.filter(action="reuse")

    def test_two_administrators_confirm_one_number(self):
        results = self.run_overlapping(self.reuse("admin"), self.reuse("second"), pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        self.assertIn("уже используется в счёте", results[1].text)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002", "00003"])
        self.assertEqual([change.user.username for change in self.journal()], ["admin"])

    def test_two_administrators_shared_series(self):
        NumberingSetting.objects.update(mode=SHARED)
        results = self.run_overlapping(self.reuse("admin", self.beta), self.reuse("second"), pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        self.assertEqual((self.numbers(self.alfa), self.numbers(self.beta)), (["00001", "00003"], ["00002"]))
        self.assertEqual(self.journal().count(), 1)

    def test_reuse_and_automatic_number(self):
        results = self.run_overlapping(self.reuse("admin"), self.make(self.alfa), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002", "00003", "00004"])

    def test_owner_renumbered_while_confirming(self):
        """Счёт получил номер и ушёл с него, пока администратор подтверждал: история другая — отказ."""
        NumberingChange.objects.all().delete()
        save = self.reuse("admin")
        first = self.reuse("second")
        first()
        taken = Invoice.objects.get(number="00002")

        def renumber():
            taken.number = "00050"
            taken.save()

        results = self.run_overlapping(renumber, save, pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        self.assertIn("Подтверждение дано для других данных", results[1].text)
        self.assertEqual(self.numbers(self.alfa), ["00001", "00003", "00050"])

    def test_document_deleted_while_saving_its_number(self):
        """Счёт удаляют, и пока удаление не завершено, другой сотрудник сохраняет его номер: удаление
        ряд не держит, но до его конца счёт существует, а после — номер в учёте. Отказ оба раза."""
        with transaction.atomic():
            Invoice.objects.get(number="00003").delete()
            during = self.run_together(self.make(self.alfa, "3"))[0]
        after = self.run_together(self.make(self.alfa, "3"))[0]
        for error, text in ((during, "уже используется в счёте"), (after, "Этот номер ранее выдавался")):
            self.assertIsInstance(error, numbering.NumberTaken)
            self.assertIn(text, error.text)
        self.assertEqual(self.numbers(self.alfa), ["00001"])
        self.assertEqual(UsedNumber.objects.filter(organization=self.alfa, key="n:3").count(), 1)

    # ----- карточка в браузере

    def card(self, name="manager", **changes):
        client = self.as_user(name)
        values = {**PageForm(html(client.get(reverse("invoice_create")))).values, "date": D.isoformat(),
                  "customer": str(self.customer.pk), "action": "save", "lines-TOTAL_FORMS": "1",
                  "lines-0-product": str(self.product.pk), "lines-0-quantity": "1", "lines-0-price": "100",
                  "lines-0-vat_rate": "none", **changes}
        return client, values

    def post(self, client, values, answers):
        return lambda: answers.append(client.post(reverse("invoice_create"), values))

    def test_two_employees_with_the_same_suggestion(self):
        answers = []
        cards = [self.card(), self.card("admin")]
        self.assertEqual([values["number"] for _, values in cards], ["00004", "00004"])
        results = self.run_overlapping(*[self.post(*card, answers) for card in cards], pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual([answer.status_code for answer in answers], [302, 302])
        self.assertEqual(self.numbers(self.alfa), ["00001", "00003", "00004", "00005"])

    def test_same_typed_number_keeps_the_second_form(self):
        answers = []
        cards = [self.card(number="00010"), self.card("admin", number="10", comment="Не потерять")]
        results = self.run_overlapping(*[self.post(*card, answers) for card in cards], pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual([answer.status_code for answer in answers], [302, 200])
        page = PageForm(html(answers[1])).values
        self.assertEqual((page["number"], page["comment"], page["lines-0-price"]), ("10", "Не потерять", "100"))
        self.assertIn("Использовать 00011", html(answers[1]))
        self.assertEqual(self.numbers(self.alfa), ["00001", "00003", "00010"])

    def test_double_save_of_one_card(self):
        for number in ("00004", "00020"):
            with self.subTest(number=number):
                answers, count = [], Invoice.objects.count()
                client, values = self.card(number=number)
                again = self.as_user("manager")
                results = self.run_overlapping(self.post(client, values, answers), self.post(again, dict(values), answers),
                                               pause_on=AFTER_WRITE)
                self.assertEqual(results, [None, None])
                self.assertEqual([answer.status_code for answer in answers], [302, 302])
                self.assertEqual(answers[0].url, answers[1].url)
                self.assertEqual(Invoice.objects.count(), count + 1)
