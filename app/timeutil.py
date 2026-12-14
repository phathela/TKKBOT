"""One place that decides how a timestamp is shown to a human.

Everything TKKBOT stores stays **UTC**: an ISO instant with an offset is
unambiguous, survives a redeploy, and compares correctly across services. What
the operator reads should be their own clock, so the conversion happens here —
at the edge, once — rather than in scattered ``strftime`` calls that each have to
remember the zone.

``TZ_NAME`` picks the zone and defaults to ``Africa/Johannesburg`` (SAST, UTC+2
all year, no daylight saving). An unknown name falls back to UTC with a warning
instead of failing the boot: a typo in an environment variable must not take the
bot down.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_TZ = "Africa/Johannesburg"
FALLBACK_TZ = timezone.utc


def zone(name: str | None):
    """The configured zone, or UTC when the name is unusable."""
    candidate = (name or "").strip() or DEFAULT_TZ
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        logger.warning(
            "TZ_NAME=%r is not a known timezone; showing times in UTC", candidate
        )
        return FALLBACK_TZ


def label(tz) -> str:
    """The zone's own abbreviation — ``SAST``, or ``UTC`` for the fallback."""
    try:
        return datetime.now(tz).strftime("%Z") or "UTC"
    except (ValueError, OSError):  # pragma: no cover - defensive
        return "UTC"


def parse(iso: str | None) -> datetime | None:
    """Parse a stored ISO instant; a naive value is read as UTC."""
    raw = str(iso or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def stamp(iso: str | None, tz_name: str | None = None) -> str:
    """``2026-12-11T12:00:00+00:00`` → ``11.12.2026 14:00 SAST``."""
    tz = zone(tz_name)
    moment = parse(iso)
    if moment is None:
        return str(iso or "—")
    return f"{moment.astimezone(tz).strftime('%d.%m.%Y %H:%M')} {label(tz)}"


def clock(iso: str | None, tz_name: str | None = None) -> str:
    """``…T12:00:00+00:00`` → ``14:00 SAST``."""
    tz = zone(tz_name)
    moment = parse(iso)
    if moment is None:
        return str(iso or "—")
    return f"{moment.astimezone(tz).strftime('%H:%M')} {label(tz)}"


def iso_local(iso: str | None = None, tz_name: str | None = None) -> str:
    """The same instant rendered with the local offset, for machine consumers."""
    tz = zone(tz_name)
    moment = parse(iso) or datetime.now(timezone.utc)
    return moment.astimezone(tz).replace(microsecond=0).isoformat()


def describe(tz_name: str | None = None) -> dict:
    """What a browser needs to format its own ISO timestamps the same way."""
    tz = zone(tz_name)
    offset = datetime.now(tz).utcoffset()
    return {
        "name": str(getattr(tz, "key", None) or "UTC"),
        "label": label(tz),
        "offset_minutes": int(offset.total_seconds() // 60) if offset else 0,
    }
