"""Durable duplicate-alert suppression.

:class:`app.safety.Cooldown` debounces a repeated alert for a few seconds, but it
lives in memory and dies with the process. TradingView re-sends an alert up to
three times whenever the webhook answers 5xx, so a redeploy (Railway's restart
policy is ``always``) landing between the first attempt and a retry used to open
the same position a second time.

An alert's own ``id`` is an idempotency key, so it is worth remembering on disk
— on the same volume as the dashboard settings, which is why the path is derived
from ``TKKBOT_CONFIG_PATH``.

Everything here fails open. A missing, full or read-only volume degrades to
in-memory suppression with one warning: losing duplicate protection for a
single boot is far better than refusing to trade.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Cap the file so an endless stream of ids cannot grow the volume without bound.
MAX_ENTRIES = 5000


class AlertDedupe:
    """Remembers alert ids for ``ttl_seconds``, in memory and (if possible) on disk."""

    def __init__(
        self,
        path: str | Path | None,
        ttl_seconds: int,
        *,
        clock=time.time,
    ) -> None:
        self.path = Path(path) if path else None
        self.ttl = max(0, int(ttl_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}
        self._loaded = False
        self._warned = False

    @property
    def persistent(self) -> bool:
        return self.path is not None

    def check(self, key: str) -> bool:
        """True if ``key`` is new (and is now recorded); False if it is a replay.

        Records on the way out, exactly like :class:`Cooldown`: the reservation
        happens *before* the order is placed, so a retry that arrives while the
        first attempt is still in flight cannot slip through.
        """
        if not key or self.ttl <= 0:
            return True
        now = self._clock()
        with self._lock:
            self._load()
            self._prune(now)
            last = self._seen.get(key)
            if last is not None and now - last < self.ttl:
                return False
            self._seen[key] = now
            self._save()
            return True

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        """Read the file once, dropping entries that have already expired."""
        if self._loaded:
            return
        self._loaded = True  # set first: a broken file must not be retried per alert
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            self._warn_once(f"cannot read {self.path} ({exc})")
            return
        if not isinstance(raw, dict):
            self._warn_once(f"{self.path} is not an object")
            return
        now = self._clock()
        for key, stamp in raw.items():
            if not isinstance(key, str):
                continue
            try:
                when = float(stamp)
            except (TypeError, ValueError):
                continue
            if now - when < self.ttl:
                self._seen[key] = when

    def _prune(self, now: float) -> None:
        for key in [k for k, t in self._seen.items() if now - t >= self.ttl]:
            del self._seen[key]
        overflow = len(self._seen) - MAX_ENTRIES
        if overflow > 0:
            oldest = sorted(self._seen.items(), key=lambda item: item[1])[:overflow]
            for key, _ in oldest:
                del self._seen[key]

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, tmp = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=".tkkbot_ids_"
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as fh:
                    json.dump(self._seen, fh, sort_keys=True)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError as exc:
            self._warn_once(f"cannot write {self.path} ({exc})")

    def _warn_once(self, detail: str) -> None:
        if self._warned:
            return
        self._warned = True
        logger.warning(
            "Alert ids are in-memory only: %s. A redeploy can let a replayed "
            "alert trade twice until this clears.", detail,
        )
