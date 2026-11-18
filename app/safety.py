"""Guardrails enforced before any order reaches Bybit."""
import hmac
import math
import threading
import time

from .config import Settings
from .signals import TradeSignal


class SafetyError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class Cooldown:
    """Per-key duplicate suppression, e.g. one trade per (symbol, side) per window.

    TradingView resends an alert up to 3 more times (after ~5s) whenever the
    webhook returns a 5xx. We set the cooldown *before* placing the order so any
    such retry is swallowed here instead of double-trading.
    """

    def __init__(self, seconds: int):
        self.seconds = seconds
        self._last: dict = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> bool:
        """True if allowed, False if ``key`` is still inside its cooldown window."""
        if self.seconds <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self.seconds:
                return False
            self._last[key] = now
            return True


def check_configuration(settings: Settings) -> None:
    """Fail closed: refuse to trade until the bot is actually configured."""
    if not settings.webhook_secret:
        raise SafetyError("WEBHOOK_SECRET is not configured", 503)
    if not settings.bybit_api_key or not settings.bybit_api_secret:
        raise SafetyError("Bybit API credentials are not configured", 503)


def validate_secret(secret: str, settings: Settings) -> None:
    if not secret or not hmac.compare_digest(secret, settings.webhook_secret):
        raise SafetyError("Unauthorized", 401)


def validate_trading_enabled(settings: Settings) -> None:
    """Refuse to trade while it is switched off — and say *which* switch.

    There are two ways trading ends up off: the environment forbids it
    (``TRADING_ENABLED=false``, which nothing can override) or the dashboard
    switch is off (one click away). Reporting the environment for both sent at
    least one reader to the wrong place, so the two cases are distinguished
    whenever the caller can tell us (``RuntimeConfig`` exposes
    ``env_trading_enabled``).
    """
    if settings.trading_enabled:
        return
    if hasattr(settings, "env_trading_enabled") and settings.env_trading_enabled:
        raise SafetyError(
            "Trading is switched off in the dashboard — turn it on to trade", 503
        )
    raise SafetyError(
        "Trading is locked off by TRADING_ENABLED=false in the environment", 503
    )


def validate_symbol(symbol: str, settings: Settings) -> None:
    if symbol not in settings.allowed_symbol_set:
        raise SafetyError(f"Symbol {symbol} is not in ALLOWED_SYMBOLS", 400)


def validate_leverage(leverage: int | None, settings: Settings) -> None:
    if leverage is not None and leverage > settings.max_leverage:
        raise SafetyError(
            f"Leverage {leverage}x exceeds MAX_LEVERAGE {settings.max_leverage}x", 400
        )


def validate_tp_sl_side(tp: float | None, sl: float | None, price: float, side: str) -> None:
    """TP/SL prices must sit on the correct side of the market for ``side``.

    Buy (long): take-profit above price, stop-loss below.
    Sell (short): take-profit below price, stop-loss above.

    Last guard against ever sending an inverted stop-loss (e.g. a long-style SL
    attached to a close/reversal order, or a short's SL placed below entry).
    """
    if tp is not None and (tp > price) != (side == "Buy"):
        raise SafetyError(
            f"takeProfit {tp} is on the wrong side for a {side} order at price {price}", 400
        )
    if sl is not None and (sl > price) != (side == "Sell"):
        raise SafetyError(
            f"stopLoss {sl} is on the wrong side for a {side} order at price {price}", 400
        )


def minimum_viable_qty(lot, price: float | None) -> float | None:
    """The smallest quantity Bybit will accept for this pair, or ``None``.

    Two exchange rules interact and neither is expressible as a plain qty cap:
    ``minOrderQty`` (a floor in base units) and ``minNotionalValue`` (a floor in
    dollars). On a cheap token the notional floor is the binding one — IRYSUSDT
    at $0.017 needs ~300 units just to reach $5 — which is why a base-unit cap
    like the old ``MAX_QTY_PER_ORDER=100`` made such pairs untradable.
    """
    if lot is None or price is None or price <= 0:
        return None
    step = getattr(lot, "qty_step", 0.0) or 0.0
    floor = getattr(lot, "min_qty", 0.0) or 0.0
    min_notional = getattr(lot, "min_notional", None)
    if min_notional:
        needed = min_notional / price
        if step > 0:
            needed = math.ceil(needed / step - 1e-9) * step
        floor = max(floor, needed)
    return floor or None


def validate_qty(
    qty: float | None,
    price: float | None,
    settings: Settings,
    *,
    lot=None,
    symbol: str = "",
) -> None:
    """Size guardrails: notional first, then the optional unit cap.

    ``MAX_QTY_PER_ORDER`` is a base-unit cap and is **skipped when it is 0**.
    That is the default, because a unit ceiling cannot be meaningful across
    assets of different price scales; ``MAX_NOTIONAL_USD`` is the guardrail that
    works. The exchange's own floors are checked last so a size that Bybit would
    reject is refused here with a message naming the smallest valid size
    instead of arriving as an opaque 400 from a quantity cap.
    """
    if qty is None:
        return
    if qty <= 0:
        raise SafetyError("'qty' must be positive", 400)

    cap = float(getattr(settings, "max_qty_per_order", 0.0) or 0.0)
    if cap > 0 and qty > cap:
        raise SafetyError(
            f"Qty {_qty(qty)} exceeds MAX_QTY_PER_ORDER {_qty(cap)} "
            "(set MAX_QTY_PER_ORDER=0 to let MAX_NOTIONAL_USD size trades)",
            400,
        )

    if price is None or price <= 0:
        return
    notional = qty * price
    if notional > settings.max_notional_usd:
        raise SafetyError(
            f"Notional ${notional:,.2f} exceeds MAX_NOTIONAL_USD "
            f"${settings.max_notional_usd:,.2f}",
            400,
        )

    if lot is None:
        return
    name = symbol or "this pair"
    min_qty = getattr(lot, "min_qty", 0.0) or 0.0
    if min_qty and qty < min_qty:
        raise SafetyError(
            f"Qty {_qty(qty)} is below Bybit's minimum order quantity "
            f"{_qty(min_qty)} for {name}",
            400,
        )
    min_notional = getattr(lot, "min_notional", None)
    if min_notional and notional < min_notional:
        viable = minimum_viable_qty(lot, price)
        hint = f"; the smallest valid qty is {_qty(viable)}" if viable else ""
        raise SafetyError(
            f"Qty {_qty(qty)} is ${notional:,.2f} notional, below Bybit's "
            f"${min_notional:,.2f} minimum for {name}{hint}",
            400,
        )


def _qty(value: float) -> str:
    """Format a quantity without a spurious trailing ``.0``."""
    return f"{float(value):g}"

