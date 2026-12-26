"""Общие типы проекта. Деньги хранятся только в Decimal, None = в документе не указано."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

_MONTHS = {
    "янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6,
    "июл": 7, "авг": 8, "сен": 9, "окт": 10, "ноя": 11, "дек": 12,
    "yan": 1, "fev": 2, "mar": 3, "apr": 4, "may": 5, "avg": 8,
    "iyun": 6, "iyul": 7, "sen": 9, "okt": 10, "noy": 11, "dek": 12,
}  # fmt: skip


MAX_NUMBER = Decimal("1e12")  # произведение двух таких чисел помещается в 28 знаков Decimal
_CURRENCY = r"(руб\.?|сум\.?|сом\.?|р\.|rub|uzs|kgs|usd|eur|[₽$€£])"


def _normalize_marks(text: str) -> str | None:
    """Убирает разделители тысяч и ставит точку. None, если группы цифр неправильные."""
    marks = re.findall(r"[.,]", text)
    if not marks:
        return text
    whole, fraction = text, ""
    if len(set(marks)) == 2 or len(marks) == 1:  # последний знак — десятичный
        cut = max(text.rfind(","), text.rfind("."))
        whole, fraction = text[:cut], text[cut + 1 :]
    if re.search(r"[.,]", whole) and not re.fullmatch(r"[1-9]\d{0,2}([.,])\d{3}(\1\d{3})*", whole):
        return None
    return re.sub(r"[.,]", "", whole) + (f".{fraction}" if fraction else "")


def parse_decimal(value: Any) -> Decimal | None:
    """«1 234,50» -> Decimal("1234.50"). Непонятный текст -> None, а не догадка.

    Одиночная запятая считается десятичной (русская запись): «1,234» -> 1.234.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        number = value
    else:
        text = re.sub(r"[\s\u00a0\u202f']", "", str(value)).replace("−", "-").rstrip("%")
        for pattern in (f"^{_CURRENCY}", f"{_CURRENCY}$"):
            text = re.sub(pattern, "", text, flags=re.IGNORECASE)
        text = text.rstrip(".,")
        match = re.fullmatch(r"(-?)(\d[\d.,]*)", text)
        digits = _normalize_marks(match[2]) if match else None
        if match is None or digits is None:
            return None
        try:
            number = Decimal(match[1] + digits)
        except InvalidOperation:
            return None
    return number if number.is_finite() and abs(number) < MAX_NUMBER else None


def parse_date(value: Any) -> date | None:
    """Понимает 23.12.2026, 23.12.26, 2026-12-23 и «23 декабря 2026 г.»."""
    if isinstance(value, date):
        return value
    text = str(value or "").strip().lower()
    try:
        if m := re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})$", text):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.match(r"(\d{1,2})[./](\d{1,2})[./](\d{4}|\d{2})(?!\d)", text):
            year = int(m[3])
            return date(year if year > 99 else 2000 + year, int(m[2]), int(m[1]))
        if m := re.match(r"[«\"]?(\d{1,2})[»\"]?[\s-]+([а-яa-z]{3,}),?\s+(\d{4})(?!\d)", text):
            month = _MONTHS.get(m[2][:4]) or _MONTHS.get(m[2][:3])
            return date(int(m[3]), month, int(m[1])) if month else None
    except ValueError:
        return None
    return None


def _clean_text(value: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""
    return text or None


def _clean_inn(value: Any) -> str | None:
    """«0012045782 / 001201001» (ИНН/КПП) -> «0012045782», пробелы внутри убираются."""
    text = _clean_text(value)
    return re.sub(r"\s", "", text.split("/")[0]) or None if text else None


_CURRENCY_NAMES = (
    ("RUB", r"₽|р|руб.*|российск.*|rur|643"),
    ("UZS", r"сум.*|узбекск.*|so['‘ʻ`]?m|860"),
    ("KGS", r"сом.*|к[иы]ргызск.*|киргизск.*|417"),
    ("USD", r"\$|долл.*|840"),
    ("EUR", r"€|евро|978"),
)


def _clean_currency(value: Any) -> str | None:
    """«руб.» и код 643 -> RUB. Незнакомое название остаётся как есть."""
    text = _clean_text(value)
    if text is None:
        return None
    word = text.lower().rstrip(".")
    for code, pattern in _CURRENCY_NAMES:
        if re.fullmatch(pattern, word):
            return code
    return text.upper()


Money = Annotated[Decimal | None, BeforeValidator(parse_decimal)]
Day = Annotated[date | None, BeforeValidator(parse_date)]
Text = Annotated[str | None, BeforeValidator(_clean_text)]
Currency = Annotated[str | None, BeforeValidator(_clean_currency)]
Inn = Annotated[str | None, BeforeValidator(_clean_inn)]


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Party(_Base):
    name: Text = None
    inn: Inn = None


class Line(_Base):
    name: Text = None
    unit: Text = None
    qty: Money = None
    price: Money = None
    vat_rate: Money = None  # проценты: 20, 12, 0; None = «без НДС» или не указано
    vat: Money = None
    total: Money = None  # сумма строки как в документе; с НДС или без, решает validate.net_rows


class Invoice(_Base):
    number: Text = None
    date: Day = None
    seller: Party = Field(default_factory=Party)
    buyer: Party = Field(default_factory=Party)
    currency: Currency = None  # RUB, UZS, KGS, USD ...
    lines: list[Line] = Field(default_factory=list)
    total_net: Money = None
    total_vat: Money = None
    total_gross: Money = None
    # Прочитано с картинки, а не из текста PDF. Нужно только карточке, в базу не пишется.
    from_image: bool = Field(default=False, exclude=True)


IssueCode = Literal[
    "MISSING", "BAD_INN", "LINE_MISMATCH", "VAT_MISMATCH", "TOTAL_MISMATCH", "NO_LINES"
]


class Issue(_Base):
    code: IssueCode
    line_no: int | None = None  # номер строки с 1; None = документ целиком
    message: str  # готовый русский текст для пользователя


class NotInvoice(Exception):
    """Документ прочитан, но это не счёт-фактура."""


class Unreadable(Exception):
    """Файл повреждён, под паролем, слишком большой или нечитаемый. str(e) — русский текст."""


class ServiceDown(Exception):
    """Сервис распознавания недоступен. Можно повторить позже."""


class LimitReached(ServiceDown):
    """Исчерпан лимит самого сервиса (429): документ не прочитан, пользователь не виноват."""

    def __init__(self, *, daily: bool, photo: bool) -> None:
        super().__init__(f"daily={daily}, photo={photo}")
        self.daily = daily
        self.photo = photo
