"""The dashboard's alert history: newest first, bounded, and copy-safe."""
from app.alert_log import AlertLog


def test_records_are_newest_first():
    log = AlertLog()
    log.record(status=400, message="first")
    log.record(status=200, message="second")
    assert [r["message"] for r in log.recent()] == ["second", "first"]


def test_ok_reflects_the_status():
    log = AlertLog()
    log.record(status=200)
    log.record(status=502)
    assert [r["ok"] for r in log.recent()] == [False, True]


def test_a_record_carries_the_fields_the_panel_renders():
    log = AlertLog()
    entry = log.record(
        status=200, action="entry", symbol="BTCUSDT", side="Buy",
        qty=0.001, qty_source="alert", label="btc-scalp",
    )
    assert entry["action"] == "entry"
    assert entry["symbol"] == "BTCUSDT"
    assert entry["qty"] == 0.001
    assert entry["qty_source"] == "alert"
    assert entry["label"] == "btc-scalp"
    assert entry["at"].endswith("+00:00")


def test_the_ring_is_bounded():
    log = AlertLog(maxlen=3)
    for i in range(5):
        log.record(status=400, message=str(i))
    assert len(log.recent(10)) == 3
    assert log.recent(1)[0]["message"] == "4"


def test_recent_hands_out_copies():
    log = AlertLog()
    log.record(status=200, message="original")
    snapshot = log.recent()
    snapshot[0]["message"] = "mutated"
    assert log.recent()[0]["message"] == "original"
