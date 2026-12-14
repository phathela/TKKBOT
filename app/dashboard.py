"""Dashboard: web UI + API for adjusting TKKBOT's live trading settings.

Serves the single-page front-end at ``/dashboard`` and JSON endpoints under
``/api/dashboard``. Every API route except login requires a session cookie
signed with the dashboard secret (``DASHBOARD_PASSWORD``, else
``WEBHOOK_SECRET``). Password/credentials are never returned by any route.
"""
import hashlib
import hmac
import json
import logging
import re
import time
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from scanner.config import ScanSettings, get_scan_settings
from scanner.dashboard_view import ScanDashboard
from scanner.trends import TrendStore

from .bybit_client import BybitClient, BybitError
from .chat import ChatStore, build_thread
from .config import Settings
from .runtime_config import ConfigError, RuntimeConfig
from .timeutil import describe as describe_timezone

logger = logging.getLogger(__name__)

_COOKIE = "tkkbot_session"
_COOKIE_TTL = 7 * 24 * 3600  # 7 days
_HTML = Path(__file__).resolve().parent / "static" / "dashboard.html"

# Bybit kline interval codes the chart will serve, with their axis labels.
_INTERVAL_LABELS = {
    "5": "5m",
    "15": "15m",
    "60": "1h",
    "240": "4h",
    "720": "12h",
    "D": "1d",
}
_KLINE_INTERVALS = frozenset(_INTERVAL_LABELS)


def _sign(secret: str, expiry: str) -> str:
    return hmac.new(secret.encode("utf-8"), expiry.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _make_session(secret: str) -> str:
    expiry = str(int(time.time()) + _COOKIE_TTL)
    return f"{expiry}.{_sign(secret, expiry)}"


def _valid_session(secret: str, value: str) -> bool:
    try:
        expiry, sig = value.rsplit(".", 1)
        int(expiry)  # must be numeric
    except (ValueError, AttributeError):
        return False
    expected = _sign(secret, expiry)
    if not hmac.compare_digest(sig, expected):
        return False
    return int(expiry) > time.time()


def create_dashboard_router(
    settings: Settings,
    client: BybitClient,
    runtime: RuntimeConfig,
    scan_settings: ScanSettings | None = None,
    alerts=None,
) -> APIRouter:
    secret = settings.dashboard_password or settings.webhook_secret
    router = APIRouter()
    # Read-only view of the market scanner. Its own routes need X-API-Key; this
    # one rides the session cookie so the browser never holds that key.
    scans = ScanDashboard(scan_settings)
    # Per-asset chat: derived trend rows plus the notes you write. Notes are the
    # only thing stored, so the thread can never drift from the scan page.
    scan_cfg = scan_settings or get_scan_settings()
    chat_store = ChatStore(settings.chat_file or None)

    def chat_symbols() -> list[str]:
        """Assets with a chat: the trend history, narrowed by CHAT_SYMBOLS."""
        wanted = settings.chat_symbol_set
        try:
            known = sorted(TrendStore(scan_cfg.trend_history_file()).load())
        except Exception:  # noqa: BLE001 — a chat list must not 500 the page
            known = []
        if wanted is not None:
            known = [symbol for symbol in known if symbol in wanted]
        return known or sorted(wanted or {"BTC"})

    def trend_entry(symbol: str) -> dict | None:
        try:
            return TrendStore(scan_cfg.trend_history_file()).load().get(symbol)
        except Exception:  # noqa: BLE001
            return None

    def require_session(request: Request) -> None:
        value = request.cookies.get(_COOKIE)
        if not value or not _valid_session(secret, value):
            raise HTTPException(status_code=401, detail="Not signed in")

    @router.get("/api/dashboard/chat", dependencies=[Depends(require_session)])
    def chat(symbol: str = "BTC", limit: int = 200):
        """One asset's thread: its trend rows and your notes, oldest first."""
        symbols = chat_symbols()
        chosen = (symbol or symbols[0]).strip().upper()
        if chosen not in symbols:
            raise HTTPException(
                status_code=400,
                detail=f"{chosen} has no chat. Monitored: {', '.join(symbols)}",
            )
        record = scans.latest_record() or {}
        messages = build_thread(
            chosen,
            trend_entry(chosen),
            chat_store.notes(chosen),
            settings.tz_name,
            _latest_price(record, chosen),
        )
        return {
            "symbol": chosen,
            "symbols": symbols,
            "messages": messages[-max(1, min(int(limit), 500)):],
            "persistent": chat_store.persistent,
        }

    @router.post("/api/dashboard/chat", dependencies=[Depends(require_session)])
    def post_chat(payload: dict = Body(...)):
        symbols = chat_symbols()
        chosen = str(payload.get("symbol") or "").strip().upper()
        if chosen not in symbols:
            raise HTTPException(
                status_code=400,
                detail=f"{chosen} has no chat. Monitored: {', '.join(symbols)}",
            )
        try:
            note = chat_store.post(chosen, str(payload.get("text") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "note": note, "persistent": chat_store.persistent}

    @router.get("/api/dashboard/chat/chart", dependencies=[Depends(require_session)])
    def chat_chart(symbol: str = "", interval: str = "60", limit: int = 200):
        """Candles for the chat chart, with the recorded trend intervals on top.

        The candles are Bybit public market data; the intervals are the same rows
        the thread lists, so the chart and the messages cannot disagree. A Bybit
        failure is reported in ``error`` with HTTP 200 rather than failing the
        request: the chart is decoration around a thread that still has to render.
        """
        symbols = chat_symbols()
        chosen = (symbol or symbols[0]).strip().upper()
        if chosen not in symbols:
            raise HTTPException(
                status_code=400,
                detail=f"{chosen} has no chat. Monitored: {', '.join(symbols)}",
            )
        pair = _pair_symbol(chosen)
        step = interval if interval in _KLINE_INTERVALS else "60"
        payload = {
            "chat_symbol": chosen,
            "symbol": pair,
            "interval": step,
            "interval_label": _INTERVAL_LABELS.get(step, f"{step}m"),
            "candles": [],
            "trends": _chart_trends(trend_entry(chosen)),
            "timezone": describe_timezone(settings.tz_name),
            "last": None,
            "error": None,
        }
        try:
            candles = client.get_klines(pair, step, max(20, min(int(limit), 400)))
        except BybitError as exc:
            payload["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 — chart failure must not break the page
            payload["error"] = f"{type(exc).__name__}: {exc}"
        else:
            if candles:
                payload["candles"] = candles
                payload["last"] = candles[-1]["c"]
            else:
                payload["error"] = f"Bybit returned no candles for {pair}"
        return payload


    @router.get("/dashboard")
    def page():
        if not _HTML.exists():
            raise HTTPException(status_code=404, detail="dashboard page missing")
        # Revalidate on every load. FileResponse sends an etag and a last-modified
        # but no Cache-Control, and given only those two a browser applies
        # *heuristic* freshness — about 10% of the file's age — so after a deploy
        # it will keep serving its cached copy for hours without ever asking the
        # server. That is how a shipped change still shows the old page.
        # "no-cache" (not "no-store") still permits a 304, so a normal load stays
        # a cheap round trip rather than a re-download of the whole file.
        return FileResponse(str(_HTML), media_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    @router.post("/dashboard/login")
    def login(request: Request, payload: dict = Body(...)):
        if not secret:
            raise HTTPException(
                status_code=503,
                detail="Dashboard not configured: no WEBHOOK_SECRET set",
            )
        password = str(payload.get("password") or "")
        if not hmac.compare_digest(password, secret):
            raise HTTPException(status_code=401, detail="Wrong password")
        response = JSONResponse({"ok": True})
        response.set_cookie(
            _COOKIE,
            _make_session(secret),
            max_age=_COOKIE_TTL,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )
        return response

    @router.post("/dashboard/logout")
    def logout(response: Response):
        response.delete_cookie(_COOKIE, path="/")
        return {"ok": True}

    @router.get("/api/dashboard/state", dependencies=[Depends(require_session)])
    def state():
        payload = runtime.to_dict()
        payload["testnet"] = settings.bybit_testnet
        payload["coin"] = "USDT"
        # Everything the browser formats (scan times, trend boundaries, alert
        # history) uses this zone, so the page and the log agree.
        payload["timezone"] = describe_timezone(settings.tz_name)
        # Why recent alerts were refused. TradingView only ever says "400 Bad
        # Request", so without this the reason is only in Railway's log.
        payload["last_alerts"] = alerts.recent(5) if alerts is not None else []

        # Live account data fails soft: the tunables above still render even if
        # Bybit is unreachable, and the UI shows a clear "unavailable" banner.
        payload["live_status"] = "error"
        payload["live_error"] = None
        payload["wallet_balance"] = None
        payload["positions"] = []
        try:
            allowed = set(runtime.allowed)
            payload["wallet_balance"] = client.get_balance("USDT")
            payload["positions"] = [
                p for p in client.get_all_positions() if p["symbol"] in allowed
            ]
            payload["live_status"] = "ok"
        except BybitError as e:
            payload["live_error"] = str(e)
        except Exception as e:  # noqa: BLE001
            logger.exception("Dashboard state: live reads failed")
            payload["live_error"] = f"{type(e).__name__}: {e}"
        return payload

    @router.get("/api/dashboard/opportunities", dependencies=[Depends(require_session)])
    def opportunities():
        """The latest market scan, read-only and informational.

        Fetched on its own cadence (not the 10 s state poll): four scans a day
        do not need that traffic, and the payload is much larger than the
        trading state. It is deliberately separate from ``/state`` for the same
        reason ``alert-template`` is — that poll runs every 10 s.
        """
        snapshot = scans.snapshot()
        # The scan renders before the state poll has necessarily landed, so the
        # zone travels with this payload too.
        snapshot["timezone"] = describe_timezone(settings.tz_name)
        return snapshot

    @router.post("/api/dashboard/config", dependencies=[Depends(require_session)])
    def update_config(payload: dict = Body(...)):
        try:
            return runtime.update(payload)
        except ConfigError as e:
            raise HTTPException(status_code=400, detail=e.message)

    @router.get("/api/dashboard/pairs", dependencies=[Depends(require_session)])
    def pairs(q: str = "", limit: int = 50):
        try:
            names = client.list_pairs(query=q, limit=limit)
        except BybitError as e:
            raise HTTPException(status_code=502, detail=str(e))
        return {"pairs": names}

    @router.get("/api/dashboard/alert-template", dependencies=[Depends(require_session)])
    def alert_template(request: Request, symbol: str = ""):
        """A ready-to-paste webhook URL and alert body for one pair.

        Deliberately *not* part of ``/api/dashboard/state``: that route is polled
        every 10s, and this response carries the webhook secret, so it is fetched
        only when the user asks for a specific pair.
        """
        symbol = symbol.strip().upper()
        if symbol not in runtime.allowed_symbol_set:
            raise HTTPException(status_code=400, detail=f"{symbol} is not an allowed pair")
        if not settings.webhook_secret:
            raise HTTPException(
                status_code=503,
                detail="No WEBHOOK_SECRET configured, so there is no alert to copy",
            )
        label = runtime.pair_label(symbol)
        qty = runtime.pair_qty(symbol)
        # Omit "qty" when the pair has none saved: the alert would fail rather
        # than fall back, and seeing that in the template is the point.
        body = {"secret": settings.webhook_secret, "symbol": symbol, "side": "buy"}
        if qty is not None:
            body["qty"] = qty
        return JSONResponse(
            {
                "symbol": symbol,
                "label": label,
                "qty": qty,
                "webhook_url": _webhook_url(request, settings),
                "payload_text": json.dumps(body, indent=2),
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/dashboard/close", dependencies=[Depends(require_session)])
    def close_position(payload: dict = Body(...)):
        symbol = str(payload.get("symbol") or "").upper()
        if symbol not in runtime.allowed_symbol_set:
            raise HTTPException(status_code=400, detail=f"{symbol} is not an allowed pair")
        try:
            return client.close_position(symbol, label=runtime.pair_label(symbol))
        except BybitError as e:
            logger.warning("Dashboard close failed for %s: %s", symbol, e)
            raise HTTPException(status_code=502, detail=str(e))

    return router


# Hosts that are never TLS-terminated in front of us: a local or LAN run keeps
# whatever scheme it was reached on.
_PRIVATE_HOST_RE = re.compile(
    r"^(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)"
)


def _webhook_url(request: Request, settings: Settings) -> str:
    """The public webhook URL to put in a TradingView alert.

    ``PUBLIC_BASE_URL`` wins, because the request-derived fallback is not
    dependable behind a proxy: uvicorn trusts ``X-Forwarded-*`` only from
    ``forwarded_allow_ips``, and outside that it resolves ``base_url`` to the
    container's own bind address (``http://0.0.0.0:8000/``). The Procfile passes
    ``--forwarded-allow-ips=*`` so the fallback works too; the setting remains
    the belt-and-braces for any other host.
    """
    base = (settings.public_base_url or "").strip().rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
        # A public host is TLS-terminated upstream, so an http:// base means the
        # proxy headers were dropped. Left as-is, that URL gets pasted into an
        # alert where the redirect to https can turn the POST into a GET.
        host = base.split("://", 1)[-1].split("/", 1)[0]
        if base.startswith("http://") and not _PRIVATE_HOST_RE.match(host):
            base = "https://" + base[len("http://"):]
    return f"{base}/webhook/tradingview"


def _pair_symbol(symbol: str) -> str:
    """The Bybit pair behind a chat symbol (the chat says ``BTC``, Bybit ``BTCUSDT``).

    TradingView writes perpetuals as ``BTCUSDT.P``; that suffix is not part of the
    instrument name, so it is dropped before the quote currency is appended.
    """
    base = symbol.split(".")[0].strip().upper()
    return base if base.endswith("USDT") else f"{base}USDT"


def _chart_trends(entry: dict | None) -> list[dict]:
    """Trend intervals in chart order, oldest first, for the price overlay.

    ``price`` is the price recorded at the interval's start — the level the chart
    marks where the band begins, so "Bear started here" is a number, not a guess.
    """
    rows = []
    for interval in (entry or {}).get("intervals") or []:
        if not isinstance(interval, dict):
            continue
        since = interval.get("since")
        if not since:
            continue
        rows.append(
            {
                "from": str(since),
                "to": str(interval["until"]) if interval.get("until") else None,
                "bias": str(interval.get("bias") or "flat"),
                "price": _positive_price(interval.get("price")),
            }
        )
    return rows


def _positive_price(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _latest_price(record: dict, symbol: str) -> float | None:
    """The price of ``symbol`` in the newest scan, for the open trend's move."""
    anchor = record.get("anchor") or {}
    rows = ([anchor] if anchor else []) + list(record.get("items") or [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("symbol") or "").strip().upper() != symbol:
            continue
        try:
            return float(row.get("price"))
        except (TypeError, ValueError):
            return None
    return None
