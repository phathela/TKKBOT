"""The dashboard's read-only window on the market scanner."""
import json

from fastapi.testclient import TestClient

from app.main import create_app
from app.runtime_config import RuntimeConfig
from conftest import make_scan_settings, make_settings
from scanner.schemas import AnchorItem, RankedItem, ScanResult
from scanner.storage import SqliteStore
from scanner.trends import TrendStore

PASSWORD = "test-secret"


class FakeClient:
    """Bybit stand-in: the dashboard reads balance and positions on every poll."""

    def get_balance(self, coin="USDT"):
        return 100.0

    def get_all_positions(self):
        return []


def build(tmp_path, **scan_overrides):
    settings = make_settings(webhook_secret=PASSWORD)
    client = FakeClient()
    runtime = RuntimeConfig(settings, path=str(tmp_path / "cfg.json"), client=client)
    scan_settings = make_scan_settings(
        scan_data_dir=str(tmp_path),
        scan_db_path=str(tmp_path / "scans.db"),
        **scan_overrides,
    )
    app = create_app(
        settings=settings, client=client, runtime=runtime,
        scan_settings=scan_settings,
    )
    tc = TestClient(app)
    assert tc.post("/dashboard/login", json={"password": PASSWORD}).status_code == 200
    return tc, scan_settings


def sample_result():
    return ScanResult(
        run_id="run-1",
        created_at=ScanResult.now_iso(),
        market_open=True,
        items=[
            RankedItem(
                rank=1, asset_type="stock", symbol="AMD", price=514.09,
                volatility_pct=9.76, direction_bias="bullish", confidence=62,
                thesis="Up 14% on the day.",
                key_risks=["No volume confirmation"],
                suggested_entry_zone="500-514", suggested_stop=480.0,
                suggested_target=560.0, time_horizon="1-3 days",
            )
        ],
        anchor=AnchorItem(
            asset_type="crypto", symbol="BTC", name="Bitcoin", price=67_120.0,
            volatility_pct=3.9, direction_bias="bullish", confidence=55,
            thesis="Holding above the range low.",
        ),
        sources_used=["coingecko", "twelvedata"],
        new_symbols=["AMD"],
    )


def get(tc):
    response = tc.get("/api/dashboard/opportunities")
    assert response.status_code == 200, response.text
    return response


def test_opportunities_requires_a_session(tmp_path):
    tc, _ = build(tmp_path)
    tc.cookies.clear()
    assert tc.get("/api/dashboard/opportunities").status_code == 401


def test_no_scan_yet_is_a_state_not_an_error(tmp_path):
    tc, _ = build(tmp_path)
    body = get(tc).json()
    assert body["latest"] is None
    assert body["trends"] == {}
    assert body["configured"] is True
    assert body["missing"] == []
    assert body["scan_times_utc"] == ["00:00", "06:00", "12:00", "18:00"]
    # The schedule stays UTC; the browser renders it in the display zone, which
    # is why the zone travels with this payload rather than only with /state.
    assert body["timezone"]["label"] == "SAST"
    assert body["next_run"]
    assert body["scan_running"] is False


def test_the_stored_scan_is_served_in_full(tmp_path):
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())

    body = get(tc).json()
    assert body["latest"]["run_id"] == "run-1"
    item = body["latest"]["items"][0]
    assert item["symbol"] == "AMD"
    assert item["suggested_stop"] == 480.0
    assert item["key_risks"] == ["No volume confirmation"]
    assert body["history"][0]["top"] == "AMD"
    assert body["history"][0]["pick_count"] == 1


def test_btc_is_served_as_the_anchor(tmp_path):
    """The page pins BTC; the scan must hand it over whether or not it ranked."""
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())

    latest = get(tc).json()["latest"]
    assert latest["anchor"]["symbol"] == "BTC"
    assert latest["anchor"]["confidence"] == 55
    assert latest["anchor"]["volatility_pct"] == 3.9
    assert all(item["symbol"] != "BTC" for item in latest["items"])


def test_no_provider_key_reaches_the_browser(tmp_path):
    """The page is session-authenticated, so the scanner's keyed API stays keyed."""
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())

    text = get(tc).text
    for secret in ("test-deepseek", "test-coingecko", "test-cmc",
                   "test-twelve", "test-api-key"):
        assert secret not in text


def test_unconfigured_scanner_names_what_is_missing(tmp_path):
    tc, _ = build(
        tmp_path,
        deepseek_api_key="", coingecko_api_key="", cmc_api_key="",
        twelvedata_api_key="", finnhub_api_key="",
    )
    body = get(tc).json()
    assert body["configured"] is False
    assert "DEEPSEEK_API_KEY" in body["missing"]
    assert "TWELVEDATA_API_KEY or FINNHUB_API_KEY" in body["missing"]


def test_a_bad_schedule_does_not_break_the_page(tmp_path):
    tc, _ = build(tmp_path, scan_times_utc="nonsense")
    body = get(tc).json()
    assert body["config_error"]
    assert body["scan_times_utc"] == []


def test_a_live_lock_shows_a_scan_running(tmp_path):
    tc, _ = build(tmp_path)
    (tmp_path / "scan.lock").write_text("1", encoding="utf-8")
    assert get(tc).json()["scan_running"] is True


def test_scheduler_state_is_reported(tmp_path):
    tc, _ = build(tmp_path, scan_scheduler_enabled=True)
    body = json.loads(get(tc).text)
    assert body["scheduler_enabled"] is True


# ---- trend history --------------------------------------------------------


def test_trend_history_is_served_for_the_anchor_and_the_ranked_rows(tmp_path):
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())

    store = TrendStore(scan_settings.trend_history_file())
    store.record(
        [{"symbol": "BTC", "bias": "bullish", "confidence": 55, "price": 67_120.0},
         {"symbol": "AMD", "bias": "bearish", "confidence": 62, "price": 514.09}],
        "2026-12-01T10:00:00+00:00",
    )

    trends = get(tc).json()["trends"]
    assert set(trends) == {"BTC", "AMD"}          # anchor first, then the item
    assert trends["BTC"]["current"]["bias"] == "bullish"
    assert trends["AMD"]["current"]["bias"] == "bearish"
    assert trends["BTC"]["current"]["since"] == "2026-12-01T10:00:00+00:00"
    assert trends["AMD"]["previous"] == []


def test_a_trend_change_carries_its_timestamp_and_the_five_before_it(tmp_path):
    """"BTC turned Bear 11.12.2026 12:00" is the thing the page must show."""
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())

    store = TrendStore(scan_settings.trend_history_file())
    for at, bias in [
        ("2026-12-01T10:00:00+00:00", "bullish"),
        ("2026-12-05T10:00:00+00:00", "bearish"),
        ("2026-12-11T12:00:00+00:00", "bullish"),
    ]:
        store.record([{"symbol": "BTC", "bias": bias, "confidence": 55}], at)

    btc = get(tc).json()["trends"]["BTC"]
    assert btc["current"]["bias"] == "bullish"
    assert btc["changed_at"] == "2026-12-11T12:00:00+00:00"
    assert [p["bias"] for p in btc["previous"]] == ["bearish", "bullish"]
    assert btc["previous"][0]["from"] == "2026-12-05T10:00:00+00:00"
    assert btc["previous"][0]["to"] == "2026-12-11T12:00:00+00:00"
    assert btc["changes"][0]["at"] == "2026-12-11T12:00:00+00:00"
    assert btc["changes"][0]["from"] == "bearish"


def test_a_symbol_with_no_history_simply_has_no_trend_block(tmp_path):
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())
    store = TrendStore(scan_settings.trend_history_file())
    store.record([{"symbol": "BTC", "bias": "bullish", "confidence": 55}],
                 "2026-12-01T10:00:00+00:00")

    trends = get(tc).json()["trends"]
    assert "BTC" in trends
    assert "AMD" not in trends


def test_a_corrupt_trend_file_is_rebuilt_rather_than_breaking_the_page(tmp_path):
    """The file is derived, so an unreadable one is re-derived, not fatal."""
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(sample_result())
    scan_settings.trend_history_file().write_text("not json", encoding="utf-8")

    response = get(tc)
    assert response.status_code == 200
    assert response.json()["latest"]["run_id"] == "run-1"
    # Rebuilt from the stored scan instead of leaving the panel empty.
    assert response.json()["trends"]["BTC"]["current"]["bias"] == "bullish"


# ---- backfill: derive the trend file from the stored scans -----------------


def scan_record(created_at, *, btc_bias, run_id):
    return ScanResult(
        run_id=run_id,
        created_at=created_at,
        market_open=True,
        items=[
            RankedItem(
                rank=1, asset_type="stock", symbol="AMD", price=514.09,
                volatility_pct=9.76, direction_bias="bullish", confidence=62,
                thesis="Up 14% on the day.",
            )
        ],
        anchor=AnchorItem(
            asset_type="crypto", symbol="BTC", name="Bitcoin", price=67_120.0,
            volatility_pct=3.9, direction_bias=btc_bias, confidence=55,
            thesis="Holding above the range low.",
        ),
        new_symbols=["AMD"],
    )


def test_the_first_page_load_seeds_trends_from_the_stored_scans(tmp_path):
    """A deployment that predates the feature must not open on a blank panel.

    The trend file is a projection of the scan archive, so the page derives it
    once and writes it back, rather than waiting days for new scans to build up.
    """
    tc, scan_settings = build(tmp_path)
    store = SqliteStore(scan_settings.db_path())
    store.save(scan_record("2026-12-01T10:00:00+00:00", btc_bias="bearish", run_id="r1"))
    store.save(scan_record("2026-12-11T12:00:00+00:00", btc_bias="bullish", run_id="r2"))
    assert not scan_settings.trend_history_file().exists()

    trends = get(tc).json()["trends"]

    btc = trends["BTC"]
    assert btc["current"]["bias"] == "bullish"
    assert btc["changed_at"] == "2026-12-11T12:00:00+00:00"
    assert btc["previous"][0]["bias"] == "bearish"
    assert btc["previous"][0]["to"] == "2026-12-11T12:00:00+00:00"
    # Written once, so the next poll reads the file instead of replaying.
    assert scan_settings.trend_history_file().exists()


def test_seeding_does_not_overwrite_an_existing_history(tmp_path):
    tc, scan_settings = build(tmp_path)
    SqliteStore(scan_settings.db_path()).save(
        scan_record("2026-12-11T12:00:00+00:00", btc_bias="bullish", run_id="r2")
    )
    TrendStore(scan_settings.trend_history_file()).record(
        [{"symbol": "BTC", "bias": "bearish", "confidence": 55}],
        "2026-11-01T09:00:00+00:00",
    )

    btc = get(tc).json()["trends"]["BTC"]
    # The existing file wins: seeded history never rewrites a live one.
    assert btc["current"]["bias"] == "bearish"
    assert btc["current"]["since"] == "2026-11-01T09:00:00+00:00"


