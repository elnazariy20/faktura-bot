"""Чтение через Groq, Gemini, Z.ai или свою модель: формат запроса один (OpenAI chat completions).

Модели стоят в очереди. Лимит первой исчерпан или она не отвечает — документ читает следующая.
Очередей две: PDF с текстом читает любая модель, фото и сканы — только модели со зрением.
Если задана своя модель (LOCAL_BASE_URL), в обеих очередях только она.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

import aiohttp
import pypdfium2 as pdfium

from faktura.config import Settings
from faktura.extract import MIN_TEXT, PDF_LOCK, SYSTEM_PROMPT, RawDoc, prepare, to_invoice
from faktura.models import Invoice, LimitReached, ServiceDown, Unreadable, parse_decimal
from faktura.orient import upright
from faktura.pdf_text import document_lines
from faktura.validate import validate

log = logging.getLogger(__name__)

NO_NUMBERS = "Не удалось прочитать суммы. Пришлите более чёткое фото или PDF от поставщика."
BLURRED = (
    "Мелкий текст на фото не читается: ИНН и суммы не сходятся. "
    "Пришлите PDF от поставщика или это же фото файлом, без сжатия."
)
URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "zai": "https://api.z.ai/api/paas/v4/chat/completions",
}
MAX_SCAN_PAGES = 3  # больше картинок в одном запросе Groq не принимает
SCAN_SIDE = 2000  # длинная сторона скана в пикселях
MAX_SCALE = 10
MAX_WAIT = 75  # всего на документ: минутный лимит можно переждать, суточный — нет
MAX_TIME = 240  # на весь PDF с текстом, на фото — photo_time: человек ждёт
MIN_TIME = 3  # за меньшее время модель не ответит, спрашивать незачем
REQUEST_TIME = 120  # один запрос
# Пока в очереди есть другой свободный сервис, время ограничено: (одна модель, все модели сервиса).
# Groq обычно отвечает за 2–5 с; если завис, документ уходит к Gemini. Бесплатный Gemini в час пик
# молчит минутами, а удачные ответы на фото приходят за 10–20 с: двум моделям должно хватить.
HURRY = {"groq": (30, 30), "gemini": (20, 30)}
HURRY_PHOTO = {"groq": (15, 15), "gemini": (20, 40)}
RESERVE = 10  # столько Groq и Gemini всегда оставляют следующим
FAIR_TIME = 14  # не ответила за меньшее время — это ещё не поломка
DAILY_PAUSE = 900  # модель без суточного лимита не трогаем, потом проверяем снова
BROKEN_PAUSE = 300  # нет связи, неверный ключ, модель убрали
ZAI_BUSY = "1305"  # модель перегружена у всех, а не наш лимит
# Groq: «tokens per day», Gemini: «GenerateRequestsPerDay…», Z.ai: лимит пакета или баланс.
_DAILY = re.compile(r"per ?day|limit will reset|resets at|insufficient balance", re.IGNORECASE)
_RETRY_DELAY = re.compile(r'"retryDelay": "(\d+(?:\.\d+)?)s"')

DOWN = "Сервис распознавания сейчас недоступен. Попробуйте ещё раз позже."
_TEXT_NOTE = """
The document is given as text taken from a PDF. " | " separates table cells, one row per line. \
"_" is an empty cell: count the cells to match a value with its column heading. \
A number in square brackets is the printed column number of an official form; it is not a value. \
In счёт-фактура and УПД [2] is unit code, [2а] unit, [3] quantity, [4] price, \
[5] amount without VAT, [7] VAT rate, [8] VAT, [9] amount with VAT. In ТОРГ-12 [2] is name, \
[4] unit, [5] unit code, [10] quantity, [11] price, [12] amount without VAT, [13] VAT rate, \
[14] VAT, [15] amount with VAT. \
In ТОРГ-12 the seller is "Поставщик", the buyer is "Плательщик" (their text starts with the \
company name), and the document number and date are in the row "ТОВАРНАЯ НАКЛАДНАЯ". \
If the total amount with VAT is a dash, total_gross is the total amount without VAT. \
A long cell can wrap: lines without a row number just above or below a row \
belong to that row's cell."""
_JSON_NOTE = "\nAnswer with one JSON object that matches this JSON Schema:\n"
# GLM в ответ на схему иногда присылает саму схему, тогда помогает образец. Но по фото
# с образцом она путает графы, поэтому там он только для второй попытки.
_EXAMPLE_NOTE = (
    "\nAnswer with one JSON object with exactly these keys. Replace each description with "
    "the printed value, or with null if it is not printed or left blank:\n"
)
_PARTY = {"name": "company name", "inn": "digits of ИНН"}
_LINE = {
    "name": "item name",
    "unit": "unit",
    "qty": "quantity",
    "price": "price",
    "vat_rate": "VAT rate",
    "vat": "VAT amount",
    "total": "row amount with VAT",
}
_EXAMPLE = {
    "is_invoice": True,
    "number": "document number",
    "date": "document date as YYYY-MM-DD",
    "seller": _PARTY,
    "buyer": _PARTY,
    "currency": "ISO code",
    "lines": [_LINE],
    "total_net": "total without VAT",
    "total_vat": "total VAT",
    "total_gross": "total with VAT",
}


def _image_part(jpeg: bytes) -> dict[str, Any]:
    url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    return {"type": "image_url", "image_url": {"url": url}}


def build_content(data: bytes, mime: str) -> str | list[dict[str, Any]]:
    """Строка = текст PDF, список = картинки для модели со зрением."""
    data, mime = prepare(data, mime)
    if mime != "application/pdf":
        return [_image_part(data)]
    with PDF_LOCK:
        document = pdfium.PdfDocument(data)
        try:
            pages = document_lines(document)
            if all(len(text) >= MIN_TEXT for text in pages):
                return "\n\n".join(f"[page {no}]\n{text}" for no, text in enumerate(pages, 1))
            if len(pages) > MAX_SCAN_PAGES:
                raise Unreadable(
                    f"Это скан на {len(pages)} страниц, а можно не больше {MAX_SCAN_PAGES}. "
                    "Разделите файл на части."
                )
            scans = []
            for page in document:
                # Приложения-сканеры ставят любой размер страницы, иногда с ладонь: мерим в пикселях
                scale = min(MAX_SCALE, SCAN_SIDE / max(page.get_size()))
                scans.append(page.render(scale=scale).to_pil().convert("RGB"))
        except pdfium.PdfiumError as exc:
            raise Unreadable("PDF не читается. Сохраните его заново и пришлите ещё раз.") from exc
        finally:
            document.close()
    parts = []
    for scan in upright(scans):
        out = io.BytesIO()
        scan.save(out, "JPEG", quality=88)
        parts.append(_image_part(out.getvalue()))
    return parts


_INN = {
    "seller": re.compile(
        r"ИНН(?:/КПП)? продавца:?[ |]*(\d{12}|\d{10})\b|^Поставщик\b.*?ИНН:? (\d{12}|\d{10})\b",
        re.M,
    ),
    "buyer": re.compile(
        r"ИНН(?:/КПП)? покупателя:?[ |]*(\d{12}|\d{10})\b|^Плательщик\b.*?ИНН:? (\d{12}|\d{10})\b",
        re.M,
    ),
}
_TORG_NUMBER = re.compile(r"^ТОВАРНАЯ НАКЛАДНАЯ \| ([^|\n]+?) \| \d\d\.\d\d\.\d{4}\b", re.M)
_CELL = re.compile(r"\[(\d{1,2}[а-я]?)\] ([^|]*)")
_AMOUNT = re.compile(r"\d[\d \xa0]*(?:[.,]\d+)?")
# Одно число: пробел только между тысячами. «10  5 000,00» — это слипшиеся количество и цена
_PRINTED = re.compile(r"(?:\d{1,3}(?:[ \xa0]\d{3})+|\d+)(?:[.,]\d+)?")
_TOTAL_ROW = re.compile(r"\b(?:Всего|Итого)\b")
_ROUBLES = re.compile(r"\bруб(\b|л)|₽", re.IGNORECASE)
_DASH = re.compile(r"[-–—]+")


def _cells(row: str) -> dict[str, str]:
    return {no: value.strip() for no, value in _CELL.findall(row)}


def _bind_names(raw: RawDoc, rows: list[str]) -> None:
    """Модель иногда дописывает сокращения: «прямоуг.» → «прямоугольная». Верим бумаге."""
    names = []
    for cells in map(_cells, rows):
        if cells.get("1", "").isdigit():  # номер строки, название в следующей графе
            names.append(cells.get("1а") or cells.get("2", ""))
    if len(names) != len(raw.lines):
        return
    for line, name in zip(raw.lines, names, strict=True):
        read, printed = ("".join((text or "").lower().split()) for text in (line.name, name))
        # Напечатанное целиком входит в ответ — значит, в строке только начало названия.
        if printed not in read and SequenceMatcher(None, read, printed).ratio() > 0.8:
            line.name = name


def _drop_wrapped_rows(raw: RawDoc, rows: list[str]) -> None:
    """В УПД у товара бывает несколько строк прослеживаемости, и модель выдаёт их за товары.

    Оставляем строки с печатным номером, если их суммы нашлись и дают итог документа.
    """
    amounts = [
        parse_decimal(cells.get("9")) for cells in map(_cells, rows) if cells.get("1", "").isdigit()
    ]
    if not 0 < len(amounts) < len(raw.lines) or None in amounts:
        return
    if sum(filter(None, amounts)) != parse_decimal(raw.total_gross):
        return
    kept, rest = [], iter(raw.lines)
    for amount in amounts:
        line = next((line for line in rest if parse_decimal(line.total) == amount), None)
        if line is None:
            return
        kept.append(line)
    raw.lines = kept


# Графы официальных бланков: УПД и счёт-фактура, ТОРГ-12
_UPD = {"unit": "2а", "qty": "3", "price": "4", "vat_rate": "7", "vat": "8", "total": "9"}
_TORG = {"unit": "4", "qty": "10", "price": "11", "vat_rate": "13", "vat": "14", "total": "15"}


def _columns(text: str) -> dict[str, str] | None:
    if "[2а]" in text:
        return _UPD
    return _TORG if "ТОВАРНАЯ НАКЛАДНАЯ" in text and "[15]" in text else None


def _item_cells(rows: list[str], total: str) -> list[dict[str, str]]:
    """Ячейки каждой строки товара. Суммы бывают напечатаны чуть выше или ниже названия."""
    tables = []
    for row in rows:
        cells = _cells(row)
        document_total = not cells.get("1", "").isdigit() and _TOTAL_ROW.search(row)
        tables.append({} if document_total else cells)
    numbered = [cells.get("1", "").isdigit() for cells in tables]
    items = []
    for i, cells in enumerate(tables):
        if not numbered[i]:
            continue
        near = [j for j in (i - 1, i + 1) if 0 <= j < len(tables) and "1" not in tables[j]]
        if total in cells:
            # Рядом число в той же графе: сумма разбита на две строки, половине верить нельзя.
            split = {no for j in near for no, cell in tables[j].items() if _AMOUNT.fullmatch(cell)}
            cells = {no: "?" if no in split else cell for no, cell in cells.items()}
        else:
            near = [j for j in near if _PRINTED.fullmatch(tables[j].get(total, ""))]
            # Две строки сумм или одна между двумя товарами: неизвестно, чья она.
            if len(near) == 1 and sum(numbered[max(0, near[0] - 1) : near[0] + 2]) == 1:
                cells = tables[near[0]] | cells
        items.append(cells)
    return items


def _same_order(raw: RawDoc, items: list[dict[str, str]], column: str) -> bool:
    """Строки ответа идут как в бланке. Иначе товар получил бы числа соседа."""
    read = ["".join((line.name or "").lower().split()) for line in raw.lines]
    printed = ["".join(cells.get(column, "").lower().split()) for cells in items]

    def same(one: str, other: str) -> bool:
        return bool(one and other) and (one in other or other in one)

    return all(
        same(name, own) or not any(same(name, other) for other in printed)
        for name, own in zip(read, printed, strict=True)
    )


def _bind_cells(raw: RawDoc, text: str) -> None:
    """Числа строк берутся из граф бланка: модель принимает код единицы 796 за количество."""
    if (columns := _columns(text)) is None:
        return
    items = _item_cells(text.splitlines(), columns["total"])
    if len(items) != len(raw.lines):
        return
    if not _same_order(raw, items, "1а" if columns is _UPD else "2"):
        return
    printed = {parse_decimal(cell) for cell in re.split(r"\||\[\d{1,2}[а-я]?\]|\n", text)}
    for line, cells in zip(raw.lines, items, strict=True):
        values = [
            cells.get(column, "").rstrip("% ") for column in (columns["qty"], columns["price"])
        ]
        clear = all(not v or _DASH.fullmatch(v) or _PRINTED.fullmatch(v) for v in values)
        for name, column in columns.items():
            cell = cells.get(column, "").rstrip("% ")
            if name == "unit":
                if cell and not _DASH.fullmatch(cell) and (line.unit or "0").isdigit():
                    line.unit = cell
            elif _PRINTED.fullmatch(cell) and (value := parse_decimal(cell)) is not None:
                if parse_decimal(getattr(line, name)) != value:
                    setattr(line, name, str(value))
            elif clear and name in ("qty", "price") and (not cell or _DASH.fullmatch(cell)):
                if parse_decimal(getattr(line, name)) not in printed:
                    setattr(line, name, None)  # графа пустая, и такого числа на странице нет


def _date_is_printed(date: str, text: str) -> bool:
    """Пустую дату модель может выдумать. Год должен быть на странице."""
    if not (year := re.match(r"(20\d\d)-", date)):
        return True
    short = rf"\d[./-]{year[1][2:]}(?!\d)"
    return year[1] in "".join(text.split()) or bool(re.search(short, text))


def _net_as_total(row: str) -> str | None:
    """Графа 5, если в графе 9 («стоимость с налогом») прочерк: НДС в документе нет."""
    cells = _cells(row)
    net = cells.get("5", "")
    if _DASH.fullmatch(cells.get("9", "")) and _AMOUNT.fullmatch(net):
        return re.sub(r"[ \xa0]", "", net).replace(",", ".")
    return None


def bind_printed(raw: RawDoc, text: str) -> RawDoc:
    """Ставит то, что видно из расположения на странице, вместо ответа модели.

    ИНН стоит у своей подписи, а прочерк вместо суммы с НДС означает сумму без НДС.
    Если подпись встретилась с разными номерами, решает модель.
    """
    raw = raw.model_copy(deep=True)
    for side, pattern in _INN.items():
        found = {a or b for a, b in pattern.findall(text)}
        if len(found) == 1:
            getattr(raw, side).inn = found.pop()
    if len(numbers := set(_TORG_NUMBER.findall(text))) == 1:
        raw.number = numbers.pop()
    if raw.date and not _date_is_printed(raw.date, text):
        raw.date = None
    if "[2а]" in text:
        _drop_wrapped_rows(raw, text.splitlines())
    _bind_names(raw, text.splitlines())
    _bind_cells(raw, text)
    if not raw.currency and _ROUBLES.search(text) and "белорус" not in text.lower():
        raw.currency = "RUB"
    if "[2а]" not in text:  # номера граф ТОРГ-12 значат другое
        return raw
    rows = [row for row in text.splitlines() if re.search(r"\[5\] [^|\s]", row)]
    totals = [row for row in rows if "Всего к оплате" in row]
    items = [row for row in rows if row not in totals and "[1" in row]
    if len(totals) == 1 and (total := _net_as_total(totals[0])):
        raw.total_gross = total
    if len(items) == len(raw.lines):
        for line, row in zip(raw.lines, items, strict=True):
            line.total = _net_as_total(row) or line.total
    return raw


@dataclass(frozen=True)
class Step:
    """Одна модель в очереди."""

    provider: str  # ключ URLS или "local", от него зависят поля запроса
    model: str
    api_key: str = field(repr=False)
    url: str = ""


@dataclass
class _Pause:
    until: float
    limit: bool  # 429, а не поломка
    daily: bool = False


def _body(step: Step, content: str | list[dict[str, Any]], attempt: int = 1) -> dict[str, Any]:
    photo = isinstance(content, list)
    schema = RawDoc.model_json_schema()
    system = SYSTEM_PROMPT + ("" if photo else _TEXT_NOTE)
    body: dict[str, Any] = {"model": step.model}
    if step.provider == "local":
        body |= {"max_tokens": 16000, "temperature": 0}
        # Замер qwen3.5:9b в Ollama, верно полей из 400: схема текстом и json_object — 395,
        # образец и json_object — 391, образец и строгая схема — 133 (все суммы пустые).
        if attempt == 1:
            system += _JSON_NOTE + json.dumps(schema, ensure_ascii=False)
            body |= {"reasoning_effort": "none", "response_format": {"type": "json_object"}}
        else:  # старые версии серверов этих полей не знают: второй раз без них
            system += _EXAMPLE_NOTE + json.dumps(_EXAMPLE, ensure_ascii=False)
    elif step.provider == "groq" and not photo:
        body |= {
            "max_completion_tokens": 16000,
            "temperature": 0,
            "reasoning_effort": "low",
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "invoice", "strict": True, "schema": schema},
            },
        }
    elif step.provider == "zai":  # у бесплатных GLM нет режима JSON
        if photo and attempt == 1:
            system += _JSON_NOTE + json.dumps(schema, ensure_ascii=False)
        else:
            system += _EXAMPLE_NOTE + json.dumps(_EXAMPLE, ensure_ascii=False)
        body |= {"max_tokens": 16000, "temperature": 0, "thinking": {"type": "disabled"}}
    else:
        system += _JSON_NOTE + json.dumps(schema, ensure_ascii=False)
        if step.provider == "groq":
            body |= {
                "max_completion_tokens": 16000,
                "temperature": 0,
                "reasoning_effort": "none",
                "response_format": {"type": "json_object"},
            }
        else:  # Gemini: размышления входят в max_tokens, выключить их нельзя
            body |= {
                "max_tokens": 24000,
                "reasoning_effort": "low",
                "response_format": {"type": "json_object"},
            }
    body["messages"] = [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]
    return body


def _json_text(text: str) -> str:
    """Ответ без обёртки ```json и пояснений вокруг."""
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1]


class _NoNumbers(ValueError):
    """Строки прочитаны, а количества и суммы все пустые: модель не справилась."""


def _lines_lost(raw: RawDoc, content: str | list[dict[str, Any]]) -> bool:
    """Сумма есть, а строк товаров нет или меньше, чем в бланке. При повторе они бывают."""
    if not raw.is_invoice:
        return False
    if raw.lines:
        columns = _columns(content) if isinstance(content, str) else None
        if columns is None:
            return False
        items = _item_cells(str(content).splitlines(), columns["total"])
        # Второй экземпляр или накладная с УПД в одном файле — те же товары с теми же номерами
        return len(raw.lines) < len({cells["1"] for cells in items})
    if isinstance(content, list):
        return bool(parse_decimal(raw.total_gross))
    # В тексте видно, есть ли что читать: номер строки, за ним название.
    # В УПД перед номером бывает код товара: «[А] 12.43.1 | [1] 1 | [1а] Станок».
    rows = re.search(
        r"^(?:\[1\] )?\d{1,3} \| .*[^\W\d_]{3}|\| \[1\] \d{1,3} \| .*[^\W\d_]{3}", content, re.M
    )
    return bool(rows) and bool(parse_decimal(raw.total_gross))


def _parse(text: str) -> RawDoc:
    """Ответ модели. ValueError с причиной, если это не данные документа.

    GLM пишет "seller": null вместо пустых полей, а числа иногда без кавычек. Это не ошибка.
    """
    try:
        data = json.loads(_json_text(text), parse_float=str, parse_int=str)
    except (ValueError, RecursionError):
        raise ValueError("не JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("is_invoice"), bool):
        raise ValueError("нет is_invoice")
    if data["is_invoice"] and "lines" not in data:
        raise ValueError("нет lines")
    if data.get("number") == _EXAMPLE["number"]:
        raise ValueError("повторён образец")

    def pick(source: object, keys: Iterable[str]) -> dict[str, Any]:
        found = {} if source is None else source
        if not isinstance(found, dict):
            raise ValueError("неверный тип")
        values = {key: found.get(key) for key in keys}
        if not all(value is None or isinstance(value, str) for value in values.values()):
            raise ValueError("неверный тип")
        return values

    lines = data.get("lines") or []
    if not isinstance(lines, list):
        raise ValueError("неверный тип")
    raw = RawDoc.model_validate(
        {
            **pick(data, RawDoc.model_fields.keys() - {"is_invoice", "seller", "buyer", "lines"}),
            "is_invoice": data["is_invoice"],
            "seller": pick(data.get("seller"), _PARTY),
            "buyer": pick(data.get("buyer"), _PARTY),
            "lines": [pick(row, _LINE) for row in lines if row is not None],
        }
    )
    numbers = [raw.total_net, raw.total_vat, raw.total_gross]
    for line in raw.lines:
        numbers += [line.qty, line.price, line.vat, line.total]
    if raw.is_invoice and raw.lines and all(parse_decimal(value) is None for value in numbers):
        raise _NoNumbers("нет ни одного числа")
    return raw


def _misread(raw: RawDoc) -> bool:
    """Фото прочитано наугад: неверны оба ИНН и не сходятся суммы. Такое показывать нельзя."""
    if not raw.is_invoice:
        return False
    try:
        codes = [issue.code for issue in validate(to_invoice(raw))]
    except Unreadable:
        return False
    sums = {"LINE_MISMATCH", "VAT_MISMATCH", "TOTAL_MISMATCH"}
    return codes.count("BAD_INN") > 1 and not sums.isdisjoint(codes)


class _Broken(Exception):
    """Своя модель не отвечает. Ждать нечего: другой нет, а пауза задержала бы следующих."""


class ChatReader:
    def __init__(
        self,
        text_steps: Sequence[Step],
        photo_steps: Sequence[Step],
        on_usage: Callable[[int, int], None] | None = None,
        photo_time: float = 60,
    ) -> None:
        self.photo_time = photo_time
        self.text_steps = tuple(text_steps)
        self.photo_steps = tuple(photo_steps)
        self.on_usage = on_usage
        self._pauses: dict[Step, _Pause] = {}  # общая память: следующий документ не ждёт зря

    async def extract(self, data: bytes, mime: str) -> Invoice:
        started = time.monotonic()
        try:  # поворот фото тоже занимает время и входит в общий срок
            work = asyncio.to_thread(build_content, data, mime)
            content = await asyncio.wait_for(work, self.photo_time)
        except asyncio.TimeoutError as exc:
            raise ServiceDown(DOWN) from exc
        photo = isinstance(content, list)
        steps = self.photo_steps if photo else self.text_steps
        deadline = started + (self.photo_time if photo else MAX_TIME)
        raw = await self._read(content, steps, photo, deadline)
        invoice = to_invoice(bind_printed(raw, content) if isinstance(content, str) else raw)
        invoice.from_image = photo
        return invoice

    async def _read(
        self,
        content: str | list[dict[str, Any]],
        steps: tuple[Step, ...],
        photo: bool,
        deadline: float,
    ) -> RawDoc:
        waited = 0.0
        hurry = HURRY_PHOTO if photo else HURRY
        spent: dict[str, float] = {}  # сколько секунд занял каждый сервис
        failed: set[Step] = set()  # этот документ модель не осилила, спрашивать её снова незачем
        unreadable: Unreadable | None = None
        spare: RawDoc | None = None  # ответ не со всеми строками: на случай, если лучше не будет
        while True:
            deferred: set[Step] = set()  # свою долю времени использовали, уступают другим
            for step in steps:
                if step in failed or self._left(step) > 0:
                    continue
                if deadline - time.monotonic() < MIN_TIME:
                    break
                left = deadline - time.monotonic()
                timeout = left if step.provider == "local" else float(REQUEST_TIME)
                until = deadline
                if step.provider in hurry:
                    # Через сколько освободится кто-то из следующих сервисов
                    free = min(
                        (
                            max(self._left(s), 0.0)
                            for s in steps[steps.index(step) + 1 :]
                            if s.provider != step.provider and s not in failed
                        ),
                        default=left,
                    )
                    if free < left - MIN_TIME:
                        one, together = hurry[step.provider]
                        quota = min(one, together - spent.get(step.provider, 0.0), left - RESERVE)
                        timeout = max(quota, free)  # пока остальные заняты, время не пропадает
                        if timeout < 5:
                            deferred.add(step)
                            continue
                        until = time.monotonic() + timeout  # на обе попытки вместе
                asked = time.monotonic()
                try:
                    raw = await self._ask_twice(step, content, timeout, until)
                except Unreadable as exc:  # у следующей модели предел может быть больше
                    unreadable = unreadable or exc
                    raw = None
                except _Broken:
                    raw = None
                spent[step.provider] = spent.get(step.provider, 0.0) + time.monotonic() - asked
                if raw is not None and photo and _misread(raw):
                    log.warning("%s: фото прочитано с ошибками", step.model)
                    unreadable = unreadable or Unreadable(BLURRED)
                    failed.add(step)
                    continue
                if raw is not None and _lines_lost(raw, content):
                    log.warning("%s: в ответе не все строки товаров", step.model)
                    if spare is None or len(raw.lines) > len(spare.lines):
                        spare = raw
                    failed.add(step)
                    continue
                if raw is not None:
                    self._pauses.pop(step, None)
                    log.info("Прочитано: %s", step.model)
                    return raw
                if self._left(step) <= 0:
                    failed.add(step)
            if spare is not None:
                return spare
            waiting = [step for step in steps if step not in failed]
            busy = [self._left(step) for step in waiting if step not in deferred]
            wait = max(0.0, min(busy, default=0.0 if deferred else MAX_WAIT + 1.0))
            late = time.monotonic() + wait > deadline - MIN_TIME
            if late or waited + wait > MAX_WAIT:
                break
            waited += wait
            await asyncio.sleep(wait)
            for step in waiting:
                if self._left(step) <= wait:
                    self._pauses.pop(step, None)
        pauses = [self._pauses.get(step) for step in waiting]
        if any(p and p.limit for p in pauses):
            # «Завтра» — только если до завтра не ответит ни одна модель.
            raise LimitReached(daily=all(p and p.daily for p in pauses), photo=photo)
        raise unreadable or ServiceDown(DOWN)

    def _left(self, step: Step) -> float:
        pause = self._pauses.get(step)
        return pause.until - time.monotonic() if pause else 0.0

    def _pause(self, step: Step, seconds: float, limit: bool = False, daily: bool = False) -> None:
        self._pauses[step] = _Pause(time.monotonic() + seconds, limit, daily)

    async def _ask_twice(
        self, step: Step, content: str | list[dict[str, Any]], timeout: float, deadline: float
    ) -> RawDoc | None:
        """None = не получилось: модель на паузе или дважды ответила не по схеме."""
        empty = False
        spare: RawDoc | None = None
        for attempt in (1, 2):
            timeout = min(timeout, deadline - time.monotonic())
            if timeout < MIN_TIME:
                break
            try:
                raw = await self._ask(step, _body(step, content, attempt), timeout)
                if raw is not None and _lines_lost(raw, content):
                    if spare is None or len(raw.lines) > len(spare.lines):
                        spare = raw
                elif raw is not None or self._left(step) > 0:
                    return raw or spare
            except _NoNumbers:
                empty = True
            log.warning("%s: ответ не принят, попытка %d", step.model, attempt)
        if empty and spare is None:
            raise Unreadable(NO_NUMBERS)
        return spare

    async def _post(
        self, step: Step, body: dict[str, Any], seconds: float
    ) -> tuple[int, dict[str, Any], float]:
        timeout = aiohttp.ClientTimeout(total=seconds)
        headers = {"Authorization": f"Bearer {step.api_key}"} if step.api_key else {}
        url = step.url or URLS[step.provider]
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.post(url, json=body, allow_redirects=False) as response:
                try:
                    payload = await response.json(content_type=None)
                except ValueError:
                    payload = {}
                try:
                    wait = float(response.headers.get("retry-after", 0))
                except ValueError:  # бывает и датой
                    wait = 0.0
                if isinstance(payload, list) and payload:  # так Gemini присылает ошибки
                    payload = payload[0]
                return response.status, payload if isinstance(payload, dict) else {}, wait

    async def _ask(self, step: Step, body: dict[str, Any], timeout: float) -> RawDoc | None:
        """Один запрос. None без паузы = ответ не по схеме, стоит спросить ещё раз."""
        try:
            status, payload, wait = await self._post(step, body, timeout)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.error("%s: %s", step.model, type(exc).__name__)
            if step.provider == "local":
                raise _Broken from exc
            hasty = isinstance(exc, asyncio.TimeoutError) and timeout < FAIR_TIME
            self._pause(step, 1.5 if hasty else BROKEN_PAUSE)
            return None
        if status != 200:
            error = payload.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            # Только статус и код: в тексте ошибки может быть содержимое документа.
            log.error("%s: status=%s, code=%s", step.model, status, code)
            if status == 413:
                raise Unreadable("Документ слишком большой. Разделите его на части.")
            if status == 429 and str(code) == ZAI_BUSY:
                self._pause(step, 1.5)
            elif status == 429:
                reason = json.dumps(error, ensure_ascii=False)
                if not wait and (delay := _RETRY_DELAY.search(reason)):
                    wait = float(delay[1])
                # Минутный лимит отпускает за минуту, поэтому долгое ожидание тоже суточный.
                daily = bool(_DAILY.search(reason)) or wait > MAX_WAIT
                seconds = wait if wait > MAX_WAIT else DAILY_PAUSE if daily else max(wait, 1) + 0.5
                self._pause(step, seconds, limit=True, daily=daily)
            elif status >= 500:
                self._pause(step, max(wait, 1.0) + 0.5)
            elif status in (400, 422):
                pass  # не понравился запрос: вторая попытка может отличаться
            elif step.provider == "local":
                raise _Broken
            else:
                self._pause(step, BROKEN_PAUSE)
            return None
        try:
            choice = payload["choices"][0]
            text, finish = choice["message"]["content"], choice["finish_reason"]
            usage = payload["usage"]
            if self.on_usage:
                self.on_usage(usage["prompt_tokens"], usage["completion_tokens"])
        except (KeyError, IndexError, TypeError):
            return None
        if finish == "length":
            raise Unreadable("В документе слишком много строк. Разделите его на части.")
        try:
            return _parse(text or "")
        except _NoNumbers:
            raise
        except ValueError as exc:  # причина без текста ответа: в нём данные документа
            log.warning("%s: %s, символов %d", step.model, exc, len(text or ""))
            return None


def make_steps(settings: Settings) -> tuple[list[Step], list[Step]]:
    """Очереди для текста и для фото: Groq, Gemini, Z.ai. Без ключа сервис пропускается.

    Со своей моделью внешних сервисов в очереди нет, даже если их ключи остались в .env.
    """
    if settings.local_base_url:
        url = settings.local_base_url.rstrip("/") + "/chat/completions"
        own = Step("local", settings.local_model, settings.local_api_key.get_secret_value(), url)
        return [own], [own]
    text: list[Step] = []
    photo: list[Step] = []
    if key := settings.groq_api_key.get_secret_value():
        text.append(Step("groq", settings.groq_model, key))
        photo.append(Step("groq", settings.groq_vision_model, key))
    if key := settings.gemini_api_key.get_secret_value():
        both = [Step("gemini", model, key) for model in settings.gemini_models]
        text += both
        photo += both
    if key := settings.zai_api_key.get_secret_value():
        text += [Step("zai", model, key) for model in settings.zai_models]
        photo.append(Step("zai", settings.zai_vision_model, key))
    return text, photo
