"""Exercise pickup parsing, failed IMAP responses and sensor lifecycle boundaries."""

import datetime as dt
import threading
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mail_and_packages.const import DOMAIN, SENSOR_TYPES
from custom_components.mail_and_packages.coordinator.helpers import (
    aggregate_package_counts,
)
from custom_components.mail_and_packages.coordinator.tracking import (
    apply_tracking_state,
)
from custom_components.mail_and_packages.sensor import PackagesSensor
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
async def test_pickup_sensor_countdown_and_clearing(hass, freezer):
    """Never retain a restored deadline after the last waiting parcel is gone."""
    freezer.move_to("2026-12-03T08:00:00Z")
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "example.test"})
    coordinator = MagicMock(
        data={"zpackages_pickup_deadline": "2026-12-03T10:30:00+01:00"}
    )
    deadline = PackagesSensor(
        entry, SENSOR_TYPES["zpackages_pickup_deadline"], coordinator
    )
    hours = PackagesSensor(entry, SENSOR_TYPES["zpackages_pickup_hours"], coordinator)
    assert deadline.native_value == dt.datetime.fromisoformat(
        "2026-12-03T10:30:00+01:00"
    )
    assert hours.native_value == 1.5
    freezer.move_to("2026-12-03T11:00:00Z")
    assert hours.native_value == 0
    coordinator.data = {"zpackages_pickup_deadline": None}
    assert deadline.native_value is None
    assert hours.native_value is None
    ready = PackagesSensor(
        entry,
        SENSOR_TYPES["inpost_pl_ready"],
        MagicMock(data={"inpost_pl_ready_tracking": [WAYBILL]}),
    )
    assert ready.extra_state_attributes["tracking_#"] == [WAYBILL]


def test_persisted_deadlines_pruned_after_collection():
    """Drop the date together with the ready waybill and recompute global minimum."""
    state = {}
    data = {
        "inpost_pl_ready": 0,
        "inpost_pl_ready_deadlines": {WAYBILL: "2026-12-04T10:30:00+01:00"},
    }
    apply_tracking_state(state, data, {"inpost_pl_ready": [WAYBILL]}, "2026-12-03", 14)
    aggregate_package_counts(data)
    assert data["zpackages_pickup_deadline"].endswith("+01:00")
    apply_tracking_state(
        state, data, {"inpost_pl_delivered": [WAYBILL]}, "2026-12-04", 14
    )
    aggregate_package_counts(data)
    assert data["inpost_pl_ready_deadlines"] == {}
    assert data["zpackages_pickup_deadline"] is None
