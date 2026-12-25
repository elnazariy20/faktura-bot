"""Чтение через Gemini, Groq и Z.ai: у всех один формат запроса (OpenAI chat completions).

Модели стоят в очереди. Лимит первой исчерпан или она не отвечает — документ читает следующая.
Очередей две: PDF с текстом читает любая модель, фото и сканы — только модели со зрением.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

import aiohttp
import pypdfium2 as pdfium
from pydantic import ValidationError

from faktura.config import Settings
from faktura.extract import MIN_TEXT, PDF_LOCK, SYSTEM_PROMPT, RawDoc, prepare, to_invoice
from faktura.models import Invoice, LimitReached, ServiceDown, Unreadable, parse_decimal
from faktura.orient import upright
from faktura.pdf_text import page_lines

log = logging.getLogger(__name__)

URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "zai": "https://api.z.ai/api/paas/v4/chat/completions",
}
MAX_SCAN_PAGES = 3  # больше картинок в одном запросе Groq не принимает
MAX_WAIT = 75  # всего на документ: минутный лимит можно переждать, суточный — нет
MAX_TIME = 240  # после этого новую модель уже не спрашиваем: человек ждёт
REQUEST_TIME = 120  # один запрос
# Бесплатный Gemini в час пик молчит минутами. Пока за ним в очереди есть другой сервис,
# одна модель получает 20 с, а все модели Gemini вместе — 30 с на документ.
HURRY = {"gemini": (20, 30)}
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
_EXAMPLE = {
    "is_invoice": True,
    "number": "document number",
    "date": "document date as YYYY-MM-DD",
    "seller": _PARTY,
    "buyer": _PARTY,
    "currency": "ISO code",
    "lines": [
        {
            "name": "item name",
            "unit": "unit",
            "qty": "quantity",
            "price": "price",
            "vat_rate": "VAT rate",
            "vat": "VAT amount",
            "total": "row amount with VAT",
        }
    ],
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
            pages = [page_lines(page) for page in document]
            if all(len(text) >= MIN_TEXT for text in pages):
                return "\n\n".join(f"[page {no}]\n{text}" for no, text in enumerate(pages, 1))
            if len(pages) > MAX_SCAN_PAGES:
                raise Unreadable(
                    f"Это скан на {len(pages)} страниц, а можно не больше {MAX_SCAN_PAGES}. "
                    "Разделите файл на части."
                )
            scans = []
            for page in document:
                scale = min(2.5, 2000 / max(page.get_size()))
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

    provider: str  # ключ URLS, от него зависят поля запроса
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
    if step.provider == "groq" and not photo:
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


class ChatReader:
    def __init__(
        self,
        text_steps: Sequence[Step],
        photo_steps: Sequence[Step],
        on_usage: Callable[[int, int], None] | None = None,
    ) -> None:
        self.text_steps = tuple(text_steps)
        self.photo_steps = tuple(photo_steps)
        self.on_usage = on_usage
        self._pauses: dict[Step, _Pause] = {}  # общая память: следующий документ не ждёт зря

    async def extract(self, data: bytes, mime: str) -> Invoice:
        content = await asyncio.to_thread(build_content, data, mime)
        photo = isinstance(content, list)
        raw = await self._read(content, self.photo_steps if photo else self.text_steps, photo)
        invoice = to_invoice(bind_printed(raw, content) if isinstance(content, str) else raw)
        invoice.from_image = photo
        return invoice

    async def _read(
        self, content: str | list[dict[str, Any]], steps: tuple[Step, ...], photo: bool
    ) -> RawDoc:
        started, waited = time.monotonic(), 0.0
        spent: dict[str, float] = {}  # сколько секунд занял каждый сервис
        failed: set[Step] = set()  # этот документ модель не осилила, спрашивать её снова незачем
        unreadable: Unreadable | None = None
        while True:
            for step in steps:
                if step in failed or self._left(step) > 0:
                    continue
                if time.monotonic() - started > MAX_TIME:
                    break
                others = any(
                    s.provider != step.provider and s not in failed and self._left(s) <= 0
                    for s in steps[steps.index(step) + 1 :]
                )
                timeout = float(REQUEST_TIME)
                if others and step.provider in HURRY:
                    one, together = HURRY[step.provider]
                    timeout = min(one, together - spent.get(step.provider, 0.0))
                    if timeout < 5:
                        continue
                asked = time.monotonic()
                try:
                    raw = await self._ask_twice(step, content, timeout)
                except Unreadable as exc:  # у следующей модели предел может быть больше
                    unreadable = unreadable or exc
                    raw = None
                spent[step.provider] = spent.get(step.provider, 0.0) + time.monotonic() - asked
                if raw is not None:
                    self._pauses.pop(step, None)
                    log.info("Прочитано: %s", step.model)
                    return raw
                if self._left(step) <= 0:
                    failed.add(step)
            waiting = [step for step in steps if step not in failed]
            wait = min(map(self._left, waiting), default=MAX_WAIT + 1.0)
            late = time.monotonic() - started + wait > MAX_TIME
            if late or waited + wait > MAX_WAIT:
                break
            waited += wait
            await asyncio.sleep(wait)
            for step in waiting:
                if self._left(step) <= wait:
                    self._pauses.pop(step, None)
        limits = [p for step in waiting if (p := self._pauses.get(step)) and p.limit]
        if limits:
            raise LimitReached(daily=all(p.daily for p in limits), photo=photo)
        raise unreadable or ServiceDown(DOWN)

    def _left(self, step: Step) -> float:
        pause = self._pauses.get(step)
        return pause.until - time.monotonic() if pause else 0.0

    def _pause(self, step: Step, seconds: float, limit: bool = False, daily: bool = False) -> None:
        self._pauses[step] = _Pause(time.monotonic() + seconds, limit, daily)

    async def _ask_twice(
        self, step: Step, content: str | list[dict[str, Any]], timeout: float
    ) -> RawDoc | None:
        """None = не получилось: модель на паузе или дважды ответила не по схеме."""
        for attempt in (1, 2):
            raw = await self._ask(step, _body(step, content, attempt), timeout)
            if raw is not None or self._left(step) > 0:
                return raw
            log.warning("%s: ответ не принят, попытка %d", step.model, attempt)
        return None

    async def _post(
        self, step: Step, body: dict[str, Any], seconds: float
    ) -> tuple[int, dict[str, Any], float]:
        timeout = aiohttp.ClientTimeout(total=seconds)
        headers = {"Authorization": f"Bearer {step.api_key}"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.post(step.url or URLS[step.provider], json=body) as response:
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
            self._pause(step, BROKEN_PAUSE)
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
            elif status != 400:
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
            return RawDoc.model_validate_json(_json_text(text or ""))
        except ValidationError:
            return None


def make_steps(settings: Settings) -> tuple[list[Step], list[Step]]:
    """Очереди для текста и для фото: Gemini, Groq, Z.ai. Без ключа сервис пропускается."""
    text: list[Step] = []
    photo: list[Step] = []
    if key := settings.gemini_api_key.get_secret_value():
        both = [Step("gemini", model, key) for model in settings.gemini_models]
        text += both
        photo += both
    if key := settings.groq_api_key.get_secret_value():
        text.append(Step("groq", settings.groq_model, key))
        photo.append(Step("groq", settings.groq_vision_model, key))
    if key := settings.zai_api_key.get_secret_value():
        text += [Step("zai", model, key) for model in settings.zai_models]
        photo.append(Step("zai", settings.zai_vision_model, key))
    return text, photo
