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
    r"общество с (ограниченной|дополнительной) ответственностью"
    r"|((непубличное|публичное|закрытое|открытое) )?акционерное общество|[пнзо]?ао|ооо",
    re.IGNORECASE,
)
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


def _join_legal_forms(rows: list[list[_Char]]) -> list[list[_Char]]:
    """Форма компании, напечатанная отдельной строкой над названием, уходит к названию.

    Иначе «Общество с ограниченной ответственностью» остаётся без подписи и теряется.
    """
    for upper, lower in pairwise(rows):
        forms = [(form, _join(form, " ")) for form in _pieces(upper)]
        if not all(_LEGAL_FORM.fullmatch(text) for _, text in forms):
            continue  # рядом есть подпись «Продавец:», форму от неё отрывать нельзя
        for form, text in forms:
            for name in _pieces(lower):
                close = form[0].bottom - name[0].top < form[0].top - form[0].bottom
                under = name[0].left < form[-1].right and form[0].left < name[-1].right
                if close and under and name[0].text in _QUOTES:
                    lower[lower.index(name[0])] = name[0]._replace(text=f"{text} {name[0].text}")
                    upper[:] = [char for char in upper if char not in form]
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
        if a.text.endswith(_SOFT_HYPHEN):
            text = a.text[:-1] + b.text
        else:
            text = f"{a.text} {b.text}".strip()
        result.append(_Cell(a.left, a.right, text))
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
        graph = next((n.text for n in numbers if n.left <= middle < n.right), "")
        if cell.text:
            result.append(f"[{graph}] {cell.text}" if graph else cell.text)
    return " | ".join(result)


def _join_wrapped(
    group: list[tuple[list[_Char], list[_Cell]]],
) -> list[tuple[list[_Char], list[_Cell]]]:
    """Склеивает длинное название, занявшее несколько строк, с его строкой таблицы.

    Если строк с числами несколько, линий между строками таблицы нет: чьё это продолжение,
    неизвестно, и лучше оставить как есть.
    """
    if sum(sum(bool(_NUMBER.fullmatch(c.text)) for c in cells) > 1 for _, cells in group) > 1:
        return group
    result = group[:1]
    for row, cells in group[1:]:
        merged = _merge(result[-1][1], cells)
        if merged:
            result[-1] = (row, merged)
        else:
            result.append((row, cells))
    return result


def _lines(
    chars: list[_Char], borders: list[_Border], horizontal: list[tuple[float, float, float]]
) -> list[str]:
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
    rows = _join_legal_forms(rows)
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
    table = [item for group in groups for item in _join_wrapped(group)]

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
        else:
            lines.append(" | ".join(cell.text or EMPTY for cell in cells))
    return [line.replace(_SOFT_HYPHEN, "") for line in lines]


def page_lines(page: Any) -> str:
    """Строки страницы, ячейки разделены « | ». Повёрнутый на 90° текст идёт отдельным блоком."""
    groups = _chars(page.get_textpage())
    if not groups:
        return ""
    segments = _segments(page)
    main = max(groups, key=lambda angle: len(groups[angle]))
    lines: list[str] = []
    for angle in sorted(groups, key=lambda a: -len(groups[a])):
        if angle == main or len(groups[angle]) >= MIN_SIDE_TEXT:
            lines += _lines(groups[angle], *_borders(segments, angle))
    return "\n".join(lines)
