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


@pytest.mark.parametrize("stage", ["ready"])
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


@pytest.mark.parametrize("key", ["inpost_pl_ready", "zpackages_ready"])
def test_summary_nearest_deadline(freezer, key):
    """Deduplicate forwarded arrivals and honor collection in either mailbox."""
    freezer.move_to("2026-12-03T08:00:00Z")
    early = "2026-12-03T10:30:00+01:00"
    late = "2026-12-03T10:00:00+00:00"
    first = {
        "inpost_pl_ready": 2,
        "zpackages_ready": 2,
        "inpost_pl_ready_tracking": ["123", "456"],
        "inpost_pl_ready_deadlines": {"456": late},
    }
    second = {
        "inpost_pl_ready": 1,
        "zpackages_ready": 1,
        "inpost_pl_ready_tracking": ["123"],
        "inpost_pl_ready_deadlines": {"123": early},
    }
    mailboxes = {"first": first, "second": second}
    count, attrs = combine(key, mailboxes)
    assert count == 2
    assert attrs["next_pickup_deadline"] == early
    assert attrs["pickup_hours_remaining"] == 1.5
    if key == "inpost_pl_ready":
        assert attrs["pickup_deadlines"] == {"123": early, "456": late}
    else:
        assert "pickup_deadlines" not in attrs

    apply_tracking_state(
        {}, second, {"inpost_pl_delivered_window": ["123"]}, "2026-12-03", 14
    )
    aggregate_package_counts(second)
    count, attrs = combine(key, mailboxes)
    assert count == 1
    assert attrs["tracking_#"] == ["456"]
    assert attrs["next_pickup_deadline"] == late
    assert attrs["pickup_hours_remaining"] == 2
    if key == "inpost_pl_ready":
        assert attrs["pickup_deadlines"] == {"456": late}
    first["inpost_pl_ready_deadlines"] = {}
    count, attrs = combine(key, mailboxes)
    assert count == 1
    assert attrs["next_pickup_deadline"] is None
    assert attrs["pickup_hours_remaining"] is None
