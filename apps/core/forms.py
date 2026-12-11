from decimal import Decimal

from django import forms

from .models import Organization, Warehouse, current_time

DOC_FORM_ID = "doc-form"  # id основной формы документа: поля шапки стоят в заголовке страницы


class BootstrapFormMixin:
    """Проставляет bootstrap-классы всем полям формы."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select")
            else:
                widget.attrs.setdefault("class", "form-control")


def document_time(value, stored):
    """Время документа из поля формы (часы и минуты): пустое — прежнее или текущее;
    не изменённое — прежнее вместе с секундами (см. DocumentHeaderMixin.clean_time)."""
    if value is None:
        return stored or current_time()
    if stored and (value.hour, value.minute, value.second) == (stored.hour, stored.minute, 0):
        return stored
    return value


class DocumentHeaderMixin:
    """Номер, дата и время документа в заголовке — как в МойСклад:
    «Счёт покупателю № [___] от [дата] [время]».

    Номер можно ввести вручную; пустой присвоится автоматически при сохранении.
    Занятый номер в той же серии не пропускаем.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        number = self.fields["number"]
        number.required = False
        number.help_text = ""
        number.widget.attrs.update({
            "placeholder": "авто", "form": DOC_FORM_ID, "autocomplete": "off",
            "class": "form-control form-control-sm doc-number",
            "title": "Оставьте пустым — номер присвоится при сохранении",
        })
        self.fields["date"].widget.attrs.update({
            "form": DOC_FORM_ID, "class": "form-control form-control-sm doc-date",
        })
        time = self.fields["time"]
        time.required = False
        time.widget = forms.TimeInput(
            attrs={"type": "time", "form": DOC_FORM_ID, "class": "form-control form-control-sm doc-time"},
            format="%H:%M",
        )
        time.input_formats = ["%H:%M", "%H:%M:%S"]

    def clean_time(self):
        """Время документа. Поле показывает часы и минуты, а хранятся и секунды:
        если пользователь время не менял, оставляем прежнее целиком. Иначе
        каждое сохранение обрезало бы секунды и могло бы переставить документ
        раньше другого, созданного в ту же минуту (порядок операций на складе
        определяется датой и временем документа)."""
        return document_time(self.cleaned_data.get("time"), self.instance.time if self.instance.pk else None)

    # «Получить новый номер» (documents/_number_conflict.html): номер из поля не берётся, при
    # сохранении выдаётся следующий в ряду документа (apps/core/numbering.py)
    NUMBER_ACTION = "number_action"
    NUMBER_RENEW = "new"
    number_conflict = None      # numbering.FormProblem — номер занят (для подсказки на странице)

    def number_scope(self):
        """Серия номеров: у видов (приход/расход) — своя."""
        kind = getattr(self.instance, "kind", "")
        return {"kind": kind} if kind else {}

    @property
    def number_renewed(self):
        return self.is_bound and self.data.get(self.NUMBER_ACTION) == self.NUMBER_RENEW

    def clean(self):
        cleaned = super().clean()
        number = "" if self.number_renewed else (cleaned.get("number") or "").strip()
        cleaned["number"] = number
        org = cleaned.get("organization")
        if org is None and self.instance.organization_id:
            org = self.instance.organization
        date = cleaned.get("date")
        from . import numbering

        if numbering.series_for(self._meta.model) is not None:
            # вид нумеруется по правилам организаций: предварительная проверка без блокировки,
            # окончательная — при сохранении под блокировкой ряда
            if self.number_renewed:
                self.instance.numbering_renew = True
            problem = numbering.check(self.instance, number, org, date)
            if problem is not None:
                if problem.kind == "taken":
                    self.number_conflict = problem      # «Получить новый номер» — только для занятого
                self.add_error("number", problem.text)
            return cleaned
        if number and org and date:
            taken = self._meta.model.objects.filter(
                organization=org, number=number, date__year=date.year, **self.number_scope(),
            )
            if self.instance.pk:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                self.add_error(
                    "number",
                    f"Номер {number} уже есть в {date.year} году — укажите другой "
                    "или оставьте пустым, он присвоится сам",
                )
        return cleaned


class SkipEmptyLineMixin:
    """Строка табличной части без выбранного товара считается пустой и не сохраняется.

    Нужно, чтобы внизу документа всегда «жила» пустая строка для ввода (как в МойСклад),
    и при сохранении она не вызывала ошибку «обязательное поле — товар».
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "discount" in self.fields:
            self.fields["discount"].required = False

    def clean_discount(self):
        return self.cleaned_data.get("discount") or Decimal("0")

    def has_changed(self):
        product_name = self.add_prefix("product")
        if not (self.data.get(product_name) or "").strip():
            return False
        return super().has_changed()


class ImportForm(forms.Form):
    file = forms.FileField(
        label="Файл Excel (.xlsx)",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".xlsx"}),
    )


class OrganizationForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Organization
        fields = [
            "name", "full_name", "inn", "kpp", "ogrn",
            "legal_address", "actual_address", "phone", "email",
            "bank_name", "bik", "bank_account", "corr_account",
            "director_position", "director_name", "accountant_name",
            "signature", "stamp", "logo",
            "vat_payer", "default_vat_rate", "allow_negative_stock", "is_default", "is_active",
        ]


class WarehouseForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Warehouse
        fields = ["name", "address", "is_default", "is_active"]
