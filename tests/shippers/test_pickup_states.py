"""Keep pickup-point arrivals separate from completed deliveries."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from custom_components.mail_and_packages.const import SENSOR_DATA
from custom_components.mail_and_packages.coordinator.helpers import (
    aggregate_package_counts,
)
from custom_components.mail_and_packages.coordinator.tracking import (
    apply_tracking_state,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.shippers.generic.helpers import (
    _compile_patterns,
    _matches_date_or_body,
)
from custom_components.mail_and_packages.summary import combine
from custom_components.mail_and_packages.utils.pickup_deadline import parse_deadline


@pytest.mark.parametrize(
    "subject",
    [
        "InPost - Paczka już na Ciebie czeka",
        "InPost - Paczka umieszczona w Paczkomacie",
    ],
)
def test_inpost_arrival_is_ready_not_delivered(subject):
    """Locker arrival never means the recipient has collected a parcel."""
    assert any(part in subject for part in SENSOR_DATA["inpost_pl_ready"]["subject"])
    assert not any(
        part in subject for part in SENSOR_DATA["inpost_pl_delivered"]["subject"]
    )


def test_orlen_pickup_and_collection_are_different():
    """Recognize both observed ORLEN stages independently."""
    assert SENSOR_DATA["orlen_paczka_ready"]["subject"] == [
        "Twoja paczka czeka na Ciebie w punkcie"
    ]
    assert SENSOR_DATA["orlen_paczka_delivered"]["subject"] == [
        "Twoja paczka została odebrana"
    ]


def test_ready_deduplicates_and_is_not_in_transit(hass):
    """A ready notification removes a parcel from the courier-delivering view."""
    shipper = GenericShipper(hass, {})
    active = {"tracking": ["123"], "inpost_pl_delivering": 1}
    ready = {"tracking": ["123"], "inpost_pl_ready": 1}
    shipper._deduplicate_batch_tracking(
        [("inpost_pl_delivering", active), ("inpost_pl_ready", ready)]
    )
    assert active["inpost_pl_delivering"] == 0
    assert ready["inpost_pl_ready"] == 1


def test_ready_survives_midnight_restart_and_clears_after_collection():
    """Persist uncollected waybills across scans and remove only on completion."""
    state = {}
    data = {"inpost_pl_ready": 0, "inpost_pl_delivering": 1, "zpackages_ready": 0}
    apply_tracking_state(
        state,
        data,
        {"inpost_pl_delivering": ["123"], "inpost_pl_ready": ["123"]},
        "2026-12-03",
        14,
    )
    assert data["inpost_pl_ready"] == 1
    assert data["inpost_pl_delivering"] == 0
    aggregate_package_counts(data)
    assert data["zpackages_ready"] == 1
    apply_tracking_state(state, data, {}, "2026-12-04", 14)
    assert data["inpost_pl_ready"] == 1
    apply_tracking_state(
        state, data, {"inpost_pl_delivered": ["123"]}, "2026-12-04", 14
    )
    assert data["inpost_pl_ready"] == 0


def test_old_collection_also_clears_ready():
    """A confirmation within the search window clears even after its day ended."""
    state = {"orlen_paczka_ready": {"123": "2026-12-02"}}
    data = {"orlen_paczka_ready": 1}
    apply_tracking_state(
        state, data, {"orlen_paczka_delivered_window": ["123"]}, "2026-12-03", 14
    )
    assert data["orlen_paczka_ready"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "Do kiedy masz czas na odbiór? Czwartek 29.10 Godz.08:36",
        "Odbierz do 29 paź 08:36",
    ],
)
def test_explicit_deadline(text):
    """Use explicit local dates rather than guessed retention durations."""
    sent = dt.datetime(2026, 10, 27, 8, tzinfo=ZoneInfo("Europe/Warsaw"))
    assert parse_deadline(text, sent) == "2026-10-29T08:36:00+01:00"


def test_deadline_does_not_guess_business_days():
    """A business-day retention notice is not an exact return deadline."""
    sent = dt.datetime(2026, 12, 3, 8, tzinfo=ZoneInfo("Europe/Warsaw"))
    assert parse_deadline("Będzie czekać do 3 dni roboczych", sent) is None


def test_year_rollover():
    """January deadlines in December notices belong to the following year."""
    sent = dt.datetime(2026, 12, 31, 8, tzinfo=ZoneInfo("Europe/Warsaw"))
    assert parse_deadline("Odbierz do 02.01 10:00", sent) == "2027-01-02T10:00:00+01:00"


def test_allegro_forecast_today(freezer):
    """Use explicit expected delivery dates without counting other carriers."""
    freezer.move_to("2026-12-03")
    patterns = _compile_patterns(
        SENSOR_DATA["allegro_one_today"]["delivery_date_pattern"]
    )
    text = "Przewidywana dostawa</h2><p>do: czw. 03 gru u Ciebie</p> Allegro A123ABC456"
    assert _matches_date_or_body(text, [], patterns, dt.date(2026, 12, 3))
    assert not _matches_date_or_body(
        text.replace("03 gru", "04 gru"), [], patterns, dt.date(2026, 12, 3)
    )
    assert not _matches_date_or_body(
        text.replace("A123ABC456", "InPost 123456789012345678901234"),
        [],
        patterns,
        dt.date(2026, 12, 3),
    )


@pytest.mark.parametrize("stage", ["ready", "today"])
def test_summary_deduplicates_only_relevant_stage(stage):
    """Forwarded notices use stage-specific waybills, excluding unrelated transit."""
    first = {
        f"inpost_pl_{stage}": 2,
        f"zpackages_{stage}": 2,
        f"inpost_pl_{stage}_tracking": ["123", "456"],
        "inpost_pl_tracking": ["unrelated"],
    }
    second = {**first, f"inpost_pl_{stage}_tracking": ["123", "789"]}
    for key in (f"inpost_pl_{stage}", f"zpackages_{stage}"):
        value, attributes = combine(key, {"first": first, "second": second})
        assert value == 3
        assert attributes["tracking_#"] == ["123", "456", "789"]


def test_summary_nearest_deadline(freezer):
    """The earliest deadline wins across mailboxes, preserving fractional hours."""
    freezer.move_to("2026-12-03T08:00:00Z")
    mailboxes = {
        "first": {"zpackages_pickup_deadline": "2026-12-03T10:30:00+01:00"},
        "second": {"zpackages_pickup_deadline": "2026-12-04T10:00:00+01:00"},
    }
    assert combine("zpackages_pickup_hours", mailboxes) == (1.5, {})
    assert combine("zpackages_pickup_deadline", mailboxes)[
        0
    ] == dt.datetime.fromisoformat("2026-12-03T10:30:00+01:00")
    assert combine("zpackages_pickup_hours", {}) == (None, {})
