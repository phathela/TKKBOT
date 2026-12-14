"""One Telegram topic per monitored asset — the chat behind each trend.

Telegram forum groups give exactly the shape this needs: one long-lived thread per
symbol, bot posts and human replies interleaved, on a phone. So each monitored
asset gets a topic named after it, and the bot writes only two kinds of message:

1. **On creation** — the asset's trend history, newest first, so a topic is never
   an empty shell: it opens with what Bull/Bear has already done.
2. **On a flip** — the timestamp, what it turned from, and how the call it
   replaces actually went (duration and price move). That last line is the whole
   point: it is the difference between "BTC is Bearish" and "BTC turned Bearish;
   the Bull it replaces ran 3d 2h and lost 6.2%".

Everything degrades quietly. Without a token/chat id nothing is sent; if the
group is not a forum or the bot cannot create topics, this logs one actionable
warning per run and posts nothing, rather than dumping eleven messages into the
main chat.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

from app.timeutil import parse, stamp

from .providers.base import HttpClient, ProviderError
from .trends import PREVIOUS

logger = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"

# Topic names are capped at 128 characters by Telegram; a ticker never gets close.
MAX_TOPIC_NAME = 128

# Creating topics in a burst risks a rate limit; a short gap keeps eleven assets
# well inside it, and it only happens once per asset.
CREATE_GAP_SECONDS = 0.6

TOPIC_HELP = (
    "Could not create a Telegram topic for {symbol}: {reason}. The group must be a "
    "supergroup with Topics enabled, and the bot must be an admin with 'Manage "
    "Topics'. Until then, per-asset posts are skipped (the normal scan digest still "
    "sends)."
)


class TelegramChat:
    """Talks to one forum group, remembering which topic belongs to which symbol."""

    def __init__(
        self,
        http: HttpClient,
        *,
        token: str,
        chat_id: str,
        topics_path: str | Path | None = None,
        tz_name: str | None = None,
        create_topics: bool = True,
        sleep=time.sleep,
    ) -> None:
        self.http = http
        self.token = token
        self.chat_id = chat_id
        self.topics_path = Path(topics_path) if topics_path else None
        self.tz_name = tz_name
        self.create_topics = create_topics
        self._sleep = sleep
        self._topics: dict[str, int] | None = None
        self._warned = False

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id and self.create_topics)

    # -- topics ------------------------------------------------------------

    def ensure_topic(self, symbol: str) -> tuple[int | None, bool]:
        """``(thread_id, created_now)`` for ``symbol``; ``(None, False)`` on failure."""
        key = str(symbol or "").strip().upper()
        if not self.enabled or not key:
            return None, False
        topics = self._load()
        if key in topics:
            return topics[key], False

        try:
            payload = self._call(
                "createForumTopic", {"chat_id": self.chat_id, "name": key[:MAX_TOPIC_NAME]}
            )
            thread = int(((payload or {}).get("result") or {})["message_thread_id"])
        except (ProviderError, KeyError, TypeError, ValueError) as exc:
            self._warn(key, exc)
            return None, False

        topics[key] = thread
        self._save(topics)
        self._sleep(CREATE_GAP_SECONDS)
        logger.info("Created Telegram topic %s (thread %s)", key, thread)
        return thread, True

    def known_topics(self) -> dict[str, int]:
        return dict(self._load())

    # -- messages ----------------------------------------------------------

    def send(self, text: str, thread_id: int | None = None) -> bool:
        if not self.enabled or not text:
            return False
        body: dict = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if thread_id is not None:
            body["message_thread_id"] = thread_id
        try:
            payload = self._call("sendMessage", body)
        except ProviderError as exc:
            # The token is part of the URL, so only the error text is logged.
            logger.error("Telegram post failed: %s", exc)
            return False
        return bool((payload or {}).get("ok", True))

    # -- internals ---------------------------------------------------------

    def _call(self, method: str, body: dict) -> dict:
        return self.http.post_json(API.format(token=self.token, method=method), body)

    def _load(self) -> dict[str, int]:
        if self._topics is not None:
            return self._topics
        self._topics = {}
        if self.topics_path is None:
            return self._topics
        try:
            raw = json.loads(self.topics_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._topics
        except (OSError, ValueError) as exc:
            logger.warning("Telegram topic registry unreadable: %s", exc)
            return self._topics
        if isinstance(raw, dict):
            for symbol, thread in raw.items():
                try:
                    self._topics[str(symbol).upper()] = int(thread)
                except (TypeError, ValueError):
                    continue
        return self._topics

    def _save(self, topics: dict[str, int]) -> None:
        if self.topics_path is None:
            return
        try:
            self.topics_path.parent.mkdir(parents=True, exist_ok=True)
            handle, tmp = tempfile.mkstemp(
                dir=str(self.topics_path.parent), prefix=".tkkbot_topics_"
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as fh:
                    json.dump(topics, fh, indent=2, sort_keys=True)
                os.replace(tmp, self.topics_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            logger.warning("Could not save Telegram topic registry: %s", exc)

    def _warn(self, symbol: str, exc: Exception) -> None:
        if self._warned:
            return
        self._warned = True
        logger.warning(TOPIC_HELP.format(symbol=symbol, reason=exc))


def post_trends(
    chat: TelegramChat, history: dict, symbols: list[str], at: str | None = None
) -> int:
    """Create missing topics and fill them: history first, then each new flip.

    Returns how many messages were posted. A symbol whose topic is created now
    gets its whole recent history, so no topic starts blank.
    """
    posted = 0
    for symbol in symbols:
        key = str(symbol or "").strip().upper()
        entry = (history or {}).get(key)
        thread, created = chat.ensure_topic(key)
        if thread is None:
            continue
        if created:
            text = history_text(key, entry, chat.tz_name)
        else:
            text = flip_text(key, entry, at, chat.tz_name)
        if text and chat.send(text, thread):
            posted += 1
    return posted


def flip_text(
    symbol: str, entry: dict | None, at: str | None = None, tz_name: str | None = None
) -> str | None:
    """The message for a flip stamped by the scan at ``at``; ``None`` when idle.

    Anchoring on the scan timestamp is what keeps this to one post per change:
    without it every later scan would re-announce the same flip.
    """
    intervals = _intervals(entry)
    if len(intervals) < 2:
        return None
    current, previous = intervals[-1], intervals[-2]
    if not current.get("came_from"):
        return None
    if at is not None and str(current.get("since") or "") != str(at):
        return None

    lines = [
        f"\N{ANTICLOCKWISE DOWNWARDS AND UPWARDS OPEN CIRCLE ARROWS} {symbol} turned "
        f"{_word(current.get('bias'))} — {stamp(current.get('since'), tz_name)}",
    ]
    # The price the call was made at: without it "turned Bear" cannot be checked
    # against the chart later.
    turned_at = _price_text(current.get("price"))
    if turned_at:
        lines.append(f"At: {turned_at}")
    lines.append(
        f"From: {_word(current.get('came_from'))} since {stamp(previous.get('since'), tz_name)}"
    )
    result = _performance(previous, current)
    if result:
        lines.append(f"That {_word(previous.get('bias'))} call: {result}")
    return "\n".join(lines)


def history_text(
    symbol: str, entry: dict | None, tz_name: str | None = None, previous: int = PREVIOUS
) -> str:
    """The opening message of a new topic: the current trend and the scans behind it.

    Deliberately shaped like one line per scan, newest first, in the same form the
    dashboard uses — ``12.12.2026 08:03 SAST → 13.12.2026 20:03 SAST · Bull · 6
    scans`` — so the chat and the page can be read against each other.
    """
    intervals = _intervals(entry)
    if not intervals:
        return (
            f"\N{CHART WITH UPWARDS TREND} {symbol} — trend log\n"
            "No trend recorded yet. Every change will be posted here."
        )

    current = intervals[-1]
    closed = [i for i in intervals if i.get("until")][-previous:]
    now_line = (
        f"Now: {_word(current.get('bias'))} since {stamp(current.get('since'), tz_name)}"
        f" ({_scans(current)} scan{'' if _scans(current) == 1 else 's'})"
    )
    started_at = _price_text(current.get("price"))
    if started_at:
        now_line += f" · from {started_at}"
    lines = [
        f"\N{CHART WITH UPWARDS TREND} {symbol} — trend log",
        now_line,
    ]
    if closed:
        lines.append("")
        lines.append(f"Previous {len(closed)} scan{'s' if len(closed) != 1 else ''}, newest first:")
        for interval in reversed(closed):
            lines.append(_interval_line(interval, tz_name))
    else:
        lines.append("")
        lines.append("No completed scans yet — this is the first trend on record.")
    lines.append("")
    lines.append("Reply with your own notes — the bot posts every change here.")
    return "\n".join(lines)


def _interval_line(interval: dict, tz_name: str | None) -> str:
    """One scan's trend as a single line: when it ran, what it was, at what price."""
    scans = _scans(interval)
    line = (
        f"{stamp(interval.get('since'), tz_name)} → {stamp(interval.get('until'), tz_name)}"
        f" · {_word(interval.get('bias'))} · {scans} scan{'' if scans == 1 else 's'}"
    )
    price = _price_text(interval.get("price"))
    return f"{line} · from {price}" if price else line


def _price_text(value) -> str | None:
    """The exact price, printed exactly as the dashboard thread prints it.

    Kept here rather than imported from ``app.chat`` because the scanner is a
    standalone subsystem that must not depend on the web app; the two are held
    together by a test that compares their output.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    places = 2 if number >= 1000 else (4 if number >= 1 else 6)
    return f"${number:,.{places}f}"


def _performance(previous: dict, current: dict) -> str | None:
    """How the call that just ended went: how long, and how far price moved."""
    parts = []
    duration = _duration(previous.get("since"), previous.get("until"))
    if duration:
        parts.append(f"ran {duration}")
    move = _move(previous.get("price"), current.get("price"))
    if move:
        parts.append(f"price {move}")
    return " · ".join(parts) or None


def _duration(start, end) -> str | None:
    first, last = parse(start), parse(end)
    if first is None or last is None or last < first:
        return None
    minutes = int((last - first).total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 1)}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def _move(start, end) -> str | None:
    try:
        first, last = float(start), float(end)
    except (TypeError, ValueError):
        return None
    if first <= 0 or last <= 0:
        return None
    change = (last - first) / first * 100.0
    return f"{change:+.1f}%"


def _word(bias) -> str:
    return {"bullish": "Bull", "bearish": "Bear", "neutral": "Flat"}.get(
        str(bias or "").lower(), str(bias or "?")
    )


def _intervals(entry: dict | None) -> list[dict]:
    return [i for i in ((entry or {}).get("intervals") or []) if isinstance(i, dict)]


def _scans(interval: dict) -> int:
    try:
        return max(1, int(interval.get("scans") or 1))
    except (TypeError, ValueError):
        return 1
