"""Trend history: *when* a symbol's direction bias changed, and what came before.

A scan's ``direction_bias`` is a point-in-time opinion, and four scans a day make
those opinions easy to lose. What is actually useful is the boundary — when did
BTC turn bearish, and how long had it been bullish? — so every symbol keeps a
list of intervals: one open (the current trend) and the closed ones behind it.

The rules are deliberately simple, because a "trend change" that fires on noise
is worse than none:

- the first sighting opens an interval at that scan; nothing has *changed* yet,
  so ``changed_at`` stays null;
- the same bias keeps the interval open and counts one more confirming scan;
- a different bias closes the open interval at that scan's timestamp — the
  change instant — and opens the next one, remembering what it changed from.

History is a small JSON file beside the scan store, written atomically. A dry
run never touches it: bundled sample data must not become market history.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

BIASES = ("bullish", "bearish", "neutral")

# How many intervals to keep per symbol. Enough for the panel's five, with room
# for the open one and for symbols that churn.
MAX_INTERVALS = 20

# How many closed intervals the dashboard shows behind the current trend.
PREVIOUS = 5


def update(history: dict, observations: list[dict], at: str) -> dict:
    """Apply one scan's observations to ``history`` and return the new history.

    ``observations`` rows carry ``symbol``, ``bias`` and optionally ``confidence``
    and ``price``. ``at`` is the scan's ISO timestamp, which becomes the ``since``
    of a new interval and the ``until`` of the one it replaces.
    """
    updated = copy.deepcopy(history) if isinstance(history, dict) else {}
    for observation in observations or []:
        symbol = str(observation.get("symbol") or "").strip().upper()
        bias = str(observation.get("bias") or "").strip().lower()
        if not symbol or bias not in BIASES:
            continue

        entry = updated.get(symbol)
        if not isinstance(entry, dict):
            entry = {"intervals": []}
        intervals = [i for i in (entry.get("intervals") or []) if isinstance(i, dict)]

        opened = intervals[-1] if intervals and not intervals[-1].get("until") else None
        if opened is None:
            intervals.append(_open(bias, at, observation))
        elif opened.get("bias") == bias:
            opened["scans"] = _scans(opened) + 1
            opened["last_seen"] = at
            opened["confidence"] = observation.get("confidence", opened.get("confidence"))
            opened["price"] = observation.get("price", opened.get("price"))
        else:
            opened["until"] = at
            opened["last_seen"] = at
            intervals.append(_open(bias, at, observation, came_from=opened.get("bias")))

        entry["intervals"] = intervals[-MAX_INTERVALS:]
        updated[symbol] = entry
    return updated


def summarise(entry: dict | None, previous: int = PREVIOUS) -> dict | None:
    """The dashboard shape: the current trend plus the ``previous`` behind it."""
    intervals = [i for i in ((entry or {}).get("intervals") or []) if isinstance(i, dict)]
    if not intervals:
        return None

    current = intervals[-1]
    is_open = not current.get("until")
    closed = [i for i in intervals if i.get("until")]
    # Newest first: the interval that ended most recently reads first.
    behind = list(reversed(closed))[:previous]

    return {
        "current": {
            "bias": current.get("bias"),
            "since": current.get("since"),
            "last_seen": current.get("last_seen") or current.get("since"),
            "scans": _scans(current),
            "confidence": current.get("confidence"),
            "open": is_open,
        },
        "previous": [
            {
                "bias": i.get("bias"),
                "from": i.get("since"),
                "to": i.get("until"),
                "scans": _scans(i),
            }
            for i in behind
        ],
        # The instant the current trend began *as a change*, or None when this is
        # still the first trend ever recorded for the symbol.
        "changed_at": current.get("since") if is_open and current.get("came_from") else None,
    }


def recent_changes(entry: dict | None, limit: int = PREVIOUS) -> list[dict]:
    """Change events, newest first: "turned bearish at X, after being bullish"."""
    intervals = [i for i in ((entry or {}).get("intervals") or []) if isinstance(i, dict)]
    events: list[dict] = []
    for interval in reversed(intervals):
        if not interval.get("came_from"):
            continue
        events.append(
            {
                "symbol_bias": interval.get("bias"),
                "at": interval.get("since"),
                "from": interval.get("came_from"),
            }
        )
        if len(events) >= limit:
            break
    return events


class TrendStore:
    """The JSON file behind the history. Every failure is non-fatal."""

    def __init__(self, path: str | Path, *, lock: threading.Lock | None = None) -> None:
        self.path = Path(path)
        self._lock = lock or threading.Lock()

    def load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Trend history unreadable (%s): %s", self.path, exc)
            return {}
        if not isinstance(raw, dict):
            logger.warning("Trend history has no object root; starting fresh")
            return {}
        return raw

    def save(self, history: dict) -> None:
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=str(directory), prefix=".tkkbot_trends_")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as fh:
                json.dump(history, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def record(self, observations: list[dict], at: str) -> dict:
        """Read, apply, write. Returns the new history; raises on a failed write."""
        with self._lock:
            history = update(self.load(), observations, at)
            self.save(history)
            return history


def _open(bias: str, at: str, observation: dict, *, came_from: str | None = None) -> dict:
    interval = {
        "bias": bias,
        "since": at,
        "until": None,
        "last_seen": at,
        "scans": 1,
        "confidence": observation.get("confidence"),
        "price": observation.get("price"),
    }
    if came_from:
        interval["came_from"] = came_from
    return interval


def _scans(interval: dict) -> int:
    try:
        return max(1, int(interval.get("scans") or 1))
    except (TypeError, ValueError):
        return 1
