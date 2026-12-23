"""Tests for generic shipper utilities."""

import datetime as dt
import email.header
import re
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    ATTR_BODY,
    ATTR_COUNT,
    ATTR_EMAIL,
    ATTR_SUBJECT,
    ATTR_TRACKING,
    CONF_CUSTOM_SEARCH_RULES,
    CONF_FORWARDING_HEADER,
    MARKETPLACE_CARRIER_TRACKING,
    SENSOR_DATA,
)
from custom_components.mail_and_packages.coordinator import (
    MailDataUpdateCoordinator,
)
from custom_components.mail_and_packages.shippers import generic
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.shippers.generic.helpers import (
    SearchContext,
    _extract_date_from_headers,
    _fetch_date_header_chunk,
    _fetch_single_date_header,
    _filter_emails_by_date,
    _find_cached_date_header,
    _parse_target_date,
)
from custom_components.mail_and_packages.utils.cache import EmailCache
from tests.conftest import (
    _generate_fetch_side_effect,
    _generate_search_side_effect,
)


@pytest.mark.asyncio
async def test_generic_handles_sensor(hass):
    """Test GenericShipper handles_sensor method (Line 48)."""
    assert GenericShipper.handles_sensor("ups_delivered") is True
    assert GenericShipper.handles_sensor("non_existent_sensor") is False


@pytest.mark.asyncio
async def test_generic_shipper_basic(hass):
    """Test GenericShipper basic initialization (Line 43)."""
    shipper = GenericShipper(hass, {})
    assert shipper.name == "generic"


@pytest.mark.asyncio
async def test_ups_delivered_class(hass, mock_imap_ups_delivered):
    """Test UPS delivered email parsing via GenericShipper class."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process(
            mock_imap_ups_delivered,
            "today",
            "ups_delivered",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]


@pytest.mark.asyncio
async def test_ups_delivering_pre_arrival_subjects(hass, mock_imap):
    """Test UPS pre-arrival emails match with both shortened and legacy subject lines."""
    shipper = GenericShipper(hass, {})

    raw_template = (
        'From: "UPS My Choice" <mcinfo@ups.com>\r\n'
        "To: testuser@fake.email\r\n"
        "Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Hi TestUser, your driver is arriving soon.\r\n"
        "Tracking Number: 1Z2345YY0678901234\r\n"
    )

    # Test shortened subject reported in #1467
    email_short = raw_template.format(
        subject="UPS Pre-Arrival: Your Driver is Arriving Soon!"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_short)

    result = await shipper.process(mock_imap, "today", "ups_delivering")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]

    # Test legacy subject with "Follow on a Live Map" suffix
    mock_imap.search.side_effect = _generate_search_side_effect()
    email_legacy = raw_template.format(
        subject="UPS Pre-Arrival: Your Driver is Arriving Soon! Follow on a Live Map"
    )
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_legacy)

    result_legacy = await shipper.process(mock_imap, "today", "ups_delivering")
    assert result_legacy[ATTR_COUNT] == 1
    assert result_legacy[ATTR_TRACKING] == ["1Z2345YY0678901234"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor", "subject"),
    [
        ("ups_delivering", "Ihr Paket kommt heute an"),
        (
            "ups_delivering",
            "UPS Update: Paket ist morgen für die Zustellung terminiert",
        ),
        ("ups_delivered", "UPS Update: Paket wurde zugestellt"),
        (
            "ups_delivered",
            "UPS Zustellbenachrichtigung, Kontrollnummer 1Z2345YY0678901234",
        ),
        (
            "ups_exception",
            "UPS Benachrichtigung bei Ausnahme, Kontrollnummer 1Z2345YY0678901234",
        ),
    ],
)
async def test_ups_german_subjects(hass, mock_imap, sensor, subject):
    """Test German UPS notification emails from pkginfo@ups.com are matched."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )

    encoded = email.header.Header(subject, "utf-8").encode()
    raw_email = (
        'From: "UPS" <pkginfo@ups.com>\r\n'
        "To: testuser@fake.email\r\n"
        f"Subject: {encoded}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Hallo TestUser, Ihr Paket kommt bald.\r\n"
        "Kontrollnummer: 1Z2345YY0678901234\r\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(raw_email)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(mock_imap, "today", sensor)
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor", "subject"),
    [
        ("ups_delivering", "UPS-update: pakket is gepland voor bezorging vandaag"),
        ("ups_delivered", "Uw UPS pakket is bezorgd"),
    ],
)
async def test_ups_dutch_subjects(hass, mock_imap, sensor, subject):
    """Test Dutch UPS notification emails are matched."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )

    raw_email = (
        'From: "UPS" <mcinfo@ups.com>\r\n'
        "To: testuser@fake.email\r\n"
        f"Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Hallo TestUser, uw pakket wordt vandaag bezorgd.\r\n"
        "Trackingnummer: 1Z2345YY0678901234\r\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(raw_email)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(mock_imap, "today", sensor)
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]


@pytest.mark.asyncio
async def test_generic_custom_search_rules_merge_and_no_mutation(hass, mock_imap):
    """Test custom email, subject, and body rules merge additively without mutating SENSOR_DATA."""
    orig_emails = list(SENSOR_DATA["ups_delivering"][ATTR_EMAIL])
    orig_subjects = list(SENSOR_DATA["ups_delivering"][ATTR_SUBJECT])
    orig_has_body = ATTR_BODY in SENSOR_DATA["ups_delivering"]

    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
            CONF_CUSTOM_SEARCH_RULES: {
                "ups_delivering": {
                    ATTR_EMAIL: ["custom@ups.example", orig_emails[0]],
                    ATTR_SUBJECT: ["Custom UPS Subject", orig_subjects[0]],
                    ATTR_BODY: ["custom body phrase"],
                }
            },
        },
    )

    merged = shipper._get_merged_sensor_config(
        "ups_delivering", SENSOR_DATA["ups_delivering"]
    )
    assert "custom@ups.example" in merged[ATTR_EMAIL]
    assert merged[ATTR_EMAIL].count(orig_emails[0]) == 1
    assert "Custom UPS Subject" in merged[ATTR_SUBJECT]
    assert merged[ATTR_SUBJECT].count(orig_subjects[0]) == 1
    assert merged[ATTR_BODY] == ["custom body phrase"]

    # Ensure global SENSOR_DATA was not mutated
    assert SENSOR_DATA["ups_delivering"][ATTR_EMAIL] == orig_emails
    assert SENSOR_DATA["ups_delivering"][ATTR_SUBJECT] == orig_subjects
    assert (ATTR_BODY in SENSOR_DATA["ups_delivering"]) == orig_has_body

    raw_email = (
        'From: "UPS" <custom@ups.example>\r\n'
        "To: testuser@fake.email\r\n"
        "Subject: Custom UPS Subject\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Hello, custom body phrase here.\r\n"
        "Tracking: 1Z2345YY0678901234\r\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(raw_email)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(mock_imap, "today", "ups_delivering")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]


def test_generic_custom_search_rules_edge_cases(hass):
    """Test _get_merged_sensor_config handles non-dict overrides and str/list base bodies."""
    shipper_bad = GenericShipper(
        hass, {CONF_CUSTOM_SEARCH_RULES: {"ups_delivering": "invalid"}}
    )
    assert (
        shipper_bad._get_merged_sensor_config(
            "ups_delivering", SENSOR_DATA["ups_delivering"]
        )
        is SENSOR_DATA["ups_delivering"]
    )

    shipper = GenericShipper(
        hass,
        {
            CONF_CUSTOM_SEARCH_RULES: {
                "test_sensor": {ATTR_BODY: ["extra_body"]},
            }
        },
    )
    merged_str = shipper._get_merged_sensor_config(
        "test_sensor", {ATTR_BODY: "base_str"}
    )
    assert merged_str[ATTR_BODY] == ["base_str", "extra_body"]

    merged_list = shipper._get_merged_sensor_config(
        "test_sensor", {ATTR_BODY: ["base_list"]}
    )
    assert merged_list[ATTR_BODY] == ["base_list", "extra_body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sensor", "subject"),
    [
        ("fedex_delivering", "Your shipment is out for delivery"),
        ("fedex_delivered", "Your shipment was delivered"),
        ("fedex_exception", "FedEx Delivery Exception"),
    ],
)
async def test_fedex_trackingmail_sender_and_subject(hass, mock_imap, sensor, subject):
    """Test FedEx emails from trackingmail@fedex.com and shortened out-for-delivery subject (#1618)."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/fedex/",
            "image_name": "testfilename.jpg",
        },
    )

    raw_email = (
        'From: "FedEx" <trackingmail@fedex.com>\r\n'
        "To: testuser@fake.email\r\n"
        f"Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Tracking number: 123456789012\r\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(raw_email)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(mock_imap, "today", sensor)
    assert result[ATTR_COUNT] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subject",
    [
        "UPS Update: Package Delivered",
        "Actualización de UPS: Paquete entregado",
    ],
)
async def test_ups_update_delivered_subjects(hass, mock_imap, subject):
    """Test current English and Spanish UPS delivered subjects are matched."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )

    raw_email = (
        'From: "UPS" <pkginfo@ups.com>\r\n'
        "To: testuser@fake.email\r\n"
        f"Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Your package has been delivered.\r\n"
        "Tracking Number: 1Z2345YY0678901234\r\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(raw_email)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(mock_imap, "today", "ups_delivered")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1Z2345YY0678901234"]


@pytest.mark.asyncio
async def test_auspost_delivered_subjects(hass, mock_imap):
    """Test Australia Post delivered emails match both shipment and parcel subject lines."""
    shipper = GenericShipper(hass, {})

    raw_template = (
        'From: "Australia Post" <noreply@notifications.auspost.com.au>\r\n'
        "To: testuser@fake.email\r\n"
        "Subject: {subject}\r\n"
        "MIME-Version: 1.0\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        "Your parcel has been delivered.\r\n"
        "Tracking number: 997053641168\r\n"
    )

    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])

    # Test "Your parcel has been delivered"
    email_parcel = raw_template.format(subject="Your parcel has been delivered")
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_parcel)

    result_parcel = await shipper.process(mock_imap, "today", "auspost_delivered")
    assert result_parcel[ATTR_COUNT] == 1

    # Test "Your shipment has been delivered"
    mock_imap.search.side_effect = _generate_search_side_effect()
    email_shipment = raw_template.format(subject="Your shipment has been delivered")
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_shipment)

    result_shipment = await shipper.process(mock_imap, "today", "auspost_delivered")
    assert result_shipment[ATTR_COUNT] == 1


@pytest.mark.asyncio
async def test_fedex_delivered_class(hass, mock_imap_fedex_delivered_with_photo):
    """Test FedEx delivered email parsing via GenericShipper class."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/fedex/",
            "image_name": "testfilename.jpg",
        },
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.generic_delivery_image_extraction",
            return_value=True,
        ),
    ):
        result = await shipper.process(
            mock_imap_fedex_delivered_with_photo,
            "today",
            "fedex_delivered",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["885814254426"]


@pytest.mark.asyncio
async def test_image_extraction_runs_off_event_loop(
    hass, mock_imap_fedex_delivered_with_photo
):
    """generic_delivery_image_extraction must run in an executor thread.

    Regression test: it parses the full email and writes the image with
    blocking file I/O; calling it directly from the coordinator path
    triggers HA's blocking-call-in-event-loop detection. The probe records
    which thread each extraction call runs on and asserts none of them is
    the event-loop thread.

    The probe is installed with ``new=`` (a plain function, not a Mock) on
    purpose: the test harness's ``async_add_executor_job`` wrapper runs
    Mock targets inline on the loop, which would defeat the thread check.
    """
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/fedex/",
            "image_name": "testfilename.jpg",
        },
    )

    loop_thread = threading.get_ident()
    extract_threads: list[int] = []

    def _extract_probe(*args):
        extract_threads.append(threading.get_ident())
        return True

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.generic_delivery_image_extraction",
            new=_extract_probe,
        ),
    ):
        result = await shipper.process(
            mock_imap_fedex_delivered_with_photo,
            "today",
            "fedex_delivered",
        )

    assert result[ATTR_COUNT] == 1
    # The fixture email yields one extraction call per bytes response part.
    assert len(extract_threads) >= 1
    assert all(tid != loop_thread for tid in extract_threads), (
        "generic_delivery_image_extraction ran on the event-loop thread "
        "instead of an executor thread"
    )


@pytest.mark.asyncio
async def test_usps_delivered_class(hass, mock_imap_usps_delivered_individual):
    """Test USPS delivered email parsing via GenericShipper class."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/usps/",
        },
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process(
            mock_imap_usps_delivered_individual,
            "today",
            "usps_delivered",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["92001901755477000000000000"]


@pytest.mark.asyncio
async def test_usps_exception_class(hass, mock_imap_usps_exception):
    """Test USPS exception email parsing via GenericShipper class."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/usps/",
        },
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process(
            mock_imap_usps_exception,
            "today",
            "usps_exception",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["92748902410637553123456789"]


@pytest.mark.asyncio
async def test_generic_sensor_not_found(hass):
    """Test GenericShipper with a sensor not in SENSOR_DATA."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    result = await shipper.process(mock_account, "today", "non_existent_sensor")
    assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
async def test_generic_packages_sensor_skips_search(hass, caplog):
    """Test that *_packages sensors with no email config skip IMAP search."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    # capost_packages is an empty dict in SENSOR_DATA (no email/subject keys)
    result = await shipper.process(mock_account, "today", "capost_packages")
    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []
    # Verify no IMAP search was attempted
    mock_account.search.assert_not_called()
    assert (
        "Skipping email search for capost_packages: no email addresses configured"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_generic_non_packages_sensor_no_email_skips_search(hass, caplog):
    """Test that a non-_packages sensor with no email config also skips IMAP search."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    # poczta_polska_delivered is an empty dict in SENSOR_DATA
    result = await shipper.process(mock_account, "today", "poczta_polska_delivered")
    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []
    mock_account.search.assert_not_called()
    assert (
        "Skipping email search for poczta_polska_delivered: no email addresses configured"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_generic_with_images_and_amazon_mentions(hass):
    """Test GenericShipper with image extraction and Amazon mentions."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )

    # ups_delivered will trigger shipper_name = "ups"
    # which will trigger image extraction

    msg_bytes = b"Subject: Your UPS Package was delivered\n\nYour Amazon order was delivered by UPS. amazon.com/help"
    mock_account = AsyncMock()
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_account.fetch.return_value = MagicMock(
        result="OK",
        lines=[b"RFC822", msg_bytes],
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.generic_delivery_image_extraction",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["1Z123"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text",
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        result = await shipper.process(mock_account, "today", "ups_delivered")
        assert result[ATTR_COUNT] == 1
        assert result["amazon_delivered_by_others"] == 1
        assert result[ATTR_TRACKING] == ["1Z123"]


@pytest.mark.asyncio
async def test_generic_ups_exception(hass):
    """Test GenericShipper with UPS exception."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1"])
    # No body search needed for ups_exception usually, just IDs

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["1Z999"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        result = await shipper.process(mock_account, "today", "ups_exception")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["1Z999"]


@pytest.mark.asyncio
async def test_generic_fedex_exception(hass):
    """Test GenericShipper with FedEx exception (carrier parity with UPS)."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["123456789012"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        result = await shipper.process(mock_account, "today", "fedex_exception")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["123456789012"]


@pytest.mark.asyncio
async def test_generic_image_extraction_no_shipper(hass):
    """Test GenericShipper image extraction logic when no shipper name is found."""
    # Test path where sensor_type doesn't map to a shipper name for image extraction
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1"])

    result = await shipper.process(mock_account, "today", "z_generic_delivered")
    assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
async def test_generic_multiple_emails(hass):
    """Test GenericShipper with multiple emails for a single sensor."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()
    # Mocking search returning 2 email IDs
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1 2"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["1Z123", "1Z456"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        result = await shipper.process(mock_account, "today", "ups_delivered")
        assert result[ATTR_COUNT] == 2
        assert result[ATTR_TRACKING] == ["1Z123", "1Z456"]


@pytest.mark.asyncio
async def test_process_tracking_numbers_invalid_key(hass):
    """Test _process_tracking_numbers with invalid tracking key (Line 135-139)."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    # "non_existent_delivered" splits to "non_existent" -> "non_existent_tracking"
    # which is not in SENSOR_DATA
    result = await shipper._process_tracking_numbers(
        "non_existent_delivered",
        [b"1"],
        mock_account,
    )
    assert result == []


@pytest.mark.asyncio
async def test_setup_image_extraction_not_delivered(hass):
    """Test _setup_image_extraction with non-delivery sensor (Line 153)."""
    shipper = GenericShipper(hass, {})
    result = await shipper._setup_image_extraction("ups_exception", "/path")
    assert result is None


@pytest.mark.asyncio
async def test_generic_forwarded_emails(hass):
    """Test GenericShipper with forwarded emails (Line 70)."""
    shipper = GenericShipper(
        hass,
        {
            "forwarded_emails": ["forward@test.com"],
            "image_path": "test/path/",
        },
    )
    mock_acc = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(mock_acc, "today", "ups_delivered")
        assert "forward@test.com" in mock_search.call_args.kwargs["address"]


@pytest.mark.asyncio
async def test_generic_forwarded_emails_string(hass):
    """Test that a legacy string value for forwarded_emails is normalized to a list."""
    shipper = GenericShipper(
        hass,
        {
            "forwarded_emails": "forward@test.com, other@test.com",
            "image_path": "test/path/",
        },
    )
    mock_acc = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(mock_acc, "today", "ups_delivered")
        search_addresses = mock_search.call_args.kwargs["address"]
        assert "forward@test.com" in search_addresses
        assert "other@test.com" in search_addresses


@pytest.mark.asyncio
async def test_generic_forwarding_header_mode(hass):
    """Test GenericShipper in header mode: forwarded_emails not prepended, header kwarg passed."""
    shipper = GenericShipper(
        hass,
        {
            CONF_FORWARDING_HEADER: "X-SimpleLogin-Original-From",
            "forwarded_emails": ["should-not-appear@example.com"],
            "image_path": "test/path/",
        },
    )
    mock_acc = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(mock_acc, "today", "ups_delivered")
        search_addresses = mock_search.call_args.kwargs["address"]
        assert "should-not-appear@example.com" not in search_addresses
        assert mock_search.call_args.kwargs["header"] == "X-SimpleLogin-Original-From"


@pytest.mark.asyncio
async def test_generic_body_search(hass):
    """Test GenericShipper with body search (Lines 209-211)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_acc = AsyncMock()
    mock_acc.search.return_value = MagicMock(result="OK", lines=[b"1"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text",
            new_callable=AsyncMock,
            return_value=1,
        ) as mock_find,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(1, [b"1"]),
        ) as mock_find_matches,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        # dhl_delivered has "body" in SENSOR_DATA
        result = await shipper.process(mock_acc, "today", "dhl_delivered")
        assert result[ATTR_COUNT] == 1
        assert mock_find.call_count == 1
        assert mock_find_matches.call_count == 1


@pytest.mark.asyncio
async def test_generic_body_search_no_match(hass):
    """Test GenericShipper with body search failing to match."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_acc = AsyncMock()
    mock_acc.search.return_value = MagicMock(result="OK", lines=[b"1"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(0, []),
        ) as mock_find_matches,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
        ) as mock_tracking,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        result = await shipper.process(mock_acc, "today", "dhl_delivered")
        assert result[ATTR_COUNT] == 0
        assert mock_find_matches.call_count == 1
        assert mock_tracking.call_count == 0


@pytest.mark.asyncio
async def test_generic_placeholder_default(hass):
    """Test _copy_generic_placeholder falls back to mail_none.gif (Line 118)."""
    shipper = GenericShipper(hass, {})
    shipper_cfg = {
        "name": "non_existent_courier",
        "image_path": "/fake/path",
        "image_name": "test.gif",
    }

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.anyio.Path.exists",
            return_value=False,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.copyfile",
        ) as mock_copy,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        await shipper._copy_generic_placeholder(shipper_cfg)
        # Verify that it tried to copy mail_none.gif
        assert "mail_none.gif" in mock_copy.call_args[0][0]


@pytest.mark.asyncio
async def test_process_batch(hass):
    """Test process_batch for Generic shipper."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()

    with patch.object(shipper, "process", new_callable=AsyncMock) as mock_process:
        # Mock process to return a result that requires the "sensor not in sensor_res" logic
        async def _mock_process(account, date, sensor, cache, **kwargs):
            if sensor == "ups_delivered":
                # Trigger the coordinator dictionary logic fallback
                return {ATTR_COUNT: 5}
            return {sensor: 0}

        mock_process.side_effect = _mock_process

        sensors = ["ups_delivered"]
        result = await shipper.process_batch(mock_account, "today", sensors, mock_cache)

        assert result["ups_delivered"] == 5


@pytest.mark.asyncio
async def test_process_with_cache(hass):
    """Test Generic shipper processing with EmailCache."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    cache = EmailCache(mock_account)

    # Populate cache for _broad_search_then_filter (Lines 299, etc.)
    # ups_delivered has many subjects, so it will use broad search
    cache._cache_headers["1"] = (
        "OK",
        [b"Subject: Your UPS Package was delivered"],
    )
    cache._cache_rfc822["1"] = (
        "OK",
        [b"RFC822", b"Subject: Your UPS Package was delivered\n\n1Z123"],
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process(
            mock_account, "today", "ups_delivered", cache=cache
        )
        assert result[ATTR_COUNT] == 1


@pytest.mark.asyncio
async def test_generic_image_found(hass):
    """Test GenericShipper when an image is successfully extracted (Line 299)."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )
    mock_account = AsyncMock()
    mock_account.search.return_value = MagicMock(result="OK", lines=[b"1"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.generic_delivery_image_extraction",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["1Z123"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"RFC822", b"body"]),
        ),
        patch.object(
            shipper, "_copy_generic_placeholder", new_callable=AsyncMock
        ) as mock_copy,
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        result = await shipper.process(mock_account, "today", "ups_delivered")
        assert result[ATTR_COUNT] == 1
        # image_found is true, so _copy_generic_placeholder should NOT be called
        mock_copy.assert_not_called()


@pytest.mark.asyncio
async def test_generic_search_coverage_edges(hass):
    """Test GenericShipper coverage for Line 219 and 233."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    # Patch SENSOR_DATA to give ups_delivered only 2 subjects, hitting the 'else' branch
    # but still having a valid camera config (ups_camera).
    modified_sensor_data = generic.SENSOR_DATA.copy()
    modified_sensor_data["ups_delivered"] = {
        **modified_sensor_data["ups_delivered"],
        "subject": ["Subject 1", "Subject 2"],
    }

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.SENSOR_DATA",
            modified_sensor_data,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            side_effect=[
                ("OK", [b"1"]),  # Subject 1 finds ID 1
                ("OK", [b"1"]),  # Subject 2 finds ID 1 again -> Hits Line 219
            ],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"RFC822", b"body"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.generic_delivery_image_extraction",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
        patch.object(shipper, "_copy_generic_placeholder", new_callable=AsyncMock),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._verify_matched_subjects",
            new_callable=AsyncMock,
            side_effect=lambda a, b, c, d, cache=None: b,
        ),
    ):
        # We use 'ups_delivered' because it has a camera entry ('ups_camera')
        result = await shipper.process(mock_account, "today", "ups_delivered")
        # Line 233 hit because image_found = True
        assert result[ATTR_COUNT] == 1


@pytest.mark.asyncio
async def test_process_batch_deduplication(hass):
    """Test process_batch deduplication and tracking aggregation."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()

    async def _mock_process(account, date, sensor, cache, **kwargs):
        if sensor == "ups_delivered":
            return {"ups_delivered": 1, ATTR_TRACKING: ["T1"]}
        if sensor == "ups_delivering":
            return {"ups_delivering": 2, ATTR_TRACKING: ["T1", "T2"], ATTR_COUNT: 2}
        if sensor == "ups_packages":
            return {"ups_packages": 0, ATTR_TRACKING: []}
        if sensor == "fedex_delivered":
            return {"fedex_delivered": 1, ATTR_TRACKING: ["F1"]}
        if sensor == "fedex_delivering":
            return {"fedex_delivering": 1, ATTR_TRACKING: ["F1"]}
        return {sensor: 0, ATTR_TRACKING: []}

    with patch.object(shipper, "process", side_effect=_mock_process):
        sensors = [
            "ups_delivered",
            "ups_delivering",
            "ups_packages",
            "fedex_delivered",
            "fedex_delivering",
        ]
        result = await shipper.process_batch(mock_account, "today", sensors, mock_cache)

        # UPS Deduplication
        assert result["ups_delivered"] == 1
        assert result["ups_delivering"] == 1  # T1 removed (already delivered)
        # ups_packages is a computed total: 1 delivering + 1 delivered = 2
        assert result["ups_packages"] == 2

        # FedEx Deduplication
        assert result["fedex_delivered"] == 1
        assert result["fedex_delivering"] == 0  # F1 removed

        # Tracking Aggregation
        assert set(result[ATTR_TRACKING]) == {"T1", "T2", "F1"}


@pytest.mark.asyncio
async def test_process_batch_retains_exception_tracking(hass, mock_imap_usps_exception):
    """A USPS exception batch retains the exception number for templates.

    The batch must expose usps_exception_tracking (the exception sensor's
    own numbers) so Home Assistant templates can match an exception to a
    later delivery instead of reading the in-transit list.
    """
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/usps/",
        },
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process_batch(
            mock_imap_usps_exception,
            "today",
            ["usps_exception"],
            None,
        )

    assert result["usps_exception"] == 1
    assert result["usps_exception_tracking"] == ["92748902410637553123456789"]
    assert result["_tracking_details"]["usps_exception"] == [
        "92748902410637553123456789"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mock_fixture", "sensor_key", "tracking_number"),
    [
        ("mock_imap_ups_exception", "ups_exception", "1Z9999W99999999999"),
        ("mock_imap_fedex_exception", "fedex_exception", "123456789012"),
        ("mock_imap_walmart_exception", "walmart_exception", "1234567-12345678"),
        (
            "mock_imap_home_depot_exception",
            "home_depot_exception",
            "WK12345678",
        ),
        ("mock_imap_post_nl_exception", "post_nl_exception", "3SABCD123456"),
    ],
)
async def test_process_batch_retains_exception_tracking_per_carrier(
    hass, request, mock_fixture, sensor_key, tracking_number
):
    """Every exception carrier retains its number like USPS does (#1577).

    Until now only USPS (and Amazon, a bespoke shipper) had an exception
    email fixture, so the <prefix>_exception_tracking retention added by
    #1577 had fixture-level proof for USPS alone. These fixtures are
    assembled from each carrier's shipped sender, subject, and tracking
    patterns in const.py; PostNL's is its missed-delivery notice.
    """
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
        ),
    ):
        result = await shipper.process_batch(
            request.getfixturevalue(mock_fixture),
            "today",
            [sensor_key],
            None,
        )

    prefix = sensor_key.removesuffix("_exception")
    assert result[sensor_key] == 1
    assert result[f"{prefix}_exception_tracking"] == [tracking_number]
    assert result["_tracking_details"][sensor_key] == [tracking_number]


@pytest.mark.asyncio
async def test_process_batch_exception_tracking_matches_later_delivery(hass):
    """The same number appears in exception_tracking, then delivered_tracking.

    Scan 1 sees only the exception email; scan 2 sees only the delivered
    email. Templates clear the exception alert by comparing the two lists.
    """
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()
    number = "92748902410637553123456789"

    async def _exception_process(account, date, sensor, cache, **kwargs):
        return {
            "usps_exception": 1,
            ATTR_TRACKING: [number],
            ATTR_COUNT: 1,
        }

    with patch.object(shipper, "process", side_effect=_exception_process):
        exception_result = await shipper.process_batch(
            mock_account, "today", ["usps_exception"], mock_cache
        )

    assert exception_result["usps_exception_tracking"] == [number]

    async def _delivered_process(account, date, sensor, cache, **kwargs):
        return {
            "usps_delivered": 1,
            ATTR_TRACKING: [number],
            ATTR_COUNT: 1,
            "pre_filtered_tracking": [number],
        }

    with patch.object(shipper, "process", side_effect=_delivered_process):
        delivered_result = await shipper.process_batch(
            mock_account, "today", ["usps_delivered"], mock_cache
        )

    assert delivered_result["usps_delivered_tracking"] == [number]
    # The template-clearing comparison the feature exists for.
    assert set(exception_result["usps_exception_tracking"]) & set(
        delivered_result["usps_delivered_tracking"]
    ) == {number}


@pytest.mark.asyncio
async def test_process_batch_exception_tracking_cleared_when_delivered(hass):
    """Same-scan delivery subtracts the number from exception_tracking too.

    The retained list must stay consistent with the exception count when
    batch deduplication removes an already-delivered number.
    """
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()
    number = "1Z999EXCEPTION"

    async def _mock_process(account, date, sensor, cache, **kwargs):
        if sensor == "ups_exception":
            return {
                "ups_exception": 1,
                ATTR_TRACKING: [number],
                ATTR_COUNT: 1,
            }
        if sensor == "ups_delivered":
            return {
                "ups_delivered": 1,
                ATTR_TRACKING: [number],
                ATTR_COUNT: 1,
                "pre_filtered_tracking": [number],
            }
        return {sensor: 0, ATTR_TRACKING: []}

    with patch.object(shipper, "process", side_effect=_mock_process):
        result = await shipper.process_batch(
            mock_account,
            "today",
            ["ups_exception", "ups_delivered"],
            mock_cache,
        )

    assert result["ups_exception"] == 0
    assert result["ups_exception_tracking"] == []
    assert result["ups_delivered_tracking"] == [number]


@pytest.mark.asyncio
async def test_process_batch_dedup_uses_extended_window_delivered(hass):
    """Dedup subtracts packages delivered on PRIOR days, not just today.

    Regression test: ATTR_TRACKING on _delivered sensors holds only
    today's deliveries (the sensor resets at midnight); the dedup set
    must come from pre_filtered_tracking (the extended-window list) or
    packages delivered yesterday stay in _delivering until they age out.
    """
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()

    async def _mock_process(account, date, sensor, cache, **kwargs):
        if sensor == "fedex_delivered":
            # Delivered emails exist for F1+F2 earlier in the window; none today
            return {
                "fedex_delivered": 0,
                ATTR_TRACKING: [],
                "pre_filtered_tracking": ["F1", "F2"],
            }
        if sensor == "fedex_delivering":
            return {
                "fedex_delivering": 2,
                ATTR_TRACKING: ["F1", "F2"],
                ATTR_COUNT: 2,
            }
        return {sensor: 0, ATTR_TRACKING: []}

    with patch.object(shipper, "process", side_effect=_mock_process):
        result = await shipper.process_batch(
            mock_account, "today", ["fedex_delivered", "fedex_delivering"], mock_cache
        )

        assert result["fedex_delivered"] == 0
        assert result["fedex_delivering"] == 0  # F1+F2 delivered on prior days
        assert result["_tracking_details"]["fedex_delivered_window"] == ["F1", "F2"]
        assert "fedex_delivered" not in result["_tracking_details"]
        assert "fedex_delivering" not in result["_tracking_details"]


@pytest.mark.asyncio
async def test_generic_image_reset_on_zero_count(hass):
    """Test GenericShipper camera image resets when count is zero."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/ups/",
            "image_name": "testfilename.jpg",
        },
    )
    mock_account = AsyncMock()

    # Mock _search_for_emails to return count=0, image_found=False
    with (
        patch.object(
            shipper,
            "_search_for_emails",
            new_callable=AsyncMock,
            return_value=(0, [], False),
        ),
        patch.object(
            shipper,
            "_setup_image_extraction",
            new_callable=AsyncMock,
            return_value={
                "name": "ups",
                "image_path": "test/path/ups/",
                "image_name": "testfilename.jpg",
            },
        ),
        patch.object(
            shipper,
            "_copy_generic_placeholder",
            new_callable=AsyncMock,
        ) as mock_copy,
    ):
        result = await shipper.process(mock_account, "today", "ups_delivered")
        assert result[ATTR_COUNT] == 0
        # This is what we are testing: it should be called even if count is 0
        mock_copy.assert_called_once()


@pytest.mark.asyncio
async def test_verify_matched_subjects(hass, caplog):
    """Test _verify_matched_subjects filters emails locally for debugging."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
        new_callable=AsyncMock,
        return_value=("OK", [b"Subject: Your package has been delivered"]),
    ):
        expected_subjects = ["Your package has been delivered"]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"42"], "fedex_delivered", expected_subjects
        )
        assert "Matched email for fedex_delivered (ID 42)" in caplog.text
        assert "Your package has been delivered" in caplog.text
        assert verified == [b"42"]


@pytest.mark.asyncio
async def test_verify_matched_subjects_rejection(hass, caplog):
    """Test _verify_matched_subjects rejects emails that don't match expected subjects."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
        new_callable=AsyncMock,
        return_value=(
            "OK",
            [b"Subject: Your shipment is scheduled for delivery tomorrow 380636585874"],
        ),
    ):
        expected_subjects = [
            "Your package has been delivered",
            "Your packages have been delivered",
            "Your shipment was delivered",
        ]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"42"], "fedex_delivered", expected_subjects
        )
        assert "Subject did not match any expected subjects" in caplog.text
        assert verified == []


@pytest.mark.asyncio
async def test_verify_matched_subjects_with_cache(hass, caplog):
    """Test _verify_matched_subjects uses cache when available."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    cache = EmailCache(mock_account)
    caplog.set_level("DEBUG")

    # Pre-populate the cache
    cache._cache_headers["42"] = (
        "OK",
        [b"Subject: Your UPS Package was delivered"],
    )

    expected_subjects = ["Your UPS Package was delivered"]
    verified = await shipper._verify_matched_subjects(
        mock_account, [b"42"], "ups_delivered", expected_subjects, cache=cache
    )
    assert "Matched email for ups_delivered (ID 42)" in caplog.text
    assert verified == [b"42"]


@pytest.mark.asyncio
async def test_verify_matched_subjects_error(hass, caplog):
    """Test _verify_matched_subjects handles fetch errors gracefully."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
        new_callable=AsyncMock,
        side_effect=OSError("Connection lost"),
    ):
        expected_subjects = ["Some subject"]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"99"], "fedex_delivered", expected_subjects
        )
        assert "Could not fetch subject for email" in caplog.text
        assert verified == []


@pytest.mark.asyncio
async def test_verify_matched_subjects_empty_expected(hass):
    """Test _verify_matched_subjects bypasses filtering when expected_subjects is empty."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    # Pass empty list for expected_subjects
    verified = await shipper._verify_matched_subjects(
        mock_account, [b"123", b"456"], "ups_exception", []
    )

    # Verify that the exact same list of email IDs is returned
    assert verified == [b"123", b"456"]
    # Verify no IMAP fetch calls were made
    mock_account.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_verify_matched_subjects_batch(hass, caplog):
    """Test _verify_matched_subjects uses batch header fetching for multiple IDs."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    batch_lines = [
        (
            b"1 (UID 100 BODY[HEADER.FIELDS (SUBJECT)] {36}",
            b"Subject: Package delivered\r\n\r\n",
        ),
        b")",
        (
            b"2 (UID 101 BODY[HEADER.FIELDS (SUBJECT)] {34}",
            b"Subject: Order shipped\r\n\r\n",
        ),
        b")",
    ]

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers_batch",
        new_callable=AsyncMock,
        return_value=("OK", batch_lines),
    ) as mock_batch:
        expected = ["Package delivered"]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"100", b"101"], "ups_delivered", expected
        )
        assert mock_batch.called
        assert verified == [b"100"]
        assert "Matched email for ups_delivered (ID 100)" in caplog.text
        assert "Email ID 101 rejected for ups_delivered" in caplog.text


@pytest.mark.asyncio
async def test_verify_matched_subjects_batch_failure_fallback(hass, caplog):
    """Test _verify_matched_subjects falls back to scalar fetches when batch fails."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    caplog.set_level("DEBUG")

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers_batch",
            new_callable=AsyncMock,
            side_effect=OSError("Batch fetch error"),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
            new_callable=AsyncMock,
            side_effect=[
                ("OK", [b"Subject: Package delivered\r\n"]),
                ("OK", [b"Subject: Order shipped\r\n"]),
            ],
        ),
    ):
        expected = ["Package delivered"]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"200", b"201"], "fedex_delivered", expected
        )
        assert "Batch header fetch failed, falling back to scalar" in caplog.text
        assert verified == [b"200"]


@pytest.mark.asyncio
async def test_verify_matched_subjects_batch_bytes_and_unmatched(hass, caplog):
    """Test _verify_matched_subjects with byte line responses and fallback for missing UID."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    cache = EmailCache(mock_account)
    caplog.set_level("DEBUG")

    # Line 1: header line with UID 300
    # Line 2: UID 301 is missing from batch lines, triggering single-fetch fallback
    batch_lines = [
        b"* 1 FETCH (UID 300 BODY[HEADER.FIELDS (SUBJECT)] {24}\r\n",
        b"Subject: Item arrived\r\n\r\n",
        b")",
    ]

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers_batch",
            new_callable=AsyncMock,
            return_value=("OK", batch_lines),
        ),
        patch.object(
            cache,
            "fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"Subject: Item arrived\r\n"]),
        ),
    ):
        expected = ["Item arrived"]
        verified = await shipper._verify_matched_subjects(
            mock_account, [b"300", b"301"], "ups_delivered", expected, cache=cache
        )
        assert verified == [b"300", b"301"]


@pytest.mark.asyncio
async def test_verify_matched_subjects_batch_timeout(hass):
    """Test _verify_matched_subjects propagates TimeoutError on batch fetch."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers_batch",
            new_callable=AsyncMock,
            side_effect=TimeoutError(),
        ),
        pytest.raises(TimeoutError),
    ):
        await shipper._verify_matched_subjects(
            mock_account, [b"400", b"401"], "ups_delivered", ["Subject"]
        )


def test_decode_subject_string_with_encoding(hass):
    """Test _decode_subject when decode_header returns a string and an encoding."""
    shipper = GenericShipper(hass, {})
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.decode_header",
        return_value=[("A string instead of bytes", "utf-8")],
    ):
        result = shipper._decode_subject(b"Subject: dummy")
        assert result == "A string instead of bytes"


@pytest.mark.asyncio
async def test_ups_packages_empty_config_skips_imap(hass):
    """Test that ups_packages with empty SENSOR_DATA config skips IMAP search."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
    ) as mock_search:
        # capost_packages still has {} config — skips IMAP
        result = await shipper.process(mock_account, "today", "capost_packages")
        mock_search.assert_not_called()
        assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
async def test_ups_delivering_searches_imap(hass):
    """Test that ups_delivering performs an IMAP search with its own config."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [b""]),
    ) as mock_search:
        await shipper.process(mock_account, "today", "ups_delivering")
        mock_search.assert_called_once()
        call_args = mock_search.call_args
        # Verify UPS emails are passed
        assert "mcinfo@ups.com" in call_args.kwargs["address"]


@pytest.mark.asyncio
async def test_ups_delivering_with_forwarded_emails_includes_both(hass):
    """Test that forwarded_emails are prepended to UPS emails for ups_delivering."""
    shipper = GenericShipper(hass, {"forwarded_emails": ["forwarder@example.com"]})
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [b""]),
    ) as mock_search:
        await shipper.process(mock_account, "today", "ups_delivering")
        mock_search.assert_called_once()
        email_list = mock_search.call_args.kwargs["address"]
        assert "forwarder@example.com" in email_list
        assert "mcinfo@ups.com" in email_list


def test_compute_package_totals(hass):
    """Test _compute_package_totals sets _packages as delivering + delivered for carriers."""
    shipper = GenericShipper(hass, {})
    batch_results = [
        (
            "capost_delivering",
            {"capost_delivering": 3, ATTR_COUNT: 3, ATTR_TRACKING: []},
        ),
        ("capost_delivered", {"capost_delivered": 1, ATTR_COUNT: 1, ATTR_TRACKING: []}),
        ("capost_packages", {"capost_packages": 0, ATTR_COUNT: 0, ATTR_TRACKING: []}),
        (
            "hermes_delivering",
            {"hermes_delivering": 2, ATTR_COUNT: 2, ATTR_TRACKING: []},
        ),
        ("hermes_delivered", {"hermes_delivered": 0, ATTR_COUNT: 0, ATTR_TRACKING: []}),
        ("hermes_packages", {"hermes_packages": 0, ATTR_COUNT: 0, ATTR_TRACKING: []}),
        ("dhl_delivering", {"dhl_delivering": 2, ATTR_COUNT: 2, ATTR_TRACKING: []}),
        ("dhl_delivered", {"dhl_delivered": 1, ATTR_COUNT: 1, ATTR_TRACKING: []}),
        ("dhl_packages", {"dhl_packages": 0, ATTR_COUNT: 0, ATTR_TRACKING: []}),
    ]
    shipper._compute_package_totals(batch_results)

    _, capost_res = next(r for r in batch_results if r[0] == "capost_packages")
    assert capost_res["capost_packages"] == 4  # 3 delivering + 1 delivered
    assert capost_res[ATTR_COUNT] == 4

    _, hermes_res = next(r for r in batch_results if r[0] == "hermes_packages")
    assert hermes_res["hermes_packages"] == 2  # 2 delivering + 0 delivered
    assert hermes_res[ATTR_COUNT] == 2

    _, dhl_res = next(r for r in batch_results if r[0] == "dhl_packages")
    assert dhl_res["dhl_packages"] == 3  # 2 delivering + 1 delivered
    assert dhl_res[ATTR_COUNT] == 3


def test_dhl_delivering_subjects():
    """DHL delivering subjects include 'kommt heute' and not 'ist unterwegs'."""
    delivering = SENSOR_DATA["dhl_delivering"]["subject"]

    assert "kommt heute" in delivering
    assert "ist unterwegs" not in delivering
    assert SENSOR_DATA["dhl_packages"] == {}
    assert "paketankuendigung@dhl.de" in SENSOR_DATA["dhl_delivering"]["email"]
    assert "paketankuendigung@dhl.de" in SENSOR_DATA["dhl_delivered"]["email"]
    assert "zustellung@dhl.de" in SENSOR_DATA["dhl_delivering"]["email"]
    assert "zustellung@dhl.de" in SENSOR_DATA["dhl_delivered"]["email"]


def _load_email(name: str) -> bytes:
    """Read an email fixture."""
    return Path(f"tests/test_emails/{name}").read_bytes()


@pytest.mark.asyncio
async def test_dhl_de_delivering_html_formatting(hass):
    """Test DHL delivering email where body phrase has HTML or markdown tags (issue #1446)."""
    raw_email = _load_email("dhl_de_delivering.eml")
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"RFC822", raw_email]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.email.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"RFC822", raw_email]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.shipper.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [b"RFC822", raw_email]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [b"Subject: Ihre Sendung kommt heute\r\n"],
            ),
        ),
    ):
        result = await shipper.process(mock_account, "today", "dhl_delivering")

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["00340000000000000001"]


@pytest.mark.asyncio
async def test_process_delivering_uses_since_date(hass):
    """_delivering sensors use since_date for their IMAP search."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(
            mock_account, "22-Apr-2026", "ups_delivering", since_date="19-Apr-2026"
        )

    # The search date passed to IMAP should be since_date, not today
    call_date = mock_search.call_args.kwargs["date"]
    assert call_date == "19-Apr-2026"


@pytest.mark.parametrize(
    ("body", "today", "expected_count"),
    [
        ("Estimated delivery: August 31, 2026", dt.date(2026, 8, 31), 1),
        ("Entrega prevista: 31 de agosto de 2026", dt.date(2026, 8, 31), 1),
        ("Estimated delivery: August 31, 2026", dt.date(2026, 8, 30), 0),
    ],
)
@pytest.mark.asyncio
async def test_dhl_delivering_matches_estimated_delivery_date(
    hass, body, today, expected_count
):
    """DHL ODD notices count only when their estimated delivery date is today."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    cache = EmailCache(mock_account)
    cache._cache_rfc822["1"] = (
        "OK",
        [
            b"RFC822",
            (
                "Subject: DHL On Demand Delivery\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n\r\n"
                f"{body}"
            ).encode(),
        ],
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch.object(
            shipper,
            "_verify_matched_subjects",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch.object(
            shipper,
            "_process_tracking_numbers",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_today",
            return_value=today,
        ),
    ):
        result = await shipper.process(
            mock_account,
            "31-Aug-2026",
            "dhl_delivering",
            cache=cache,
        )

    assert result[ATTR_COUNT] == expected_count


@pytest.mark.asyncio
async def test_process_delivered_uses_since_date(hass, tmp_path):
    """_delivered sensors use since_date for tracking dedup and filter today locally.

    A single IMAP search with since_date is performed; today-only delivered count
    and tracking are determined locally from email Date headers.
    """
    shipper = GenericShipper(hass, {"image_path": str(tmp_path)})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [None]),
        ) as mock_search,
        patch.object(hass, "async_add_executor_job", new_callable=AsyncMock),
    ):
        await shipper.process(
            mock_account, "22-Apr-2026", "ups_delivered", since_date="19-Apr-2026"
        )

    assert mock_search.call_count == 1
    # Single call: extended window for tracking deduplication
    assert mock_search.call_args_list[0].kwargs["date"] == "19-Apr-2026"


@pytest.mark.asyncio
async def test_process_delivered_today_local_filtering(hass, tmp_path):
    """Test delivered packages are filtered to today locally without a second search."""
    shipper = GenericShipper(hass, {"image_path": str(tmp_path)})
    mock_account = AsyncMock()

    # Two candidate emails returned from extended search window
    found_data = [b"101 102"]

    # Email 101 date is yesterday (21-Apr-2026), Email 102 date is today (22-Apr-2026)
    def fake_email_fetch_headers_batch(account, chunk):
        lines = [
            (
                b"1 (UID 101 BODY[HEADER.FIELDS (SUBJECT)] {40}",
                b"Subject: Your UPS Package was delivered\r\n\r\n",
            ),
            b")",
            (
                b"2 (UID 102 BODY[HEADER.FIELDS (SUBJECT)] {40}",
                b"Subject: Your UPS Package was delivered\r\n\r\n",
            ),
            b")",
        ]
        return ("OK", lines)

    def fake_email_fetch_batch(account, chunk, parts="(RFC822)"):
        lines = [
            (
                b"1 (UID 101 BODY[HEADER.FIELDS (DATE)] {35}",
                b"Date: Tue, 21 Apr 2026 12:00:00 +0000\r\n\r\n",
            ),
            b")",
            (
                b"2 (UID 102 BODY[HEADER.FIELDS (DATE)] {35}",
                b"Date: Wed, 22 Apr 2026 14:00:00 +0000\r\n\r\n",
            ),
            b")",
        ]
        return ("OK", lines)

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", found_data),
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_batch",
            side_effect=fake_email_fetch_batch,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers_batch",
            side_effect=fake_email_fetch_headers_batch,
        ),
        patch.object(
            shipper,
            "_process_tracking_numbers",
            AsyncMock(side_effect=[["TRACK101", "TRACK102"], ["TRACK102"]]),
        ),
        patch.object(hass, "async_add_executor_job", new_callable=AsyncMock),
    ):
        result = await shipper.process(
            mock_account, "22-Apr-2026", "ups_delivered", since_date="19-Apr-2026"
        )

    # Only one remote IMAP search was executed
    assert mock_search.call_count == 1
    # Full multi-day tracking numbers preserved in pre_filtered_tracking
    assert result["pre_filtered_tracking"] == ["TRACK101", "TRACK102"]
    # Today's tracking numbers and count filtered to today
    assert result[ATTR_TRACKING] == ["TRACK102"]
    assert result[ATTR_COUNT] == 1


@pytest.mark.asyncio
async def test_extract_date_from_headers():
    """Test extracting date object from email Date header."""
    # Valid Date header
    headers = [b"Date: Wed, 22 Apr 2026 14:00:00 +0000\r\n\r\n"]
    extracted = _extract_date_from_headers(headers)
    assert extracted == dt.date(2026, 4, 22)

    # Empty or invalid header
    assert _extract_date_from_headers([]) is None
    assert _extract_date_from_headers([b"Not a valid date"]) is None


@pytest.mark.asyncio
async def test_filter_emails_by_date_scalar_fallback(hass):
    """Test _filter_emails_by_date falls back to scalar when batch fetch fails."""
    mock_account = AsyncMock()
    # Batch fetch raises an exception
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_batch",
            side_effect=OSError("Batch fetch error"),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            side_effect=[
                ("OK", [b"Date: Tue, 21 Apr 2026 12:00:00 +0000\r\n\r\n"]),
                ("OK", [b"Date: Wed, 22 Apr 2026 14:00:00 +0000\r\n\r\n"]),
            ],
        ),
    ):
        matched = await _filter_emails_by_date(
            mock_account,
            [b"101", b"102"],
            "22-Apr-2026",
            "ups",
        )
        assert matched == [b"102"]


@pytest.mark.asyncio
async def test_extract_date_from_headers_edge_cases():
    """Test _extract_date_from_headers with non-bytes and invalid dates."""
    # Non-bytes part
    assert _extract_date_from_headers(["not bytes", ("tuple",)]) is None

    # Date header with unparsable value (triggers ValueError / TypeError)
    headers = [b"Date: InvalidDateValueThatFailsParsing\r\n\r\n"]
    assert _extract_date_from_headers(headers) is None

    # Date header with no timezone
    headers_no_tz = [b"Date: 22 Apr 2026 14:00:00\r\n\r\n"]
    extracted = _extract_date_from_headers(headers_no_tz)
    assert extracted == dt.date(2026, 4, 22)


def test_parse_target_date():
    """Test _parse_target_date parsing 'today', valid format, and invalid fallback."""
    today = dt.date.today()
    assert _parse_target_date("today") == today
    assert _parse_target_date("22-Apr-2026") == dt.date(2026, 4, 22)
    assert _parse_target_date("invalid-date-format") == today


def test_find_cached_date_header():
    """Test _find_cached_date_header finding cached full message and cached date header."""
    cache = EmailCache()
    # Cache hit on RFC822 full message
    cache.store("101", "(RFC822)", ("OK", [b"Full message"]))
    assert _find_cached_date_header(b"101", cache) == [b"Full message"]

    # Cache hit on Date header
    cache.store("102", "(BODY[HEADER.FIELDS (DATE)])", ("OK", [b"Date header"]))
    assert _find_cached_date_header(b"102", cache) == [b"Date header"]

    # Cache miss
    assert _find_cached_date_header(b"999", cache) is None


@pytest.mark.asyncio
async def test_fetch_single_date_header_cache_and_errors():
    """Test _fetch_single_date_header with cache and error handling."""
    mock_account = AsyncMock()
    cache = EmailCache()

    # With cache
    with patch.object(cache, "fetch", new_callable=AsyncMock) as mock_fetch:
        mock_fetch.return_value = ("OK", [b"Date header from cache"])
        res = await _fetch_single_date_header(mock_account, b"101", "ups", cache)
        assert res == [b"Date header from cache"]

    # OSError handled gracefully
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
        side_effect=OSError("Network error"),
    ):
        res = await _fetch_single_date_header(mock_account, b"102", "ups", None)
        assert res is None


@pytest.mark.asyncio
async def test_fetch_date_header_chunk_single_and_batch_coverage():
    """Test _fetch_date_header_chunk with single chunk, timeout, and partial batch."""
    mock_account = AsyncMock()
    cache = EmailCache()

    # Single item chunk (len == 1)
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers._fetch_single_date_header",
        new_callable=AsyncMock,
        return_value=[b"Date header single"],
    ):
        res = await _fetch_date_header_chunk(mock_account, [b"101"], "ups", cache)
        assert res == {b"101": [b"Date header single"]}

    # Single item chunk returning None
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers._fetch_single_date_header",
        new_callable=AsyncMock,
        return_value=None,
    ):
        res = await _fetch_date_header_chunk(mock_account, [b"101"], "ups", cache)
        assert res == {}

    # TimeoutError propagated
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_batch",
            side_effect=TimeoutError("Timed out"),
        ),
        pytest.raises(TimeoutError),
    ):
        await _fetch_date_header_chunk(mock_account, [b"101", b"102"], "ups", cache)

    # Batch fetch with UID 101 parsed and UID 102 falling back to scalar fetch
    def fake_batch_partial(account, chunk, parts):
        lines = [
            (
                b"1 (UID 101 BODY[HEADER.FIELDS (DATE)] {35}",
                b"Date: Wed, 22 Apr 2026 14:00:00 +0000\r\n\r\n",
            ),
            b")",
        ]
        return ("OK", lines)

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_batch",
            side_effect=fake_batch_partial,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers._fetch_single_date_header",
            new_callable=AsyncMock,
            return_value=[b"Date: Wed, 22 Apr 2026 15:00:00 +0000\r\n\r\n"],
        ),
    ):
        headers = await _fetch_date_header_chunk(
            mock_account, [b"101", b"102"], "ups", cache
        )
        assert b"101" in headers
        assert b"102" in headers


@pytest.mark.asyncio
async def test_filter_emails_by_date_empty_and_cached_and_shipper_wrapper(hass):
    """Test _filter_emails_by_date with empty list, cached entries, and shipper wrapper."""
    mock_account = AsyncMock()
    cache = EmailCache()

    # Empty email_ids
    assert await _filter_emails_by_date(mock_account, [], "22-Apr-2026", "ups") == []

    # Cached entry hit and non-matching date
    cache.store(
        "101",
        "(RFC822)",
        ("OK", [b"Date: Wed, 22 Apr 2026 14:00:00 +0000\r\n\r\n"]),
    )
    cache.store(
        "102",
        "(RFC822)",
        ("OK", [b"Date: Tue, 21 Apr 2026 12:00:00 +0000\r\n\r\n"]),
    )

    matched = await _filter_emails_by_date(
        mock_account, [b"101", b"102"], "22-Apr-2026", "ups", cache
    )
    assert matched == [b"101"]

    # When header_data is missing/empty for an email ID in uncached fetch
    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers._fetch_date_header_chunk",
        new_callable=AsyncMock,
        return_value={},
    ):
        empty_header_matched = await _filter_emails_by_date(
            mock_account, [b"999"], "22-Apr-2026", "ups", None
        )
        assert empty_header_matched == []

    # Call GenericShipper._filter_emails_by_date wrapper directly
    shipper = GenericShipper(hass, {})
    shipper_matched = await shipper._filter_emails_by_date(
        mock_account, [b"101", b"102"], "22-Apr-2026", "ups", cache
    )
    assert shipper_matched == [b"101"]


@pytest.mark.asyncio
async def test_process_exception_uses_since_date(hass):
    """_exception sensors use since_date for their IMAP search."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(
            mock_account,
            "22-Apr-2026",
            "walmart_exception",
            since_date="19-Apr-2026",
        )

    call_date = mock_search.call_args.kwargs["date"]
    assert call_date == "19-Apr-2026"


@pytest.mark.asyncio
async def test_process_packages_ignores_since_date(hass):
    """Empty-config _packages sensors do no IMAP search regardless of since_date."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
    ) as mock_search:
        # capost_packages still has {} config — skips IMAP even with since_date
        await shipper.process(
            mock_account,
            "22-Apr-2026",
            "capost_packages",
            since_date="19-Apr-2026",
        )

    mock_search.assert_not_called()


@pytest.mark.asyncio
async def test_ups_delivering_uses_since_date(hass):
    """ups_delivering with real config uses since_date for IMAP search window."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        return_value=("OK", [b""]),
    ) as mock_search:
        await shipper.process(
            mock_account,
            "22-Apr-2026",
            "ups_delivering",
            since_date="19-Apr-2026",
        )

    mock_search.assert_called_once()
    # since_date should be passed as the search date, not the regular date
    assert mock_search.call_args.kwargs["date"] == "19-Apr-2026"


@pytest.mark.asyncio
async def test_aliexpress_delivered_class(hass):
    """Test AliExpress delivered email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch.object(
            shipper,
            "_verify_matched_subjects",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(1, [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["LP123456789DE"],
        ),
    ):
        result = await shipper.process(mock_account, "today", "aliexpress_delivered")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["LP123456789DE"]


@pytest.mark.asyncio
async def test_intelcom_dragonfly_delivered(hass):
    """Test Dragonfly (Intelcom) delivered email parsing."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch.object(
            shipper,
            "_verify_matched_subjects",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(1, [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["INTLCMI19292929"],
        ),
    ):
        result = await shipper.process(mock_account, "today", "intelcom_delivered")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["INTLCMI19292929"]


@pytest.mark.asyncio
async def test_intelcom_dragonfly_delivering(hass):
    """Test Dragonfly (Intelcom) delivering email parsing."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch.object(
            shipper,
            "_verify_matched_subjects",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(1, [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["INTLCMI19292929"],
        ),
    ):
        result = await shipper.process(mock_account, "today", "intelcom_delivering")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["INTLCMI19292929"]


@pytest.mark.asyncio
async def test_purolator_delivering_alternate_subject(hass):
    """Test Purolator delivering email parsing with alternate subject line."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch.object(
            shipper,
            "_verify_matched_subjects",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.find_text_matches",
            new_callable=AsyncMock,
            return_value=(1, [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            new_callable=AsyncMock,
            return_value=["BVH001683614"],
        ),
    ):
        result = await shipper.process(mock_account, "today", "purolator_delivering")
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["BVH001683614"]


@pytest.mark.asyncio
async def test_aliexpress_delivered_2026_format(hass, mock_imap_aliexpress_delivered):
    """Test AliExpress delivered email parsing (2026 subject format)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_aliexpress_delivered,
        "today",
        "aliexpress_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["JY26CAA0D000551012"]


@pytest.mark.asyncio
async def test_aliexpress_with_local_carrier_2026_format(
    hass, mock_imap_aliexpress_with_local_carrier
):
    """Test AliExpress with-local-carrier email is ignored (in-transit, not out for delivery)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_aliexpress_with_local_carrier,
        "today",
        "aliexpress_delivering",
    )
    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_aliexpress_order_shipped_2026_format(
    hass, mock_imap_aliexpress_order_shipped
):
    """Test AliExpress order-shipped email is ignored (in-transit, not out for delivery)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_aliexpress_order_shipped,
        "today",
        "aliexpress_delivering",
    )
    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_purolator_shipment_delivered_2026_format(
    hass, mock_imap_purolator_shipment_delivered
):
    """Test Purolator delivered email parsing (2026 bilingual subject format)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_purolator_shipment_delivered,
        "today",
        "purolator_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["RKP000051945"]


@pytest.mark.asyncio
async def test_purolator_shipment_out_for_delivery_2026_format(
    hass, mock_imap_purolator_shipment_out_for_delivery
):
    """Test Purolator out-for-delivery email parsing (2026 bilingual format)."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_purolator_shipment_out_for_delivery,
        "today",
        "purolator_delivering",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["RKP000051945"]


@pytest.mark.asyncio
async def test_etsy_delivered_class(hass, mock_imap_etsy_delivered):
    """Test Etsy delivered email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_etsy_delivered,
        "today",
        "etsy_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["3869977574"]


@pytest.mark.asyncio
async def test_etsy_on_the_way_class(hass, mock_imap_etsy_on_the_way):
    """Test Etsy on-the-way email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_etsy_on_the_way,
        "today",
        "etsy_delivering",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["3869977574"]


@pytest.mark.asyncio
async def test_shopify_out_for_delivery_class(hass, mock_imap):
    """Test standard Shopify out-for-delivery email parsing via GenericShipper."""
    email_file = await hass.async_add_executor_job(
        Path("tests/test_emails/shopify_on_the_way.eml").read_text
    )
    email_file = email_file.replace(
        "Subject: A shipment from order MC1605 is on the way",
        "Subject: A shipment from order MC1605 is out for delivery",
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_file)

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(
        mock_imap,
        "today",
        "shopify_delivering",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["MC1605"]


@pytest.mark.asyncio
async def test_shopify_delivered_class(hass, mock_imap_shopify_delivered):
    """Test standard Shopify delivered email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_shopify_delivered,
        "today",
        "shopify_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["53495"]


@pytest.mark.parametrize(
    ("subject", "expected_sensor"),
    [
        # Intermediate in-transit statuses must not trigger delivering
        ("Order 8211968327931234: order shipped", None),
        ("Order 8211968327931234: collected by the carrier", None),
        ("Package JY26CAA0D000551012: left the departure region", None),
        ("Package JY26CAA0D000551012: at customs", None),
        ("Package JY26CAA0D000551012 has cleared customs", None),
        ("Package JY26CAA0D000551012: in your country/region", None),
        ("Package HM0000010001198611: in local transit", None),
        ("Package JY26CAA0D000551012: with local carrier", None),
        # Actionable same-day statuses
        ("Package JY26CAA0D000551012 is out for delivery", "aliexpress_delivering"),
        ("Package JY26CAA0D000551012 has been delivered", "aliexpress_delivered"),
        # Non-shipping notifications from the same sender must not match
        ("Order 8211968327931234: order confirmed", None),
        ("Order 8211968327931234: awaiting confirmation", None),
        ("Order 8211968327931234: how did it go?", None),
        ("Your delayed delivery coupon code", None),
    ],
)
def test_aliexpress_2026_subject_patterns(subject, expected_sensor):
    """Each real 2026 AliExpress subject maps to exactly one sensor (or none)."""
    matched = [
        sensor
        for sensor in ("aliexpress_delivered", "aliexpress_delivering")
        if any(
            expected.lower() in subject.lower()
            for expected in SENSOR_DATA[sensor][ATTR_SUBJECT]
        )
    ]
    if expected_sensor is None:
        assert matched == []
    else:
        assert matched == [expected_sensor]


@pytest.mark.parametrize(
    ("subject", "expected_sensor"),
    [
        # 2026 "Purolator shipment <PIN>:" bilingual format
        (
            (
                "Purolator shipment RKP000051945: Your package has been delivered "
                "/Envoi de Purolator RKP000051945 : Votre colis a été livré"
            ),
            "purolator_delivered",
        ),
        (
            (
                "Purolator shipment RKP000051945: Your package is now out for delivery"
                "/ Envoi de Purolator RKP000051945 : Votre colis est en cours de livraison"
            ),
            "purolator_delivering",
        ),
        # Older "Purolator - " format (still observed mid-2025)
        (
            (
                "Purolator - Your shipment is delivered / Votre envoi a été livré"
                "- +/- PIN/NIC:335596611426"
            ),
            "purolator_delivered",
        ),
        (
            (
                "Purolator - Your shipment is out for delivery / Votre envoi est en "
                "voie d'être livré - - PIN/NIC:607828110629"
            ),
            "purolator_delivering",
        ),
        (
            (
                "Purolator - Your shipment is on its way / Votre envoi est en route "
                "- PIN/NIC:335596611426"
            ),
            "purolator_delivering",
        ),
        (
            (
                "Purolator - Your shipment has been picked up / Votre envoi a été "
                "ramassé - PIN/NIC:335596611426"
            ),
            None,
        ),
        # Non-shipping notifications from the same sender must not match
        (
            (
                "Access Your Purolator Your Way Account /Accédez à votre compte "
                "Purolator Votre façon"
            ),
            None,
        ),
        (
            (
                "Verify your email to track and customize your Purolator delivery "
                "preferences/Vérifiez votre adresse courriel pour faire le suivi de "
                "vos préférences de livraison de Purolator et les personnaliser"
            ),
            None,
        ),
        (
            (
                "Purolator PIN/NIC 335596611426  - A summary of your shipment "
                "/ Un résumé de votre envoi"
            ),
            None,
        ),
        ("Shipment Update / Mise à jour d' expédition - PIN/NIC: 335596611426", None),
        (
            (
                "Purolator - Your shipment is ready for pickup / Votre colis est "
                "prêt pour la cueillette - PIN/NIC:335596611426"
            ),
            None,
        ),
    ],
)
def test_purolator_2026_subject_patterns(subject, expected_sensor):
    """Each real Purolator subject maps to exactly one sensor (or none)."""
    matched = [
        sensor
        for sensor in (
            "purolator_delivered",
            "purolator_delivering",
        )
        if any(
            expected.lower() in subject.lower()
            for expected in SENSOR_DATA[sensor][ATTR_SUBJECT]
        )
    ]
    if expected_sensor is None:
        assert matched == []
    else:
        assert matched == [expected_sensor]


@pytest.mark.parametrize(
    ("subject", "expected_sensor"),
    [
        (
            "It's here! Your order from YverInc has been delivered.",
            "etsy_delivered",
        ),
        (
            "Another package for your Etsy order is on the way (Receipt #3869977574)",
            "etsy_delivering",
        ),
        ("Your Etsy order is on the way (Receipt #3620921447)", "etsy_delivering"),
        ("Your Etsy Order dispatched (Receipt #3620921447)", "etsy_delivering"),
        ("And it’s off! Deutsche Post has your order 🚚", "etsy_delivering"),
        ("Ding! Order updates are waiting in the app 📦", "etsy_delivering"),
        # Non-shipping notifications from Etsy senders must not match
        ("Your Etsy Purchase from TheVinc (4106538106)", None),
        ("John Doe, you have a new item to review.", None),
        ("John Doe, did you recently sign into Etsy?", None),
        ("Sports + vintage = winning combo", None),
    ],
)
def test_etsy_subject_patterns(subject, expected_sensor):
    """Each real Etsy subject maps to exactly one sensor (or none)."""
    matched = [
        sensor
        for sensor in ("etsy_delivered", "etsy_delivering")
        if any(
            expected.lower() in subject.lower()
            for expected in SENSOR_DATA[sensor][ATTR_SUBJECT]
        )
    ]
    if expected_sensor is None:
        assert matched == []
    else:
        assert matched == [expected_sensor]


@pytest.mark.parametrize(
    ("subject", "expected_sensor"),
    [
        ("A shipment from order MC1605 is on the way", None),
        ("A shipment from order #24498 is on the way", None),
        ("A shipment from order BAK(2)-563319 is on the way", None),
        ("A shipment from order MC1605 is out for delivery", "shopify_delivering"),
        ("A shipment from order #53495 has been delivered", "shopify_delivered"),
        # Non-shipping mail from Shopify's shared senders must not match
        ("Order #77220 confirmed", None),
        ("Your GreenPan cart? Saved ✅ over on Shop.", None),
        ("Customer account confirmation", None),
    ],
)
def test_shopify_subject_patterns(subject, expected_sensor):
    """Each standard Shopify template subject maps to exactly one sensor."""
    matched = [
        sensor
        for sensor in ("shopify_delivered", "shopify_delivering")
        if any(
            expected.lower() in subject.lower()
            for expected in SENSOR_DATA[sensor][ATTR_SUBJECT]
        )
    ]
    if expected_sensor is None:
        assert matched == []
    else:
        assert matched == [expected_sensor]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 2026 package IDs (letters+digits, 16-18 chars)
        ("Package JY26CAA0D000551012 has been delivered", "JY26CAA0D000551012"),
        ("Package HM0000010001198611: in local transit", "HM0000010001198611"),
        ("Package AP00823271816356: at customs", "AP00823271816356"),
        # UPU S10 format (pre-existing) still matches
        ("Sendung LP123456789DE zugestellt", "LP123456789DE"),
        # Plain 13-digit numeric (pre-existing) still matches
        ("tracking 1234567890123 status", "1234567890123"),
    ],
)
def test_aliexpress_tracking_pattern(text, expected):
    """The AliExpress tracking pattern extracts old and new tracking formats."""
    pattern = SENSOR_DATA["aliexpress_tracking"]["pattern"][0]
    match = re.search(pattern, text)
    assert match is not None
    assert match.group(0) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 2026 alphanumeric PIN (3 letters + 9 digits)
        (
            "Purolator shipment RKP000051945: Your package has been delivered",
            "RKP000051945",
        ),
        # Older alphanumeric PIN format
        ("PIN/NIC:CFY002985537", "CFY002985537"),
        # Numeric PINs (pre-existing pattern) still match
        ("PIN/NIC:335596611426", "335596611426"),
        ("PIN/NIC:607828110629123", "607828110629123"),
    ],
)
def test_purolator_tracking_pattern(text, expected):
    """The Purolator tracking pattern extracts old and new PIN formats."""
    pattern = SENSOR_DATA["purolator_tracking"]["pattern"][0]
    match = re.search(pattern, text)
    assert match is not None
    assert match.group(0) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Subject form
        ("Your Etsy order is on the way (Receipt #3869977574)", "3869977574"),
        # Body form ("Order" and number split across lines)
        ("h001.token )\nOrder\n#3869977574 (\nhttps://etsy.com", "3869977574"),
        # Purchase-receipt style parenthesised number must NOT match
        ("Your Etsy Purchase from TheVinc (4106538106)", None),
    ],
)
def test_etsy_tracking_pattern(text, expected):
    """The Etsy tracking pattern extracts receipt numbers from subject or body."""
    pattern = SENSOR_DATA["etsy_tracking"]["pattern"][0]
    match = re.search(pattern, text)
    if expected is None:
        assert match is None
    else:
        assert match is not None
        assert match.group(1) == expected


@pytest.mark.asyncio
async def test_etsy_carrier_tracking_extraction(hass, mock_imap):
    """A carrier tracking number embedded in a marketplace email is mapped."""
    email_file = await hass.async_add_executor_job(
        Path("tests/test_emails/etsy_on_the_way.eml").read_text
    )
    email_file = email_file.replace(
        "Track your package for the latest updates.",
        "Canada Post tracking number: 1234567890123456",
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_file)

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(mock_imap, "today", "etsy_delivering")

    assert result[ATTR_COUNT] == 1
    assert result["etsy_carrier_tracking"] == {"3869977574": "1234567890123456"}


@pytest.mark.asyncio
async def test_etsy_no_carrier_tracking_is_noop(hass, mock_imap_etsy_on_the_way):
    """Marketplace emails without a carrier tracking number map nothing."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(
        mock_imap_etsy_on_the_way, "today", "etsy_delivering"
    )
    assert result[ATTR_COUNT] == 1
    assert "etsy_carrier_tracking" not in result


@pytest.mark.asyncio
async def test_etsy_carrier_tracking_without_cache(hass, mock_imap):
    """Test carrier tracking extraction when cache is None (hits email_fetch path)."""
    email_file = await hass.async_add_executor_job(
        Path("tests/test_emails/etsy_on_the_way.eml").read_text
    )
    email_file = email_file.replace(
        "Track your package for the latest updates.",
        "Canada Post tracking number: 1234567890123456",
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_file)

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        AsyncMock(return_value=("OK", [b"1"])),
    ):
        result = await shipper.process(
            mock_imap, "today", "etsy_delivering", cache=None
        )

    assert result[ATTR_COUNT] == 1
    assert result["etsy_carrier_tracking"] == {"3869977574": "1234567890123456"}


def test_find_carrier_number_payload_decode_errors():
    """Test _find_carrier_number handles AttributeError and ValueError during payload decode."""
    part1 = MagicMock()
    part1.get_content_type.return_value = "text/plain"
    part1.get_payload.side_effect = AttributeError("No payload")

    part2 = MagicMock()
    part2.get_content_type.return_value = "text/plain"
    part2.get_payload.side_effect = ValueError("Invalid payload")

    part3 = MagicMock()
    part3.get_content_type.return_value = "text/plain"
    part3.get_payload.return_value.decode.return_value = (
        "Canada Post tracking number: 9876543210987654"
    )

    mock_msg = MagicMock()
    mock_msg.walk.return_value = [part1, part2, part3]

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email.message_from_bytes",
        return_value=mock_msg,
    ):
        pattern = re.compile(r"Canada Post tracking number:\s*(\d{16})")
        res = generic._find_carrier_number([b"dummy email bytes"], pattern)
        assert res == "9876543210987654"


@pytest.mark.asyncio
async def test_generic_shipper_process_batch_merges_carrier_tracking(hass):
    """Test process_batch merges multiple sensor _carrier_tracking results."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()

    with patch.object(
        shipper,
        "process",
        AsyncMock(
            side_effect=[
                {
                    ATTR_COUNT: 1,
                    ATTR_TRACKING: ["111"],
                    "etsy_carrier_tracking": {"111": "222"},
                },
                {
                    ATTR_COUNT: 1,
                    ATTR_TRACKING: ["333"],
                    "etsy_carrier_tracking": {"333": "444"},
                },
            ]
        ),
    ):
        res = await shipper.process_batch(
            mock_account,
            "today",
            ["etsy_delivering", "etsy_delivered"],
            cache=AsyncMock(),
        )

    assert res["etsy_carrier_tracking"] == {"111": "222", "333": "444"}


def test_find_carrier_number_non_bytes_and_non_text_parts():
    """Test _find_carrier_number skips non-bytes response parts and non-text MIME parts."""
    part_image = MagicMock()
    part_image.get_content_type.return_value = "image/png"

    part_text = MagicMock()
    part_text.get_content_type.return_value = "text/plain"
    part_text.get_payload.return_value.decode.return_value = (
        "Canada Post tracking number: 1111222233334444"
    )

    mock_msg = MagicMock()
    mock_msg.walk.return_value = [part_image, part_text]

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email.message_from_bytes",
        return_value=mock_msg,
    ):
        pattern = re.compile(r"Canada Post tracking number:\s*(\d{16})")
        # Passing integer 123 (non-bytes) and dummy bytes
        res = generic._find_carrier_number([123, b"dummy email bytes"], pattern)
        assert res == "1111222233334444"


@pytest.mark.asyncio
async def test_collect_carrier_tracking_with_cache_and_empty_tracking(hass):
    """Test _collect_carrier_tracking with cache branch and empty get_tracking branch."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    mock_account = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.fetch.return_value = ("OK", [b"dummy email content"])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.get_tracking",
            AsyncMock(side_effect=[[], ["3869977574"]]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers._find_carrier_number",
            return_value="9999888877776666",
        ),
    ):
        res = await shipper._collect_carrier_tracking(
            "etsy_delivering", [b"1 2"], mock_account, cache=mock_cache
        )

    assert res == {"etsy_carrier_tracking": {"3869977574": "9999888877776666"}}
    mock_cache.fetch.assert_called_once_with(b"2", "(RFC822)")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("A shipment from order #53495 has been delivered", "53495"),
        ("A shipment from order MC1605 is on the way", "MC1605"),
        ("A shipment from order BAK(2)-563319 is on the way", "BAK(2)-563319"),
        ("A shipment from order PP3024 is on the way", "PP3024"),
    ],
)
def test_shopify_tracking_pattern(text, expected):
    """The Shopify tracking pattern extracts the order id from the subject."""
    pattern = SENSOR_DATA["shopify_tracking"]["pattern"][0]
    match = re.search(pattern, text)
    assert match is not None
    assert match.group(1) == expected


@pytest.mark.asyncio
async def test_shopify_carrier_tracking_extraction(hass, mock_imap):
    """The carrier tracking number embedded in a Shopify email is mapped."""
    email_file = await hass.async_add_executor_job(
        Path("tests/test_emails/shopify_on_the_way.eml").read_text
    )
    email_file = email_file.replace(
        "Subject: A shipment from order MC1605 is on the way",
        "Subject: A shipment from order MC1605 is out for delivery",
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_file)

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(mock_imap, "today", "shopify_delivering")
    assert result[ATTR_COUNT] == 1
    assert result["shopify_carrier_tracking"] == {"MC1605": "9443743716845537"}


@pytest.mark.asyncio
async def test_shopify_no_carrier_tracking_is_noop(hass, mock_imap):
    """Shopify emails without a carrier tracking number map nothing."""
    email_file = await hass.async_add_executor_job(
        Path("tests/test_emails/shopify_on_the_way.eml").read_text
    )
    email_file = email_file.replace(
        "Subject: A shipment from order MC1605 is on the way",
        "Subject: A shipment from order MC1605 is out for delivery",
    ).replace("Canada post tracking number: 9443743716845537", "Track your shipment")
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_file)

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(mock_imap, "today", "shopify_delivering")
    assert result[ATTR_COUNT] == 1
    assert "shopify_carrier_tracking" not in result


def test_danish_carrier_patterns():
    """Test matching Danish carrier subjects, emails, and bodies against SENSOR_DATA."""
    # DAO
    dao_del_subj = "Nu kan du hente din pakke fra TestShop"
    dao_del_email = "no-reply@dao.as"
    dao_deliv_body = "Forsendelsen sendes med: DAO-DK-DIREKTE\nTrackingnummer: 12345"

    assert any(s in dao_del_subj for s in SENSOR_DATA["dao_delivered"]["subject"])
    assert dao_del_email in SENSOR_DATA["dao_delivered"]["email"]
    assert any(b in dao_deliv_body for b in SENSOR_DATA["dao_delivering"]["body"])

    # Bring DK
    bring_deliv_email = "noreply@bring.com"
    bring_deliv_subj = "En pakke fra Sender is er på vej"
    bring_del_subj = "Nu kan du hente din pakke fra Sender"

    assert bring_deliv_email in SENSOR_DATA["bring_delivering"]["email"]
    assert any(
        s in bring_deliv_subj for s in SENSOR_DATA["bring_delivering"]["subject"]
    )
    assert bring_deliv_email in SENSOR_DATA["bring_delivered"]["email"]
    assert any(s in bring_del_subj for s in SENSOR_DATA["bring_delivered"]["subject"])

    # PostNord DK
    pn_deliv_email = "no-reply@postnord.com"
    pn_deliv_subj = "Der er nyt om din PostNord-pakke"
    pn_del_subj = "Din PostNord-pakke er klar til afhentning"

    assert pn_deliv_email in SENSOR_DATA["postnord_delivering"]["email"]
    assert any(
        s in pn_deliv_subj for s in SENSOR_DATA["postnord_delivering"]["subject"]
    )
    assert pn_deliv_email in SENSOR_DATA["postnord_delivered"]["email"]
    assert any(s in pn_del_subj for s in SENSOR_DATA["postnord_delivered"]["subject"])

    # Budbee
    budbee_email = "no-reply@budbee.com"
    budbee_subj = "Din ordre fra SENDER er nu registreret hos Budbee"

    assert budbee_email in SENSOR_DATA["budbee_delivering"]["email"]
    assert any(s in budbee_subj for s in SENSOR_DATA["budbee_delivering"]["subject"])

    # Airmee
    airmee_email = "no-reply@airmee.com"
    airmee_deliv_subj = "Levering booket av Amazon med Airmee"
    airmee_del_subj = "Airmee har leveret din pakke"

    assert airmee_email in SENSOR_DATA["airmee_delivering"]["email"]
    assert any(
        s in airmee_deliv_subj for s in SENSOR_DATA["airmee_delivering"]["subject"]
    )
    assert airmee_email in SENSOR_DATA["airmee_delivered"]["email"]
    assert any(s in airmee_del_subj for s in SENSOR_DATA["airmee_delivered"]["subject"])

    # Burd Delivery
    burd_email = "support@burd.dk"
    burd_deliv_subj = "Din pakke fra SENDER"
    burd_del_subj = "Din pakke er leveret"

    assert burd_email in SENSOR_DATA["burd_delivering"]["email"]
    assert any(s in burd_deliv_subj for s in SENSOR_DATA["burd_delivering"]["subject"])
    assert burd_email in SENSOR_DATA["burd_delivered"]["email"]
    assert any(s in burd_del_subj for s in SENSOR_DATA["burd_delivered"]["subject"])

    # GLS Denmark
    gls_deliv_email = "noreply@gls-denmark.com"
    gls_deliv_subj = "GLS pakke"
    gls_del_email = "pakke-shop@pakkeshop.dk"
    gls_del_subj = "Du kan nu hente pakke 12345678"

    assert gls_deliv_email in SENSOR_DATA["gls_delivering"]["email"]
    assert any(s in gls_deliv_subj for s in SENSOR_DATA["gls_delivering"]["subject"])
    assert gls_del_email in SENSOR_DATA["gls_delivered"]["email"]
    assert any(s in gls_del_subj for s in SENSOR_DATA["gls_delivered"]["subject"])


@pytest.mark.asyncio
async def test_royal_mail_out_for_delivery_class(
    hass, mock_imap_royal_out_for_delivery
):
    """Test Royal Mail out for delivery parsing via GenericShipper."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/royal_mail/",
            "image_name": "testfilename.jpg",
        },
    )

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(
            mock_imap_royal_out_for_delivery,
            "today",
            "royal_delivering",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["MA038501234GB"]


@pytest.mark.asyncio
async def test_royal_mail_delivered_class(hass, mock_imap_royal_delivered):
    """Test Royal Mail delivered parsing via GenericShipper."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/royal_mail/",
            "image_name": "testfilename.jpg",
        },
    )

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(
            mock_imap_royal_delivered,
            "today",
            "royal_delivered",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["MA038501234GB"]


@pytest.mark.asyncio
async def test_royal_mail_delivered_alternate_subject_class(
    hass, mock_imap_royal_delivered_alternate
):
    """Test Royal Mail delivered parsing with alternate subject format."""
    shipper = GenericShipper(
        hass,
        {
            "image_path": "test/path/royal_mail/",
            "image_name": "testfilename.jpg",
        },
    )

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.Path.mkdir"
    ):
        result = await shipper.process(
            mock_imap_royal_delivered_alternate,
            "today",
            "royal_delivered",
        )
        assert result[ATTR_COUNT] == 1
        assert result[ATTR_TRACKING] == ["MA038501234GB"]


def test_extract_subject_from_headers_non_bytes(hass):
    """Test _extract_subject_from_headers with non-bytes header parts."""
    shipper = GenericShipper(hass, {})
    # Header containing non-bytes/bytearray part
    assert (
        shipper._extract_subject_from_headers(
            [None, "str"], "ups_delivered", b"1", ["delivered"]
        )
        is False
    )


@pytest.mark.asyncio
async def test_vinted_go_delivered_class(hass, mock_imap_vinted_go_delivered):
    """Test Vinted Go delivered/ready for pickup email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {})
    result = await shipper.process(
        mock_imap_vinted_go_delivered,
        "today",
        "vinted_go_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["1788036855089520"]


@pytest.mark.asyncio
async def test_mondial_relay_delivered_class(hass, mock_imap_mondial_relay_delivered):
    """Test Mondial Relay delivered/ready for pickup email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {})
    result = await shipper.process(
        mock_imap_mondial_relay_delivered,
        "today",
        "mondial_relay_delivered",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["77116398"]


# ---------------------------------------------------------------------------
# eBay, DHL attribution, Shopify store-domain and fixture-pair tests
# ---------------------------------------------------------------------------

EBAY_DHL_ECOMMERCE_NUMBER = "420" + "2" * 28
SHOPIFY_STORE_DHL_NUMBER = "420" + "1" * 26
SHOPIFY_STORE_CARRIER_LINE_NUMBER = "420" + "3" * 26
TEMU_FEDEX_NUMBER = "885814254426"
DHL_WAYBILL = "1234509876"


async def test_ebay_out_for_delivery_class(hass, mock_imap_ebay_out_for_delivery):
    """Test eBay out-for-delivery email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_ebay_out_for_delivery,
        "today",
        "ebay_delivering",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [EBAY_DHL_ECOMMERCE_NUMBER]
    assert result["ebay_carrier_tracking"] == {
        EBAY_DHL_ECOMMERCE_NUMBER: EBAY_DHL_ECOMMERCE_NUMBER,
    }


async def test_ebay_dhl_attribution_end_to_end(hass, mock_imap_ebay_out_for_delivery):
    """An eBay DHL eCommerce shipment is attributed to DHL, not eBay."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(
        mock_imap_ebay_out_for_delivery, "today", "ebay_delivering"
    )

    data = {
        "ebay_delivering": result[ATTR_COUNT],
        "ebay_packages": result[ATTR_COUNT],
        "dhl_delivering": 0,
        "dhl_packages": 0,
        "ebay_carrier_tracking": result["ebay_carrier_tracking"],
    }
    tracking_details = {
        "ebay_delivering": list(result[ATTR_TRACKING]),
        "dhl_delivering": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )
    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    assert data["ebay_delivering"] == 0
    assert data["ebay_packages"] == 0
    assert data["dhl_delivering"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivering"] == [EBAY_DHL_ECOMMERCE_NUMBER]


async def test_shopify_store_domain_delivered_counts(
    hass, mock_imap_shopify_store_delivered
):
    """A Shopify store-domain delivered email is counted as Shopify."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_shopify_store_delivered, "today", "shopify_delivered"
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["12345"]
    assert result["shopify_carrier_tracking"] == {
        "12345": SHOPIFY_STORE_DHL_NUMBER,
    }


async def test_shopify_store_domain_carrier_line_counts(
    hass, mock_imap_shopify_store_carrier_line
):
    """Store mail naming the carrier inline yields its DHL number."""

    # A real server answers the sender-restricted search with nothing for
    # a store-domain sender; only the sender-unrestricted store scan in
    # the shipper finds the email, so model the server that way.
    async def search(*args, **kwargs):
        criteria = " ".join(str(arg) for arg in args)
        res = MagicMock()
        res.result = "OK"
        res.lines = [b""] if "FROM" in criteria else [b"1"]
        return res

    mock_imap_shopify_store_carrier_line.search = AsyncMock(side_effect=search)
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_shopify_store_carrier_line, "today", "shopify_delivered"
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["12346"]
    # The main sender-based flow cannot produce this mapping (no
    # "tracking number:" label); only the fingerprint-gated store scan can.
    assert result["shopify_carrier_tracking"] == {
        "12346": SHOPIFY_STORE_CARRIER_LINE_NUMBER,
    }


async def test_shopify_delivered_store_mail_with_since_date(
    hass, mock_imap_shopify_store_delivered
):
    """The store merge also applies when a since_date window is used."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(
        mock_imap_shopify_store_delivered,
        "16-Mar-2026",
        "shopify_delivered",
        since_date="13-Mar-2026",
    )
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["12345"]


async def test_shopify_store_dhl_attribution_end_to_end(
    hass, mock_imap_shopify_store_delivered
):
    """A store-domain DHL eCommerce delivery is attributed to DHL."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = await shipper.process(
        mock_imap_shopify_store_delivered, "today", "shopify_delivered"
    )

    data = {
        "shopify_delivered": result[ATTR_COUNT],
        "shopify_packages": result[ATTR_COUNT],
        "dhl_delivered": 0,
        "dhl_packages": 0,
        "shopify_carrier_tracking": result["shopify_carrier_tracking"],
    }
    tracking_details = {
        "shopify_delivered": list(result[ATTR_TRACKING]),
        "dhl_delivered": [],
    }

    MailDataUpdateCoordinator._attribute_dhl_marketplace_packages(
        data, tracking_details
    )
    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    assert data["shopify_delivered"] == 0
    assert data["shopify_packages"] == 0
    assert data["dhl_delivered"] == 1
    assert data["dhl_packages"] == 1
    assert tracking_details["dhl_delivered"] == [SHOPIFY_STORE_DHL_NUMBER]


def _shopify_store_ctx(result, cache=None):
    """Build the SearchContext for direct store-merge calls."""
    return SearchContext(
        sensor_type="shopify_delivered",
        config=SENSOR_DATA["shopify_delivered"],
        shipper_cfg=None,
        result=result,
        cache=cache,
    )


async def test_merge_shopify_store_deliveries_adds_store_mail(
    hass, mock_imap_shopify_store_delivered
):
    """The store scan merges a store delivery the sender search missed."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 1
    assert result[ATTR_TRACKING] == ["12345"]
    assert result["shopify_carrier_tracking"] == {
        "12345": SHOPIFY_STORE_DHL_NUMBER,
    }


async def test_merge_shopify_store_deliveries_fingerprint_fallback(
    hass, mock_imap_shopify_store_carrier_line
):
    """Without a tracking-number label the fingerprint number is used."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_carrier_line,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 1
    assert result[ATTR_TRACKING] == ["12346"]
    assert result["shopify_carrier_tracking"] == {
        "12346": SHOPIFY_STORE_CARRIER_LINE_NUMBER,
    }


async def test_merge_shopify_store_deliveries_requires_fingerprint(
    hass, mock_imap_shopify_store_no_fingerprint
):
    """Same subject shape without the fingerprint is not merged."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_no_fingerprint,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 0
    assert result[ATTR_TRACKING] == []
    assert "shopify_carrier_tracking" not in result


async def test_merge_shopify_store_deliveries_skips_counted_tracking(
    hass, mock_imap_shopify_store_delivered
):
    """A store email whose order is already counted is skipped."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: ["12345"]}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        1,
    )

    assert count == 1
    assert "shopify_carrier_tracking" not in result


async def test_merge_shopify_store_deliveries_dedupes_within_scan(
    hass, mock_imap_shopify_store_delivered
):
    """Two copies of the same store email in one scan merge only once."""

    async def search(*args, **kwargs):
        res = MagicMock()
        res.result = "OK"
        res.lines = [b"1 2"]
        return res

    mock_imap_shopify_store_delivered.search = AsyncMock(side_effect=search)
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 1
    assert result[ATTR_TRACKING] == ["12345"]


async def test_merge_shopify_store_deliveries_skips_without_order_ref(hass, mock_imap):
    """A fingerprint email without a Shopify order reference is skipped."""
    email_text = (
        "From: Example Store <help@example-store.com>\n"
        "Subject: Your package has been delivered\n"
        "Content-Type: text/plain; charset=UTF-8\n"
        "\n"
        f"Carrier: DHL eCommerce America {SHOPIFY_STORE_DHL_NUMBER}\n"
    )
    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.uid.return_value = MagicMock(result="OK", lines=[b"1"])
    mock_imap.fetch.side_effect = _generate_fetch_side_effect(email_text)
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 0
    assert result[ATTR_TRACKING] == []


async def test_merge_shopify_store_deliveries_extends_existing_mapping(
    hass, mock_imap_shopify_store_delivered
):
    """Store results extend a carrier mapping the sender search produced."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {
        ATTR_TRACKING: [],
        "shopify_carrier_tracking": {"99999": "SOMEOTHERNUMBER1"},
    }

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [],
        0,
    )

    assert count == 1
    assert result["shopify_carrier_tracking"] == {
        "99999": "SOMEOTHERNUMBER1",
        "12345": SHOPIFY_STORE_DHL_NUMBER,
    }


async def test_merge_shopify_store_deliveries_uses_cache(
    hass, mock_imap_shopify_store_delivered
):
    """With a cache configured the store scan fetches through it."""
    email_bytes = _load_email("shopify_store_delivered.eml")
    cache = MagicMock()
    cache.get_cached.return_value = None
    cache.fetch = AsyncMock(return_value=("OK", [email_bytes]))
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result, cache=cache),
        result,
        [],
        0,
    )

    assert count == 1
    assert result["shopify_carrier_tracking"] == {
        "12345": SHOPIFY_STORE_DHL_NUMBER,
    }


async def test_merge_shopify_store_deliveries_skips_counted_email_id(
    hass, mock_imap_shopify_store_delivered
):
    """A store email the sender search already counted is skipped by ID."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    count = await shipper._merge_shopify_store_deliveries(
        mock_imap_shopify_store_delivered,
        "today",
        None,
        _shopify_store_ctx(result),
        result,
        [b"1"],
        0,
    )

    assert count == 0
    assert result[ATTR_TRACKING] == []
    assert "shopify_carrier_tracking" not in result


async def test_merge_shopify_store_deliveries_skips_non_bytes_parts(
    hass, mock_imap_shopify_store_delivered
):
    """Tuple elements in an IMAP fetch response are skipped, not parsed."""
    email_bytes = _load_email("shopify_store_delivered.eml")
    fetch_result = (
        "OK",
        [(b"1 (UID 1 BODY[] {1234}", email_bytes), email_bytes],
    )
    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    result = {ATTR_TRACKING: []}

    with patch(
        "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
        new_callable=AsyncMock,
        return_value=fetch_result,
    ):
        count = await shipper._merge_shopify_store_deliveries(
            mock_imap_shopify_store_delivered,
            "today",
            None,
            _shopify_store_ctx(result),
            result,
            [],
            0,
        )

    assert count == 1
    assert result[ATTR_TRACKING] == ["12345"]
    assert result["shopify_carrier_tracking"] == {
        "12345": SHOPIFY_STORE_DHL_NUMBER,
    }


async def test_temu_delivered_class(hass, mock_imap_temu_delivered):
    """Test Temu delivered email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(mock_imap_temu_delivered, "today", "temu_delivered")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [TEMU_FEDEX_NUMBER]
    assert result["temu_carrier_tracking"] == {
        TEMU_FEDEX_NUMBER: TEMU_FEDEX_NUMBER,
    }


async def test_temu_fedex_fixture_pair_is_not_double_counted(hass, mock_imap):
    """The Temu/FedEx fixture pair dedupes to the FedEx record."""
    temu_text = _load_email("temu_delivered.eml").decode("utf-8")
    fedex_text = _load_email("fedex_delivered.eml").decode("utf-8")

    async def fetch(email_id, parts):
        # Batch fetches arrive as one call for "1,2": answer with both
        # messages as tuple-typed parts so parse_batch_fetch_lines can
        # route each message back to its UID.
        uid_str = email_id.decode() if isinstance(email_id, bytes) else str(email_id)
        res = MagicMock()
        res.result = "OK"
        if "," in uid_str:
            res.lines = [
                (b"1 (UID 1 BODY[] {1234}", temu_text.encode("utf-8")),
                (b"2 (UID 2 BODY[] {1234}", fedex_text.encode("utf-8")),
            ]
            return res
        content = temu_text if uid_str == "1" else fedex_text
        header = f"{uid_str} (UID {uid_str} BODY[TEXT] {{1234}}".encode()
        res.lines = [header, content.encode("utf-8")]
        return res

    async def search(*args, **kwargs):
        res = MagicMock()
        res.result = "OK"
        res.lines = [b"1 2"]
        return res

    mock_imap.select.return_value = ("OK", [b""])
    mock_imap.search = AsyncMock(side_effect=search)
    mock_imap.fetch.side_effect = fetch

    shipper = GenericShipper(hass, {"image_path": "test/path/"})
    temu_result = await shipper.process(mock_imap, "today", "temu_delivered")
    fedex_result = await shipper.process(mock_imap, "today", "fedex_delivered")

    data = {
        "temu_delivered": temu_result[ATTR_COUNT],
        "temu_packages": temu_result[ATTR_COUNT],
        "fedex_delivered": fedex_result[ATTR_COUNT],
        "fedex_packages": fedex_result[ATTR_COUNT],
        "temu_carrier_tracking": temu_result["temu_carrier_tracking"],
    }
    tracking_details = {
        "temu_delivered": list(temu_result[ATTR_TRACKING]),
        "fedex_delivered": list(fedex_result[ATTR_TRACKING]),
    }

    MailDataUpdateCoordinator._dedupe_marketplace_duplicates(data, tracking_details)

    assert data["temu_delivered"] == 0
    assert data["temu_packages"] == 0
    assert data["fedex_delivered"] == 1
    assert tracking_details["fedex_delivered"] == [TEMU_FEDEX_NUMBER]


async def test_dhl_delivered_class(hass, mock_imap_dhl_delivered):
    """Test DHL Express delivered email parsing via GenericShipper."""
    shipper = GenericShipper(hass, {"image_path": "test/path/"})

    result = await shipper.process(mock_imap_dhl_delivered, "today", "dhl_delivered")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [DHL_WAYBILL]


@pytest.mark.asyncio
async def test_dhl_out_for_delivery_fixture_characterization(hass):
    """Pin current behavior for the existing DHL out-for-delivery fixture.

    The fixture (pre-existing, previously referenced by no test) is a DHL
    On Demand Delivery "Your Delivery Is Today" email. Characterization:
    it counts once as dhl_delivering with the waybill from the body text
    (4212345678, which precedes the table's 4294142591), and it does not
    count as dhl_delivered.
    """
    raw_email = _load_email("dhl_out_for_delivery.eml")
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()
    cache = EmailCache(mock_account)
    cache._cache_rfc822["1"] = ("OK", [b"RFC822", raw_email])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
            new_callable=AsyncMock,
            return_value=("OK", [b"Subject: DHL On Demand Delivery\r\n"]),
        ),
    ):
        result = await shipper.process_batch(
            mock_account,
            "today",
            ["dhl_delivering", "dhl_delivered"],
            cache=cache,
        )

    assert result["dhl_delivering"] == 1
    assert result["dhl_delivered"] == 0
    assert result["_tracking_details"]["dhl_delivering"] == ["4212345678"]
    assert result["_tracking_details"].get("dhl_delivered", []) == []


def test_shopify_marketplace_regex_extracts_full_dhl_ecommerce_number():
    """The shopify carrier regex extracts the full 420 number from label text."""
    pattern = re.compile(MARKETPLACE_CARRIER_TRACKING["shopify"], re.IGNORECASE)
    match = pattern.search(
        f"DHL eCommerce tracking number: {SHOPIFY_STORE_DHL_NUMBER}",
    )
    assert match is not None
    assert match.group(1) == SHOPIFY_STORE_DHL_NUMBER


def test_ebay_marketplace_regex_extracts_full_dhl_ecommerce_number():
    """The ebay carrier regex extracts the full 420 number from sample text."""
    pattern = re.compile(MARKETPLACE_CARRIER_TRACKING["ebay"], re.IGNORECASE)
    match = pattern.search(f"Tracking number: {EBAY_DHL_ECOMMERCE_NUMBER}")
    assert match is not None
    assert match.group(1) == EBAY_DHL_ECOMMERCE_NUMBER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture_name", "sensor_type", "expected_tracking"),
    [
        ("mock_imap_hermes_de_delivered", "hermes_delivered", ["12345678901234"]),
        (
            "mock_imap_hermes_de_delivering_today",
            "hermes_delivering",
            ["98765432109876"],
        ),
    ],
)
async def test_hermes_de(hass, request, fixture_name, sensor_type, expected_tracking):
    """Test Hermes DE email parsing."""
    mock_imap = request.getfixturevalue(fixture_name)
    shipper = GenericShipper(hass, {})
    result = await shipper.process(mock_imap, "today", sensor_type)
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == expected_tracking


@pytest.mark.asyncio
async def test_usps_expected_delivery_by_out_for_delivery(hass, mock_imap):
    """Test USPS 'Expected Delivery by' email with out-for-delivery body matches."""
    raw_email = (
        b"From: auto-reply@tracking.usps.com\r\n"
        b"Subject: USPS Expected Delivery by Saturday, December 19, 2026 arriving by 9:00pm\r\n"
        b"Date: Sat, 19 Dec 2026 06:35:00 -0500\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Your item is out for delivery on December 19, 2026 at 6:10 am in "
        b"PHILADELPHIA, PA. USPS expects to deliver your package today by 9:00pm.\r\n"
        b"Tracking Number: 9400111899223100012345\r\n"
    )
    mock_imap.fetch.side_effect = None
    mock_imap.fetch.return_value = MagicMock(
        result="OK",
        lines=[b"1 FETCH (RFC822 {0})", bytearray(raw_email), b")"],
    )

    shipper = GenericShipper(hass, {})
    result = await shipper.process(mock_imap, "today", "usps_delivering")
    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == ["9400111899223100012345"]


@pytest.mark.asyncio
async def test_usps_expected_delivery_by_estimate_only_ignored(hass, mock_imap):
    """Test USPS 'Expected Delivery by' estimate-only email without out-for-delivery text is ignored."""
    raw_email = (
        b"From: auto-reply@tracking.usps.com\r\n"
        b"Subject: USPS Expected Delivery by Monday, December 21, 2026 arriving by 9:00pm\r\n"
        b"Date: Sat, 19 Dec 2026 06:35:00 -0500\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Your item is in transit to the next facility. "
        b"USPS expects to deliver your package by 9:00pm.\r\n"
        b"Tracking Number: 9400111899223100012345\r\n"
    )
    mock_imap.fetch.side_effect = None
    mock_imap.fetch.return_value = MagicMock(
        result="OK",
        lines=[b"1 FETCH (RFC822 {0})", bytearray(raw_email), b")"],
    )

    shipper = GenericShipper(hass, {})
    result = await shipper.process(mock_imap, "today", "usps_delivering")
    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []
