"""Выгрузка документов в Excel (XLSX) и XML.

XML — собственный простой формат (UTF-8); для загрузки в 1С нужно отдельное правило загрузки:

    <Документы Версия="1">
      <Документ Номер="15" Дата="2026-12-23" Валюта="RUB">
        <Продавец ИНН="..." Наименование="..."/>
        <Покупатель ИНН="..." Наименование="..."/>
        <Товары>
          <Товар НомерСтроки="1" Наименование="..." Единица="шт" Количество="2"
                 Цена="100.00" СтавкаНДС="20" СуммаНДС="40.00" Всего="240.00"/>
        </Товары>
        <Итого БезНДС="200.00" НДС="40.00" Всего="240.00"/>
      </Документ>
    </Документы>

Атрибуты без значения не пишутся. СтавкаНДС — проценты; нет атрибута — ставка не указана.
Числа с точкой, без экспоненты. Всего — сумма с НДС: если в строке она
напечатана без НДС, НДС прибавляется. Недопустимые в XML 1.0 символы удаляются.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from faktura.models import Invoice
from faktura.validate import row_totals

_FORBIDDEN = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")

# (заголовок, ширина)
_DOC_COLUMNS = (
    ("Номер", 16), ("Дата", 12), ("Продавец", 36), ("ИНН продавца", 18), ("Покупатель", 36),
    ("ИНН покупателя", 18), ("Валюта", 9), ("Без НДС", 16), ("НДС", 14), ("Всего", 16),
)  # fmt: skip
_LINE_COLUMNS = (
    ("Номер документа", 18), ("Дата", 12), ("Продавец", 36), ("№ строки", 10),
    ("Наименование", 45), ("Единица", 10), ("Количество", 14), ("Цена", 14),
    ("Ставка НДС, %", 16), ("Сумма НДС", 14), ("Всего", 16),
)  # fmt: skip

_Value = str | int | Decimal | date | None


def _clean(text: str) -> str:
    return _FORBIDDEN.sub("", text)


def _header(ws: Worksheet, columns: Sequence[tuple[str, int]]) -> None:
    for index, (title, width) in enumerate(columns, 1):
        ws.cell(1, index, title).font = Font(bold=True)
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.freeze_panes = "A2"


def _row(ws: Worksheet, row: int, values: Sequence[_Value]) -> None:
    for column, value in enumerate(values, 1):
        if value is None:
            continue
        cell = ws.cell(row, column)
        if isinstance(value, str):
            text = _clean(value)
            cell.value = text
            cell.data_type = "s"  # никогда не формула и не код ошибки
            if text.startswith(("=", "+", "-", "@")):
                cell.quotePrefix = True
        elif isinstance(value, date):
            cell.value = value
            cell.number_format = "DD.MM.YYYY"
        else:
            cell.value = value
            if isinstance(value, Decimal):
                # 0,125 кг не должно выглядеть как 0,13
                exact = value == value.quantize(Decimal("0.01"))
                cell.number_format = "#,##0.00" if exact else "#,##0.00####"


def to_xlsx(invoices: list[Invoice]) -> bytes:
    wb = Workbook()
    docs = wb.active
    docs.title = "Документы"
    items = wb.create_sheet("Строки")
    _header(docs, _DOC_COLUMNS)
    _header(items, _LINE_COLUMNS)
    item_row = 1
    for doc_row, inv in enumerate(invoices, 2):
        _row(docs, doc_row, (
            inv.number, inv.date, inv.seller.name, inv.seller.inn, inv.buyer.name,
            inv.buyer.inn, inv.currency, inv.total_net, inv.total_vat, inv.total_gross,
        ))  # fmt: skip
        for no, (line, total) in enumerate(zip(inv.lines, row_totals(inv), strict=True), 1):
            item_row += 1
            _row(items, item_row, (
                inv.number, inv.date, inv.seller.name, no, line.name, line.unit, line.qty,
                line.price, line.vat_rate, line.vat, total,
            ))  # fmt: skip
    for ws in (docs, items):
        ws.auto_filter.ref = ws.dimensions
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _element(parent: ET.Element, tag: str, **attributes: _Value) -> ET.Element:
    element = ET.SubElement(parent, tag)
    for name, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, Decimal):
            text = format(value, "f")
        elif isinstance(value, date):
            text = value.isoformat()
        else:
            text = _clean(str(value))
        element.set(name, text)
    return element


def to_xml(inv: Invoice) -> bytes:
    root = ET.Element("Документы", {"Версия": "1"})
    doc = _element(root, "Документ", Номер=inv.number, Дата=inv.date, Валюта=inv.currency)
    _element(doc, "Продавец", ИНН=inv.seller.inn, Наименование=inv.seller.name)
    _element(doc, "Покупатель", ИНН=inv.buyer.inn, Наименование=inv.buyer.name)
    goods = _element(doc, "Товары")
    for no, (line, total) in enumerate(zip(inv.lines, row_totals(inv), strict=True), 1):
        _element(
            goods,
            "Товар",
            НомерСтроки=no,
            Наименование=line.name,
            Единица=line.unit,
            Количество=line.qty,
            Цена=line.price,
            СтавкаНДС=line.vat_rate,
            СуммаНДС=line.vat,
            Всего=total,
        )
    _element(doc, "Итого", БезНДС=inv.total_net, НДС=inv.total_vat, Всего=inv.total_gross)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
