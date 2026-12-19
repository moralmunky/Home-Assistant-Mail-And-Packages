"""Tests for the Mercado Libre (Mexico) shipper."""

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

DELIVERED_SUBJECT = "Llegó tu compra, ¡que la disfrutes!"
IN_TRANSIT_SUBJECT = "Tu compra está en camino"
SHIPMENT_ID = "41234567890"
TEST_DATE = "16-Dec-2026"

# Shaped like a real Mercado Libre México delivered email; the buyer, the
# address, the item and every id have been replaced.
EMAIL_DELIVERED = f"""From: Mercado Libre <no-reply@info.mercadolibre.com.mx>
To: testuser@example.com
Subject: =?UTF-8?Q?Lleg=C3=B3_tu_compra,_=C2=A1que_la_disfrutes!?=
MIME-Version: 1.0
Content-Type: text/html; charset=UTF-8
Content-Transfer-Encoding: quoted-printable

<html>
<body>
    <p>Entregado</p>
    <h1>Lleg=C3=B3 tu compra, =C2=A1que la disfrutes!</h1>
    <p>Recibiste Juego de tazas de cer=C3=A1mica.</p>
    <p>Entregamos el 16 de diciembre a las 17:34 hs.</p>
    <a href=3D"https://myaccount.mercadolibre.com.mx/my_purchases/2000000000000001/status">Ir a mi compra</a>
    <a href=3D"https://myaccount.mercadolibre.com.mx/shipments/{SHIPMENT_ID}/csat/review?rating=3D5">5</a>
</body>
</html>
""".encode()

# The multi-day "on its way" notice; it must not count as delivered.
EMAIL_IN_TRANSIT = b"""From: Mercado Libre <no-reply@mercadolibre.com.mx>
To: testuser@example.com
Subject: =?UTF-8?Q?Tu_compra_est=C3=A1_en_camino?=
MIME-Version: 1.0
Content-Type: text/html; charset=UTF-8
Content-Transfer-Encoding: quoted-printable

<html>
<body>
    <h1>Llega entre el 17 y 19 de diciembre</h1>
    <p>=C2=A1En camino! Juego de tazas de cer=C3=A1mica</p>
    <p>El d=C3=ADa de la entrega te avisaremos en qu=C3=A9 horario vamos a pasar por tu domicilio.</p>
</body>
</html>
"""


def test_mercadolibre_registration():
    """Mercado Libre sensors and shipper are registered."""
    sensor_keys = {
        "mercadolibre_delivered",
        "mercadolibre_delivering",
        "mercadolibre_packages",
    }

    assert sensor_keys <= SENSOR_DATA.keys()
    assert sensor_keys <= SENSOR_TYPES.keys()
    assert "mercadolibre_tracking" in SENSOR_DATA
    assert "mercadolibre" in SHIPPERS
    assert SENSOR_DATA["mercadolibre_packages"] == {}
    # No same-day email exists, so nothing is searched for delivering.
    assert SENSOR_DATA["mercadolibre_delivering"] == {}


def test_mercadolibre_delivered_subject_survives_ascii_search():
    """The subject term still matches the real subject once made ASCII.

    Search terms are reduced to ASCII before the IMAP SUBJECT search, so a
    term with accents ("Llegó") would turn into text the subject never
    contains ("Llego").
    """
    for term in SENSOR_DATA["mercadolibre_delivered"]["subject"]:
        assert clean_search_string(term) == term
        assert term in DELIVERED_SUBJECT


async def _process(hass, raw: bytes, subject_header: str, sensor_type: str) -> dict:
    """Run GenericShipper against synthetic email data."""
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
            sensor_type=sensor_type,
        )


@pytest.mark.asyncio
async def test_mercadolibre_delivered(hass):
    """A delivered email counts once and yields the shipment id."""
    result = await _process(
        hass, EMAIL_DELIVERED, DELIVERED_SUBJECT, "mercadolibre_delivered"
    )

    assert result[ATTR_COUNT] == 1
    assert result[ATTR_TRACKING] == [SHIPMENT_ID]


@pytest.mark.asyncio
async def test_mercadolibre_in_transit_not_delivered(hass):
    """The "en camino" notice does not count as delivered."""
    result = await _process(
        hass, EMAIL_IN_TRANSIT, IN_TRANSIT_SUBJECT, "mercadolibre_delivered"
    )

    assert result[ATTR_COUNT] == 0
    assert result[ATTR_TRACKING] == []
