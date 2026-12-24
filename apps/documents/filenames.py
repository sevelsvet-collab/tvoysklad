"""Имена печатных форм: «ТОРГ-12 № 00009 от 03.12.2026.pdf».

Название документа (document_title) — вид, номер и дата. Оно же — заголовок
HTML-страницы печати (<title>): браузер предлагает его как имя при «Сохранить
как PDF», но это лишь подсказка, имя выбирает браузер.

Имя PDF-файла, который отдаёт сервер, задаёт заголовок Content-Disposition
(content_disposition): полное имя в UTF-8 (filename*, RFC 6266 / RFC 8187) и
запасное ASCII-имя транслитом (filename) для программ, которые filename* не
понимают.

В архиве выбранных документов (archive_names) к названию добавляется организация:
номера документов разных организаций совпадают.

Номер документа вводит пользователь. В названии убираются управляющие и
невидимые символы; в имени файла, кроме того, разделители путей и знаки,
запрещённые в именах файлов Windows, заменяются на «_», длина ограничена.
"""
import re
import unicodedata
from collections import Counter
from urllib.parse import quote

# Предел длины имени вместе с расширением, в знаках. Кириллица в UTF-8 — два
# байта на знак: 120 знаков укладываются в предел 255 байт файловых систем.
MAX_CHARS = 120
MAX_NAME_BYTES = 255  # знаки вне кириллицы бывают и по 3–4 байта
# Запрещены в именах файлов Windows; «/» и «\» — разделители путей
FORBIDDEN = set('<>:"/\\|?*')

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya", "№": "No",
}


def _clean(value):
    """Текст без управляющих и невидимых символов, пробелы — одиночные."""
    text = unicodedata.normalize("NFC", str(value or ""))
    out = []
    for char in text:
        category = unicodedata.category(char)
        if category in ("Zs", "Zl", "Zp") or char in "\t\n\r\x0b\x0c":
            out.append(" ")
        elif category.startswith("C"):       # управляющие, форматные (в т. ч. смена направления), прочие
            continue
        else:
            out.append(char)
    return " ".join("".join(out).split())


def document_title(kind, number=None, date=None):
    """«ТОРГ-12 № 00009 от 03.12.2026». Нет номера (или в нём ни буквы, ни
    цифры) или даты — эта часть пропускается."""
    parts = [_clean(kind)]
    number = _clean(number)
    if any(char.isalnum() for char in number):
        parts.append(f"№ {number}")
    if date:
        parts.append(f"от {date:%d.%m.%Y}")
    return " ".join(part for part in parts if part)


def pdf_filename(title):
    """Безопасное имя PDF-файла по названию документа."""
    return _limited("".join("_" if char in FORBIDDEN else char for char in _clean(title)), ".pdf", "Документ")


def _limited(stem, extension, empty):
    # точки и пробелы в конце имени Windows отбрасывает, точка в начале скрывает файл
    stem = stem[:MAX_CHARS - len(extension)].strip(" .")
    return (stem or empty) + extension


def archive_names(documents):
    """Имена PDF в архиве: «ТОРГ-12 № 00009 от 03.12.2026 — ООО «Ромашка».pdf».

    documents — (название документа, организация, id) по порядку. Имена не повторяются: одинаковый
    номер, исторический дубль или совпадение после очистки и обрезки — у каждого из совпавших
    добавляется « (id 57)». Совпадение считается без учёта регистра, как в Windows. Обрезается
    хвост — организация: вид, номер (до 32 знаков) и дата помещаются всегда."""
    documents = list(documents)
    names = [_archive_name(title, organization) for title, organization, _pk in documents]
    for everyone in (False, True):
        # второй проход — если имя с id совпало с чужим обычным именем: id получают все, и
        # повторов быть не может (id разные и стоят в конце имени)
        repeats = {key for key, count in Counter(name.casefold() for name in names).items() if count > 1}
        if not repeats:
            break
        names = [_archive_name(title, organization, f" (id {pk})") if everyone or name.casefold() in repeats else name
                 for name, (title, organization, pk) in zip(names, documents)]
    return names


def _archive_name(title, organization, suffix=""):
    tail = suffix + ".pdf"
    text = " — ".join(part for part in (_clean(title), _clean(organization)) if part)
    text = "".join("_" if char in FORBIDDEN else char for char in text)
    text = re.sub(r"\.{2,}", ".", text)                  # «..» в именах архива не бывает и внутри
    text = text[:MAX_CHARS - len(tail)].encode("utf-8")[:MAX_NAME_BYTES - len(tail.encode("utf-8"))].decode("utf-8", "ignore")
    return (text.strip(" .") or "Документ") + tail


def ascii_filename(filename):
    """Запасное ASCII-имя: транслит кириллицы, прочее — без диакритики или «_»."""
    stem, dot, extension = filename.rpartition(".")
    if not dot:
        stem, extension = filename, ""
    out = []
    for char in stem:
        lower = char.lower()
        if lower in _TRANSLIT:
            latin = _TRANSLIT[lower]
            out.append(latin.capitalize() if char != lower and latin else latin)
            continue
        plain = unicodedata.normalize("NFKD", char).encode("ascii", "ignore").decode("ascii") or "_"
        # в заголовке имя стоит в кавычках; «%» некоторые программы раскодируют
        out.append("".join(c if 32 <= ord(c) < 127 and c not in '"\\%' else "_" for c in plain))
    return _limited("".join(out), dot + extension, "Document")


def content_disposition(filename, attachment=False):
    """Заголовок Content-Disposition: inline — просмотр в браузере,
    attachment — скачивание. filename должен быть уже безопасным (pdf_filename)."""
    disposition = "attachment" if attachment else "inline"
    return (f'{disposition}; filename="{ascii_filename(filename)}"; '
            f"filename*=UTF-8''{quote(filename, safe='')}")
