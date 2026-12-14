"""The Telegram message: direction flips come first, and are dated."""
from scanner.notifier import build_message
from scanner.schemas import AnchorItem, RankedItem, ScanResult


def result():
    return ScanResult(
        run_id="r1",
        created_at="2026-12-11T12:00:00+00:00",
        market_open=True,
        items=[
            RankedItem(
                rank=1, asset_type="stock", symbol="AMD", price=100.0,
                direction_bias="bullish", confidence=60, thesis="Up on the day.",
            )
        ],
        anchor=AnchorItem(
            asset_type="crypto", symbol="BTC", name="Bitcoin", price=1.0,
            direction_bias="bearish", confidence=50, thesis="Below the range high.",
        ),
    )


def change(symbol, old, new, at="2026-12-11T12:00:00+00:00"):
    return {"symbol": symbol, "from": old, "to": new, "at": at}


def test_a_trend_change_is_dated_and_sits_above_the_rankings():
    text = build_message(result(), trend_changes=[change("AMD", "bearish", "bullish")])
    assert "Trend changes" in text
    # 12:00 UTC is 14:00 in the default display zone, and it says so.
    assert "AMD: Bear → Bull at 11.12.2026 14:00 SAST" in text
    # Above the ranked list: a flip is the line that changes what you do.
    assert text.index("Trend changes") < text.index("1. AMD")


def test_the_header_is_dated_in_the_display_zone():
    text = build_message(result())
    assert "TKKBOT opportunities — 11.12.2026 14:00 SAST" in text


def test_the_zone_can_be_set_back_to_utc():
    text = build_message(
        result(), trend_changes=[change("BTC", "bullish", "bearish")], tz_name="UTC"
    )
    assert "at 11.12.2026 12:00 UTC" in text


def test_btc_is_listed_before_the_other_symbols():
    text = build_message(
        result(),
        trend_changes=[
            change("AMD", "bullish", "bearish"),
            change("BTC", "bearish", "bullish"),
        ],
    )
    body = text.split("Trend changes", 1)[1]
    assert body.index("BTC:") < body.index("AMD:")


def test_no_changes_means_no_section():
    assert "Trend changes" not in build_message(result())
    assert "Trend changes" not in build_message(result(), trend_changes=[])


def test_the_disclaimer_stays_last():
    text = build_message(result(), trend_changes=[change("BTC", "bullish", "bearish")])
    assert text.rstrip().endswith("informational only.")


def test_an_unparseable_timestamp_is_shown_as_given():
    text = build_message(result(), trend_changes=[change("BTC", "bullish", "bearish", "whenever")])
    assert "whenever" in text


def test_many_changes_are_capped_so_the_message_stays_readable():
    changes = [change(f"SYM{i}", "bullish", "bearish") for i in range(20)]
    text = build_message(result(), trend_changes=changes)
    assert text.count("at 11.12.2026 14:00 SAST") == 10
