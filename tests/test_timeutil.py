"""Stored instants stay UTC; everything shown to a human is the display zone."""
from datetime import timezone

from app.timeutil import clock, describe, iso_local, parse, stamp, zone


def test_a_stored_instant_is_shown_in_sast():
    assert stamp("2026-12-11T12:00:00+00:00") == "11.12.2026 14:00 SAST"


def test_the_clock_form_drops_the_date_but_keeps_the_label():
    assert clock("2026-12-11T12:00:00+00:00") == "14:00 SAST"


def test_the_zone_can_be_overridden():
    assert stamp("2026-12-11T12:00:00+00:00", "UTC") == "11.12.2026 12:00 UTC"


def test_a_naive_value_is_read_as_utc():
    assert stamp("2026-12-11T12:00:00") == "11.12.2026 14:00 SAST"


def test_an_unknown_zone_falls_back_to_utc_instead_of_raising():
    """A typo in TZ_NAME must not take the bot down."""
    assert stamp("2026-12-11T12:00:00+00:00", "Mars/Olympus") == "11.12.2026 12:00 UTC"
    assert zone("Mars/Olympus") is timezone.utc


def test_describe_tells_a_browser_how_to_format():
    described = describe()
    assert described == {
        "name": "Africa/Johannesburg",
        "label": "SAST",
        "offset_minutes": 120,
    }


def test_iso_local_keeps_the_same_instant_with_a_local_offset():
    assert iso_local("2026-12-11T12:00:00+00:00") == "2026-12-11T14:00:00+02:00"


def test_unparseable_input_is_passed_through_rather_than_crashing():
    assert parse("not a date") is None
    assert stamp("not a date") == "not a date"
    assert stamp("") == "—"
