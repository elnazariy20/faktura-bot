"""Хранилище в SQLite: документы пользователей и счётчик запросов за день (UTC)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Collection
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from faktura.models import Invoice

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    dup_key TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS invoices_user_key ON invoices (user_id, dup_key);
CREATE TABLE IF NOT EXISTS usage (
    user_id INTEGER NOT NULL,
    day TEXT NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (user_id, day)
);
"""


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _dup_key(inv: Invoice) -> str | None:
    """ИНН продавца + номер + дата. Регистр сворачиваем в Python: SQLite не знает кириллицу."""
    if inv.seller.inn is None or inv.number is None or inv.date is None:
        return None
    parts = ["".join(p.split()).casefold() for p in (inv.seller.inn, inv.number)]
    return json.dumps([*parts, inv.date.isoformat()])


def _encode(value: Any) -> str:
    # Без экспоненты: «1E+3» parse_decimal обратно не прочитает.
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(type(value).__name__)


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def save(self, user_id: int, inv: Invoice) -> int:
        data = json.dumps(inv.model_dump(), default=_encode, ensure_ascii=False)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "INSERT INTO invoices (user_id, dup_key, data) VALUES (?, ?, ?)",
                (user_id, _dup_key(inv), data),
            )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def find_duplicate(self, user_id: int, inv: Invoice) -> int | None:
        key = _dup_key(inv)
        if key is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM invoices WHERE user_id = ? AND dup_key = ? ORDER BY id LIMIT 1",
                (user_id, key),
            ).fetchone()
        return None if row is None else row[0]

    def list_invoices(self, user_id: int) -> list[Invoice]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM invoices WHERE user_id = ? ORDER BY id", (user_id,)
            ).fetchall()
        return [Invoice.model_validate(json.loads(data)) for (data,) in rows]

    def count_today(self, user_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT count FROM usage WHERE user_id = ? AND day = ?",
                (user_id, _today().isoformat()),
            ).fetchone()
        return 0 if row is None else row[0]

    def count_today_all(self, exclude: Collection[int] = ()) -> int:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, count FROM usage WHERE day = ?", (_today().isoformat(),)
            ).fetchall()
        return sum(count for user_id, count in rows if user_id not in exclude)

    def add_usage(self, user_id: int) -> date:
        """Возвращает день, на который записана попытка: он нужен для возврата."""
        day = _today()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO usage (user_id, day, count) VALUES (?, ?, 1) "
                "ON CONFLICT (user_id, day) DO UPDATE SET count = count + 1",
                (user_id, day.isoformat()),
            )
        return day

    def refund_usage(self, user_id: int, day: date) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE usage SET count = count - 1 WHERE user_id = ? AND day = ? AND count > 0",
                (user_id, day.isoformat()),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
