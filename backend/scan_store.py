"""
Durable per-scan history in MongoDB.

Each scan writes one document to the `scan_history` collection with the
component votes (A trend, B S/R, C MTF, D volume), the numeric consensus
scores against the threshold, and the block reason if a guard or the
confidence gate rejected the signal. Writes never raise into the scan.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

COLLECTION = "scan_history"
WRITE_TIMEOUT_SECONDS = 3.0

_db = None


def set_db(db) -> None:
    """Inject (or replace) the Motor database handle. None disables writes."""
    global _db
    _db = db


def summarize(ctx: Dict[str, Any]) -> str:
    """One-line A/B/C/D summary for the scan Reason field, works for NEUTRAL too."""
    votes = ctx.get("component_votes") or {}
    consensus = ctx.get("consensus") or {}
    parts = [
        f"A={votes.get('A_trend', 'NA')}",
        f"B={votes.get('B_sr', 'NA')}",
        f"C={votes.get('C_mtf', 'NA')}",
        f"D={votes.get('D_vol', 'NA')}",
    ]
    if consensus:
        parts.append(
            f"BUY {consensus.get('buy_score', 0):.2f} / SELL {consensus.get('sell_score', 0):.2f}"
            f" vs {consensus.get('threshold', 0):.2f}"
        )
    block = ctx.get("block_reason")
    if block:
        parts.append(f"blocked: {block}")
    return " | ".join(parts)


async def recent(limit: int = 50) -> list:
    """Newest scan records, oldest-safe: returns [] if no DB or the read fails."""
    if _db is None:
        return []
    limit = max(1, min(int(limit), 500))
    try:
        cursor = _db[COLLECTION].find({}, {"_id": 0}).sort("created_at", -1).limit(limit)
        docs = await asyncio.wait_for(cursor.to_list(length=limit), timeout=WRITE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"scan_store: read failed: {exc}")
        return []
    for d in docs:
        for k, v in list(d.items()):
            if isinstance(v, datetime):
                d[k] = v.isoformat()
    return docs


async def save(doc: Dict[str, Any]) -> bool:
    """Insert one scan record. Returns False (never raises) if no DB or the write fails."""
    if _db is None:
        return False
    record = dict(doc)
    record.setdefault("created_at", datetime.now(timezone.utc))
    try:
        await asyncio.wait_for(_db[COLLECTION].insert_one(record), timeout=WRITE_TIMEOUT_SECONDS)
        return True
    except Exception as exc:  # noqa: BLE001 - history must never break a scan
        logger.warning(f"scan_store: save failed: {exc}")
        return False
