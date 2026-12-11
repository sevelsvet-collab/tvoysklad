"""Нумерация счетов: одновременные операции (только PostgreSQL; apps/core/numbering.py).

Каждый сценарий доказывает пересечение (run_overlapping): первая операция останавливается,
уже записав счёт и номер в открытой транзакции, вторая доказанно ждёт её блокировку
(pg_stat_activity) и только потом продолжается. Без блокировки ряда эти сценарии дали бы
повтор номера или номер по старому режиму.
"""
from datetime import date
from unittest import mock, skipUnless

from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase
from django.utils import timezone

from apps.core import numbering
from apps.core.concurrency_testing import ConcurrencyMixin
from apps.core.models import NumberingSetting, UsedNumber

from . import invoice_from_shipment
from .models import Invoice, Shipment
from .tests_numbering import D, SEPARATE, SHARED, NumberingWorld

POSTGRES = connection.vendor == "postgresql"
SERIES = numbering.SERIES["invoice"]
# счёт и учёт номера записаны, транзакция ещё открыта: блокировки ряда и строки — у первой операции
AFTER_WRITE = (numbering, "after_save")


@skipUnless(POSTGRES, "одновременные операции проверяются только на PostgreSQL")
class ConcurrentNumberingTests(NumberingWorld, ConcurrencyMixin, TransactionTestCase):
    def setUp(self):
        self.make_world()
        NumberingSetting.objects.get_or_create(doc_type="invoice")

    def make(self, org, number="", day=D):
        return lambda: self.invoice(org, number, day)

    def set_mode(self, mode):
        NumberingSetting.objects.filter(doc_type="invoice").update(mode=mode)

    # ----- номер с номером

    def test_auto_and_auto_get_different_numbers(self):
        results = self.run_overlapping(self.make(self.alfa), self.make(self.alfa), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002"])

    def test_same_manual_number_once(self):
        results = self.run_overlapping(self.make(self.alfa, "00010"), self.make(self.alfa, "10"),
                                       pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        self.assertEqual(self.numbers(self.alfa), ["00010"])

    def test_manual_after_auto_and_auto_after_manual(self):
        results = self.run_overlapping(self.make(self.alfa), self.make(self.alfa, "1"), pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        results = self.run_overlapping(self.make(self.beta, "00005"), self.make(self.beta), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.beta), ["00005", "00006"])

    def test_shared_mode_same_number_in_two_organizations(self):
        """Уникального индекса по всем организациям нет — защищает блокировка ряда."""
        self.set_mode(SHARED)
        results = self.run_overlapping(self.make(self.alfa, "00007"), self.make(self.beta, "7"),
                                       pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        results = self.run_overlapping(self.make(self.beta), self.make(self.alfa), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual((self.numbers(self.alfa), self.numbers(self.beta)), (["00007", "00009"], ["00008"]))

    def test_shared_big_manual_and_auto_of_other_organization(self):
        """Ручной номер поднимает общий счётчик; автоматический номер другой организации ждёт
        и выдаётся после него — точно, без потери разрядов."""
        self.set_mode(SHARED)
        results = self.run_overlapping(self.make(self.alfa, "123456789012345678"), self.make(self.beta),
                                       pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.beta), ["123456789012345679"])

    def test_two_autos_at_range_end(self):
        """Последний номер ряда получает одна операция; вторая — понятный отказ без записи,
        а не переполнение и не повтор."""
        numbering.raise_next(SERIES, self.alfa, 2026, numbering.MAX_VALUE, self.people["admin"])
        results = self.run_overlapping(self.make(self.alfa), self.make(self.alfa), pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberingError)
        self.assertIn("исчерпан", results[1].text)
        self.assertIn("повторное сохранение не поможет", results[1].text)
        self.assertEqual(self.numbers(self.alfa), ["999999999999999999"])
        self.assertEqual(Invoice.objects.filter(organization=self.alfa).count(), 1)

    def test_many_at_once_including_first_setting_row(self):
        NumberingSetting.objects.all().delete()                # строку режима создаёт первый же счёт
        orgs = [self.alfa, self.beta, self.alfa, self.alfa, self.beta, self.alfa]
        results = self.run_together(*[self.make(org) for org in orgs])
        self.assertEqual(results, [None] * len(orgs))
        self.assertEqual(self.numbers(self.alfa), ["00001", "00002", "00003", "00004"])
        self.assertEqual(self.numbers(self.beta), ["00001", "00002"])
        self.assertEqual(NumberingSetting.objects.count(), 1)

    # ----- номер и настройка

    def test_switch_waits_for_create_and_sees_it(self):
        """Предпросмотр показан до создания счёта — переключение не применяется (Stale)."""
        digest = numbering.mode_preview(SERIES, SHARED, 2026)["digest"]
        switch = lambda: numbering.switch_mode(SERIES, SHARED, 2026, digest, self.people["admin"])  # noqa: E731
        results = self.run_overlapping(self.make(self.beta), switch, pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.Stale)
        self.assertEqual(numbering.current_mode("invoice"), SEPARATE)

    def test_create_waits_for_switch_and_uses_new_mode(self):
        for _ in range(3):
            self.invoice(self.alfa)
        digest = numbering.mode_preview(SERIES, SHARED, 2026)["digest"]
        switch = lambda: numbering.switch_mode(SERIES, SHARED, 2026, digest, self.people["admin"])  # noqa: E731
        results = self.run_overlapping(switch, self.make(self.beta), pause_on=(numbering, "mode_preview"))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.beta), ["00004"])          # по раздельному было бы 00001

    def test_create_waits_for_raise_next(self):
        self.invoice(self.alfa)
        raise_to = lambda: numbering.raise_next(SERIES, self.alfa, 2026, 100, self.people["admin"])  # noqa: E731
        results = self.run_overlapping(raise_to, self.make(self.alfa), pause_on=(numbering, "next_value"))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.alfa), ["00001", "00100"])

    def test_raise_next_waits_for_create_and_refuses_lower(self):
        self.invoice(self.alfa)
        raise_to = lambda: numbering.raise_next(SERIES, self.alfa, 2026, 2, self.people["admin"])  # noqa: E731
        results = self.run_overlapping(self.make(self.alfa), raise_to, pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.Refused)
        self.assertEqual(numbering.preview_next("invoice", self.alfa.pk, 2026), "00003")

    # ----- смена организации и года

    def test_organization_change_and_create(self):
        moving = self.invoice(self.alfa, "00005")

        def move():
            doc = Invoice.objects.get(pk=moving.pk)
            doc.organization = self.beta
            doc.save()

        results = self.run_overlapping(move, self.make(self.beta), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.beta), ["00005", "00006"])
        self.assertEqual(self.invoice(self.alfa).number, "00006")      # 00005 Альфы остался использованным

    def test_year_change_and_create(self):
        moving = self.invoice(self.alfa)

        def to_last_year():
            doc = Invoice.objects.get(pk=moving.pk)
            doc.date = date(2025, 6, 1)
            doc.save()

        results = self.run_overlapping(to_last_year, self.make(self.alfa, day=date(2025, 7, 1)),
                                       pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.alfa, 2025), ["00001", "00002"])
        self.assertEqual(self.invoice(self.alfa).number, "00002")      # 00001 за 2026 — использован

    # ----- счёт из отгрузки

    def test_invoice_from_shipment_and_create(self):
        shipment = Shipment.objects.create(organization=self.alfa, warehouse=self.wh, customer=self.customer)
        shipment.lines.create(product=self.product, quantity=1, price=100, vat_rate="none")
        today = timezone.localdate()
        results = self.run_overlapping(lambda: invoice_from_shipment.create(shipment.pk),
                                       self.make(self.alfa, day=today), pause_on=AFTER_WRITE)
        self.assertEqual(results, [None, None])
        self.assertEqual(self.numbers(self.alfa, today.year), ["00001", "00002"])
        shipment.refresh_from_db()
        self.assertEqual(Invoice.objects.get(pk=shipment.invoice_id).number, "00001")

    # ----- защита базы, если блокировку ряда обошли

    def test_unique_index_stops_duplicate_without_series_lock(self):
        """Путь без блокировки ряда (ошибка в будущем коде): повтор внутри организации всё равно
        не записывается — вставка в учёт ждёт первую транзакцию на уникальном индексе."""
        def unlocked(doc_type):
            return NumberingSetting.objects.get(doc_type=doc_type)

        with mock.patch.object(numbering, "lock_series", unlocked):
            results = self.run_overlapping(self.make(self.alfa, "Б-42"), self.make(self.alfa, " Б-42"),
                                           pause_on=AFTER_WRITE)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], numbering.NumberTaken)
        self.assertIn("сохранён одновременно", results[1].text)
        self.assertEqual(self.numbers(self.alfa), ["Б-42"])          # текст: счётчики не участвуют
        self.assertEqual(UsedNumber.objects.filter(organization=self.alfa).count(), 1)

    def test_index_guards_one_organization_only(self):
        """Граница гарантий (план, «Защита общего режима»): уникальный индекс учёта — внутри
        организации и года. В общем режиме одинаковый номер у двух организаций не пускают только
        блокировка ряда и проверка сервиса; запись в обход сервиса индекс не остановит."""
        self.set_mode(SHARED)
        first = self.invoice(self.alfa, "00042")
        key = UsedNumber.objects.get(doc_id=first.pk).key
        row = {"doc_type": "invoice", "year": 2026, "key": key, "value": 42, "doc_id": first.pk + 1000}
        with self.assertRaises(IntegrityError), transaction.atomic():
            UsedNumber.objects.create(organization=self.alfa, number="42", **row)
        UsedNumber.objects.create(organization=self.beta, number="00042", **row)     # обход: индекс пропускает
        with self.assertRaises(numbering.NumberTaken):                              # сервис — нет
            self.invoice(self.beta, "42")
