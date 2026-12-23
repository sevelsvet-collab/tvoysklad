"""Старые операции покупателя и его новые счета (apps/finance/debt.py).

Когда прежняя корректировка, возврат денег или возврат товара без связи со счётом мешает назвать долг по новому
счёту, а когда — нет. Исключить операцию можно только по основанию, которое есть в базе. Совпадение сумм, порядок дат
и нулевой баланс таким основанием не являются: тесты показывают, на чём каждое из этих правил ошиблось бы.

Документы созданы настоящими методами программы датами 2026 года, данные вымышленные. Проверки assertReview,
assertLeft и assertClosed сравнивают сразу все места: расчёт, QR-код, печатный счёт, обе кнопки платежа, список,
карточку счёта, просроченные и главную страницу.
"""
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.db.models import QuerySet
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.catalog.models import Product
from apps.inventory.services import StockError
from apps.sales.models import CustomerReturn, Invoice, Shipment

from . import debt as debts
from . import refunds
from .models import Payment
from .tests_invoice_debt import DebtWorld
from .tests_settlements import NO_SIDE, PURCHASES, SALES, SUPPLIER_PAYMENT, THEY_OWE, UNALLOCATED, WE_OWE

D = Decimal
NEW = 150000                # сумма нового счёта


@contextmanager
def at(month, day=15, hour=12, minute=0):
    """Всё, что создано внутри, создано в этот момент 2026 года: и дата документа, и время записи в базу."""
    moment = timezone.make_aware(datetime(2026, month, day, hour, minute))
    with mock.patch("django.utils.timezone.now", return_value=moment):
        yield


class HistoryWorld(DebtWorld):
    """Покупатель, у которого до нового счёта уже были расчёты."""

    def make_world(self):
        with at(1, 1):              # запас на складе — раньше всех отгрузок
            super().make_world()

    def setUp(self):
        super().setUp()
        self.buyer = self.party("Вымышленный покупатель")

    def bill(self, month=6, amount=NEW, org=None, day=15):
        with at(month, day):
            return self.overdue_invoice(amount, cp=self.buyer, org=org)

    def deal(self, month, amount, paid):
        """Прежняя сделка: счёт отгружен полностью, оплачено paid."""
        invoice = self.bill(month, amount)
        with at(month):
            self.ship_invoice(amount, invoice=invoice)
            return invoice, self.paid(paid, cp=self.buyer, invoice=invoice)

    def fix(self, month, amount=500, direction=WE_OWE, side=SALES):
        """Корректировка взаиморасчётов."""
        with at(month):
            return self.correct(self.buyer, direction, amount, side)

    def balance(self):
        return self.pair(self.buyer).sales


class OldCorrectionTests(HistoryWorld, TestCase):
    """Корректировка «мы должны» со счётом не связана: пока связи нет, неоплаченный счёт — в сверке.

    Это сознательное ограничение (ACC-10): доказать, что корректировка уже использована, по базе нельзя."""

    def test_closed_january_correction_still_holds_a_june_invoice(self):
        """Главный случай: 500 ₽ в январе, расчёты закрыты, в июне счёт на 150 000 ₽."""
        old, _ = self.deal(1, 10000, 9500)
        self.fix(1)
        self.assertTrue(self.pair(self.buyer).closed)       # отчёт «Взаиморасчёты»: «Задолженностей нет»
        new = self.bill()
        self.assertReview(debts.CORRECTION, invoice=new)
        self.assertReview(debts.CORRECTION, invoice=old)
        with at(6, 20):
            self.ship_invoice(NEW, invoice=new)
        self.assertReview(debts.CORRECTION, invoice=new)
        with at(7):
            self.paid(NEW, cp=self.buyer, invoice=new)
        self.assertClosed(debts.PAID, new)                  # оплату сверка не блокирует, неясность уходит с ней

    def test_zero_balance_does_not_prove_that_the_correction_is_used(self):
        """До июля база такая же, как в главном случае: баланс ноль. Но остаток прежнего счёта покупатель платит
        сам, а корректировка была скидкой на будущее. Правило «баланс был нулевым» потребовало бы 500 ₽ лишних."""
        old, _ = self.deal(1, 10000, 9500)
        self.fix(1)
        new = self.bill()
        self.assertEqual(self.balance(), 0)
        with at(7):
            self.paid(500, cp=self.buyer, invoice=old)
        self.assertClosed(debts.PAID, old)
        self.assertEqual(self.balance(), -500)              # 500 ₽ покупателя свободны
        self.assertReview(debts.CORRECTION, invoice=new)
        with at(7):
            self.ship_invoice(NEW, invoice=new)
        self.assertEqual(self.balance(), NEW - 500)         # должен 149 500, а не 150 000
        self.assertReview(debts.CORRECTION, invoice=new)

    def test_dates_prove_nothing(self):
        """Раньше счёта — могла быть скидкой на него, позже — могла его закрыть."""
        for month in (5, 7):
            with self.subTest(month=month):
                correction = self.fix(month)
                invoice = self.bill()
                self.assertReview(debts.CORRECTION, invoice=invoice)
                correction.unpost()
                self.assertLeft(NEW, invoice)

    def test_counter_corrections_are_not_linked_to_each_other(self):
        """Встречная корректировка — самостоятельная операция: равные суммы не доказывают, что она отменила первую."""
        for back in ((500,), (300,), (700,), (200, 300)):
            with self.subTest(back=back):
                made = [self.fix(1)] + [self.fix(2, amount, THEY_OWE) for amount in back]
                self.assertEqual(self.balance(), sum(back) - 500)
                self.assertReview(debts.CORRECTION, invoice=self.bill())
                for correction in made:
                    correction.delete()

    def test_correction_and_refund_of_money(self):
        """Вернули ровно сумму корректировки. Связи между ними нет, поэтому и вывода нет."""
        old, paid = self.deal(1, 1000, 1000)
        self.fix(1)
        with at(2):
            self.refund(500, (paid, 500), cp=self.buyer)
        self.assertTrue(self.pair(self.buyer).closed)
        self.assertReview(debts.CORRECTION, invoice=self.bill())
        self.assertReview(debts.REFUND, debts.CORRECTION, invoice=old)

    def test_cancelled_and_deleted_correction(self):
        correction, invoice = self.fix(1), self.bill()
        self.assertReview(debts.CORRECTION, invoice=invoice)
        correction.unpost()
        self.assertLeft(NEW, invoice)
        correction.post()
        self.assertReview(debts.CORRECTION, invoice=invoice)
        correction.delete()
        self.assertLeft(NEW, invoice)

    def test_every_unpaid_invoice_is_in_review(self):
        """Какой из счетов закрыла корректировка, неизвестно: первый и последний ничем не лучше других."""
        self.fix(1)
        invoices = [self.bill(month, 1000 * month) for month in (3, 5, 6)]
        for invoice in invoices:
            self.assertReview(debts.CORRECTION, invoice=invoice)
        with at(7):
            self.paid(5000, cp=self.buyer, invoice=invoices[1])
        self.assertClosed(debts.PAID, invoices[1])
        self.assertReview(debts.CORRECTION, invoice=invoices[0])
        self.assertReview(debts.CORRECTION, invoice=invoices[2])

    def test_another_organization_is_not_affected(self):
        self.fix(1)
        self.assertReview(debts.CORRECTION, invoice=self.bill())
        self.assertLeft(NEW, self.bill(org=self.org_b))

    def test_purchase_side_is_a_reason_to_exclude(self):
        """Сторона «Закупки» записана в самой корректировке — это основание. «Не распределено» — нет, пока сторону
        не уточнили."""
        with at(1):
            self.receive(self.buyer, 500)
        self.fix(1, side=PURCHASES)
        invoice = self.bill()
        self.assertLeft(NEW, invoice)
        unsided = self.fix(2, side=NO_SIDE)
        self.assertReview(debts.CORRECTION, invoice=invoice)
        unsided.side = PURCHASES
        unsided.save()
        self.assertLeft(NEW, invoice)

    def test_closed_settlements_without_corrections(self):
        """Прежние расчёты сами по себе не мешают: счёт обычный."""
        self.deal(1, 10000, 10000)
        self.assertLeft(NEW, self.bill())

    def test_overpayment_and_advance_are_not_subtracted(self):
        """Прежнее ограничение, тоже ACC-10: переплата по другому счёту и оплата без счёта остаток не уменьшают и
        сверки не требуют. Сотрудник переносит оплату на нужный счёт сам."""
        old, _ = self.deal(1, 1000, 1200)
        with at(2):
            advance = self.paid(1000, cp=self.buyer)
        new = self.bill()
        self.assertEqual(self.balance(), -1200)
        self.assertClosed(debts.OVERPAID, old)
        self.assertLeft(NEW, new)
        advance.invoice = new
        advance.save()
        self.assertLeft(NEW - 1000, new)


class OldMoneyTests(HistoryWorld, TestCase):
    """Старый возврат без исходной оплаты и расход без назначения: неясность снимается явным указанием, а не датой."""

    def test_date_order_does_not_link_money(self):
        """Возврат с датой раньше оплаты программа принимает: деньги могли вернуть до того, как банк их зачислил.
        Поэтому «возврат старше оплаты» ничего не доказывает."""
        with at(3):
            paid = self.paid(500, cp=self.buyer)
        with at(1):
            refund = self.refund(500, (paid, 500), cp=self.buyer)
        self.assertEqual((refund.status, refund.date < paid.date), ("posted", True))

    def test_old_refund_is_resolved_by_its_source(self):
        with at(1):
            first = self.paid(300, cp=self.buyer)
            old = self.old_refund(300, cp=self.buyer)
        new = self.bill()
        self.assertLeft(NEW, new)                           # по счёту ничего не поступало — возвращать нечего
        with at(7):
            self.paid(NEW, cp=self.buyer, invoice=new)
        self.assertNoSum(debts.UNKNOWN, new)
        self.assertEqual(self.debt(new).reasons, (debts.OLD_REFUND,))
        refunds.allocate(old.pk, [(first, 300)])
        self.assertClosed(debts.PAID, new)

    def test_payment_without_purpose_is_resolved_by_its_purpose(self):
        with at(1):
            old = self.pay_out(self.buyer, 300, UNALLOCATED)
        new = self.bill()
        with at(7):
            self.paid(NEW, cp=self.buyer, invoice=new)
        self.assertEqual(self.debt(new).reasons, (debts.NO_PURPOSE,))
        payment = Payment.objects.get(pk=old.pk)
        payment.settlement_purpose = SUPPLIER_PAYMENT
        payment.save()
        self.assertClosed(debts.PAID, new)


class OldGoodsReturnTests(HistoryWorld, TestCase):
    """Возврат товара без отгрузки. Здесь основание есть: отгрузка-основание обязана стоять в хронологии раньше
    возврата, иначе программа её не примет (apps/inventory/return_limits.py, правило 6). Возврат, который старше всех
    отгрузок счёта, вернуть его товар не мог."""

    def loose(self, month, day=15, hour=12, minute=0, amount=300, products=None):
        with at(month, day, hour, minute):
            doc = CustomerReturn.objects.create(organization=self.org_a, warehouse=self.wh, customer=self.buyer)
            for item in products or [self.product]:
                doc.lines.create(product=item, quantity=1, price=amount, vat_rate="none")
            doc.post()
        return doc

    def shipped(self, *moments, amount=NEW):
        """Новый счёт, отгруженный частями в указанные моменты."""
        invoice = self.bill(3)
        for moment in moments:
            with at(*moment):
                self.ship_invoice(amount // len(moments), invoice=invoice)
        return invoice

    def service(self):
        return Product.objects.create(name="Вымышленная услуга", unit=self.product.unit,
                                      item_type=Product.TYPE_SERVICE)

    def test_return_before_the_shipment_does_not_matter(self):
        back = self.loose(2)
        invoice = self.shipped((6,))
        self.assertLeft(NEW, invoice)
        with at(7):
            self.paid(50000, cp=self.buyer, invoice=invoice)
        self.assertLeft(NEW - 50000, invoice)
        with self.assertRaisesRegex(StockError, "не раньше возврата"):      # то же правило — у самой связи
            doc = CustomerReturn.objects.get(pk=back.pk)
            with doc.editing():
                doc.shipment = Shipment.objects.get(invoice=invoice)
                doc.save()

    def test_return_after_the_shipment(self):
        invoice = self.shipped((6,))
        self.loose(7)
        self.assertReview(debts.LOOSE_RETURN, invoice=invoice)

    def test_return_between_two_shipments(self):
        """Вернуть могли из первой."""
        self.loose(6)
        self.assertReview(debts.LOOSE_RETURN, invoice=self.shipped((5,), (7,)))

    def test_old_and_new_returns(self):
        self.loose(2)
        invoice = self.shipped((6,))
        self.assertLeft(NEW, invoice)
        last = self.loose(7)
        self.assertReview(debts.LOOSE_RETURN, invoice=invoice)
        CustomerReturn.objects.get(pk=last.pk).unpost()
        self.assertLeft(NEW, invoice)

    def test_same_day_is_decided_by_time_and_then_by_entry(self):
        for returned, shipped, clear in (((10, 0), (12, 0), True), ((12, 0), (10, 0), False)):
            with self.subTest(returned=returned, shipped=shipped):
                back = self.loose(6, 15, *returned)
                invoice = self.shipped((6, 15, *shipped))
                self.assertLeft(NEW, invoice) if clear else self.assertReview(debts.LOOSE_RETURN, invoice=invoice)
                CustomerReturn.objects.get(pk=back.pk).delete()
        for first in ("возврат", "отгрузка"):
            with self.subTest(first=first):                 # время документов одинаковое, порядок — по записи в базу
                if first == "возврат":
                    back = self.loose(6, 15, 9)
                    invoice = self.shipped((6, 15, 9, 1))
                    QuerySet(Shipment).filter(invoice=invoice).update(time=back.time)
                    self.assertLeft(NEW, invoice)
                else:
                    invoice = self.shipped((6, 15, 9))
                    back = self.loose(6, 15, 9, 1)
                    QuerySet(CustomerReturn).filter(pk=back.pk).update(time=Shipment.objects.get(invoice=invoice).time)
                    self.assertReview(debts.LOOSE_RETURN, invoice=invoice)
                CustomerReturn.objects.get(pk=back.pk).delete()

    def test_return_moved_to_a_later_date_is_checked_again(self):
        back = self.loose(2)
        invoice = self.shipped((6,))
        self.assertLeft(NEW, invoice)
        doc = CustomerReturn.objects.get(pk=back.pk)
        with doc.editing():
            doc.date = doc.date.replace(month=7)
            doc.save()
        self.assertReview(debts.LOOSE_RETURN, invoice=invoice)

    def test_service_return_is_never_excluded(self):
        """У возврата одних услуг программа порядок не проверяет — доказательства нет. Есть хоть один товар — есть."""
        service = self.service()
        back = self.loose(2, products=[service])
        invoice = self.shipped((6,))
        self.assertReview(debts.LOOSE_RETURN, invoice=invoice)
        CustomerReturn.objects.get(pk=back.pk).delete()
        self.loose(2, products=[service, self.product])
        self.assertLeft(NEW, invoice)

    def test_draft_shipment_is_not_compared(self):
        """Ранняя отгрузка снята с проведения — товара по ней нет."""
        self.loose(6)
        invoice = self.shipped((5,), (7,))
        self.assertReview(debts.LOOSE_RETURN, invoice=invoice)
        Shipment.objects.get(invoice=invoice, date__month=5).unpost()
        self.assertLeft(NEW, invoice)

    def test_invoices_of_one_list_are_compared_with_their_own_shipments(self):
        self.loose(5)
        before, after, unshipped = self.shipped((4,)), self.shipped((6,)), self.bill()
        found = debts.invoice_debt(Invoice.objects.filter(customer=self.buyer))
        self.assertEqual({pk: debt.reasons for pk, debt in found.items()},
                         {before.pk: (debts.LOOSE_RETURN,), after.pk: (), unshipped.pk: ()})

    def test_returns_of_different_buyers_are_not_mixed(self):
        """Общий расчёт: у одного покупателя и организации возврат до отгрузки, у другого — после."""
        other, expected = self.party("Второй вымышленный покупатель"), {}
        for buyer, org, month in ((other, self.org_a, 2), (self.buyer, self.org_a, 7), (self.buyer, self.org_b, 2)):
            with at(month):
                self.customer_return(buyer, 300, org=org)
            with at(6):
                invoice = self.overdue_invoice(1000, cp=buyer, org=org)
                self.ship_invoice(invoice=invoice)
            expected[invoice.pk] = (debts.LOOSE_RETURN,) if month == 7 else ()
        found = debts.invoice_debt(Invoice.objects.filter(pk__in=expected))
        self.assertEqual({pk: debt.reasons for pk, debt in found.items()}, expected)

    def test_number_of_queries_does_not_depend_on_the_number_of_documents(self):
        self.fix(1)
        self.loose(5)
        self.shipped((6,))
        counts = []
        for _ in range(2):
            with CaptureQueriesContext(connection) as queries:
                debts.invoice_debt(Invoice.objects.filter(customer=self.buyer).prefetch_related("lines"))
            counts.append(len(queries))
            for month in (4, 6, 7):
                self.loose(month, 20)
                self.shipped((month,), (month, 16))
        self.assertEqual(counts[0], counts[1])
