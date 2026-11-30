from datetime import datetime, timezone

from scan_heartbeat import format_line, write


def test_format_line_has_fields_and_skips_none():
    now = datetime(2026, 11, 30, 3, 0, 5, tzinfo=timezone.utc)
    line = format_line(
        "XAUUSD", "legacy", "BUY", "2026-11-30 00:00:00",
        {"confidence": 78.0, "smc": None, "mtf": 60},
        now=now,
    )
    assert line == (
        "2026-11-30 03:00:05 UTC | pair=XAUUSD | strategy=legacy | signal=BUY | "
        "candle=2026-11-30 00:00:00 | confidence=78.0 | mtf=60"
    )


def test_write_appends_and_never_raises(tmp_path, monkeypatch):
    path = tmp_path / "hb.log"
    monkeypatch.setenv("SCAN_HEARTBEAT_FILE", str(path))
    monkeypatch.delenv("SCAN_HEARTBEAT", raising=False)
    write("XAUUSD", "legacy", "NEUTRAL", candle_time="t1", confidence=10)
    write("XAUEUR", "legacy", "SELL", candle_time=None)
    lines = path.read_text().splitlines()
    assert len(lines) == 2
    assert "signal=NEUTRAL" in lines[0] and "candle=unknown" in lines[1]

    monkeypatch.setenv("SCAN_HEARTBEAT_FILE", str(tmp_path / "missing_dir" / "x.log"))
    write("XAUUSD", "legacy", "BUY")  # bad path: must not raise


def test_write_disabled_by_env(tmp_path, monkeypatch):
    path = tmp_path / "hb.log"
    monkeypatch.setenv("SCAN_HEARTBEAT_FILE", str(path))
    monkeypatch.setenv("SCAN_HEARTBEAT", "off")
    write("XAUUSD", "legacy", "BUY")
    assert not path.exists()


def test_write_also_logs_to_stdout_logger(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SCAN_HEARTBEAT_FILE", str(tmp_path / "hb.log"))
    monkeypatch.delenv("SCAN_HEARTBEAT", raising=False)
    with caplog.at_level("INFO", logger="scan_heartbeat"):
        write("XAUUSD", "legacy", "BUY", candle_time="2026-11-30 04:00:00")
    assert any("SCAN_HEARTBEAT" in r.getMessage() and "candle=2026-11-30 04:00:00" in r.getMessage() for r in caplog.records)
