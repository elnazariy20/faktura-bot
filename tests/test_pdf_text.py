"""Колонки таблицы в тексте PDF. Повод: реальные бланки УПД и ТОРГ-12 с пустыми ячейками."""

import io
import re
import time

import pypdfium2 as pdfium
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from faktura.chat import build_content
from faktura.pdf_text import _Border, _Char, _lines, document_lines, page_lines

COLUMNS = [40, 60, 200, 240, 280, 330, 400, 480]
CELLS = ["1", "Form 145x120", "", "796", "", "5 600,000", "5,00"]


def draw(style="lines", turn=0, page_rotation=0):
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=A4)
    width, height = A4
    if page_rotation:
        pdf.setPageRotation(page_rotation)
    if turn:
        pdf.translate(*{90: (width, 0), 180: (width, height), 270: (0, height)}[turn])
        pdf.rotate(turn)
    pdf.setFont("Helvetica", 9)
    pdf.drawString(40, 560, "INVOICE No 225 of 26.01.2018, seller and buyer names")
    for left, right, text in zip(COLUMNS, COLUMNS[1:], CELLS, strict=False):
        if style == "rects":
            pdf.rect(left, 500, right - left, 20)
        pdf.drawRightString(right - 2, 506, text)
    if style == "lines":
        for x in COLUMNS:
            pdf.line(x, 500, x, 520)
    if style == "grid":
        pdf.grid(COLUMNS, [500, 520])
    pdf.save()
    return out.getvalue()


def text_of(data):
    return page_lines(pdfium.PdfDocument(data)[0]).splitlines()


@pytest.mark.parametrize("style", ["lines", "rects", "grid"])
@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_empty_cells_keep_their_place(style, turn):
    title, row = text_of(draw(style, turn))
    assert title == "INVOICE No 225 of 26.01.2018, seller and buyer names"
    assert row == "1 | Form 145x120 | _ | 796 | _ | 5 600,000 | 5,00"


def test_page_rotation_flag_does_not_matter():
    assert text_of(draw(turn=90, page_rotation=90)) == text_of(draw())


def test_without_lines_gaps_are_used():
    assert text_of(draw(""))[1] == "1 | Form 145x120 | 796 | 5 600,000 | 5,00"


def test_sideways_page_is_read_as_text():
    content = build_content(draw(turn=90), "")
    assert isinstance(content, str) and "796 | _ | 5 600,000" in content


def test_official_form_gets_column_numbers():
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=A4)
    pdf.setFont("Helvetica", 9)
    borders = [40 + 50 * i for i in range(10)]
    rows = [[str(n) for n in range(1, 10)], ["1", "Scrap", "", "168", "", "20,930", "", "", "7,00"]]
    for y, row in zip((520, 500), rows, strict=True):
        for x in borders:
            pdf.line(x, y, x, y + 20)
        for x, text in zip(borders, row, strict=False):
            pdf.drawString(x + 3, y + 6, text)
    pdf.save()
    numbers, line = text_of(out.getvalue())
    assert numbers == " | ".join(f"[{n}]" for n in range(1, 10))
    assert line == "[1] 1 | [2] Scrap | [4] 168 | [6] 20,930 | [9] 7,00"


def table(borders, rows, separators=()):
    step = 14
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=A4)
    pdf.setFont("Helvetica", 9)
    for x in borders:
        pdf.line(x, 700 - step * len(rows), x, 720)
    for no in separators:  # линия под строкой текста с этим номером
        pdf.line(borders[0], 701 - step * no, borders[-1], 701 - step * no)
    for no, cells in enumerate(rows):
        for x, text in zip(borders, cells, strict=False):
            pdf.drawString(x + 3, 705 - step * no, text)
    pdf.save()
    return text_of(out.getvalue())


def test_rows_with_whole_sums_are_not_merged():
    rows = [
        ["1", "Chair", "10", "817 000", "8 170 000"],
        ["", "Delivery", "", "", "500 000"],
        ["", "Total", "", "", "8 670 000"],
    ]
    assert table([40, 60, 200, 260, 330, 400], rows) == [
        "1 | Chair | 10 | 817 000 | 8 170 000",
        "_ | Delivery | _ | _ | 500 000",
        "_ | Total | _ | _ | 8 670 000",
    ]


def test_wrapped_row_does_not_join_column_numbers():
    numbers = [str(n) for n in range(1, 10)]
    rows = [numbers, ["", "Scrap"], ["1", "metal", "", "168", "", "20,930", "", "", "7,00"]]
    lines = table([40 + 50 * i for i in range(10)], rows, separators=[0])
    assert lines[0] == " | ".join(f"[{n}]" for n in numbers)
    assert lines[1] == "[1] 1 | [2] Scrap metal | [4] 168 | [6] 20,930 | [9] 7,00"


@pytest.mark.parametrize("kind", ["wide", "many"])
def test_heavy_drawing_does_not_hang(kind):
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=(14000, 800) if kind == "wide" else A4)
    pdf.setFont("Helvetica", 9)
    if kind == "wide":
        for i in range(3000):
            pdf.line(4 * i, 0, 4 * i, 800)
        for y in range(50, 790, 12):
            pdf.drawString(20, y, "Invoice 77 total 1500.00 " * 20)
    else:
        for i in range(60_000):
            pdf.rect(i % 500, i % 800, 6, 6)
        pdf.drawString(20, 400, "Invoice 77 total 1500.00")
    pdf.save()
    started = time.perf_counter()
    assert "1500.00" in "".join(text_of(out.getvalue()))
    assert time.perf_counter() - started < 5


WRAPPED = [
    ["1", "Form rectangular", "5,000", "5,00", "25,00"],
    ["", "145x120"],
    ["2", "Box", "1,000", "7,00", "7,00"],
]


def test_wrapped_name_joins_its_row():
    lines = table([40, 60, 200, 260, 330, 400], WRAPPED, separators=[1])
    assert lines[0] == "1 | Form rectangular 145x120 | 5,000 | 5,00 | 25,00"
    assert lines[1] == "2 | Box | 1,000 | 7,00 | 7,00"


def test_without_row_lines_nothing_is_joined():
    """Непонятно, чьё «145x120»: первой строки или второй."""
    lines = table([40, 60, 200, 260, 330, 400], WRAPPED)
    assert [line.split(" | ")[1] for line in lines] == ["Form rectangular", "145x120", "Box"]


def typed(*pieces):
    """Символы без шрифта: (x, y, текст), ширина буквы 3, высота 7."""
    return [
        _Char(x + 3 * i, y, x + 3 * i + 3, y + 7, char)
        for x, y, text in pieces
        for i, char in enumerate(text)
        if char != " "
    ]


FORM = "Общество с Ограниченной Ответственностью"


def test_legal_form_above_the_name_joins_it():
    # УПД № 703: форма покупателя напечатана строкой выше, над его названием.
    chars = typed(
        (570, 476, FORM), (90, 467, "Продавец:"), (250, 467, 'ООО "Завод"'),
        (490, 467, "Покупатель:"), (570, 467, '"ВОРОНЕЖ-ВТОРМЕТ"'), (760, 467, "(6)"),
    )  # fmt: skip
    assert _lines(chars, [], []) == [
        f'Продавец: | ООО "Завод" | Покупатель: | {FORM} "ВОРОНЕЖ-ВТОРМЕТ" | (6)'
    ]


def test_both_legal_forms_join_their_own_names():
    chars = typed(
        (90, 476, FORM), (400, 476, "Акционерное общество"),
        (90, 467, "«Альфа»"), (400, 467, "«Бета»"),
    )  # fmt: skip
    assert _lines(chars, [], []) == [f"{FORM} «Альфа» | Акционерное общество «Бета»"]


@pytest.mark.parametrize(
    "below",
    [
        (570, 440, '"ВТОРМЕТ"'),  # далеко
        (90, 467, '"ВТОРМЕТ"'),  # другая колонка
        (570, 467, 'ООО "ВТОРМЕТ"'),  # форма уже есть
        (570, 467, "394088, Воронеж"),  # не название
    ],
)
def test_legal_form_stays_when_the_name_is_not_under_it(below):
    assert _lines(typed((570, 476, FORM), below), [], []) == [FORM, below[2]]


def test_legal_form_split_in_two_lines_joins_the_name():
    chars = typed(
        (570, 485, "Общество с ограниченной"), (570, 476, "ответственностью"),
        (490, 467, "Покупатель:"), (570, 467, "«Альфа»"),
    )  # fmt: skip
    assert _lines(chars, [], []) == [f"Покупатель: | {FORM.capitalize()} «Альфа»"]


def test_split_legal_form_next_to_its_label_stays():
    chars = typed(
        (90, 485, "Продавец:"), (250, 485, "Общество с ограниченной"),
        (250, 476, "ответственностью"), (250, 467, "«Альфа»"),
    )  # fmt: skip
    assert _lines(chars, [], [])[0] == "Продавец: | Общество с ограниченной"


def test_one_word_under_two_split_forms_is_left_alone():
    half = "Общество с ограниченной"
    chars = typed((90, 485, half), (200, 485, half), (140, 476, "ответственностью"))
    assert _lines(chars, [], []) == [f"{half} | {half}", "ответственностью"]


def test_kazakh_legal_form_joins_the_name():
    form = "Товарищество с ограниченной ответственностью"
    chars = typed((90, 476, form), (90, 467, "«Алатау»"))
    assert _lines(chars, [], []) == [f"{form} «Алатау»"]


def test_legal_form_joins_the_name_inside_a_table():
    borders = [_Border(x, 460, 490) for x in (80, 240, 480, 560, 800)]
    chars = typed((570, 476, FORM), (90, 467, "Кому"), (570, 467, '"ВТОРМЕТ"'))
    assert _lines(chars, borders, []) == [f'Кому | _ | _ | {FORM} "ВТОРМЕТ"']


@pytest.mark.parametrize("borders", [[], [_Border(x, 460, 490) for x in (80, 240, 480, 560, 800)]])
def test_legal_form_next_to_its_label_is_not_torn_off(borders):
    chars = typed((90, 476, "Продавец:"), (250, 476, FORM), (250, 467, '"Завод"'))
    first = _lines(chars, borders, [])[0]
    assert first.startswith(f"Продавец: | {FORM}")


def test_torg_party_label_next_to_the_lower_line():
    chars = typed(
        (90, 520, 'ООО "Абрис", ИНН 6729017878, адрес:'), (450, 520, "Форма по ОКУД"),
        (40, 511, "Поставщик"), (90, 511, "г. Смоленск, р/с 1 в банке"), (450, 511, "по ОКПО"),
        (90, 502, "организация, адрес, телефон"),
        (90, 480, 'ООО "Б", ИНН 3664063243'),
        (40, 471, "Плательщик"), (90, 471, "г. Орёл"),
        (90, 462, "организация, адрес, телефон"),
    )  # fmt: skip
    lines = _lines(chars, [], [])
    expected = 'Поставщик | ООО "Абрис", ИНН 6729017878, адрес: г. Смоленск, р/с 1 в банке'
    assert f"{expected} | по ОКПО" in lines and "Форма по ОКУД" in lines
    assert 'Плательщик | ООО "Б", ИНН 3664063243 г. Орёл' in lines


def test_inn_below_its_label_goes_to_the_right_party():
    chars = typed(
        (90, 440, "ИНН/КПП продавца:"), (470, 440, "ИНН/КПП покупателя:"),
        (570, 440, "3664063243/366201001"), (210, 431, "3600000000/360000000"),
    )  # fmt: skip
    assert _lines(chars, [], []) == [
        "ИНН/КПП продавца: | 3600000000/360000000 | ИНН/КПП покупателя: | 3664063243/366201001"
    ]


def test_wrapped_name_beside_nested_rows():
    # УПД с прослеживаемостью: линии делят только правые колонки.
    edges = (40, 60, 200, 260, 330, 400)
    borders = [_Border(x, 460, 500) for x in edges]
    horizontal = [(500, 40, 400), (480, 330, 400), (460, 40, 400)]
    chars = typed(
        (62, 488, "Камнерезный"), (340, 486, "50"),
        (45, 478, "1"), (62, 478, "станок SK\xad"), (210, 478, "200"), (270, 478, "7,00"),
        (62, 468, "800"), (340, 466, "70"),
    )  # fmt: skip
    assert _lines(chars, borders, horizontal) == [
        "1 | Камнерезный станок SK-800 | 200 | 7,00 | _",
        "_ | _ | _ | _ | 50",
        "_ | _ | _ | _ | 70",
    ]


def test_table_goes_on_without_header_on_the_next_page():
    """Счёт-фактура на 14 строк: на второй странице нет номеров граф, а числа стоят вразнобой."""
    graphs = ["1", "1a", "1b", "2", "2a", "3", "4", "5", "7", "8", "9"]
    item = ["{}", "Name {}", "-", "796", "pcs", "3 200", "18,90", "60 480,00", "22%", "13 305,60"]
    item.append("73 785,60")
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=(800, 400))
    for page in range(2):
        pdf.setFont("Helvetica", 8)
        rows = [graphs] * (page == 0) + [[c.format(page * 2 + n) for c in item] for n in (1, 2)]
        pdf.grid([20 + 65 * i for i in range(12)], [350 - 40 * i for i in range(len(rows) + 1)])
        for i, row in enumerate(rows):
            for k, text in enumerate(row):
                shift = 6 if k in (7, 9, 10) and row is not graphs else 0
                pdf.drawString(24 + 65 * k, 327 - 40 * i + shift, text)
        pdf.showPage()
    pdf.save()
    pages = document_lines(pdfium.PdfDocument(out.getvalue()))
    found = [line for page in pages for line in page.splitlines() if re.match(r"\[1\] \d", line)]
    assert found == [
        f"[1] {n} | [1a] Name {n} | [1b] - | [2] 796 | [2a] pcs | [3] 3 200 | [4] 18,90 | "
        "[5] 60 480,00 | [7] 22% | [8] 13 305,60 | [9] 73 785,60"
        for n in (1, 2, 3, 4)
    ]
