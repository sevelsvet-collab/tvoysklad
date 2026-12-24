from decimal import Decimal

from django import forms

from . import line_rules
from .models import Organization, Warehouse, current_time

DOC_FORM_ID = "doc-form"  # id основной формы документа: поля шапки стоят в заголовке страницы


def okpo_problem(okpo, inn=""):
    """Что не так с кодом ОКПО; пустая строка — всё в порядке (и когда кода нет). Организация — 8 цифр,
    обособленное подразделение — 14, ИП — 10. Кто это, видно по ИНН: у ИП в нём 12 цифр, у организации 10.
    Так вместо ОКПО нельзя сохранить ИНН (10 или 12 цифр) или КПП (9)."""
    if not okpo:
        return ""
    if not (okpo.isascii() and okpo.isdigit()):
        return "ОКПО состоит только из цифр"
    lengths = {12: (10,), 10: (8, 14)}.get(len("".join((inn or "").split())), (8, 10, 14))
    if len(okpo) in lengths:
        return ""
    return ("У ИП в коде ОКПО 10 цифр" if lengths == (10,) else
            "У организации в коде ОКПО 8 цифр, у обособленного подразделения — 14" if lengths == (8, 14) else
            "В коде ОКПО 8 цифр (организация), 10 (ИП) или 14 (обособленное подразделение)")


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
    # подтверждение администратора: использовать номер, который уже выдавался (numbering.Reuse)
    NUMBER_REUSE, REUSE_TOKEN, REUSE_REASON = "reuse", "number_reuse_token", "number_reuse_reason"
    # отметка «номер предложен программой»: скрытое поле с предложенным номером. Номер в поле тот же —
    # его не меняли, при сохранении выдаётся следующий в ряду; отметка ничего не разрешает
    NUMBER_SUGGESTED = "number_suggested"
    number_conflict = None      # numbering.FormProblem — номер занят (для подсказки на странице)
    number_user = None          # сотрудник — для прав на повторное использование номера
    number_mark = ""            # значение отметки на странице

    def number_scope(self):
        """Серия номеров: у видов (приход/расход) — своя."""
        kind = getattr(self.instance, "kind", "")
        return {"kind": kind} if kind else {}

    @property
    def number_renewed(self):
        return self.is_bound and self.data.get(self.NUMBER_ACTION) == self.NUMBER_RENEW

    @property
    def number_automatic(self):
        """Номер в поле предложила программа, сотрудник его не менял."""
        from . import numbering

        if not self.is_bound or numbering.series_for(self._meta.model) is None:
            return False
        mark = (self.data.get(self.NUMBER_SUGGESTED) or "").strip()
        return bool(mark) and mark == (self.data.get(self.add_prefix("number")) or "").strip()

    def number_reuse(self):
        """Подтверждение администратора, если нажата именно его кнопка."""
        from . import numbering

        if not self.is_bound or self.data.get(self.NUMBER_ACTION) != self.NUMBER_REUSE:
            return None
        return numbering.Reuse(self.number_user, self.data.get(self.REUSE_TOKEN, ""),
                               self.data.get(self.REUSE_REASON, ""))

    @property
    def reuse_reason(self):
        """Вписанная причина — чтобы не потерялась, какой бы кнопкой форму ни отправили."""
        return self.data.get(self.REUSE_REASON, "") if self.is_bound else ""

    def show_number(self, number):
        """Предложенный номер — в поле и в отметку, в том числе вместо прежнего предложенного."""
        self.number_mark = number
        if self.is_bound:
            self.data = self.data.copy()
            self.data[self.add_prefix("number")] = number
        else:
            self.initial["number"] = number

    def clean(self):
        cleaned = super().clean()
        automatic = self.number_automatic
        number = "" if self.number_renewed or automatic else (cleaned.get("number") or "").strip()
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
            elif automatic:
                self.instance.numbering_suggested = self.data.get(self.NUMBER_SUGGESTED)
            self.instance.numbering_reuse = self.number_reuse()
            problem = numbering.check(self.instance, number, org, date, user=self.number_user,
                                      reuse=self.instance.numbering_reuse)
            if problem is not None:
                if problem.kind != "refused":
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


class LineValuesMixin:
    """Количество, цена и скидка строки — по правилам apps/core/line_rules.py. Сохранённая раньше строка с
    недопустимыми значениями не мешает сохранить документ, пока её не меняют (проведение она остановит)."""

    def clean(self):
        cleaned = super().clean()
        data = self.cleaned_data if cleaned is None else cleaned
        if line_rules.values_changed(self):
            problems = line_rules.value_problems(data.get("quantity"), data.get("price"), data.get("discount"))
            for field, text in problems.items():
                self.add_error(field, text)
        return data


class LineAdminForm(LineValuesMixin, forms.ModelForm):
    """Строка документа в административной панели."""


class SkipEmptyLineMixin(LineValuesMixin):
    """Строка табличной части без выбранного товара считается пустой и не сохраняется.

    Нужно, чтобы внизу документа всегда «жила» пустая строка для ввода (как в МойСклад),
    и при сохранении она не вызывала ошибку «обязательное поле — товар».
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "discount" in self.fields:
            self.fields["discount"].required = False
        for name, text in (("quantity", "Введите количество"), ("price", "Введите цену")):
            if name in self.fields:
                self.fields[name].error_messages["required"] = text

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
            "name", "full_name", "inn", "kpp", "ogrn", "okpo",
            "legal_address", "actual_address", "phone", "email",
            "bank_name", "bik", "bank_account", "corr_account",
            "director_position", "director_name", "accountant_name",
            "release_allowed_name", "release_allowed_position", "released_by_name", "released_by_position",
            "signature", "stamp", "logo",
            "vat_payer", "default_vat_rate", "allow_negative_stock", "is_default", "is_active",
        ]

    def clean_okpo(self):
        return "".join((self.cleaned_data.get("okpo") or "").split())

    def clean(self):
        cleaned = super().clean()
        problem = okpo_problem(cleaned.get("okpo"), cleaned.get("inn"))
        if problem and "okpo" not in self.errors:
            self.add_error("okpo", problem)
        if cleaned.get("release_allowed_position") and not cleaned.get("release_allowed_name"):
            self.add_error("release_allowed_name", "Укажите ФИО: без него отпуск разрешает руководитель со своей должностью")
        return cleaned


class WarehouseForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Warehouse
        fields = ["name", "address", "is_default", "is_active"]
