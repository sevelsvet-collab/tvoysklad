"""Раздел карточки отгрузки «Дополнительные реквизиты ТОРГ-12»: упаковка и масса по строкам, транспортная
накладная, доверенность, листы приложений. Всё необязательно и нужно только печати: записывается отдельно от
документа, без перепроведения. Печатает apps/documents/torg12.py.
"""
from decimal import Decimal

from django import forms
from django.db import transaction

from apps.core.forms import BootstrapFormMixin

from .models import Shipment, Torg12Details, Torg12LineDetails

PREFIX = "t12"


class AmountField(forms.DecimalField):
    """Количество или масса: до трёх знаков после запятой, больше нуля; запятая и точка равнозначны."""

    def __init__(self, **kwargs):
        super().__init__(max_digits=15, decimal_places=3, min_value=Decimal("0.001"), localize=True, required=False,
                         widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
                         error_messages={"min_value": "Введите число больше нуля"}, **kwargs)

    def prepare_value(self, value):
        return format(value.normalize(), "f").replace(".", ",") if isinstance(value, Decimal) else value


def _count():
    return forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "off"})


class _DetailsForm(BootstrapFormMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs["class"] = "form-control form-control-sm" + (" is-invalid" if name in self.errors else "")

    @property
    def is_blank(self):
        return all(value in (None, "") for value in self.cleaned_data.values())

    def store(self):
        """Записывает заполненное; ничего не заполнено — записи не остаётся."""
        if not self.is_blank:
            self.save()
        elif self.instance.pk:
            self.instance.delete()


class Torg12DetailsForm(_DetailsForm):
    net_mass = AmountField(label="Масса груза нетто, кг")
    gross_mass = AmountField(label="Масса груза брутто, кг")

    class Meta:
        model = Torg12Details
        fields = ["net_mass", "gross_mass", "waybill_number", "waybill_date", "proxy_number", "proxy_date",
                  "proxy_issued_by", "proxy_issued_to", "attachment_sheets", "certificate_sheets"]
        widgets = {"waybill_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "proxy_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
                   "attachment_sheets": _count(), "certificate_sheets": _count()}

    def clean(self):
        data = super().clean()
        net, gross = data.get("net_mass"), data.get("gross_mass")
        if net and gross and net > gross:
            self.add_error("net_mass", "Масса нетто больше массы брутто")
        return data


class Torg12LineForm(_DetailsForm):
    units_per_place = AmountField(label="Количество в одном месте")
    gross_mass = AmountField(label="Масса брутто, кг")

    class Meta:
        model = Torg12LineDetails
        fields = ["package_kind", "units_per_place", "places", "gross_mass"]
        widgets = {"places": _count()}


class Torg12Section:
    """Раздел карточки: форма накладной и форма на каждую сохранённую строку с товаром (услуг в ТОРГ-12 нет)."""

    def __init__(self, shipment, data=None):
        self.shipment = shipment
        self.data = data
        self.form = Torg12DetailsForm(data, prefix=PREFIX, instance=getattr(self._fresh(shipment), "torg12_details", None)
                                      or Torg12Details(shipment=shipment))
        self.rows = []
        lines = shipment.lines.select_related("product__unit", "torg12_details").order_by("pk")
        for number, line in enumerate((line for line in lines if not line.product.is_service), 1):
            self.rows.append(self._row(number, line))

    @staticmethod
    def _fresh(shipment):
        return Shipment.objects.select_related("torg12_details").get(pk=shipment.pk)

    def _row(self, number, line):
        stored = getattr(line, "torg12_details", None)
        same = stored is not None and stored.product_id == line.product_id
        # товар — в имени поля: данные, введённые для прежнего товара строки, к новому не применяются
        prefix = f"{PREFIX}-{line.pk}-{line.product_id}"
        posted = self.data is not None and f"{prefix}-places" in self.data
        form = Torg12LineForm(self.data if posted else None, prefix=prefix,
                              instance=stored if same else Torg12LineDetails(line=line, product=line.product))
        return {"number": number, "line": line, "form": form, "posted": posted,
                "replaced": stored if stored is not None and not same else None,
                "was_quantity": stored.quantity if same and stored.quantity != line.quantity else None}

    @property
    def is_filled(self):
        return bool(self.form.instance.pk) or any(row["form"].instance.pk for row in self.rows)

    @property
    def needs_check(self):
        return any(row["was_quantity"] is not None for row in self.rows)

    @property
    def has_errors(self):
        return bool(self.form.errors) or any(row["form"].errors for row in self.rows)

    def _valid(self):
        posted = [row["form"] for row in self.rows if row["posted"]]
        if not all([form.is_valid() for form in (self.form, *posted)]):      # список: проверить все формы сразу
            return False
        masses = [row["form"].cleaned_data["gross_mass"] if row["posted"] else row["form"].instance.gross_mass
                  for row in self.rows]
        total = self.form.cleaned_data["gross_mass"]
        if total and masses and None not in masses and sum(masses) != total:
            shown = AmountField().prepare_value(sum(masses))
            self.form.add_error("gross_mass", f"По строкам получается {shown} кг. Исправьте одно из значений или "
                                              "оставьте это поле пустым")
            return False
        return True

    def save(self):
        """True — записано. Документ, строки, движения и суммы не меняются."""
        if not self._valid():
            return False
        with transaction.atomic():
            # строки удаляет только сохранение отгрузки, а оно блокирует её же: строка не исчезнет посреди записи
            Shipment.objects.select_for_update().get(pk=self.shipment.pk)
            present = set(self.shipment.lines.values_list("pk", "product_id"))
            self.form.store()
            for row in self.rows:
                line, form = row["line"], row["form"]
                if not row["posted"] or (line.pk, line.product_id) not in present:
                    continue
                if row["replaced"] is not None:
                    row["replaced"].delete()
                form.instance.quantity = line.quantity
                form.store()
        return True
