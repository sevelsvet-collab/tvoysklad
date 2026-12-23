"""Правила бухгалтерской диагностики: на каждое — ошибка, законный пограничный случай и точное число.

Каждый тест сравнивает ВСЕ результаты прогона с ожидаемыми, а не только «свою» проверку: лишняя находка
у законного документа — такая же ошибка диагностики, как и пропуск.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from apps.catalog.models import Product
from apps.core.constants import line_total
from apps.core.models import Organization
from apps.finance import refunds, services
from apps.finance.models import Payment, RefundAllocation, SettlementCorrection
from apps.inventory import return_limits
from apps.partners.models import BankAccount, ContractTemplate, Counterparty
from apps.sales.models import Invoice, Shipment
from apps.tasks.models import Task

from .accounting.registry import CHECKS, INFO, NOT_DONE
from .accounting.runner import run
from .accounting.testing import DAY, Data, change, raw
from .accounting.world import KINDS, Line, lines_of, total_of

D = Decimal
QUIET = {check.id for check in CHECKS if check.category == INFO}


class NoGuard:
    """Вместо защиты: в этих тестах проверяются правила, запись — в tests_accounting_guard."""

    queries = 0


class RulesTestCase(TestCase):
    maxDiff = None

    def setUp(self):
        self.data = Data()

    def analyse(self, **options):
        outcome = run(NoGuard(), **options)
        self.assertEqual(outcome.failures, {})
        return outcome.collector

    def assertFound(self, collector=None, **expected):
        """expected: D_TAX_02=число случаев — все находки, кроме наблюдений."""
        found = (collector or self.analyse()).found
        actual = {key.replace("-", "_"): item.cases for key, item in found.items() if item.cases and key not in QUIET}
        for key in QUIET & {key.replace("_", "-") for key in expected}:
            actual[key.replace("-", "_")] = found[key].cases
        # Следуют из самой оплаты или ставки: об этом — отдельные тесты
        for key in ("D_PRINT_05", "D_PRINT_10", "D_PAY_12"):
            if key not in expected:
                actual.pop(key, None)
        self.assertEqual(actual, expected)

    def ids(self, collector, check_id, kind):
        return collector.found[check_id].objects.get(kind, set())


class CleanTests(RulesTestCase):
    def test_empty_database(self):
        for model in (BankAccount, Counterparty, Product, Organization):
            model.objects.all().delete()
        collector = self.analyse()
        self.assertEqual({key: item.cases for key, item in collector.found.items() if item.cases}, {})

    def test_ordinary_documents_are_not_reported(self):
        d = self.data
        invoice = d.invoice((d.goods, 2, 100), (d.service, 1, "50.50"))
        d.payment("250.50", invoice)
        d.shipment((d.goods, 2, 100), (d.service, 1, "50.50"), invoice=invoice)
        d.document("receipt", (d.goods, 10, 60))
        d.shipment()
        d.invoice(posted=False)
        collector = self.analyse()
        self.assertFound(collector, D_PRINT_06=1)
        checked = {key: collector.found[key].checked for key in ("D-PRINT-01", "D-PRINT-03", "D-PAY-08", "D-LINK-05")}
        self.assertEqual(checked, {"D-PRINT-01": 2, "D-PRINT-03": 1, "D-PAY-08": 1, "D-LINK-05": 1})
        self.assertEqual(collector.population["shipment"], {"всего": 2, "проведено": 2})
        self.assertEqual(collector.population["invoice"], {"всего": 2, "проведено": 1})

    def test_portions_do_not_change_the_result(self):
        """Порция в один документ и вся база сразу дают одно и то же."""
        d = self.data
        for number in range(1, 8):
            invoice = d.invoice((d.goods, number, "10.05"), (d.goods, 1, "3.33", "7.123"))
            d.payment(number * 5, invoice)
            d.shipment((d.goods, number + number % 2, "10.05"), invoice=invoice)
        whole, small = self.analyse(chunk=500, with_ids=True), self.analyse(chunk=1, with_ids=True)
        for check in CHECKS:
            for name in ("checked", "cases", "objects", "details"):
                self.assertEqual(getattr(whole.found[check.id], name), getattr(small.found[check.id], name), check.id)
        self.assertEqual(whole.population_ids, small.population_ids)
        self.assertEqual(whole.rates, small.rates)


class TaxTests(RulesTestCase):
    def test_rate_of_a_non_payer(self):
        """Старая ставка у организации без НДС — повод показать бухгалтеру; у плательщика — нет."""
        d = self.data
        old = d.invoice((d.goods, 1, 120, 0, "20"), (d.goods, 1, 110, 0, "10"), (d.goods, 1, 100))
        draft = d.shipment((d.goods, 1, 120, 0, "20"), posted=False)
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        d.invoice((d.goods, 1, 120, 0, "20"), org=payer)
        collector = self.analyse()
        self.assertFound(collector, D_TAX_01=3, D_TAX_02=2, D_TAX_08=1)
        self.assertEqual(self.ids(collector, "D-TAX-02", "invoice"), {old.pk})
        self.assertEqual(self.ids(collector, "D-TAX-02", "shipment"), {draft.pk})
        self.assertEqual(collector.found["D-TAX-02"].details, {"в проведённых": 1, "в черновиках": 1,
                                                                "строк со ставкой": 3})
        self.assertEqual(collector.rates["invoice", "20%", "строк"], 2)

    def test_payer_without_rate_does_not_charge(self):
        """charges_vat — признак плательщика и ставка вместе: при «Без НДС» по умолчанию НДС не выставляется."""
        d = self.data
        org = d.organization(vat_payer=True, default_vat_rate="none")
        d.invoice((d.goods, 1, 120, 0, "20"), org=org)
        self.assertFound(D_TAX_02=1)

    def test_new_main_rate_starts_in_2026(self):
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        for day in ("2025-12-31", "2026-01-01"):
            day = datetime.strptime(day, "%Y-%m-%d").date()
            for key in ("invoice", "receipt"):
                d.document(key, (d.goods, 1, 120, 0, "20"), org=payer, day=day)
            d.document("invoice", (d.goods, 1, 110, 0, "10"), org=payer, day=day)
        shipment = d.shipment((d.goods, 1, 120, 0, "20"), org=payer)
        d.give_back(shipment, (d.goods, 1, 120, 0, "20"), day=datetime(2026, 2, 1).date())     # возврат хранит ставку
        self.assertFound(D_TAX_03=2)

    def test_zero_rate_is_not_no_vat(self):
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="0")
        d.invoice((d.goods, 1, 100, 0, "0"), org=payer)
        d.invoice((d.goods, 1, 100), org=payer)
        d.invoice((d.goods, 1, 100, 0, "0"), (d.goods, 1, 120, 0, "20"), org=payer)       # налог есть — форма права
        self.assertFound(D_TAX_04=2, D_PRINT_07=1)

    def test_unknown_rate(self):
        d = self.data
        d.invoice((d.goods, 1, 100, 0, ""), (d.goods, 1, 100, 0, "18"), (d.goods, 1, 100))
        d.product(vat_rate="22")
        self.assertFound(D_TAX_05=3)

    def test_product_rates(self):
        d = self.data
        d.product(vat_rate="20")
        self.assertFound(D_TAX_06=1)
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        self.assertEqual(self.analyse().found["D-TAX-06"].cases, 0)
        change(payer, is_active=False)
        self.assertEqual(self.analyse().found["D-TAX-06"].cases, 1)

    def test_import_batch(self):
        """Десять карточек за минуту — похоже на импорт; девять — нет. Карточки с другой ставкой не в счёт."""
        d = self.data
        moment = timezone.make_aware(datetime(2025, 3, 3, 10, 15, 5))
        batch = [d.product(vat_rate="20") for _ in range(7)] + [d.product() for _ in range(3)]
        other = [d.product(vat_rate="20") for _ in range(9)]
        for index, product in enumerate(batch):
            change(product, created_at=moment + timedelta(seconds=index))
        for product in other:
            change(product, created_at=moment + timedelta(hours=1))
        collector = self.analyse()
        self.assertFound(collector, D_TAX_07=7)
        self.assertEqual(self.ids(collector, "D-TAX-07", "product"), {product.pk for product in batch[:7]})

    def test_rate_differs_from_basis(self):
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        invoice = d.invoice((d.goods, 2, 120, 0, "20"), org=payer)
        d.shipment((d.goods, 1, 120, 0, "20"), invoice=invoice, org=payer)
        wrong = d.shipment((d.goods, 1, 120), invoice=invoice, org=payer)
        source = d.shipment((d.goods, 3, 120, 0, "20"), (d.service, 1, 100), org=payer)
        d.give_back(source, (d.goods, 1, 120, 0, "20"))
        lost = d.give_back(source, (d.goods, 1, 120))
        collector = self.analyse()
        self.assertEqual(collector.found["D-TAX-09"].cases, 2)
        self.assertEqual(self.ids(collector, "D-TAX-09", "shipment"), {wrong.pk})
        self.assertEqual(self.ids(collector, "D-TAX-09", "customer_return"), {lost.pk})

    def test_return_rate_uses_its_own_line(self):
        """Один товар с двумя ставками: возврат сравнивается со своей строкой отгрузки, если она записана."""
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        source = d.shipment((d.goods, 1, 120, 0, "20"), (d.goods, 1, 110, 0, "10"), org=payer)
        known = dict(product=d.goods, quantity=1, price=110, vat_rate="20", shipment_line=source.rows[1])
        d.give_back(source, known)
        d.give_back(source, (d.goods, 1, 110, 0, "20"))        # строка не записана: подходит любая ставка товара
        self.assertEqual(self.analyse().found["D-TAX-09"].cases, 1)

    def test_lost_rate_cannot_be_proved(self):
        d = self.data
        d.invoice()
        self.assertFound()                                     # НДС не выставляла никогда — вопроса нет
        d.shipment((d.goods, 1, 120, 0, "20"))
        d.invoice((d.goods, 1, 0, 0, "none"), posted=False)
        d.invoice(posted=False)
        collector = self.analyse()
        self.assertEqual(collector.found["D-TAX-10"].cases, 3)
        self.assertEqual(collector.found["D-TAX-10"].checked, 4)

    def test_zero_rate_does_not_make_a_payer(self):
        d = self.data
        d.invoice((d.goods, 1, 100, 0, "0"))
        d.invoice()
        self.assertFound(D_TAX_02=1, D_TAX_04=1, D_PRINT_07=1)     # ставка 0 % у неплательщика


class AmountTests(RulesTestCase):
    def test_formula_matches_the_program(self):
        for quantity, price, discount in (("1.005", "9.99", "0"), ("3", "33.33", "12.345"), ("0.001", "0.01", "0"),
                                          ("1", "0.005", "0"), ("-2", "10.01", "150")):
            line = Line(1, D(quantity), D(price), D(discount), "none")
            self.assertEqual(line.total, line_total(line.quantity, line.price, line.discount))
            self.assertEqual(line.total, line.exact.quantize(D("0.01")))

    def test_impossible_values(self):
        d = self.data
        d.invoice((d.goods, 0, 100), (d.goods, -1, 100), (d.goods, 3, 100))
        d.invoice((d.goods, 1, -5), (d.goods, 1, 100))
        d.invoice((d.goods, 1, 100, "100.001"), (d.goods, 1, 100, "-0.1"), (d.goods, 5, 100))
        self.assertFound(D_CALC_01=2, D_CALC_02=1, D_CALC_03=2, D_CALC_06=1, D_PRINT_04=1)

    def test_border_values_are_legal(self):
        d = self.data
        d.invoice((d.goods, "0.001", 100000), (d.goods, 1, 0), (d.goods, 1, 100, 100))
        d.document("customer_return", (d.goods, 1, 0), (d.goods, 1, 5))
        self.assertFound(D_PRINT_04=1, D_CALC_09=2)

    def test_free_lines(self):
        """Правило то же, что при проведении: новый счёт или отгрузка с такой строкой не проводятся. Возвраты и
        приёмки по нулевой цене законны; недопустимые значения — не бесплатные строки, о них D-CALC-01…03."""
        d = self.data
        invoice = d.invoice((d.goods, 1, 100), (d.goods, 1, 0), (d.goods, 1, 100, 100), (d.goods, "0.001", 1))
        draft = d.shipment((d.goods, 2, 0), posted=False)
        d.invoice((d.goods, -1, 0), (d.goods, 5, 100))
        d.document("receipt", (d.goods, 1, 0))
        collector = self.analyse()
        self.assertFound(collector, D_CALC_01=1, D_CALC_08=1, D_CALC_09=4, D_PRINT_04=1)
        found = collector.found["D-CALC-09"]
        self.assertEqual(found.objects, {"invoice": {invoice.pk}, "shipment": {draft.pk}})
        self.assertEqual(found.details, {"в проведённых": 3, "в черновиках": 1})
        self.assertEqual(found.checked, 7)

    def test_half_kopeck_is_not_an_error(self):
        """0,125 → 0,12 сейчас и 0,13 по предложению: отдельное наблюдение, не ошибка."""
        d = self.data
        d.invoice((d.goods, "0.5", "0.25"))
        d.invoice((d.goods, "0.5", "0.27"))                    # 0,135 → 0,14 в обоих случаях
        collector = self.analyse()
        self.assertFound(collector, D_CALC_04=1, D_CALC_05=1)
        self.assertEqual(collector.found["D-CALC-04"].details, {"на 1 коп.": 1})

    def test_page_total_differs(self):
        d = self.data
        d.invoice(*[(d.goods, "0.333", "0.10")] * 3)           # сервер 0,03 × 3 = 0,09; страница 0,0999 → 0,10
        d.invoice(*[(d.goods, 1, "0.10")] * 3)
        collector = self.analyse()
        self.assertEqual((collector.found["D-CALC-05"].cases, collector.found["D-CALC-04"].cases), (1, 0))

    def test_discount_in_roubles_leaves_three_digits(self):
        d = self.data
        d.shipment((d.goods, 1, 300, "33.333"), (d.goods, 1, 300, "33.330"), (d.goods, 1, 300, "10"))
        collector = self.analyse()
        self.assertFound(collector, D_CALC_06=1)
        self.assertEqual(collector.found["D-CALC-06"].checked, 3)

    def test_return_in_parts_leaves_kopecks(self):
        """Правило аудита P2-3: 3 × 33,33 со скидкой возвращены по одной штуке."""
        d = self.data
        shipment = d.shipment((d.goods, 3, "33.33", "5"))                          # 94,99
        for _ in range(3):
            d.give_back(shipment, (d.goods, 1, "33.33", "5"))                      # 31,66 × 3 = 94,98
        whole = d.shipment((d.goods, 3, "33.33", "5"))
        d.give_back(whole, (d.goods, 3, "33.33", "5"))
        part = d.shipment((d.goods, 3, "33.33", "5"))
        d.give_back(part, (d.goods, 1, "33.33", "5"))
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-CALC-07", "shipment"), {shipment.pk})
        self.assertEqual(collector.found["D-CALC-07"].checked, 2)

    def test_empty_and_zero_documents(self):
        d = self.data
        empty = d.document("shipment")
        d.document("shipment", posted=False)
        d.shipment((d.goods, 1, 0))
        collector = self.analyse()
        self.assertFound(collector, D_LINK_04=1, D_CALC_08=1, D_CALC_09=1)
        self.assertEqual(self.ids(collector, "D-LINK-04", "shipment"), {empty.pk})


class PaymentTests(RulesTestCase):
    def test_paid_amount(self):
        d = self.data
        right, wrong = d.invoice(), d.invoice()
        for invoice in (right, wrong):
            d.payment(50, invoice)
            d.payment(150, invoice, posted=False)
        change(wrong, paid_amount=200)
        self.assertFound(D_PAY_01=1, D_PAY_03=1)
        self.assertEqual([row[0].pk for row in services.paid_amount_differences()], [wrong.pk])

    def test_partial_full_and_overpaid(self):
        d = self.data
        for amount in (None, "0.01", "199.99", "200", "200.01"):
            invoice = d.invoice()
            if amount:
                d.payment(amount, invoice)
        collector = self.analyse()
        self.assertFound(collector, D_PAY_03=2, D_PAY_04=1, D_PRINT_05=2, D_PRINT_06=2, D_REF_09=2)
        self.assertEqual(collector.found["D-PRINT-06"].details, {"оплачен полностью": 1, "переплачен": 1})
        self.assertEqual(collector.found["D-REF-09"].checked, 4)

    def test_paid_invoice_with_fraction_is_not_listed_as_overdue(self):
        """Аудит P2-2: 0,333 × 100,01 = 33,30333, оплачено 33,30. Прежний отбор оставлял такой счёт
        в «Просроченных»; проверка следит, чтобы дефект не вернулся."""
        d = self.data
        paid = d.invoice((d.goods, "0.333", "100.01"), due_date=DAY)
        d.payment("33.30", paid)
        debt = d.invoice((d.goods, "0.333", "100.01"), due_date=DAY)
        d.payment("33.29", debt)
        found = self.analyse().found["D-PAY-02"]
        self.assertEqual((found.checked, found.cases), (1, 0))                  # в списке только должник
        with mock.patch("apps.reports.accounting.invoices.past_due",
                        lambda: (list(Invoice.objects.filter(pk__in=[paid.pk, debt.pk])), [])):
            collector = self.analyse()                                          # отбор прежней версии
        self.assertEqual(self.ids(collector, "D-PAY-02", "invoice"), {paid.pk})
        self.assertEqual((collector.found["D-PAY-02"].checked, collector.found["D-PAY-02"].cases), (2, 1))

    def test_wrong_links(self):
        """Те же платежи, что находит services.incompatible_payments (check_payments)."""
        d = self.data
        other_org, other_party = d.organization(), d.party()
        d.payment(200, d.invoice())
        bad = [
            d.payment(1, d.invoice(), org=other_org),
            d.payment(1, d.invoice(), party=other_party),
            d.payment(1, d.invoice(), kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_CUSTOMER_REFUND),
            d.payment(1, account=d.account(other_org)),
            d.payment(1, d.invoice(), settlement_purpose=Payment.PURPOSE_UNALLOCATED),
            d.payment(1, party=d.supplier, posted=False),
        ]
        collector = self.analyse()
        program = {payment.pk for payment, _ in services.incompatible_payments()}
        self.assertEqual(self.ids(collector, "D-PAY-05", "payment"), program)
        self.assertLessEqual({payment.pk for payment in bad[:4]}, program)

    def test_invalid_amounts(self):
        d = self.data
        bad = [d.payment(-1), d.payment(-1, posted=False), d.payment(0)]
        d.payment(0, posted=False)
        d.payment("0.01")
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PAY-13", "payment"), {payment.pk for payment in bad})
        self.assertEqual({payment.pk for payment in services.invalid_amounts()}, {payment.pk for payment in bad})

    def test_draft_invoice_with_payments(self):
        d = self.data
        d.payment(10, d.invoice(posted=False))
        d.payment(10, d.invoice(posted=False), posted=False)
        d.invoice(posted=False)
        self.assertFound(D_PAY_06=1, D_PAY_07=1)

    def test_protection_of_linked_invoices(self):
        """WH-01: программа не удалит счёт, пока с ним связан платёж или отгрузка, хотя бы черновик. Проверка
        спрашивает саму защиту: перестала видеть платежи или отгрузки — это ошибка программы."""
        d = self.data
        paid, planned, shipped = d.invoice(), d.invoice(), d.invoice()
        d.payment(200, paid)
        d.payment(200, planned, posted=False)
        d.shipment(invoice=shipped)
        d.invoice()
        collector = self.analyse()
        self.assertEqual([(collector.found[key].checked, collector.found[key].cases) for key in ("D-PAY-08", "D-LINK-05")],
                         [(2, 0), (1, 0)])
        for invoice in (paid, planned, shipped):
            with self.assertRaises(ProtectedError):
                invoice.delete()
        with mock.patch("apps.sales.invoice_links.linked", lambda ids: []):
            collector = self.analyse()
        self.assertFound(collector, D_PAY_08=2, D_LINK_05=1, D_PRINT_06=1)
        self.assertEqual(self.ids(collector, "D-PAY-08", "invoice"), {paid.pk, planned.pk})
        self.assertEqual(collector.found["D-PAY-08"].details, {"с проведёнными платежами": 1, "только с черновиками": 1})
        self.assertEqual(self.ids(collector, "D-LINK-05", "invoice"), {shipped.pk})

    def test_payment_without_invoice(self):
        """Четыре разных случая: доказанная потеря, подозрение, неизвестность, обычный платёж."""
        d = self.data
        proved = d.payment(200, d.invoice())
        d.refund(50, (proved, 50))
        change(proved, invoice=None)
        gone = d.payment(10, purpose="Оплата по счёту № СЕКРЕТ-77 от 01.02.2025")
        alive = d.invoice()
        present = d.payment(10, purpose=f"Оплата по счёту № {alive.number} от {alive.date:%d.%m.%Y}, частично")
        unknown = [d.payment(10), d.payment(10, purpose="Оплата по счёту № 5 от 99.99.2025"),
                   d.payment(10, purpose="Оплата по счёту № 5")]
        ordinary = d.payment(10, party=d.supplier, settlement_purpose=Payment.PURPOSE_SUPPLIER_REFUND)
        d.payment(10, d.invoice())
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PAY-10", "payment"), {proved.pk})
        self.assertEqual(self.ids(collector, "D-PAY-11", "payment"), {gone.pk, present.pk})
        self.assertEqual(collector.found["D-PAY-11"].details, {"счёт с таким номером и датой есть": 1,
                                                                "счёта с таким номером и датой нет": 1})
        self.assertEqual(self.ids(collector, "D-PAY-12", "payment"), {payment.pk for payment in unknown})
        self.assertEqual(self.ids(collector, "D-PAY-09", "payment"), {ordinary.pk})
        self.assertEqual(collector.found["D-PAY-12"].checked, 7)


class RefundTests(RulesTestCase):
    def test_allocated_and_not(self):
        """Распределённый, старый нераспределённый, распределённый частично; черновик не считается."""
        d = self.data
        first, second = d.payment(100, d.invoice()), d.payment(100, d.invoice())
        d.refund(150, (first, 100), (second, 50))
        old = d.refund(30, old=True, party=d.party())
        part_source = d.payment(100, d.invoice(party=d.party()))
        part = d.refund(40, (part_source, 10), old=True, party=part_source.counterparty)
        d.refund(5, posted=False)
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-REF-02", "payment"), {old.pk})
        self.assertEqual(self.ids(collector, "D-REF-03", "payment"), {part.pk})
        self.assertEqual(collector.found["D-REF-01"].cases, 3)
        self.assertEqual(collector.found["D-REF-04"].cases, 0)
        self.assertEqual(collector.found["D-REF-05"].details, {"по нескольким оплатам": 1, "возвращена часть оплаты": 2})
        self.assertEqual({payment.pk for payment, *_ in refunds.unresolved()}, {old.pk, part.pk})

    def test_broken_allocation(self):
        """Каждое нарушение refunds.problems() получает пояснение без данных: новый текст там — упадёт здесь."""
        d = self.data
        over = d.payment(100, d.invoice())
        d.refund(150, (over, 150))
        draft = d.payment(100, d.invoice(), posted=False)
        d.refund(10, (draft, 10))
        moved = d.payment(100, d.invoice())
        d.refund(10, (moved, 10))
        change(moved, invoice=d.invoice())
        foreign = d.payment(100, d.invoice(party=d.party()))
        d.refund(10, (foreign, 10))
        d.refund(10, (d.payment(100, org=d.organization()), 10))
        d.refund(10, (d.payment(100, settlement_purpose=Payment.PURPOSE_UNALLOCATED), 10))
        d.refund(5, (d.payment(100), 10))
        new = d.refund(30)
        ordinary = d.payment(7)
        raw(RefundAllocation, refund=ordinary, source=d.payment(100), amount=D(7))
        collector = self.analyse()
        found = collector.found["D-REF-04"]
        self.assertEqual(found.cases, len(refunds.problems()))
        self.assertNotIn("другое нарушение", found.details)
        self.assertGreaterEqual(set(found.details), {
            "возвращено больше оплаты", "исходная оплата не проведена", "у исходной оплаты сменился счёт",
            "другой контрагент", "другая организация", "исходный платёж — не оплата покупателя",
            "распределено больше возврата", "распределена не вся сумма", "распределение не у возврата"})
        self.assertIn(new.pk, self.ids(collector, "D-REF-02", "payment"))

    def test_debt_is_known(self):
        d = self.data
        invoice = d.invoice()
        paid = d.payment(200, invoice)
        self.assertEqual(self.analyse().found["D-REF-06"].cases, 0)
        self.assertEqual(self.ids(self.analyse(), "D-PRINT-06", "invoice"), {invoice.pk})
        d.give_back(d.shipment(invoice=invoice), (d.goods, "0.5", 100))
        d.refund(50, (paid, 50))                                    # товар на 50 ₽ вернули, деньги за него — тоже
        collector = self.analyse()
        self.assertEqual(collector.found["D-REF-06"].cases, 0)
        self.assertEqual(self.ids(collector, "D-REF-07", "invoice"), {invoice.pk})
        self.assertEqual(self.ids(collector, "D-PRINT-06", "invoice"), {invoice.pk})
        self.assertEqual(collector.found["D-PRINT-06"].details, {"товар возвращён или заказ отменён": 1})
        self.assertEqual(collector.found["D-REF-11"].details, {"задолженности больше нет": 1,
                                                              "раньше QR-код и платёж из счёта называли разные суммы": 1})

    def test_debt_is_unknown(self):
        """Причины не печатать QR-код с суммой наугад. Такой счёт не попадает и в D-PRINT-05/06."""
        d = self.data
        cases = {}

        def invoice(reason, paid=100, lines=None):
            document = d.invoice(*(lines or []), party=d.party())
            cases[reason] = document
            return document, d.payment(paid, document) if paid else None

        document, _ = invoice("возврат покупателю без полной исходной оплаты")
        d.refund(10, old=True, party=document.customer)
        document, _ = invoice("исходящий платёж покупателю без назначения")
        d.payment(10, kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_UNALLOCATED, party=document.customer)
        document, _ = invoice("по счёту проведён чужой платёж", 0)
        d.payment(10, document, party=d.customer)
        document, payment = invoice("возвращено больше, чем получено")
        d.refund(150, (payment, 150))
        invoice("сумма счёта не больше нуля", 10, [(d.goods, 1, 0)])
        document, payment = invoice("деньги возвращены, основание возврата не видно")
        d.refund(50, (payment, 50))
        document, _ = invoice("часть товара возвращена, счёт отгружен не полностью")
        d.give_back(d.shipment((d.goods, 1, 100), invoice=document), (d.goods, "0.5", 100))
        document, _ = invoice("возврат товара без указанной отгрузки")
        d.shipment(invoice=document)
        d.give_back_loose(document.customer, (d.goods, 1, 100))
        document, _ = invoice("корректировка в пользу покупателя, не связанная со счётом")
        raw(SettlementCorrection, number="СЕКРЕТ-К", organization=d.org, counterparty=document.customer, amount=5,
            direction=SettlementCorrection.DIR_WE_OWE, side=SettlementCorrection.SIDE_SALES, status="posted")
        document, _ = invoice("заказ отменён, расчёты по счёту не закрыты")
        change(d.order(document), status="cancelled")
        invoice(None)                                              # обычная частичная оплата
        d.invoice((d.goods, 1, 0))                                 # платить нечего, и денег не было
        d.invoice((d.goods, 1, 0), posted=False)                   # черновик не печатают
        collector = self.analyse()
        found = collector.found["D-REF-06"]
        self.assertEqual(found.objects["invoice"], {document.pk for reason, document in cases.items() if reason})
        self.assertEqual(found.details, {reason: 1 for reason in cases if reason})
        self.assertEqual(self.ids(collector, "D-PRINT-05", "invoice"), {cases[None].pk})
        self.assertEqual(self.ids(collector, "D-PRINT-11", "invoice"), found.objects["invoice"])

    def test_old_operations_and_a_new_invoice(self):
        """Возврат товара, который старше отгрузок счёта, — не причина. Корректировка — причина при любой давности."""
        d = self.data
        invoices = [d.invoice(party=d.party()) for _ in range(3)]
        for invoice in invoices:
            d.give_back_loose(invoice.customer, (d.goods, 1, 100))
        before, after, corrected = invoices
        d.shipment(invoice=before)
        for invoice in (after, corrected):
            d.shipment(invoice=invoice, day=DAY + timedelta(days=30))
        raw(SettlementCorrection, number="СЕКРЕТ-К", organization=d.org, counterparty=corrected.customer, amount=5,
            date=DAY - timedelta(days=300), direction=SettlementCorrection.DIR_WE_OWE,
            side=SettlementCorrection.SIDE_SALES, status="posted")
        found = self.analyse().found["D-REF-06"]
        self.assertEqual(found.objects["invoice"], {before.pk, corrected.pk})
        self.assertEqual(found.details, {"возврат товара без указанной отгрузки": 1,
                                         "корректировка в пользу покупателя, не связанная со счётом": 1})

    def test_term_has_passed_but_the_debt_is_unknown(self):
        d = self.data
        plain, unclear, paid = (d.invoice(party=d.party(), due_date=DAY) for _ in range(3))
        d.payment(200, paid)
        d.refund(200, (d.payment(200, unclear), 200))
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PAY-14", "invoice"), {unclear.pk})
        self.assertEqual((collector.found["D-PAY-14"].checked, collector.found["D-PAY-02"].checked), (2, 1))     # + plain

    def test_changed_remainder(self):
        """Где сумма к оплате после обновления станет другой. Обычные счета сюда не попадают."""
        d = self.data
        plain, paid, over = (d.invoice(party=d.party()) for _ in range(3))
        d.payment(200, paid)
        d.payment(250, over)
        d.payment(50, plain)
        less, refunded, cancelled = (d.invoice(party=d.party()) for _ in range(3))
        d.give_back(d.shipment(invoice=less), (d.goods, 1, 100))                    # осталось 100, а не 200
        d.refund(200, (d.payment(200, refunded), 200))
        change(d.order(cancelled), status="cancelled")
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-REF-11", "invoice"), {less.pk, refunded.pk, cancelled.pk})
        self.assertEqual(collector.found["D-REF-11"].details, {
            "остаток другой": 1, "теперь требуется сверка": 1, "задолженности больше нет": 1,
            "раньше QR-код и платёж из счёта называли разные суммы": 1})

    def test_uncertainty_stays_with_its_customer(self):
        """Непонятный возврат одного покупателя не делает неизвестным долг другого и другой организации."""
        d = self.data
        d.invoice()
        d.invoice(org=d.organization(), party=(other := d.party()))
        d.refund(10, old=True, party=other)
        self.assertEqual(self.analyse().found["D-REF-06"].cases, 0)

    def test_money_without_purpose(self):
        d = self.data
        unclear = d.payment(10, kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_UNALLOCATED)
        d.payment(10, kind=Payment.KIND_OUT, settlement_purpose=Payment.PURPOSE_UNALLOCATED, party=d.supplier)
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-REF-08", "payment"), {unclear.pk})
        self.assertEqual(collector.found["D-REF-08"].checked, 2)

    def test_goods_and_money_returns_are_separate(self):
        d = self.data
        goods, money, both, unpaid = (d.invoice() for _ in range(4))
        payments = {invoice.pk: d.payment(200, invoice) for invoice in (goods, money, both)}
        for invoice in (goods, both, unpaid):
            d.give_back(d.shipment(invoice=invoice), (d.goods, 1, 100))
        for invoice in (money, both):
            d.refund(100, (payments[invoice.pk], 100))
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-REF-10", "invoice"), {goods.pk, money.pk})
        self.assertEqual(collector.found["D-REF-10"].details, {"товар вернули, деньги нет": 1,
                                                                "деньги вернули, товар нет": 1})
        self.assertEqual(collector.found["D-REF-10"].checked, 3)


class ShipmentTests(RulesTestCase):
    def test_parts_are_legal(self):
        """Три законные части, вторая — раньше первой по времени: ни риска, ни ошибки."""
        d = self.data
        invoice = d.invoice((d.goods, 10, 100), (d.service, 1, 50))
        for lines in ([(d.goods, 3, 100)], [(d.goods, 3, 100), (d.service, 1, 50)], [(d.goods, 4, 100)]):
            d.shipment(*lines, invoice=invoice)
        partial = d.invoice((d.goods, 10, 100))
        d.shipment((d.goods, 3, 100), invoice=partial)
        d.shipment((d.goods, 7, 100), invoice=partial, posted=False)
        collector = self.analyse()
        self.assertFound(collector, D_SHIP_01=1, D_SHIP_02=1)
        self.assertEqual(self.ids(collector, "D-SHIP-02", "invoice"), {partial.pk})

    def test_excess(self):
        d = self.data
        invoice = d.invoice((d.goods, 3, 100), (d.goods, 2, 90), (d.service, 1, 50))      # товара всего 5
        d.shipment((d.goods, 3, 100), (d.goods, 2, 90), (d.service, 1, 50), invoice=invoice)
        self.assertFound()
        d.shipment((d.goods, 1, 100), (d.service, 1, 50), invoice=invoice)
        collector = self.analyse()
        self.assertFound(collector, D_SHIP_04=2)
        self.assertEqual(self.ids(collector, "D-SHIP-04", "invoice"), {invoice.pk})

    def test_returned_goods_may_be_shipped_again(self):
        d = self.data
        invoice = d.invoice()
        first = d.shipment(invoice=invoice)
        d.give_back(first, (d.goods, 2, 100))
        d.shipment(invoice=invoice)
        self.assertFound()
        d.shipment((d.goods, 1, 100), invoice=invoice)
        self.assertFound(D_SHIP_04=1)

    def test_draft_return_does_not_count(self):
        d = self.data
        invoice = d.invoice()
        d.give_back(d.shipment(invoice=invoice), (d.goods, 2, 100), posted=False)
        d.shipment(invoice=invoice)
        self.assertFound(D_SHIP_04=1)

    def test_drafts_that_would_exceed(self):
        d = self.data
        repeated = d.invoice()
        d.shipment(invoice=repeated)
        d.shipment(invoice=repeated, posted=False)
        two = d.invoice()
        d.shipment((d.goods, 1, 100), invoice=two, posted=False)
        d.shipment((d.goods, 1, 100), invoice=two, posted=False)
        collector = self.analyse()
        self.assertFound(collector, D_SHIP_05=1, D_SHIP_03=1)
        self.assertEqual(self.ids(collector, "D-SHIP-05", "invoice"), {repeated.pk})
        self.assertEqual(self.ids(collector, "D-SHIP-03", "invoice"), {two.pk})

    def test_excess_is_reported_once(self):
        """Отгружено уже больше счёта: это D-SHIP-04, а не риск от черновика."""
        d = self.data
        invoice = d.invoice()
        d.shipment((d.goods, 3, 100), invoice=invoice)
        d.shipment((d.goods, 1, 100), invoice=invoice, posted=False)
        self.assertFound(D_SHIP_04=1)

    def test_other_goods(self):
        d = self.data
        d.shipment((d.goods, 2, 100), (d.service, 1, 10), invoice=d.invoice())
        self.assertFound(D_SHIP_06=1)

    def test_wrong_sides(self):
        d = self.data
        d.shipment(invoice=d.invoice(), org=d.organization())
        d.shipment(invoice=d.invoice(), party=d.party())
        d.shipment(invoice=d.invoice())
        collector = self.analyse()
        self.assertFound(collector, D_SHIP_07=2)
        self.assertEqual(collector.found["D-SHIP-07"].checked, 3)

    def test_other_terms(self):
        """Одна цена в счёте — расхождение; две разные — сравнить не с чем, если не подошла ни одна."""
        d = self.data
        single, several = d.invoice(), d.invoice((d.goods, 1, 100), (d.goods, 1, 90))
        d.shipment((d.goods, 1, 95), (d.goods, 1, 100, 5), invoice=single)
        d.shipment((d.goods, 1, 90), (d.goods, 1, 95), invoice=several)
        self.assertFound(D_SHIP_08=2, D_SHIP_09=1)

    def test_same_goods_twice(self):
        """Повтор — только одинаковые отгрузки одного дня, хотя бы одна из которых без счёта."""
        d = self.data
        twins = [d.shipment(), d.shipment(), d.shipment()]
        d.shipment(day=DAY + timedelta(days=1))                    # другой день
        d.shipment((d.goods, 1, 100))                              # другое количество
        d.shipment(party=d.party())                                # другой покупатель
        d.shipment(org=d.organization())
        d.shipment(posted=False)
        for _ in range(2):
            d.shipment((d.goods, 5, 7), invoice=d.invoice((d.goods, 5, 7)))        # две покупки по двум счетам
        collector = self.analyse()
        self.assertFound(collector, D_SHIP_10=2)
        self.assertEqual(self.ids(collector, "D-SHIP-10", "shipment"), {shipment.pk for shipment in twins})
        self.assertEqual(collector.found["D-SHIP-10"].details, {"групп одинаковых отгрузок": 1})

    def test_copy_without_invoice(self):
        """Та же отгрузка ещё раз, но уже без счёта: превышения счёта не видно, а повтор возможен."""
        d = self.data
        d.shipment(invoice=d.invoice())
        d.shipment()
        self.assertFound(D_SHIP_10=1)

    def test_serial_numbers_make_goods_different(self):
        d = self.data
        for serial in ("СЕКРЕТ-А", "СЕКРЕТ-Б"):
            d.shipment(dict(product=d.goods, quantity=1, price=100, vat_rate="none", serial_numbers=serial))
        self.assertFound()

    def test_draft_invoice(self):
        d = self.data
        d.shipment(invoice=d.invoice(posted=False))
        self.assertFound(D_SHIP_12=1)


class BankTests(RulesTestCase):
    BANK = "Реквизиты: [Банк контрагента], р/с [Расчётный счёт контрагента]"

    def test_accounts(self):
        d = self.data
        d.party(accounts=0)
        d.party(accounts=1)
        d.party(accounts=3, main=1)
        d.party(accounts=2, main=0)
        d.party(accounts=2, main=2)
        collector = self.analyse()
        self.assertFound(collector, D_BANK_02=1, D_BANK_03=1, D_BANK_04=1)
        self.assertEqual(collector.found["D-BANK-03"].checked, 7)

    def test_ambiguity_matches_the_printed_form(self):
        """Правило то же, что в torg12.counterparty_bank: неоднозначно — банк не печатается."""
        from apps.documents.torg12 import counterparty_bank
        from .accounting.world import World

        d = self.data
        for accounts, main in ((0, 0), (1, 0), (1, 1), (2, 0), (2, 1), (2, 2), (3, 2)):
            party = d.party(accounts=accounts, main=main)
            self.assertEqual(World().bank_unclear(party.pk), accounts > 0 and counterparty_bank(party) is None,
                             (accounts, main))

    def test_contract_with_ambiguous_account(self):
        """Договор, в котором банк не печатается, и договор без шаблона неоднозначными не считаются."""
        d = self.data
        unclear, clear = d.party(accounts=2), d.party(accounts=2, main=1)
        with_bank = d.template(self.BANK, kind=ContractTemplate.KIND_OTHER)
        without = d.template("Город: [Город]", kind=ContractTemplate.KIND_OTHER)
        supply = d.template()                                      # таблица реквизитов печатается всегда
        expected = {d.contract(with_bank, unclear).pk, d.contract(supply, unclear).pk}
        d.contract(without, unclear)
        d.contract(None, unclear)
        d.contract(with_bank, clear)
        d.contract(with_bank, d.party(accounts=1))
        collector = self.analyse()
        self.assertFound(collector, D_BANK_03=1, D_BANK_05=2, D_BANK_08=5)
        self.assertEqual(self.ids(collector, "D-BANK-05", "contract"), expected)
        self.assertEqual(collector.found["D-BANK-05"].checked, 5)

    def test_contract_does_not_guess_the_account(self):
        """D-BANK-05: неоднозначный счёт в договор не попадает, отмеченный основным — попадает."""
        from apps.partners.contracts import build_values

        d = self.data
        contract = d.contract(d.template(self.BANK), d.party(accounts=2))
        self.assertEqual(self.analyse().found["D-BANK-05"].cases, 1)
        self.assertEqual(build_values(contract)["Расчётный счёт контрагента"], "")
        second = contract.counterparty.bank_accounts.order_by("pk").last()
        change(second, is_default=True)
        self.assertEqual(self.analyse().found["D-BANK-05"].cases, 0)
        self.assertEqual(build_values(contract)["Расчётный счёт контрагента"], second.account)

    def test_gaps_are_those_of_the_card(self):
        """D-BANK-06 и предупреждение в карточке договора находят одни и те же договоры."""
        from apps.partners.requisites import contract_gaps

        d = self.data
        supply = d.template(kind=ContractTemplate.KIND_SUPPLY)
        parties = [d.party(), d.party(kpp=""), d.party(accounts=2), d.party(kpp="", kind=Counterparty.KIND_ENTREPRENEUR),
                   d.party(legal_address=""), d.party(ogrn="")]
        made = [d.contract(supply, party) for party in parties]
        expected = {contract.pk for contract in made
                    if any(side.missing for side in contract_gaps(supply, [], contract.organization, contract.counterparty))}
        self.assertTrue(expected)
        self.assertNotEqual(expected, {contract.pk for contract in made})
        self.assertEqual(self.ids(self.analyse(), "D-BANK-06", "contract"), expected)

    def test_missing_requisites(self):
        d = self.data
        supply = d.template(kind=ContractTemplate.KIND_SUPPLY)
        d.contract(supply)
        d.contract(supply, d.party(inn=""))
        d.contract(supply, d.party(accounts=0))
        d.contract(supply, d.party(director_name=""))
        d.contract(supply, d.party(director_name="", kind=Counterparty.KIND_ENTREPRENEUR))
        d.contract(supply, d.party(accounts=0, inn="", director_name="", kind=Counterparty.KIND_PERSON))
        d.contract(supply, org=d.organization(bank_name=""))
        d.contract(supply, org=None)
        collector = self.analyse()
        found = collector.found["D-BANK-06"]
        self.assertEqual(found.cases, 5)
        self.assertEqual(found.details, {"реквизиты контрагента": 3, "реквизиты организации": 1,
                                         "не выбрана организация": 1})

    def test_simplified_tax_statement(self):
        """Плашка [Ставка НДС] об упрощённой системе больше не говорит. Остались слова в шаблоне и условиях.
        Заключительный текст шаблона поставки не печатается: вместо него — таблица реквизитов."""
        d = self.data
        other = ContractTemplate.KIND_OTHER
        d.contract(d.template("Цена [Ставка НДС]", kind=other))
        d.contract(d.template("Цена [Ставка НДС]", kind=other), org=None)
        d.contract(d.template("Упрощать условия нельзя", "Код КУСНУ-1", kind=other))
        d.contract(d.template(kind=ContractTemplate.KIND_SUPPLY, outro="Поставщик применяет УСН"))
        self.assertEqual(self.analyse().found["D-BANK-07"].cases, 0)
        expected = {d.contract(d.template("НДС не облагается: применяется Упрощённая система", kind=other)).pk,
                    d.contract(d.template("упрощенной системы", kind=other), org=None).pk,
                    d.contract(d.template(kind=other, intro="Организация на УСН.")).pk,
                    d.contract(d.template(kind=other, outro="Поставщик применяет УСН")).pk}
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-BANK-07", "contract"), expected)
        self.assertEqual(collector.found["D-BANK-07"].details, {"договор без организации": 1})

    def test_organization_requisites(self):
        d = self.data
        d.organization(corr_account="")
        d.organization(bank_account="", is_active=False)
        collector = self.analyse()
        self.assertFound(collector, D_BANK_01=1)
        self.assertEqual(collector.found["D-BANK-01"].checked, 2)

    def test_changed_cards_are_only_a_hint(self):
        d = self.data
        contract = d.contract(d.template())
        change(contract.counterparty, updated_at=contract.created_at + timedelta(days=1))
        found = self.analyse().found["D-BANK-08"]
        self.assertEqual((found.cases, found.details), (1, {"карточку контрагента меняли после создания договора": 1}))


class PrintTests(RulesTestCase):
    def test_forms(self):
        """Черновики не печатают; у УПД со ставкой — статус 1 и его ограничения, без ставок — статус 2."""
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="20", stamp="organizations/stamps/x.png")
        taxed = d.shipment((d.goods, 1, 120, 0, "20"), (d.goods, 1, 100), org=payer)
        invoice = d.invoice((d.goods, 1, 100, 10))
        plain = d.shipment((d.goods, 1, 100, 10), invoice=invoice)
        act = d.shipment((d.service, 1, 100, 10))
        d.shipment((d.service, 1, 100, 10), posted=False)
        collector = self.analyse()
        self.assertFound(collector, D_TAX_01=1, D_TAX_08=1, D_PRINT_04=2, D_PRINT_09=1, D_PRINT_10=1)
        self.assertEqual([collector.found[key].checked for key in ("D-PRINT-01", "D-PRINT-03", "D-PRINT-10")], [2, 1, 3])
        self.assertEqual(self.ids(collector, "D-PRINT-10", "shipment"), {taxed.pk})
        self.assertEqual(collector.found["D-PRINT-04"].objects, {"invoice": {invoice.pk}, "shipment": {act.pk}})
        self.assertEqual(self.ids(collector, "D-PRINT-09", "shipment"), {taxed.pk})

    def test_upd_status_is_the_printed_one(self):
        """D-PRINT-01 — сторож: спрашивает правило самой формы (documents/closing.py)."""
        d = self.data
        plain = d.shipment()
        d.shipment((d.goods, 1, 120, 0, "0"))                      # 0 % — это НДС: статус 1 законен
        self.assertEqual(self.analyse().found["D-PRINT-01"].cases, 0)
        with mock.patch("apps.documents.closing.upd_status", lambda codes, org: "1"):
            collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PRINT-01", "shipment"), {plain.pk})
        self.assertEqual(collector.found["D-PRINT-01"].checked, 1)

    def test_payment_document_in_upd(self):
        """Строка 5 нужна, если аванс проведён не позже отгрузки, и только в УПД со статусом 1."""
        d = self.data
        payer = d.organization(vat_payer=True, default_vat_rate="20")
        rows = [(d.goods, 1, 120, 0, "20")]

        def shipped(day=None, posted=True, lines=rows, org=payer, with_invoice=True):
            invoice = d.invoice(*lines, org=org)
            if day is not None:
                d.payment(50, invoice, posted=posted, date=day)
            return d.shipment(*lines, org=org, invoice=invoice if with_invoice else None).pk

        expected = {shipped(DAY - timedelta(days=1)), shipped(DAY)}
        shipped(DAY + timedelta(days=1))                            # оплатили после отгрузки
        shipped(DAY, posted=False)
        shipped()
        shipped(DAY, with_invoice=False)
        shipped(DAY, lines=[(d.goods, 1, 120)], org=d.org)          # без НДС: статус 2, строки 5 нет
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PRINT-02", "shipment"), expected)
        self.assertEqual(collector.found["D-PRINT-02"].checked, 6)

    def test_act_without_signer(self):
        d = self.data
        act = [(d.service, 1, 100)]
        d.shipment(*act)
        nobody = d.shipment(*act, org=d.organization(director_name=""))
        no_position = d.shipment(*act, org=d.organization(director_position=""))
        d.shipment(org=d.organization(director_name=""))           # только товар: акта нет
        found = self.analyse().found["D-PRINT-03"]
        self.assertEqual((found.checked, found.objects), (3, {"shipment": {nobody.pk, no_position.pk}}))
        self.assertEqual(found.details, {"нет руководителя": 1, "нет должности": 1})

    def test_waybill_without_bank(self):
        d = self.data
        unclear = d.party(accounts=2)
        waybill = d.shipment(party=unclear)
        d.shipment((d.service, 1, 100), party=unclear)             # только услуга: ТОРГ-12 нет
        d.shipment(party=d.party(accounts=0))
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-PRINT-08", "shipment"), {waybill.pk})
        self.assertEqual(collector.found["D-PRINT-08"].checked, 2)

    def test_no_qr_code_no_qr_risk(self):
        """Без полных реквизитов QR-код не печатается — и риска двойной оплаты по нему нет."""
        d = self.data
        invoice = d.invoice(org=d.organization(bik=""))
        d.payment(200, invoice)
        self.assertEqual(self.analyse().found["D-PRINT-06"].cases, 0)


class IntegrityTests(RulesTestCase):
    def test_goods_returns(self):
        """Те же нарушения, что находит return_limits.violations (check_returns)."""
        d = self.data
        right = d.shipment()
        d.give_back(right, (d.goods, 1, 100))
        d.give_back(right, (d.goods, 1, 100))
        over = d.shipment()
        d.give_back(over, (d.goods, 2, 100), (d.service, 1, 10))
        d.give_back(over, (d.goods, 1, 100))
        unposted = d.shipment(posted=False)
        d.give_back(unposted, (d.goods, 1, 100))
        alien = d.give_back(d.shipment(), (d.goods, 1, 100), party=d.party())
        early = d.give_back(d.shipment(), (d.goods, 1, 100), day=DAY - timedelta(days=1))
        d.give_back(d.shipment(), (d.goods, 9, 100), posted=False)
        receipt = d.document("receipt", (d.goods, 2, 60))
        d.document("supplier_return", (d.goods, 3, 60), receipt=receipt, day=DAY + timedelta(days=1))
        collector = self.analyse()
        self.assertEqual(collector.found["D-LINK-01"].objects, {"shipment": {over.pk, unposted.pk},
                                                                "receipt": {receipt.pk}})
        self.assertEqual(collector.found["D-LINK-01"].cases, 4)
        self.assertEqual(self.ids(collector, "D-LINK-02", "customer_return"), {alien.pk})
        self.assertEqual(self.ids(collector, "D-LINK-03", "customer_return"), {early.pk})
        program = return_limits.violations()
        named = {type(document).__name__ + str(document.pk) for row in program
                 for document in ([row["basis"]] if row["kind"] == "quantity" else row["returns"])}
        ours = {KINDS[kind].model.__name__ + str(pk) for check_id in ("D-LINK-01", "D-LINK-02", "D-LINK-03")
                for kind, ids in collector.found[check_id].objects.items() for pk in ids}
        self.assertEqual(ours, named)
        self.assertEqual(sum(collector.found[key].cases for key in ("D-LINK-01", "D-LINK-02", "D-LINK-03")),
                         len(program))

    def test_foreign_return_line(self):
        d = self.data
        first, second = d.shipment(), d.shipment(party=d.party())
        wrong = d.give_back(first, dict(product=d.goods, quantity=1, price=100, vat_rate="none",
                                        shipment_line=second.rows[0]))
        d.give_back(second, dict(product=d.goods, quantity=1, price=100, vat_rate="none", shipment_line=second.rows[0]))
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-LINK-03", "customer_return"), {wrong.pk})

    def test_contract_of_someone_else(self):
        d = self.data
        d.invoice(contract=d.contract())
        d.invoice(contract=d.contract(org=None))                   # организация в старом договоре не указана
        d.invoice(contract=d.contract(party=d.party()))
        d.invoice(contract=d.contract(org=d.organization()))
        d.document("receipt", (d.goods, 1, 60), contract=d.contract(party=d.supplier))
        d.document("receipt", (d.goods, 1, 60), contract=d.contract())
        collector = self.analyse()
        self.assertEqual(collector.found["D-LINK-06"].details, {"другой контрагент": 2, "другая организация": 1})
        self.assertEqual(collector.found["D-LINK-06"].checked, 6)

    def test_invoice_of_another_order(self):
        d = self.data
        d.order(d.invoice())
        wrong = d.invoice()
        d.order(wrong, party=d.party())
        also = d.invoice()
        d.order(also, org=d.organization())
        collector = self.analyse()
        self.assertEqual(self.ids(collector, "D-LINK-07", "invoice"), {wrong.pk, also.pk})


class CountTests(RulesTestCase):
    def test_a_document_is_counted_once(self):
        """Документ, найденный тремя проверками, — один затронутый документ, а случаев — три."""
        from .accounting.results import affected

        d = self.data
        invoice = d.invoice((d.goods, 1, 100, 10, "20"), (d.goods, 1, 0), day=datetime(2026, 2, 1).date())
        d.payment(10, invoice)
        outcome = run(NoGuard())
        cases = {key for key, item in outcome.collector.found.items() if invoice.pk in item.objects.get("invoice", ())}
        self.assertGreaterEqual(cases, {"D-TAX-02", "D-TAX-03", "D-CALC-09", "D-PRINT-05"})
        self.assertEqual(affected(outcome.collector, outcome.statuses)["manual"], {"invoice": 1})

    def test_unfinished_step_gives_no_numbers(self):
        """Ошибка базы в одном шаге: остальные посчитаны, а его проверки — «не выполнены», а не «ноль»."""
        d = self.data
        d.payment(-1)
        d.shipment()
        with mock.patch("apps.reports.accounting.links.Counterparty.objects", None):
            outcome = run(NoGuard())
        failed = {key for key, status in outcome.statuses.items() if status == NOT_DONE}
        self.assertEqual(failed, {"D-BANK-01", "D-BANK-02", "D-BANK-03", "D-BANK-04"})
        self.assertEqual(outcome.failures["D-BANK-02"], "техническая ошибка AttributeError, шаг «банковские счета»")
        self.assertEqual(outcome.collector.found["D-BANK-01"].checked, 0)
        self.assertEqual(outcome.collector.found["D-PAY-13"].cases, 1)

    def test_check_of_two_steps_needs_both(self):
        """Строки счетов прочитаны, отгрузок — нет: ставки в отгрузках неизвестны, D-TAX-02 не выполнена."""
        d = self.data
        d.invoice((d.goods, 1, 100, 0, "20"))
        with mock.patch.dict(KINDS, shipment=None):
            outcome = run(NoGuard())
        self.assertEqual(outcome.statuses["D-TAX-02"], NOT_DONE)
        self.assertEqual(outcome.statuses["D-TAX-06"], "done")

    def test_totals_are_taken_from_the_lines(self):
        d = self.data
        invoice = d.invoice((d.goods, "0.333", "100.01"), (d.goods, 1, "10.55", 5))
        lines = lines_of(KINDS["invoice"], [invoice.pk])[invoice.pk]
        self.assertEqual(total_of(lines), Invoice.objects.get(pk=invoice.pk).total)
        self.assertEqual({line.is_service for line in lines}, {False})
        shipment = d.shipment((d.service, 1, 5))
        self.assertTrue(lines_of(KINDS["shipment"], [shipment.pk])[shipment.pk][0].is_service)
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).total, 5)
