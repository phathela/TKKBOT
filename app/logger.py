"""Logging setup for TKKBOT.

Log lines are timestamped in the operator's zone (``TZ_NAME``) with its
abbreviation, because every other timestamp they read is. Railway stores stdout
verbatim and the container runs in UTC, so without this the log and the dashboard
would disagree by two hours and neither would say which was which.
"""
import logging
import sys
from datetime import datetime

from .timeutil import zone

# httpx logs every request URL at INFO — and several market-data providers take
# their API key as a query parameter (Twelve Data's ``apikey``, NewsAPI's
# ``apiKey``, CryptoPanic's ``auth_token``, Finnhub's legacy ``token``). Left at
# INFO, those keys are written to stdout and stored by Railway. Keep these
# loggers at WARNING so a URL can never carry a credential into the logs.
NOISY_HTTP_LOGGERS = ("httpx", "httpcore")

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


class ZonedFormatter(logging.Formatter):
    """``asctime`` in the configured zone, suffixed with its abbreviation."""

    def __init__(self, fmt: str = LOG_FORMAT, tz_name: str | None = None) -> None:
        super().__init__(fmt)
        self._tz = zone(tz_name)
        self._label = datetime.now(self._tz).strftime("%Z") or "UTC"

    def formatTime(self, record, datefmt=None):  # noqa: N802 - logging's name
        moment = datetime.fromtimestamp(record.created, tz=self._tz)
        return moment.strftime(datefmt or "%Y-%m-%d %H:%M:%S") + f" {self._label}"


def silence_http_clients() -> None:
    for name in NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_logging(level: str = "INFO", tz_name: str | None = None) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(ZonedFormatter(LOG_FORMAT, tz_name))
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[handler],
        force=True,
    )
    silence_http_clients()
