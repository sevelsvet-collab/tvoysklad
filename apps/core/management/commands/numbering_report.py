"""Отчёт о номерах документов — только чтение (п. 13, docs/organization-numbering-plan.md, 5.2).

По каждому ряду (вид документа + год даты документа + организация):
    * точные повторы номера внутри организации и года;
    * числовые совпадения — «7» и «00007» (ведущие нули не различаются);
    * нестандартные номера — не из цифр 0–9 («А-15», «²», «١٢»): допустимы, сравниваются как текст;
    * слишком большие числа — больше девяти значащих цифр: счётчики не двигают;
    * совпадения номеров у разных организаций (допустимы — только для сведения);
    * документы без организации или даты (бывают у договоров).

Читает только таблицы документов и счётчиков организаций — работает и до миграции нумерации
(core.0008), на копии рабочих данных. Ничего не записывает и не исправляет.
Повторы внутри организации разрешаются в карточке документа: «Получить новый номер» или
свободный номер вручную (прежний номер останется использованным). Автоматически — никогда.
"""
from django.apps import apps
from django.core.management.base import BaseCommand
from django.db.models import Max

from apps.core.numbering import MAX_DIGITS, number_key

# (ключ ряда, модель, отбор, название) — как ряды действующих счётчиков (план, таблица 1.2)
SERIES = [
    ("invoice", "sales.Invoice", {}, "Счета покупателям"),
    ("shipment", "sales.Shipment", {}, "Отгрузки"),
    ("customer_return", "sales.CustomerReturn", {}, "Возвраты покупателей"),
    ("receipt", "purchases.Receipt", {}, "Приёмки"),
    ("supplier_return", "purchases.SupplierReturn", {}, "Возвраты поставщикам"),
    ("transfer", "inventory.Transfer", {}, "Перемещения"),
    ("adjustment_income", "inventory.StockAdjustment", {"kind": "income"}, "Оприходования"),
    ("adjustment_expense", "inventory.StockAdjustment", {"kind": "expense"}, "Списания"),
    ("payment_incoming", "finance.Payment", {"kind": "incoming"}, "Входящие платежи"),
    ("payment_outgoing", "finance.Payment", {"kind": "outgoing"}, "Исходящие платежи"),
    ("account_correction", "finance.AccountCorrection", {}, "Корректировки остатков денег"),
    ("settlement_correction", "finance.SettlementCorrection", {}, "Корректировки взаиморасчётов"),
    ("customer_order", "orders.Order", {}, "Заказы покупателей"),
    ("contract", "partners.Contract", {}, "Договоры"),
]


def kind_of(number):
    text = (number or "").strip()
    if not text:
        return "empty"
    key, value = number_key(text)
    if key.startswith("t:"):
        return "text"
    return "number" if value is not None else "large"


class Command(BaseCommand):
    help = "Отчёт о номерах документов: повторы, «7»/«00007», нестандартные и большие номера (только чтение)"

    def add_arguments(self, parser):
        parser.add_argument("--doc-type", choices=[code for code, *_ in SERIES], help="только этот вид")
        parser.add_argument("--year", type=int, help="только этот год даты документа")
        parser.add_argument("--limit", type=int, default=20, help="сколько примеров показывать (по умолчанию 20)")

    def handle(self, *args, doc_type=None, year=None, limit=20, **options):
        self.limit = limit
        self.problems = 0
        for code, label, scope, title in SERIES:
            if doc_type and code != doc_type:
                continue
            self.report(code, apps.get_model(label), scope, title, year)
        self.stdout.write("")
        if self.problems:
            self.stdout.write(f"Итого рядов с повторами внутри организации: {self.problems}. Ничего не исправлялось. "
                              "Разрешение — в карточке документа: «Получить новый номер» (счета) или свободный "
                              "номер вручную; прежний номер останется использованным.")
        else:
            self.stdout.write("Повторов номера внутри организации и года нет. Ничего не записывалось.")

    def report(self, code, model, scope, title, only_year):
        rows = model.objects.filter(**scope).order_by("pk").values_list("pk", "number", "organization_id", "date")
        groups, kinds, missing = {}, {"text": [], "large": [], "empty": []}, []
        for pk, number, organization_id, date in rows.iterator():
            if organization_id is None or date is None:
                missing.append(pk)
                continue
            if only_year and date.year != only_year:
                continue
            kind = kind_of(number)
            if kind in kinds:
                kinds[kind].append((pk, number, organization_id, date))
            if kind == "empty":
                continue
            groups.setdefault((date.year, organization_id), {}).setdefault(number_key(number)[0], []).append(
                (pk, number.strip(), date))
        total = sum(len(docs) for keys in groups.values() for docs in keys.values())
        self.stdout.write(f"\n== {title} ({code}): документов с номером — {total}")
        exact, numeric, cross = [], [], {}
        for (year, organization_id), keys in sorted(groups.items()):
            for key, docs in keys.items():
                cross.setdefault((year, key), set()).add(organization_id)
                if len(docs) < 2:
                    continue
                strings = {number for _, number, _ in docs}
                (exact if len(strings) == 1 else numeric).append((year, organization_id, docs))
        if exact or numeric:
            self.problems += 1
        self.section("Точные повторы внутри организации и года", exact)
        self.section("Числовые совпадения внутри организации и года («7» и «00007»)", numeric)
        self.examples("Нестандартные номера (не из цифр 0–9): сравниваются как текст", kinds["text"])
        self.examples(f"Числа больше {MAX_DIGITS} значащих цифр: счётчики не двигают", kinds["large"])
        self.examples("Документы без номера", kinds["empty"])
        shared = sorted((year, key) for (year, key), orgs in cross.items() if len(orgs) > 1)
        if shared:
            years = {}
            for year, _ in shared:
                years[year] = years.get(year, 0) + 1
            text = ", ".join(f"{year} — {count}" for year, count in sorted(years.items()))
            self.stdout.write(f"  Совпадения номеров у разных организаций (допустимы): {text}")
        if missing:
            self.stdout.write(f"  Без организации или даты: {len(missing)} (id: {self.ids(missing)}) — в рядах не участвуют")
        self.counters(code, groups)

    def section(self, title, found):
        if not found:
            return
        self.stdout.write(f"  {title}: {len(found)}")
        for year, organization_id, docs in found[:self.limit]:
            items = "; ".join(f"id {pk} «{number}» от {date:%d.%m.%Y}" for pk, number, date in docs)
            self.stdout.write(f"    {year}, организация id {organization_id}: {items}")

    def examples(self, title, found):
        if not found:
            return
        items = "; ".join(f"id {pk} «{number}»" for pk, number, _, _ in found[:self.limit])
        self.stdout.write(f"  {title}: {len(found)} — {items}{' …' if len(found) > self.limit else ''}")

    def counters(self, code, groups):
        """Счётчики организаций ниже наибольшего номера-числа своего ряда — для сведения:
        автоматическая выдача счетов учитывает и номера документов, остальные виды пропускают
        занятые номера по одному."""
        counter_model = apps.get_model("core", "DocumentNumber")
        stored = {(row["year"], row["organization_id"]): row["m"] for row in
                  counter_model.objects.filter(doc_type=code).values("year", "organization_id")
                  .annotate(m=Max("last_number"))}
        low = []
        for (year, organization_id), keys in groups.items():
            values = [number_key(docs[0][1])[1] for docs in keys.values()]
            top = max((value for value in values if value is not None), default=0)
            if top and stored.get((year, organization_id), 0) < top:
                low.append(f"{year}, организация id {organization_id}: счётчик {stored.get((year, organization_id), 0)}, "
                           f"наибольший номер {top}")
        if low:
            self.stdout.write(f"  Счётчик ниже наибольшего номера ряда: {len(low)}")
            for line in low[:self.limit]:
                self.stdout.write(f"    {line}")

    def ids(self, values):
        shown = ", ".join(map(str, values[:self.limit]))
        return shown + (" …" if len(values) > self.limit else "")
