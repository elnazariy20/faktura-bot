from datetime import date
from decimal import Decimal

import pytest

from faktura.edits import apply_edit, field_label
from faktura.models import Invoice, Party
from faktura.texts import card, money

INV = Invoice.model_validate({"number": "1", "lines": [{"name": "Стол", "qty": "2"}]})


def test_edit_returns_new_copy():
    changed = apply_edit(INV, "lines.0.qty", "3,5")
    assert changed.lines[0].qty == Decimal("3.5")
    assert INV.lines[0].qty == Decimal("2")
    assert apply_edit(INV, "date", "23.12.2026").date == date(2026, 12, 23)
    assert apply_edit(INV, "seller.inn", " 0012 ").seller.inn == "0012"
    assert apply_edit(INV, "number", "-").number is None


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("date", "завтра"),
        ("total_gross", "много"),
        ("total_gross", "9" * 40),
        ("number", "я" * 501),
    ],
)
def test_bad_value_has_human_message(path, text):
    with pytest.raises(ValueError, match="Не понял|Слишком"):
        apply_edit(INV, path, text)


@pytest.mark.parametrize("path", ["", "secret", "lines.0.hack", "lines.x.qty"])
def test_unknown_field(path):
    with pytest.raises((KeyError, ValueError)):
        field_label(path)


def test_card_fits_telegram_and_escapes_html():
    line = {"name": "<b>" + "&" * 200, "unit": "шт", "qty": "1", "price": "1", "total": "1"}
    inv = Invoice.model_validate(
        {"number": "<i>", "seller": {"name": "&" * 300}, "lines": [line] * 100}
    )
    text = card(inv, [], 5, demo=True)
    assert "<i>" not in text and "&lt;i&gt;" in text and "ещё строк: 88" in text
    assert "ДЕМО" in text and "запись 5" in text


def test_money():
    assert money(Decimal("1234567.5")) == "1\u00a0234\u00a0567,50"
    assert money(Decimal("1.2345")) == "1,2345"
    assert money(None) == "не указано"


@pytest.mark.parametrize(
    ("full", "shown"),
    [
        (
            "Общество с ограниченной ответственностью «Торговый дом ГрандСити», "
            "ООО «Торговый дом ГрандСити»",
            "ООО «Торговый дом ГрандСити»",
        ),
        ("Публичное акционерное общество «Банк»", "ПАО «Банк»"),
        ("Непубличное акционерное общество «Банк»", "НАО «Банк»"),
        ("Акционерное общество «Завод»", "АО «Завод»"),
        ("ООО «А», ООО «Б»", "ООО «А», ООО «Б»"),
        ("NAMUNA SAVDO MCHJ", "NAMUNA SAVDO MCHJ"),
        (None, "не указано"),
    ],
)
def test_card_shows_short_legal_form(full, shown):
    text = card(Invoice(seller=Party(name=full)), [], None, demo=False)
    assert f"Продавец: {shown}, ИНН" in text
