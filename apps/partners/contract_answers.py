"""Ответы конструктора договора: отправленные формой, проверенные и сохранённые.

Один разбор отправленной формы служит трём целям: проверке, сохранению и
повторному показу формы после ошибки. После ошибки на странице остаётся то,
что отправил пользователь, а не сохранённые ответы и не варианты по умолчанию.

Правила выбора — те, что уже заданы вопросом шаблона: вариант должен быть
из этого вопроса, «Пункт не предусмотрен» — только если вопрос это разрешает
(allow_none), «Свой вариант» — только если разрешает allow_custom. Новых
требований к содержанию договора здесь нет.
"""
from .contracts import default_option, sync_answers

# Вид договора, вопросы которого были на странице (скрытое поле в блоке вопросов).
# По нему видно, что условия на странице относятся к выбранному виду.
MARKER = "constructor_template"

NONE, CUSTOM = "none", "custom"

WRONG_OPTION = "выбранный вариант не относится к этому пункту — выберите вариант ещё раз."
NONE_NOT_ALLOWED = "этот пункт нельзя исключить — выберите вариант."
CUSTOM_NOT_ALLOWED = "свой вариант для этого пункта не предусмотрен — выберите готовую формулировку."
CUSTOM_EMPTY = "напишите свою формулировку или выберите готовый вариант."
NOT_CHOSEN = "выберите вариант."


def initial_choice(question, answer=None):
    """Выбор, который показывает форма без отправки: сохранённый ответ или вариант по умолчанию."""
    if answer is None:
        default = default_option(question)
        return (str(default.pk) if default else NONE), ""
    if answer.is_skipped:
        return NONE, ""
    if answer.custom_text:
        return CUSTOM, answer.custom_text
    return (str(answer.option_id) if answer.option_id else ""), ""


def saved_answers(template, contract):
    """Сохранённые ответы договора на вопросы этого вида договора."""
    if template is None or contract is None or not contract.pk:
        return {}
    answers = contract.answers.filter(question__template=template).select_related("option")
    return {answer.question_id: answer for answer in answers}


def is_id(value):
    """Номер записи: только цифры ASCII (isdigit пропускает «²», который int() не разберёт)."""
    value = str(value or "")
    return value.isascii() and value.isdigit()


def _question_ids(data):
    """Вопросы, по которым в форме есть выбор или свой текст. None — поле с непонятным номером."""
    ids = set()
    for key in data:
        for prefix in ("q_", "custom_"):
            if key.startswith(prefix):
                suffix = key[len(prefix):]
                ids.add(int(suffix) if is_id(suffix) else None)
    return ids


class PostedAnswers:
    """Ответы из отправленной формы по вопросам одного вида договора.

    template — вид договора, вопросы которого были на странице;
    saved — сохранённые ответы {id вопроса: ответ} для вопросов, которых нет в форме.
    """

    def __init__(self, template, data, saved=None):
        self.template = template
        self.questions = list(template.questions.prefetch_related("options")) if template else []
        self.marked = data.get(MARKER) is not None
        self.marker = data.get(MARKER)
        known = {question.id for question in self.questions}
        self.foreign = bool(_question_ids(data) - known)
        self.marker_mismatch = self.marked and (template is None or self.marker != str(template.pk))
        saved = saved or {}

        self.items = []
        for question in self.questions:
            options = {str(option.pk): option for option in question.options.all()}
            raw = data.get(f"q_{question.id}")
            item = {"question": question, "posted": raw is not None, "option": None, "error": "",
                    "custom_error": False}
            if raw is None:
                if self.marked and not self.marker_mismatch:
                    # Блок вопросов был на странице, но ни один вариант не отмечен
                    item["selected"], item["custom_text"] = "", data.get(f"custom_{question.id}", "")
                    item["error"] = NOT_CHOSEN
                else:
                    item["selected"], item["custom_text"] = initial_choice(question, saved.get(question.id))
            else:
                # Текст своего варианта возвращаем как введён — даже если выбран другой вариант
                item["selected"], item["custom_text"] = raw, data.get(f"custom_{question.id}", "")
                if raw == NONE:
                    if not question.allow_none:
                        item["error"] = NONE_NOT_ALLOWED
                elif raw == CUSTOM:
                    if not question.allow_custom:
                        item["error"] = CUSTOM_NOT_ALLOWED
                    elif not item["custom_text"].strip():
                        item["error"], item["custom_error"] = CUSTOM_EMPTY, True
                elif raw in options:
                    item["option"] = options[raw]
                else:
                    item["error"] = WRONG_OPTION
            self.items.append(item)

    @property
    def question_errors(self):
        return [item for item in self.items if item["error"]]

    @property
    def belongs_to_page(self):
        """Условия в форме — вопросы этого вида договора."""
        return not (self.foreign or self.marker_mismatch)

    def sections(self):
        """Разделы для блока вопросов (partners/_contract_questions.html)."""
        sections, current = [], None
        for item in self.items:
            question = item["question"]
            if current is None or current["title"] != question.section:
                current = {"title": question.section, "questions": []}
                sections.append(current)
            current["questions"].append(item)
        return sections


def build_sections(template, contract=None):
    """Блок вопросов без отправленной формы: сохранённые ответы или варианты по умолчанию."""
    saved = saved_answers(template, contract)
    sections, current = [], None
    for question in template.questions.prefetch_related("options"):
        selected, custom_text = initial_choice(question, saved.get(question.id))
        if current is None or current["title"] != question.section:
            current = {"title": question.section, "questions": []}
            sections.append(current)
        current["questions"].append({
            "question": question, "selected": selected, "custom_text": custom_text, "error": "",
        })
    return sections


def chosen_texts(sections):
    """Тексты выбранных на странице условий — по разделам build_sections() или PostedAnswers.sections()."""
    texts = []
    for section in sections:
        for item in section["questions"]:
            if item["selected"] == CUSTOM:
                texts.append(item["custom_text"])
            else:
                texts += [option.body for option in item["question"].options.all() if str(option.pk) == item["selected"]]
    return texts


def save_answers(contract, posted, template_changed=False):
    """Записывает ответы договора. Вызывать внутри той же транзакции, что и сохранение договора.

    При смене вида договора ответы прежнего вида удаляются: договор собирается
    только из условий выбранного вида. Вопросы без ответа в форме получают
    сохранённый ответ или вариант по умолчанию, как и раньше.
    """
    if template_changed:
        contract.answers.exclude(question__template_id=contract.template_id).delete()
    sync_answers(contract)          # ответы по умолчанию для вопросов, которых ещё нет
    if posted is None:
        return
    answers = {answer.question_id: answer
               for answer in contract.answers.filter(question__template_id=contract.template_id)}
    for item in posted.items:
        if not item["posted"]:
            continue
        answer = answers[item["question"].id]
        choice = item["selected"]
        if choice == NONE:
            answer.option, answer.custom_text, answer.is_skipped = None, "", True
        elif choice == CUSTOM:
            answer.option, answer.custom_text, answer.is_skipped = None, item["custom_text"].strip(), False
        else:
            option = item["option"]
            answer.option, answer.custom_text, answer.is_skipped = option, "", False
            answer.body_snapshot = option.body   # снимок: правка шаблона не изменит договор
        answer.save()
