"""Per-asset chat: derived trend rows, stored notes, and the API around them."""
import json

import pytest
from fastapi.testclient import TestClient

from app.bybit_client import BybitError
from app.chat import MAX_NOTES, ChatStore, build_thread, price_text
from app.dashboard import _pair_symbol
from app.main import create_app
from app.runtime_config import RuntimeConfig
from conftest import make_scan_settings, make_settings
from scanner.trends import TrendStore

PASSWORD = "test-secret"

CANDLES = [
    {"t": 1765500000000, "o": 90000.0, "h": 90500.0, "l": 89800.0, "c": 90200.0, "v": 11.0},
    {"t": 1765503600000, "o": 90200.0, "h": 90600.0, "l": 90100.0, "c": 90150.0, "v": 7.0},
    {"t": 1765507200000, "o": 90150.0, "h": 90300.0, "l": 89500.0, "c": 89600.0, "v": 9.0},
]


class FakeClient:
    def get_balance(self, coin="USDT"):
        return 100.0

    def get_all_positions(self):
        return []

    def get_klines(self, symbol, interval="60", limit=200):
        self.kline_call = (symbol, interval, limit)
        return list(CANDLES)


class DeadMarket(FakeClient):
    """A client whose market data is unreachable (Bybit down / IP blocked)."""

    def get_klines(self, symbol, interval="60", limit=200):
        raise BybitError("get_kline failed for BTCUSDT: timeout")


def build(tmp_path, client=None, **settings_overrides):
    settings_overrides.setdefault("webhook_secret", PASSWORD)
    settings = make_settings(**settings_overrides)
    client = client or FakeClient()
    runtime = RuntimeConfig(settings, path=str(tmp_path / "cfg.json"), client=client)
    scan_settings = make_scan_settings(
        scan_data_dir=str(tmp_path),
        scan_db_path=str(tmp_path / "scans.db"),
    )
    app = create_app(
        settings=settings, client=client, runtime=runtime, scan_settings=scan_settings
    )
    tc = TestClient(app)
    assert tc.post("/dashboard/login", json={"password": PASSWORD}).status_code == 200
    return tc, settings, scan_settings


def seed_trends(scan_settings, intervals, symbol="BTC"):
    TrendStore(scan_settings.trend_history_file()).save({symbol: {"intervals": intervals}})


def seed_history(scan_settings, mapping):
    """Write several symbols at once — TrendStore.save replaces the whole file."""
    TrendStore(scan_settings.trend_history_file()).save(
        {symbol: {"intervals": intervals} for symbol, intervals in mapping.items()}
    )


# ---- the store ------------------------------------------------------------


def test_a_note_round_trips_through_the_file(tmp_path):
    path = tmp_path / "chat.json"
    note = ChatStore(path).post("btc", "watching 60k")

    assert note["text"] == "watching 60k"
    assert ChatStore(path).notes("BTC")[0]["text"] == "watching 60k"


def test_notes_are_kept_per_symbol(tmp_path):
    store = ChatStore(tmp_path / "chat.json")
    store.post("BTC", "one")
    store.post("AMD", "two")
    assert [n["text"] for n in store.notes("BTC")] == ["one"]
    assert [n["text"] for n in store.notes("amd")] == ["two"]


def test_an_empty_note_is_refused(tmp_path):
    with pytest.raises(ValueError):
        ChatStore(tmp_path / "chat.json").post("BTC", "   ")


def test_a_note_without_a_symbol_is_refused(tmp_path):
    with pytest.raises(ValueError):
        ChatStore(tmp_path / "chat.json").post("", "hello")


def test_old_notes_are_trimmed(tmp_path):
    store = ChatStore(tmp_path / "chat.json", max_notes=3)
    for i in range(5):
        store.post("BTC", f"n{i}")
    assert [n["text"] for n in store.notes("BTC")] == ["n2", "n3", "n4"]


def test_a_corrupt_file_starts_empty_rather_than_raising(tmp_path):
    path = tmp_path / "chat.json"
    path.write_text("not json", encoding="utf-8")
    store = ChatStore(path)
    assert store.notes("BTC") == []
    store.post("BTC", "still works")
    assert "BTC" in json.loads(path.read_text(encoding="utf-8"))


def test_no_path_means_memory_only(tmp_path):
    store = ChatStore(None)
    assert store.persistent is False
    store.post("BTC", "held in memory")
    assert store.notes("BTC")[0]["text"] == "held in memory"


# ---- the thread -----------------------------------------------------------


CLOSED = {"bias": "bullish", "since": "2026-12-12T06:03:00+00:00",
          "until": "2026-12-13T18:03:00+00:00", "scans": 6, "price": 0.100}
OPENED = {"bias": "bearish", "since": "2026-12-13T18:03:00+00:00", "until": None,
          "scans": 2, "price": 0.090, "came_from": "bullish"}


def test_a_thread_plots_each_trend_in_sast():
    thread = build_thread("BTC", {"intervals": [CLOSED, OPENED]})
    trend_rows = [row for row in thread if row["kind"] == "trend"]
    assert trend_rows[0]["text"] == (
        "12.12.2026 08:03 SAST → 13.12.2026 20:03 SAST · Bull · 6 scans · from $0.100000"
    )
    assert trend_rows[1]["text"] == (
        "Now: Bear since 13.12.2026 20:03 SAST · 2 scans · from $0.090000"
    )
    assert trend_rows[1]["open"] is True


def test_each_trend_row_carries_the_price_it_started_at():
    thread = build_thread("BTC", {"intervals": [CLOSED, OPENED]})
    assert [row["price"] for row in thread] == [0.100, 0.090]


def test_a_trend_without_a_price_simply_omits_it():
    # Older history predates the price column; it must render, not print "from None".
    bare = {"bias": "neutral", "since": "2026-12-12T00:03:00+00:00",
            "until": "2026-12-12T06:03:00+00:00", "scans": 1}
    text = build_thread("BTC", {"intervals": [bare]})[0]["text"]
    assert text == "12.12.2026 02:03 SAST → 12.12.2026 08:03 SAST · Flat · 1 scan"


@pytest.mark.parametrize(
    "value,printed",
    [(90120.5, "$90,120.50"), (1234.0, "$1,234.00"), (1.5, "$1.5000"),
     (0.017075, "$0.017075"), (None, None), (0, None), ("junk", None)],
)
def test_prices_are_printed_like_the_dashboard_prints_them(value, printed):
    assert price_text(value) == printed


def test_a_closed_trend_carries_the_move_it_made():
    thread = build_thread("BTC", {"intervals": [CLOSED, OPENED]})
    # 0.100 -> 0.090 is the price at which the Bull ended.
    assert thread[0]["move_pct"] == pytest.approx(-10.0)


def test_the_open_trend_takes_its_move_from_the_latest_scan():
    thread = build_thread(
        "BTC", {"intervals": [CLOSED, OPENED]}, latest_price=0.0945
    )
    assert thread[1]["move_pct"] == pytest.approx(5.0)


def test_a_move_is_unknown_without_prices():
    bare = dict(CLOSED)
    bare.pop("price")
    thread = build_thread("BTC", {"intervals": [bare, {**OPENED, "price": None}]})
    assert thread[0]["move_pct"] is None


def test_notes_are_merged_in_time_order():
    notes = [
        {"at": "2026-12-12T00:00:00+00:00", "author": "you", "text": "early"},
        {"at": "2026-12-14T00:00:00+00:00", "author": "you", "text": "late"},
    ]
    thread = build_thread("BTC", {"intervals": [CLOSED, OPENED]}, notes)
    # Sorted by when each row happened: the note from the 12th opens the thread,
    # both trends are stamped the 13th, the note from the 14th closes it.
    assert [row["kind"] for row in thread] == ["note", "trend", "trend", "note"]
    assert thread[0]["text"] == "early"
    assert thread[-1]["text"] == "late"


def test_an_empty_history_is_an_empty_thread():
    assert build_thread("BTC", None) == []
    assert build_thread("BTC", {"intervals": []}, []) == []


# ---- the API --------------------------------------------------------------


def test_the_chat_needs_a_session(tmp_path):
    tc, _, _ = build(tmp_path)
    tc.cookies.clear()
    assert tc.get("/api/dashboard/chat").status_code == 401
    assert tc.post("/api/dashboard/chat", json={"symbol": "BTC", "text": "x"}).status_code == 401


def test_the_chat_starts_with_btc_and_reports_its_thread(tmp_path):
    tc, _, scan_settings = build(tmp_path)
    seed_trends(scan_settings, [CLOSED, OPENED])

    body = tc.get("/api/dashboard/chat").json()

    assert body["symbol"] == "BTC"
    assert body["symbols"] == ["BTC"]
    assert body["messages"][0]["text"].startswith("12.12.2026 08:03 SAST")
    assert body["messages"][-1]["text"].startswith("Now: Bear")


def test_a_note_is_posted_and_reads_back_in_the_thread(tmp_path):
    tc, _, scan_settings = build(tmp_path)
    seed_trends(scan_settings, [CLOSED])

    assert tc.post("/api/dashboard/chat",
                   json={"symbol": "BTC", "text": "watching the retest"}).status_code == 200

    messages = tc.get("/api/dashboard/chat").json()["messages"]
    assert messages[-1]["kind"] == "note"
    assert messages[-1]["text"] == "watching the retest"


def test_an_empty_note_is_refused_by_the_api(tmp_path):
    tc, _, _ = build(tmp_path)
    resp = tc.post("/api/dashboard/chat", json={"symbol": "BTC", "text": "  "})
    assert resp.status_code == 400


def test_a_symbol_without_a_chat_is_refused(tmp_path):
    tc, _, _ = build(tmp_path)
    resp = tc.get("/api/dashboard/chat?symbol=AMD")
    assert resp.status_code == 400
    assert "BTC" in resp.json()["detail"]


def test_chat_symbols_widens_the_list(tmp_path):
    tc, _, scan_settings = build(tmp_path, chat_symbols="BTC,AMD")
    seed_history(scan_settings, {"BTC": [CLOSED], "AMD": [CLOSED]})

    body = tc.get("/api/dashboard/chat?symbol=AMD").json()
    assert body["symbols"] == ["AMD", "BTC"]
    assert body["symbol"] == "AMD"


def test_the_chat_is_marked_memory_only_without_a_volume(tmp_path):
    # No TKKBOT_CONFIG_PATH and no CHAT_PATH in make_settings.
    tc, _, _ = build(tmp_path)
    assert tc.get("/api/dashboard/chat").json()["persistent"] is False


def test_the_chat_is_persistent_when_a_path_is_configured(tmp_path):
    tc, _, _ = build(tmp_path, chat_path=str(tmp_path / "chat.json"))
    assert tc.get("/api/dashboard/chat").json()["persistent"] is True


def test_the_scanner_prints_a_price_the_same_way_the_web_app_does():
    """Telegram must not show "$90120.5" where the dashboard shows "$90,120.50"."""
    from scanner.telegram_chat import _price_text as scanner_price

    for value in (90120.5, 1234.0, 1.5, 0.017075, None, 0):
        assert scanner_price(value) == price_text(value)


# ---- the chart ------------------------------------------------------------


def test_the_chart_carries_candles_and_the_trend_bands(tmp_path):
    tc, _, scan_settings = build(tmp_path)
    seed_trends(scan_settings, [CLOSED, OPENED])

    body = tc.get("/api/dashboard/chat/chart").json()

    # The chat says BTC; Bybit needs the pair.
    assert body["symbol"] == "BTCUSDT"
    assert body["chat_symbol"] == "BTC"
    assert [c["c"] for c in body["candles"]] == [90200.0, 90150.0, 89600.0]
    assert body["last"] == 89600.0
    assert body["error"] is None
    assert body["interval"] == "60"
    assert body["interval_label"] == "1h"
    # Bands are the same rows the thread lists, oldest first, open one has no end.
    assert [t["bias"] for t in body["trends"]] == ["bullish", "bearish"]
    assert body["trends"][0]["from"] == CLOSED["since"]
    assert body["trends"][1]["to"] is None
    # ...and each carries the level it started at, for the marker on the chart.
    assert [t["price"] for t in body["trends"]] == [0.100, 0.090]
    assert body["timezone"]["label"] == "SAST"


def test_a_trend_without_a_price_gives_the_chart_no_marker(tmp_path):
    tc, _, scan_settings = build(tmp_path)
    bare = {k: v for k, v in CLOSED.items() if k != "price"}
    seed_trends(scan_settings, [bare])

    trends = tc.get("/api/dashboard/chat/chart").json()["trends"]
    assert trends[0]["price"] is None


def test_the_chart_asks_bybit_for_the_pair_and_range(tmp_path):
    client = FakeClient()
    tc, _, _ = build(tmp_path, client=client)
    tc.get("/api/dashboard/chat/chart?interval=240&limit=120")
    assert client.kline_call == ("BTCUSDT", "240", 120)


def test_the_chart_ignores_an_unknown_interval(tmp_path):
    tc, _, _ = build(tmp_path)
    body = tc.get("/api/dashboard/chat/chart?interval=7").json()
    assert body["interval"] == "60"


def test_the_chart_needs_a_session(tmp_path):
    tc, _, _ = build(tmp_path)
    tc.cookies.clear()
    assert tc.get("/api/dashboard/chat/chart").status_code == 401


def test_the_chart_refuses_a_symbol_without_a_chat(tmp_path):
    tc, _, _ = build(tmp_path)
    resp = tc.get("/api/dashboard/chat/chart?symbol=AMD")
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "chat_symbol,pair",
    [("BTC", "BTCUSDT"), ("BTCUSDT", "BTCUSDT"),
     ("BTCUSDT.P", "BTCUSDT"), ("IRYS.P", "IRYSUSDT"), ("eth", "ETHUSDT")],
)
def test_a_chat_symbol_maps_to_its_bybit_pair(chat_symbol, pair):
    # A TradingView-style ".P" must not become "BTCUSDT.PUSDT".
    assert _pair_symbol(chat_symbol) == pair


def test_a_dead_market_leaves_the_thread_readable(tmp_path):
    # The chart is decoration: Bybit being down must not blank the thread, so the
    # endpoint reports the failure in the payload instead of raising.
    tc, _, scan_settings = build(tmp_path, client=DeadMarket())
    seed_trends(scan_settings, [CLOSED])

    resp = tc.get("/api/dashboard/chat/chart")

    assert resp.status_code == 200
    body = resp.json()
    assert body["candles"] == []
    assert "timeout" in body["error"]
    assert [t["bias"] for t in body["trends"]] == ["bullish"]
    assert tc.get("/api/dashboard/chat").json()["messages"]

