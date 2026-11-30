import scan_status


def test_record_keeps_latest_per_pair_and_strategy():
    scan_status._latest.clear()
    scan_status.record("XAUUSD", "legacy", "NEUTRAL", confidence=20.0)
    scan_status.record("XAUUSD", "legacy", "BUY", confidence=62.5)
    rows = scan_status.snapshot()
    assert len(rows) == 1
    assert rows[0]["signal"] == "BUY"
    assert rows[0]["confidence"] == 62.5


def test_render_escapes_and_shows_next_runs():
    scan_status._latest.clear()
    scan_status.record("XAUUSD", "<b>x</b>", "sell")
    page = scan_status.render_html(
        scan_status.snapshot(),
        [("run_signal_generation", "2026-11-26 19:00:05+00:00")],
        "legacy hybrid",
    )
    assert "&lt;b&gt;x&lt;/b&gt;" in page
    assert "<b>SELL</b>" in page
    assert "run_signal_generation: 2026-11-26 19:00:05+00:00" in page
    assert 'content="60"' in page


def test_render_empty_state():
    scan_status._latest.clear()
    page = scan_status.render_html([], [], "legacy hybrid")
    assert "No scan has run" in page


def test_history_keeps_every_scan_and_drops_old_ones():
    from datetime import datetime, timedelta, timezone

    scan_status._events.clear()
    scan_status._latest.clear()
    scan_status.record("XAUUSD", "legacy", "NEUTRAL")
    scan_status.record("XAUEUR", "legacy", "BUY", confidence=95.0, candle="2026-11-30 03:00:00")
    old = dict(scan_status._events[0])
    old["_ts"] = datetime.now(timezone.utc) - timedelta(hours=30)
    scan_status._events.appendleft(old)
    rows = scan_status.history(24)
    assert len(rows) == 2
    by_pair = {r["pair"]: r for r in rows}
    assert by_pair["XAUEUR"]["reason"] == "engine signal"
    assert by_pair["XAUUSD"]["reason"] == "no signal"
    assert "_ts" not in rows[0]


def test_note_tracks_last_ok_and_failures():
    scan_status._components.clear()
    scan_status.note("telegram", True, "XAUUSD SELL")
    scan_status.note("telegram", False, "XAUEUR BUY timeout")
    st = scan_status.components()["telegram"]
    assert st["ok"] == 1
    assert st["fail"] == 1
    assert st["last_detail"] == "XAUEUR BUY timeout"
    assert st["last_ok_at"] is not None


def test_render_shows_history_and_status():
    scan_status._events.clear()
    scan_status._latest.clear()
    scan_status.record("XAUEUR", "legacy", "BUY", confidence=95.0, candle="c1")
    page = scan_status.render_html(
        scan_status.snapshot(),
        [],
        "legacy hybrid",
        history_rows=scan_status.history(),
        status_rows=[("Telegram (@grandcomgold)", "last ok x")],
    )
    assert "Scans in the last 24 hours" in page
    assert "<td>XAUEUR</td>" in page
    assert "Telegram (@grandcomgold)" in page
