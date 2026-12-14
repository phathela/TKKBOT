"""TKKBOT — TradingView alert webhook that trades USDT perps on Bybit."""
import json
import logging
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from . import safety, signals
from .alert_log import AlertLog
from .bybit_client import BybitClient, BybitError
from .config import Settings, get_settings
from .dashboard import create_dashboard_router
from .dedupe import AlertDedupe
from .logger import setup_logging
from .runtime_config import RuntimeConfig
from .safety import Cooldown, SafetyError
from .timeutil import describe as describe_timezone, iso_local
from scanner.api import create_opportunities_router
from scanner.config import ScanSettings
from scanner.scheduler import start_if_enabled

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    client: BybitClient | None = None,
    runtime: RuntimeConfig | None = None,
    scan_settings: ScanSettings | None = None,
) -> FastAPI:
    """Application factory. ``client``/``runtime`` are injectable so tests can mock them."""
    settings = settings or get_settings()
    setup_logging(settings.log_level, settings.tz_name)
    client = client or BybitClient(settings)
    cooldown = Cooldown(settings.cooldown_seconds)
    runtime = runtime or RuntimeConfig(settings, client=client)
    dedupe = AlertDedupe(settings.dedupe_path, settings.alert_dedupe_seconds)
    # Why the last alerts were refused, so the reason is visible in the dashboard
    # rather than only in Railway's log ("400 Bad Request" says nothing).
    alerts = AlertLog()
    _log_guardrails(settings, dedupe)

    app = FastAPI(title="TKKBOT", version="1.7.0")

    @app.get("/")
    def root():
        return {"status": "ok", "service": "TKKBOT", "dashboard": "/dashboard"}

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "trading_enabled": runtime.trading_enabled,
            "testnet": settings.bybit_testnet,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/status")
    def status():
        return {
            "status": "ok",
            "testnet": settings.bybit_testnet,
            "trading_enabled": runtime.trading_enabled,
            "trading_locked": not runtime.env_trading_enabled,
            "allowed_symbols": sorted(runtime.allowed),
            "max_qty_per_order": settings.max_qty_per_order,
            "max_notional_usd": settings.max_notional_usd,
            "max_leverage": runtime.max_leverage,
            "leverage": runtime.leverage,
            "sl_percent": runtime.sl_percent,
            "tp_percent": runtime.tp_percent,
            "margin_percent": runtime.margin_percent,
            "cooldown_seconds": settings.cooldown_seconds,
            "alert_dedupe_seconds": settings.alert_dedupe_seconds,
            "alert_ids_persistent": dedupe.persistent,
            # The newest webhook outcome. TradingView hides the response body, so
            # this is the one place the reason for a refusal is readable without
            # touching Railway's log. Truncated, and never carries the secret.
            "last_alert": _last_alert(alerts),
            "version": app.version,
            # Stored values stay UTC; these two are the same instant rendered the
            # way the operator reads a clock (SAST by default).
            "timezone": describe_timezone(settings.tz_name),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "timestamp_local": iso_local(tz_name=settings.tz_name),
        }

    app.include_router(
        create_dashboard_router(
            settings,
            client,
            runtime,
            scan_settings=scan_settings,
            alerts=alerts,
        )
    )
    # Market scanner: read-only, informational, and entirely outside the
    # trading path. Keyed separately (X-API-Key) from the dashboard.
    app.include_router(create_opportunities_router())
    # No-op unless SCAN_SCHEDULER_ENABLED=true; a Railway cron is preferred.
    start_if_enabled()

    @app.post("/webhook/tradingview")
    async def tradingview_webhook(request: Request):
        raw = (await request.body()).decode("utf-8", errors="replace")
        try:
            # Sync client code runs in a worker thread so the event loop stays free.
            response = await run_in_threadpool(
                _handle_webhook, raw, settings, client, runtime, cooldown, dedupe
            )
        except SafetyError as e:
            logger.warning("Rejected alert: %s", e.message)
            alerts.record(status=e.status_code, message=e.message)
            return JSONResponse({"error": e.message}, status_code=e.status_code)
        except BybitError as e:
            logger.error("Bybit error: %s", e)
            alerts.record(status=502, message=str(e))
            return JSONResponse({"error": str(e)}, status_code=502)
        except signals.SignalError as e:
            message = signals.redact_secret(e.message, settings.webhook_secret)
            logger.warning("Bad payload: %s", message)
            alerts.record(status=400, message=message)
            return JSONResponse({"error": e.message}, status_code=400)
        except Exception as e:  # noqa: BLE001
            logger.exception("Unexpected error handling webhook")
            alerts.record(status=500, message=f"{type(e).__name__}: {e}")
            return JSONResponse({"error": "Internal error"}, status_code=500)
        _record_outcome(alerts, response)
        return response

    return app


def _last_alert(alerts: AlertLog) -> dict | None:
    """The newest outcome, trimmed — for ``/status`` and for debugging."""
    records = alerts.recent(1)
    if not records:
        return None
    record = dict(records[0])
    record["message"] = str(record.get("message") or "")[:240]
    return record


def _record_outcome(alerts: AlertLog, response: JSONResponse) -> None:
    """Copy an accepted/hold/suppressed outcome into the dashboard's alert log."""
    try:
        body = json.loads(response.body)
    except (TypeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    reason = str(body.get("reason") or "")
    action = str(body.get("action") or reason or "")
    if body.get("accepted") is False:
        message = f"suppressed — {reason}" if reason else "suppressed"
    elif action == "hold":
        message = f"already {body.get('side') or ''} — holding, nothing sent".strip()
    else:
        message = ""
    alerts.record(
        status=response.status_code,
        message=message,
        action=action,
        symbol=str(body.get("symbol") or ""),
        side=str(body.get("side") or ""),
        qty=body.get("qty"),
        qty_source=str(body.get("qty_source") or ""),
        label=str(body.get("label") or ""),
    )


def _log_guardrails(settings: Settings, dedupe: AlertDedupe) -> None:
    """Say which guardrails are actually armed — silence here has bitten before.

    A base-unit cap is invisible until it rejects an order, and a 100-unit cap
    quietly makes every cheap pair untradable, so it is announced at boot.
    """
    cap = float(getattr(settings, "max_qty_per_order", 0.0) or 0.0)
    if cap > 0:
        logger.warning(
            "MAX_QTY_PER_ORDER=%s base units is in force. Base units are not "
            "comparable across assets: a low-priced pair can need thousands of "
            "units to reach Bybit's minimum notional, and will be refused. "
            "Set MAX_QTY_PER_ORDER=0 to size by MAX_NOTIONAL_USD ($%s) alone.",
            f"{cap:g}", f"{settings.max_notional_usd:,.0f}",
        )
    else:
        logger.info(
            "Size guardrail: MAX_NOTIONAL_USD=$%s (no base-unit cap)",
            f"{settings.max_notional_usd:,.0f}",
        )
    logger.info(
        "Duplicate suppression: %ss in-memory debounce, alert ids remembered for %ss%s",
        settings.cooldown_seconds,
        settings.alert_dedupe_seconds,
        f" in {dedupe.path}" if dedupe.persistent else " (in memory only — no volume configured)",
    )
    if not settings.dedupe_path:
        logger.warning(
            "TKKBOT_CONFIG_PATH (or TKKBOT_ALERT_IDS_PATH) is unset, so a replayed "
            "alert can trade twice across a redeploy. Point it at a Railway volume."
        )


def _handle_webhook(
    raw: str,
    settings: Settings,
    client: BybitClient,
    runtime: RuntimeConfig,
    cooldown: Cooldown,
    dedupe: AlertDedupe | None = None,
):
    """Parse, validate, guardrail and execute one TradingView alert."""
    # Never log the payload verbatim: it carries the webhook secret, which is the
    # key that authorises live trades.
    logger.info("Webhook received: %s", signals.redact_secret(raw, settings.webhook_secret))

    data = signals.parse_payload(raw)
    signal = signals.build_signal(data, settings)

    safety.check_configuration(settings)
    safety.validate_secret(signal.secret, settings)
    safety.validate_trading_enabled(runtime)
    safety.validate_symbol(signal.symbol, runtime)

    # The pair's short name: identifies this pair's orders on Bybit and in the
    # logs. Read once, so a dashboard edit mid-alert cannot split one trade's
    # two legs across two different labels.
    label = runtime.pair_label(signal.symbol)

    # The dashboard is authoritative for leverage; ignore whatever the alert says
    # (their alerts carry "leverage": 5, which would otherwise defeat the dashboard).
    if signal.leverage is not None and signal.leverage != runtime.leverage:
        logger.info(
            "Ignoring alert leverage %sx — dashboard controls leverage (%sx)",
            signal.leverage, runtime.leverage,
        )
    leverage = runtime.leverage

    # Set the cooldown BEFORE any Bybit call: a TradingView retry (on 5xx) is
    # then swallowed here instead of double-trading.
    cooldown_key = signal.source_id or f"{signal.symbol}:{signal.side}"
    if not cooldown.check(cooldown_key):
        logger.info("Suppressed duplicate alert: %s", cooldown_key)
        return JSONResponse({"accepted": False, "reason": "cooldown"}, status_code=200)

    # The cooldown above lives in memory, so it dies with the process. An alert
    # carrying an explicit id also gets the durable check, which is what stops a
    # retry from re-trading when a redeploy lands between the first attempt and
    # TradingView's retry. Alerts without an id keep the old behaviour.
    if dedupe is not None and signal.source_id and not dedupe.check(signal.source_id):
        logger.info(
            "Suppressed replayed alert id %s (already traded within %ss)",
            signal.source_id, settings.alert_dedupe_seconds,
        )
        return JSONResponse(
            {"accepted": False, "reason": "duplicate id"}, status_code=200
        )

    if signal.is_close:
        # A close always means flat. The per-pair saved quantity must NOT apply
        # here: it would turn a full close into a partial one and strand the
        # remainder of the position.
        result = client.close_position(signal.symbol, qty=signal.qty, label=label)
        logger.info("Close executed: %s label=%s -> %s", signal.symbol, label, result)
        return JSONResponse(
            {
                "accepted": True,
                "action": "close",
                "symbol": signal.symbol,
                "label": label,
                "result": result,
            },
            status_code=200,
        )

    # Directional alert: force the position to MATCH the signal side, so the bot
    # is always in the market — long on "buy", short on "sell". If an opposite
    # position is open we close it (reduce-only) and open the target side; a
    # same-direction alert while already positioned is a hold (no double).
    position = client.get_position(signal.symbol)
    target_side = "Buy" if signal.side == "buy" else "Sell"
    if position is not None:
        if position["side"] == target_side:
            logger.info(
                "Already %s %s (qty=%s, avg=%s) — holding on %s signal",
                position["side"], signal.symbol, position["size"],
                position["avg_price"], signal.side,
            )
            return JSONResponse(
                {
                    "accepted": True,
                    "action": "hold",
                    "symbol": signal.symbol,
                    "label": label,
                    "side": position["side"],
                    "reason": "already in this direction",
                },
                status_code=200,
            )

    # Everything the entry needs is resolved and validated *before* the reversal
    # close below. The close used to happen first, so any failure afterwards —
    # a quantity over a cap, an inverted stop-loss, a quantity below the lot
    # step — left the bot FLAT, breaking the always-in-the-market guarantee.
    # A bad alert is now refused with the existing position still open.
    price = client.get_price(signal.symbol)
    if price is None:
        raise BybitError(f"Could not fetch current price for {signal.symbol}")

    qty, qty_source = _resolve_qty(signal, runtime, client, price)

    # The exchange's own size rules (step, floors, market ceiling). Fetched once
    # and reused, so the number validated below is exactly the number sent.
    lot = client.get_lot_filter(signal.symbol)

    # Validate the rounded quantity — the number that will actually be sent — so
    # approval here cannot be undone by place_market_order's own rounding.
    qty = client.round_qty(signal.symbol, qty)
    if qty <= 0:
        raise SafetyError(
            f"Qty for {signal.symbol} rounds to zero at the lot step "
            f"({lot.qty_step:g})",
            400,
        )
    try:
        safety.validate_qty(qty, price, settings, lot=lot, symbol=signal.symbol)
    except SafetyError as e:
        # Say where the number came from. An alert that omits qty is sized from
        # the pair's saved setting, and the user has to know that to fix it.
        hint = _QTY_HINTS.get(qty_source)
        if hint is None:
            raise
        raise SafetyError(f"{e.message} (qty {qty} came from {hint})", e.status_code) from e

    tp, sl = client.compute_tp_sl(
        signal, price, tp_percent=runtime.tp_percent, sl_percent=runtime.sl_percent
    )
    safety.validate_tp_sl_side(tp, sl, price, target_side)

    # Applying leverage is itself an exchange call, and it can fail — a symbol
    # whose own maximum sits below the dashboard's setting, for instance. It is
    # done here, and not inside place_market_order, so that failure also lands
    # before the reversal close rather than after it. Bybit treats re-applying
    # the current leverage as success, so this is safe to repeat.
    client.set_leverage(signal.symbol, leverage)

    if position is not None:
        close_result = client.close_position(signal.symbol, label=label)
        logger.info(
            "Reversing %s -> %s on %s: closed %s",
            position["side"], target_side, signal.symbol, close_result,
        )

    # leverage=None: already applied above.
    result = client.place_market_order(
        signal.symbol, target_side, qty, leverage=None, tp=tp, sl=sl, label=label
    )

    logger.info("Entry executed: %s %s %s tp=%s sl=%s label=%s qty_source=%s -> %s",
                signal.symbol, target_side, qty, tp, sl, label, qty_source, result)
    return JSONResponse(
        {
            "accepted": True,
            "action": "entry",
            "symbol": signal.symbol,
            "label": label,
            "side": target_side,
            "qty": qty,
            "qty_source": qty_source,
            "leverage": leverage,
            "tp": tp,
            "sl": sl,
            "result": result,
        },
        status_code=200,
    )


# Appended to a guardrail failure so the user can tell an alert's own qty from
# the one this pair remembers.
_QTY_HINTS = {
    "pair_saved": "this pair's saved quantity — change it in the dashboard",
    "auto": "auto-sizing from the wallet balance",
}


def _resolve_qty(
    signal: signals.TradeSignal, runtime: RuntimeConfig, client: BybitClient, price: float
) -> tuple[float, str]:
    """Resolve the entry quantity, and say where it came from.

    Precedence: the alert's own ``qty``, else the pair's saved quantity, else
    auto-size from the wallet. The middle step is what makes several pairs
    possible at once — auto-size commits ``margin_percent`` of the *whole*
    wallet on every alert, so a second pair drawing on the same balance is
    rejected by Bybit for insufficient margin.
    """
    if signal.qty is not None:
        return signal.qty, "alert"

    saved = runtime.pair_qty(signal.symbol)
    if saved is not None:
        logger.info("No qty in alert; using the saved qty %s for %s", saved, signal.symbol)
        return saved, "pair_saved"

    balance = client.get_balance()
    # 0.0 is now a real answer (the wallet is empty) rather than a swallowed API
    # failure, so say exactly that instead of letting a zero-sized order fail as
    # "qty rounds to zero at the lot step", which points at the wrong thing.
    if balance <= 0:
        raise SafetyError(
            "Wallet balance for USDT is $0.00, so auto-sizing has nothing to size "
            "from. Move USDT into the Bybit Unified Trading Account, or save a qty "
            f"for {signal.symbol} in the dashboard — a saved qty skips auto-sizing "
            "entirely.",
            400,
        )
    margin = balance * runtime.margin_percent  # e.g. 90% of wallet balance
    qty = (margin * runtime.leverage) / price
    logger.info(
        "Auto-sized qty %s for %s (margin=$%s = %.0f%% of balance $%s, %sx, price=%s)",
        qty, signal.symbol, margin, runtime.margin_percent * 100,
        balance, runtime.leverage, price,
    )
    return qty, "auto"


settings = get_settings()
app = create_app(settings)
