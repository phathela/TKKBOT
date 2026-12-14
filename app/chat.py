"""Per-asset chat threads: the trend log and your own notes in one place.

Two rules make this cheap and hard to get wrong:

- **Trend rows are derived, never stored.** They are read out of the trend history
  on every request, so the chat can never drift from the scan page, and rebuilding
  the history (as the backfill does) rewrites the thread for free.
- **Only notes are stored**, because a note is the one thing that cannot be
  recomputed. A chat is therefore a merge of derived rows and stored rows by time.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .timeutil import parse, stamp

logger = logging.getLogger(__name__)

# A few hundred notes is a lot of conversation for one asset; older ones are
# dropped so the file cannot grow without bound.
MAX_NOTES = 200
MAX_NOTE_CHARS = 2000

_WORDS = {"bullish": "Bull", "bearish": "Bear", "neutral": "Flat"}


def bias_word(bias) -> str:
    return _WORDS.get(str(bias or "").lower(), str(bias or "?"))


def price_text(value) -> str | None:
    """The exact price, printed the way the dashboard prints every other price.

    A trend row says when the bot turned Bull or Bear; this says *at what price*,
    which is the number you compare against the chart. Two decimals over $1 (BTC,
    ETH), four under it, six for the sub-dollar alts — the same rule the browser
    uses, so the chart chip and the thread line can be read against each other.
    """
    number = _price(value)
    if number is None:
        return None
    places = 2 if number >= 1000 else (4 if number >= 1 else 6)
    return f"${number:,.{places}f}"


class ChatStore:
    """Notes keyed by symbol, in one atomically written JSON file."""

    def __init__(self, path: str | Path | None, *, max_notes: int = MAX_NOTES) -> None:
        self.path = Path(path) if path else None
        self.max_notes = max(1, int(max_notes))
        self._lock = threading.Lock()
        self._threads: dict[str, list[dict]] | None = None

    @property
    def persistent(self) -> bool:
        return self.path is not None

    def notes(self, symbol: str) -> list[dict]:
        with self._lock:
            return list(self._load().get(str(symbol).upper(), []))

    def post(self, symbol: str, text: str, author: str = "you") -> dict:
        key = str(symbol or "").strip().upper()
        body = str(text or "").strip()
        if not key:
            raise ValueError("a note needs a symbol")
        if not body:
            raise ValueError("a note cannot be empty")
        if len(body) > MAX_NOTE_CHARS:
            raise ValueError(f"a note is at most {MAX_NOTE_CHARS} characters")

        note = {
            "id": uuid.uuid4().hex[:12],
            "at": _now_iso(),
            "author": str(author or "you"),
            "text": body,
        }
        with self._lock:
            threads = self._load()
            thread = threads.setdefault(key, [])
            thread.append(note)
            if len(thread) > self.max_notes:
                del thread[: len(thread) - self.max_notes]
            self._save(threads)
        return note

    # -- storage -----------------------------------------------------------

    def _load(self) -> dict[str, list[dict]]:
        if self._threads is not None:
            return self._threads
        self._threads = {}
        if self.path is None:
            return self._threads
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._threads
        except (OSError, ValueError) as exc:
            logger.warning("Chat notes unreadable (%s): %s", self.path, exc)
            return self._threads
        if not isinstance(raw, dict):
            return self._threads
        for symbol, thread in raw.items():
            if not isinstance(thread, list):
                continue
            kept = [n for n in thread if isinstance(n, dict) and n.get("text")]
            if kept:
                self._threads[str(symbol).upper()] = kept
        return self._threads

    def _save(self, threads: dict) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, tmp = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".tkkbot_chat_"
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as fh:
                    json.dump(threads, fh, indent=2, sort_keys=True)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            # The note still exists in memory for this process; say so plainly.
            logger.error("Could not save the chat notes: %s", exc)


def build_thread(
    symbol: str,
    entry: dict | None,
    notes: list[dict] | None = None,
    tz_name: str | None = None,
    latest_price: float | None = None,
) -> list[dict]:
    """The thread for one asset: derived trend rows merged with stored notes.

    Oldest first, the way a chat reads. Each closed trend carries how the move
    went, because "Bear · 7 scans" says what happened but not whether it worked.
    """
    rows: list[dict] = []
    intervals = [i for i in ((entry or {}).get("intervals") or []) if isinstance(i, dict)]

    for index, interval in enumerate(intervals):
        closed = bool(interval.get("until"))
        at = interval.get("until") or interval.get("since")
        scans = _scans(interval)
        if closed:
            text = (
                f"{stamp(interval.get('since'), tz_name)} → "
                f"{stamp(interval.get('until'), tz_name)} · "
                f"{bias_word(interval.get('bias'))} · {scans} scan{'' if scans == 1 else 's'}"
            )
        else:
            text = (
                f"Now: {bias_word(interval.get('bias'))} since "
                f"{stamp(interval.get('since'), tz_name)} · {scans} scan{'' if scans == 1 else 's'}"
            )
        # Where the trend started, in the same units as the chart above it.
        start_price = _price(interval.get("price"))
        printed = price_text(start_price)
        if printed:
            text += f" · from {printed}"
        move = _move(interval, intervals, index, latest_price)
        rows.append(
            {
                "kind": "trend",
                "at": at,
                "open": not closed,
                "bias": interval.get("bias"),
                "from": interval.get("came_from"),
                "scans": scans,
                "price": start_price,
                "move_pct": move,
                "text": text,
            }
        )

    for note in notes or []:
        if not isinstance(note, dict) or not note.get("text"):
            continue
        rows.append(
            {
                "kind": "note",
                "at": note.get("at"),
                "author": note.get("author") or "you",
                "text": str(note.get("text")),
            }
        )

    rows.sort(key=lambda row: str(row.get("at") or ""))
    return rows


def _move(interval: dict, intervals: list[dict], index: int, latest_price) -> float | None:
    """Percent move from a trend's start to the next observation of price."""
    start = _price(interval.get("price"))
    if start is None or start <= 0:
        return None
    end = None
    if index + 1 < len(intervals):
        end = _price(intervals[index + 1].get("price"))
    elif not interval.get("until"):
        end = _price(latest_price)
    if end is None or end <= 0:
        return None
    return round((end - start) / start * 100.0, 2)


def _price(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _scans(interval: dict) -> int:
    try:
        return max(1, int(interval.get("scans") or 1))
    except (TypeError, ValueError):
        return 1


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def age_seconds(iso: str | None) -> float | None:
    """How long ago a stored row happened, for "3h ago" style labels."""
    moment = parse(iso)
    if moment is None:
        return None
    from datetime import datetime, timezone

    return (datetime.now(timezone.utc) - moment).total_seconds()
