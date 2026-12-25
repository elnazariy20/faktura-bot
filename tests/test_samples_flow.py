"""Стыковка модулей: эталоны образцов проходят проверку и выгрузку."""

import json

import pytest

from faktura.config import SAMPLES_DIR
from faktura.export import to_xlsx, to_xml
from faktura.models import Invoice
from faktura.texts import card
from faktura.validate import validate

ITEMS = [i for i in json.loads((SAMPLES_DIR / "manifest.json").read_text("utf-8")) if i["expected"]]


@pytest.mark.parametrize("item", ITEMS, ids=lambda i: i["id"])
def test_sample(item):
    inv = Invoice.model_validate_json((SAMPLES_DIR / item["expected"]).read_text("utf-8"))
    issues = validate(inv)
    expected = ["TOTAL_MISMATCH"] if "bad_total" in item["tags"] else []
    assert [i.code for i in issues] == expected, issues
    assert to_xlsx([inv]) and to_xml(inv)
    assert len(card(inv, issues, None, demo=True)) < 4096
