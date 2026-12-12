"""Trend history: when a bias changed, and the five trends behind it."""
import json

import pytest

from conftest import make_scan_settings
from scanner.schemas import AnchorItem, RankedItem, ScanResult
from scanner.trends import (
    MAX_INTERVALS,
    PREVIOUS,
    TrendStore,
    changes_at,
    observations_from_record,
    recent_changes,
    replay,
    summarise,
    update,
)


def obs(symbol, bias, confidence=60, price=1.0):
    return {"symbol": symbol, "bias": bias, "confidence": confidence, "price": price}


def test_first_sighting_opens_a_trend_and_is_not_a_change():
    history = update({}, [obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    summary = summarise(history["BTC"])
    assert summary["current"]["bias"] == "bullish"
    assert summary["current"]["since"] == "2026-12-01T10:00:00+00:00"
    assert summary["current"]["open"] is True
    # Nothing has *changed* yet: there is no earlier trend to have left.
    assert summary["changed_at"] is None
    assert summary["previous"] == []


def test_a_repeated_bias_extends_the_trend_instead_of_restarting_it():
    history = update({}, [obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    history = update(history, [obs("BTC", "bullish")], "2026-12-01T16:00:00+00:00")

    current = summarise(history["BTC"])["current"]
    assert current["since"] == "2026-12-01T10:00:00+00:00"  # the start did not move
    assert current["scans"] == 2
    assert current["last_seen"] == "2026-12-01T16:00:00+00:00"
    assert summarise(history["BTC"])["changed_at"] is None


def test_a_changed_bias_stamps_the_boundary_and_keeps_what_came_before():
    """The whole feature: "BTC turned Bear 11.12.2026 12:00, after Bull"."""
    history = update({}, [obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    history = update(history, [obs("BTC", "bearish")], "2026-12-11T12:00:00+00:00")

    summary = summarise(history["BTC"])
    assert summary["current"]["bias"] == "bearish"
    assert summary["changed_at"] == "2026-12-11T12:00:00+00:00"
    assert summary["previous"] == [
        {
            "bias": "bullish",
            "from": "2026-12-01T10:00:00+00:00",
            "to": "2026-12-11T12:00:00+00:00",
            "scans": 1,
        }
    ]


def test_changes_are_reported_newest_first():
    history = {}
    for at, bias in [
        ("2026-12-01T10:00:00+00:00", "bullish"),
        ("2026-12-05T10:00:00+00:00", "bearish"),
        ("2026-12-09T10:00:00+00:00", "neutral"),
    ]:
        history = update(history, [obs("BTC", bias)], at)

    events = recent_changes(history["BTC"])
    assert [e["at"] for e in events] == [
        "2026-12-09T10:00:00+00:00",
        "2026-12-05T10:00:00+00:00",
    ]
    assert events[0]["from"] == "bearish"
    assert events[0]["symbol_bias"] == "neutral"


def test_only_the_five_most_recent_previous_trends_are_returned():
    history = {}
    biases = ["bullish", "bearish", "neutral"] * 4  # 12 intervals, none adjacent-equal
    for index, bias in enumerate(biases):
        history = update(
            history, [obs("BTC", bias)], f"2026-12-{index + 1:02d}T10:00:00+00:00"
        )

    summary = summarise(history["BTC"])
    assert len(summary["previous"]) == PREVIOUS
    # Newest first: the last closed interval ended at the final scan, and the
    # fifth one back ended four scans before that.
    assert summary["previous"][0]["to"] == f"2026-12-{len(biases):02d}T10:00:00+00:00"
    assert summary["previous"][-1]["to"] == "2026-12-08T10:00:00+00:00"


def test_the_interval_list_is_capped():
    history = {}
    for index in range(MAX_INTERVALS + 8):
        bias = "bullish" if index % 2 == 0 else "bearish"
        history = update(
            history, [obs("BTC", bias)], f"2026-11-{index + 1:02d}T00:00:00+00:00"
        )
    assert len(history["BTC"]["intervals"]) == MAX_INTERVALS
    # The newest interval is never the one dropped.
    assert history["BTC"]["intervals"][-1]["until"] is None


def test_symbols_are_tracked_independently():
    history = update(
        {},
        [obs("BTC", "bullish"), obs("AMD", "bearish")],
        "2026-12-01T10:00:00+00:00",
    )
    assert set(history) == {"BTC", "AMD"}
    assert summarise(history["AMD"])["current"]["bias"] == "bearish"
    assert summarise(history["BTC"])["previous"] == []


def test_an_unknown_bias_is_ignored():
    assert update({}, [obs("BTC", "sideways")], "2026-12-01T10:00:00+00:00") == {}


def test_summarise_of_nothing_is_none():
    assert summarise(None) is None
    assert summarise({}) is None


def test_update_does_not_mutate_the_history_it_was_given():
    history = update({}, [obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    before = json.dumps(history, sort_keys=True)
    update(history, [obs("BTC", "bearish")], "2026-12-11T12:00:00+00:00")
    assert json.dumps(history, sort_keys=True) == before


# ---- the file behind it ----------------------------------------------------


def test_history_round_trips_through_the_file(tmp_path):
    path = tmp_path / "trend_history.json"
    TrendStore(path).record([obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")

    summary = summarise(TrendStore(path).load()["BTC"])
    assert summary["current"]["bias"] == "bullish"
    assert summary["current"]["since"] == "2026-12-01T10:00:00+00:00"


def test_a_corrupt_history_file_starts_fresh_rather_than_raising(tmp_path):
    path = tmp_path / "trend_history.json"
    path.write_text("not json", encoding="utf-8")

    store = TrendStore(path)
    assert store.load() == {}
    store.record([obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    assert "BTC" in json.loads(path.read_text(encoding="utf-8"))


def test_a_failed_write_raises_so_the_caller_can_log_it(tmp_path):
    path = tmp_path / "trend_history.json"
    path.mkdir()  # a directory where the file should be
    with pytest.raises(OSError):
        TrendStore(path).record([obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")


# ---- wiring: a scan records it, a dry run does not -------------------------


def sample_result(
    created_at="2026-12-01T10:00:00+00:00",
    *,
    btc_bias="bearish",
    amd_bias="bullish",
    run_id="run-1",
):
    return ScanResult(
        run_id=run_id,
        created_at=created_at,
        market_open=True,
        items=[
            RankedItem(
                rank=1, asset_type="stock", symbol="AMD", price=100.0,
                direction_bias=amd_bias, confidence=60, thesis="Up on the day.",
            )
        ],
        anchor=AnchorItem(
            asset_type="crypto", symbol="BTC", name="Bitcoin", price=67_120.0,
            direction_bias=btc_bias, confidence=55, thesis="Below the range high.",
        ),
    )


def test_a_live_scan_records_the_anchor_and_every_ranked_symbol(tmp_path):
    from scanner.run import _safe_record_trends
    from scanner.storage import JsonFileStore

    settings = make_scan_settings(scan_data_dir=str(tmp_path))
    _safe_record_trends(settings, JsonFileStore(tmp_path), sample_result())

    history = TrendStore(settings.trend_history_file()).load()
    assert summarise(history["BTC"])["current"]["bias"] == "bearish"
    assert summarise(history["AMD"])["current"]["bias"] == "bullish"


def test_a_dry_run_writes_no_history(tmp_path):
    from scanner.run import Scanner

    settings = make_scan_settings(scan_data_dir=str(tmp_path), scan_db_path="")
    Scanner(settings).run(dry_run=True, notify=False)
    assert not (tmp_path / "trend_history.json").exists()


# ---- backfill: the trend file is a projection of the scan archive ----------


def record(at, *, btc="bearish", amd="bullish", dry_run=False):
    return sample_result(at, btc_bias=btc, amd_bias=amd).model_dump() | {
        "dry_run": dry_run
    }


def test_observations_are_read_from_a_stored_payload():
    observations = observations_from_record(record("2026-12-01T10:00:00+00:00"))
    assert [o["symbol"] for o in observations] == ["BTC", "AMD"]  # anchor first
    assert observations[0]["bias"] == "bearish"
    assert observations_from_record(None) == []
    assert observations_from_record({}) == []


def test_changes_at_reports_only_the_scan_that_made_the_change():
    history = update({}, [obs("BTC", "bullish")], "2026-12-01T10:00:00+00:00")
    history = update(history, [obs("BTC", "bearish")], "2026-12-11T12:00:00+00:00")

    assert changes_at(history, "2026-12-11T12:00:00+00:00") == [
        {
            "symbol": "BTC",
            "from": "bullish",
            "to": "bearish",
            "at": "2026-12-11T12:00:00+00:00",
        }
    ]
    # The earlier scan only opened the first interval: no change to report.
    assert changes_at(history, "2026-12-01T10:00:00+00:00") == []


def test_replay_walks_the_archive_oldest_first_and_skips_dry_runs():
    records = [
        record("2026-12-11T12:00:00+00:00", btc="bullish", amd="bearish"),
        record("2026-12-01T10:00:00+00:00", btc="bearish", amd="bullish"),
        record("2026-12-05T10:00:00+00:00", btc="bearish", dry_run=True),
    ]
    history, applied = replay({}, records)

    assert applied == 2  # the dry run is not market history
    btc = summarise(history["BTC"])
    assert btc["current"]["bias"] == "bullish"
    assert btc["previous"][0]["bias"] == "bearish"
    # The dry run would have kept it bearish; skipping it is the point.
    assert btc["changed_at"] == "2026-12-11T12:00:00+00:00"


def test_rebuilding_twice_gives_the_same_history(tmp_path):
    records = [
        record("2026-12-01T10:00:00+00:00"),
        record("2026-12-11T12:00:00+00:00", btc="bullish"),
    ]
    store = TrendStore(tmp_path / "trend_history.json")
    first, applied = store.rebuild(records)
    second, _ = store.rebuild(records)

    assert applied == 2
    assert first == second
    assert summarise(store.load()["BTC"])["changed_at"] == "2026-12-11T12:00:00+00:00"


def test_the_first_live_scan_seeds_from_the_archive_then_reports_its_change(tmp_path):
    """A deployment that predates the feature must not start from a blank page."""
    from scanner.run import _safe_record_trends
    from scanner.storage import JsonFileStore

    settings = make_scan_settings(scan_data_dir=str(tmp_path))
    archive = JsonFileStore(tmp_path)
    archive.save(sample_result("2026-12-01T10:00:00+00:00", btc_bias="bearish", run_id="r1"))
    latest = sample_result("2026-12-11T12:00:00+00:00", btc_bias="bullish", run_id="r2")
    archive.save(latest)

    changes = _safe_record_trends(settings, archive, latest)

    history = TrendStore(settings.trend_history_file()).load()
    btc = summarise(history["BTC"])
    assert btc["current"]["bias"] == "bullish"
    assert btc["previous"][0]["from"] == "2026-12-01T10:00:00+00:00"
    # The seeding pass also knows this scan flipped, so Telegram can say so.
    assert changes == [
        {
            "symbol": "BTC",
            "from": "bearish",
            "to": "bullish",
            "at": "2026-12-11T12:00:00+00:00",
        }
    ]

