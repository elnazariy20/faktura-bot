"""Текст страницы PDF по строкам и колонкам таблицы.

Обычное извлечение теряет колонки: «5» и «4 890,00» дают «5 4 890,00», а пустая ячейка исчезает,
и код единицы измерения оказывается на месте количества. Поэтому колонки берутся из линий таблицы,
а там, где линий нет, из промежутков между словами. В бланках УПД и ТОРГ-12 под шапкой есть строка
с номерами граф: тогда номер пишется в каждой ячейке, «[3] 20,930», и считать колонки не нужно.
"""

from __future__ import annotations

import ctypes
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from itertools import pairwise
from typing import Any, NamedTuple

import pypdfium2.raw as pdfium_c

EMPTY = "_"  # пустая ячейка таблицы
MIN_BORDERS = 4  # меньше вертикальных линий в строке — это рамка, а не таблица
MIN_SIDE_TEXT = 40  # столько повёрнутых символов уже не случайная пометка на полях
MIN_NUMBERS = 8  # столько граф должно быть в строке с их номерами
_GRAPH = re.compile(r"\d{1,2}[а-яa-z]?|[А-Яа-я]")
_MONEY = re.compile(r"\d[.,]\d{2,3}\b")
_SOFT_HYPHEN = "\xad"  # перенос слова, PDFium отдаёт его кодом 2 или 0xFFFE
MAX_SEGMENTS = 20_000  # больше — это чертёж или узор, колонки ищем по промежуткам
MAX_BORDERS = 60  # вертикальных линий в одной строке
_NUMBER = re.compile(r"[-−\d\s.,%]*\d[-−\d\s.,%]*")
_LEGAL_FORM = re.compile(
    r"(общество|товарищество) с (ограниченной|дополнительной) ответственностью"
    r"|((непубличное|публичное|закрытое|открытое) )?акционерное общество|[пнзо]?ао|ооо|осоо|тоо",
    re.IGNORECASE,
)
_TORG_LABEL = re.compile(r"(Грузополучатель|Поставщик|Плательщик):?")
_TORG_CAPTION = "организация, адрес"  # подпись под каждой стороной в ТОРГ-12
_TORG_OTHER = re.compile(r"организация|структурное|Вид деят|Форма по|по ОК|\d+$")
_INN_LABEL = re.compile(r"ИНН(/КПП)? (продавца|покупателя):?")
_INN_VALUE = re.compile(r"\d{10}(\d\d)?( ?/ ?\d{9})?\b")
_QUOTES = "\"«“„'"
_MIN_LINE = 4.0  # короче — штрих буквы или значка
_SAME_LINE = 3.0  # двойная граница и соседние прямоугольники дают почти одинаковые линии


class _Char(NamedTuple):
    left: float
    bottom: float
    right: float
    top: float
    text: str


class _Border(NamedTuple):
    x: float
    bottom: float
    top: float


class _Cell(NamedTuple):
    left: float
    right: float
    text: str  # "" = пустая


Point = tuple[float, float]
_Row = tuple[list[_Char], list[_Cell]]
_Line = tuple[float, float, float]  # горизонтальная: y, левый край, правый край


def _middle(row: list[_Char]) -> float:
    return (row[0].bottom + row[0].top) / 2


def _turn(point: Point, angle: int) -> Point:
    """Поворачивает точку так, чтобы текст с этим углом лёг горизонтально."""
    x, y = point
    return {0: (x, y), 90: (y, -x), 180: (-x, -y), 270: (-y, x)}[angle]


def _box(first: Point, second: Point) -> tuple[float, float, float, float]:
    (x1, y1), (x2, y2) = first, second
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _chars(text_page: Any) -> dict[int, list[_Char]]:
    """Символы по направлению текста: 0, 90, 180, 270. Косые штампы отбрасываются.

    Пустой словарь = у шрифта нет кодировки, страницу надёжнее прочитать как картинку.
    """
    found: defaultdict[int, list[_Char]] = defaultdict(list)
    unknown = total = 0
    for i in range(text_page.count_chars()):
        code = pdfium_c.FPDFText_GetUnicode(text_page, i)
        if code != 2 and (code <= 32 or code == 0xA0):
            continue
        # PDFium считает угол по часовой стрелке, точки поворачиваем против.
        degrees = -math.degrees(pdfium_c.FPDFText_GetCharAngle(text_page, i)) % 360
        angle = round(degrees / 90) * 90 % 360
        if abs((degrees - angle + 180) % 360 - 180) > 5:
            continue
        total += 1
        unknown += code == 0xFFFD or 0xE000 <= code <= 0xF8FF
        left, bottom, right, top = text_page.get_charbox(i, loose=True)
        box = _box(_turn((left, bottom), angle), _turn((right, top), angle))
        found[angle].append(_Char(*box, _SOFT_HYPHEN if code in (2, 0xFFFE) else chr(code)))
    return {} if unknown * 10 > total else dict(found)


def _segments(page: Any) -> list[tuple[Point, Point]]:
    """Прямые отрезки всех нарисованных линий и прямоугольников."""
    result: list[tuple[Point, Point]] = []
    x, y = ctypes.c_float(), ctypes.c_float()
    # Только верхний уровень: внутри вложенных форм координаты другие.
    for item in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_PATH], max_depth=1):
        if len(result) > MAX_SEGMENTS:
            return []
        matrix = item.get_matrix()
        start = last = None
        for i in range(min(pdfium_c.FPDFPath_CountSegments(item), MAX_SEGMENTS)):
            segment = pdfium_c.FPDFPath_GetPathSegment(item, i)
            pdfium_c.FPDFPathSegment_GetPoint(segment, x, y)
            point = matrix.on_point(x.value, y.value)
            kind = pdfium_c.FPDFPathSegment_GetType(segment)
            if kind == pdfium_c.FPDF_SEGMENT_MOVETO:
                start = point
            elif kind == pdfium_c.FPDF_SEGMENT_LINETO and last:
                result.append((last, point))
            if start and last and pdfium_c.FPDFPathSegment_GetClose(segment):
                result.append((point, start))
            last = point
    return result


def _borders(
    segments: list[tuple[Point, Point]], angle: int
) -> tuple[list[_Border], list[tuple[float, float, float]]]:
    """Вертикальные линии и горизонтальные (y, левый край, правый край)."""
    borders, horizontal = [], []
    for first, second in segments:
        left, bottom, right, top = _box(_turn(first, angle), _turn(second, angle))
        if right - left < 1 and top - bottom > _MIN_LINE:
            borders.append(_Border((left + right) / 2, bottom, top))
        elif top - bottom < 1 and right - left > _MIN_LINE:
            horizontal.append(((bottom + top) / 2, left, right))
    return sorted(borders), horizontal


def _join(chars: list[_Char], separator: str) -> str:
    line, edge = "", chars[0].left
    for char in chars:
        height, gap = char.top - char.bottom, char.left - edge
        if gap > max(3.0, height * 0.5):
            line += separator
        elif gap > height * 0.12:
            line += " "
        line += char.text
        edge = max(edge, char.right)
    return line


def _pieces(row: list[_Char]) -> list[list[_Char]]:
    """Куски строки, между которыми промежуток шире пробела."""
    pieces = [[row[0]]]
    edge = row[0].right
    for char in row[1:]:
        if char.left - edge > max(3.0, (char.top - char.bottom) * 0.5):
            pieces.append([])
        pieces[-1].append(char)
        edge = max(edge, char.right)
    return pieces


def _is_under(upper: list[_Char], lower: list[_Char]) -> bool:
    """Нижний кусок стоит сразу под верхним, в той же колонке."""
    close = upper[0].bottom - lower[0].top < upper[0].top - upper[0].bottom
    return close and lower[0].left < upper[-1].right and upper[0].left < lower[-1].right


def _join_split_forms(rows: list[list[_Char]]) -> None:
    """«Общество с ограниченной» и «ответственностью» строкой ниже собираются в одной строке."""
    for upper, lower in pairwise(rows):
        joins = []
        for piece in _pieces(upper):
            text = _join(piece, " ")
            rest = next(
                (
                    p
                    for p in _pieces(lower)
                    if _is_under(piece, p) and _LEGAL_FORM.fullmatch(f"{text} {_join(p, ' ')}")
                ),
                None,
            )
            joins.append((text, rest))
        starts = {id(rest[0]) for _, rest in joins if rest}
        # Рядом с подписью «Продавец:» не трогаем; одно слово на две колонки — тоже
        if len(starts) == len(joins):
            for text, rest in joins:
                if rest:
                    first = lower.index(rest[0])
                    lower[first] = rest[0]._replace(text=f"{text} {rest[0].text}")
            upper.clear()


def _join_legal_forms(rows: list[list[_Char]]) -> list[list[_Char]]:
    """Форма компании, напечатанная отдельной строкой над названием, уходит к названию.

    Иначе «Общество с ограниченной ответственностью» остаётся без подписи и теряется.
    """
    _join_split_forms(rows)
    rows = [row for row in rows if row]
    for upper, lower in pairwise(rows):
        forms = [(form, _join(form, " ")) for form in _pieces(upper)]
        if not all(_LEGAL_FORM.fullmatch(text) for _, text in forms):
            continue  # рядом есть подпись «Продавец:», форму от неё отрывать нельзя
        for form, text in forms:
            for name in _pieces(lower):
                if _is_under(form, name) and name[0].text in _QUOTES:
                    lower[lower.index(name[0])] = name[0]._replace(text=f"{text} {name[0].text}")
                    upper[:] = [char for char in upper if char not in form]
                    break
    return [row for row in rows if row]


def _join_torg_parties(rows: list[list[_Char]]) -> list[list[_Char]]:
    """ТОРГ-12: реквизиты стороны занимают 2–3 строки, а «Поставщик» стоит у нижней.

    Без этого рядом с подписью оказывается банк, а название — строкой выше, без подписи.
    """
    for i, row in enumerate(rows):
        label = _TORG_LABEL.match(_join(row, " "))
        below = " ".join(_join(line, " ") for line in rows[i + 1 : i + 3])
        size = len(label[0]) if label else 0
        if not size or len(row) <= size or _TORG_CAPTION not in below:
            continue
        value = row[size]
        edge = next((p[0].left for p in _pieces(row) if _TORG_OTHER.match(_join(p, " "))), math.inf)
        inside = [char for char in row[size:] if char.left < edge]
        if not inside:
            continue
        height, lower = value.top - value.bottom, row
        above: list[str] = []
        for upper in reversed(rows[max(0, i - 3) : i]):
            pieces = [p for p in _pieces(upper) if p[0].left < edge and p[-1].right > value.left]
            if (
                not pieces
                or _TORG_OTHER.match(_join(pieces[0], " "))
                or _TORG_LABEL.match(_join(upper, " "))
                or upper[0].bottom - lower[0].top > height
            ):
                break
            pieces = [p for p in pieces if not _TORG_OTHER.match(_join(p, " "))]
            above.insert(0, " ".join(_join(p, " ") for p in pieces))
            taken = {id(char) for piece in pieces for char in piece}
            upper[:] = [char for char in upper if id(char) not in taken]
            if not upper:  # строка опустела, но для расстояния до следующей нужна
                lower = pieces[0]
            else:
                lower = [*pieces[0], *upper]
        if above:
            row[size] = value._replace(text=f" | {' '.join(above)} {value.text}")
    return [row for row in rows if row]


def _join_inn(rows: list[list[_Char]]) -> list[list[_Char]]:
    """Номер, напечатанный строкой ниже подписи «ИНН/КПП продавца», ставится рядом с ней.

    Подписи продавца и покупателя стоят в одной строке, и без этого номера путаются.
    """
    for i, row in enumerate(rows):
        pieces = _pieces(row) if row else []  # строку мог забрать номер выше
        labels = [p for p in pieces if _INN_LABEL.match(_join(p, " "))]
        for label in labels:
            left = label[0].left
            right = min((p[0].left for p in labels if p[0].left > left), default=math.inf)
            same = [_join(p, " ") for p in pieces if left <= p[0].left < right]
            if any(re.search(r"\d{10}", text) for text in same):
                continue
            height = label[0].top - label[0].bottom
            for under in rows[i + 1 : i + 3]:
                if not under or label[0].bottom - under[0].top > 2 * height:
                    break
                found = next(
                    (
                        p
                        for p in _pieces(under)
                        if left <= p[0].left < right and _INN_VALUE.match(_join(p, " "))
                    ),
                    None,
                )
                if found:
                    last = row.index(label[-1])
                    row[last] = row[last]._replace(text=f"{label[-1].text} | {_join(found, ' ')}")
                    under[:] = [char for char in under if char not in found]
                    break
    return [row for row in rows if row]


def _row_cells(row: list[_Char], borders: list[_Border]) -> list[_Cell]:
    """Ячейки строки таблицы. Пустой список = строка не в таблице."""
    middle = (row[0].bottom + row[0].top) / 2
    edges: list[float] = []
    for border in borders:
        if border.bottom <= middle <= border.top and (
            not edges or border.x - edges[-1] > _SAME_LINE
        ):
            edges.append(border.x)
    if not MIN_BORDERS <= len(edges) <= MAX_BORDERS:
        return []
    cells = []
    for left, right in pairwise([-math.inf, *edges, math.inf]):
        inside = [char for char in row if left <= (char.left + char.right) / 2 < right]
        if inside or (math.isfinite(left) and math.isfinite(right)):
            cells.append(_Cell(left, right, _join(inside, "  ") if inside else ""))
    return cells


def _merge(first: list[_Cell], second: list[_Cell]) -> list[_Cell]:
    """Две строки текста одной строки таблицы. Пустой список = это разные строки."""
    if [cell[:2] for cell in first] != [cell[:2] for cell in second]:
        return []
    pairs = list(zip(first, second, strict=True))
    few, many = sorted((first, second), key=lambda cells: sum(bool(c.text) for c in cells))
    if sum(bool(c.text) for c in few) * 2 > sum(bool(c.text) for c in many):
        return []
    if any(_MONEY.search(cell.text) for cell in few):
        return []  # у продолжения длинного названия нет своих сумм
    if any(_NUMBER.fullmatch(a.text) and _NUMBER.fullmatch(b.text) for a, b in pairs):
        return []  # два числа в одной колонке — это две строки
    result = []
    for a, b in pairs:
        result.append(_Cell(a.left, a.right, _glue(a.text, b.text)))
    return result


def _glue(first: str, second: str) -> str:
    if not second or not first.endswith(_SOFT_HYPHEN):
        return f"{first} {second}".strip()
    # «това-ров» склеивается, а в «SK-800» дефис настоящий: PDFium их не различает.
    word = first[:-1]
    hyphen = "" if word[-1:].islower() and second.lstrip()[:1].islower() else "-"
    return word + hyphen + second


def _same_columns(first: list[_Cell], second: list[_Cell]) -> bool:
    """Линия колонки бывает из кусков, поэтому края совпадают не до сотых."""
    return len(first) == len(second) and all(
        a == b or abs(a - b) < _SAME_LINE
        for one, two in zip(first, second, strict=True)
        for a, b in zip(one[:2], two[:2], strict=True)
    )


def _one_row(rows: list[list[_Cell]]) -> bool:
    """Числа напечатаны на разной высоте, но в каждой колонке только одно: это одна строка.

    Высокая ячейка центрируется отдельно: суммы бывают на уровне первой строки названия.
    """
    return all(
        sum(bool(_NUMBER.fullmatch(cell.text)) for cell in column) < 2
        for column in zip(*rows, strict=True)
    )


def _join_spanned(group: list[_Row], horizontal: list[_Line]) -> list[_Row]:
    """Строка таблицы, у которой справа вложенные строки (прослеживаемость в УПД).

    Линии делят только правые колонки. Значит, остальные ячейки этих строк — одна высокая
    ячейка с переносами, и её куски собираются в главной строке.
    """
    columns = [cell[:2] for cell in group[0][1]]
    if (
        len(group) < 2
        or not group[0][1]
        or not all(_same_columns(group[0][1], cells) for _, cells in group)
    ):
        return _join_wrapped(group)
    top, bottom = (_middle(group[k][0]) for k in (0, -1))
    inner = [(left, right) for y, left, right in horizontal if bottom < y < top]
    whole = [
        k
        for k, (left, right) in enumerate(columns)
        if math.isfinite(left + right) and not any(a < (left + right) / 2 < b for a, b in inner)
    ]
    if not inner or not whole:
        return _join_wrapped(group)
    numbers = [sum(bool(_NUMBER.fullmatch(cells[k].text)) for k in whole) for _, cells in group]
    main = numbers.index(max(numbers))
    several = sum(count * 2 > numbers[main] for count in numbers) > 1
    if numbers[main] < 2 or (
        several and not _one_row([[cells[k] for k in whole] for _, cells in group])
    ):
        return _join_wrapped(group)  # главных строк несколько: чьё продолжение, неизвестно
    merged = list(group[main][1])
    for k in whole:
        text = ""
        for _, cells in group:
            text = _glue(text, cells[k].text) if cells[k].text else text
        merged[k] = merged[k]._replace(text=text)
    result = [(group[main][0], merged)]
    for n, (row, cells) in enumerate(group):
        rest = [c._replace(text="") if k in whole else c for k, c in enumerate(cells)]
        if n != main and any(cell.text for cell in rest):
            result.append((row, rest))
    return result


def _graph_numbers(cells: list[_Cell]) -> list[_Cell]:
    """Сами ячейки, если это строка с номерами граф («А 1 1а 1б 2 2а 3 …»), иначе []."""
    filled = [cell for cell in cells if cell.text]
    texts = {cell.text for cell in filled}
    if len(filled) < MIN_NUMBERS or len(texts) < len(filled) or not {"1", "2", "3"} <= texts:
        return []
    return filled if all(_GRAPH.fullmatch(text) for text in texts) else []


def _numbered(cells: list[_Cell], numbers: list[_Cell]) -> str:
    result = []
    for cell in cells:
        middle = (cell.left + cell.right) / 2
        if math.isinf(middle):  # у крайней графы нет внешней линии
            middle = cell.left + 1 if math.isfinite(cell.left) else cell.right - 1
        graph = next((n.text for n in numbers if n.left <= middle < n.right), "")
        if cell.text:
            result.append(f"[{graph}] {cell.text}" if graph else cell.text)
    return " | ".join(result)


def _join_wrapped(group: list[_Row]) -> list[_Row]:
    """Склеивает длинное название, занявшее несколько строк, с его строкой таблицы.

    Если строк с числами несколько, линий между строками таблицы нет: чьё это продолжение,
    неизвестно, и лучше оставить как есть.
    """
    if sum(sum(bool(_NUMBER.fullmatch(c.text)) for c in cells) > 1 for _, cells in group) > 1:
        rows = [cells for _, cells in group]
        if not all(_same_columns(rows[0], cells) for cells in rows) or not _one_row(rows):
            return group
        whole = list(rows[0])
        for cells in rows[1:]:
            pairs = zip(whole, cells, strict=True)
            whole = [a._replace(text=_glue(a.text, b.text)) if b.text else a for a, b in pairs]
        return [(group[0][0], whole)]
    result = group[:1]
    for row, cells in group[1:]:
        merged = _merge(result[-1][1], cells)
        if merged:
            result[-1] = (row, merged)
        else:
            result.append((row, cells))
    return result


def _continues(cells: list[_Cell], numbers: list[_Cell]) -> bool:
    """На следующей странице та же таблица: у каждой пронумерованной графы те же края."""
    return all(
        any(
            abs(cell.left - n.left) < _SAME_LINE and abs(cell.right - n.right) < _SAME_LINE
            for cell in cells
        )
        for n in numbers
        if math.isfinite(n.left + n.right)
    )


def _table_lines(
    chars: list[_Char],
    borders: list[_Border],
    horizontal: list[tuple[float, float, float]],
    before: list[_Cell] | None = None,
) -> tuple[list[str], list[_Cell]]:
    """Строки и графы таблицы. before — графы с прошлой страницы: там их номера, здесь уже нет."""
    rows: list[list[_Char]] = []
    for char in sorted(chars, key=lambda c: -(c.bottom + c.top)):
        middle = (char.bottom + char.top) / 2
        if rows and rows[-1][0].bottom < middle < rows[-1][0].top - 0.25 * (
            rows[-1][0].top - rows[-1][0].bottom
        ):
            rows[-1].append(char)
        else:
            rows.append([char])
    for row in rows:
        row.sort()
    rows = _join_inn(_join_torg_parties(_join_legal_forms(rows)))
    # Группа — строки текста между двумя горизонтальными линиями таблицы.
    groups: list[list[tuple[list[_Char], list[_Cell]]]] = []
    above = 0.0
    for row in rows:
        cells = _row_cells(row, borders)
        middle = (row[0].bottom + row[0].top) / 2
        joined = False
        if cells and groups and groups[-1][-1][1]:
            inner = [c for c in cells if c.text and math.isfinite(c.left + c.right)]
            x = (inner[0].left + inner[0].right) / 2 if inner else row[0].left
            joined = not any(
                middle < y < above and left < x < right for y, left, right in horizontal
            )
        if joined:
            groups[-1].append((row, cells))
        else:
            groups.append([(row, cells)])
        above = middle
    table = [item for group in groups for item in _join_spanned(group, horizontal)]

    lines = []
    numbers: list[_Cell] = []
    for row, cells in table:
        if not cells:
            lines.append(_join(row, " | "))
        elif found := _graph_numbers(cells):
            numbers = found
            lines.append(" | ".join(f"[{cell.text}]" for cell in found))
        elif numbers:
            lines.append(_numbered(cells, numbers))
        elif before and _continues(cells, before):
            numbers = before
            lines.append(_numbered(cells, numbers))
        else:
            lines.append(" | ".join(cell.text or EMPTY for cell in cells))
    lines = [re.sub(r"\s+\|(\s+\|)*\s+", " | ", line.replace(_SOFT_HYPHEN, "")) for line in lines]
    return lines, numbers


def _lines(
    chars: list[_Char], borders: list[_Border], horizontal: list[tuple[float, float, float]]
) -> list[str]:
    return _table_lines(chars, borders, horizontal)[0]


def page_lines(page: Any) -> str:
    """Строки страницы, ячейки разделены « | ». Повёрнутый на 90° текст идёт отдельным блоком."""
    return document_lines([page])[0]


def document_lines(document: Iterable[Any]) -> list[str]:
    """Текст каждой страницы. Таблица может продолжиться на следующей без шапки и номеров граф."""
    pages = []
    numbers: list[_Cell] = []
    for page in document:
        text, numbers = _page(page, numbers)
        pages.append(text)
    return pages


def _page(page: Any, before: list[_Cell]) -> tuple[str, list[_Cell]]:
    groups = _chars(page.get_textpage())
    if not groups:
        return "", []
    segments = _segments(page)
    main = max(groups, key=lambda angle: len(groups[angle]))
    lines: list[str] = []
    numbers: list[_Cell] = []
    for angle in sorted(groups, key=lambda a: -len(groups[a])):
        if angle == main or len(groups[angle]) >= MIN_SIDE_TEXT:
            own = before if angle == main else None
            found, graphs = _table_lines(groups[angle], *_borders(segments, angle), own)
            lines += found
            if angle == main:
                numbers = graphs
    return "\n".join(lines), numbers
