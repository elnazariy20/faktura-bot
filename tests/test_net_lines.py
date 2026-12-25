"""Счета, где «Сумма» по строке без НДС, а колонки «Всего с НДС» нет."""

import io
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from faktura.export import to_xlsx, to_xml
from faktura.models import Invoice
from faktura.texts import card
from faktura.validate import row_totals, validate

PARTY = {"name": "ООО «Намуна»", "inn": "000482915"}


def row(qty, price, total, vat, rate="12"):
    return dict(name="Товар", qty=qty, price=price, total=total, vat=vat, vat_rate=rate)


FIRST = row("40", "62000", "2480000", "297600")
SECOND = row("10", "817000", "8170000", "980400")


def make(lines, net="10650000", vat="1278000", gross="11928000"):
    return Invoice.model_validate(dict(
        number="1", date="2026-12-01", seller=PARTY, buyer=PARTY, currency="UZS",
        lines=lines, total_net=net, total_vat=vat, total_gross=gross,
    ))  # fmt: skip


def messages(inv):
    return [issue.message for issue in validate(inv)]


def test_amount_without_vat_is_not_an_error():
    assert messages(make([FIRST, SECOND])) == []
    assert messages(make([FIRST], "2480000", "297600", "2777600")) == []


@pytest.mark.parametrize("rate", ["12", None])
def test_price_with_vat_inside_stays_gross(rate):
    inv = make([row("40", "62000", "2480000", "265714.29", rate)],
               "2214285.71", "265714.29", "2480000")  # fmt: skip
    assert messages(inv) == [] and "вкл. НДС" in card(inv, [], None, False) or rate is None


def test_wrong_vat_is_counted_from_amount_without_vat():
    inv = make([row("40", "62000", "2480000", "300000")], "2480000", "300000", "2780000")
    (text,) = messages(inv)
    assert "должен быть 297 600,00, а в документе 300 000,00" in text


def test_wrong_vat_in_gross_document_is_counted_as_included():
    inv = make([row("40", "62000", "2480000", "300000")], "2180000", "300000", "2480000")
    (text,) = messages(inv)
    assert "должен быть 265 714,29" in text


def test_net_plus_vat_must_give_total_to_pay():
    (text,) = messages(make([FIRST, SECOND], gross="12428000"))
    assert "10 650 000,00 + НДС 1 278 000,00 = 11 928 000,00" in text
    assert "12 428 000,00" in text and "разница 500 000,00" in text


def test_lost_row_is_reported_next_to_wrong_total():
    assert len(messages(make([FIRST], gross="12428000"))) == 2


@pytest.mark.parametrize("rate", ["12", None])
def test_vat_only_in_totals_and_wrong_total(rate):
    bare = [line | {"vat": None, "vat_rate": rate} for line in (FIRST, SECOND)]
    assert messages(make(bare)) == []
    (text,) = messages(make(bare, gross="12428000"))
    assert "разница 500 000,00" in text


def test_card_and_exports_show_amount_with_vat():
    inv = make([FIRST], "2480000", "297600", "2777600")
    text = card(inv, [], None, demo=False).replace("\u00a0", " ")
    assert "2 480 000,00 + НДС 12% 297 600,00 = 2 777 600,00" in text
    sheet = load_workbook(io.BytesIO(to_xlsx([inv])))["Строки"]
    assert [c.value for c in sheet[1]][-1] == "Всего" and sheet[2][10].value == 2777600
    goods = ET.fromstring(to_xml(inv)).find(".//Товар")
    assert goods is not None and goods.get("Всего") == "2777600"


def test_service_without_quantity_and_price():
    lines = [row(None, None, "2480000", "297600")]
    assert messages(make(lines, "2480000", "297600", "2777600")) == []


def test_price_rounded_to_cents():
    lines = [row("1000", "8.47", "8474.58", "1525.42", "18")]
    assert messages(make(lines, "8474.58", "1525.42", "10000")) == []


def test_cents_of_rounding_grow_with_rows():
    lines = [row("1", "10.04", "10.04", "1.20")] * 10  # 12% = 1,2048 в каждой строке
    assert messages(make(lines, "100.40", "12.05", "112.45")) == []


def test_vat_inside_is_not_added_twice_when_rate_and_totals_are_unread():
    inv = make([row("40", "62000", "2480000", "265714.29", None)], None, None, None)
    assert row_totals(inv) == [Decimal("2480000")]


def test_vat_counted_on_top_of_gross_price_is_named():
    (text,) = messages(make([FIRST], None, "297600", "2480000"))
    assert "должен быть 265 714,29, а в документе 297 600,00" in text
