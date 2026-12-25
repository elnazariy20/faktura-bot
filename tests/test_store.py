from datetime import date, timedelta
from decimal import Decimal

import pytest

from faktura import store as store_module
from faktura.models import Invoice
from faktura.store import Store


def make(number="СФ-15", inn="7707083893", day="23.12.2026", **kw):
    return Invoice(number=number, date=day, seller={"inn": inn, "name": "Ромашка"}, **kw)


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def test_roundtrip_and_persistence(tmp_path):
    path = tmp_path / "sub" / "db.sqlite"
    inv = make(
        lines=[{"name": "x", "qty": "0.125", "total": Decimal("1E+3")}],
        total_gross=Decimal("1E-7"),
    )
    s = Store(path)
    assert isinstance(s.save(1, inv), int)
    s.close()
    s = Store(path)
    assert s.list_invoices(1) == [inv]
    s.close()


def test_duplicate_casefold_and_spaces(store):
    first = store.save(1, make("СФ-15 А"))
    assert store.find_duplicate(1, make("сф - 15а")) == first
    assert store.find_duplicate(1, make("СФ-16 А")) is None
    assert store.find_duplicate(1, make("СФ-15 А", day="24.12.2026")) is None
    assert store.find_duplicate(1, make("СФ-15 А", inn="500100732259")) is None


@pytest.mark.parametrize("kw", [{"number": None}, {"inn": None}, {"day": None}])
def test_duplicate_needs_all_three(store, kw):
    store.save(1, make(**kw))
    assert store.find_duplicate(1, make(**kw)) is None


def test_users_are_isolated(store):
    store.save(1, make())
    store.add_usage(1)
    assert store.list_invoices(2) == []
    assert store.find_duplicate(2, make()) is None
    assert store.count_today(2) == 0


def test_usage_per_utc_day(store, monkeypatch):
    monkeypatch.setattr(store_module, "_today", lambda: date(2026, 12, 23))
    store.add_usage(1)
    store.add_usage(1)
    assert store.count_today(1) == 2
    monkeypatch.setattr(store_module, "_today", lambda: date(2026, 12, 24))
    assert store.count_today(1) == 0


def test_refund_goes_to_the_day_it_was_spent(store, monkeypatch):
    day = store.add_usage(1)
    store.add_usage(1)
    monkeypatch.setattr("faktura.store._today", lambda: day + timedelta(days=1))
    store.add_usage(1)
    store.refund_usage(1, day)
    assert store.count_today(1) == 1
    monkeypatch.setattr("faktura.store._today", lambda: day)
    assert store.count_today(1) == 1
    for _ in range(3):
        store.refund_usage(1, day)
    assert store.count_today(1) == 0
