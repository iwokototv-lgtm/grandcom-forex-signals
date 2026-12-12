import asyncio
from datetime import datetime, timezone

import scan_store


class _Cursor:
    def __init__(self, docs):
        self._docs = docs
        self.limit_arg = None

    def sort(self, key, direction):
        self._docs = sorted(self._docs, key=lambda d: d[key], reverse=direction < 0)
        return self

    def limit(self, n):
        self.limit_arg = n
        self._docs = self._docs[:n]
        return self

    async def to_list(self, length=None):
        return list(self._docs)


class _Coll:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query, projection):
        return _Cursor([dict(d) for d in self.docs])


class _DB(dict):
    def __getitem__(self, name):
        return self._coll


def _db_with(docs):
    db = _DB()
    db._coll = _Coll(docs)
    return db


def test_recent_returns_newest_first_with_iso_dates():
    docs = [
        {"pair": "XAUUSD", "created_at": datetime(2026, 12, 12, 7, tzinfo=timezone.utc)},
        {"pair": "XAUEUR", "created_at": datetime(2026, 12, 12, 11, tzinfo=timezone.utc)},
    ]
    scan_store.set_db(_db_with(docs))
    try:
        out = asyncio.run(scan_store.recent(10))
    finally:
        scan_store.set_db(None)
    assert [d["pair"] for d in out] == ["XAUEUR", "XAUUSD"]
    assert out[0]["created_at"] == "2026-12-12T11:00:00+00:00"


def test_recent_without_db_returns_empty():
    scan_store.set_db(None)
    assert asyncio.run(scan_store.recent()) == []


def test_recent_clamps_limit():
    coll = _Coll([])
    db = _DB()
    db._coll = coll
    scan_store.set_db(db)
    try:
        assert asyncio.run(scan_store.recent(10_000)) == []
    finally:
        scan_store.set_db(None)
