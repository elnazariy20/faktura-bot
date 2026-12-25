import xml.etree.ElementTree as ET
from datetime import datetime
from decimal import Decimal
from io import BytesIO

from openpyxl import load_workbook

from faktura.export import to_xlsx, to_xml
from faktura.models import Invoice


def make(name="=1+1"):
    return Invoice(
        number="007",
        date="23.12.2026",
        seller={"name": "@Ромашка\x01", "inn": "0012345678"},
        buyer={"name": '<&"Покупатель\x00>'},
        currency="RUB",
        lines=[{"name": name, "unit": "шт", "qty": "2", "price": "617.25", "total": "1234.50"}],
        total_gross=Decimal("1234.50"),
    )


def rows(ws):
    header = [c.value for c in ws[1]]
    return dict(zip(header, ws[2], strict=True))


def test_xlsx():
    wb = load_workbook(BytesIO(to_xlsx([make()])))
    assert wb.sheetnames == ["Документы", "Строки"]
    for ws in wb:
        assert ws.freeze_panes == "A2" and ws.auto_filter.ref and ws["A1"].font.bold
        assert ws.column_dimensions["A"].width > 8
    doc, item = rows(wb["Документы"]), rows(wb["Строки"])
    assert doc["Всего"].value == 1234.5 and doc["Всего"].data_type == "n"
    assert doc["Всего"].number_format == "#,##0.00"
    assert doc["Дата"].value == datetime(2026, 12, 23) and doc["Дата"].is_date
    assert doc["ИНН продавца"].value == "0012345678" and doc["ИНН продавца"].data_type == "s"
    assert doc["Номер"].value == "007"
    assert doc["Продавец"].value == "@Ромашка" and doc["Продавец"].quotePrefix
    assert item["Наименование"].value == "=1+1" and item["Наименование"].data_type == "s"
    assert item["Наименование"].quotePrefix
    assert item["Номер документа"].value == "007" and item["Продавец"].value == "@Ромашка"
    assert item["Дата"].value == datetime(2026, 12, 23)


def test_xlsx_error_like_text_and_empty_values():
    wb = load_workbook(BytesIO(to_xlsx([make("#N/A"), Invoice(lines=[{}])])))
    assert wb["Строки"]["E2"].value == "#N/A" and wb["Строки"]["E2"].data_type == "s"


def test_xlsx_empty_list():
    wb = load_workbook(BytesIO(to_xlsx([])))
    assert [ws.max_row for ws in wb] == [1, 1]


def test_xml():
    data = to_xml(make('<&"\x07\ud800\ufffe'))
    assert data.startswith(b"<?xml") and b"utf-8" in data.split(b"\n")[0].lower()
    root = ET.fromstring(data)
    assert root.tag == "Документы" and root.get("Версия") == "1"
    doc = root.find("Документ")
    assert doc.attrib == {"Номер": "007", "Дата": "2026-12-23", "Валюта": "RUB"}
    assert doc.find("Продавец").attrib == {"ИНН": "0012345678", "Наименование": "@Ромашка"}
    assert doc.find("Покупатель").attrib == {"Наименование": '<&"Покупатель>'}
    item = doc.find("Товары/Товар")
    assert item.attrib == {
        "НомерСтроки": "1", "Наименование": '<&"', "Единица": "шт", "Количество": "2",
        "Цена": "617.25", "Всего": "1234.50",
    }  # fmt: skip
    assert doc.find("Итого").attrib == {"Всего": "1234.50"}


def test_xml_no_exponent_and_empty():
    root = ET.fromstring(to_xml(Invoice(total_gross=Decimal("1E+3"))))
    assert root.find("Документ/Итого").get("Всего") == "1000"
    assert root.find("Документ").attrib == {}
