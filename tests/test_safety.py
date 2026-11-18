from unittest import mock

import pytest

from conftest import make_settings
from app.bybit_client import LotFilter
from app.safety import (
    Cooldown,
    SafetyError,
    check_configuration,
    minimum_viable_qty,
    validate_leverage,
    validate_qty,
    validate_secret,
    validate_symbol,
    validate_tp_sl_side,
    validate_trading_enabled,
)


def test_secret_match_passes():
    validate_secret("abc", make_settings(webhook_secret="abc"))


def test_secret_mismatch_returns_401():
    with pytest.raises(SafetyError) as exc_info:
        validate_secret("wrong", make_settings(webhook_secret="abc"))
    assert exc_info.value.status_code == 401


def test_symbol_allowed_passes():
    validate_symbol("BTCUSDT", make_settings(allowed_symbols="BTCUSDT,ETHUSDT"))


def test_symbol_not_allowed_returns_400():
    with pytest.raises(SafetyError) as exc_info:
        validate_symbol("DOGEUSDT", make_settings(allowed_symbols="BTCUSDT"))
    assert exc_info.value.status_code == 400


def test_qty_within_caps_passes():
    validate_qty(0.001, 70000.0, make_settings())


def test_qty_over_cap_rejected():
    with pytest.raises(SafetyError):
        validate_qty(5.0, 70000.0, make_settings(max_qty_per_order=1.0))


def test_notional_over_cap_rejected():
    with pytest.raises(SafetyError):
        validate_qty(0.02, 70000.0, make_settings(max_notional_usd=1000.0))  # 1400 > 1000


def test_leverage_over_cap_rejected():
    with pytest.raises(SafetyError):
        validate_leverage(10, make_settings(max_leverage=5))


def test_trading_disabled_rejected():
    with pytest.raises(SafetyError) as exc_info:
        validate_trading_enabled(make_settings(trading_enabled=False))
    assert exc_info.value.status_code == 503


def test_the_two_reasons_trading_is_off_are_reported_differently():
    """Saying "TRADING_ENABLED=false" for a dashboard switch sends you to the
    wrong place: one is a dashboard click, the other a redeploy."""

    class Runtime:
        """Duck-typed like RuntimeConfig, which exposes env_trading_enabled."""

        def __init__(self, enabled, env_enabled):
            self.trading_enabled = enabled
            self.env_trading_enabled = env_enabled

    with pytest.raises(SafetyError) as exc_info:
        validate_trading_enabled(Runtime(enabled=False, env_enabled=True))
    assert "dashboard" in exc_info.value.message
    assert "TRADING_ENABLED" not in exc_info.value.message

    with pytest.raises(SafetyError) as exc_info:
        validate_trading_enabled(Runtime(enabled=False, env_enabled=False))
    assert "TRADING_ENABLED=false" in exc_info.value.message

    validate_trading_enabled(Runtime(enabled=True, env_enabled=True))



def test_configuration_missing_secret():
    with pytest.raises(SafetyError) as exc_info:
        check_configuration(make_settings(webhook_secret=""))
    assert exc_info.value.status_code == 503


def test_cooldown_blocks_repeat():
    cooldown = Cooldown(seconds=60)
    with mock.patch("app.safety.time.monotonic", side_effect=[100.0, 150.0]):
        assert cooldown.check("x") is True
        assert cooldown.check("x") is False  # 50s < 60s window


def test_cooldown_expires():
    cooldown = Cooldown(seconds=60)
    with mock.patch("app.safety.time.monotonic", side_effect=[100.0, 200.0]):
        assert cooldown.check("x") is True
        assert cooldown.check("x") is True  # 100s > 60s window


def test_cooldown_zero_disabled():
    cooldown = Cooldown(seconds=0)
    assert cooldown.check("x") is True
    assert cooldown.check("x") is True


def test_tp_sl_side_buy_long_is_valid():
    validate_tp_sl_side(tp=72000, sl=68000, price=70000, side="Buy")
    validate_tp_sl_side(tp=None, sl=68000, price=70000, side="Buy")
    validate_tp_sl_side(tp=72000, sl=None, price=70000, side="Buy")


def test_tp_sl_side_sell_short_is_valid():
    validate_tp_sl_side(tp=68000, sl=72000, price=70000, side="Sell")
    validate_tp_sl_side(tp=None, sl=72000, price=70000, side="Sell")


def test_long_style_sl_rejected_for_sell():
    with pytest.raises(SafetyError) as exc_info:
        validate_tp_sl_side(tp=None, sl=68000, price=70000, side="Sell")  # below price = wrong for short
    assert exc_info.value.status_code == 400


def test_long_style_tp_rejected_for_buy_below():
    with pytest.raises(SafetyError):
        validate_tp_sl_side(tp=68000, sl=None, price=70000, side="Buy")  # tp below price = wrong for long


# ---- notional-first size guardrails ---------------------------------------
# Base units are not comparable across price scales, so the unit cap is opt-in
# and MAX_NOTIONAL_USD is the guardrail that always applies.

IRYS = LotFilter(qty_step=10, min_qty=10, min_notional=5)


def test_unit_cap_is_disabled_by_default():
    """0 = no unit ceiling: a cheap pair needs thousands of units to be worth $5."""
    validate_qty(21_080, 0.017075, make_settings())


def test_unit_cap_still_bites_when_explicitly_set():
    with pytest.raises(SafetyError) as exc_info:
        validate_qty(3_000, 0.017075, make_settings(max_qty_per_order=1_000))
    assert exc_info.value.status_code == 400
    assert "MAX_QTY_PER_ORDER" in exc_info.value.message


def test_notional_cap_applies_even_without_a_unit_cap():
    with pytest.raises(SafetyError) as exc_info:
        validate_qty(21_080, 0.017075, make_settings(max_notional_usd=100.0))
    assert "MAX_NOTIONAL_USD" in exc_info.value.message


def test_below_the_exchange_minimum_notional_names_a_viable_size():
    with pytest.raises(SafetyError) as exc_info:
        validate_qty(100, 0.017075, make_settings(), lot=IRYS, symbol="IRYSUSDT")
    message = exc_info.value.message
    assert "IRYSUSDT" in message
    assert "below Bybit's" in message
    assert "smallest valid qty is 300" in message  # $5 / $0.017075, up to step 10


def test_a_size_that_clears_the_exchange_minimum_notional_passes():
    validate_qty(300, 0.017075, make_settings(), lot=IRYS, symbol="IRYSUSDT")


def test_below_the_exchange_minimum_order_quantity_is_rejected():
    lot = LotFilter(qty_step=1, min_qty=10, min_notional=None)
    with pytest.raises(SafetyError) as exc_info:
        # price 1.0 keeps the notional small, so the unit floor is what trips
        validate_qty(5, 1.0, make_settings(), lot=lot, symbol="BTCUSDT")
    assert "minimum order quantity" in exc_info.value.message


def test_minimum_viable_qty_rounds_up_to_the_lot_step():
    assert minimum_viable_qty(IRYS, 0.017075) == 300
    assert minimum_viable_qty(None, 1.0) is None


def test_exchange_minimum_is_skipped_when_no_lot_data_is_available():
    """An injected fake client must not turn a valid size into a rejection."""
    validate_qty(0.001, 70000.0, make_settings())

