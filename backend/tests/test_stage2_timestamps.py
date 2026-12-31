"""
Stage 2 synthetic timestamp tests. Not executed as part of the implementation step.

Covers: optional Candidate timestamps, aligned per-bar timestamp arrays in
simulate_portfolio, H1 and Sydney-corrected H4 scheduled closes (including 3h and
5h DST bars), strategy and random-baseline propagation, and the guarantee that
financial results do not change when valid arrays are supplied.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import backtest_validation as bv


UTC = timezone.utc


def _utc(*a):
    return datetime(*a, tzinfo=UTC)


def _spec():
    return bv.LotSpec(symbol="XAUUSD", quote_ccy="USD", contract_size=100.0,
                      min_lot=0.01, lot_step=0.01, max_lot=100.0)


def _h1_arrays(n, start=_utc(2024, 1, 2, 0)):
    opens = [start + timedelta(hours=i) for i in range(n)]
    closes = [o + timedelta(hours=1) for o in opens]
    return opens, closes


def _cand(cid, e, x, entry_open=None, exit_close=None, gross=2.0, stop=95.0):
    return bv.Candidate(
        cid=cid, entry_index=e, exit_index=x, side="BUY",
        entry_raw=100.0, stop=stop, gross_per_unit=gross,
        entry_cost=0.1, exit_cost=0.1,
        entry_open_utc=entry_open, exit_close_utc=exit_close,
    )


def _run(cands, closes, opens=None, scheduled=None):
    kw = {}
    if opens is not None or scheduled is not None:
        kw = dict(entry_open_utc=opens, scheduled_close_utc=scheduled)
    return bv.simulate_portfolio(
        cands, closes, start_balance=10_000.0, risk_pct=1.0,
        max_concurrent=None, max_exposure_pct=None, bar_start=0,
        bar_end=len(closes), lot_spec=_spec(), **kw,
    )


# ── Legacy and valid alignment ──────────────────────────────────────────────

def test_legacy_call_without_arrays_and_without_candidate_timestamps():
    closes = [100.0, 101.0, 102.0, 103.0, 104.0]
    res = _run([_cand(1, 1, 3)], closes)
    assert isinstance(res.accepted, list)


def test_valid_h1_alignment_accepted():
    opens, closes_ts = _h1_arrays(6)
    closes = [100.0 + i for i in range(6)]
    cand = _cand(1, 1, 3, entry_open=opens[1], exit_close=closes_ts[3])
    res = _run([cand], closes, opens, closes_ts)
    assert len(res.accepted) == 1


def test_valid_h4_alignment_accepted():
    # Standard H4 opens at 03:00 Sydney local, which is 17:00 UTC in winter (AEST).
    opens = [_utc(2024, 6, 3, 17) + timedelta(hours=4 * i) for i in range(4)]
    closes_ts = [bv.h4_scheduled_end(o)["scheduled_end"] for o in opens]
    closes = [100.0 + i for i in range(4)]
    cand = _cand(1, 0, 1, entry_open=opens[0], exit_close=closes_ts[1])
    res = _run([cand], closes, opens, closes_ts)
    assert len(res.accepted) == 1


# ── Sydney H4 DST bars ──────────────────────────────────────────────────────

def test_h4_three_hour_dst_bar_october():
    # 23:00 AEST on 2024-10-05 is 13:00 UTC; wall 03:00 on 2024-10-06 is AEDT, 16:00 UTC.
    res = bv.h4_scheduled_end(_utc(2024, 10, 5, 13))
    assert res["scheduled_end"] == _utc(2024, 10, 5, 16)
    assert res["elapsed_hours"] == pytest.approx(3.0)
    assert res["status"] == "nonstandard"
    assert "h4_nonstandard_duration" in res["flags"]


def test_h4_five_hour_dst_bar_april():
    # 23:00 AEDT on 2024-04-06 is 12:00 UTC; wall 03:00 on 2024-04-07 is AEST, 17:00 UTC.
    res = bv.h4_scheduled_end(_utc(2024, 4, 6, 12))
    assert res["scheduled_end"] == _utc(2024, 4, 6, 17)
    assert res["elapsed_hours"] == pytest.approx(5.0)
    assert res["status"] == "nonstandard"


def test_h4_dst_bar_array_accepted_with_actual_close():
    opens = [_utc(2024, 10, 5, 13), _utc(2024, 10, 5, 16)]
    closes_ts = [bv.h4_scheduled_end(o)["scheduled_end"] for o in opens]
    closes = [100.0, 101.0]
    cand = _cand(1, 0, 1, entry_open=opens[0], exit_close=closes_ts[1])
    res = _run([cand], closes, opens, closes_ts)
    assert len(res.accepted) == 1


# ── Gaps and weekend ────────────────────────────────────────────────────────

def test_entry_after_weekend_gap_is_strictly_ordered():
    # Friday 2024-01-05 22:00 UTC close, next H1 open Sunday 2024-01-07 22:00 UTC.
    opens = [_utc(2024, 1, 5, 21), _utc(2024, 1, 7, 22), _utc(2024, 1, 7, 23)]
    closes_ts = [o + timedelta(hours=1) for o in opens]
    closes = [100.0, 100.5, 101.0]
    cand = _cand(1, 1, 2, entry_open=opens[1], exit_close=closes_ts[2])
    res = _run([cand], closes, opens, closes_ts)
    assert len(res.accepted) == 1


# ── Rejections ──────────────────────────────────────────────────────────────

def test_only_one_array_rejected():
    opens, closes_ts = _h1_arrays(4)
    with pytest.raises(ValueError, match="supplied together"):
        _run([], [1.0] * 4, opens, None)


def test_length_mismatch_rejected():
    opens, closes_ts = _h1_arrays(4)
    with pytest.raises(ValueError, match="must match closes length"):
        _run([], [1.0] * 4, opens[:3], closes_ts)


def test_naive_timestamp_rejected():
    opens, closes_ts = _h1_arrays(4)
    opens[2] = opens[2].replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone-aware UTC"):
        _run([], [1.0] * 4, opens, closes_ts)


def test_non_utc_timestamp_rejected():
    opens, closes_ts = _h1_arrays(4)
    opens[1] = opens[1].astimezone(ZoneInfo("Australia/Sydney"))
    with pytest.raises(ValueError, match="timezone-aware UTC"):
        _run([], [1.0] * 4, opens, closes_ts)


def test_nat_timestamp_rejected():
    import pandas as pd
    opens, closes_ts = _h1_arrays(4)
    opens[1] = pd.NaT
    with pytest.raises(ValueError):
        _run([], [1.0] * 4, opens, closes_ts)


def test_close_not_after_open_rejected():
    opens, closes_ts = _h1_arrays(4)
    closes_ts[2] = opens[2]
    with pytest.raises(ValueError, match="does not follow its candle open"):
        _run([], [1.0] * 4, opens, closes_ts)


def test_non_increasing_timestamps_rejected():
    opens, closes_ts = _h1_arrays(4)
    opens[3] = opens[2]
    with pytest.raises(ValueError, match="not strictly increasing"):
        _run([], [1.0] * 4, opens, closes_ts)


def test_candidate_entry_timestamp_mismatch_rejected():
    opens, closes_ts = _h1_arrays(6)
    cand = _cand(1, 1, 3, entry_open=opens[2], exit_close=closes_ts[3])
    with pytest.raises(ValueError, match="entry_open_utc does not match bar 1"):
        _run([cand], [1.0] * 6, opens, closes_ts)


def test_candidate_exit_timestamp_mismatch_rejected():
    opens, closes_ts = _h1_arrays(6)
    cand = _cand(1, 1, 3, entry_open=opens[1], exit_close=closes_ts[4])
    with pytest.raises(ValueError, match="exit_close_utc does not match exit bar 3"):
        _run([cand], [1.0] * 6, opens, closes_ts)


def test_candidate_missing_timestamps_while_arrays_supplied_rejected():
    opens, closes_ts = _h1_arrays(6)
    cand = _cand(1, 1, 3)
    with pytest.raises(ValueError, match="lacks timestamps"):
        _run([cand], [1.0] * 6, opens, closes_ts)


# ── Strategy and random-baseline propagation ────────────────────────────────

def test_strategy_candidate_carries_fill_and_exit_close():
    import backtest_production_signal as bps
    fill = _utc(2024, 1, 2, 9)
    exit_close = _utc(2024, 1, 2, 12)
    t = bps.Trade(
        pair="XAUUSD", direction="BUY", entry_price=100.0, entry_time=_utc(2024, 1, 2, 8),
        sl_price=95.0, tp1_price=105.0, tp2_price=110.0, tp3_price=115.0,
        atr_at_entry=1.0, cost_per_unit=0.1, candle_idx=0, confidence=60.0,
        signal_source="strategy", entry_cost_per_unit=0.05, exit_cost_per_unit=0.05,
        decision_time=_utc(2024, 1, 2, 9), fill_time=fill,
    )
    t.exit_bar_close_utc = exit_close
    t.exit_index = 3  # exit candle opens 11:00 on the 08:00-based grid; closes 12:00
    cands = bps._to_candidates([t])
    assert cands[0].entry_open_utc == fill
    assert cands[0].exit_close_utc == exit_close


def test_random_trade_h1_scheduled_close_uses_h1_convention():
    import backtest_production_signal as bps
    t = bps.Trade(
        pair="XAUUSD", direction="BUY", entry_price=100.0, entry_time=_utc(2024, 1, 2, 8),
        sl_price=95.0, tp1_price=105.0, tp2_price=110.0, tp3_price=115.0,
        atr_at_entry=1.0, cost_per_unit=0.1, candle_idx=0, confidence=50.0,
        signal_source="random", entry_cost_per_unit=0.05, exit_cost_per_unit=0.05,
        decision_time=_utc(2024, 1, 2, 9), fill_time=_utc(2024, 1, 2, 9),
    )
    t.exit_time = _utc(2024, 1, 2, 10)
    bps._set_exit_close(t, t.exit_time, "1h")
    assert t.exit_bar_close_utc == _utc(2024, 1, 2, 11)


# ── Financial results unchanged by valid arrays ─────────────────────────────

def test_valid_arrays_do_not_change_accepted_financials():
    opens, closes_ts = _h1_arrays(8)
    closes = [100.0, 100.5, 101.0, 100.8, 101.4, 101.9, 101.2, 102.0]

    def build(stamped):
        def c(cid, e, x, gross=2.0, stop=95.0):
            if not stamped:
                return _cand(cid, e, x, gross=gross, stop=stop)
            return _cand(cid, e, x, opens[e], closes_ts[x], gross=gross, stop=stop)
        # cid 1 winner, cid 2 loser, cid 3 rejected (stop equals entry: zero distance -> SIZE)
        return [c(1, 1, 3, gross=2.0), c(2, 4, 6, gross=-1.5), c(3, 5, 6, stop=100.0)]

    a = _run(build(False), closes)
    b = _run(build(True), closes, opens, closes_ts)

    # Non-trivial activity: completed trades, positive sizes, real P&L, one rejection.
    assert len(a.accepted) == 2
    assert sum(a.rejections.values()) == 1
    assert all(x.units > 0 and x.lots > 0 for x in a.accepted)
    assert a.gross_usd != 0
    assert a.final_balance != a.start_balance

    def trades(r):
        return [(x.cid, x.entry_index, x.exit_index, x.units, x.lots, x.gross_usd,
                 x.entry_cost_usd, x.exit_cost_usd, x.intended_risk, x.price_risk,
                 x.cost_risk, x.gap_loss_usd, x.gap_stop_exit) for x in r.accepted]

    assert trades(a) == trades(b)
    assert a.rejections == b.rejections
    for f in ("gross_usd", "entry_cost_usd", "exit_cost_usd", "final_balance",
              "net_return_pct", "max_drawdown_usd", "max_drawdown_pct"):
        assert getattr(a, f) == getattr(b, f), f
    assert a.equity_curve == b.equity_curve
