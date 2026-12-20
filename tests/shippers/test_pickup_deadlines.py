"""Exercise pickup parsing, failed IMAP responses and sensor lifecycle boundaries."""

import datetime as dt
import threading
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_RESOURCES
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mail_and_packages.const import DOMAIN, SENSOR_TYPES
from custom_components.mail_and_packages.coordinator.helpers import (
    aggregate_package_counts,
)
from custom_components.mail_and_packages.coordinator.tracking import (
    apply_tracking_state,
)
from custom_components.mail_and_packages.sensor import PackagesSensor, async_setup_entry
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.utils.pickup_deadline import (
    _message_deadlines,
    extract_deadlines,
    parse_deadline,
)

WAYBILL = "123456789012345678901234"
PATTERN = r"\d{24}"


def pickup_message(date="Thu, 3 Dec 2026 08:00:00 +0100", text=None):
    """Build a synthetic multipart notification with irrelevant MIME parts."""
    msg = EmailMessage()
    if date is not None:
        msg["Date"] = date
    msg.set_content("")
    msg.add_alternative(
        text or f"<p>{WAYBILL} Odbierz do 04.12 10:30</p>", subtype="html"
    )
    msg.add_attachment(b"image", maintype="image", subtype="png")
    return msg.as_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False])
async def test_extract_deadlines_cache_and_scalar(hass, cached):
    """Decode MIME on a worker and support both fetch paths without duplicate IDs."""
    await hass.config.async_set_time_zone("Europe/Warsaw")
    raw = pickup_message()
    cache = (
        MagicMock(fetch=AsyncMock(return_value=("OK", [b")", raw, 3])))
        if cached
        else None
    )
    with patch(
        "custom_components.mail_and_packages.utils.pickup_deadline.email_fetch",
        new_callable=AsyncMock,
        return_value=("OK", [raw]),
    ) as fetch:
        result = await extract_deadlines(None, [b"1 2"], PATTERN, cache)
    assert result == {WAYBILL: "2026-12-04T10:30:00+01:00"}
    assert (cache.fetch if cached else fetch).await_count == 2
    if cached:
        fetch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [None, (), ("OK",), ("OK", None), ("OK", []), ("NO", [b"bad"]), ("BAD", [b"bad"])],
)
async def test_invalid_fetch_responses_are_ignored(response):
    """Network/protocol failure must not crash the entire mailbox scan."""
    cache = MagicMock(fetch=AsyncMock(return_value=response))
    assert await extract_deadlines(None, [b"1"], PATTERN, cache) == {}


@pytest.mark.asyncio
async def test_html_parser_runs_off_event_loop():
    """The worker processes MIME, BeautifulSoup and dates together."""
    main_thread = threading.get_ident()
    threads = []

    def parse(raw, pattern):
        threads.append(threading.get_ident())
        return {}

    cache = MagicMock(fetch=AsyncMock(return_value=("OK", [b"payload"])))
    with patch(
        "custom_components.mail_and_packages.utils.pickup_deadline._message_deadlines",
        side_effect=parse,
    ):
        await extract_deadlines(None, [b"1"], PATTERN, cache)
    assert threads and threads[0] != main_thread


@pytest.mark.parametrize("date", [None, "not-a-date", "Thu, 3 Dec 2026 08:00:00"])
def test_missing_invalid_or_naive_message_date(date):
    """Do not invent a timezone or timestamp without a valid email date."""
    assert _message_deadlines(pickup_message(date=date), PATTERN) == {}


@pytest.mark.parametrize(
    "text", ["Odbierz do 04.12 10:30", f"{WAYBILL} 3 dni roboczych", ""]
)
def test_missing_waybill_or_absolute_deadline(text):
    """An unrelated message or vague retention notice cannot supply a deadline."""
    raw = pickup_message(text=text or "<p></p>")
    assert _message_deadlines(raw, PATTERN) == {}


def test_empty_mime_payload_and_invalid_calendar_date():
    """Empty parts and impossible dates remain unknown."""
    raw = b"Date: Thu, 3 Dec 2026 08:00:00 +0100\r\nContent-Type: text/plain\r\n\r\n"
    assert _message_deadlines(raw, PATTERN) == {}
    assert (
        parse_deadline(
            "Odbierz do 31.02.2027 10:00", dt.datetime(2026, 12, 3, tzinfo=dt.UTC)
        )
        is None
    )


@pytest.mark.asyncio
async def test_ready_sensor_extracts_deadlines_only_for_ready(hass):
    """The generic adapter returns dates under the carrier-specific key."""
    shipper = GenericShipper(hass, {})
    with patch(
        "custom_components.mail_and_packages.shippers.generic.extract_deadlines",
        new_callable=AsyncMock,
        return_value={WAYBILL: "2026-12-04T10:30:00+01:00"},
    ) as extract:
        result = await shipper._ready_deadlines("inpost_pl_ready", None, [b"1"], None)
        assert result["inpost_pl_ready_deadlines"][WAYBILL].endswith("+01:00")
        assert (
            await shipper._ready_deadlines("inpost_pl_delivering", None, [], None) == {}
        )
    extract.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_ready_entities_registered(hass):
    """Ignore obsolete draft keys even when present in saved resources."""
    obsolete = {"zpackages_pickup_deadline", "zpackages_pickup_hours"}
    assert obsolete.isdisjoint(SENSOR_TYPES)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example.test"})
    keys = {"inpost_pl_ready", "zpackages_ready"}
    entry.runtime_data = MagicMock()
    entry.runtime_data.coordinator.config = {CONF_RESOURCES: sorted(keys | obsolete)}
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    sensors = [
        entity for entity in add.call_args.args[0] if isinstance(entity, PackagesSensor)
    ]
    assert {sensor.type for sensor in sensors} == keys


@pytest.mark.asyncio
async def test_pickup_sensor_countdown_and_clearing(hass, freezer):
    """Expose dates on the original numeric entities and refresh on scans."""
    freezer.move_to("2026-12-03T08:00:00Z")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example.test"})
    deadline = "2026-12-03T10:30:00+01:00"
    data = {
        "inpost_pl_ready": 1,
        "zpackages_ready": 0,
        "inpost_pl_ready_tracking": [WAYBILL],
        "inpost_pl_ready_deadlines": {
            WAYBILL: deadline,
            "stale": "2026-12-01T10:30:00+01:00",
        },
    }
    aggregate_package_counts(data)
    coordinator = MagicMock(data=data)
    ready = PackagesSensor(entry, SENSOR_TYPES["inpost_pl_ready"], coordinator)
    total = PackagesSensor(entry, SENSOR_TYPES["zpackages_ready"], coordinator)
    assert ready.extra_state_attributes["tracking_#"] == [WAYBILL]
    assert ready.extra_state_attributes["pickup_deadlines"] == {WAYBILL: deadline}
    assert "pickup_deadlines" not in total.extra_state_attributes
    for sensor in (ready, total):
        assert sensor.unique_id == f"sensor_example.test_{sensor.type}_{entry.entry_id}"
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes["next_pickup_deadline"] == deadline
        assert sensor.extra_state_attributes["pickup_hours_remaining"] == 1.5

    freezer.move_to("2026-12-03T11:00:00Z")
    coordinator.data = dict(data)
    for sensor in (ready, total):
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes["pickup_hours_remaining"] == 0

    coordinator.data = {**data, "inpost_pl_ready_deadlines": {}}
    assert ready.extra_state_attributes["pickup_deadlines"] == {}
    for sensor in (ready, total):
        assert sensor.native_value == 1
        assert sensor.extra_state_attributes["next_pickup_deadline"] is None
        assert sensor.extra_state_attributes["pickup_hours_remaining"] is None


def test_persisted_deadlines_pruned_after_collection():
    """Remove only the collected parcel and retain the other across scans."""
    state = {}
    later = "2026-12-05T10:30:00+01:00"
    data = {
        "inpost_pl_ready": 0,
        "inpost_pl_ready_deadlines": {
            WAYBILL: "2026-12-04T10:30:00+01:00",
            "other": later,
        },
    }
    apply_tracking_state(
        state, data, {"inpost_pl_ready": [WAYBILL, "other"]}, "2026-12-03", 14
    )
    data = {
        "inpost_pl_ready": 0,
        "zpackages_ready": 0,
        "inpost_pl_delivered": 1,
        "inpost_pl_packages": 1,
    }
    apply_tracking_state(
        state,
        data,
        {"inpost_pl_delivered": [WAYBILL], "inpost_pl_delivering": ["courier"]},
        "2026-12-04",
        14,
    )
    aggregate_package_counts(data)
    assert data["inpost_pl_ready_deadlines"] == {"other": later}
    assert data["inpost_pl_ready"] == data["zpackages_ready"] == 1
    assert data["inpost_pl_delivered"] == data["inpost_pl_delivering"] == 1
    assert data["inpost_pl_packages"] == 3
