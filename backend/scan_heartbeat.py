"""
Per-scan heartbeat log for the legacy signal engine.

Writes one line per pair per scan to a plain text file (never Telegram), so
you can see why a scan produced no signal. Failures here never affect trading:
every error is swallowed and logged.

Env:
  SCAN_HEARTBEAT_FILE  path of the log file (default /tmp/scan_heartbeat.log)
  SCAN_HEARTBEAT=off   disable writing entirely
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("scan_heartbeat")

DEFAULT_PATH = "/tmp/scan_heartbeat.log"


def _enabled() -> bool:
    return os.environ.get("SCAN_HEARTBEAT", "on").strip().lower() not in ("off", "0", "false", "no")


def format_line(
    pair: str,
    strategy: str,
    signal: str,
    candle_time: Optional[str],
    fields: Dict[str, Any],
    now: Optional[datetime] = None,
) -> str:
    """Build one log line. Only numeric and short text fields; no prices."""
    now = now or datetime.now(timezone.utc)
    parts = [
        now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        f"pair={pair}",
        f"strategy={strategy}",
        f"signal={signal}",
        f"candle={candle_time or 'unknown'}",
    ]
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{key}={value}")
    return " | ".join(parts)


def write(
    pair: str,
    strategy: str,
    signal: str,
    candle_time: Any = None,
    **fields: Any,
) -> None:
    """Append one heartbeat line. Never raises."""
    try:
        if not _enabled():
            return
        path = os.environ.get("SCAN_HEARTBEAT_FILE", DEFAULT_PATH)
        line = format_line(
            pair,
            strategy,
            str(signal),
            str(candle_time) if candle_time is not None else None,
            fields,
        )
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        # Also to stdout so the line shows in Railway deploy logs.
        logger.info("SCAN_HEARTBEAT %s", line)
    except Exception as exc:  # observability must never break a scan
        logger.warning(f"scan heartbeat write failed (ignored): {exc}")
