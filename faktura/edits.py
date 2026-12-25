"""Ручное исправление полей. Чистые функции без Telegram."""

from __future__ import annotations

from typing import Any

from faktura.models import Invoice, parse_date, parse_decimal

HEADER_FIELDS = {
    "number": "Номер",
    "date": "Дата",
    "seller.name": "Продавец",
    "seller.inn": "ИНН продавца",
    "buyer.name": "Покупатель",
    "buyer.inn": "ИНН покупателя",
    "currency": "Валюта",
    "total_net": "Итого без НДС",
    "total_vat": "Итого НДС",
    "total_gross": "Итого с НДС",
}
LINE_FIELDS = {
    "name": "Наименование",
    "unit": "Единица",
    "qty": "Количество",
    "price": "Цена",
    "vat_rate": "Ставка НДС, %",
    "vat": "Сумма НДС",
    "total": "Сумма строки",
}
_NUMBERS = {"qty", "price", "vat_rate", "vat", "total", "total_net", "total_vat", "total_gross"}
_MAX_TEXT = 500


def field_label(path: str) -> str:
    """Подпись поля. KeyError/ValueError, если такого поля нет."""
    if path.startswith("lines."):
        _, index, name = path.split(".")
        return f"Строка {int(index) + 1}: {LINE_FIELDS[name].lower()}"
    return HEADER_FIELDS[path]


def _convert(name: str, text: str) -> Any:
    if text == "-":
        return None
    if name == "date":
        day = parse_date(text)
        if day is None:
            raise ValueError("Не понял дату. Пример: 23.12.2026")
        return day
    if name in _NUMBERS:
        number = parse_decimal(text)
        if number is None:
            raise ValueError("Не понял число. Пример: 1 234,50")
        return number
    if len(text) > _MAX_TEXT:
        raise ValueError(f"Слишком длинный текст, максимум {_MAX_TEXT} символов.")
    return text


def apply_edit(inv: Invoice, path: str, text: str) -> Invoice:
    """Возвращает новую копию с исправленным полем. «-» очищает поле."""
    field_label(path)
    *parents, name = path.split(".")
    value = _convert(name, text.strip())
    data = inv.model_dump()
    target: Any = data
    for key in parents:
        target = target[int(key)] if isinstance(target, list) else target[key]
    target[name] = value
    return Invoice.model_validate(data | {"from_image": inv.from_image})
