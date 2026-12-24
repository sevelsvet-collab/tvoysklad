from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.utils import timezone


class User(AbstractUser):
    middle_name = models.CharField("Отчество", max_length=150, blank=True)
    phone = models.CharField("Телефон", max_length=32, blank=True)

    class Meta(AbstractUser.Meta):
        verbose_name = "Пользователь"
        verbose_name_plural = "Пользователи"

    @property
    def role_names(self):
        return list(self.groups.values_list("name", flat=True))

    def has_role(self, *names):
        if self.is_superuser:
            return True
        return self.groups.filter(name__in=names).exists()

    @property
    def display_name(self):
        full = f"{self.first_name} {self.last_name}".strip()
        return full or self.username


class Organization(models.Model):
    """Своё юрлицо/ИП, от имени которого выставляются документы."""

    name = models.CharField("Краткое наименование", max_length=255)
    full_name = models.CharField("Полное наименование", max_length=512, blank=True)
    inn = models.CharField("ИНН", max_length=12, blank=True)
    kpp = models.CharField("КПП", max_length=9, blank=True)
    ogrn = models.CharField("ОГРН/ОГРНИП", max_length=15, blank=True)
    # строка: у кода бывают нули в начале. Нет кода — пусто; ИНН и КПП вместо него не подставляются
    okpo = models.CharField("ОКПО", max_length=14, blank=True, default="", db_default="")
    legal_address = models.CharField("Юридический адрес", max_length=512, blank=True)
    actual_address = models.CharField("Фактический адрес", max_length=512, blank=True)
    phone = models.CharField("Телефон", max_length=64, blank=True)
    email = models.EmailField("E-mail", blank=True)

    bank_name = models.CharField("Банк", max_length=255, blank=True)
    bik = models.CharField("БИК", max_length=9, blank=True)
    bank_account = models.CharField("Расчётный счёт", max_length=20, blank=True)
    corr_account = models.CharField("Корр. счёт", max_length=20, blank=True)

    KIND_LEGAL = "legal"
    KIND_ENTREPRENEUR = "entrepreneur"
    KIND_CHOICES = [
        (KIND_LEGAL, "Юридическое лицо"),
        (KIND_ENTREPRENEUR, "Индивидуальный предприниматель"),
    ]
    kind = models.CharField("Форма", max_length=16, choices=KIND_CHOICES, default=KIND_LEGAL)

    director_name = models.CharField("Руководитель (ФИО)", max_length=255, blank=True)
    director_position = models.CharField("Должность руководителя", max_length=255, blank=True, default="Генеральный директор")
    signatory_basis = models.CharField(
        "Действует на основании", max_length=255, blank=True, default="Устава",
        help_text="Например: Устава, Свидетельства о регистрации, Доверенности № 5 от 01.01.2026",
    )
    accountant_name = models.CharField("Главный бухгалтер (ФИО)", max_length=255, blank=True)
    # Подписанты ТОРГ-12, если это не руководитель. Пусто — отпуск разрешает руководитель, а строка
    # «Отпуск груза произвел» остаётся для подписи от руки (apps/documents/torg12.py, signers)
    release_allowed_name = models.CharField("Отпуск груза разрешил (ФИО)", max_length=255, blank=True,
                                            default="", db_default="")
    release_allowed_position = models.CharField("Должность разрешившего отпуск", max_length=255, blank=True,
                                                default="", db_default="")
    released_by_name = models.CharField("Отпуск груза произвёл (ФИО)", max_length=255, blank=True,
                                        default="", db_default="")
    released_by_position = models.CharField("Должность отпустившего груз", max_length=255, blank=True,
                                            default="", db_default="")

    signature = models.ImageField("Подпись (картинка)", upload_to="org/", blank=True, null=True)
    stamp = models.ImageField("Печать (картинка)", upload_to="org/", blank=True, null=True)
    logo = models.ImageField("Логотип", upload_to="org/", blank=True, null=True)

    vat_payer = models.BooleanField("Плательщик НДС", default=True)
    default_vat_rate = models.CharField(
        "НДС по умолчанию", max_length=8,
        choices=[("20", "20%"), ("10", "10%"), ("0", "0%"), ("none", "Без НДС")],
        default="20",
    )
    allow_negative_stock = models.BooleanField("Разрешить продажи в минус (без остатка)", default=False)
    is_default = models.BooleanField("Организация по умолчанию", default=False)
    is_active = models.BooleanField("Действующая", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Организация"
        verbose_name_plural = "Организации"
        ordering = ["-is_default", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.is_default:
            Organization.objects.exclude(pk=self.pk).filter(is_default=True).update(is_default=False)
        super().save(*args, **kwargs)

    @classmethod
    def get_default(cls):
        return cls.objects.filter(is_active=True).order_by("-is_default", "name").first()

    @property
    def charges_vat(self):
        """Выставляет ли фирма НДС. Неплательщик (УСН) или «Без НДС» — нет."""
        return self.vat_payer and self.default_vat_rate != "none"

    @property
    def line_vat_default(self):
        """Ставка для новой строки документа и нового товара."""
        return self.default_vat_rate if self.charges_vat else "none"

    def vat_for(self, product_rate):
        """Ставка строки: у плательщика — из карточки товара (бывают товары
        по 10%), у неплательщика — всегда «Без НДС»."""
        if not self.charges_vat:
            return "none"
        return product_rate or self.default_vat_rate


class Warehouse(models.Model):
    name = models.CharField("Наименование", max_length=255)
    address = models.CharField("Адрес", max_length=512, blank=True)
    is_default = models.BooleanField("Склад по умолчанию", default=False)
    is_active = models.BooleanField("Действующий", default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Склад"
        verbose_name_plural = "Склады"
        ordering = ["-is_default", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.is_default:
            Warehouse.objects.exclude(pk=self.pk).filter(is_default=True).update(is_default=False)
        super().save(*args, **kwargs)

    @classmethod
    def get_default(cls):
        return cls.objects.filter(is_active=True).order_by("-is_default", "name").first()


class DocumentNumber(models.Model):
    """Счётчик номеров документов: свой ряд на организацию, тип документа и год.

    last_number — bigint (core.0009): номера до 18 значащих цифр (apps/core/numbering.py,
    MAX_VALUE) и следующий за ними помещаются на PostgreSQL и SQLite без переполнения."""

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    doc_type = models.CharField("Тип документа", max_length=32)
    year = models.PositiveIntegerField("Год")
    last_number = models.PositiveBigIntegerField("Последний номер", default=0)

    class Meta:
        verbose_name = "Нумератор документов"
        verbose_name_plural = "Нумераторы документов"
        constraints = [
            models.UniqueConstraint(fields=["organization", "doc_type", "year"], name="uniq_doc_number"),
        ]

    def __str__(self):
        return f"{self.organization} / {self.doc_type} / {self.year}: {self.last_number}"

    @classmethod
    def register_manual(cls, organization, doc_type, number):
        """Номер введён вручную. Если он числовой и больше счётчика — двигаем
        счётчик, чтобы автонумерация не выдала этот номер повторно.

        Числом считаются только цифры 0–9 и не больше 18 значащих
        (apps/core/numbering.py, number_key, MAX_DIGITS): «²» и арабские цифры —
        текст, числа длиннее 18 цифр счётчик не трогают — у видов, которые
        нумеруются по-прежнему (раньше — ошибка сервера или переполнение поля
        счётчика). Счета покупателям так не нумеруются: там такой номер
        отклоняется до записи."""
        from .numbering import number_key

        value = number_key(number)[1]
        if value is None:
            return
        year = timezone.localdate().year
        with transaction.atomic():
            counter, _ = cls.objects.select_for_update().get_or_create(
                organization=organization, doc_type=doc_type, year=year,
            )
            if value > counter.last_number:
                counter.last_number = value
                counter.save(update_fields=["last_number"])

    @classmethod
    def next_number(cls, organization, doc_type):
        """Выдаёт следующий номер вида '00001' атомарно."""
        year = timezone.localdate().year
        with transaction.atomic():
            counter, _ = cls.objects.select_for_update().get_or_create(
                organization=organization, doc_type=doc_type, year=year,
            )
            counter.last_number += 1
            counter.save(update_fields=["last_number"])
            return f"{counter.last_number:05d}"


class NumberingSetting(models.Model):
    """Режим нумерации вида документа (apps/core/numbering.py, docs/organization-numbering-plan.md).

    Строка вида — ещё и блокировка его ряда номеров: выдача, проверка и запись номера,
    переключение режима и повышение следующего номера берут её SELECT … FOR UPDATE.
    Пока по новым правилам нумеруются только счета покупателям; остальные виды — как раньше."""

    MODE_ORGANIZATION = "organization"
    MODE_SHARED = "shared"
    MODE_CHOICES = [
        (MODE_ORGANIZATION, "Раздельная: свой ряд у каждой организации"),
        (MODE_SHARED, "Общая для всех организаций"),
    ]

    doc_type = models.CharField("Вид документа", max_length=32, unique=True)
    mode = models.CharField("Режим", max_length=16, choices=MODE_CHOICES, default=MODE_ORGANIZATION)
    changed_at = models.DateTimeField("Изменён", null=True, blank=True)
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                   verbose_name="Кем изменён")

    class Meta:
        verbose_name = "Режим нумерации"
        verbose_name_plural = "Режимы нумерации"
        constraints = [
            models.CheckConstraint(condition=models.Q(mode__in=["organization", "shared"]),
                                   name="numbering_setting_mode_valid"),
        ]

    def __str__(self):
        return f"{self.doc_type}: {self.get_mode_display()}"


class SharedDocumentNumber(models.Model):
    """Общий счётчик вида документа за год — для общего режима (NumberingSetting.MODE_SHARED).

    Счётчики организаций — DocumentNumber, как раньше (поле значения расширено до bigint).
    Значение здесь меняют выдача номера в общем режиме и повышение следующего номера; уменьшается
    оно только откатом транзакции."""

    doc_type = models.CharField("Вид документа", max_length=32)
    year = models.PositiveIntegerField("Год")
    last_number = models.PositiveBigIntegerField("Последний номер", default=0)

    class Meta:
        verbose_name = "Общий нумератор документов"
        verbose_name_plural = "Общие нумераторы документов"
        constraints = [
            models.UniqueConstraint(fields=["doc_type", "year"], name="uniq_shared_doc_number"),
        ]

    def __str__(self):
        return f"все организации / {self.doc_type} / {self.year}: {self.last_number}"


class UsedNumber(models.Model):
    """Учёт использованных номеров: номер, который был у сохранённого документа, остаётся
    занятым и после удаления документа или смены его номера, организации или года.

    Строка — «в ряду организации за год этот номер использован» (key — номер для сравнения:
    «120» и «00120» — один номер, apps/core/numbering.py, number_key). doc_id — документ,
    который получил номер; его повторное сохранение со своим номером не конфликтует. Связи
    с документом нет намеренно: удаление документа не удаляет запись. Записи номеров,
    выданных до учёта (до миграции), восстановлены только по существующим документам —
    номера удалённых раньше документов здесь не появятся (ограничение, docs).

    Уникальность (вид, год, организация, номер) — защита на уровне базы внутри организации:
    в обоих режимах один номер в ряду организации записывается один раз."""

    doc_type = models.CharField("Вид документа", max_length=32)
    year = models.PositiveIntegerField("Год")
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="+",
                                     verbose_name="Организация")
    key = models.CharField("Номер для сравнения", max_length=40)
    value = models.PositiveBigIntegerField("Числовое значение", null=True, blank=True)   # None — текст или число больше MAX_VALUE
    number = models.CharField("Номер", max_length=64)
    doc_id = models.PositiveBigIntegerField("Документ (id)")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Использованный номер"
        verbose_name_plural = "Использованные номера"
        constraints = [
            models.UniqueConstraint(fields=["doc_type", "year", "organization", "key"], name="uniq_used_number"),
        ]
        indexes = [
            models.Index(fields=["doc_type", "year", "key"], name="used_number_shared"),
            models.Index(fields=["doc_type", "doc_id"], name="used_number_doc"),
        ]

    def __str__(self):
        return f"{self.organization_id} / {self.doc_type} / {self.year}: {self.number}"


class NumberingChange(models.Model):
    """Журнал нумерации: переключения режима, повышения следующего номера и повторные
    использования номера с подтверждения администратора (apps/core/numbering.py, Reuse).
    Только добавление: записи не меняются и не удаляются программой.

    Повторное использование — единственное место, где остаётся прежняя выдача номера: запись учёта
    (UsedNumber) переходит к новому документу. Поля для него необязательны или имеют умолчание в
    самой базе — прежняя версия программы записывает режим и следующий номер и на этой схеме."""

    ACTION_MODE = "mode"
    ACTION_NEXT = "next"
    ACTION_REUSE = "reuse"
    ACTION_CHOICES = [(ACTION_MODE, "Режим"), (ACTION_NEXT, "Следующий номер"),
                      (ACTION_REUSE, "Повторное использование номера")]

    doc_type = models.CharField("Вид документа", max_length=32)
    action = models.CharField("Действие", max_length=8, choices=ACTION_CHOICES)
    year = models.PositiveIntegerField("Год", null=True, blank=True)
    organization = models.ForeignKey(Organization, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+", verbose_name="Организация")
    scope = models.CharField("Область", max_length=300, blank=True)
    old_value = models.CharField("Было", max_length=100, blank=True)
    new_value = models.CharField("Стало", max_length=100, blank=True)
    coincidences = models.PositiveIntegerField("Совпадений у разных организаций", null=True, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                             verbose_name="Пользователь")
    number = models.CharField("Номер", max_length=64, blank=True, default="", db_default="")
    document_id = models.PositiveBigIntegerField("Новый документ (id)", null=True, blank=True)
    previous_document_id = models.PositiveBigIntegerField("Прежний документ (id)", null=True, blank=True)
    previous_issued_at = models.DateTimeField("Прежняя запись в учёте", null=True, blank=True)
    reason = models.CharField("Причина", max_length=300, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Изменение нумерации"
        verbose_name_plural = "Журнал нумерации"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.doc_type} {self.get_action_display()}: {self.old_value} → {self.new_value}"


def current_time():
    """Время документа по умолчанию — сейчас, без секундных долей."""
    return timezone.localtime().time().replace(microsecond=0)


def assign_document_number(doc, doc_type, **scope):
    """Номер документа: введённый вручную сохраняем, пустой — присваиваем
    следующий свободный в серии (организация + вид документа + год).

    scope — дополнительное разделение серии (например, приход и расход
    нумеруются отдельно: kind=...).
    """
    if not doc.organization_id:
        return
    if doc.number:
        DocumentNumber.register_manual(doc.organization, doc_type, doc.number)
        return
    siblings = type(doc).objects.filter(
        organization_id=doc.organization_id, date__year=doc.date.year, **scope,
    ).exclude(pk=doc.pk)
    while True:
        number = DocumentNumber.next_number(doc.organization, doc_type)
        if not siblings.filter(number=number).exists():  # вдруг занят вручную
            doc.number = number
            return


class SubmitToken(models.Model):
    """Одноразовый токен формы создания документа.

    Двойной клик по «Сохранить» отправляет форму дважды. Второй запрос с тем же
    токеном не создаёт документ, а ведёт на уже созданный. Уникальный индекс
    срабатывает и при одновременных запросах.
    """

    token = models.CharField(max_length=64, unique=True)
    url = models.CharField(max_length=512, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Токен отправки формы"
        verbose_name_plural = "Токены отправки форм"


class ListPreference(models.Model):
    """Запомненный вид списка раздела у пользователя: фильтры, поиск, сортировка,
    размер страницы (apps/core/listing.py, list_section представления списка).

    Хранится на сервере, отдельно для каждого пользователя и раздела, поэтому
    переживает перезагрузку и перезапуск браузера и не смешивается между
    пользователями одного браузера. Номер страницы и прокрутка сюда не входят:
    они свои у каждой вкладки (адрес списка и static/js/list.js)."""

    # 4096 — не короче строки запроса, которую пропускает рабочий сервер (gunicorn, 4094 байта):
    # любой показанный им список помещается целиком
    MAX_QUERY = 4096

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="list_preferences")
    section = models.CharField(max_length=40)
    query = models.CharField(max_length=MAX_QUERY, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Вид списка пользователя"
        verbose_name_plural = "Виды списков пользователей"
        constraints = [models.UniqueConstraint(fields=["user", "section"], name="list_preference_user_section")]


class SectionPreference(models.Model):
    """Что открывает раздел верхнего меню у пользователя (apps/core/sections.py).

    last — вкладка, список которой сотрудник открывал последним; start — вкладка, которую он
    выбрал открывать всегда (пусто — последнюю). Хранятся только коды вкладок из закрытого
    списка sections.SECTIONS, не адреса; неизвестный или недоступный код при открытии раздела
    не используется. Хранится на сервере: одно и то же на всех устройствах сотрудника."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="section_preferences")
    section = models.CharField(max_length=40)
    last = models.CharField(max_length=40, blank=True)
    start = models.CharField(max_length=40, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Начальная вкладка раздела"
        verbose_name_plural = "Начальные вкладки разделов"
        constraints = [models.UniqueConstraint(fields=["user", "section"], name="section_preference_user_section")]


class ReturnContext(models.Model):
    """Состояние списка для места возврата карточки, когда фильтры не помещаются в адрес
    (apps/core/return_to.py: шаг «list~<ссылка>»).

    Хранится только строка параметров списка — фильтры, поиск, сортировка, размер и номер
    страницы; содержимого документов нет. Запись принадлежит пользователю: по чужой ссылке
    ничего не находится. Запись не меняется: то же состояние — та же ссылка, другое — другая,
    поэтому вкладки не перезаписывают друг другу место возврата. Размер ограничен
    (MAX_QUERY), записей у пользователя — не больше return_to.KEEP_CONTEXTS, неиспользуемые
    дольше return_to.CONTEXT_DAYS удаляются."""

    MAX_QUERY = ListPreference.MAX_QUERY

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="return_contexts")
    token = models.CharField(max_length=32, unique=True)
    digest = models.CharField(max_length=64)            # sha256 строки — поиск того же состояния
    query = models.CharField(max_length=MAX_QUERY)
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Контекст возврата в список"
        verbose_name_plural = "Контексты возврата в список"
        constraints = [models.UniqueConstraint(fields=["user", "digest"], name="return_context_user_digest")]
        indexes = [models.Index(fields=["user", "used_at"], name="return_context_user_used")]
