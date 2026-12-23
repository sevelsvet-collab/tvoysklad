"""Порядок шагов. Каждый шаг — в своей точке сохранения: его ошибка не портит остальные."""
import time
from dataclasses import dataclass, field

from django.db import transaction

from . import documents, invoices, links
from .guard import ALIAS
from .registry import CHECKS, NOT_DONE
from .results import Collector
from .world import World

LINES = ("D-TAX-01", "D-TAX-02", "D-TAX-04", "D-TAX-05", "D-TAX-08", "D-CALC-01", "D-CALC-02", "D-CALC-03", "D-CALC-04",
         "D-CALC-05", "D-CALC-06", "D-CALC-08", "D-LINK-04")
PRINTED = ("D-CALC-09", "D-PRINT-04", "D-PRINT-07", "D-PRINT-09")


@dataclass(frozen=True)
class Step:
    name: str
    title: str
    run: callable
    checks: tuple       # что шаг считает; не завершился — эти проверки не выполнены


def _scan(key):
    return lambda world, out: documents.scan(world, out, key)


STEPS = (
    Step("products", "карточки товаров", documents.products, ("D-TAX-05", "D-TAX-06", "D-TAX-07")),
    Step("invoice_lines", "строки счетов", _scan("invoice"), (*LINES, "D-TAX-03", *PRINTED)),
    Step("shipment_lines", "строки отгрузок", _scan("shipment"),
         (*LINES, "D-TAX-03", *PRINTED, "D-PRINT-01", "D-PRINT-02", "D-PRINT-03", "D-PRINT-08", "D-PRINT-10")),
    Step("customer_return_lines", "строки возвратов покупателей", _scan("customer_return"), LINES),
    Step("receipt_lines", "строки приёмок", _scan("receipt"), (*LINES, "D-TAX-03")),
    Step("supplier_return_lines", "строки возвратов поставщикам", _scan("supplier_return"), LINES),
    Step("lost_rates", "документы без прежней ставки", documents.lost_rates, ("D-TAX-10",)),
    Step("invoices", "оплата и отгрузка счетов", invoices.scan, (
        "D-PAY-01", "D-PAY-03", "D-PAY-04", "D-PAY-06", "D-PAY-07", "D-PAY-08", "D-REF-06", "D-REF-07", "D-REF-09",
        "D-REF-10", "D-REF-11", "D-PRINT-05", "D-PRINT-06", "D-PRINT-11", "D-SHIP-01", "D-SHIP-02", "D-SHIP-03", "D-SHIP-04", "D-SHIP-05",
        "D-SHIP-06", "D-SHIP-07", "D-SHIP-08", "D-SHIP-09", "D-SHIP-12", "D-LINK-05", "D-TAX-09")),
    Step("overdue", "просроченные счета", invoices.overdue, ("D-PAY-02", "D-PAY-14")),
    Step("payments", "платежи", links.payments, (
        "D-PAY-05", "D-PAY-09", "D-PAY-10", "D-PAY-11", "D-PAY-12", "D-PAY-13")),
    Step("money_back", "возвраты денег", links.money_back, (
        "D-REF-01", "D-REF-02", "D-REF-03", "D-REF-04", "D-REF-05", "D-REF-08")),
    Step("shipments", "повторные отгрузки", links.shipments, ("D-SHIP-10", "D-SHIP-11")),
    Step("goods_back", "возвраты товара", links.goods_back, (
        "D-LINK-01", "D-LINK-02", "D-LINK-03", "D-CALC-07", "D-TAX-09")),
    Step("banks", "банковские счета", links.banks, ("D-BANK-01", "D-BANK-02", "D-BANK-03", "D-BANK-04")),
    Step("contracts", "договоры", links.contracts, ("D-BANK-05", "D-BANK-06", "D-BANK-07", "D-BANK-08")),
    Step("integrity", "целостность связей", links.integrity, ("D-LINK-06", "D-LINK-07", "D-LINK-08")),
)
assert {check_id for step in STEPS for check_id in step.checks} == {check.id for check in CHECKS}, "проверка без шага"


@dataclass
class Outcome:
    collector: Collector
    statuses: dict                              # номер проверки → "done" или NOT_DONE
    failures: dict = field(default_factory=dict)    # номер проверки → причина без данных
    steps: list = field(default_factory=list)       # {name, seconds, queries, status}
    interrupted: bool = False

    @property
    def complete(self):
        return not self.failures


def run(guard, chunk=500, with_ids=False, progress=lambda text: None, steps=STEPS):
    """Все шаги по очереди. Ошибка шага — его проверки не выполнены; прерывание — и все следующие."""
    world = World(chunk, with_ids)
    outcome = Outcome(Collector(), {check.id: "done" for check in CHECKS})
    for number, step in enumerate(steps, 1):
        started, before, reason = time.monotonic(), guard.queries, ""
        if outcome.interrupted:
            reason = "прервано"
        else:
            progress(f"[{number}/{len(steps)}] {step.title}…")
            part = Collector()
            try:
                with transaction.atomic(using=ALIAS):
                    step.run(world, part)
            except KeyboardInterrupt:
                outcome.interrupted, reason = True, "прервано"
            except Exception as error:          # текст ошибки базы содержит значения — только её вид
                reason = f"техническая ошибка {type(error).__name__}"
            else:
                outcome.collector.merge(part)
        if reason:
            for check_id in step.checks:
                outcome.statuses[check_id] = NOT_DONE
                outcome.failures.setdefault(check_id, f"{reason}, шаг «{step.title}»")
        outcome.steps.append({"name": step.name, "status": "not_done" if reason else "done",
                              "seconds": round(time.monotonic() - started, 2), "queries": guard.queries - before})
    return outcome
