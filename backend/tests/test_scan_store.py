import importlib
import asyncio

import pandas as pd
import pytest

import scan_store


def _hybrid():
    return importlib.import_module("ml_engine.hybrid_portfolio_system_v3")


def test_volume_missing_detects_absent_and_zero_columns():
    h = _hybrid()
    assert h._volume_missing(pd.DataFrame({"close": [1.0, 2.0]})) is True
    assert h._volume_missing(pd.DataFrame({"volume": [0, 0, None]})) is True
    assert h._volume_missing(pd.DataFrame({"volume": [0, 5, 0]})) is False


def test_effective_weights_flag_off_keeps_base_weights(monkeypatch):
    h = _hybrid()
    monkeypatch.setattr(h, "SPOT_NO_VOLUME_REWEIGHT", False)
    w = h.effective_weights(True)
    assert w == {"A_trend": h.WEIGHT_A, "B_sr": h.WEIGHT_B, "C_mtf": h.WEIGHT_C, "D_vol": h.WEIGHT_D}


def test_effective_weights_flag_on_redistributes_d_pro_rata(monkeypatch):
    h = _hybrid()
    monkeypatch.setattr(h, "SPOT_NO_VOLUME_REWEIGHT", True)
    w = h.effective_weights(True)
    assert w["D_vol"] == 0.0
    assert sum(w.values()) == pytest.approx(1.0)
    # pro rata: each price engine keeps its share of the 0.85 price total
    assert w["A_trend"] / w["B_sr"] == pytest.approx(h.WEIGHT_A / h.WEIGHT_B)
    assert w["C_mtf"] / w["A_trend"] == pytest.approx(h.WEIGHT_C / h.WEIGHT_A)


def test_effective_weights_flag_on_but_volume_present_is_unchanged(monkeypatch):
    h = _hybrid()
    monkeypatch.setattr(h, "SPOT_NO_VOLUME_REWEIGHT", True)
    assert h.effective_weights(False)["D_vol"] == h.WEIGHT_D


def test_summarize_shows_votes_scores_and_block_on_neutral():
    ctx = {
        "component_votes": {"A_trend": "NEUTRAL", "B_sr": "BUY", "C_mtf": "NEUTRAL", "D_vol": "NEUTRAL"},
        "consensus": {"buy_score": 0.25, "sell_score": 0.0, "threshold": 0.30},
        "block_reason": None,
    }
    s = scan_store.summarize(ctx)
    assert "A=NEUTRAL" in s and "B=BUY" in s and "D=NEUTRAL" in s
    assert "BUY 0.25 / SELL 0.00 vs 0.30" in s
    assert "blocked" not in s


def test_summarize_handles_empty_context():
    assert "A=NA" in scan_store.summarize({})


def test_save_is_noop_without_db(monkeypatch):
    monkeypatch.setattr(scan_store, "_db", None)
    assert asyncio.run(scan_store.save({"pair": "XAUUSD"})) is False


def test_save_writes_and_swallows_errors(monkeypatch):
    written = []

    class Col:
        async def insert_one(self, doc):
            written.append(doc)

    class Db(dict):
        def __getitem__(self, name):
            return Col()

    monkeypatch.setattr(scan_store, "_db", Db())
    assert asyncio.run(scan_store.save({"pair": "XAUUSD"})) is True
    assert written[0]["pair"] == "XAUUSD" and "created_at" in written[0]

    class BadCol:
        async def insert_one(self, doc):
            raise RuntimeError("mongo down")

    class BadDb(dict):
        def __getitem__(self, name):
            return BadCol()

    monkeypatch.setattr(scan_store, "_db", BadDb())
    assert asyncio.run(scan_store.save({"pair": "XAUUSD"})) is False
