import logging
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.functional import cached_property
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, FormView, ListView, UpdateView

from apps.core import return_to, roles
from apps.core.bulk import InvalidIds, back, refuse_ids, selected_ids
from apps.core.forms import ImportForm
from apps.core.listing import ChoiceFilter, FilteredListMixin, PeriodFilter, TextFilter, organizations
from apps.core.models import Organization
from apps.core.permissions import RoleRequiredMixin, role_required
from apps.finance.settlements import settlement_pairs
from apps.finance.settlements import totals as settlement_totals

from . import requisites
from .contract_answers import MARKER, PostedAnswers, build_sections, chosen_texts, is_id, save_answers, saved_answers
from .contracts import PLACEHOLDER_GROUPS, build_contract_text
from .documents import counterparty_documents
from .export import contract_docx, contract_filename, contract_pdf
from .forms import (
    BankAccountFormSet, ContactPersonFormSet, ContractForm, ContractTemplateForm, CounterpartyForm,
)
from .importers import import_counterparties
from .models import Contract, ContractTemplate, Counterparty
from .services import BankLookupError, InnLookupError, lookup_bank, lookup_inn

logger = logging.getLogger(__name__)

EDIT_ROLES = [roles.ROLE_ADMIN, roles.ROLE_MANAGER, roles.ROLE_ACCOUNTANT]


def _by_partner_type(qs, value):
    """Покупатели и поставщики включают тех, кто «покупатель и поставщик»."""
    if value in (Counterparty.TYPE_CUSTOMER, Counterparty.TYPE_SUPPLIER):
        return qs.filter(partner_type__in=[value, Counterparty.TYPE_BOTH])
    return qs


def _by_activity(qs, value):
    return {"active": qs.filter(is_active=True), "archived": qs.filter(is_active=False)}.get(value, qs)


ARCHIVE_ACTIONS = [
    {"label": "В архив", "url": "counterparty_bulk", "kwargs": {"action": "archive"}, "icon": "bi-archive"},
    {"label": "Вернуть из архива", "url": "counterparty_bulk", "kwargs": {"action": "restore"},
     "icon": "bi-arrow-counterclockwise"},
]


class CounterpartyListView(FilteredListMixin, RoleRequiredMixin, ListView):
    # список — тем же ролям, что открывают карточку (apps/core/tests_list_print_roles.py)
    allowed_roles = EDIT_ROLES
    model = Counterparty
    template_name = "partners/counterparty_list.html"
    context_object_name = "counterparties"
    search_fields = ("name", "full_name", "inn", "phone", "email")
    search_placeholder = "Наименование, ИНН, телефон, e-mail"
    list_filters = [
        ChoiceFilter("type", "Тип", choices=[(Counterparty.TYPE_CUSTOMER, "Покупатели"),
                                             (Counterparty.TYPE_SUPPLIER, "Поставщики")], apply=_by_partner_type),
        ChoiceFilter("kind", "Форма", choices=Counterparty.KIND_CHOICES),
        TextFilter("inn", "ИНН"),
        ChoiceFilter("active", "Показывать", choices=[("active", "Действующие"), ("archived", "Архивные")],
                     apply=_by_activity),
    ]
    bulk_actions = ARCHIVE_ACTIONS

    def get_queryset(self):
        return self.filter_queryset(Counterparty.objects.all())

    def get_template_names(self):
        # HTMX-запрос (живой поиск) получает только строки таблицы
        if self.request.headers.get("HX-Request"):
            return ["partners/_counterparty_rows.html"]
        return [self.template_name]


class CounterpartyEditBase(RoleRequiredMixin):
    """Общая логика создания/редактирования: форма + формсеты счетов и договоров."""

    allowed_roles = EDIT_ROLES
    model = Counterparty
    form_class = CounterpartyForm
    template_name = "partners/counterparty_form.html"
    success_url = reverse_lazy("counterparty_list")

    @cached_property
    def return_to(self):
        """Куда ведёт «Закрыть»: документ или список, откуда открыта карточка (параметр back,
        apps/core/return_to.py); без него — список контрагентов."""
        return return_to.ReturnTo(self.request, "counterparty_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["close_url"] = self.return_to.url
        if "bank_formset" not in ctx:
            ctx["bank_formset"] = BankAccountFormSet(instance=self.object, prefix="banks")
        if "contact_formset" not in ctx:
            ctx["contact_formset"] = ContactPersonFormSet(instance=self.object, prefix="contacts")
        if self.object is not None:
            ctx["documents"] = counterparty_documents(self.object)
            # тот же расчёт, что в отчёте «Взаиморасчёты»; только чтение
            ctx["settlement_pairs"] = settlement_pairs(counterparty=self.object)
            ctx["settlement_totals"] = settlement_totals(ctx["settlement_pairs"])
            ctx["contracts"] = self.object.contracts.select_related("template", "organization")
        return ctx

    def form_valid(self, form):
        is_create = self.object is None
        bank_formset = BankAccountFormSet(self.request.POST, instance=self.object, prefix="banks")
        contact_formset = ContactPersonFormSet(self.request.POST, instance=self.object, prefix="contacts")
        if not (bank_formset.is_valid() and contact_formset.is_valid()):
            return self.render_to_response(self.get_context_data(
                form=form, bank_formset=bank_formset, contact_formset=contact_formset,
            ))
        # При создании — проверка на дубликаты (по ИНН/телефону/названию),
        # пока пользователь не подтвердил «Всё равно создать».
        if is_create and self.request.POST.get("confirm_duplicate") != "1":
            duplicates = _find_duplicates(form)
            if duplicates:
                return self.render_to_response(self.get_context_data(
                    form=form, bank_formset=bank_formset,
                    contact_formset=contact_formset, duplicates=duplicates,
                ))
        self.object = form.save()
        for fs in (bank_formset, contact_formset):
            fs.instance = self.object
            fs.save()
        messages.success(self.request, "Контрагент сохранён")
        # Остаёмся на карточке (не выбрасываем в список) — удобно дозаполнять;
        # место возврата («Закрыть») сохраняется
        query = self.return_to.query
        if self.request.GET.get("embed"):
            query += ("&" if query else "?") + "embed=1"   # во встроенном режиме (в модалке документа) не теряем его
        return redirect(reverse("counterparty_edit", args=[self.object.pk]) + query)


def _find_duplicates(form):
    """Ищет уже существующих контрагентов с тем же ИНН, телефоном или названием."""
    inn = (form.cleaned_data.get("inn") or "").strip()
    phone = (form.cleaned_data.get("phone") or "").strip()
    name = (form.cleaned_data.get("name") or "").strip()
    query = Q()
    if inn:
        query |= Q(inn=inn)
    if phone:
        query |= Q(phone=phone)
    if name:
        query |= Q(name__iexact=name)
    if not query:
        return Counterparty.objects.none()
    return list(Counterparty.objects.filter(query)[:10])


class CounterpartyCreateView(CounterpartyEditBase, CreateView):
    pass


class CounterpartyUpdateView(CounterpartyEditBase, UpdateView):
    pass


@login_required
def inn_lookup(request):
    """Подтягивает реквизиты по ИНН (DaData) для кнопки «Заполнить по ИНН»."""
    try:
        data = lookup_inn(request.GET.get("inn", ""))
        return JsonResponse({"ok": True, "data": data})
    except InnLookupError as exc:
        return JsonResponse({"ok": False, "error": str(exc)})


@login_required
def bank_lookup(request):
    """Подтягивает наименование банка и корр. счёт по БИК (DaData)."""
    try:
        data = lookup_bank(request.GET.get("bik", ""))
        return JsonResponse({"ok": True, "data": data})
    except BankLookupError as exc:
        return JsonResponse({"ok": False, "error": str(exc)})


# ---------- Договоры ----------

@login_required
def contract_questions(request):
    """Блок вопросов конструктора — подгружается при выборе вида договора."""
    raw = request.GET.get("template", "")
    if raw and not is_id(raw):
        return HttpResponseBadRequest("Неверный вид договора")
    template = ContractTemplate.objects.filter(pk=raw).first() if raw else None
    sections = build_sections(template) if template else []
    return render(request, "partners/_contract_questions.html",
                  {"sections": sections, "template": template})


def _template_by_raw(raw):
    return ContractTemplate.objects.filter(pk=raw).first() if is_id(raw) else None


BANK_UNCLEAR = {
    requisites.NO_MAIN: "банковских счетов несколько, основной не отмечен — счёт в договор не подставлен",
    requisites.SEVERAL_MAIN: "основными отмечены несколько банковских счетов — счёт в договор не подставлен",
}


def _contract_gaps(user, template, texts, organization, counterparty):
    """Чего не хватает договору — строки уведомления над формой (partners/_contract_requisites.html).
    organization и counterparty — значения полей формы. Карточку организации открывает только администратор."""
    def record(model, raw):
        raw = getattr(raw, "pk", raw)               # начальное значение поля бывает самой записью
        return model.objects.filter(pk=raw).first() if is_id(raw) else None

    rows = []
    for side in requisites.contract_gaps(template, texts, record(Organization, organization),
                                         record(Counterparty, counterparty)):
        ours = side.key == "organization"
        allowed = not ours or user.has_role(roles.ROLE_ADMIN)
        rows.append({
            "title": "Наша организация" if ours else "Контрагент", "name": side.name, "missing": side.missing,
            "bank": BANK_UNCLEAR.get(side.bank, ""),
            "url": reverse(f"{side.key}_edit", args=[side.pk]) if allowed else "",
        })
    return rows


@require_POST
@role_required(*EDIT_ROLES)
def contract_requisites(request):
    """Уведомление о незаполненных реквизитах по тому, что сейчас на странице договора, — после выбора стороны
    или условия и после правки карточки в окне. Ничего не записывает; сама форма на странице не меняется."""
    template = _template_by_raw(request.POST.get(MARKER)) or _template_by_raw(request.POST.get("template"))
    texts = chosen_texts(PostedAnswers(template, request.POST).sections())
    return render(request, "partners/_contract_requisites.html", {"gaps": _contract_gaps(
        request.user, template, texts, request.POST.get("organization"), request.POST.get("counterparty"))})


CHANGED_KIND_NOT_LOADED = (
    "Вид договора изменился, но его условия на страницу не загрузились. Договор не сохранён. "
    "Возвращён вид «{name}» с условиями, заполненными на странице; чтобы сменить вид, выберите его ещё раз."
)
FOREIGN_ANSWERS = (
    "Условия на странице не относятся к виду договора «{name}». Договор не сохранён — "
    "обновите страницу и проверьте условия."
)
SAVE_FAILED = (
    "Договор не сохранён: не удалось записать данные. Изменения в базе отменены, введённое осталось "
    "на странице — попробуйте сохранить ещё раз. Если ошибка повторится, сообщите администратору."
)


def _contract_templates():
    return ContractTemplate.objects.values_list("pk", "name")


class ContractListView(FilteredListMixin, RoleRequiredMixin, ListView):
    allowed_roles = EDIT_ROLES
    model = Contract
    template_name = "partners/contract_list.html"
    context_object_name = "contracts"
    search_fields = ("number", "name", "counterparty__name", "subject")
    search_placeholder = "Номер, название, контрагент"
    list_filters = [
        PeriodFilter(),
        TextFilter("partner", "Контрагент", "counterparty__name", placeholder="Наименование"),
        ChoiceFilter("template", "Вид договора", "template_id", _contract_templates),
        ChoiceFilter("organization", "Организация", "organization_id", organizations),
    ]
    bulk_actions = [{
        "label": "Удалить", "url": "contract_bulk_delete", "icon": "bi-trash", "danger": True, "ok": "Удалить",
        "confirm": "Удалить выбранные договоры? Отменить удаление нельзя.",
    }]

    def get_queryset(self):
        return self.filter_queryset(Contract.objects.select_related("counterparty", "organization", "template"))


class ContractEditBase(RoleRequiredMixin):
    allowed_roles = EDIT_ROLES
    model = Contract
    form_class = ContractForm
    template_name = "partners/contract_form.html"

    def get_initial(self):
        initial = super().get_initial()
        partner = self.request.GET.get("partner")  # создание из карточки контрагента
        if partner:
            initial["counterparty"] = partner
        if not (self.object and self.object.pk):
            # Вид договора подставляем сразу — иначе конструктор пуст и непонятно,
            # куда вводить условия. Выбранный вид показан над списком вопросов.
            template = self.request.GET.get("template")
            if not template:
                first = ContractTemplate.objects.filter(is_active=True).first()
                template = first.pk if first else None
            if template:
                initial["template"] = template
        return initial

    def saved_contract(self):
        """Договор, как он записан в базе. Проверка формы меняет self.object в памяти:
        заголовок, ссылка на скан и предпросмотр показывают сохранённое, а не отправленное."""
        if not hasattr(self, "_saved"):
            pk = self.object.pk if self.object is not None else None
            self._saved = Contract.objects.select_related("template").filter(pk=pk).first() if pk else None
        return self._saved

    def posted_answers(self, form):
        """Ответы конструктора из отправленной формы — один разбор на запрос.

        Вопросы показываются того вида договора, условия которого были на странице
        (скрытое поле constructor_template); без него — выбранного в форме.
        """
        if getattr(self, "_posted", None) is None:
            saved = self.saved_contract()
            selected = getattr(form, "cleaned_data", {}).get("template")
            shown = (_template_by_raw(form.data.get(MARKER)) or selected
                     or _template_by_raw(form.data.get("template")) or (saved.template if saved else None))
            self._posted = PostedAnswers(shown, form.data, saved_answers(shown, saved))
            self._general = []
            if selected and shown and selected != shown:
                # На странице — условия прежнего вида. Сочетание «новый вид + старые условия»
                # не сохраняем и не показываем: в поле снова вид, условия которого на странице.
                self._general.append(CHANGED_KIND_NOT_LOADED.format(name=shown.name))
                form.data = form.data.copy()
                form.data["template"] = str(shown.pk)
            elif shown and not self._posted.belongs_to_page:
                self._general.append(FOREIGN_ANSWERS.format(name=shown.name))
        return self._posted

    def scan_to_reselect(self, form):
        """Выбранный файл скана, который после ошибки нужно выбрать снова: браузер не
        возвращает файл в поле после перезагрузки формы. Отклонённый файл объясняет ошибка поля."""
        upload = self.request.FILES.get("scan")
        if upload is None or form.errors.get("scan"):
            return None
        return upload.name

    @staticmethod
    def error_items(form, question_errors):
        """Сводка «Договор не сохранён»: общие ошибки без привязки, ошибки полей и пунктов — со ссылкой."""
        items = [{"message": message} for message in form.non_field_errors()]
        for field in form:
            if field.errors:
                message = " ".join(field.errors)
                items.append({"label": field.label, "message": message[:1].lower() + message[1:],
                              "target": field.auto_id})
        for item in question_errors:
            question = item["question"]
            items.append({"label": f"Пункт «{question.title}»", "section": question.section,
                          "message": item["error"], "target": f"q{question.pk}"})
        return items

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        form = ctx["form"]
        saved = self.saved_contract()
        ctx["saved"] = saved
        question_errors = []
        if form.is_bound:
            # После ошибки — то, что отправил пользователь, а не сохранённое и не варианты по умолчанию
            posted = self.posted_answers(form)
            template, sections = posted.template, posted.sections()
            question_errors = posted.question_errors
            ctx["scan_reselect"] = self.scan_to_reselect(form)
        else:
            template = (saved.template if saved and saved.template
                        else _template_by_raw(form.initial.get("template")))
            sections = build_sections(template, saved) if template else []
        if template:
            ctx["template"], ctx["sections"] = template, sections
        if saved and saved.template:
            ctx["preview"] = build_contract_text(saved)
        # сохранённый договор — его условия, как они записаны; иначе — выбранное на странице
        texts = ([answer.text for answer in saved.answers.select_related("option")] if saved and not form.is_bound
                 else chosen_texts(sections))
        ctx["gaps"] = _contract_gaps(self.request.user, template, texts, form["organization"].value(),
                                     form["counterparty"].value())
        ctx["error_items"] = self.error_items(form, question_errors)
        return ctx

    def form_invalid(self, form):
        self.posted_answers(form)
        for message in self._general:
            form.add_error(None, message)
        return super().form_invalid(form)

    def form_valid(self, form):
        saved = self.saved_contract()
        posted = self.posted_answers(form)
        if self._general or posted.question_errors:
            return self.form_invalid(form)
        template_changed = bool(saved and saved.template_id != form.cleaned_data["template"].pk)
        try:
            # Договор и его условия — одной транзакцией: при сбое не остаётся
            # частично обновлённого договора или части записанных условий
            with transaction.atomic():
                self.object = form.save()
                save_answers(self.object, posted, template_changed=template_changed)
        except (DatabaseError, OSError):
            logger.exception("Договор не сохранён: сбой записи")
            self._drop_new_scan(form, saved)
            if saved is None:
                # Запись нового договора отменена — страница снова «новый договор»
                form.instance.pk = None
                form.instance._state.adding = True
                self.object = None
            self._general.append(SAVE_FAILED)
            return self.form_invalid(form)
        messages.success(self.request, "Договор сохранён")
        return redirect("contract_edit", pk=self.object.pk)

    @staticmethod
    def _drop_new_scan(form, saved):
        """Новый файл скана пишется в хранилище до записи в базу и откатом базы не удаляется.
        После отката на него ничего не ссылается — убираем его. Прежний скан не трогаем."""
        scan = form.instance.scan
        previous = saved.scan.name if saved and saved.scan else ""
        if "scan" not in form.changed_data or not scan or not getattr(scan, "_committed", False):
            return
        if scan.name and scan.name != previous:
            try:
                scan.storage.delete(scan.name)
            except OSError:
                logger.exception("Не удалось удалить файл скана после отмены записи договора")


class ContractCreateView(ContractEditBase, CreateView):
    pass


class ContractUpdateView(ContractEditBase, UpdateView):
    pass


@role_required(*EDIT_ROLES)
def contract_download(request, pk, fmt="pdf"):
    """Выгрузка договора: PDF или Word. Права те же, что у страниц договора."""
    contract = get_object_or_404(
        Contract.objects.select_related("organization", "counterparty", "template"), pk=pk,
    )
    if not contract.template:
        messages.error(request, "Сначала выберите шаблон договора")
        return redirect("contract_edit", pk=pk)

    if fmt == "docx":
        data = contract_docx(contract)
        content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        filename = contract_filename(contract, "docx")
    else:
        data = contract_pdf(contract, request=request)
        content_type = "application/pdf"
        filename = contract_filename(contract, "pdf")

    response = HttpResponse(data, content_type=content_type)
    disposition = "attachment" if fmt == "docx" or request.GET.get("download") else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{quote(filename)}"'
    return response


@require_POST
@role_required(*EDIT_ROLES)
def contract_bulk_delete(request):
    """Удаление отмеченных договоров из списка."""
    try:
        ids = selected_ids(request, Contract)
    except InvalidIds:
        return refuse_ids(request, "contract_list")
    if not ids:
        messages.warning(request, "Не выбрано ни одного договора")
    else:
        deleted = Contract.objects.filter(pk__in=ids).count()
        Contract.objects.filter(pk__in=ids).delete()
        messages.success(request, f"Удалено договоров: {deleted}")
    return redirect("contract_list")


@require_POST
@role_required(*EDIT_ROLES)
def contract_delete(request, pk):
    contract = get_object_or_404(Contract, pk=pk)
    counterparty_pk = contract.counterparty_id
    contract.delete()
    messages.info(request, "Договор удалён")
    if request.POST.get("back") == "counterparty":
        return redirect("counterparty_edit", pk=counterparty_pk)
    return redirect("contract_list")


# ---------- Шаблоны договоров ----------

class ContractTemplateListView(RoleRequiredMixin, ListView):
    allowed_roles = EDIT_ROLES
    model = ContractTemplate
    template_name = "partners/contract_template_list.html"
    context_object_name = "templates"


class ContractTemplateEditBase(RoleRequiredMixin):
    allowed_roles = EDIT_ROLES
    model = ContractTemplate
    form_class = ContractTemplateForm
    template_name = "partners/contract_template_form.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["placeholder_groups"] = PLACEHOLDER_GROUPS
        return ctx

    def form_valid(self, form):
        self.object = form.save()
        messages.success(self.request, "Шаблон сохранён")
        return redirect("contract_template_edit", pk=self.object.pk)


class ContractTemplateCreateView(ContractTemplateEditBase, CreateView):
    pass


class ContractTemplateUpdateView(ContractTemplateEditBase, UpdateView):
    pass


@require_POST
@role_required(*EDIT_ROLES)
def contract_template_delete(request, pk):
    get_object_or_404(ContractTemplate, pk=pk).delete()
    messages.info(request, "Шаблон удалён")
    return redirect("contract_template_list")


class PartnersImportView(RoleRequiredMixin, FormView):
    allowed_roles = EDIT_ROLES
    form_class = ImportForm
    template_name = "partners/import.html"

    def form_valid(self, form):
        created, updated, errors = import_counterparties(form.cleaned_data["file"])
        messages.success(self.request, f"Импорт завершён: создано {created}, обновлено {updated}")
        for err in errors[:20]:
            messages.error(self.request, err)
        return redirect("partners_import")


@require_POST
@role_required(*EDIT_ROLES)
def counterparty_bulk(request, action):
    """Отмеченные контрагенты: в архив или обратно."""
    try:
        ids = selected_ids(request, Counterparty)
    except InvalidIds:
        return refuse_ids(request, "counterparty_list")
    if not ids:
        messages.warning(request, "Ничего не выбрано")
    elif action in ("archive", "restore"):
        count = Counterparty.objects.filter(pk__in=ids).update(is_active=action == "restore")
        label = "Возвращено из архива" if action == "restore" else "Отправлено в архив"
        messages.success(request, f"{label}: {count}")
    return back(request, reverse("counterparty_list"))
