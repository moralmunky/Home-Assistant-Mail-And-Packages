"""Tests for Amazon shipper utilities."""

import datetime as dt
import email
import os
import re
import time
from contextlib import contextmanager
from email.header import Header
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    AMAZON_ATTEMPTED,
    AMAZON_ATTEMPTED_COUNT,
    AMAZON_ATTEMPTED_ORDER,
    AMAZON_ATTEMPTED_SUBJECT_LIST,
    AMAZON_DELIVERED,
    AMAZON_DELIVERED_ORDER,
    AMAZON_DELIVERING,
    AMAZON_EXCEPTION,
    AMAZON_EXCEPTION_ORDER,
    AMAZON_HUB,
    AMAZON_HUB_CODE,
    AMAZON_ORDER,
    AMAZON_ORDER_DETAILS,
    AMAZON_OTP,
    AMAZON_OTP_CODE,
    AMAZON_OTP_DELIVERY_DATE,
    AMAZON_OTP_DELIVERY_WINDOW,
    AMAZON_OTP_DELIVERY_WINDOW_END,
    AMAZON_OTP_DELIVERY_WINDOW_START,
    AMAZON_OTP_ORDER,
    AMAZON_OTP_REGEX,
    AMAZON_PACKAGES,
    ATTR_COUNT,
    CONF_FORWARDING_HEADER,
)
from custom_components.mail_and_packages.shippers.amazon import AmazonShipper
from custom_components.mail_and_packages.shippers.amazon.helpers import (
    _extract_hub_hold_deadline,
    _is_amazon_delivered,
    _is_hub_email_active,
)
from custom_components.mail_and_packages.shippers.amazon.search import (
    _extract_amazon_otp_code,
    _extract_amazon_otp_details,
    _extract_window_details,
    _format_window_time,
    _format_window_time_24h,
)
from custom_components.mail_and_packages.utils.amazon import (
    _extract_hub_code,
    amazon_date_regex,
    amazon_date_search,
    amazon_email_addresses,
    parse_amazon_arrival_date,
)
from custom_components.mail_and_packages.utils.cache import EmailCache


@pytest.mark.asyncio
async def test_amazon_shipper_basic(hass):
    """Test AmazonShipper basic initialization."""
    shipper = AmazonShipper(hass, {})
    assert shipper.name == "amazon"


@pytest.mark.asyncio
async def test_amazon_otp(hass):
    """Test the amazon_otp function via AmazonShipper."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    # Define a mock regex pattern that expects a "Code: <numbers>" format
    mock_regex = r"(Code: )(\d{6})"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2024, 12, 19),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.amazon_email_addresses",
            return_value=["fwd@test.com"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.AMAZON_OTP_SUBJECT",
            "Amazon OTP",
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.AMAZON_OTP_REGEX",
            mock_regex,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):
        # Scenario 1: Successful Extraction (Single Part)
        mock_search.return_value = ("OK", [b"1"])
        msg_text = "Subject: OTP\n\nCode: 123456"
        mock_fetch.return_value = ("OK", [bytearray(msg_text.encode())])

        result = await shipper.process(mock_account, "today", AMAZON_OTP)
        assert result[AMAZON_OTP] == 1
        assert result[AMAZON_OTP_CODE] == ["123456"]

        # Scenario 2: Successful Extraction (Multipart)
        mock_search.return_value = ("OK", [b"2"])
        msg = MIMEMultipart()
        msg.attach(MIMEText("Code: 654321", "plain"))
        mock_fetch.return_value = ("OK", [bytearray(msg.as_bytes())])

        result = await shipper.process(mock_account, "today", AMAZON_OTP)
        assert result[AMAZON_OTP] == 1
        assert result[AMAZON_OTP_CODE] == ["654321"]

        # Scenario 3: No Match found
        mock_search.return_value = ("OK", [b"3"])
        msg_no_match = "Subject: OTP\n\nNo code here."
        mock_fetch.return_value = ("OK", [bytearray(msg_no_match.encode())])

        result = await shipper.process(mock_account, "today", AMAZON_OTP)
        assert result[AMAZON_OTP] == 0
        assert result[AMAZON_OTP_CODE] == []


@pytest.mark.asyncio
async def test_amazon_otp_extracts_spanish_code_from_visible_html(hass):
    """Amazon OTP ignores CSS numbers and extracts the Spanish visible code."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    message = MIMEMultipart()
    message.attach(
        MIMEText(
            """
            <html>
              <head><style>.delivery { z-index: 123456; }</style></head>
              <body>Tu contraseña temporal es: <strong>654321</strong></body>
            </html>
            """,
            "html",
        )
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 9, 5),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(message.as_bytes())]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_OTP)

    assert result == {AMAZON_OTP: 1, AMAZON_OTP_CODE: ["654321"]}


def test_extract_amazon_otp_code_spanish_single_use_phrase():
    """The single-use Spanish OTP phrase from #1556 extracts the code."""
    message = MIMEText(
        "Tu contraseña de un solo uso es: 654321\nGracias por tu pedido.",
        "plain",
        "utf-8",
    )

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "654321"


def test_extract_amazon_otp_code_ignores_script_numbers():
    """OTP extraction ignores numbers inside HTML script elements."""
    message = MIMEText(
        """
        <html>
          <head>
            <script>var trackingId = 111111;</script>
            <style>.delivery { z-index: 222222; }</style>
          </head>
          <body>Tu contraseña temporal es: <strong>654321</strong></body>
        </html>
        """,
        "html",
    )

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "654321"

    script_only = MIMEText(
        "<html><head><script>var trackingId = 111111;</script></head>"
        "<body>Tu pedido está en camino.</body></html>",
        "html",
    )

    assert _extract_amazon_otp_code(script_only, AMAZON_OTP_REGEX) is None


def test_extract_amazon_otp_code_bare_line_fallback():
    """A code alone on its own line still matches, as before #1556."""
    message = MIMEText(
        "Your Amazon package is out for delivery.\n123456\nShow this code to the driver.",
        "plain",
    )

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "123456"


def _out_for_delivery_email_bytes() -> bytes:
    """Read the sanitized out-for-delivery OTP fixture."""
    return Path("tests/test_emails/amazon_otp_out_for_delivery.eml").read_bytes()


def _delivery_attempted_email_bytes() -> bytes:
    """Read the sanitized delivery attempted fixture."""
    return Path("tests/test_emails/amazon_delivery_attempted.eml").read_bytes()


def _attempted_chain_out_for_delivery_bytes() -> bytes:
    """Read the out-for-delivery fixture linked to the attempted order."""
    return Path(
        "tests/test_emails/amazon_delivery_attempted_out_for_delivery.eml"
    ).read_bytes()


def _attempted_chain_delivered_bytes() -> bytes:
    """Read the delivered fixture linked to the attempted order."""
    return Path(
        "tests/test_emails/amazon_delivery_attempted_delivered.eml"
    ).read_bytes()


def test_extract_amazon_otp_details_out_for_delivery():
    """OTP delivery details come from a sanitized out-for-delivery email."""
    message = email.message_from_bytes(_out_for_delivery_email_bytes())

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "123456"
    assert _extract_amazon_otp_details(message) == {
        AMAZON_OTP_DELIVERY_WINDOW: "1 PM - 4 PM",
        AMAZON_OTP_DELIVERY_WINDOW_START: "13:00",
        AMAZON_OTP_DELIVERY_WINDOW_END: "16:00",
        AMAZON_OTP_ORDER: "111-1234567-1234567",
        AMAZON_OTP_DELIVERY_DATE: "2026-11-06",
    }


@pytest.mark.asyncio
async def test_amazon_otp_out_for_delivery(hass):
    """An out-for-delivery subject email yields code, date, and window."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    email_bytes = _out_for_delivery_email_bytes()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 11, 6),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(email_bytes)]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_OTP)

    # The out-for-delivery format is searched, not just the OTP subject.
    searched_subjects = mock_search.call_args.args[3]
    assert "Out for delivery" in searched_subjects
    assert result == {
        AMAZON_OTP: 1,
        AMAZON_OTP_CODE: ["123456"],
        AMAZON_OTP_DELIVERY_WINDOW: ["1 PM - 4 PM"],
        AMAZON_OTP_DELIVERY_WINDOW_START: ["13:00"],
        AMAZON_OTP_DELIVERY_WINDOW_END: ["16:00"],
        AMAZON_OTP_ORDER: ["111-1234567-1234567"],
        AMAZON_OTP_DELIVERY_DATE: ["2026-11-06"],
    }


@pytest.mark.asyncio
async def test_amazon_otp_spanish_subject_and_single_use_phrase(hass):
    """A Spanish OTP email is found via its subject and phrase (#1556)."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    content = (
        b"Subject: Llega hoy: Tu pedido de Amazon\n\n"
        b"Tu contrase\xc3\xb1a de un solo uso es: 654321\n"
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 9, 5),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(content)]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_OTP)

    # The Spanish arriving-today subject from #1556 is searched, like the
    # out-for-delivery subject above.
    searched_subjects = mock_search.call_args.args[3]
    assert "Llega hoy:" in searched_subjects
    assert result == {AMAZON_OTP: 1, AMAZON_OTP_CODE: ["654321"]}


def _german_out_for_delivery_email_bytes() -> bytes:
    """Build an amazon.de out-for-delivery email shaped like a real one.

    The window and an explanatory sentence are in the plain-text part; the
    code itself only appears in the HTML part, in bold.
    """
    message = MIMEMultipart("alternative")
    message["Subject"] = Header("In Zustellung: „Testartikel“", "utf-8").encode()
    message["From"] = "shipment-tracking@amazon.de"
    message["Date"] = "Fri, 06 Nov 2026 10:01:00 +0100"
    message.attach(
        MIMEText(
            "Paket befindet sich in Zustellung!\r\n\r\n"
            "Zustellung heute 14h - 17h\r\n\r\n"
            "Bestellnr.\r\n305-1234567-1234567\r\n\r\n"
            "Aus Sicherheitsgründen muss der Empfänger dieses Einmalpasswort "
            "dem Fahrer persönlich mitteilen, um das Paket zu erhalten.\r\n",
            "plain",
            "utf-8",
        )
    )
    message.attach(
        MIMEText(
            "<html><body>"
            '<span class="rio-text">Zustellung heute 14h - 17h</span>'
            "<table><tr><td>Dein Einmalpasswort lautet <b>123456</b></td></tr>"
            "</table></body></html>",
            "html",
            "utf-8",
        )
    )
    return message.as_bytes()


@pytest.mark.asyncio
async def test_amazon_otp_german_out_for_delivery(hass):
    """An amazon.de "In Zustellung" email yields code, date, and window."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 11, 6),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(_german_out_for_delivery_email_bytes())]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_OTP)

    searched_subjects = mock_search.call_args.args[3]
    assert "In Zustellung:" in searched_subjects
    assert result == {
        AMAZON_OTP: 1,
        AMAZON_OTP_CODE: ["123456"],
        AMAZON_OTP_DELIVERY_WINDOW: ["14h - 17h"],
        AMAZON_OTP_DELIVERY_WINDOW_START: ["14:00"],
        AMAZON_OTP_DELIVERY_WINDOW_END: ["17:00"],
        AMAZON_OTP_ORDER: ["305-1234567-1234567"],
        AMAZON_OTP_DELIVERY_DATE: ["2026-11-06"],
    }


def test_extract_amazon_otp_code_german_phrase_ignores_explanation():
    """The German sentence explaining the OTP holds no code; only the phrase counts."""
    message = MIMEText(
        "Aus Sicherheitsgründen muss der Empfänger dieses Einmalpasswort dem "
        "Fahrer persönlich mitteilen.\nDein Einmalpasswort lautet 654321\n",
        "plain",
        "utf-8",
    )

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "654321"


def test_format_window_time_24h_variants():
    """German 24-hour window times format as HH:MM, invalid ones are rejected."""
    assert _format_window_time_24h("14h") == "14:00"
    assert _format_window_time_24h("9:30 Uhr") == "09:30"
    assert _format_window_time_24h("24h") is None
    assert _format_window_time_24h("14") is None


def test_extract_window_details_german_with_minutes():
    """A German window with minutes and "Uhr" is read as well."""
    details = {}
    _extract_window_details("Zustellung heute 9:30 Uhr – 12 Uhr", details)
    assert details[AMAZON_OTP_DELIVERY_WINDOW] == "9:30 Uhr - 12 Uhr"
    assert details[AMAZON_OTP_DELIVERY_WINDOW_START] == "09:30"
    assert details[AMAZON_OTP_DELIVERY_WINDOW_END] == "12:00"


def test_format_window_time_variants():
    """Window times format as 24-hour, with invalid values rejected."""
    assert _format_window_time("1 PM") == "13:00"
    assert _format_window_time("1:30 PM") == "13:30"
    assert _format_window_time("13 PM") is None


def test_extract_window_details_keeps_first_window():
    """A second window in a later message part does not replace the first."""
    details = {}
    _extract_window_details("Arriving today 1 PM - 4 PM", details)
    _extract_window_details("Arriving today 2 PM - 5 PM", details)
    assert details[AMAZON_OTP_DELIVERY_WINDOW] == "1 PM - 4 PM"
    assert details[AMAZON_OTP_DELIVERY_WINDOW_START] == "13:00"
    assert details[AMAZON_OTP_DELIVERY_WINDOW_END] == "16:00"


def test_extract_amazon_otp_details_bad_date():
    """A Date header that cannot be parsed yields no delivery date."""
    message = EmailMessage()
    message["Date"] = "not-a-date"
    message.set_content("Your one-time password is 123456\n")

    assert _extract_amazon_otp_details(message) == {}


def test_extract_amazon_otp_skips_non_bytes_payload():
    """Amazon OTP skips text MIME parts without a decoded byte payload."""
    part = MagicMock()
    part.get_content_type.return_value = "text/plain"
    part.get_payload.return_value = None
    message = MagicMock()
    message.walk.return_value = [part]

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) is None


def test_extract_amazon_otp_falls_back_for_unknown_charset():
    """Amazon OTP decodes as UTF-8 when the declared charset is unknown."""
    part = MagicMock()
    part.get_content_type.return_value = "text/plain"
    part.get_payload.return_value = "Tu contraseña temporal es: 654321".encode()
    part.get_content_charset.return_value = "unknown-amazon-charset"
    message = MagicMock()
    message.walk.return_value = [part]

    assert _extract_amazon_otp_code(message, AMAZON_OTP_REGEX) == "654321"


@pytest.mark.asyncio
async def test_amazon_hub(hass, mock_imap_amazon_the_hub):
    """Test handling of amazon hub codes."""
    shipper = AmazonShipper(hass, {"amazon_fwds": ""})
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.get_today",
        return_value=dt.date(2020, 9, 25),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub, "today", AMAZON_HUB)
        assert result[AMAZON_HUB] == 1
        assert result[AMAZON_HUB_CODE] == ["123456"]

    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("BAD", []),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub, "today", AMAZON_HUB)
        assert result == {AMAZON_HUB_CODE: [], AMAZON_HUB: 0}

    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [None]),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub, "today", AMAZON_HUB)
        assert result == {AMAZON_HUB_CODE: [], AMAZON_HUB: 0}


@pytest.mark.asyncio
async def test_amazon_hub_2(hass, mock_imap_amazon_the_hub_2):
    """Test handling of amazon hub codes."""
    shipper = AmazonShipper(hass, {"amazon_fwds": ""})
    # Test successful parsing with the fixture
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.get_today",
        return_value=dt.date(2020, 9, 25),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub_2, "today", AMAZON_HUB)
        assert result[AMAZON_HUB] == 1
        assert result[AMAZON_HUB_CODE] == ["123456"]

    # Test "BAD" search response
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("BAD", []),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub_2, "today", AMAZON_HUB)
        assert result == {AMAZON_HUB_CODE: [], AMAZON_HUB: 0}

    # Test "OK" search response but with no email IDs
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b""]),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub_2, "today", AMAZON_HUB)
        assert result == {AMAZON_HUB_CODE: [], AMAZON_HUB: 0}


@pytest.mark.asyncio
async def test_amazon_mixed_orders_shipped_vs_delivered():
    """Test Amazon orders with some delivered and some still in transit."""
    # Test the package counting logic directly
    shipped_packages = {
        "111-1111111-1111111": 1,
        "222-2222222-2222222": 2,
        "333-3333333-3333333": 1,
    }
    delivered_packages = {
        "222-2222222-2222222": 1,
    }

    in_transit_packages = 0
    for order_id, shipped_count in shipped_packages.items():
        delivered_count = delivered_packages.get(order_id, 0)
        in_transit_count = max(0, shipped_count - delivered_count)
        in_transit_packages += in_transit_count

    assert in_transit_packages == 3


@pytest.mark.asyncio
async def test_amazon_delivered_with_order_in_body(hass):
    """Test Amazon delivered emails with order numbers in the body."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):
        mock_search.return_value = ("OK", [b"1 2"])

        async def _mock_fetch(account, email_id, parts):
            if email_id == "1":
                content = (
                    b"Subject: Delivered: 1\n\nOrder 111-1111111-1111111 delivered."
                )
            else:
                content = (
                    b"Subject: Delivered: 2\n\nOrder 111-1111111-1111111 delivered."
                )
            return ("OK", [bytearray(content)])

        mock_fetch.side_effect = _mock_fetch

        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert result[AMAZON_PACKAGES] == 0


@pytest.mark.asyncio
async def test_amazon_shipped_minus_delivered_with_body_orders(hass):
    """Test Amazon package counting with shipped minus delivered (order numbers in body)."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):

        async def _mock_search(account, addresses, date, subject):
            if "Shipped" in subject:
                return ("OK", [b"1 2"])
            if "Delivered" in subject:
                return ("OK", [b"3 4"])
            return ("OK", [b""])

        mock_search.side_effect = _mock_search

        async def _mock_fetch(account, email_id, parts):
            emails = {
                "1": b"Subject: Shipped: 1\n\nOrder 111-1111111-1111111 shipped.\nArriving today",
                "2": b"Subject: Shipped: 2\n\nOrder 111-1111111-1111111 shipped.\nArriving today",
                "3": b"Subject: Delivered: 1\n\nOrder 111-1111111-1111111 delivered.",
                "4": b"Subject: Delivered: 2\n\nOrder 111-1111111-1111111 delivered.",
            }
            content = emails.get(email_id, b"")
            return ("OK", [bytearray(content)])

        mock_fetch.side_effect = _mock_fetch

        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        # 1 unique order ID (111-1111111-1111111) was shipped and delivered.
        # So in-transit should be 0.
        assert result[AMAZON_PACKAGES] == 0


@pytest.mark.asyncio
async def test_amazon_search_no_data(hass):
    """Test Amazon search when no emails are found."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [None]),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert result[AMAZON_PACKAGES] == 0


def test_amazon_date_search():
    """Test the amazon_date_search helper function."""
    mock_patterns = ["end_pattern_1", "end_pattern_2"]

    # Scenario 1: Pattern is found
    msg_match = "The date is end_pattern_1"
    assert amazon_date_search(msg_match, mock_patterns) == 12

    # Scenario 2: Pattern is found (checking second pattern in list)
    msg_match_2 = "The date is end_pattern_2"
    assert amazon_date_search(msg_match_2, mock_patterns) == 12

    # Scenario 3: No pattern is found
    msg_no_match = "The date is not here"
    assert amazon_date_search(msg_no_match, mock_patterns) == -1


def test_amazon_date_regex():
    """Test the amazon_date_regex helper function."""
    mock_patterns = [
        r"Arriving between (\d{1,2}:\d{2})",
        r"Expected delivery: (\w+)",
        r"Just a match",
    ]

    # Scenario 1: Match first pattern
    msg_1 = "Your package is Arriving between 10:00 and 12:00"
    assert amazon_date_regex(msg_1, mock_patterns) == "10:00"

    # Scenario 2: Match second pattern
    msg_2 = "Status update. Expected delivery: Monday"
    assert amazon_date_regex(msg_2, mock_patterns) == "Monday"

    # Scenario 3: No match
    msg_3 = "No dates here"
    assert amazon_date_regex(msg_3, mock_patterns) is None

    # Scenario 4: Pattern matches but has no capture groups
    msg_4 = "This is Just a match in text"
    assert amazon_date_regex(msg_4, mock_patterns) is None


@pytest.mark.asyncio
async def test_amazon_hub_more_coverage(hass):
    """Test amazon_hub coverage for processed IDs."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            return_value=("OK", [b"1 1"]),
        ),  # Duplicate ID
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            side_effect=[("OK", [None, b"raw"]), ("OK", [None, b"raw"])],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.helpers._extract_hub_code",
            return_value="123456",
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2020, 9, 25),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_HUB)
        assert result[AMAZON_HUB] == 1  # Deduplicated
        assert result[AMAZON_HUB_CODE] == ["123456"]


@pytest.mark.asyncio
async def test_amazon_parsing_more_coverage(hass, caplog):
    """Test more Amazon parsing code paths."""
    # 1. _extract_hub_code with empty subject/body
    result = _extract_hub_code("", "regex", "", "regex")
    assert result == ""

    # 2. amazon_email_addresses with domains containing @
    addresses = amazon_email_addresses(fwds="fwd@amazon.com", domain="amazon.com")
    assert "fwd@amazon.com" in addresses
    assert "shipment-tracking@amazon.com" in addresses

    # 3. parse_amazon_arrival_date (async)
    with patch(
        "custom_components.mail_and_packages.utils.amazon.dateparser.parse",
        return_value=dt.datetime(2026, 1, 1),
    ):
        result = await parse_amazon_arrival_date(
            hass,
            "Arriving Tomorrow",
            dt.date(2025, 12, 31),
        )
        assert result == dt.date(2026, 1, 1)


@pytest.mark.asyncio
async def test_get_items_more_coverage(hass):
    """Test get_items to verify more complex order parsing branches."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    # We'll use multiple email IDs
    unique_ids = [b"1", b"2", b"3", b"4"]
    today = dt.date.today()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
            return_value=unique_ids,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.parse_amazon_arrival_date",
            new_callable=AsyncMock,
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_email_body",
            return_value="Order 111-1234567-1234567 delivered.",
        ),
    ):
        # Setup mock fetch to return different subjects/dates
        async def _mock_fetch(account, email_id, parts):
            if email_id == "1":
                # Old arriving email (filtered out by date if param="arriving")
                content = (
                    b"Date: Wed, 01 Jan 2020 10:00:00 +0000\nSubject: Arriving\n\nBody"
                )
            elif email_id == "2":
                # Ordered email (skipped in package counting)
                content = f"Date: {today.strftime('%a, %d %b %Y %H:%M:%S +0000')}\nSubject: Ordered: 1\n\nBody".encode()
            elif email_id == "3":
                # Delivered email
                content = f"Date: {today.strftime('%a, %d %b %Y %H:%M:%S +0000')}\nSubject: Delivered: 1\n\nBody".encode()
            else:
                # Arriving today email
                content = f"Date: {today.strftime('%a, %d %b %Y %H:%M:%S +0000')}\nSubject: Arriving today\n\nBody".encode()

            return ("OK", [bytearray(content)])

        mock_fetch.side_effect = _mock_fetch

        # Test param="count" via process
        result_count = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        # msg_ordered: skipped
        # msg_deliv: delivered (order 111-...)
        # msg_arr: arriving (order 111-...)
        # msg_old: arriving (order 111-...) - because we mocked arrival date to today
        # Total arriving: 2, Total delivered: 1. Result: 2 - 1 = 1.
        assert result_count[AMAZON_PACKAGES] == 1


@pytest.mark.asyncio
async def test_amazon_exception(hass):
    """Test Amazon exception sensor."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):
        mock_search.return_value = ("OK", [b"1"])
        content = b"Subject: Delivery update: Order 111-1234567-1234567\n\nYour order is running late."
        mock_fetch.return_value = ("OK", [bytearray(content)])

        result = await shipper.process(mock_account, "today", AMAZON_EXCEPTION)
        assert result[AMAZON_EXCEPTION] == 1
        assert result[AMAZON_EXCEPTION_ORDER] == ["111-1234567-1234567"]


@pytest.mark.asyncio
async def test_amazon_attempted(hass):
    """Test Amazon attempted sensor."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):
        mock_search.return_value = ("OK", [b"1"])
        content = b"Subject: Delivery attempted: Wireless Headphones\n\nWe will try again tomorrow. Order #111-2222222-3333333"
        mock_fetch.return_value = ("OK", [bytearray(content)])

        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
        assert result[AMAZON_ATTEMPTED] == 1
        assert result[AMAZON_ATTEMPTED_COUNT] == 1
        assert result[AMAZON_ATTEMPTED_ORDER] == ["111-2222222-3333333"]
        assert result[AMAZON_ATTEMPTED_SUBJECT_LIST] == [
            "Delivery attempted: Wireless Headphones"
        ]
        # The search targets the attempted subject, like the exception
        # search targets its own subject.
        assert mock_search.call_args.kwargs["subject"] == "Delivery attempted"


@pytest.mark.asyncio
async def test_amazon_attempted_ignores_orders_in_html_style_and_script(hass):
    """Attempted extraction ignores order numbers in style/script content.

    Regression test for the #1556 OTP bug class: #1575 extracted attempted
    orders from the raw body, so numbers that only appear inside HTML
    style or script elements were reported as attempted orders.
    """
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    message = MIMEMultipart()
    message["Subject"] = "Delivery attempted"
    message.attach(
        MIMEText(
            """
            <html>
              <head>
                <style>.tracking { content: "111-9999999-8888888"; }</style>
                <script>var orderId = "111-7777777-6666666";</script>
              </head>
              <body>We tried to deliver your package. We will try again tomorrow.</body>
            </html>
            """,
            "html",
        )
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(message.as_bytes())]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)

    assert result[AMAZON_ATTEMPTED] == 0
    assert result[AMAZON_ATTEMPTED_ORDER] == []


@pytest.mark.asyncio
async def test_amazon_attempted_extracts_visible_html_order_only(hass):
    """A visible HTML order is extracted while a style trap is ignored."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    message = MIMEMultipart()
    message["Subject"] = "Delivery attempted"
    message.attach(
        MIMEText(
            """
            <html>
              <head><style>.tracking { content: "111-9999999-8888888"; }</style></head>
              <body>Order #111-2222222-3333333 could not be delivered.</body>
            </html>
            """,
            "html",
        )
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(message.as_bytes())]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2025, 10, 29),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)

    assert result[AMAZON_ATTEMPTED] == 1
    assert result[AMAZON_ATTEMPTED_ORDER] == ["111-2222222-3333333"]


@pytest.mark.asyncio
async def test_amazon_attempted_fixture(hass):
    """Test Amazon attempted sensor with the sanitized sample fixture."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    content = _delivery_attempted_email_bytes()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(content)]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
        assert result[AMAZON_ATTEMPTED] == 1
        assert result[AMAZON_ATTEMPTED_COUNT] == 1
        assert result[AMAZON_ATTEMPTED_ORDER] == ["111-2222222-3333333"]
        assert result[AMAZON_ATTEMPTED_SUBJECT_LIST] == [
            "Delivery attempted: Wireless Headphones"
        ]


@pytest.mark.asyncio
async def test_amazon_attempted_via_imap_mock(hass, mock_imap_amazon_attempted):
    """Test Amazon attempted sensor through the mock IMAP account."""
    shipper = AmazonShipper(hass, {})
    result = await shipper.process(
        mock_imap_amazon_attempted,
        "today",
        AMAZON_ATTEMPTED,
    )
    assert result[AMAZON_ATTEMPTED] == 1
    assert result[AMAZON_ATTEMPTED_ORDER] == ["111-2222222-3333333"]


@pytest.mark.asyncio
async def test_amazon_attempted_dedupes_orders(hass):
    """Attempted orders and subjects are deduplicated preserving order."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    contents = {
        "1": b"Subject: Delivery attempted: Item One\n\nOrder #111-2222222-3333333",
        "2": b"Subject: Delivery attempted: Item Two\n\nOrder #111-2222222-3333333 Order #111-4444444-5555555",
    }

    async def _fetch(account, email_id, parts):
        fetch_id = email_id.decode() if isinstance(email_id, bytes) else email_id
        return ("OK", [bytearray(contents[fetch_id])])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):
        mock_fetch.side_effect = _fetch
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
        assert result[AMAZON_ATTEMPTED] == 2
        assert result[AMAZON_ATTEMPTED_ORDER] == [
            "111-2222222-3333333",
            "111-4444444-5555555",
        ]
        assert result[AMAZON_ATTEMPTED_SUBJECT_LIST] == [
            "Delivery attempted: Item One",
            "Delivery attempted: Item Two",
        ]


@pytest.mark.asyncio
async def test_amazon_attempted_no_order_no_count(hass):
    """An attempted email without an order number does not count."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [bytearray(b"Subject: Delivery attempted: Item\n\nNo identifier")],
            ),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
        assert result[AMAZON_ATTEMPTED] == 0
        assert result[AMAZON_ATTEMPTED_ORDER] == []
        assert result[AMAZON_ATTEMPTED_SUBJECT_LIST] == []


@pytest.mark.asyncio
async def test_amazon_attempted_search_failures(hass):
    """Attempted search failures and empty results return zeroed data."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    for response in (("BAD", [b""]), ("OK", [None])):
        with patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=response,
        ):
            result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
            assert result[AMAZON_ATTEMPTED] == 0
            assert result[AMAZON_ATTEMPTED_COUNT] == 0
            assert result[AMAZON_ATTEMPTED_ORDER] == []
            assert result[AMAZON_ATTEMPTED_SUBJECT_LIST] == []


@pytest.mark.asyncio
async def test_amazon_attempted_with_cache(hass):
    """Test _amazon_attempted using the email cache."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    cache = EmailCache()
    cache._cache_rfc822["1"] = (
        "OK",
        [
            b"RFC822",
            b"Subject: Delivery attempted: Wireless Headphones\n\nWe will try again tomorrow. Order #111-2222222-3333333",
        ],
    )
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b"1"]),
    ):
        result = await shipper._amazon_attempted(mock_account, cache=cache)
        assert result[AMAZON_ATTEMPTED] == 1
        assert result[AMAZON_ATTEMPTED_ORDER] == ["111-2222222-3333333"]


@pytest.mark.asyncio
async def test_amazon_attempted_standalone_from_packages(hass):
    """Attempted processing is standalone, like the exception flow.

    It must not build the amazon_packages counting context (the
    attempted subject is not part of the packages search union), so an
    attempt can never inflate the package counts.
    """
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
        ) as mock_context_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [
                    bytearray(
                        b"Subject: Delivery attempted: Wireless Headphones\n\nOrder #111-2222222-3333333"
                    )
                ],
            ),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
        assert result[AMAZON_ATTEMPTED] == 1
        assert AMAZON_PACKAGES not in result
        mock_context_search.assert_not_called()


def test_extract_attempted_from_parts_none(hass):
    """Test _extract_attempted_from_parts returns None without an order."""
    shipper = AmazonShipper(hass, {})
    order_pattern = re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}")
    # Non-bytes part
    assert shipper._extract_attempted_from_parts([None], order_pattern) is None
    # Message without an order number
    raw = b"Subject: Delivery attempted: Something\n\nNo order number here"
    assert shipper._extract_attempted_from_parts([raw], order_pattern) is None


def test_extract_attempted_from_parts_subject_order(hass):
    """Test _extract_attempted_from_parts falls back to the subject."""
    shipper = AmazonShipper(hass, {})
    order_pattern = re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}")
    raw = b"Subject: Delivery attempted: Order 111-2222222-3333333\n\nBody without identifier"
    extracted = shipper._extract_attempted_from_parts([raw], order_pattern)
    assert extracted is not None
    orders, subject = extracted
    assert orders == ["111-2222222-3333333"]
    assert subject == "Delivery attempted: Order 111-2222222-3333333"


@pytest.mark.asyncio
async def test_amazon_attempted_delivered_lifecycle(hass):
    """Attempted and delivered states track the same order independently.

    The attempted sensor lists the order when the delivery is missed;
    when the Delivered email for the same order later arrives, the
    delivered sensor lists it too, so a template comparing the two
    order lists sees the attempt as resolved (the issue #1182 clearing
    behaviour). Neither state's list is modified by the other.
    """
    shipper = AmazonShipper(
        hass,
        {"image_path": "test/path/amazon/", "amazon_image": "testfilename.jpg"},
    )
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    order = "111-2222222-3333333"
    today = dt.date.today()

    # 1. The delivery is attempted and missed.
    attempted_content = _delivery_attempted_email_bytes()
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(attempted_content)]),
        ),
    ):
        attempted = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
    assert attempted[AMAZON_ATTEMPTED] == 1
    assert attempted[AMAZON_ATTEMPTED_ORDER] == [order]

    # Before the delivery lands, the order is unresolved.
    assert set(attempted[AMAZON_ATTEMPTED_ORDER]) == {order}

    # 2. The Delivered email for the same order arrives.
    delivered_content = (
        f"Date: {today.strftime('%a, %d %b %Y %H:%M:%S +0000')}\n"
        "Subject: Delivered: Wireless Headphones\n\n"
        f"Order #{order}"
    ).encode()
    with (
        patch.object(
            AmazonShipper,
            "_amazon_search",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(delivered_content)]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
    ):
        delivered = await shipper.process(mock_account, "today", AMAZON_DELIVERED)
    assert delivered[AMAZON_DELIVERED] == 1
    assert delivered[AMAZON_DELIVERED_ORDER] == [order]

    # 3. The delivered list now resolves the attempted order, while the
    # attempted state itself is tracked independently and unchanged.
    assert (
        set(attempted[AMAZON_ATTEMPTED_ORDER]) - set(delivered[AMAZON_DELIVERED_ORDER])
        == set()
    )
    assert attempted[AMAZON_ATTEMPTED_ORDER] == [order]


@pytest.mark.asyncio
async def test_amazon_attempted_chain_fixtures(hass):
    """The linked fixture chain: attempted, out for delivery, delivered.

    #1575 shipped the attempted fixture but merged before its two
    companion fixtures could land. All three fixtures share the fake
    order 111-2222222-3333333, so the full chain can be exercised over
    real email files: the attempted sensor lists the order, the OTP
    out-for-delivery email reports the same order with its code and
    window, and the delivered email resolves it.
    """
    shipper = AmazonShipper(
        hass,
        {"image_path": "test/path/amazon/", "amazon_image": "testfilename.jpg"},
    )
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    order = "111-2222222-3333333"

    # 1. The delivery is attempted and missed.
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(_delivery_attempted_email_bytes())]),
        ),
    ):
        attempted = await shipper.process(mock_account, "today", AMAZON_ATTEMPTED)
    assert attempted[AMAZON_ATTEMPTED] == 1
    assert attempted[AMAZON_ATTEMPTED_ORDER] == [order]

    # 2. The next day the package is out for delivery with a one-time
    # password, under the same order.
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 11, 6),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [bytearray(_attempted_chain_out_for_delivery_bytes())],
            ),
        ),
    ):
        out_for_delivery = await shipper.process(mock_account, "today", AMAZON_OTP)
    assert out_for_delivery == {
        AMAZON_OTP: 1,
        AMAZON_OTP_CODE: ["123456"],
        AMAZON_OTP_DELIVERY_WINDOW: ["1 PM - 4 PM"],
        AMAZON_OTP_DELIVERY_WINDOW_START: ["13:00"],
        AMAZON_OTP_DELIVERY_WINDOW_END: ["16:00"],
        AMAZON_OTP_ORDER: [order],
        AMAZON_OTP_DELIVERY_DATE: ["2026-11-06"],
    }

    # 3. The delivered email for the same order arrives.
    with (
        patch.object(
            AmazonShipper,
            "_amazon_search",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(_attempted_chain_delivered_bytes())]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 11, 7),
        ),
    ):
        delivered = await shipper.process(mock_account, "today", AMAZON_DELIVERED)
    assert delivered[AMAZON_DELIVERED] == 1
    assert delivered[AMAZON_DELIVERED_ORDER] == [order]

    # The chain resolves: nothing attempted remains undelivered.
    assert (
        set(attempted[AMAZON_ATTEMPTED_ORDER]) - set(delivered[AMAZON_DELIVERED_ORDER])
        == set()
    )


@pytest.mark.asyncio
async def test_amazon_search_no_emails_found(hass):
    """Test Amazon search when no emails are found in sdata[0]."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b""]),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert result[AMAZON_PACKAGES] == 0


@pytest.mark.asyncio
async def test_amazon_search_delivered(hass, mock_imap_amazon_delivered, caplog):
    """Test Amazon search for delivered items."""
    shipper = AmazonShipper(
        hass,
        {"image_path": "test/path/amazon/", "amazon_image": "testfilename.jpg"},
    )
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.download_amazon_img",
        ) as mock_download_img,
    ):
        result = await shipper.process(
            mock_imap_amazon_delivered,
            "today",
            AMAZON_DELIVERED,
        )
        await hass.async_block_till_done()
        assert "Amazon email search addresses:" in caplog.text
        assert result[AMAZON_DELIVERED] == 1
        assert mock_download_img.called


@pytest.mark.asyncio
async def test_amazon_search_delivered_it(hass, mock_imap_amazon_delivered_it):
    """Test Amazon search for delivered items (IT domain)."""
    shipper = AmazonShipper(
        hass,
        {
            "amazon_domain": "amazon.it",
            "image_path": "test/path/amazon/",
            "amazon_image": "testfilename.jpg",
        },
    )
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.download_amazon_img",
        ),
    ):
        result = await shipper.process(
            mock_imap_amazon_delivered_it,
            "today",
            AMAZON_DELIVERED,
        )
        assert result[AMAZON_DELIVERED] == 1


@pytest.mark.asyncio
async def test_parse_amazon_arrival_date(hass):
    """Test parse_amazon_arrival_date utility."""
    email_date = dt.date(2020, 9, 25)

    # 1. Standard absolute date parsing
    body = "Your order has shipped. Arriving: Saturday, September 26."
    result = await parse_amazon_arrival_date(hass, body, email_date)
    assert result == dt.date(2020, 9, 26)

    # 2. English "today" relative date
    body_today = "Your order has shipped. Arriving today by 8 PM."
    result_today = await parse_amazon_arrival_date(hass, body_today, email_date)
    assert result_today == email_date

    # 2a. English "Expected by" date
    body_expected_by = "Expected by Fri, Sep 25"
    result_expected_by = await parse_amazon_arrival_date(
        hass, body_expected_by, email_date
    )
    assert result_expected_by == email_date

    # 3. English "tomorrow" relative date
    body_tomorrow = "Your order has shipped. Arriving tomorrow by 8 PM."
    result_tomorrow = await parse_amazon_arrival_date(hass, body_tomorrow, email_date)
    assert result_tomorrow == email_date + dt.timedelta(days=1)

    # 4. Dutch "vandaag" relative date
    body_vandaag = "Je pakket wordt vandaag bezorgd."
    result_vandaag = await parse_amazon_arrival_date(hass, body_vandaag, email_date)
    assert result_vandaag == email_date

    # 5. Dutch "morgen" relative date
    body_morgen = "Je pakket wordt morgen bezorgd."
    result_morgen = await parse_amazon_arrival_date(hass, body_morgen, email_date)
    assert result_morgen == email_date + dt.timedelta(days=1)

    # 6. Italian "domani" relative date
    body_domani = "In arrivo domani"
    result_domani = await parse_amazon_arrival_date(hass, body_domani, email_date)
    assert result_domani == email_date + dt.timedelta(days=1)

    # 7. Italian "oggi" relative date
    body_oggi = "In arrivo oggi"
    result_oggi = await parse_amazon_arrival_date(hass, body_oggi, email_date)
    assert result_oggi == email_date

    # 8. Spanish "hoy" relative date (#1556)
    body_hoy = "Tu envío llega hoy antes de las 22:00"
    result_hoy = await parse_amazon_arrival_date(hass, body_hoy, email_date)
    assert result_hoy == email_date

    # 9. Spanish "mañana" relative date (#1556)
    body_manana = "Tu envío llega mañana antes de las 22:00"
    result_manana = await parse_amazon_arrival_date(hass, body_manana, email_date)
    assert result_manana == email_date + dt.timedelta(days=1)


@pytest.mark.asyncio
async def test_amazon_search_no_emails_found_copy(hass):
    """Test Amazon search copies default image when no emails are found."""
    shipper = AmazonShipper(
        hass,
        {"image_path": "/fake/path/", "amazon_image": "amazon.jpg"},
    )
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.copyfile",
        ) as mock_copy,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b""]),
        ),
    ):
        await shipper.process(mock_account, "today", AMAZON_DELIVERED)
        assert mock_copy.called


@pytest.mark.asyncio
async def test_amazon_packages_counts(hass, mock_imap_amazon_shipped):
    """Test Amazon packages counts with dates."""
    shipper = AmazonShipper(hass, {})
    # Mock date to match shipping notice
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2020, 9, 26),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [
                    b"Header",
                    b"Subject: Shipped:\nDate: Fri, 25 Sep 2020 12:00:00 +0000\n\nYour order 111-1234567-1234567 has shipped. Arriving: Saturday, September 26.",
                ],
            ),
        ),
    ):
        result = await shipper.process(
            mock_imap_amazon_shipped,
            "today",
            AMAZON_PACKAGES,
        )
        assert result[AMAZON_PACKAGES] == 1


@pytest.mark.asyncio
async def test_amazon_order_list(hass, mock_imap_amazon_shipped):
    """Test Amazon order list extraction."""
    shipper = AmazonShipper(hass, {})
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=(
                "OK",
                [
                    b"Header",
                    b"Subject: Shipped:\n\nYour order 111-1234567-1234567 has shipped.",
                ],
            ),
        ),
    ):
        result = await shipper.process(mock_imap_amazon_shipped, "today", AMAZON_ORDER)
        assert "111-1234567-1234567" in result[AMAZON_ORDER]


@pytest.mark.asyncio
async def test_amazon_order_list_filtering(hass, mock_imap_amazon_shipped):
    """Test Amazon order list filtering when delivered."""
    shipper = AmazonShipper(hass, {})
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            side_effect=[
                (
                    "OK",
                    [
                        b"Header",
                        b"Subject: Shipped:\n\nYour order 111-1234567-1234567 has shipped.",
                    ],
                ),
                (
                    "OK",
                    [
                        b"Header",
                        b"Subject: Delivered: Your Amazon order has arrived!\n\nYour order 111-1234567-1234567 was delivered.",
                    ],
                ),
            ],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
            return_value=[b"1", b"2"],
        ),
    ):
        result = await shipper.process(mock_imap_amazon_shipped, "today", AMAZON_ORDER)
        # The order was shipped and delivered, so it should be filtered out
        assert "111-1234567-1234567" not in result[AMAZON_ORDER]


@pytest.mark.asyncio
async def test_amazon_hub_multi(hass, mock_imap_amazon_the_hub):
    """Test Amazon Hub with multiple codes and deduplication."""
    shipper = AmazonShipper(hass, {})
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 1 2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            side_effect=[
                ("OK", [b"H", b"Subject: a package to pick up 123456"]),
                ("OK", [b"H", b"Subject: a package to pick up 654321"]),
            ],
        ),
    ):
        result = await shipper.process(mock_imap_amazon_the_hub, "today", AMAZON_HUB)
        assert result[AMAZON_HUB] == 2
        assert "123456" in result[AMAZON_HUB_CODE]
        assert "654321" in result[AMAZON_HUB_CODE]


@pytest.mark.asyncio
async def test_amazon_shipper_process_default(hass):
    """Test AmazonShipper.process default case (Line 105)."""
    shipper = AmazonShipper(hass, {})
    result = await shipper.process(AsyncMock(), "today", "invalid_sensor")
    assert result == {"count": 0}


@pytest.mark.asyncio
async def test_process_amazon_email_non_bytes(hass):
    """Test _process_amazon_email with non-bytes part (Line 151)."""
    shipper = AmazonShipper(hass, {})
    ctx = {
        "today": dt.date.today(),
        "deliveries_today": [],
        "amazon_delivered": [],
    }
    mock_account = AsyncMock()
    # mock_fetch returns a list where one part is not bytes
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
        return_value=("OK", ["not bytes"]),
    ):
        await shipper._process_amazon_email(mock_account, "1", ctx)
        # Should just continue and not fail


@pytest.mark.asyncio
async def test_handle_shipping_email_no_order_id(hass):
    """Test _handle_shipping_email with no order ID (Line 205)."""
    shipper = AmazonShipper(hass, {})
    today = dt.date(2025, 1, 1)
    ctx = {
        "today": today,
        "deliveries_today": [],
        "amazon_delivered": [],
        "all_shipped_orders": set(),
        "packages_arriving_today": {},
        "order_pattern": re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}"),
    }

    # Body matches arrival date but has no order ID
    body = "Your package is arriving today"
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.parse_amazon_arrival_date",
        new_callable=AsyncMock,
        return_value=today,
    ):
        await shipper._handle_shipping_email("Arriving", body, today, ctx)
        assert "Amazon Order" in ctx["deliveries_today"]


@pytest.mark.asyncio
async def test_extract_first_order_id_subject(hass):
    """Test _extract_first_order_id from subject (Line 213)."""
    shipper = AmazonShipper(hass, {})
    pattern = re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}")
    subject = "Order 111-1234567-1234567 shipped"
    result = shipper._extract_first_order_id(subject, None, pattern)
    assert result == "111-1234567-1234567"


@pytest.mark.asyncio
async def test_amazon_exception_body_match(hass):
    """Test Amazon exception with order in body (Line 364)."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            return_value=(
                "OK",
                [
                    b"RFC822",
                    b"Subject: Late\n\nThere is a delay with order 111-1234567-1234567 running late",
                ],
            ),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date.today(),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_EXCEPTION)
        assert result[AMAZON_EXCEPTION] == 1
        assert "111-1234567-1234567" in result[AMAZON_EXCEPTION_ORDER]


@pytest.mark.asyncio
async def test_amazon_search_multiple_images_gif(hass):
    """Test Amazon search combining multiple images into a GIF."""
    shipper = AmazonShipper(
        hass,
        {"image_path": "/fake/path/", "amazon_image": "amazon.gif"},
    )
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.download_amazon_img",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.anyio.Path.exists",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images",
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.resize_images",
            return_value=["/fake/path/amazon/res1.jpg", "/fake/path/amazon/res2.jpg"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.generate_delivery_gif",
        ) as mock_gif,
    ):

        async def _mock_fetch(account, email_id, parts):
            if email_id == "1":
                content = b'Subject: Delivered: \nContent-Type: text/html\n\n<img src="https://us-prod-temp.s3.amazonaws.com/img1.jpg">'
            else:
                content = b'Subject: Delivered: \nContent-Type: text/html\n\n<img src="https://us-prod-temp.s3.amazonaws.com/img2.jpg">'
            return ("OK", [b"RFC822", content])

        mock_fetch.side_effect = _mock_fetch
        await shipper.process(mock_account, "today", AMAZON_DELIVERED)
        assert mock_gif.called


@pytest.mark.asyncio
async def test_amazon_process_images_missing_config(hass):
    """Test _process_amazon_images returns early with missing config."""
    shipper = AmazonShipper(hass, {})
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.image.Path"
    ) as mock_path:
        await shipper._process_amazon_images(["url1"], None, None, 1)
        assert not mock_path.called


@pytest.mark.asyncio
async def test_amazon_process_images_single(hass, caplog):
    """Test _process_amazon_images with a single image."""
    shipper = AmazonShipper(hass, {"image_path": "test/", "amazon_image": "test.gif"})
    caplog.set_level("DEBUG")

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.anyio.Path.exists",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.anyio.Path.unlink",
        ) as mock_unlink,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.AmazonShipper._download_all_images",
            return_value=["/fake/test.jpg"],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.Path"
        ) as mock_path,
    ):
        # mock_path needs to handle / operator and rename
        mock_path_obj = MagicMock()
        mock_path.side_effect = lambda *args: mock_path_obj
        mock_path_obj.__truediv__.return_value = mock_path_obj

        await shipper._process_amazon_images(["url1"], "test/", "test.gif", 1)
        assert mock_unlink.called
        assert mock_path_obj.rename.called
        assert "Single Amazon image saved: test.gif" in caplog.text


def test_amazon_handles_sensor(hass):
    """Test handles_sensor method."""
    shipper = AmazonShipper(hass, {})
    assert shipper.handles_sensor("amazon_delivered") is True
    assert shipper.handles_sensor("amazon_packages") is True
    assert shipper.handles_sensor("usps_mail") is False


@pytest.mark.asyncio
async def test_process_batch(hass):
    """Test process_batch for Amazon shipper."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_cache = MagicMock()

    with patch.object(shipper, "process", new_callable=AsyncMock) as mock_process:

        async def _mock_process(account, date, sensor, cache):
            if sensor == AMAZON_OTP:
                return {AMAZON_OTP: 1, AMAZON_OTP_CODE: ["123456"]}
            if sensor == AMAZON_PACKAGES:
                # Trigger the "sensor not in sensor_res" and "ATTR_COUNT in sensor_res" branch
                return {ATTR_COUNT: 5}
            return {sensor: 0}

        mock_process.side_effect = _mock_process

        sensors = [AMAZON_OTP, AMAZON_PACKAGES]
        result = await shipper.process_batch(mock_account, "today", sensors, mock_cache)

        assert result[AMAZON_OTP] == 1
        assert result[AMAZON_OTP_CODE] == ["123456"]
        assert result[AMAZON_PACKAGES] == 5


@pytest.mark.asyncio
async def test_process_with_cache(hass):
    """Test Amazon shipper processing with EmailCache."""
    shipper = AmazonShipper(hass, {})
    """Test Amazon shipper processing with EmailCache."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    cache = EmailCache(mock_account)

    # 1. Test _process_amazon_email with cache
    cache._cache_rfc822["1"] = (
        "OK",
        [b"RFC822", b"Subject: Shipped: 1\n\nOrder 111-1234567-1234567 shipped."],
    )
    ctx = {
        "today": dt.date.today(),
        "deliveries_today": [],
        "amazon_delivered": [],
        "all_shipped_orders": set(),
        "packages_arriving_today": {},
        "delivered_packages": {},
        "order_pattern": re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}"),
    }
    await shipper._process_amazon_email(mock_account, "1", ctx, cache=cache)
    assert "111-1234567-1234567" in ctx["all_shipped_orders"]

    # 2. Test _amazon_search with cache
    cache._cache_headers["2"] = (
        "OK",
        [b"Subject: Delivered: Your Amazon order has arrived!"],
    )
    cache._cache_rfc822["2"] = (
        "OK",
        [
            b"RFC822",
            b"Subject: Delivered: Your Amazon order has arrived!\nContent-Type: text/html\n\nNo images here",
        ],
    )
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images"
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.copyfile",
        ),
    ):
        count = await shipper._amazon_search(
            mock_account, "test/path/amazon/", "amazon.jpg", "amazon.com", cache=cache
        )
        assert count == 1

    # 3. Test _amazon_hub with cache
    cache._cache_rfc822["3"] = (
        "OK",
        [b"RFC822", b"Subject: a package to pick up 123456"],
    )
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b"3"]),
    ):
        hub_res = await shipper._amazon_hub(mock_account, cache=cache)
        assert hub_res[AMAZON_HUB] == 1
        assert hub_res[AMAZON_HUB_CODE] == ["123456"]

    # 4. Test _amazon_otp with cache
    cache._cache_rfc822["4"] = (
        "OK",
        [b"RFC822", b"Subject: OTP\n\n\n123456\n"],
    )
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b"4"]),
    ):
        otp_res = await shipper._amazon_otp(mock_account, cache=cache)
        assert otp_res[AMAZON_OTP] == 1
        assert otp_res[AMAZON_OTP_CODE] == ["123456"]

    # 5. Test _amazon_exception with cache
    cache._cache_rfc822["5"] = (
        "OK",
        [
            b"RFC822",
            b"Subject: Delivery update: Order 111-1234567-1234567\n\nYour order is running late.",
        ],
    )
    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b"5"]),
    ):
        exc_res = await shipper._amazon_exception(mock_account, cache=cache)
        assert exc_res[AMAZON_EXCEPTION] == 1
        assert "111-1234567-1234567" in exc_res[AMAZON_EXCEPTION_ORDER]


@pytest.mark.asyncio
async def test_amazon_forwarding_header_mode_sets_fwds_none(hass):
    """Test that header mode sets fwds=None so native Amazon addresses are used without forwarding."""
    shipper = AmazonShipper(
        hass,
        {
            CONF_FORWARDING_HEADER: "X-SimpleLogin-Original-From",
            "amazon_fwds": ["fwd_at_amazon@simplelogin.co"],
        },
    )
    mock_account = AsyncMock()

    captured_fwds = {}

    async def capture_fwds(account, param, fwds=None, *args, **kwargs):
        captured_fwds["fwds"] = fwds
        return 0

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2024, 12, 19),
        ),
        patch.object(shipper, "_parse_amazon_emails", side_effect=capture_fwds),
    ):
        await shipper.process(mock_account, "today", AMAZON_PACKAGES)

    assert captured_fwds["fwds"] is None


@pytest.mark.asyncio
async def test_amazon_search_delivered_excludes_ordered_and_shipped(hass):
    """Test that Amazon delivered search excludes ordered and shipped emails even if returned by IMAP."""
    shipper = AmazonShipper(
        hass,
        {"image_path": "/fake/path/", "amazon_image": "amazon.jpg"},
    )
    mock_account = AsyncMock()

    # We mock search to return 3 email IDs:
    # 1: Delivered
    # 2: Ordered (should be ignored)
    # 3: Shipped (should be ignored)
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 2 3"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.download_amazon_img",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.anyio.Path.exists",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images",
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.copyfile",
        ) as mock_copy,
    ):

        async def _mock_fetch(account, email_id, parts):
            if email_id == "1":
                content = b"Subject: Delivered: Your Amazon order has arrived!\nContent-Type: text/html\n\nNo images"
            elif email_id == "2":
                content = b"Subject: Ordered: Your order of python book\nContent-Type: text/html\n\nNo images"
            else:
                content = b"Subject: Shipped: Your package is on the way\nContent-Type: text/html\n\nNo images"
            return ("OK", [b"RFC822", content])

        mock_fetch.side_effect = _mock_fetch

        result = await shipper.process(mock_account, "today", AMAZON_DELIVERED)
        # Should only count the delivered email (1), excluding the other 2.
        assert result[AMAZON_DELIVERED] == 1
        assert mock_copy.called


@pytest.mark.asyncio
async def test_is_amazon_delivered_skips_non_bytes_response_parts(hass):
    """Test that _is_amazon_delivered skips non-bytes items in msg_data (line 373 coverage).

    IMAP fetch responses sometimes include non-bytes elements (e.g. tuples used
    as header separators). Those parts must be skipped; the method should still
    correctly evaluate the actual bytes payload that follows.
    """
    shipper = AmazonShipper(
        hass,
        {"image_path": "/fake/path/", "amazon_image": "amazon.jpg"},
    )

    delivered_bytes = b"Subject: Delivered: Your Amazon order has arrived!\nContent-Type: text/html\n\nNo images"

    # msg_data contains a non-bytes item first, then the real bytes payload.
    # The non-bytes item triggers the `continue` on line 373; the bytes item
    # that follows should still be processed successfully.
    msg_data_with_non_bytes: list = [
        ("RFC822", delivered_bytes),  # tuple — not bytes/bytearray → continue
        delivered_bytes,  # actual bytes payload → processed
    ]

    is_delivered, urls = shipper._is_amazon_delivered(
        msg_data_with_non_bytes, ["Delivered"]
    )

    assert is_delivered is True
    assert isinstance(urls, list)


@pytest.mark.asyncio
async def test_is_amazon_delivered_item_count_format(hass):
    """Test that _is_amazon_delivered matches newer 'Delivered N item(s): ...' subjects (issue #1403)."""
    shipper = AmazonShipper(
        hass,
        {"image_path": "/fake/path/", "amazon_image": "amazon.jpg"},
    )
    subjects = [
        b"Subject: Delivered 2 items: Phone Accessories, Electronics\nContent-Type: text/html\n\nNo images",
        b"Subject: Delivered 1 item: Plumbing Supplies\nContent-Type: text/html\n\nNo images",
        b"Subject: Delivered: Your Amazon order has arrived!\nContent-Type: text/html\n\nNo images",
    ]
    for subj_bytes in subjects:
        is_delivered, _ = shipper._is_amazon_delivered(
            [subj_bytes], ["Delivered", "Your Amazon order has arrived!"]
        )
        assert is_delivered is True


@pytest.mark.asyncio
async def test_amazon_de_emails(hass):
    """Test that amazon.de German-language emails are parsed and counted correctly."""
    shipper = AmazonShipper(
        hass,
        {
            "amazon_fwds": "",
            "amazon_domain": "amazon.de",
        },
    )
    mock_account = AsyncMock()

    # 1. Test Shipped/Versandt email with "Zustellung: Montag"
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 13),  # 2026-07-13 is a Monday
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):

        async def _mock_fetch(account, email_id, parts):
            if email_id == "1":
                # Versandt email
                content = (
                    b"Subject: =?utf-8?Q?Versandt:_=E2=80=9Eitem=E2=80=9C_und_1_weiterer_Artikel?=\n"
                    b"Date: Mon, 13 Jul 2026 12:00:00 +0200\n"
                    b"Content-Type: text/plain; charset=utf-8\n\n"
                    b"Dein Paket wurde versendet!\n"
                    b"Zustellung: Montag\n"
                    b"Order: 123-4567890-1234567"
                )
            else:
                # In Zustellung email
                content = (
                    b"Subject: =?utf-8?Q?In_Zustellung:_=E2=80=9Eitem=E2=80=9C_und_1_weiterer_Artikel?=\n"
                    b"Date: Mon, 13 Jul 2026 13:00:00 +0200\n"
                    b"Content-Type: text/plain; charset=utf-8\n\n"
                    b"Paket befindet sich in Zustellung!\n"
                    b"Zustellung heute 10:00 - 11:00\n"
                    b"Order: 123-4567890-1234567"
                )
            return ("OK", [b"RFC822", content])

        mock_fetch.side_effect = _mock_fetch

        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert result[AMAZON_PACKAGES] == 2
        assert result[AMAZON_ORDER] == ["123-4567890-1234567"]

        result_delivering = await shipper.process(
            mock_account, "today", "amazon_delivering"
        )
        assert result_delivering["amazon_delivering"] == 1


@pytest.mark.asyncio
async def test_amazon_de_versendet_ankunft_emails(hass):
    """Test amazon.de emails using Versendet subject and Ankunft arrival wording."""
    shipper = AmazonShipper(
        hass,
        {
            "amazon_fwds": "",
            "amazon_domain": "amazon.de",
        },
    )
    mock_account = AsyncMock()
    # This test covers German arrival wording on the local day, not timezone conversion.
    sent_at = format_datetime(dt.datetime(2026, 7, 22, 3, 19).astimezone())

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 22),
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):
        content = (
            b"Subject: =?utf-8?Q?Versendet:_=E2=80=9EHASKYY_Goldband=E2=80=9C?=\n"
            + f"Date: {sent_at}\n".encode()
            + b"Content-Type: text/plain; charset=utf-8\n\n"
            b"Dein Paket wurde versendet!\n"
            b"Ankunft heute\n"
            b"Order: 303-1873062-3277126"
        )
        mock_fetch.return_value = ("OK", [b"RFC822", content])

        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert result[AMAZON_PACKAGES] == 1
        assert result[AMAZON_ORDER] == ["303-1873062-3277126"]

        result_delivering = await shipper.process(
            mock_account, "today", "amazon_delivering"
        )
        assert result_delivering["amazon_delivering"] == 0


@pytest.mark.asyncio
async def test_amazon_delivering_order_subtraction(hass):
    """Test delivering count subtraction when an order is also delivered."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 22),
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1", b"2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):
        email_delivering = (
            b"Subject: Out for delivery: Your order\n"
            b"Date: Wed, 22 Jul 2026 08:00:00 -0000\n"
            b"Content-Type: text/plain\n\n"
            b"Order #123-4567890-1234567"
        )
        email_delivered = (
            b"Subject: Delivered: Your order has arrived\n"
            b"Date: Wed, 22 Jul 2026 12:00:00 -0000\n"
            b"Content-Type: text/plain\n\n"
            b"Order #123-4567890-1234567"
        )

        def _mock_fetch(account, email_id, parts):
            if email_id == b"1":
                return ("OK", [b"RFC822", email_delivering])
            return ("OK", [b"RFC822", email_delivered])

        mock_fetch.side_effect = _mock_fetch

        res_delivering = await shipper.process(
            mock_account, "today", "amazon_delivering"
        )
        # Order was delivered so delivering count for order 123-4567890-1234567 should be max(0, 1 - 1) = 0
        assert res_delivering["amazon_delivering"] == 0


@pytest.mark.asyncio
async def test_amazon_delivering_no_order_id_no_arrival_date(hass):
    """Test OFD email received today without order ID or body arrival date (lines 320 and 338)."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 22),
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as mock_fetch,
    ):
        email_ofd = (
            b"Subject: Out for delivery: Your package\n"
            b"Date: Wed, 22 Jul 2026 08:00:00 -0000\n"
            b"Content-Type: text/plain\n\n"
        )
        mock_fetch.return_value = ("OK", [b"RFC822", email_ofd])

        res = await shipper.process(mock_account, "today", "amazon_delivering")
        assert res["amazon_delivering"] == 1
        assert res["amazon_delivering_order"] == []


@pytest.mark.asyncio
async def test_amazon_hub_and_otp_domain(hass):
    """Test AmazonShipper passes configured amazon_domain to _amazon_hub and _amazon_otp."""
    shipper = AmazonShipper(hass, {"amazon_domain": "amazon.fr"})
    mock_account = AsyncMock()

    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(mock_account, "today", "amazon_hub")
        assert mock_search.called
        search_addresses = (
            mock_search.call_args.kwargs.get("address") or mock_search.call_args.args[1]
        )
        assert "pickup-point@amazon.fr" in search_addresses

    with patch(
        "custom_components.mail_and_packages.shippers.amazon.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [None]),
    ) as mock_search:
        await shipper.process(mock_account, "today", "amazon_otp")
        assert mock_search.called
        search_addresses = (
            mock_search.call_args.kwargs.get("address") or mock_search.call_args.args[1]
        )
        assert "order-update@amazon.fr" in search_addresses


def test_extract_hub_code_from_parts_none(hass):
    """Test _extract_hub_code_from_parts returns None when no hub code is found."""
    shipper = AmazonShipper(hass, {})
    # Non-bytes part
    assert shipper._extract_hub_code_from_parts([None]) is None
    # Message without hub code
    raw = b"Subject: General Notice\n\nNo hub code here"
    assert shipper._extract_hub_code_from_parts([raw]) is None


@pytest.mark.asyncio
async def test_amazon_hub_locker_new_format(hass):
    """Test _amazon_hub searches AMAZON_HUB_EMAIL and handles folded locker subjects."""
    shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com"})
    mock_account = AsyncMock()
    raw = (
        b"From: amazonlockers@amazon.com\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker -\r\n"
        b" 123456\r\n"
        b"\r\n"
        b"Pickup code 123456\r\n"
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            side_effect=[("OK", [b""]), ("OK", [b"1"])],
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [raw]),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_HUB)

    assert result == {AMAZON_HUB: 1, AMAZON_HUB_CODE: ["123456"]}
    searched_subjects = [call.args[3] for call in mock_search.call_args_list]
    assert "a package to pick up" in searched_subjects
    searched_addresses = mock_search.call_args_list[0].args[1]
    assert "amazonlockers@amazon.com" in searched_addresses
    assert "thehub@amazon.com" in searched_addresses


@pytest.fixture
def amazon_delayed_email():
    """Return an Amazon delay notice with the current wording."""
    return Path("tests/test_emails/amazon_exception_delayed.eml").read_bytes()


@pytest.mark.asyncio
async def test_amazon_exception_package_delayed(hass, amazon_delayed_email):
    """Current "Your package is delayed" wording counts, with one order number."""
    order = "111-1234567-1234567"
    assert amazon_delayed_email.count(order.encode()) > 1
    shipper = AmazonShipper(hass, {})

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            return_value=("OK", [amazon_delayed_email]),
        ),
    ):
        result = await shipper._amazon_exception(AsyncMock())

    assert result == {"amazon_exception": 1, "amazon_exception_order": [order]}


@pytest.mark.parametrize("text", ["Your package is on time", "Now arriving Friday"])
def test_extract_exception_from_parts_other_update(hass, text):
    """A delivery update that reports no delay is not an exception."""
    raw = f"Subject: Delivery update: Example\n\n{text}\n111-1234567-1234567".encode()
    order_pattern = re.compile(r"\d{3}-\d{7}-\d{7}")
    assert (
        AmazonShipper(hass, {})._extract_exception_from_parts([raw], order_pattern)
        is None
    )


def test_extract_exception_from_parts_none(hass):
    """Test _extract_exception_from_parts returns None when no exception body found."""
    shipper = AmazonShipper(hass, {})
    order_pattern = re.compile(r"[0-9]{3}-[0-9]{7}-[0-9]{7}")
    # Non-bytes part
    assert shipper._extract_exception_from_parts([None], order_pattern) is None
    # Message without exception text
    raw = b"Subject: Regular Update\n\nNo exception here"
    assert shipper._extract_exception_from_parts([raw], order_pattern) is None


@pytest.mark.asyncio
async def test_copy_amazon_placeholder_oserror(hass):
    """Test _copy_amazon_placeholder logs an error when copyfile raises OSError."""
    shipper = AmazonShipper(hass, {})
    amazon_path = Path("/mock/amazon/path")

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.anyio.Path.exists",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.copyfile",
            side_effect=OSError("Disk full"),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image._LOGGER.error"
        ) as mock_logger_error,
    ):
        await shipper._copy_amazon_placeholder(amazon_path, "amazon.jpg")
        assert mock_logger_error.called
        assert "Error attempting to copy image" in mock_logger_error.call_args[0][0]


@pytest.mark.asyncio
async def test_amazon_packages_order_details(hass):
    """AMAZON_PACKAGES processing exposes item name and image per order."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"

    raw = await hass.async_add_executor_job(
        Path("tests/test_emails/amazon_shipped_details.eml").read_bytes
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(raw)]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 15),
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=dt.date(2026, 7, 15),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)

    # Shipped Wed Jul 15, arriving Mon Jul 20 -> not arriving today
    assert result[AMAZON_PACKAGES] == 0
    assert result[AMAZON_ORDER] == ["702-4925201-8953856"]
    details = result[AMAZON_ORDER_DETAILS]
    assert details["702-4925201-8953856"]["name"].startswith("OLSA Giant Tumble Tower")
    assert details["702-4925201-8953856"]["image"].startswith(
        "https://m.media-amazon.com/images/I/"
    )
    assert details["702-4925201-8953856"]["delivery_date"] == "2026-07-20"


@pytest.mark.parametrize("newer_first", [True, False])
def test_amazon_delivery_date_prefers_newer_email(newer_first):
    """Keep the newer email's delivery date regardless of processing order."""
    ctx = {"order_details": {"order-1": {"name": "Item"}}}
    older = (dt.date(2026, 7, 20), dt.date(2026, 7, 15))
    newer = (dt.date(2026, 7, 22), dt.date(2026, 7, 16))

    for arrival, email_date in [newer, older] if newer_first else [older, newer]:
        AmazonShipper._record_delivery_date(ctx, "order-1", arrival, email_date)

    assert ctx["order_details"]["order-1"] == {
        "name": "Item",
        "delivery_date": "2026-07-22",
    }


@pytest.mark.parametrize(
    "host",
    [
        "us-prod-temp.s3.amazonaws.com",
        "gb-prod-temp.s3.eu-west-1.amazonaws.com",
        "jp-prod-temp.s3.us-west-2.amazonaws.com",
    ],
)
def test_extract_amazon_image_urls_accepts_delivery_photo_hosts(host):
    """Delivery photo hosts for US, UK and AU emails are accepted."""
    url = f"https://{host}/imageId-76d0abad-c156-118b-bf25-acadf606d030"
    msg = EmailMessage()
    msg.set_content("plain")
    msg.add_alternative(
        f'<html><img src="{url}"><img src="https://m.media-amazon.com/images/I/x.jpg">'
        "</html>",
        subtype="html",
    )

    msg["Subject"] = "Delivered: Your order"
    assert _is_amazon_delivered([msg.as_bytes()], ["Delivered:"]) == (True, [url])


@pytest.mark.asyncio
async def test_amazon_parse_context_deduplication(hass):
    """Verify search_amazon_emails runs only once per process/process_batch cycle."""
    shipper = AmazonShipper(hass, {})
    mock_account = AsyncMock()
    mock_account.host = "imap.gmail.com"
    cache = EmailCache(mock_account)

    raw = await hass.async_add_executor_job(
        Path("tests/test_emails/amazon_shipped_details.eml").read_bytes
    )

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.search_amazon_emails",
            new_callable=AsyncMock,
            return_value=[b"1"],
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [bytearray(raw)]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 7, 15),
        ),
    ):
        result = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        assert mock_search.call_count == 1
        assert result[AMAZON_PACKAGES] == 0
        assert result[AMAZON_ORDER] == ["702-4925201-8953856"]
        assert "702-4925201-8953856" in result[AMAZON_ORDER_DETAILS]

        mock_search.reset_mock()
        cache._cache_rfc822["1"] = ("OK", [bytearray(raw)])
        batch_result = await shipper.process_batch(
            mock_account,
            "today",
            [AMAZON_PACKAGES, "amazon_delivering", AMAZON_ORDER],
            cache,
        )
        assert mock_search.call_count == 1
        assert batch_result[AMAZON_PACKAGES] == 0
        assert batch_result["amazon_delivering"] == 0
        assert batch_result[AMAZON_ORDER] == ["702-4925201-8953856"]
        assert shipper._parsed_context_cache is None

        # Verify standalone calls to AMAZON_DELIVERING and AMAZON_ORDER do not leak cache
        await shipper.process(mock_account, "today", "amazon_delivering")
        assert shipper._parsed_context_cache is None
        await shipper.process(mock_account, "today", AMAZON_ORDER)
        assert shipper._parsed_context_cache is None


@contextmanager
def _host_timezone(zone):
    """Set and restore the process timezone used by get_today and astimezone."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = zone
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.mark.skipif(
    not hasattr(__import__("time"), "tzset"),
    reason="Host timezone tests require time.tzset",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("use_cache", [False, True])
@pytest.mark.parametrize("body", ["", "Arriving today by 10 PM."])
@pytest.mark.parametrize(
    ("zone", "today", "headers", "expected"),
    [
        (
            "America/New_York",
            dt.date(2026, 10, 18),
            ("Mon, 19 Oct 2026 00:30:00 +0000", "Sun, 18 Oct 2026 20:30:00 -0400"),
            1,
        ),
        (
            "America/New_York",
            dt.date(2026, 10, 19),
            ("Mon, 19 Oct 2026 00:30:00 +0000", "Sun, 18 Oct 2026 20:30:00 -0400"),
            0,
        ),
        (
            "Asia/Tokyo",
            dt.date(2026, 10, 19),
            ("Sun, 18 Oct 2026 15:30:00 +0000", "Mon, 19 Oct 2026 00:30:00 +0900"),
            1,
        ),
        (
            "UTC",
            dt.date(2026, 10, 19),
            ("Mon, 19 Oct 2026 00:30:00 +0000", "Sun, 18 Oct 2026 20:30:00 -0400"),
            1,
        ),
        (
            "America/New_York",
            dt.date(2026, 10, 19),
            ("Mon, 19 Oct 2026 18:30:00 +0000", "Mon, 19 Oct 2026 14:30:00 -0400"),
            1,
        ),
    ],
)
async def test_amazon_delivering_equivalent_header_instants(
    hass, zone, today, headers, expected, body, use_cache
):
    """Changing only the Date header's timezone must not change the delivery count."""
    assert parsedate_to_datetime(headers[0]) == parsedate_to_datetime(headers[1])
    account = AsyncMock()
    counts = []
    with (
        _host_timezone(zone),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
        ) as fetch,
    ):
        for date_header in headers:
            raw = (
                "Subject: Out for delivery: Your order 123-4567890-1234567\r\n"
                f"Date: {date_header}\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n\r\n"
                f"{body}"
            ).encode()
            response = ("OK", [raw])
            cache = EmailCache() if use_cache else None
            if cache is not None:
                cache.store("1", "(RFC822)", response)
            fetch.return_value = response
            shipper = AmazonShipper(hass, {})
            result = await shipper.process(
                account, "today", "amazon_delivering", cache=cache
            )
            counts.append(result["amazon_delivering"])
        assert fetch.await_count == (0 if use_cache else 2)
    assert counts == [expected, expected]


@pytest.mark.skipif(
    not hasattr(__import__("time"), "tzset"),
    reason="Host timezone tests require time.tzset",
)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("not a valid date", None),
        ("Sun, 18 Oct 2026 20:30:00", dt.date(2026, 10, 18)),
    ],
)
async def test_amazon_email_date_fallbacks(hass, header, expected):
    """Missing, invalid and timezone-naive dates retain their existing behavior."""
    msg = email.message.Message()
    if header is not None:
        msg["Date"] = header
    with _host_timezone("Asia/Tokyo"):
        assert await AmazonShipper(hass, {})._parse_email_date(msg) == expected


@pytest.mark.asyncio
async def test_amazon_out_for_delivery_multi_item_subject(hass):
    """Multi-item 'Out for delivery N items: ...' subjects count as delivering."""
    today = dt.date(2026, 11, 25)
    raw = (
        b'From: "Amazon.com" <shipment-tracking@amazon.com>\r\n'
        b"Date: Wed, 25 Nov 2026 16:25:23 +0000\r\n"
        b"Subject: Out for delivery 3 items: Computer Case Fans\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Arriving today 11:45 AM - 2:45 PM\r\n"
        b"Order #\r\n"
        b"111-2222222-3333333\r\n"
    )
    account = AsyncMock()
    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [raw]),
        ),
    ):
        shipper = AmazonShipper(hass, {})
        delivering_result = await shipper.process(account, "today", "amazon_delivering")
        packages_result = await shipper.process(account, "today", "amazon_packages")

    assert delivering_result["amazon_delivering"] == 1
    assert packages_result["amazon_packages"] == 1
    assert packages_result["amazon_order"] == ["111-2222222-3333333"]


@pytest.mark.asyncio
async def test_amazon_locker_counted_as_delivered_not_in_transit(hass):
    """Test locker pickup email moves shipped order from in-transit to delivered."""
    today = dt.date(2026, 12, 2)
    shipped_raw = (
        b"From: shipment-tracking@amazon.com\r\n"
        b"Subject: Your Amazon.com order of Widget has shipped!\r\n"
        b"Date: Tue, 1 Dec 2026 10:00:00 +0000\r\n"
        b"\r\n"
        b"Order #113-1234567-7654321\r\n"
        b"Arriving: Wednesday, December 2\r\n"
    )
    locker_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker -\r\n"
        b" 123456\r\n"
        b"Date: Wed, 2 Dec 2026 19:12:19 +0000\r\n"
        b"\r\n"
        b"Hi User, Your package is ready for pickup at the Test Amazon Locker "
        b"for Unit 101 until 12/06/2026 Order #: 113-1234567-7654321.\r\n"
        b"Pickup code\r\n"
        b"123456\r\n"
    )
    account = AsyncMock()

    async def fake_fetch(_account, email_id, _part):
        eid = email_id.decode() if isinstance(email_id, bytes) else email_id
        if eid == "1":
            return ("OK", [shipped_raw])
        return ("OK", [locker_raw])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1 2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"2"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            side_effect=fake_fetch,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_fetch",
            new_callable=AsyncMock,
            side_effect=fake_fetch,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images",
        ),
    ):
        shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com"})
        packages_res = await shipper.process(account, "today", AMAZON_PACKAGES)
        delivered_res = await shipper.process(account, "today", AMAZON_DELIVERED)

    assert packages_res[AMAZON_PACKAGES] == 0
    assert packages_res["amazon_order"] == []
    assert delivered_res[AMAZON_DELIVERED] == 1
    assert delivered_res["amazon_delivered_order"] == ["113-1234567-7654321"]


@pytest.mark.asyncio
async def test_amazon_locker_reminder_not_counted_as_delivered(hass):
    """Test locker Reminder emails are not counted as new deliveries."""
    today = dt.date(2026, 12, 4)
    reminder_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: Reminder: You have a package to pick up at the Test Amazon Locker -\r\n"
        b" 123456\r\n"
        b"Date: Fri, 4 Dec 2026 10:00:00 +0000\r\n"
        b"\r\n"
        b"Hi User, Your package is ready for pickup until 12/06/2026 "
        b"Order #: 113-1234567-7654321.\r\n"
        b"Pickup code\r\n"
        b"123456\r\n"
    )
    account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_search",
            new_callable=AsyncMock,
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.email_fetch",
            new_callable=AsyncMock,
            return_value=("OK", [reminder_raw]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.image.cleanup_images",
        ),
    ):
        shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com"})
        count = await shipper._amazon_search(
            account, None, None, "amazon.com", None, None, ""
        )

    assert count == 0


@pytest.mark.asyncio
async def test_amazon_hub_persists_past_midnight_and_deduplicates_reminders(hass):
    """Test _amazon_hub keeps packages until the hold deadline and deduplicates reminders."""
    today = dt.date(2026, 12, 4)
    original_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker -\r\n"
        b" 123456\r\n"
        b"Date: Wed, 2 Dec 2026 19:12:19 +0000\r\n"
        b"\r\n"
        b"Hi User, Your package is ready for pickup until 12/06/2026 "
        b"Order #: 113-1234567-7654321.\r\n"
        b"Pickup code\r\n"
        b"123456\r\n"
    )
    reminder_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: Reminder: You have a package to pick up at the Test Amazon Locker -\r\n"
        b" 123456\r\n"
        b"Date: Fri, 4 Dec 2026 10:00:00 +0000\r\n"
        b"\r\n"
        b"Hi User, Your package is ready for pickup until 12/06/2026 "
        b"Order #: 113-1234567-7654321.\r\n"
        b"Pickup code\r\n"
        b"123456\r\n"
    )
    account = AsyncMock()

    async def fake_fetch(_account, email_id, _part):
        eid = email_id.decode() if isinstance(email_id, bytes) else email_id
        return ("OK", [original_raw if eid == "1" else reminder_raw])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            side_effect=[("OK", [b""]), ("OK", [b"1 2"])],
        ) as mock_search,
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            side_effect=fake_fetch,
        ),
    ):
        shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com"})
        result = await shipper.process(account, "today", AMAZON_HUB)

    assert result == {AMAZON_HUB: 1, AMAZON_HUB_CODE: ["123456"]}
    # Verify search window looks back past midnight
    assert mock_search.call_args_list[0].args[2] == "29-Nov-2026"


@pytest.mark.asyncio
async def test_amazon_hub_drops_expired_locker_package(hass):
    """Test _amazon_hub excludes packages past their hold deadline or 3-day fallback."""
    expired_until_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker - 111111\r\n"
        b"Date: Wed, 2 Dec 2026 19:12:19 +0000\r\n"
        b"\r\n"
        b"Hi User, Your package is ready for pickup until 12/06/2026.\r\n"
        b"Pickup code 111111\r\n"
    )
    expired_date_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker - 222222\r\n"
        b"Date: Thu, 3 Dec 2026 12:00:00 +0000\r\n"
        b"\r\n"
        b"Pickup code 222222\r\n"
    )
    active_date_raw = (
        b"From: Amazon Locker <thehub@amazon.com>\r\n"
        b"Subject: You have a package to pick up at the Test Amazon Locker - 333333\r\n"
        b"Date: Fri, 4 Dec 2026 12:00:00 +0000\r\n"
        b"\r\n"
        b"Pickup code 333333\r\n"
    )
    account = AsyncMock()
    messages = {"1": expired_until_raw, "2": expired_date_raw, "3": active_date_raw}

    async def fake_fetch(_account, email_id, _part):
        eid = email_id.decode() if isinstance(email_id, bytes) else email_id
        return ("OK", [messages[eid]])

    with (
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=dt.date(2026, 12, 7),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_search",
            new_callable=AsyncMock,
            side_effect=[("OK", [b""]), ("OK", [b"1 2 3"])],
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            new_callable=AsyncMock,
            side_effect=fake_fetch,
        ),
    ):
        shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com"})
        result = await shipper.process(account, "today", AMAZON_HUB)

    assert result == {AMAZON_HUB: 1, AMAZON_HUB_CODE: ["333333"]}


def test_amazon_hub_hold_helpers_edge_cases():
    """Test edge cases for _extract_hub_hold_deadline and _is_hub_email_active."""
    today = dt.date(2026, 12, 7)
    assert _extract_hub_hold_deadline("") is None
    assert _extract_hub_hold_deadline("ready for pickup until 99/99/2026") is None
    assert _is_hub_email_active([None], today) is True
    bad_date_raw = (
        b"Date: not-a-valid-date\r\nSubject: Locker\r\n\r\nPickup code 123456"
    )
    assert _is_hub_email_active([bad_date_raw], today) is True


def _amazon_mx_emails() -> dict[str, bytes]:
    """Load the Amazon México out-for-delivery and shipped emails by IMAP id."""
    return {
        "1": Path("tests/test_emails/amazon_mx_out_for_delivery.eml").read_bytes(),
        "2": Path("tests/test_emails/amazon_mx_shipped.eml").read_bytes(),
    }


@pytest.mark.asyncio
async def test_amazon_com_mx_shipped_and_out_for_delivery(hass):
    """Amazon México emails are found by their Spanish subjects and counted."""
    shipper = AmazonShipper(hass, {"amazon_domain": "amazon.com.mx"})
    mock_account = AsyncMock()
    emails = _amazon_mx_emails()
    today = dt.date(2026, 12, 8)  # a Tuesday: "Llega el martes" means today

    async def _imap_subject_search(account, address, date, subject, header=""):
        # Like an IMAP SUBJECT search: only subjects we ask for come back.
        found = [
            email_id
            for email_id, subject_prefix in (
                ("1", "En proceso de entrega:"),
                ("2", "Enviado:"),
            )
            if subject_prefix in subject
            and any(
                addr.endswith("@amazon.com.mx") and addr.startswith("shipment-tracking")
                for addr in address
            )
        ]
        return ("OK", [" ".join(found).encode()])

    async def _fetch(account, email_id, parts):
        return ("OK", [bytearray(emails[email_id])])

    with (
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            side_effect=_imap_subject_search,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            side_effect=_fetch,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
    ):
        delivering = await shipper.process(mock_account, "today", AMAZON_DELIVERING)
        packages = await shipper.process(mock_account, "today", AMAZON_PACKAGES)

    assert delivering[AMAZON_DELIVERING] == 1
    assert packages[AMAZON_PACKAGES] == 2


@pytest.mark.asyncio
async def test_amazon_fr_out_for_delivery_not_counted_as_delivered(hass):
    """Amazon.fr 'En cours de livraison' emails are delivering, not delivered (#1658)."""
    shipper = AmazonShipper(hass, {"amazon_domain": "amazon.fr"})
    mock_account = AsyncMock()
    today = dt.date(2026, 12, 28)

    msg = EmailMessage()
    msg["From"] = "shipment-tracking@amazon.fr"
    msg["Subject"] = "En cours de livraison : « Test item »"
    msg["Date"] = format_datetime(dt.datetime(2026, 12, 28, 8, 0, tzinfo=dt.UTC))
    msg.set_content(
        "Votre colis est en cours de livraison!\n"
        "Livraison prévue aujourd'hui\n"
        "N° de commande\n"
        "402-1234567-1234567\n"
    )
    raw_msg = msg.as_bytes()

    async def _fetch(account, email_id, parts):
        return ("OK", [raw_msg])

    with (
        patch(
            "custom_components.mail_and_packages.utils.amazon.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.email_fetch",
            side_effect=_fetch,
        ),
        patch(
            "custom_components.mail_and_packages.utils.amazon.get_today",
            return_value=today,
        ),
        patch(
            "custom_components.mail_and_packages.shippers.amazon.search.get_today",
            return_value=today,
        ),
    ):
        delivering = await shipper.process(mock_account, "today", AMAZON_DELIVERING)
        packages = await shipper.process(mock_account, "today", AMAZON_PACKAGES)
        delivered = await shipper.process(mock_account, "today", AMAZON_DELIVERED)

    assert delivering[AMAZON_DELIVERING] == 1
    assert packages[AMAZON_PACKAGES] == 1
    assert delivered[AMAZON_DELIVERED_ORDER] == []
