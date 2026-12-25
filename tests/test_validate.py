from decimal import Decimal

import pytest

from faktura.models import Invoice
from faktura.validate import inn_ok, validate


def line(**kw):
    base = dict(name="Бумага", qty="5", price="100", vat_rate="20", vat="100", total="600")
    return base | kw


def make(lines=None, **kw):
    data = dict(
        number="15",
        date="23.12.2026",
        seller={"name": "ООО Ромашка", "inn": "7707083893"},
        buyer={"name": "ИП Иванов", "inn": "500100732259"},
        lines=[line()] if lines is None else lines,
        total_net="500",
        total_vat="100",
        total_gross="600",
    )
    return Invoice(**(data | kw))


def codes(inv):
    return [i.code for i in validate(inv)]


def test_clean():
    assert validate(make()) == []


def test_price_with_vat():
    assert validate(make([line(price="120")])) == []


def test_without_vat():
    inv = make([line(vat_rate=None, vat=None, total="500")], total_vat=None, total_gross="500")
    assert validate(inv) == []


@pytest.mark.parametrize("kw", [{"total_gross": "700"}, {"total_vat": "90"}, {"total_net": "400"}])
def test_broken_totals_reported_once(kw):
    assert codes(make(**kw)) == ["TOTAL_MISMATCH"]


def test_line_mismatch_message():
    lines = [line(), line(), line(price="120", vat_rate=None, vat=None, total="660")]
    inv = make(lines, total_net=None, total_vat="200", total_gross="1860")
    (issue,) = validate(inv)
    assert (issue.code, issue.line_no) == ("LINE_MISMATCH", 3)
    assert issue.message == "Строка 3: 5 × 120,00 = 600,00, а в документе 660,00"


def test_vat_mismatch():
    inv = make([line(vat="90", total="590")], total_vat="90", total_gross="590")
    assert codes(inv) == ["VAT_MISMATCH"]


def test_line_missing_name_and_total():
    issues = validate(make([line(), line(name=None, total=None, vat=None)]))
    assert [(i.code, i.line_no) for i in issues] == [("MISSING", 2)]


def test_tolerance():
    """5 шт: 0,01 + 5 × 0,005 = 0,035 на округление цены без НДС."""
    assert "LINE_MISMATCH" not in codes(make([line(total="600.03")]))
    assert "LINE_MISMATCH" in codes(make([line(total="600.04")]))


def test_total_vat_rounding_tolerance_grows_with_lines():
    lines = [line()] * 3
    kw = dict(total_net=None, total_gross="1800")
    assert validate(make(lines, total_vat="300.03", **kw)) == []
    assert codes(make(lines, total_vat="300.04", **kw)) == ["TOTAL_MISMATCH"]


def test_all_none():
    issues = validate(Invoice())
    assert [i.code for i in issues] == ["MISSING"] * 5 + ["NO_LINES"]
    assert [i.code for i in validate(Invoice(lines=[{}]))] == ["MISSING"] * 6


def test_big_and_fractional():
    inv = make(
        [line(qty="1234567.891", price="98765.4321", vat_rate=None, vat=None,
              total="121932631211.40")],
        total_net=None, total_vat=None, total_gross="121932631211.40",
    )  # fmt: skip
    assert validate(inv) == []


@pytest.mark.parametrize("value", ["9" * 60, Decimal("1E+999999")])
def test_absurd_numbers_do_not_raise(value):
    inv = make([line(qty=value, price=value, total=value, vat=value)], total_gross=value)
    assert validate(inv)


def test_number_format():
    (issue,) = validate(make(total_gross="1234.5", total_net=None))
    assert "1 234,50" in issue.message and "600,00" in issue.message


@pytest.mark.parametrize("inn", ["7707083893", "500100732259", "123456789", "12345678901234"])
def test_inn_ok(inn):
    assert inn_ok(inn)


@pytest.mark.parametrize(
    "inn",
    ["7707083894", "500100732258", "0000000000", "111111111", "12345", "77070838AB", "", "²" * 9],
)
def test_inn_bad(inn):
    assert not inn_ok(inn)


def test_bad_inn_both_parties():
    issues = validate(make(seller={"name": "А", "inn": "1"}, buyer={"inn": "2"}))
    assert [i.code for i in issues] == ["BAD_INN", "BAD_INN"]
    assert "продавца" in issues[0].message and "покупателя" in issues[1].message


def test_foreign_invoice_with_tax_only_in_totals():
    data = {
        "number": "INV-7",
        "date": "2026-12-23",
        "seller": {"name": "Sample LLC", "inn": "000123456"},
        "lines": [{"name": "Design", "qty": "2", "price": "50", "total": "100"}],
        "total_net": "100",
        "total_vat": "20",
        "total_gross": "120",
    }
    assert validate(Invoice.model_validate(data)) == []
    wrong = Invoice.model_validate({**data, "total_gross": "130"})
    assert [issue.code for issue in validate(wrong)] == ["TOTAL_MISMATCH"]
