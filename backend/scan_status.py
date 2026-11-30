"""Scan history and engine status for the status page served at the engine's root.

Only in-memory state: it is cleared by a redeploy or restart.
Nothing here sends to Telegram or changes a signal decision.
"""
from __future__ import annotations

import html
from collections import deque
from datetime import datetime, timedelta, timezone

_latest: dict[str, dict] = {}
_events: deque[dict] = deque(maxlen=2000)
_components: dict[str, dict] = {}

HISTORY_HOURS = 24


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(
    pair: str,
    strategy: str,
    signal: str,
    confidence: float | None = None,
    candle: str | None = None,
    reason: str | None = None,
) -> None:
    """Remember one scan result: the latest per pair and strategy, and the history."""
    sig = str(signal).upper()
    if reason is None:
        reason = "engine signal" if sig in ("BUY", "SELL") else "no signal"
    now = _now()
    entry = {
        "pair": pair,
        "strategy": strategy,
        "signal": sig,
        "confidence": confidence,
        "candle": candle,
        "reason": reason,
        "scanned_at": now.isoformat(timespec="seconds"),
        "_ts": now,
    }
    _latest[f"{pair}|{strategy}"] = entry
    _events.append(entry)


def note(component: str, ok: bool, detail: str = "") -> None:
    """Record the outcome of one external call: telegram, pineconnector, data_feed."""
    st = _components.setdefault(
        component,
        {"last_ok_at": None, "last_fail_at": None, "last_detail": "", "ok": 0, "fail": 0},
    )
    stamp = _now().isoformat(timespec="seconds")
    if ok:
        st["ok"] += 1
        st["last_ok_at"] = stamp
    else:
        st["fail"] += 1
        st["last_fail_at"] = stamp
    st["last_detail"] = str(detail)[:200]


def components() -> dict[str, dict]:
    """Last outcome per external component, without the internal timestamp."""
    return {k: dict(v) for k, v in _components.items()}


def snapshot() -> list[dict]:
    """Last result per pair and strategy, newest first."""
    return _public(sorted(_latest.values(), key=lambda r: r["scanned_at"], reverse=True))


def history(hours: int = HISTORY_HOURS) -> list[dict]:
    """Every scan in the last `hours` hours, newest first."""
    cutoff = _now() - timedelta(hours=hours)
    rows = [e for e in _events if e["_ts"] >= cutoff]
    return _public(sorted(rows, key=lambda r: r["scanned_at"], reverse=True))


def _public(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def render_html(
    rows: list[dict],
    next_runs: list[tuple[str, str]],
    mode: str,
    history_rows: list[dict] | None = None,
    status_rows: list[tuple[str, str]] | None = None,
) -> str:
    """Plain HTML page: last result per pair, 24h scan history, engine status, next runs."""
    body_rows = "".join(
        "<tr>"
        f"<td>{_esc(r['pair'])}</td>"
        f"<td>{_esc(r['strategy'])}</td>"
        f"<td><b>{_esc(r['signal'])}</b></td>"
        f"<td>{_esc(r['confidence'])}</td>"
        f"<td>{_esc(r['candle'])}</td>"
        f"<td>{_esc(r['scanned_at'])}</td>"
        "</tr>"
        for r in rows
    ) or '<tr><td colspan="6">No scan has run since the last restart.</td></tr>'
    hist = history_rows or []
    hist_rows = "".join(
        "<tr>"
        f"<td>{_esc(r['scanned_at'])}</td>"
        f"<td>{_esc(r['pair'])}</td>"
        f"<td>{_esc(r['strategy'])}</td>"
        f"<td><b>{_esc(r['signal'])}</b></td>"
        f"<td>{_esc(r['confidence'])}</td>"
        f"<td>{_esc(r['candle'])}</td>"
        f"<td>{_esc(r['reason'])}</td>"
        "</tr>"
        for r in hist
    ) or '<tr><td colspan="7">No scans in the last 24 hours.</td></tr>'
    status = "".join(
        f"<tr><td>{_esc(name)}</td><td>{_esc(value)}</td></tr>"
        for name, value in (status_rows or [])
    ) or '<tr><td colspan="2">No status yet.</td></tr>'
    next_items = "".join(
        f"<li>{_esc(name)}: {_esc(when)}</li>" for name, when in next_runs
    ) or "<li>No scheduled jobs.</li>"
    return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="60">
<title>Signal scans</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; color: #111; }}
table {{ border-collapse: collapse; width: 100%; max-width: 1100px; }}
th, td {{ border-bottom: 1px solid #ddd; padding: 8px; text-align: left; }}
th {{ background: #f5f5f5; }}
</style></head>
<body>
<h2>Signal scans</h2>
<p>Mode: <b>{_esc(mode)}</b>. Page refreshes every 60 seconds. Results are from this process since its last restart.</p>
<h3>Last result per pair</h3>
<table>
<tr><th>Pair</th><th>Strategy</th><th>Last result</th><th>Confidence</th><th>Candle</th><th>Scanned at (UTC)</th></tr>
{body_rows}
</table>
<h3>Scans in the last 24 hours (UTC, newest first)</h3>
<table>
<tr><th>Scanned at (UTC)</th><th>Pair</th><th>Strategy</th><th>Result</th><th>Confidence</th><th>Candle</th><th>Reason</th></tr>
{hist_rows}
</table>
<h3>Engine status</h3>
<table>
<tr><th>Item</th><th>Status</th></tr>
{status}
</table>
<h3>Next scheduled runs (UTC)</h3>
<ul>{next_items}</ul>
</body></html>"""
