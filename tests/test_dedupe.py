"""Durable duplicate suppression: survives restarts, and never blocks trading."""
import json

from app.dedupe import AlertDedupe


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_first_sighting_is_new_and_the_second_is_a_replay(tmp_path):
    dedupe = AlertDedupe(tmp_path / "ids.json", 900)
    assert dedupe.check("a1") is True
    assert dedupe.check("a1") is False


def test_an_id_is_forgotten_after_the_window(tmp_path):
    clock = FakeClock()
    dedupe = AlertDedupe(tmp_path / "ids.json", 60, clock=clock)
    assert dedupe.check("a1") is True
    clock.advance(61)
    assert dedupe.check("a1") is True


def test_ids_survive_a_new_process(tmp_path):
    """The whole point: a redeploy must not forget what it already traded."""
    path = tmp_path / "ids.json"
    assert AlertDedupe(path, 900).check("a1") is True
    assert AlertDedupe(path, 900).check("a1") is False


def test_expired_ids_are_not_reloaded(tmp_path):
    path = tmp_path / "ids.json"
    path.write_text(json.dumps({"old": 1000.0}), encoding="utf-8")
    dedupe = AlertDedupe(path, 900, clock=FakeClock(now=1901.0))
    assert dedupe.check("old") is True  # stale entry dropped, so this is new again


def test_no_path_means_memory_only():
    dedupe = AlertDedupe("", 900)
    assert dedupe.persistent is False
    assert dedupe.check("a1") is True
    assert dedupe.check("a1") is False


def test_zero_ttl_disables_suppression():
    dedupe = AlertDedupe(None, 0)
    assert dedupe.check("a1") is True
    assert dedupe.check("a1") is True


def test_a_blank_key_is_always_allowed(tmp_path):
    dedupe = AlertDedupe(tmp_path / "ids.json", 900)
    assert dedupe.check("") is True
    assert dedupe.check("") is True


def test_a_corrupt_file_fails_open(tmp_path):
    path = tmp_path / "ids.json"
    path.write_text("not json", encoding="utf-8")
    dedupe = AlertDedupe(path, 900)
    assert dedupe.check("a1") is True  # a warning, never an exception


def test_an_unwritable_location_still_suppresses_in_memory(tmp_path):
    """A broken volume must cost durability, not the guardrail entirely."""
    path = tmp_path / "ids.json"
    path.mkdir()  # a directory where the file should be: every save fails
    dedupe = AlertDedupe(path, 900)
    assert dedupe.check("a1") is True
    assert dedupe.check("a1") is False
