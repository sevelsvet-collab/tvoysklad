"""Формы заказа. Это только разбор ввода: правила проверяет services."""
from django import forms
from django.contrib.auth import get_user_model
from django.forms import formset_factory

from apps.catalog.models import Product
from apps.core.models import Organization
from apps.partners.models import Counterparty
from apps.sales.forms import customers

from .access import order_staff
from .services import ACTION_MAX, CONDITION_MAX, LINES_MAX, TITLE_MAX, OrderData

# Поля, которые форма не принимает никогда: их подмена в POST отклоняет запрос целиком.
NEVER_POSTED = ("author", "author_id", "status", "number", "date", "id", "pk", "created_at", "work_started_at",
                "completed_at", "cancelled_at", "condition_done_at", "condition_done_by", "paid", "paid_amount")


def forged_fields(post, extra=()):
    return sorted(name for name in (*NEVER_POSTED, *extra) if name in post)


class UserChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.display_name


def date_field(label):
    return forms.DateField(label=label, required=False, input_formats=["%Y-%m-%d"],
                           widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}, format="%Y-%m-%d"))


class OrderForm(forms.Form):
    title = forms.CharField(label="Название", max_length=TITLE_MAX,
                            widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}))
    description = forms.CharField(label="Описание потребности", required=False,
                                  widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}))
    organization = forms.ModelChoiceField(label="Организация", queryset=Organization.objects.none(),
                                          widget=forms.Select(attrs={"class": "form-select"}))
    customer = forms.ModelChoiceField(
        label="Клиент", queryset=Counterparty.objects.none(),
        error_messages={"invalid_choice": "Клиент в архиве, удалён или не отмечен как покупатель — выберите другого"})
    responsible = UserChoiceField(label="Ответственный", queryset=get_user_model().objects.none(),
                                  widget=forms.Select(attrs={"class": "form-select"}))
    desired_date = date_field("Желаемый срок")
    next_action = forms.CharField(label="Следующее действие", max_length=ACTION_MAX, required=False,
                                  widget=forms.TextInput(attrs={"class": "form-control"}))
    next_action_date = date_field("Дата следующего действия")
    condition = forms.CharField(label="Дополнительное условие", max_length=CONDITION_MAX, required=False,
                                widget=forms.TextInput(attrs={"class": "form-control",
                                                              "placeholder": "Например: клиент открывает счёт в банке"}))
    condition_owner = UserChoiceField(label="Ответственный за условие", queryset=get_user_model().objects.none(),
                                      required=False, widget=forms.Select(attrs={"class": "form-select"}))
    condition_due = date_field("Срок напоминания")
    version = forms.IntegerField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, order=None, user=None, **kwargs):
        if order is not None:
            kwargs["initial"] = {name: getattr(order, name) for name in (
                "title", "description", "organization", "customer", "desired_date", "next_action", "next_action_date",
                "condition", "condition_owner", "condition_due", "version")}
        super().__init__(*args, **kwargs)
        self.order = order
        organizations, clients, staff = Organization.objects.filter(is_active=True), customers(), order_staff()
        if order is not None:               # прежние значения остаются выбираемыми, даже если ушли в архив
            organizations = Organization.objects.filter(is_active=True) | Organization.objects.filter(
                pk=order.organization_id)
            clients = Counterparty.objects.filter(pk__in=clients.values("pk")) | Counterparty.objects.filter(
                pk=order.customer_id)
            del self.fields["responsible"]      # меняется отдельным действием — с причиной
        else:
            self.fields["responsible"].queryset = staff
            if user is not None and not self.is_bound:
                self.fields["responsible"].initial = user.pk
                default = Organization.get_default()
                self.fields["organization"].initial = default.pk if default else None
        self.fields["organization"].queryset = organizations
        self.fields["customer"].queryset = clients
        self.fields["condition_owner"].queryset = staff if order is None or order.condition_owner_id is None else (
            get_user_model().objects.filter(pk__in=staff.values("pk"))
            | get_user_model().objects.filter(pk=order.condition_owner_id))
        self.fields["condition_owner"].empty_label = "— ответственный за заказ —"

    @property
    def selected_customer(self):
        """Клиент для поля живого поиска: выбранный в запросе, иначе — из заказа или адреса."""
        value = self["customer"].value()
        pk = getattr(value, "pk", value)
        if not str(pk or "").isdigit():
            return None
        return Counterparty.objects.filter(pk=pk).first()

    def order_data(self, lines):
        data = self.cleaned_data
        return OrderData(
            title=data["title"], description=data["description"], organization=data["organization"],
            customer=data["customer"], responsible=data.get("responsible"), desired_date=data["desired_date"],
            next_action=data["next_action"], next_action_date=data["next_action_date"],
            condition=data["condition"], condition_owner=data["condition_owner"],
            condition_due=data["condition_due"], lines=lines,
        )


class OrderLineForm(forms.Form):
    product = forms.ModelChoiceField(queryset=Product.objects.all(), widget=forms.HiddenInput, error_messages={
        "required": "Выберите товар или услугу", "invalid_choice": "Товар не найден — выберите другой"})
    quantity = forms.DecimalField(max_digits=15, decimal_places=3, initial=1)
    # пустая цена — «не согласована»; ноль — согласованный ноль
    price = forms.DecimalField(max_digits=15, decimal_places=2, required=False)

    def has_changed(self):
        """Пустая строка для ввода внизу — не позиция. Цена без товара — ошибка, а не пропуск."""
        value = {name: (self.data.get(self.add_prefix(name)) or "").strip() for name in ("product", "price")}
        return bool(value["product"] or value["price"])

    @property
    def chosen(self):
        value = self["product"].value()
        pk = getattr(value, "pk", value)
        return Product.objects.filter(pk=pk).first() if str(pk or "").isdigit() else None


OrderLineFormSet = formset_factory(OrderLineForm, extra=0, can_delete=True, max_num=LINES_MAX,
                                   absolute_max=LINES_MAX + 50)


def lines_of(formset):
    """[(товар, количество, цена | None)] из проверенного набора строк, по порядку."""
    result = []
    for form in formset.forms:
        data = form.cleaned_data
        if data and not data.get("DELETE") and data.get("product"):
            result.append((data["product"], data["quantity"], data["price"]))
    return result


class ResponsibleForm(forms.Form):
    responsible = UserChoiceField(label="Новый ответственный", queryset=get_user_model().objects.none(),
                                  widget=forms.Select(attrs={"class": "form-select form-select-sm"}))
    reason = forms.CharField(label="Причина", widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["responsible"].queryset = order_staff()
