from django import forms
from django.forms import inlineformset_factory

from apps.core.forms import DocumentHeaderMixin, BootstrapFormMixin, SkipEmptyLineMixin
from apps.core.models import Organization, Warehouse
from apps.partners.models import Counterparty

from .models import (
    CustomerReturn,
    CustomerReturnLine,
    Invoice,
    InvoiceLine,
    Shipment,
    ShipmentLine,
)


def customers():
    return Counterparty.objects.filter(
        partner_type__in=[Counterparty.TYPE_CUSTOMER, Counterparty.TYPE_BOTH], is_active=True,
    )


class _HeaderDefaultsMixin:
    def _apply_defaults(self):
        self.fields["date"].input_formats = ["%Y-%m-%d"]
        if not self.instance.pk:
            org = Organization.get_default()
            wh = Warehouse.get_default()
            if org:
                self.fields["organization"].initial = org
            if wh:
                self.fields["warehouse"].initial = wh


class InvoiceForm(DocumentHeaderMixin, _HeaderDefaultsMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Invoice
        fields = ["date", "number", "time", "organization", "warehouse", "customer", "contract", "due_date", "comment"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "due_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "comment": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_defaults()
        self.fields["due_date"].input_formats = ["%Y-%m-%d"]
        self.fields["customer"].queryset = customers()
        self.fields["contract"].queryset = self.fields["contract"].queryset.none()
        if self.instance.pk and self.instance.customer_id:
            from apps.partners.models import Contract

            self.fields["contract"].queryset = Contract.objects.filter(counterparty_id=self.instance.customer_id)


class InvoiceLineForm(SkipEmptyLineMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = InvoiceLine
        fields = ["product", "quantity", "serial_numbers", "price", "discount", "vat_rate"]


InvoiceLineFormSet = inlineformset_factory(
    Invoice, InvoiceLine, form=InvoiceLineForm, extra=0, can_delete=True,
)


class InvoiceCopyForm(InvoiceForm):
    """Форма копии счёта: те же поля, но недействующие организация и склад не принимаются —
    исходный счёт мог быть выписан, когда они ещё действовали."""

    INVALID = {
        "organization": "Организация в архиве или удалена — выберите действующую",
        "warehouse": "Склад в архиве или удалён — выберите действующий",
        "customer": "Контрагент в архиве, удалён или не отмечен как покупатель — выберите другого",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, text in self.INVALID.items():
            self.fields[name].error_messages["invalid_choice"] = text
        for name in ("organization", "warehouse"):      # покупатели и так только действующие
            self.fields[name].queryset = self.fields[name].queryset.filter(is_active=True)


class InvoiceCopyLineForm(InvoiceLineForm):
    def clean(self):
        data = super().clean()
        product = data.get("product")
        if product is not None and not product.is_active:
            from .invoice_copy import archived_product

            # ошибка строки, а не поля: товар остаётся в строке, пока его не заменят или не удалят
            self.add_error(None, f"Строка не сохранена: {archived_product(product)}")
        return data


InvoiceCopyLineFormSet = inlineformset_factory(
    Invoice, InvoiceLine, form=InvoiceCopyLineForm, extra=0, can_delete=True,
)


class ShipmentForm(DocumentHeaderMixin, _HeaderDefaultsMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Shipment
        fields = ["date", "number", "time", "organization", "warehouse", "customer", "comment"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "comment": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_defaults()
        self.fields["customer"].queryset = customers()


class ShipmentLineForm(SkipEmptyLineMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = ShipmentLine
        fields = ["product", "quantity", "serial_numbers", "price", "discount", "vat_rate"]


ShipmentLineFormSet = inlineformset_factory(
    Shipment, ShipmentLine, form=ShipmentLineForm, extra=0, can_delete=True,
)


class Torg12BasisForm(forms.Form):
    """Основание в ТОРГ-12 (карточка отгрузки): автоматическое — счёт-основание, текст вручную
    или «не печатать» (Shipment.torg12_basis_mode). Записывается отдельно от документа: строки,
    суммы, связь со счётом, проведение и движения не меняются. Поля выводит шаблон
    sales/shipment_form.html (окно основания)."""

    AUTO, MANUAL, BLANK = Shipment.TORG12_AUTO, Shipment.TORG12_MANUAL, Shipment.TORG12_BLANK
    MAX_LENGTH = 300
    MAX_LINES = 5

    mode = forms.ChoiceField(choices=[(AUTO, "Автоматически"), (MANUAL, "Вручную"), (BLANK, "Не печатать")])
    text = forms.CharField(label="Основание", required=False, strip=False)

    def __init__(self, *args, shipment=None, **kwargs):
        if shipment is not None and "initial" not in kwargs:
            manual = shipment.torg12_basis_is_manual
            kwargs["initial"] = {"mode": shipment.torg12_basis_mode,
                                 "text": shipment.torg12_basis if manual else ""}
        kwargs.setdefault("prefix", "basis")
        super().__init__(*args, **kwargs)

    def clean_text(self):
        """Переводы строк — как ввели (не больше MAX_LINES строк); пустые строки и пробелы по
        краям строк убираются; табуляция и другие пробелы — обычный пробел; прочие управляющие
        и невидимые символы убираются."""
        value = (self.cleaned_data.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
        kept = []
        for char in value:
            if char == "\n":
                kept.append(char)
            elif char.isspace():
                kept.append(" ")
            elif char.isprintable():
                kept.append(char)
        lines = [" ".join(line.split()) for line in "".join(kept).split("\n")]
        return "\n".join(line for line in lines if line)

    def clean(self):
        data = super().clean()
        if data.get("mode") != self.MANUAL:
            return data
        text = data.get("text", "")
        if not text:
            self.add_error("text", "Введите основание или выберите «Автоматически» либо «Не печатать»: "
                                   "пустое основание не сохраняется")
        elif len(text) > self.MAX_LENGTH:
            self.add_error("text", f"Не длиннее {self.MAX_LENGTH} знаков (сейчас {len(text)})")
        elif text.count("\n") >= self.MAX_LINES:
            self.add_error("text", f"Не больше {self.MAX_LINES} строк")
        return data

    def basis(self):
        """Поля основания отгрузки для выбранного режима: текст — только у ручного."""
        mode = self.cleaned_data["mode"]
        return {"torg12_basis": self.cleaned_data["text"] if mode == self.MANUAL else None,
                "torg12_basis_blank": mode == self.BLANK}


class CustomerReturnForm(DocumentHeaderMixin, _HeaderDefaultsMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CustomerReturn
        fields = ["date", "number", "time", "organization", "warehouse", "customer", "comment"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "comment": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_defaults()
        self.fields["customer"].queryset = customers()


class CustomerReturnLineForm(SkipEmptyLineMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CustomerReturnLine
        fields = ["product", "quantity", "serial_numbers", "price", "discount", "vat_rate", "shipment_line"]

    def __init__(self, *args, basis=None, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["shipment_line"]
        field.required = False
        field.label = "Строка отгрузки"
        field.empty_label = "— определить автоматически —"
        if basis is None:
            field.queryset = ShipmentLine.objects.none()
        else:
            field.queryset = basis.lines.select_related("product").order_by("pk")
            field.label_from_instance = lambda line: (
                f"{line.product.name} × {line.quantity.normalize():f} по {line.price}"
            )

    def clean(self):
        data = super().clean()
        source, product = data.get("shipment_line"), data.get("product")
        if source is not None and product is not None and source.product_id != product.pk:
            self.add_error("shipment_line", "В выбранной строке отгрузки другой товар")
        return data


class CustomerReturnLineBaseFormSet(forms.BaseInlineFormSet):
    """Строки возврата предлагают выбрать строку отгрузки-основания —
    это нужно, когда в отгрузке товар записан несколькими строками."""

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["basis"] = getattr(self.instance, "shipment", None) if self.instance.pk else None
        return kwargs


CustomerReturnLineFormSet = inlineformset_factory(
    CustomerReturn, CustomerReturnLine, form=CustomerReturnLineForm, formset=CustomerReturnLineBaseFormSet,
    extra=0, can_delete=True,
)
