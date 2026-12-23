"""Подсчёт результатов: проверено объектов, случаев, уникальных документов."""
from collections import Counter, defaultdict

from .registry import CHECKS, ERROR, INFO, MANUAL, NOT_DONE, RISK, UNKNOWN

# Вид объекта → подпись. Документы — те, что в сводке считаются «затронутыми документами»
KINDS = {
    "invoice": "счета", "shipment": "отгрузки", "customer_return": "возвраты покупателей",
    "receipt": "приёмки", "supplier_return": "возвраты поставщикам", "payment": "платежи",
    "contract": "договоры", "product": "карточки товаров", "counterparty": "контрагенты",
    "organization": "организации",
}
DOCUMENT_KINDS = ("invoice", "shipment", "customer_return", "receipt", "supplier_return", "payment", "contract")


class Found:
    """Что нашла одна проверка. objects: вид объекта → id; details: пояснение → число."""

    def __init__(self):
        self.checked = 0
        self.cases = 0
        self.objects = defaultdict(set)
        self.details = Counter()

    def merge(self, other):
        self.checked += other.checked
        self.cases += other.cases
        self.details += other.details
        for kind, ids in other.objects.items():
            self.objects[kind] |= ids


class Collector:
    """Результаты шага. Сливаются в общие, только если шаг завершился: половина подсчёта — не результат."""

    def __init__(self):
        self.found = {check.id: Found() for check in CHECKS}
        self.rates = Counter()              # (вид документа, ставка, «строк» | «документов») → число
        self.population = {}                # вид объекта → {«всего», «проведено»}
        self.population_ids = {}            # вид объекта → id; только с --with-ids

    def checked(self, check_id, number=1):
        self.found[check_id].checked += number

    def hit(self, check_id, kind, pk, cases=1, detail=None):
        found = self.found[check_id]
        found.cases += cases
        found.objects[kind].add(pk)
        if detail:
            found.details[detail] += cases

    def detail(self, check_id, text, number=1):
        if number:
            self.found[check_id].details[text] += number

    def merge(self, other):
        for check_id, found in other.found.items():
            self.found[check_id].merge(found)
        self.rates += other.rates
        self.population.update(other.population)
        self.population_ids.update(other.population_ids)


def ranges(ids):
    """{1, 2, 3, 7} → «1-3,7»: полный перечень id занимает мало места."""
    parts, start, last = [], None, None
    for pk in sorted(ids):
        if last is not None and pk == last + 1:
            last = pk
            continue
        if start is not None:
            parts.append(f"{start}-{last}" if last > start else str(start))
        start = last = pk
    if start is not None:
        parts.append(f"{start}-{last}" if last > start else str(start))
    return ",".join(parts)


def parse_ranges(text):
    ids = set()
    for part in filter(None, text.split(",")):
        first, _, last = part.partition("-")
        ids.update(range(int(first), int(last or first) + 1))
    return ids


def affected(collector, statuses):
    """{вид результата: {вид документа: число}} — каждый документ один раз, сколько бы проверок его ни нашли."""
    result = {}
    for category in (ERROR, RISK, MANUAL, UNKNOWN, INFO):
        union = defaultdict(set)
        for check in CHECKS:
            if check.category == category and statuses[check.id] != NOT_DONE:
                for kind, ids in collector.found[check.id].objects.items():
                    if kind in DOCUMENT_KINDS:
                        union[kind] |= ids
        result[category] = {kind: len(union[kind]) for kind in DOCUMENT_KINDS if union[kind]}
    return result
