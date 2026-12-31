"""Stage 7B synthetic tests: canonical UTC EURUSD H1 loader, coverage enforcement, provider config.

All inputs are synthetic UTC-normalised CSVs written to tmp_path. No historical file is read.
"""
import hashlib
import os
from datetime import datetime, timedelta, timezone

import pytest

import backtest_production_signal as bps
from fx_conversion import FX_BEYOND_COVERAGE, FxBeyondCoverage, FxInvalid, FxMissing, EurUsdH1Series
from fx_history_loader import (
    CONVERSION_EARLIEST_H1_ENTRY_UTC,
    CONVERSION_LATEST_VALUATION_UTC,
    check_conversion_coverage,
    load_canonical_fx_h1,
)

HEADER = "datetime,open,high,low,close,volume"
UTC = timezone.utc


def _ts(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _row(dt, c=1.10, o=None, h=None, l=None, v="100"):
    o = c if o is None else o
    h = max(o, c) + 0.001 if h is None else h
    l = min(o, c) - 0.001 if l is None else l
    return f"{_ts(dt)},{o},{h},{l},{c},{v}"


def _write(tmp_path, lines, header=HEADER, name="eurusd_h1_utc.csv"):
    path = tmp_path / name
    text = header + "\n" + "\n".join(lines) + "\n"
    path.write_bytes(text.encode("utf-8"))
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


START = datetime(2024, 1, 7, 23, 0, tzinfo=UTC)  # Sunday; first close 2024-01-08 00:00


def _six_hours():
    # opens 23:00..04:00; rates 1.100, 1.101, ... 1.105 (close)
    return [_row(START + timedelta(hours=i), c=round(1.10 + 0.001 * i, 6)) for i in range(6)]


COV_END = datetime(2024, 1, 8, 5, 0, tzinfo=UTC)  # equals last close (open 04:00 + 1h)


def _loaded(tmp_path, lines=None, cov=COV_END):
    path, sha = _write(tmp_path, lines if lines is not None else _six_hours())
    return load_canonical_fx_h1(path, sha, cov)


# --- valid load, identity and provenance -------------------------------------------------

def test_valid_load_records_scheduled_close_rate_and_provenance(tmp_path):
    loaded = _loaded(tmp_path)
    s = loaded.series
    assert s.first_close_utc == datetime(2024, 1, 8, 0, 0, tzinfo=UTC)  # open 23:00 + 1h
    assert s.last_close_utc == COV_END
    assert s.coverage_end_utc == COV_END
    p = loaded.provenance
    assert p["row_count"] == 6
    assert p["source_file_sha256"] and len(p["source_file_sha256"]) == 64
    assert p["normalised_fingerprint"] == s.source_sha256
    assert p["coverage_end_utc"] == COV_END.isoformat()
    assert p["fx_rate_convention"] == "USD_per_EUR"
    assert p["fx_price_field"] == "bid_close"
    assert p["gap_count"] == 0


def test_lookup_uses_latest_fully_closed_candle_without_lookahead(tmp_path):
    s = _loaded(tmp_path).series
    # 01:59:59 -> candle open 00:00 (closes 01:00) is closed; candle open 01:00 is not yet.
    assert s.lookup(datetime(2024, 1, 8, 1, 59, 59, tzinfo=UTC)).rate == pytest.approx(1.101)
    # exact close time 02:00 is eligible (open 01:00 closed at 02:00).
    assert s.lookup(datetime(2024, 1, 8, 2, 0, 0, tzinfo=UTC)).rate == pytest.approx(1.102)


def test_exact_coverage_end_is_inside_and_one_second_after_is_beyond(tmp_path):
    s = _loaded(tmp_path).series
    assert s.lookup(COV_END).rate == pytest.approx(1.105)
    with pytest.raises(FxBeyondCoverage) as info:
        s.lookup(COV_END + timedelta(seconds=1))
    assert info.value.code == FX_BEYOND_COVERAGE
    assert isinstance(info.value, FxMissing)


def test_event_before_first_close_is_missing_not_beyond(tmp_path):
    s = _loaded(tmp_path).series
    with pytest.raises(FxMissing) as info:
        s.lookup(datetime(2024, 1, 7, 23, 30, tzinfo=UTC))
    assert not isinstance(info.value, FxBeyondCoverage)


# --- rejection of malformed input ---------------------------------------------------------

def test_checksum_mismatch_is_fatal(tmp_path):
    path, _ = _write(tmp_path, _six_hours())
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, "0" * 64, COV_END)
    assert info.value.code == "FX_CHECKSUM_MISMATCH"


def test_missing_or_malformed_expected_sha_and_coverage_are_config_errors(tmp_path):
    path, sha = _write(tmp_path, _six_hours())
    for bad_sha in (None, "", sha.upper(), "abc"):
        with pytest.raises(FxInvalid) as info:
            load_canonical_fx_h1(path, bad_sha, COV_END)
        assert info.value.code == "FX_CONFIG_INVALID"
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, None)
    assert info.value.code == "FX_CONFIG_INVALID"


def test_wrong_header_is_rejected(tmp_path):
    path, sha = _write(tmp_path, _six_hours(), header="datetime,open,high,low,close")
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_HEADER_INVALID"


@pytest.mark.parametrize("stamp", ["2024-01-08T01:00:00", "2024-01-08 01:00", "2024-01-08 01:00:00Z"])
def test_non_canonical_timestamp_format_is_rejected(tmp_path, stamp):
    lines = _six_hours()
    lines[1] = lines[1].replace(_ts(START + timedelta(hours=1)), stamp)
    path, sha = _write(tmp_path, lines)
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_TIMESTAMP_FORMAT"


def test_off_hour_open_is_rejected(tmp_path):
    lines = _six_hours()
    lines[2] = lines[2].replace("2024-01-08 01:00:00", "2024-01-08 01:30:00")
    path, sha = _write(tmp_path, lines)
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_TS_NOT_HOUR_ALIGNED"


def test_duplicate_open_is_rejected(tmp_path):
    lines = _six_hours()
    lines.insert(2, lines[1])
    path, sha = _write(tmp_path, lines)
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_TS_DUPLICATE"


def test_out_of_order_rows_are_rejected_not_sorted(tmp_path):
    lines = _six_hours()
    lines[1], lines[2] = lines[2], lines[1]
    path, sha = _write(tmp_path, lines)
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_TS_UNORDERED"


@pytest.mark.parametrize("bad", [
    dict(h=1.0995),             # high below close
    dict(l=1.200),              # low above close
    dict(o=-1.0),               # non-positive open
    dict(c=float("nan")),       # non-finite close
])
def test_invalid_ohlc_is_rejected(tmp_path, bad):
    lines = _six_hours()
    base = dict(c=1.10, o=None, h=None, l=None)
    base.update(bad)
    lines[0] = _row(START, **base)
    path, sha = _write(tmp_path, lines)
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_OHLC_INVALID"


def test_blank_volume_is_accepted_and_counted_negative_volume_rejected(tmp_path):
    lines = _six_hours()
    lines[0] = _row(START, c=1.10, v="")
    loaded = _loaded(tmp_path, lines)
    assert loaded.provenance["volume_blank_rows"] == 1

    lines[0] = _row(START, c=1.10, v="-5")
    path, sha = _write(tmp_path, lines, name="neg.csv")
    with pytest.raises(FxInvalid) as info:
        load_canonical_fx_h1(path, sha, COV_END)
    assert info.value.code == "FX_VOLUME_INVALID"


# --- gaps: reported, never repaired -------------------------------------------------------

def test_gap_is_reported_and_stale_rate_is_retained_not_interpolated(tmp_path):
    # Friday 2024-01-05 20:00 then Sunday 2024-01-07 22:00: a weekend-style gap.
    fri = datetime(2024, 1, 5, 20, 0, tzinfo=UTC)
    sun = datetime(2024, 1, 7, 22, 0, tzinfo=UTC)
    lines = [_row(fri, c=1.10), _row(sun, c=1.20), _row(sun + timedelta(hours=1), c=1.21)]
    path, sha = _write(tmp_path, lines, name="gap.csv")
    loaded = load_canonical_fx_h1(path, sha, datetime(2024, 1, 7, 23, 0, tzinfo=UTC))
    assert loaded.provenance["gap_count"] == 1
    assert loaded.provenance["largest_gap_hours"] == 49  # missing hours between 20:00 Fri and 22:00 Sun
    # Saturday event returns the last closed candle's rate (no interpolation, no invented price).
    assert loaded.series.lookup(datetime(2024, 1, 6, 12, 0, tzinfo=UTC)).rate == pytest.approx(1.10)


# --- coverage preflight -------------------------------------------------------------------

def test_coverage_check_distinguishes_before_inside_beyond(tmp_path):
    loaded = _loaded(tmp_path)
    ok = check_conversion_coverage(loaded, datetime(2024, 1, 8, 0, 0, tzinfo=UTC), COV_END)
    assert ok["coverage_check"] == "inside"
    with pytest.raises(FxMissing) as before:
        check_conversion_coverage(loaded, datetime(2024, 1, 7, 23, 59, tzinfo=UTC), COV_END)
    assert not isinstance(before.value, FxBeyondCoverage)
    with pytest.raises(FxBeyondCoverage):
        check_conversion_coverage(loaded, datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
                                  COV_END + timedelta(hours=1))


def test_coverage_end_outside_series_closes_is_rejected_at_construction():
    opens = [datetime(2024, 1, 7, 23, tzinfo=UTC) + timedelta(hours=i) for i in range(3)]
    with pytest.raises(FxInvalid):
        EurUsdH1Series(opens, [1.1, 1.1, 1.1],
                       coverage_end_utc=datetime(2024, 1, 9, 0, 0, tzinfo=UTC))


def test_series_without_coverage_end_is_rejected_by_preflight():
    opens = [datetime(2024, 1, 7, 23, tzinfo=UTC) + timedelta(hours=i) for i in range(3)]
    s = EurUsdH1Series(opens, [1.1, 1.1, 1.1])

    class _L:  # minimal LoadedFxHistory stand-in
        series = s
        provenance = {}

    with pytest.raises(FxInvalid):
        check_conversion_coverage(_L(), datetime(2024, 1, 8, 0, 0, tzinfo=UTC),
                                  datetime(2024, 1, 8, 0, 0, tzinfo=UTC))


# --- provider configuration in accounting_from_env ----------------------------------------

def test_historical_provider_requires_all_three_inputs(tmp_path):
    for env in ({}, {bps.FX_HISTORY_PATH_ENV: "x"}, {bps.FX_HISTORY_PATH_ENV: "x",
                                                       bps.FX_HISTORY_SHA256_ENV: "y"}):
        with pytest.raises(ValueError, match="no legacy EUR fallback"):
            bps._historical_fx_from_env(env, "XAUEUR")


def test_historical_provider_rejects_bad_coverage_format(tmp_path):
    path, sha = _write(tmp_path, _six_hours())
    env = {bps.FX_HISTORY_PATH_ENV: path, bps.FX_HISTORY_SHA256_ENV: sha,
           bps.FX_COVERAGE_END_ENV: "2024-01-08T05:00:00Z"}
    with pytest.raises(ValueError, match="must be 'YYYY-MM-DD HH:MM:SS' UTC"):
        bps._historical_fx_from_env(env, "XAUEUR")


def test_short_history_fails_explicitly_against_conversion_window(tmp_path):
    # Valid file, but coverage ends long before the 2026-12-01 latest valuation.
    path, sha = _write(tmp_path, _six_hours())
    env = {bps.FX_HISTORY_PATH_ENV: path, bps.FX_HISTORY_SHA256_ENV: sha,
           bps.FX_COVERAGE_END_ENV: "2024-01-08 05:00:00"}
    with pytest.raises(FxBeyondCoverage):
        bps._historical_fx_from_env(env, "XAUEUR")


def test_full_window_history_provides_series_for_xaueur(tmp_path):
    # Synthetic hourly series spanning the conservative conversion window (all hours, no weekend logic).
    first = datetime(2024, 1, 7, 23, tzinfo=UTC)
    end_open = CONVERSION_LATEST_VALUATION_UTC  # last open 2026-12-01 00:00 -> last close 01:00
    lines = []
    t = first
    while t <= end_open:
        lines.append(_row(t, c=1.10))
        t += timedelta(hours=1)
    path, sha = _write(tmp_path, lines, name="full.csv")
    env = {bps.FX_HISTORY_PATH_ENV: path, bps.FX_HISTORY_SHA256_ENV: sha,
           bps.FX_COVERAGE_END_ENV: _ts(CONVERSION_LATEST_VALUATION_UTC)}
    series = bps._historical_fx_from_env(env, "XAUEUR")
    assert isinstance(series, EurUsdH1Series)
    assert series.first_close_utc <= CONVERSION_EARLIEST_H1_ENTRY_UTC
    assert series.coverage_end_utc == CONVERSION_LATEST_VALUATION_UTC


# --- Stage 7B closure: XAUUSD-only corrected run has no FX dependency ----------------------

def test_xauusd_corrected_needs_no_fx_inputs_and_never_opens_fx(monkeypatch, tmp_path):
    """USD-quoted pair in corrected mode: no FX env, no FX file, no lookup. Provider path must not run."""
    def _forbidden(*a, **k):
        raise AssertionError("historical FX provider was opened for XAUUSD")
    monkeypatch.setattr(bps, "_historical_fx_from_env", _forbidden)
    monkeypatch.setattr(bps, "load_canonical_fx_h1", _forbidden, raising=False)
    env = {bps.ACCOUNTING_MODE_ENV: "usd_corrected", "BT_FX_AUDIT_DIR": str(tmp_path)}
    acct = bps.accounting_from_env(env, pair="XAUUSD")
    assert acct.mode == "usd_corrected"
    assert acct.fx is None


def test_xauusd_corrected_ignores_injected_fx_without_access(tmp_path):
    class _Spy:
        calls = 0
        def lookup(self, ts):
            _Spy.calls += 1
            raise AssertionError("XAUUSD must not perform FX lookups")
    env = {bps.ACCOUNTING_MODE_ENV: "usd_corrected", "BT_FX_AUDIT_DIR": str(tmp_path)}
    acct = bps.accounting_from_env(env, pair="XAUUSD", fx=_Spy())
    assert acct.fx is None
    assert _Spy.calls == 0


def test_xaueur_corrected_without_fx_inputs_fails_explicitly(tmp_path):
    env = {bps.ACCOUNTING_MODE_ENV: "usd_corrected", "BT_FX_AUDIT_DIR": str(tmp_path)}
    with pytest.raises(ValueError, match="no legacy EUR fallback"):
        bps.accounting_from_env(env, pair="XAUEUR")


def test_legacy_mode_opens_no_fx_for_either_pair(monkeypatch):
    def _forbidden(*a, **k):
        raise AssertionError("legacy mode touched FX")
    monkeypatch.setattr(bps, "_historical_fx_from_env", _forbidden)
    for pair in ("XAUUSD", "XAUEUR"):
        acct = bps.accounting_from_env({}, pair=pair)
        assert acct.mode == "legacy" and acct.fx is None
