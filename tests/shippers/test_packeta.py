"""Parse Packeta Poland acceptance notifications without private mailbox data."""

from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.mail_and_packages.const import (
    SENSOR_DATA,
    SENSOR_TYPES,
    SHIPPERS,
)
from custom_components.mail_and_packages.coordinator.helpers import (
    aggregate_package_counts,
)
from custom_components.mail_and_packages.shippers.generic import GenericShipper


@pytest.mark.asyncio
async def test_packeta_canonical_waybill_deduplicates(hass):
    """Use the canonical URL ID despite spaced display text and duplicate emails."""
    message = EmailMessage()
    message["Subject"] = "Przesyłka została przyjęta do wysyłki"
    message.set_content("Numer przesyłki Z 123 4567 890")
    message.add_alternative(
        '<a href="https://tracking.packeta.com/?id=Z1234567890">Z 123 4567 890</a>',
        subtype="html",
    )
    shipper = GenericShipper(hass, {})
    with patch(
        "custom_components.mail_and_packages.utils.shipper.email_fetch",
        new_callable=AsyncMock,
        return_value=("OK", [message.as_bytes()]),
    ):
        tracking = await shipper._process_tracking_numbers(
            "packeta_delivering", [b"1 2"], MagicMock(), None
        )
    assert tracking == ["Z1234567890"]


@pytest.mark.asyncio
async def test_packeta_subject_matching_is_local(hass):
    """Preserve Polish accents and keep sender/date restrictions in IMAP."""
    shipper = GenericShipper(hass, {})
    config = SENSOR_DATA["packeta_delivering"]
    ctx = MagicMock(config=config, sensor_type="packeta_delivering", cache=None)
    ctx.forwarding_header = ""
    with patch(
        "custom_components.mail_and_packages.shippers.generic.search.email_search",
        new_callable=AsyncMock,
        return_value=("OK", [b""]),
    ) as search:
        await shipper._search_for_emails(
            None, config["email"], "03-Dec-2026", config["subject"], ctx
        )
    assert search.call_args.kwargs["address"] == config["email"]
    assert search.call_args.kwargs["date"] == "03-Dec-2026"
    assert search.call_args.kwargs["subject"] == []


def test_packeta_is_in_transit_but_not_due_today():
    """An acceptance email does not predict arrival today or mark completion."""
    assert "packeta" in SHIPPERS
    assert "packeta_delivering" in SENSOR_TYPES
    assert SENSOR_DATA["packeta_packages"] == {}
    assert "packeta_today" not in SENSOR_DATA
    data = {"packeta_delivering": 1, "zpackages_transit": 0, "zpackages_today": 0}
    aggregate_package_counts(data)
    assert data["zpackages_transit"] == 1
    assert data["zpackages_today"] == 0
