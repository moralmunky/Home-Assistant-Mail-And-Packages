"""Tests for the FedEx Mexico shipper."""

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    ATTR_COUNT,
    ATTR_TRACKING,
    SENSOR_DATA,
    SENSOR_TYPES,
    SHIPPERS,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.utils.imap_query import (
    clean_search_string,
)

TRACKING = "880000000001"
OUT_FOR_DELIVERY_SUBJECT = f"Tu envío salió para su entrega hoy {TRACKING}"
OUT_FOR_DELIVERY_HEADER = (
    f"=?UTF-8?Q?Tu_env=C3=ADo_sali=C3=B3_para_su_entrega_hoy_{TRACKING}?="
)
IN_TRANSIT_SUBJECT = f"Tu envío está en camino {TRACKING}"
IN_TRANSIT_HEADER = f"=?UTF-8?Q?Tu_env=C3=ADo_est=C3=A1_en_camino_{TRACKING}?="
TEST_DATE = "10-Dec-2026"


def _fedex_mx_email(subject_header: str, spanish: str, english: str) -> bytes:
    """Build an email shaped like a real FedEx Mexico notice.

    The real notices are bilingual (Spanish, then English) in one HTML
    part. The recipient, the shipper and the tracking number have been
    replaced.
    """
    return f"""From: =?UTF-8?Q?FedEx_M=C3=A9xico?= <noreply@fedex.com>
To: testuser@example.com
Subject: {subject_header}
MIME-Version: 1.0
Content-Type: text/html; charset=UTF-8
Content-Transfer-Encoding: quoted-printable

<html>
<body>
    <p>Hola, Ana Ejemplo. {spanish}</p>
    <p>ID de rastreo {TRACKING}</p>
    <p>Servicio FedEx Express Saver</p>
    <p>Hi, Ana Ejemplo. {english}</p>
    <p>Tracking ID {TRACKING}</p>
</body>
</html>
""".encode()


EMAIL_OUT_FOR_DELIVERY = _fedex_mx_email(
    OUT_FOR_DELIVERY_HEADER,
    "Tu env=C3=ADo de Tienda Ejemplo sali=C3=B3 para su entrega hoy.",
    "Your shipment from Tienda Ejemplo is out for delivery today.",
)

# Sent one to four days before delivery; it must not count as delivering.
EMAIL_IN_TRANSIT = _fedex_mx_email(
    IN_TRANSIT_HEADER,
    "Tu env=C3=ADo de Tienda Ejemplo est=C3=A1 en camino.",
    "Your shipment from Tienda Ejemplo is on its way.",
)


def test_fedex_mx_registration():
    """FedEx Mexico sensors and shipper are registered."""
    sensor_keys = {
        "fedex_mx_delivered",
        "fedex_mx_delivering",
        "fedex_mx_packages",
    }

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "fedex_mx" in SHIPPERS
    assert SENSOR_DATA["fedex_mx_packages"] == {}
    # FedEx Mexico sends no delivered email, and a persisted tracking
    # number would never be cleared, so neither is configured.
    assert SENSOR_DATA["fedex_mx_delivered"] == {}
    assert SENSOR_DATA["fedex_mx_tracking"] == {}


def test_fedex_mx_subject_term_survives_ascii_search():
    """The subject term still matches the real subject once made ASCII.

    Search terms are reduced to ASCII before the IMAP SUBJECT search, so
    "salió" would become "salio" and never match.
    """
    for term in SENSOR_DATA["fedex_mx_delivering"]["subject"]:
        assert clean_search_string(term) == term
        assert term in OUT_FOR_DELIVERY_SUBJECT
        assert term not in IN_TRANSIT_SUBJECT


def test_fedex_us_subjects_do_not_match_fedex_mx():
    """The Spanish notices are not double counted on the FedEx sensors."""
    for sensor in ("fedex_delivering", "fedex_delivered"):
        for term in SENSOR_DATA[sensor]["subject"]:
            assert term.lower() not in OUT_FOR_DELIVERY_SUBJECT.lower()
            assert term.lower() not in IN_TRANSIT_SUBJECT.lower()


def test_fedex_mx_ignores_extended_search_window():
    """Out-for-delivery notices are searched only for the current day."""
    assert (
        GenericShipper._determine_search_date(
            "fedex_mx_delivering",
            "10-Dec-2026",
            "07-Dec-2026",
        )
        == "10-Dec-2026"
    )
    assert (
        GenericShipper._determine_search_date(
            "fedex_delivering",
            "10-Dec-2026",
            "07-Dec-2026",
        )
        == "07-Dec-2026"
    )


async def _process(hass, raw: bytes, subject_header: str) -> dict:
    """Run GenericShipper against one synthetic email."""
    shipper = GenericShipper(hass, {})
    mock_account = AsyncMock()

    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.email.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.utils.shipper.email_fetch",
            return_value=("OK", [raw]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.helpers.email_fetch_headers",
            return_value=("OK", [f"Subject: {subject_header}\r\n".encode()]),
        ),
    ):
        return await shipper.process(
            account=mock_account,
            date=TEST_DATE,
            sensor_type="fedex_mx_delivering",
        )


@pytest.mark.asyncio
async def test_fedex_mx_out_for_delivery_is_delivering(hass):
    """The out-for-delivery notice counts once, without persistent tracking."""
    result = await _process(hass, EMAIL_OUT_FOR_DELIVERY, OUT_FOR_DELIVERY_HEADER)

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == []


@pytest.mark.asyncio
async def test_fedex_mx_in_transit_is_not_delivering(hass):
    """The multi-day "en camino" notice does not count as delivering."""
    result = await _process(hass, EMAIL_IN_TRANSIT, IN_TRANSIT_HEADER)

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []
