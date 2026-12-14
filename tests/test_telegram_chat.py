"""The per-asset Telegram chat: topics, the history that opens them, and flips."""
import pytest

from conftest import make_scan_settings
from scanner.telegram_chat import (
    TelegramChat,
    flip_text,
    history_text,
    post_trends,
)

TOKEN = "test-token"
GROUP = "-1001234567890"


class FakeHttp:
    """Records Telegram calls and answers like the Bot API."""

    def __init__(self, *, fail_topics=False, fail_send=False):
        self.calls = []
        self.fail_topics = fail_topics
        self.fail_send = fail_send
        self._next_thread = 100

    def post_json(self, url, body, **_kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, body))
        if method == "createForumTopic":
            if self.fail_topics:
                raise _provider_error("not enough rights to manage topics")
            self._next_thread += 1
            return {"ok": True, "result": {"message_thread_id": self._next_thread}}
        if self.fail_send:
            raise _provider_error("chat not found")
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    def methods(self):
        return [call[0] for call in self.calls]

    def sent(self):
        return [body for method, body in self.calls if method == "sendMessage"]


def _provider_error(message):
    from scanner.providers.base import ProviderError

    return ProviderError(message)


def entry(*intervals):
    return {"intervals": list(intervals)}


def interval(bias, since, until=None, scans=1, price=None, came_from=None):
    item = {"bias": bias, "since": since, "until": until, "scans": scans}
    if price is not None:
        item["price"] = price
    if came_from:
        item["came_from"] = came_from
    return item


def chat(tmp_path, http=None, **overrides):
    overrides.setdefault("create_topics", True)
    return TelegramChat(
        http or FakeHttp(),
        token=TOKEN,
        chat_id=GROUP,
        topics_path=tmp_path / "telegram_topics.json",
        sleep=lambda _seconds: None,
        **overrides,
    )


# ---- topics ---------------------------------------------------------------


def test_an_asset_gets_one_topic_and_then_reuses_it(tmp_path):
    http = FakeHttp()
    client = chat(tmp_path, http)

    first, created = client.ensure_topic("btc")
    second, created_again = client.ensure_topic("BTC")

    assert created is True
    assert created_again is False
    assert first == second
    assert http.methods() == ["createForumTopic"]
    assert http.calls[0][1]["name"] == "BTC"      # normalised, not "btc"
    assert http.calls[0][1]["chat_id"] == GROUP


def test_the_topic_map_survives_a_restart(tmp_path):
    first = chat(tmp_path, FakeHttp())
    thread, _ = first.ensure_topic("BTC")

    reopened = chat(tmp_path, FakeHttp())
    again, created = reopened.ensure_topic("BTC")

    assert (again, created) == (thread, False)
    assert not reopened.http.calls          # no second createForumTopic


def test_a_failed_creation_is_reported_once_and_skipped(tmp_path):
    client = chat(tmp_path, FakeHttp(fail_topics=True))
    assert client.ensure_topic("BTC") == (None, False)
    assert client.ensure_topic("ETH") == (None, False)   # warns only once
    assert client.known_topics() == {}


def test_nothing_happens_without_credentials(tmp_path):
    client = TelegramChat(
        FakeHttp(), token="", chat_id=GROUP, topics_path=tmp_path / "t.json",
        sleep=lambda _s: None,
    )
    assert client.enabled is False
    assert client.ensure_topic("BTC") == (None, False)
    assert client.send("hello") is False
    assert client.http.calls == []


# ---- the opening history --------------------------------------------------


def test_a_new_topic_opens_with_that_assets_history(tmp_path):
    http = FakeHttp()
    client = chat(tmp_path, http)
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00", scans=12),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, scans=3,
                     came_from="bearish"),
        )
    }

    assert post_trends(client, history, ["BTC"], "2026-12-12T00:00:00+00:00") == 1

    text = http.sent()[0]["text"]
    assert "BTC — trend log" in text
    assert "01.12.2026 14:00 SAST → 11.12.2026 16:00 SAST · Bear · 12 scans" in text
    assert "Now: Bull since 11.12.2026 16:00 SAST (3 scans)" in text
    assert "Reply with your own notes" in text
    assert http.sent()[0]["message_thread_id"] == 101


# The exact series from the dashboard, SAST in and SAST out (UTC here; +02:00 shown).
DASHBOARD_SCANS = [
    ("2026-12-09T18:03:00+00:00", "2026-12-10T00:03:00+00:00", "bullish", 1),
    ("2026-12-10T00:03:00+00:00", "2026-12-10T06:03:00+00:00", "neutral", 1),
    ("2026-12-10T06:03:00+00:00", "2026-12-12T00:03:00+00:00", "bearish", 7),
    ("2026-12-12T00:03:00+00:00", "2026-12-12T06:03:00+00:00", "neutral", 1),
    ("2026-12-12T06:03:00+00:00", "2026-12-13T18:03:00+00:00", "bullish", 6),
]

EXPECTED_LINES = [
    "12.12.2026 08:03 SAST → 13.12.2026 20:03 SAST · Bull · 6 scans",
    "12.12.2026 02:03 SAST → 12.12.2026 08:03 SAST · Flat · 1 scan",
    "10.12.2026 08:03 SAST → 12.12.2026 02:03 SAST · Bear · 7 scans",
    "10.12.2026 02:03 SAST → 10.12.2026 08:03 SAST · Flat · 1 scan",
    "09.12.2026 20:03 SAST → 10.12.2026 02:03 SAST · Bull · 1 scan",
]


def dashboard_entry(older=()):
    """Chronological, as the trend store keeps it: oldest first, open interval last."""
    intervals = [
        interval(bias, since, until, scans=scans)
        for since, until, bias, scans in list(older) + list(DASHBOARD_SCANS)
    ]
    intervals.append(
        interval("bearish", "2026-12-13T18:03:00+00:00", None, scans=2, came_from="bullish")
    )
    return {"intervals": intervals}


def test_the_history_plots_the_scans_line_for_line_like_the_dashboard():
    text = history_text("BTC", dashboard_entry())
    plotted = [line for line in text.splitlines() if "→" in line]
    assert plotted == EXPECTED_LINES


def test_only_the_five_newest_scans_are_plotted():
    older = [
        ("2026-12-01T00:03:00+00:00", "2026-12-02T00:03:00+00:00", "bearish", 2),
        ("2026-12-02T00:03:00+00:00", "2026-12-03T00:03:00+00:00", "bullish", 2),
        ("2026-12-03T00:03:00+00:00", "2026-12-04T00:03:00+00:00", "bearish", 2),
    ]
    text = history_text("BTC", dashboard_entry(older=older))
    plotted = [line for line in text.splitlines() if "→" in line]
    assert plotted == EXPECTED_LINES  # the five newest, older ones dropped


def test_a_first_ever_trend_says_so():
    text = history_text("BTC", entry(interval("bullish", "2026-12-13T18:03:00+00:00", None)))
    assert "No completed scans yet" in text
    assert "Now: Bull since 13.12.2026 20:03 SAST (1 scan)" in text


# ---- flips ----------------------------------------------------------------


def test_a_flip_carries_the_timestamp_and_how_the_old_call_did():
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00",
                     scans=12, price=100.0),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, scans=1,
                     price=94.0, came_from="bearish"),
        )
    }

    text = flip_text("BTC", history["BTC"], "2026-12-11T14:00:00+00:00")

    assert "BTC turned Bull — 11.12.2026 16:00 SAST" in text
    assert "At: $94.0000" in text          # the level the Bull call was made at
    assert "From: Bear since 01.12.2026 14:00 SAST" in text
    # 10 days, and the Bear call was down 6% when it ended.
    assert "That Bear call: ran 10d 2h · price -6.0%" in text


def test_a_flip_without_a_price_omits_the_level():
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00"),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, came_from="bearish"),
        )
    }
    text = flip_text("BTC", history["BTC"], "2026-12-11T14:00:00+00:00")
    assert "At:" not in text


def test_a_history_line_shows_the_price_the_trend_started_at():
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00",
                     scans=12, price=90120.5),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, scans=3,
                     price=89500.0, came_from="bearish"),
        )
    }

    text = history_text("BTC", history["BTC"])

    assert ("01.12.2026 14:00 SAST → 11.12.2026 16:00 SAST · Bear · 12 scans"
            " · from $90,120.50") in text
    assert "Now: Bull since 11.12.2026 16:00 SAST (3 scans) · from $89,500.00" in text


def test_an_unchanged_trend_posts_nothing():
    history = {
        "BTC": entry(
            interval("bullish", "2026-12-01T12:00:00+00:00", None, scans=4),
        )
    }
    assert flip_text("BTC", history["BTC"], "2026-12-11T14:00:00+00:00") is None


def test_a_flip_is_announced_once_not_on_every_later_scan():
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00"),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, came_from="bearish"),
        )
    }
    assert flip_text("BTC", history["BTC"], "2026-12-11T14:00:00+00:00")
    assert flip_text("BTC", history["BTC"], "2026-12-12T00:00:00+00:00") is None


def test_an_existing_topic_posts_the_flip_into_its_thread(tmp_path):
    http = FakeHttp()
    client = chat(tmp_path, http)
    thread, _ = client.ensure_topic("BTC")
    history = {
        "BTC": entry(
            interval("bearish", "2026-12-01T12:00:00+00:00", "2026-12-11T14:00:00+00:00"),
            interval("bullish", "2026-12-11T14:00:00+00:00", None, came_from="bearish"),
        )
    }

    assert post_trends(client, history, ["BTC"], "2026-12-11T14:00:00+00:00") == 1
    assert http.sent()[0]["message_thread_id"] == thread
    assert "turned Bull" in http.sent()[0]["text"]


def test_a_send_failure_does_not_raise(tmp_path):
    http = FakeHttp(fail_send=True)
    client = chat(tmp_path, http)
    history = {"BTC": entry(interval("bullish", "2026-12-01T12:00:00+00:00", None))}
    assert post_trends(client, history, ["BTC"], "2026-12-01T12:00:00+00:00") == 0


# ---- wiring through the scan ---------------------------------------------


def scan_fixture(tmp_path, **overrides):
    from scanner.schemas import AnchorItem, RankedItem, ScanResult
    from scanner.trends import TrendStore

    settings = make_scan_settings(
        scan_data_dir=str(tmp_path),
        telegram_bot_token=TOKEN,
        telegram_chat_id=GROUP,
        **overrides,
    )
    TrendStore(settings.trend_history_file()).record(
        [{"symbol": "BTC", "bias": "bearish", "confidence": 50, "price": 100.0},
         {"symbol": "AMD", "bias": "bullish", "confidence": 60, "price": 10.0}],
        "2026-12-01T12:00:00+00:00",
    )
    result = ScanResult(
        run_id="r1", created_at="2026-12-11T14:00:00+00:00", market_open=True,
        items=[RankedItem(rank=1, asset_type="stock", symbol="AMD", price=10.0,
                          direction_bias="bullish", confidence=60, thesis="Up.")],
        anchor=AnchorItem(asset_type="crypto", symbol="BTC", name="Bitcoin",
                          price=100.0, direction_bias="bearish", confidence=50,
                          thesis="Down."),
    )
    return settings, result


def topic_names(http):
    return [call[1]["name"] for call in http.calls if call[0] == "createForumTopic"]


def test_the_chat_starts_with_btc_only(tmp_path):
    """The default is one topic, for BTC, until the message format settles."""
    from scanner.run import _safe_post_to_chats

    settings, result = scan_fixture(tmp_path)
    http = FakeHttp()

    assert _safe_post_to_chats(settings, result, http) == 1
    assert topic_names(http) == ["BTC"]
    assert http.methods().count("sendMessage") == 1


def test_every_asset_can_be_enabled_with_an_empty_list(tmp_path):
    from scanner.run import _safe_post_to_chats

    settings, result = scan_fixture(tmp_path, chat_symbols="")
    http = FakeHttp()

    assert _safe_post_to_chats(settings, result, http) == 2
    assert set(topic_names(http)) == {"BTC", "AMD"}


def test_an_explicit_list_narrows_the_chats(tmp_path):
    from scanner.run import _safe_post_to_chats

    settings, result = scan_fixture(tmp_path, chat_symbols="amd")
    http = FakeHttp()

    assert _safe_post_to_chats(settings, result, http) == 1
    assert topic_names(http) == ["AMD"]

