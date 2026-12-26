from datetime import date
from decimal import Decimal

import pytest

from faktura.config import Settings
from faktura.models import Invoice, parse_date, parse_decimal


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1 234,50", "1234.50"),
        ("1\u00a0234\u202f567,89", "1234567.89"),
        ("1,234.50", "1234.50"),
        ("1.234.567,00", "1234567.00"),
        ("1,234,567", "1234567"),
        ("1,234", "1.234"),
        ("-15,5", "-15.5"),
        ("20%", "20"),
        ("100 руб.", "100"),
        (7, "7"),
    ],
)
def test_parse_decimal(text, expected):
    assert parse_decimal(text) == Decimal(expected)


@pytest.mark.parametrize("text", [None, "", "без НДС", "—", "12abc", True, Decimal("NaN")])
def test_parse_decimal_unknown_is_none(text):
    assert parse_decimal(text) is None


@pytest.mark.parametrize(
    "text", ["23.12.2026", "2026-12-23", "23 декабря 2026 г.", "«23» декабря 2026", "23/12/2026"]
)
def test_parse_date(text):
    assert parse_date(text) == date(2026, 12, 23)


@pytest.mark.parametrize("text", [None, "", "31.02.2026", "вчера", "5 абв 2026"])
def test_parse_date_unknown_is_none(text):
    assert parse_date(text) is None


def test_invoice_missing_fields_and_roundtrip():
    inv = Invoice.model_validate({"number": " 15 ", "lines": [{"name": "Стол", "qty": "2"}]})
    assert (inv.number, inv.total_gross, inv.seller.inn) == ("15", None, None)
    assert Invoice.model_validate_json(inv.model_dump_json()) == inv


def test_settings(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("FB_ALLOWED_USERS", "1, 22")
    s = Settings(_env_file=None)
    assert s.demo and s.allowed_users == {1, 22} and s.model == "claude-opus-5-6"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-value")
    assert not Settings(_env_file=None).demo


@pytest.mark.parametrize(("code", "name"), [("643", "RUB"), ("860", "UZS"), ("417", "KGS")])
def test_numeric_currency_code(code, name):
    assert Invoice(currency=code).currency == name
