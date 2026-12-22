"""Tests for csv_candle_loader: the six exported datasets and malformed-input edge cases."""

from pathlib import Path

import math
import pandas as pd
import pytest

from csv_candle_loader import (
    CSV_COLUMNS,
    END_UTC,
    REQUIRED_FILES,
    CandleCsvError,
    gap_report,
    load_all,
    load_candle_csv,
    tf_from_filename,
)

DATA_DIR = Path("/app/data")
HEADER = ",".join(CSV_COLUMNS)

EXPECTED_ROWS = {
    "XAUUSD_H1.csv": 20703,
    "XAUUSD_H4.csv": 5349,
    "XAUUSD_D1.csv": 770,   # 771 exported, 2026-12-01 bar trimmed
    "XAUEUR_H1.csv": 19152,
    "XAUEUR_H4.csv": 4992,
    "XAUEUR_D1.csv": 848,   # 849 exported, 2026-12-01 bar trimmed
}


def _write(tmp_path: Path, name: str, body: str) -> Path:
    p = tmp_path / name
    p.write_text(HEADER + "\n" + body, encoding="utf-8")
    return p


GOOD = (
    "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,\n"
    "2024-01-02 00:00:00,2063.0,2064.0,2062.5,2063.5,\n"
)


# ── The six real datasets ────────────────────────────────────────────────────

@pytest.mark.skipif(not DATA_DIR.is_dir(), reason="/app/data not present")
@pytest.mark.parametrize("name", REQUIRED_FILES)
def test_real_dataset_loads(name):
    df, info = load_candle_csv(DATA_DIR / name)
    assert len(df) == EXPECTED_ROWS[name]
    assert info["rows"] == len(df)
    assert list(df.columns) == ["datetime", "open", "high", "low", "close", "volume"]
    assert df["datetime"].is_unique
    assert df["datetime"].is_monotonic_increasing
    assert str(df["datetime"].dt.tz) == "UTC"
    assert df["datetime"].max() <= pd.Timestamp(END_UTC)
    # OHLC consistent on every row
    assert (df["high"] >= df[["open", "close", "low"]].max(axis=1)).all()
    assert (df["low"] <= df[["open", "close", "high"]].min(axis=1)).all()
    # Volume is unavailable in every exported file: NaN, never zero
    assert df["volume"].isna().all()


@pytest.mark.skipif(not DATA_DIR.is_dir(), reason="/app/data not present")
@pytest.mark.parametrize("name", ["XAUUSD_D1.csv", "XAUEUR_D1.csv"])
def test_d1_trims_2026_12_01(name):
    df, info = load_candle_csv(DATA_DIR / name)
    assert info["trimmed_rows"] == 1
    # D1 datetime is the Sydney session open: label 2026-11-30 opens 2026-11-29 20:00 UTC (AEDT).
    assert df["datetime"].max() == pd.Timestamp("2026-11-29 20:00:00", tz="UTC")
    assert not (df["datetime"] >= pd.Timestamp("2026-12-01", tz="UTC")).any()


@pytest.mark.skipif(not DATA_DIR.is_dir(), reason="/app/data not present")
def test_load_all_reads_six_files():
    res = load_all(DATA_DIR)
    assert set(res) == set(REQUIRED_FILES)
    assert len(res) == 6


@pytest.mark.skipif(not DATA_DIR.is_dir(), reason="/app/data not present")
def test_h1_rollover_gaps_preserved():
    df, _ = load_candle_csv(DATA_DIR / "XAUUSD_H1.csv")
    rep = gap_report(df, "H1")
    # Daily H1 break (one missing bar) is kept as a gap, not filled
    assert rep["rollover"] > 0
    assert len(df) == EXPECTED_ROWS["XAUUSD_H1.csv"]  # no rows added


# ── Parsing and edge cases (temp files) ──────────────────────────────────────

def test_timestamps_parsed_as_utc(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", GOOD)
    df, _ = load_candle_csv(p)
    assert df["datetime"].iloc[0] == pd.Timestamp("2024-01-01 23:00:00", tz="UTC")


def test_empty_volume_is_nan_not_zero(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", GOOD)
    df, _ = load_candle_csv(p)
    assert df["volume"].isna().all()
    assert not (df["volume"] == 0).any()


def test_present_volume_kept(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,150\n")
    df, _ = load_candle_csv(p)
    assert df["volume"].iloc[0] == 150.0


def test_zero_volume_stays_zero_when_given(tmp_path):
    # An explicit 0 is a value in the file; only an empty field means unavailable.
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,0\n")
    df, _ = load_candle_csv(p)
    assert df["volume"].iloc[0] == 0.0


def test_trim_removes_rows_after_end(tmp_path):
    body = GOOD + "2026-12-01 00:00:00,2100.0,2101.0,2099.0,2100.5,\n"
    p = _write(tmp_path, "XAUUSD_H1.csv", body)  # GOOD rows are H1-shaped timestamps
    df, info = load_candle_csv(p)
    assert info == {"raw_rows": 3, "trimmed_rows": 1, "rows": 2}


def test_trim_keeps_last_second_of_end_day(tmp_path):
    body = "2026-11-30 23:59:59,2100.0,2101.0,2099.0,2100.5,\n"
    p = _write(tmp_path, "XAUUSD_H1.csv", body)
    df, info = load_candle_csv(p)
    assert info["trimmed_rows"] == 0


def test_all_rows_after_end_raises(tmp_path):
    p = _write(tmp_path, "XAUUSD_D1.csv", "2026-12-01 00:00:00,2100.0,2101.0,2099.0,2100.5,\n")
    with pytest.raises(CandleCsvError, match="no rows"):
        load_candle_csv(p)


def test_bad_header_rejected(tmp_path):
    p = tmp_path / "XAUUSD_H1.csv"
    p.write_text("time,open,high,low,close,volume\n" + GOOD, encoding="utf-8")
    with pytest.raises(CandleCsvError, match="header"):
        load_candle_csv(p)


def test_bad_datetime_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-13-01 23:00:00,2062.1,2063.4,2061.9,2063.0,\n")
    with pytest.raises(CandleCsvError, match="bad datetime"):
        load_candle_csv(p)


def test_iso_t_datetime_rejected(tmp_path):
    # Only the exported format is accepted; anything else is not repaired.
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01T23:00:00Z,2062.1,2063.4,2061.9,2063.0,\n")
    with pytest.raises(CandleCsvError, match="bad datetime"):
        load_candle_csv(p)


@pytest.mark.parametrize("bad", ["abc", "nan", "inf", ""])
def test_non_numeric_or_nonfinite_price_rejected(tmp_path, bad):
    p = _write(tmp_path, "XAUUSD_H1.csv", f"2024-01-01 23:00:00,{bad},2063.4,2061.9,2063.0,\n")
    with pytest.raises(CandleCsvError):
        load_candle_csv(p)


def test_zero_price_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,0,2063.4,2061.9,2063.0,\n")
    with pytest.raises(CandleCsvError, match="must be > 0"):
        load_candle_csv(p)


def test_negative_volume_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,-5\n")
    with pytest.raises(CandleCsvError, match="volume"):
        load_candle_csv(p)


def test_ohlc_high_below_close_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2062.5,2061.9,2063.0,\n")
    with pytest.raises(CandleCsvError, match="OHLC"):
        load_candle_csv(p)


def test_ohlc_low_above_open_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2063.4,2062.5,2063.0,\n")
    with pytest.raises(CandleCsvError, match="OHLC"):
        load_candle_csv(p)


def test_duplicate_timestamp_rejected(tmp_path):
    body = GOOD + "2024-01-02 00:00:00,2063.0,2064.0,2062.5,2063.5,\n"
    p = _write(tmp_path, "XAUUSD_H1.csv", body)
    with pytest.raises(CandleCsvError, match="duplicate"):
        load_candle_csv(p)


def test_out_of_order_rejected(tmp_path):
    body = (
        "2024-01-02 00:00:00,2063.0,2064.0,2062.5,2063.5,\n"
        "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0,\n"
    )
    p = _write(tmp_path, "XAUUSD_H1.csv", body)
    with pytest.raises(CandleCsvError, match="not after"):
        load_candle_csv(p)


def test_blank_line_rejected(tmp_path):
    body = GOOD + "\n" + "2024-01-03 00:00:00,2063.0,2064.0,2062.5,2063.5,\n"
    p = _write(tmp_path, "XAUUSD_H1.csv", body)
    with pytest.raises(CandleCsvError, match="blank"):
        load_candle_csv(p)


def test_wrong_field_count_rejected(tmp_path):
    p = _write(tmp_path, "XAUUSD_H1.csv", "2024-01-01 23:00:00,2062.1,2063.4,2061.9,2063.0\n")
    with pytest.raises(CandleCsvError, match="fields"):
        load_candle_csv(p)


def test_missing_file_rejected(tmp_path):
    with pytest.raises(CandleCsvError, match="not found"):
        load_candle_csv(tmp_path / "XAUUSD_H1.csv")


def test_empty_file_rejected(tmp_path):
    p = tmp_path / "XAUUSD_H1.csv"
    p.write_text("", encoding="utf-8")
    with pytest.raises(CandleCsvError, match="empty"):
        load_candle_csv(p)


def test_unknown_timeframe_from_filename():
    assert tf_from_filename(Path("XAUUSD_H4.csv")) == "H4"
    with pytest.raises(CandleCsvError, match="unknown timeframe"):
        tf_from_filename(Path("XAUUSD_W1.csv"))


def test_gap_report_classifies_without_filling(tmp_path):
    body = (
        "2024-01-01 22:00:00,1,1.5,0.5,1.2,\n"
        "2024-01-01 23:00:00,1,1.5,0.5,1.2,\n"   # consecutive, no gap
        "2024-01-02 01:00:00,1,1.5,0.5,1.2,\n"   # one missing H1 bar -> rollover
        "2024-01-05 00:00:00,1,1.5,0.5,1.2,\n"   # long gap -> weekend/holiday
    )
    p = _write(tmp_path, "XAUUSD_H1.csv", body)
    df, _ = load_candle_csv(p)
    assert len(df) == 4                          # nothing inserted
    rep = gap_report(df, "H1")
    assert rep["rollover"] == 1
    assert rep["weekend_or_holiday"] == 1
    assert rep["other_short"] == 0
