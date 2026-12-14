"""A read-only scanner snapshot for the trading dashboard.

The dashboard is session-authenticated; the scanner's own routes are keyed with
``X-API-Key``. This lets the one page show the scan without shipping
``OPPORTUNITIES_API_KEY`` to a browser. Read-only by construction: nothing here
can start a scan or place an order, and no provider key is ever included — the
payload carries rankings, source names and times only.
"""
from __future__ import annotations

import logging
import time as time_module
from datetime import datetime, timezone

from .config import ConfigError, ScanSettings, get_scan_settings
from .lock import ScanLock
from .scheduler import next_run_after
from .storage import ScanStore, open_store
from .trends import BACKFILL_DAYS, TrendStore, recent_changes, summarise

logger = logging.getLogger(__name__)

# How many recent runs the "recent scans" strip shows. Anything older than a
# day is not interesting on a dashboard that already shows the latest in full.
HISTORY_PREVIEW = 5


class ScanDashboard:
    """Lazily opens the scan store, so importing the app never touches disk."""

    def __init__(self, settings: ScanSettings | None = None) -> None:
        self._settings = settings
        self._store: ScanStore | None = None
        # One attempt per process: if the trend file cannot be written (a
        # read-only volume), re-reading the whole archive on every 60s poll would
        # be pure waste.
        self._seed_attempted = False

    def _scan_settings(self) -> ScanSettings:
        return self._settings or get_scan_settings()

    def _open_store(self, settings: ScanSettings) -> ScanStore:
        if self._store is None:
            self._store = open_store(settings.db_path(), settings.data_dir())
        return self._store

    def latest_record(self) -> dict | None:
        """The newest stored scan, or ``None``; a read failure is not an error."""
        try:
            return self._open_store(self._scan_settings()).latest()
        except Exception as exc:  # noqa: BLE001 — the caller renders without it
            logger.warning("Dashboard: scan store unreadable: %s", exc)
            return None

    def snapshot(self) -> dict:
        settings = self._scan_settings()
        snapshot: dict = {
            "configured": False,
            "missing": [],
            "config_error": None,
            "scheduler_enabled": settings.scan_scheduler_enabled,
            "scan_times_utc": [],
            "next_run": None,
            "scan_running": False,
            "storage_error": None,
            "latest": None,
            "history": [],
            # Per-symbol trend intervals: when the bias last changed, and the five
            # before it. Keyed by symbol, and only for symbols in the latest scan.
            "trends": {},
        }

        # Names only, never values.
        snapshot["missing"] = settings.missing_required()
        snapshot["configured"] = not snapshot["missing"]

        try:
            times = settings.scan_times()
        except ConfigError as exc:
            # A bad SCAN_TIMES_UTC costs the schedule, not the page.
            snapshot["config_error"] = str(exc)
        else:
            snapshot["scan_times_utc"] = [moment.strftime("%H:%M") for moment in times]
            snapshot["next_run"] = next_run_after(
                datetime.now(timezone.utc), times
            ).isoformat()

        try:
            store = self._open_store(settings)
            latest = store.latest()
            history = store.history(days=1)
        except Exception as exc:  # noqa: BLE001 — a read failure must not 500 the page
            logger.warning("Dashboard: scan store unreadable: %s", exc)
            snapshot["storage_error"] = f"{type(exc).__name__}: {exc}"
        else:
            snapshot["latest"] = latest
            snapshot["history"] = _preview(history)
            snapshot["trends"] = self._trends(settings, latest, store)

        snapshot["scan_running"] = _scan_running(settings)
        return snapshot

    # -- trend history -----------------------------------------------------

    def _trends(self, settings: ScanSettings, latest: dict | None, store) -> dict:
        """Current trend and the five behind it, for every symbol on the page."""
        if not latest:
            return {}
        symbols = _scan_symbols(latest)
        if not symbols:
            return {}
        trend_store = TrendStore(settings.trend_history_file())
        try:
            history = trend_store.load()
            if not history and not self._seed_attempted:
                self._seed_attempted = True
                history = self._seed_from_archive(settings, store, trend_store)
        except Exception as exc:  # noqa: BLE001 — a bad file must not 500 the page
            logger.warning("Dashboard: trend history unreadable: %s", exc)
            return {}

        trends: dict[str, dict] = {}
        for symbol in symbols:
            entry = history.get(symbol)
            summary = summarise(entry)
            if summary is None:
                continue
            summary["changes"] = recent_changes(entry)
            trends[symbol] = summary
        return trends

    def _seed_from_archive(self, settings: ScanSettings, store, trend_store) -> dict:
        """Build the trend file from scans stored before the feature existed.

        The trend file is a projection of the scan archive, so nothing is lost by
        deriving it — and it means the page shows real intervals immediately
        rather than starting blank on the next scan.
        """
        if store is None:
            return {}
        try:
            records = store.history(days=BACKFILL_DAYS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Dashboard: could not read the scan archive: %s", exc)
            return {}
        history, applied = trend_store.rebuild(records)
        if applied:
            logger.info("Seeded trend history from %d stored scan(s)", applied)
        return history


def _scan_symbols(latest: dict) -> list[str]:
    """The symbols the page shows: the BTC anchor first, then the ranked rows."""
    symbols: list[str] = []
    anchor = latest.get("anchor") or {}
    if anchor.get("symbol"):
        symbols.append(str(anchor["symbol"]).strip().upper())
    for item in latest.get("items") or []:
        symbol = str((item or {}).get("symbol") or "").strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    return symbols


def _scan_running(settings: ScanSettings) -> bool:
    """True while a scan holds its lock file (and the lock is not stale)."""
    lock = ScanLock(settings.data_dir() / "scan.lock")
    try:
        age = time_module.time() - lock.path.stat().st_mtime
    except OSError:
        return False
    return age <= lock.stale_after_seconds


def _preview(history: list[dict]) -> list[dict]:
    """Just enough of each run for the strip; the full payloads stay server-side."""
    runs: list[dict] = []
    for record in history[:HISTORY_PREVIEW]:
        items = record.get("items") or []
        runs.append(
            {
                "run_id": record.get("run_id"),
                "created_at": record.get("created_at"),
                "llm_fallback": bool(record.get("llm_fallback")),
                "dry_run": bool(record.get("dry_run")),
                "pick_count": len(items),
                "top": items[0].get("symbol") if items else None,
                "new_symbols": record.get("new_symbols") or [],
            }
        )
    return runs
