"""Разбор готового PDF для тестов печатных форм: где на листе стоят знаки, линии рамок и картинки.

Текст, который отдаёт pypdf (extract_text, visitor_text), движки группируют по-разному: Chromium —
по фрагменту на ячейку, WeasyPrint — всю строку таблицы одним фрагментом. Поиск значения среди
фрагментов поэтому ничего не говорит о переносе. Здесь содержимое листа выполняется заново: матрицы
cm и Tm, ширины глифов из шрифта (/W, /Widths), отрезки и тонкие прямоугольники рамок, вызовы Do
картинок с заходом во вложенные Form XObject. Ресурсы листа не считаются: WeasyPrint кладёт обе
картинки в общие ресурсы всех листов, а рисует их только на последнем.

Строка текста (Line) — знаки на одной базовой линии между соседними вертикальными линиями рамки.
Без рамки текст двух ячеек делится по промежутку без знака пробела: оба движка рисуют пробелы (и
неразрывные пробелы разрядов) отдельными знаками, а между буквами одного слова промежуток не больше
0,04 кегля. Если движок перестанет рисовать пробелы, слова разойдутся по разным строкам — проверки
целых значений упадут, а не пройдут молча. Ячейка (Cell) — строки текста между одними и теми же
линиями рамки слева, справа, сверху и снизу; если линии сверху или снизу нет, граница — конец боковых
линий (Chromium не рисует нижнюю линию последней строки таблицы на листе, за которым таблица
продолжается; WeasyPrint рисует). Перенесённое значение — две строки текста в одной ячейке;
вылезшее за рамку — разрезано линией рамки и пересекает её (crossings).

Ограничения: текст считается горизонтальным; двухбайтовые коды Type0 — Identity-H (так пишут и
WeasyPrint, и Chromium). Только для тестов: модуль ничего не меняет и при печати не используется.

keep_pdf: если задана переменная PRINT_TEST_PDF_DIR, тесты печатных форм записывают туда каждый
собранный PDF — чтобы при падении на сервере осмотреть именно тот PDF, на котором тест упал.
"""
import math
import os
import pathlib
import re
from dataclasses import dataclass, field

IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
BASELINE_TOL = 0.75  # pt: знаки одной строки текста — базовые линии не дальше этого
RULE_TOL = 0.75  # pt: допуск при сравнении положения линии рамки
THIN = 2.5  # pt: залитый прямоугольник тоньше этого — линия рамки (так рисует Chromium)
GAP_EM = 0.6  # доля кегля: промежуток шире даже со знаком пробела — граница текста двух ячеек без рамки
SPACE_EM = 0.2  # доля кегля: промежуток шире без знака пробела — граница текста двух ячеек без рамки
CORE = (0.15, 0.6)  # доли кегля над базовой линией: «тело» строчных знаков, через него линия не проходит
KEEP_ENV = "PRINT_TEST_PDF_DIR"  # папка, куда тесты печатных форм записывают собранные PDF


def _mul(m, n):
    a, b, c, d, e, f = m
    p, q, r, s, t, u = n
    return (a * p + b * r, a * q + b * s, c * p + d * r, c * q + d * s, e * p + f * r + t, e * q + f * s + u)


def _apply(m, x, y):
    a, b, c, d, e, f = m
    return x * a + y * c + e, x * b + y * d + f


def _num(value):
    return float(value)


def _resolve(value):
    return value.get_object() if hasattr(value, "get_object") else value


def _bytes(value):
    raw = getattr(value, "original_bytes", None)
    if raw is not None:
        return bytes(raw)
    if isinstance(value, bytes):
        return bytes(value)
    return str(value).encode("latin-1", "replace")


def plain(text):
    """Неразрывные пробелы — обычные, пробелы подряд — один."""
    return " ".join(text.replace("\xa0", " ").split())


def _utf16(hex_text):
    if len(hex_text) % 4:
        hex_text = hex_text.rjust(len(hex_text) + 4 - len(hex_text) % 4, "0")
    return bytes.fromhex(hex_text).decode("utf-16-be", "replace")


def _to_unicode(data):
    """Таблица ToUnicode: код глифа → текст (bfchar и bfrange)."""
    text = data.decode("latin-1")
    mapping = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            mapping[int(src, 16)] = _utf16(dst)
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.S):
        for low, high, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]*>|\[[^\]]*\])", block):
            low, high = int(low, 16), int(high, 16)
            if dst.startswith("["):
                for offset, item in enumerate(re.findall(r"<([0-9A-Fa-f]*)>", dst)):
                    mapping[low + offset] = _utf16(item)
            else:
                start, digits = int(dst[1:-1] or "0", 16), max(len(dst) - 2, 4)
                for offset in range(high - low + 1):
                    mapping[low + offset] = _utf16(format(start + offset, f"0{digits}X"))
    return mapping


class _Font:
    """Коды глифов строки PDF → (код, текст, ширина в долях кегля)."""

    def __init__(self, font):
        self.name = str(font.get("/BaseFont", "?")).lstrip("/").split("+")[-1]
        subtype = font.get("/Subtype")
        self.two_byte = subtype == "/Type0"
        self.scale, self.default, self.widths = 0.001, 0.0, {}
        if self.two_byte:
            descendant = _resolve(_resolve(font["/DescendantFonts"])[0])
            self.default = _num(descendant.get("/DW", 1000))
            widths = [_resolve(item) for item in _resolve(descendant.get("/W", []))]
            index = 0
            while index + 1 < len(widths):
                first, following = int(widths[index]), widths[index + 1]
                if isinstance(following, list):
                    for offset, width in enumerate(following):
                        self.widths[first + offset] = _num(_resolve(width))
                    index += 2
                else:
                    for code in range(first, int(following) + 1):
                        self.widths[code] = _num(widths[index + 2])
                    index += 3
        else:
            first = int(font.get("/FirstChar", 0))
            for offset, width in enumerate(_resolve(font.get("/Widths", []))):
                self.widths[first + offset] = _num(_resolve(width))
            if subtype == "/Type3":
                self.scale = _num(_resolve(font["/FontMatrix"])[0])
        unicode = font.get("/ToUnicode")
        self.unicode = _to_unicode(_resolve(unicode).get_data()) if unicode is not None else {}

    def glyphs(self, data):
        step = 2 if self.two_byte else 1
        for index in range(0, len(data) - step + 1, step):
            code = int.from_bytes(data[index:index + step], "big")
            text = self.unicode.get(code)
            if text is None:
                text = "�" if self.two_byte else bytes([code]).decode("cp1252", "replace")
            yield code, text, self.widths.get(code, self.default) * self.scale


@dataclass(frozen=True)
class Glyph:
    """Знак на листе: левый и правый край, базовая линия, кегль — в pt от левого нижнего угла."""
    text: str
    x0: float
    x1: float
    y: float
    size: float
    font: str

    @property
    def mid(self):
        return (self.x0 + self.x1) / 2

    @property
    def blank(self):
        return not self.text.strip()


@dataclass(frozen=True)
class Rule:
    """Отрезок линии рамки (вертикальный или горизонтальный), x0 ≤ x1, y0 ≤ y1."""
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def vertical(self):
        return self.x1 - self.x0 < 0.5 and self.y1 - self.y0 >= 0.5

    @property
    def horizontal(self):
        return self.y1 - self.y0 < 0.5 and self.x1 - self.x0 >= 0.5

    @property
    def x(self):
        return (self.x0 + self.x1) / 2

    @property
    def y(self):
        return (self.y0 + self.y1) / 2

    def covers_y(self, y):
        return self.y0 - RULE_TOL <= y <= self.y1 + RULE_TOL

    def covers_x(self, x):
        return self.x0 - RULE_TOL <= x <= self.x1 + RULE_TOL


@dataclass(frozen=True)
class Box:
    """Рамка выведенной картинки на листе."""
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class Line:
    """Строка текста: знаки одной базовой линии между соседними линиями рамки."""
    page: int
    glyphs: list

    @property
    def x0(self):
        return self.glyphs[0].x0

    @property
    def x1(self):
        return self.glyphs[-1].x1

    @property
    def y(self):
        return self.glyphs[0].y

    @property
    def size(self):
        return max(glyph.size for glyph in self.glyphs)

    @property
    def center(self):
        return self.y + 0.35 * self.size

    @property
    def text(self):
        parts, previous, spaced = [], None, False
        for glyph in self.glyphs:
            if glyph.blank:
                spaced = True
                continue
            if previous is not None and (spaced or glyph.x0 - previous.x1 > SPACE_EM * glyph.size):
                parts.append(" ")
            parts.append(glyph.text)
            previous, spaced = glyph, False
        return plain("".join(parts))


@dataclass
class Cell:
    """Ячейка: строки текста между одними линиями рамки; box — None, если рамки нет со всех сторон."""
    page: int
    lines: list
    box: tuple = None

    @property
    def texts(self):
        return [line.text for line in self.lines]

    @property
    def text(self):
        return " ".join(self.texts)


@dataclass
class PageLayout:
    number: int
    glyphs: list = field(default_factory=list)
    rules: list = field(default_factory=list)
    images: list = field(default_factory=list)
    fonts: set = field(default_factory=set)

    def verticals(self, y):
        return [rule for rule in self.rules if rule.vertical and rule.covers_y(y)]

    def lines(self):
        """Строки текста сверху вниз, слева направо."""
        if getattr(self, "_lines", None) is None:
            self._lines = self._split()
        return self._lines

    def _split(self):
        rows = []
        for glyph in sorted(self.glyphs, key=lambda g: (-g.y, g.x0)):
            if rows and abs(rows[-1][0].y - glyph.y) <= BASELINE_TOL:
                rows[-1].append(glyph)
            else:
                rows.append([glyph])
        result = []
        for row in rows:
            row.sort(key=lambda g: g.x0)
            center = row[0].y + 0.35 * max(g.size for g in row)
            walls = sorted(rule.x for rule in self.verticals(center))
            current, previous, spaced = [], None, False
            for glyph in row:
                if glyph.blank:
                    if current:
                        current.append(glyph)
                        spaced = True
                    continue
                if previous is not None and (
                        glyph.x0 - previous.x1 > (GAP_EM if spaced else SPACE_EM) * max(glyph.size, previous.size)
                        or any(previous.mid < wall < glyph.mid for wall in walls)):
                    result.append(Line(self.number, _trim(current)))
                    current = []
                current.append(glyph)
                previous, spaced = glyph, False
            if current:
                result.append(Line(self.number, _trim(current)))
        return [line for line in result if line.glyphs]

    def cells(self):
        """Строки текста, собранные в ячейки по линиям рамки; строки без рамки — каждая своя ячейка."""
        grouped, result = {}, []
        for line in self.lines():
            box = self._box(line)
            if box is None:
                result.append(Cell(self.number, [line]))
            else:
                key = tuple(round(value, 1) for value in box)
                if key not in grouped:
                    grouped[key] = Cell(self.number, [], box)
                    result.append(grouped[key])
                grouped[key].lines.append(line)
        return result

    def _box(self, line):
        walls = self.verticals(line.center)
        left = [rule for rule in walls if rule.x <= line.x0 + RULE_TOL]
        right = [rule for rule in walls if rule.x >= line.x1 - RULE_TOL]
        if not (left and right):
            return None
        left, right = max(left, key=lambda rule: rule.x), min(right, key=lambda rule: rule.x)
        middle = (line.x0 + line.x1) / 2
        floors = [rule.y for rule in self.rules if rule.horizontal and rule.covers_x(middle)]
        above = [y for y in floors if y > line.center]
        below = [y for y in floors if y < line.center]
        # нет линии сверху или снизу — граница ячейки там, где кончаются её боковые линии
        bottom = max(below) if below else max(left.y0, right.y0)
        top = min(above) if above else min(left.y1, right.y1)
        return left.x, bottom, right.x, top

    def crossings(self):
        """Знаки, через которые проходит линия рамки: вертикальная — между краями знака,
        горизонтальная — через тело знака. Так выглядит текст, вылезший из ячейки."""
        if getattr(self, "_crossings", None) is None:
            self._crossings = self._find_crossings()
        return self._crossings

    def _find_crossings(self):
        found = []
        for glyph in self.glyphs:
            if glyph.blank:
                continue
            center = glyph.y + 0.35 * glyph.size
            low, high = glyph.y + CORE[0] * glyph.size, glyph.y + CORE[1] * glyph.size
            for rule in self.rules:
                if rule.vertical and rule.covers_y(center) and glyph.x0 + 0.3 < rule.x < glyph.x1 - 0.3:
                    found.append((glyph, rule))
                elif rule.horizontal and low < rule.y < high and rule.x0 < glyph.mid < rule.x1:
                    found.append((glyph, rule))
        return found

    def under(self, box, margin=0.0):
        """Строки текста, которые картинка закрывает хотя бы частично."""
        return [line for line in self.lines()
                if line.x0 < box.x1 - margin and line.x1 > box.x0 + margin
                and line.y - 0.2 * line.size < box.y1 - margin and line.y + 0.75 * line.size > box.y0 + margin]


def _trim(glyphs):
    while glyphs and glyphs[-1].blank:
        glyphs.pop()
    return glyphs


class _Interpreter:
    def __init__(self, reader):
        self.reader = reader
        self.fonts = {}

    def font(self, fonts, name):
        reference = fonts.get(name)
        if reference is None:
            return None
        key = getattr(reference, "idnum", None) or id(_resolve(reference))
        if key not in self.fonts:
            self.fonts[key] = _Font(_resolve(reference))
        return self.fonts[key]

    def run(self, page, number):
        self.layout = PageLayout(number)
        contents = page.get_contents()
        if contents is not None:
            self.walk(contents, page.get("/Resources"), IDENTITY, 0)
        return self.layout

    def walk(self, content, resources, ctm, depth):
        from pypdf.generic import ContentStream

        resources = _resolve(resources) if resources is not None else {}
        fonts = _resolve(resources.get("/Font")) if resources.get("/Font") is not None else {}
        xobjects = _resolve(resources.get("/XObject")) if resources.get("/XObject") is not None else {}
        state = {"ctm": ctm, "font": None, "size": 0.0, "tc": 0.0, "tw": 0.0, "th": 1.0, "tl": 0.0, "ts": 0.0,
                 "tr": 0}
        saved, path, current, start = [], [], None, None
        tm = tlm = IDENTITY
        for operands, operator in ContentStream(content, self.reader).operations:
            if operator == b"q":
                saved.append(dict(state))
            elif operator == b"Q":
                if saved:
                    state = saved.pop()
            elif operator == b"cm":
                state["ctm"] = _mul(tuple(map(_num, operands)), state["ctm"])
            elif operator == b"BT":
                tm = tlm = IDENTITY
            elif operator == b"Tf":
                state["font"], state["size"] = self.font(fonts, operands[0]), _num(operands[1])
                if state["font"] is not None:
                    self.layout.fonts.add(state["font"].name)
            elif operator in (b"Tc", b"Tw", b"TL", b"Ts"):
                state[operator.decode().lower()] = _num(operands[0])
            elif operator == b"Tz":
                state["th"] = _num(operands[0]) / 100
            elif operator == b"Tr":
                state["tr"] = int(operands[0])
            elif operator in (b"Td", b"TD"):
                tx, ty = map(_num, operands)
                if operator == b"TD":
                    state["tl"] = -ty
                tm = tlm = _mul((1, 0, 0, 1, tx, ty), tlm)
            elif operator == b"Tm":
                tm = tlm = tuple(map(_num, operands))
            elif operator in (b"T*", b"'", b'"'):
                tm = tlm = _mul((1, 0, 0, 1, 0, -state["tl"]), tlm)
                if operator == b'"':
                    state["tw"], state["tc"] = _num(operands[0]), _num(operands[1])
                if operator != b"T*":
                    tm = self.show([operands[-1]], state, tm)
            elif operator == b"Tj":
                tm = self.show([operands[0]], state, tm)
            elif operator == b"TJ":
                tm = self.show(list(operands[0]), state, tm)
            elif operator == b"m":
                current = start = _apply(state["ctm"], *map(_num, operands))
            elif operator == b"l":
                point = _apply(state["ctm"], *map(_num, operands))
                if current is not None:
                    path.append(("line", current, point))
                current = point
            elif operator in (b"c", b"v", b"y"):
                current = _apply(state["ctm"], *map(_num, operands[-2:]))
            elif operator == b"re":
                x, y, width, height = map(_num, operands)
                corners = [_apply(state["ctm"], px, py) for px, py in
                           ((x, y), (x + width, y), (x + width, y + height), (x, y + height))]
                path.append(("rect", corners))
                current = start = corners[0]
            elif operator == b"h":
                if current is not None and start is not None:
                    path.append(("line", current, start))
                    current = start
            elif operator in (b"S", b"s", b"B", b"B*", b"b", b"b*"):
                self.stroke(path)
                path, current = [], None
            elif operator in (b"f", b"F", b"f*"):
                self.fill(path)
                path, current = [], None
            elif operator == b"n":
                path, current = [], None
            elif operator == b"Do":
                xobject = xobjects.get(operands[0]) if operands else None
                if xobject is None:
                    continue
                xobject = _resolve(xobject)
                if xobject.get("/Subtype") == "/Image":
                    self.layout.images.append(_unit_box(state["ctm"]))
                elif xobject.get("/Subtype") == "/Form" and depth < 12:
                    matrix = tuple(map(_num, xobject.get("/Matrix", IDENTITY)))
                    self.walk(xobject, xobject.get("/Resources", resources), _mul(matrix, state["ctm"]), depth + 1)
            elif operator == b"INLINE IMAGE":
                self.layout.images.append(_unit_box(state["ctm"]))

    def show(self, items, state, tm):
        font, size, th = state["font"], state["size"], state["th"]
        if font is None:
            return tm
        for item in items:
            if not isinstance(item, (str, bytes)):
                tm = _mul((1, 0, 0, 1, -_num(item) / 1000 * size * th, 0), tm)
                continue
            for code, text, width in font.glyphs(_bytes(item)):
                trm = _mul(_mul((size * th, 0, 0, size, 0, state["ts"]), tm), state["ctm"])
                x0, y0 = _apply(trm, 0, 0)
                x1, _ = _apply(trm, width, 0)
                if state["tr"] != 3:  # 3 — невидимый текст
                    self.layout.glyphs.append(Glyph(text, min(x0, x1), max(x0, x1), y0,
                                                    math.hypot(trm[2], trm[3]), font.name))
                advance = width * size + state["tc"] + (state["tw"] if not font.two_byte and code == 32 else 0)
                tm = _mul((1, 0, 0, 1, advance * th, 0), tm)
        return tm

    def stroke(self, path):
        for item in path:
            if item[0] == "line":
                self.rule(*item[1], *item[2])
            else:
                corners = item[1]
                for (ax, ay), (bx, by) in zip(corners, corners[1:] + corners[:1]):
                    self.rule(ax, ay, bx, by)

    def fill(self, path):
        for item in path:
            if item[0] != "rect":
                continue
            xs, ys = [x for x, _ in item[1]], [y for _, y in item[1]]
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            if x1 - x0 <= THIN < y1 - y0:
                self.rule((x0 + x1) / 2, y0, (x0 + x1) / 2, y1)
            elif y1 - y0 <= THIN < x1 - x0:
                self.rule(x0, (y0 + y1) / 2, x1, (y0 + y1) / 2)

    def rule(self, ax, ay, bx, by):
        if abs(ax - bx) < 0.5 or abs(ay - by) < 0.5:
            rule = Rule(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
            if rule.vertical or rule.horizontal:
                self.layout.rules.append(rule)


def _unit_box(ctm):
    points = [_apply(ctm, x, y) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
    xs, ys = [x for x, _ in points], [y for _, y in points]
    return Box(min(xs), min(ys), max(xs), max(ys))


def layout(reader):
    """Разбор всех листов: PageLayout на лист, номера листов с 1."""
    interpreter = _Interpreter(reader)
    return [interpreter.run(page, number) for number, page in enumerate(reader.pages, 1)]


def line_texts(pages):
    """Тексты строк всех листов: перенесённое значение ячейки — две строки, вылезшее за рамку — две части."""
    return [line.text for page in pages for line in page.lines()]


def images_per_page(pages):
    """Сколько картинок на каждом листе действительно нарисовано (Do), а не лежит в ресурсах."""
    return [len(page.images) for page in pages]


def squeeze(text):
    return re.sub(r"\s+", "", text)


def whole_number(cells_left):
    """Номер из результата row_numbers: число, если слева от наименования ровно одна ячейка с одной
    строкой из цифр; иначе None — номер перенесён, потерян или ячейка наименования не найдена."""
    if cells_left and len(cells_left) == 1 and len(cells_left[0]) == 1 and cells_left[0][0].isdigit():
        return int(cells_left[0][0])
    return None


def row_numbers(pages, names):
    """Номер строки таблицы для каждого наименования: тексты ячеек левее ячейки наименования в той же
    строке таблицы (между теми же горизонтальными линиями). Целый номер — [["57"]]; перенесённый —
    [["5", "7"]]; потерянный — []. None — ячейка наименования не найдена или найдена не одна."""
    cells = [cell for page in pages for cell in page.cells()]
    result = []
    for name in names:
        key = squeeze(name)
        found = [cell for cell in cells if cell.box is not None and squeeze(cell.text).startswith(key)]
        if len(found) != 1:
            result.append(None)
            continue
        own = found[0]
        x0, bottom, _, top = own.box
        left = [cell for cell in cells if cell.page == own.page and cell.box is not None and cell is not own
                and abs(cell.box[1] - bottom) <= RULE_TOL and abs(cell.box[3] - top) <= RULE_TOL
                and cell.box[2] <= x0 + RULE_TOL]
        result.append([cell.texts for cell in sorted(left, key=lambda cell: cell.box[0])])
    return result



def column_cells(pages, header, names):
    """Ячейка колонки header в строке таблицы каждого наименования. Колонка — линии рамки слева и справа
    у ячейки заголовка header на том же листе (заголовок таблицы повторяется на каждом листе); строка
    таблицы — линии сверху и снизу у ячейки наименования. Для каждого имени — Cell или None: не нашлось
    ровно одной ячейки наименования, заголовка на её листе или ячейки на пересечении."""
    cells = [cell for page in pages for cell in page.cells() if cell.box is not None]
    head, result = squeeze(header), []
    for name in names:
        key = squeeze(name)
        own = [cell for cell in cells if squeeze(cell.text).startswith(key)]
        heads = [cell for cell in cells if own and cell.page == own[0].page and squeeze(cell.text) == head]
        if len(own) != 1 or len(heads) != 1:
            result.append(None)
            continue
        _, bottom, _, top = own[0].box
        left, _, right, _ = heads[0].box
        found = [cell for cell in cells if cell.page == own[0].page
                 and abs(cell.box[0] - left) <= RULE_TOL and abs(cell.box[2] - right) <= RULE_TOL
                 and abs(cell.box[1] - bottom) <= RULE_TOL and abs(cell.box[3] - top) <= RULE_TOL]
        result.append(found[0] if len(found) == 1 else None)
    return result


def numbered_cells(pages, name, count):
    """Ячейки строки таблицы name по номерам граф: {1: Cell, … count: Cell}; пустая ячейка — None. Графа —
    колонка под своим номером в строке номеров 1…count на том же листе; в строке, где часть граф
    объединена (итог), — только графы с собственной ячейкой. None — не нашлось строки или номеров."""
    cells = [cell for page in pages for cell in page.cells() if cell.box is not None]
    own = [cell for cell in cells if squeeze(cell.text).startswith(squeeze(name))]
    if len(own) != 1:
        return None
    sheet = [cell for cell in cells if cell.page == own[0].page]
    for first in (cell for cell in sheet if cell.text == "1"):
        row = [cell for cell in sheet if abs(cell.box[1] - first.box[1]) <= RULE_TOL
               and abs(cell.box[3] - first.box[3]) <= RULE_TOL]
        numbers = sorted(row, key=lambda cell: cell.box[0])
        if [cell.text for cell in numbers] == [str(n) for n in range(1, count + 1)]:
            break
    else:
        return None
    _, bottom, _, top = own[0].box
    line = [cell for cell in sheet if abs(cell.box[1] - bottom) <= RULE_TOL and abs(cell.box[3] - top) <= RULE_TOL]
    return {number: next((cell for cell in line if abs(cell.box[0] - head.box[0]) <= RULE_TOL
                          and abs(cell.box[2] - head.box[2]) <= RULE_TOL), None)
            for number, head in enumerate(numbers, 1)}


def whole_in_cell(pages, cell, text):
    """Что не так со значением text в ячейке cell; пустая строка — всё в порядке: в ячейке ровно одна
    строка текста и это text; каждый знак целиком между линиями рамки ячейки — не вылез и не обрезан;
    линия рамки не проходит ни через один знак. Поиска подстроки здесь нет: перенос «115 500,0» / «0»,
    вылезшая за рамку или обрезанная цифра — замечание."""
    if cell is None:
        # знак поперёк линии рамки расширяет ячейку его строки на соседнюю колонку — такой ячейки в колонке нет
        return "ячейка не найдена: знак стоит поперёк линии рамки или нет ячейки наименования либо заголовка"
    if cell.texts != [text]:
        return f"в ячейке строки {cell.texts}, а должна быть одна «{text}»"
    left, bottom, right, top = cell.box
    glyphs = [glyph for glyph in cell.lines[0].glyphs if not glyph.blank]
    outside = [glyph.text for glyph in glyphs
               if glyph.x0 < left or glyph.x1 > right or glyph.y < bottom or glyph.y + CORE[1] * glyph.size > top]
    if outside:
        return f"знаки «{''.join(outside)}» за линиями рамки ячейки"
    page = next(page for page in pages if page.number == cell.page)
    crossed = [glyph.text for glyph, _rule in page.crossings() if any(glyph is own for own in glyphs)]
    if crossed:
        return f"линия рамки проходит через «{''.join(crossed)}»"
    return ""

def keep_pdf(test, pdf, label=""):
    """При заданной PRINT_TEST_PDF_DIR записывает PDF теста в эту папку: <класс>.<тест>[_<метка>].pdf,
    повтор того же имени — с -2, -3 … Без переменной ничего не делает. Проверок не меняет."""
    folder = os.environ.get(KEEP_ENV)
    if not folder:
        return None
    folder = pathlib.Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = ".".join(test.id().split(".")[-2:]) + (f"_{label}" if label else "")
    path, n = folder / f"{stem}.pdf", 1
    while path.exists():
        n += 1
        path = folder / f"{stem}-{n}.pdf"
    path.write_bytes(pdf)
    return path
