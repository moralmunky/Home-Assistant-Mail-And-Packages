"""Tests for the Walmart Mexico shipper."""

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

ON_THE_WAY_SUBJECT = "Tu pedido está en camino, Ana"
DELIVERED_SUBJECT = " Tu pedido se entregó, Ana"
MODIFIED_SUBJECT = "Tu pedido se modificó"
ORDER_NUMBER = "600000123456789"
TEST_DATE = "07-Dec-2026"


def _walmart_mx_email(subject_qp: str, headline: str, body: str) -> bytes:
    """Build an email shaped like a real Walmart Mexico notice.

    The buyer, the address, the items and every number have been replaced.
    A second 15-digit number (an account id in the real emails) comes first
    so the tracking pattern has to pick the order number, not any number.
    """
    return f"""From: Walmart Mexico <noreply@walmart.com>
To: testuser@example.com
Subject: {subject_qp}
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="=--1"

--=--1
Content-Type: text/html; charset=UTF-8
Content-Transfer-Encoding: quoted-printable

<html>
<body>
    <img src=3D"https://example.com/open?u=3D647000000000001" />
    <p style=3D"margin:0;">{headline}</p>
    <p style=3D"margin:0;">Fecha del pedido: lun, 7 de dic de 2026</p>
    <p style=3D"margin:0;">N=C3=BAmero de pedido: {ORDER_NUMBER}</p>
    {body}
    <p>Direcci=C3=B3n de env=C3=ADo a domicilio: Calle Falsa 123, Ciudad de M=C3=A9xico</p>
    <p>Cereal 860 g UPC: 00750100000001 Pza: 1 $95.00 c/u</p>
</body>
</html>
--=--1--
""".encode()


EMAIL_ON_THE_WAY_TODAY = _walmart_mx_email(
    "=?UTF-8?Q?Tu_pedido_est=C3=A1_en_camino,_Ana?=",
    "=C2=A1Buenas noticias! Tu pedido est=C3=A1 en camino y llegar=C3=A1 hoy.",
    "<p>Tu pedido est=C3=A1 en camino y llegar=C3=A1 el: lun, 7 de diciembre"
    " de 2026 entre 09:21 AM y 10:49 AM .</p>",
)

# Same subject, but the body names a later day instead of "hoy".
EMAIL_ON_THE_WAY_LATER = _walmart_mx_email(
    "=?UTF-8?Q?Tu_pedido_est=C3=A1_en_camino,_Ana?=",
    "=C2=A1Buenas noticias! Tu pedido est=C3=A1 en camino.",
    "<p>Tu pedido est=C3=A1 en camino y llegar=C3=A1 el: jue, 10 de diciembre"
    " de 2026.</p>",
)

EMAIL_DELIVERED = _walmart_mx_email(
    "=?UTF-8?Q?_Tu_pedido_se_entreg=C3=B3,_Ana?=",
    "=C2=A1Gracias por comprar con nosotros!",
    "<p>Tu pedido se entreg=C3=B3, Ana</p>"
    "<p>Tu pedido se entreg=C3=B3 en la direcci=C3=B3n que seleccionaste.</p>",
)

# Shares the "Tu pedido se" subject prefix with the delivered notice.
EMAIL_MODIFIED = _walmart_mx_email(
    "=?UTF-8?Q?Tu_pedido_se_modific=C3=B3?=",
    "Actualizamos tu pedido",
    "<p>Algunos art=C3=ADculos de tu pedido cambiaron.</p>",
)


def test_walmart_mx_registration():
    """Walmart Mexico sensors and shipper are registered."""
    sensor_keys = {
        "walmart_mx_delivered",
        "walmart_mx_delivering",
        "walmart_mx_packages",
    }

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "walmart_mx_tracking" in SENSOR_DATA
    assert "walmart_mx" in SHIPPERS
    assert SENSOR_DATA["walmart_mx_packages"] == {}


def test_walmart_us_config_is_not_body_gated():
    """The Spanish body checks stay off the existing Walmart sensors."""
    for sensor in ("walmart_delivering", "walmart_delivered"):
        assert "body" not in SENSOR_DATA[sensor]
        assert "noreply@walmart.com" not in SENSOR_DATA[sensor]["email"]


@pytest.mark.parametrize(
    ("sensor", "real_subject"),
    [
        ("walmart_mx_delivering", ON_THE_WAY_SUBJECT),
        ("walmart_mx_delivered", DELIVERED_SUBJECT),
    ],
)
def test_walmart_mx_subject_terms_survive_ascii_search(sensor, real_subject):
    """Subject terms still match the real subject once made ASCII.

    Search terms are reduced to ASCII before the IMAP SUBJECT search, so an
    accented term ("está", "entregó") would turn into text the subject
    never contains.
    """
    for term in SENSOR_DATA[sensor]["subject"]:
        assert clean_search_string(term) == term
        assert term.lower() in real_subject.lower()


async def _process(hass, raw: bytes, subject: str, sensor_type: str) -> dict:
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
            return_value=(
                "OK",
                [f"Subject: {subject}\r\n".encode()],
            ),
        ),
    ):
        return await shipper.process(
            account=mock_account,
            date=TEST_DATE,
            sensor_type=sensor_type,
        )


@pytest.mark.asyncio
async def test_walmart_mx_on_the_way_today_is_delivering(hass):
    """The "llegará hoy" notice counts once and yields the order number."""
    result = await _process(
        hass,
        EMAIL_ON_THE_WAY_TODAY,
        "=?UTF-8?Q?Tu_pedido_est=C3=A1_en_camino,_Ana?=",
        "walmart_mx_delivering",
    )

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER_NUMBER]


@pytest.mark.asyncio
async def test_walmart_mx_on_the_way_later_is_not_delivering(hass):
    """An "en camino" notice for a later day does not count."""
    result = await _process(
        hass,
        EMAIL_ON_THE_WAY_LATER,
        "=?UTF-8?Q?Tu_pedido_est=C3=A1_en_camino,_Ana?=",
        "walmart_mx_delivering",
    )

    assert result[ATTR_COUNT] == 0


@pytest.mark.asyncio
async def test_walmart_mx_delivered(hass):
    """A delivered notice counts once and yields the order number."""
    result = await _process(
        hass,
        EMAIL_DELIVERED,
        "=?UTF-8?Q?_Tu_pedido_se_entreg=C3=B3,_Ana?=",
        "walmart_mx_delivered",
    )

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [ORDER_NUMBER]


@pytest.mark.asyncio
async def test_walmart_mx_modified_is_not_delivered(hass):
    """The "se modificó" notice shares the subject prefix but is not delivered."""
    result = await _process(
        hass,
        EMAIL_MODIFIED,
        "=?UTF-8?Q?Tu_pedido_se_modific=C3=B3?=",
        "walmart_mx_delivered",
    )

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []


def test_walmart_mx_delivered_order_leaves_delivering(hass):
    """The shared order number lets the delivered notice clear delivering."""
    shipper = GenericShipper(hass, {})
    delivering = {
        ATTR_COUNT: 1,
        ATTR_TRACKING: [ORDER_NUMBER],
        "walmart_mx_delivering": 1,
    }
    delivered = {
        ATTR_COUNT: 1,
        ATTR_TRACKING: [ORDER_NUMBER],
        "pre_filtered_tracking": [ORDER_NUMBER],
        "walmart_mx_delivered": 1,
    }

    shipper._deduplicate_batch_tracking(
        [("walmart_mx_delivering", delivering), ("walmart_mx_delivered", delivered)]
    )

    assert delivering[ATTR_TRACKING] == []
    assert delivering["walmart_mx_delivering"] == 0
