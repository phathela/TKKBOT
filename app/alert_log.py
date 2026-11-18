"""A short in-memory history of recent webhook outcomes.

TradingView reports only ``400 Bad Request``: the JSON body that says *why* never
reaches the person reading the alert, and Railway's log is several clicks away.
That gap has cost real debugging time twice — a rejected alert looked identical
to a broken bot.

Keeping the last few outcomes lets the dashboard show the reason next to the
positions it refused. Records hold nothing sensitive: no alert body, no secret.
"""
from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone

# Enough to see a burst of retries without turning the panel into a log viewer.
MAX_RECORDS = 20


class AlertLog:
    """Thread-safe ring of recent outcomes; newest first."""

    def __init__(self, maxlen: int = MAX_RECORDS) -> None:
        self._records: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        status: int,
        message: str = "",
        action: str = "",
        symbol: str = "",
        side: str = "",
        qty=None,
        qty_source: str = "",
        label: str = "",
    ) -> dict:
        entry = {
            "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "status": int(status),
            "ok": 200 <= int(status) < 300,
            "action": action,
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "qty_source": qty_source,
            "label": label,
            "message": message,
        }
        with self._lock:
            self._records.appendleft(entry)
        return entry

    def recent(self, limit: int = 5) -> list[dict]:
        with self._lock:
            return [dict(record) for record in list(self._records)[:limit]]
