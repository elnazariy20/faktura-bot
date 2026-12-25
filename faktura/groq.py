"""Чтение через Groq: PDF с текстом читает gpt-oss-120b, фото и сканы — модель со зрением."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from collections.abc import Callable
from typing import Any

import aiohttp
import pypdfium2 as pdfium
from pydantic import ValidationError

from faktura.extract import MIN_TEXT, PDF_LOCK, SYSTEM_PROMPT, RawDoc, prepare, to_invoice
from faktura.models import Invoice, LimitReached, ServiceDown, Unreadable
from faktura.orient import upright
from faktura.pdf_text import page_lines

log = logging.getLogger(__name__)

URL = "https://api.groq.com/openai/v1/chat/completions"
MAX_SCAN_PAGES = 3  # больше картинок в одном запросе Groq не принимает
MAX_WAIT = 75  # всего на документ: минутный лимит Groq можно переждать, суточный — нет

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


class GroqReader:
    def __init__(
        self,
        api_key: str,
        text_model: str,
        vision_model: str,
        on_usage: Callable[[int, int], None] | None = None,
        url: str = URL,
    ) -> None:
        self.api_key = api_key
        self.text_model = text_model
        self.vision_model = vision_model
        self.on_usage = on_usage
        self.url = url

    async def extract(self, data: bytes, mime: str) -> Invoice:
        content = await asyncio.to_thread(build_content, data, mime)
        body = self._body(content)
        for attempt in (1, 2):
            raw = await self._ask(body)
            if raw is not None:
                invoice = to_invoice(raw)
                invoice.from_image = isinstance(content, list)
                return invoice
            log.warning("Ответ модели не соответствует схеме, попытка %d", attempt)
        raise ServiceDown(DOWN)

    def _body(self, content: str | list[dict[str, Any]]) -> dict[str, Any]:
        schema = RawDoc.model_json_schema()
        body: dict[str, Any] = {"max_completion_tokens": 16000, "temperature": 0}
        if isinstance(content, str):
            system = SYSTEM_PROMPT + _TEXT_NOTE
            body |= {
                "model": self.text_model,
                "reasoning_effort": "low",
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "invoice", "strict": True, "schema": schema},
                },
            }
        else:
            system = SYSTEM_PROMPT + _JSON_NOTE + json.dumps(schema, ensure_ascii=False)
            body |= {
                "model": self.vision_model,
                "reasoning_effort": "none",
                "response_format": {"type": "json_object"},
            }
        body["messages"] = [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]
        return body

    async def _post(self, body: dict[str, Any]) -> tuple[int, dict[str, Any], float]:
        timeout = aiohttp.ClientTimeout(total=120)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.post(self.url, json=body) as response:
                try:
                    payload = await response.json(content_type=None)
                    wait = float(response.headers.get("retry-after", 2))
                except ValueError:
                    payload, wait = {}, 2.0
                return response.status, payload if isinstance(payload, dict) else {}, wait

    async def _ask(self, body: dict[str, Any]) -> RawDoc | None:
        """Один запрос. None = ответ не по схеме, стоит спросить ещё раз."""
        waited = 0.0
        while True:
            try:
                status, payload, wait = await self._post(body)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.error("Groq: %s", type(exc).__name__)
                raise ServiceDown(DOWN) from exc
            busy = status == 429 or status >= 500
            wait = max(wait, 1.0) + 0.5
            if not busy or waited + wait > MAX_WAIT:
                break
            waited += wait
            await asyncio.sleep(wait)
        if status != 200:
            error = payload.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            # Только статус и код: в тексте ошибки может быть содержимое документа.
            log.error("Groq: status=%s, code=%s", status, code)
            if code == "json_validate_failed":
                return None
            if status == 413:
                raise Unreadable("Документ слишком большой. Разделите его на части.")
            if status == 429:
                reason = str(error.get("message")) if isinstance(error, dict) else ""
                # Минутный лимит отпускает за минуту, поэтому долгое ожидание тоже суточный.
                daily = "per day" in reason or wait > MAX_WAIT
                raise LimitReached(
                    daily=daily, photo=isinstance(body["messages"][1]["content"], list)
                )
            raise ServiceDown(DOWN)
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
            return RawDoc.model_validate_json(text or "")
        except ValidationError:
            return None
