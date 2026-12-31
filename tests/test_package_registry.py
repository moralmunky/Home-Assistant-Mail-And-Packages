"""Local parcel registry regression tests using synthetic mail only."""

from datetime import date
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioimaplib.aioimaplib import Command
from homeassistant.const import CONF_HOST, CONF_RESOURCES

from custom_components.mail_and_packages import const
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator
from custom_components.mail_and_packages.diagnostics import async_get_device_diagnostics
from custom_components.mail_and_packages.package_registry import (
    MAX_MESSAGES,
    REGISTRY_KEY,
    REGISTRY_UPDATED,
    PackageRegistry,
    parse_shipment_message,
)
from custom_components.mail_and_packages.sensor import PackageRegistrySensor

TODAY = date(2026, 12, 31)
DAY = TODAY.isoformat()
UPS = "1Z0000000000000001"
UPS2 = "1Z0000000000000002"
USPS = "9200000000000000000001"
FEDEX = "123456789012"
ORDER = "123-1234567-1234567"


def message(subject, body, sender="shipping@merchant.example", html=None):
    """Message."""
    msg = EmailMessage()
    msg["Date"] = "Thu, 31 Dec 2026 12:00:00 -0600"
    msg["From"] = sender
    msg["To"] = "buyer@example.test"
    msg["Subject"] = subject
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def registry():
    """Registry."""
    store = AsyncMock()
    store.async_load.return_value = None
    with patch(
        "custom_components.mail_and_packages.package_registry.Store", return_value=store
    ):
        return PackageRegistry(MagicMock(), "synthetic"), store


def obs(number=UPS, status="detected", **kw):
    """Obs."""
    return {
        "carrier": "ups",
        "identifier": number,
        "status": status,
        "evidence_date": DAY,
        "source": "shipment_email",
        **kw,
    }


def test_merchant_tracking_is_detected_not_confirmed():
    """Merchant tracking is detected not confirmed."""
    raw = message(
        "Your order has shipped",
        f"UPS tracking number: {UPS}\nEstimated delivery: January 3, 2027\n123 Private Street\nOrder 999999999999",
    )
    parcels = parse_shipment_message(raw, TODAY)
    assert len(parcels) == 1
    p = parcels[0]
    assert p["identifier"] == UPS
    assert p["status"] == "detected"
    assert p["merchant"] == "merchant.example"
    assert p["eta"] == "2027-01-03"
    assert "Private Street" not in repr(p)
    assert "buyer@example" not in repr(p)
    assert "999999999999" not in repr(p)


def test_fedex_number_requires_carrier_context_or_official_link():
    """Fedex number requires carrier context or official link."""
    assert (
        parse_shipment_message(
            message("Your shipment is on its way", f"Tracking number: {FEDEX}"), TODAY
        )
        == []
    )
    p = parse_shipment_message(
        message("Your shipment is on its way", f"FedEx tracking number: {FEDEX}"), TODAY
    )[0]
    assert p["carrier"] == "fedex"
    raw = message(
        "Your shipment is on its way",
        "Track your package",
        html=f'<a href="https://www.fedex.com/fedextrack/?trknbr={FEDEX}">Track</a>',
    )
    assert parse_shipment_message(raw, TODAY)[0]["identifier"] == FEDEX
    raw = message(
        "Your shipment is on its way",
        "Track your package",
        html=f'<a href="https://fedex.com.evil.example/fedextrack/?trknbr={FEDEX}">Track</a>',
    )
    assert parse_shipment_message(raw, TODAY) == []


def test_unrelated_subject_and_ambiguous_delivery_do_not_advance():
    """Unrelated subject and ambiguous delivery do not advance."""
    assert (
        parse_shipment_message(
            message("Your bank verification", f"UPS tracking number: {UPS}"), TODAY
        )
        == []
    )
    raw = message(
        "Your package was delivered", f"Tracking number: {UPS}\nTracking number: {UPS2}"
    )
    assert {p["status"] for p in parse_shipment_message(raw, TODAY)} == {"detected"}
    raw = message(
        "Your order has shipped",
        f"Tracking number: {UPS}\nDelivered terms and conditions",
    )
    assert parse_shipment_message(raw, TODAY)[0]["status"] == "detected"


def test_carrier_exact_status_and_aggregate_count_never_cross_assign():
    """Carrier exact status and aggregate count never cross assign."""
    r, _ = registry()
    r.observe(obs(UPS), DAY)
    r.observe(obs(UPS2), DAY)
    r.ingest({"ups_delivered": 5}, {}, [], DAY)
    assert {p["status"] for p in r.packages} == {"detected"}
    r.ingest({"ups_delivered": 8}, {"ups_delivered": [UPS]}, [], DAY)
    lookup = {p["identifier"]: p for p in r.packages}
    assert lookup[UPS]["status"] == "delivered"
    assert lookup[UPS2]["status"] == "detected"
    assert lookup[UPS]["tracking_url"] == f"https://www.ups.com/track?tracknum={UPS}"
    r.ingest({}, {"ups_delivering": [UPS]}, [], "2027-01-02")
    assert r.records[f"ups:tracking:{UPS}"]["status"] == "delivered"


def test_detected_order_is_not_fabricated_tracking_number():
    """Detected order is not fabricated tracking number."""
    r, _ = registry()
    r.ingest(
        {
            const.AMAZON_ORDER: [ORDER],
            const.AMAZON_DELIVERED_ORDER: [ORDER],
            const.AMAZON_ORDER_DETAILS: {
                ORDER: {
                    "name": "Fictional gadget",
                    "delivery_date": "2027-01-04",
                    "image": "https://private.example",
                }
            },
        },
        {},
        [],
        DAY,
    )
    assert len(r.packages) == 1
    p = r.packages[0]
    assert p["kind"] == "order"
    assert p["tracking_number"] is None
    assert p["status"] == "in_transit"
    assert p["eta"] == "2027-01-04"
    assert "private.example" not in repr(p)
    r.ingest({const.AMAZON_DELIVERED_ORDER: [ORDER]}, {}, [], "2027-01-04")
    assert r.packages[0]["status"] == "delivered"


def test_explicit_out_for_delivery_exception_and_retention():
    """Explicit out for delivery exception and retention."""
    r, _ = registry()
    raw = message(
        "Your package is out for delivery",
        f"Tracking number: {UPS}",
        sender="alerts@ups.com",
    )
    r.observe(parse_shipment_message(raw, TODAY)[0], DAY)
    assert r.packages[0]["status"] == "out_for_delivery"
    r.ingest({}, {"ups_exception": [UPS]}, [], DAY)
    assert r.packages[0]["exception"]
    assert r.packages[0]["status"] == "out_for_delivery"
    r.ingest({}, {"ups_delivered_window": [UPS]}, [], DAY)
    assert r.packages[0]["status"] == "delivered"
    assert not r.packages[0]["exception"]
    r.prune("2027-02-02")
    assert r.packages == []


@pytest.mark.asyncio
async def test_storage_survives_and_does_not_rewrite_unchanged():
    """Storage survives and does not rewrite unchanged."""
    r, store = registry()
    await r.async_load()
    r.observe(obs(), DAY)
    await r.async_save()
    store.async_save.assert_awaited_once()
    saved = store.async_save.call_args.args[0]
    await r.async_save()
    store.async_save.assert_awaited_once()
    r2, store2 = registry()
    store2.async_load.return_value = saved
    await r2.async_load()
    assert r2.packages == r.packages
    r2.ingest({}, {"ups_delivered": [UPS]}, [], DAY)
    await r2.async_save()
    assert r2.packages[0]["status"] == "delivered"


@pytest.mark.asyncio
async def test_bounded_peek_fetch_uidvalidity_dedupe_and_no_raw_save():
    """Bounded peek fetch uidvalidity dedupe and no raw save."""
    r, store = registry()
    account = SimpleNamespace(_folders=["INBOX"], _folder_uidvalidity={"INBOX": "7"})
    cache = MagicMock()
    cache.async_check_uidvalidity = AsyncMock()
    cache.get_cached.return_value = None

    async def offload(fn, *args):
        return fn(*args)

    cache.hass.async_add_executor_job = AsyncMock(side_effect=offload)
    raw = message("Your order has shipped", f"Tracking number: {UPS}\nPrivate payload")
    with (
        patch(
            "custom_components.mail_and_packages.package_registry.email_search",
            return_value=("OK", [b"1 1 2"]),
        ) as search,
        patch(
            "custom_components.mail_and_packages.package_registry.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.package_registry._execute_uid_fetch",
            return_value=("OK", [raw]),
        ) as fetch,
    ):
        assert await r.async_scan(account, cache, TODAY)
        assert len(r.packages) == 1
        assert fetch.await_count == 2
        assert all("BODY.PEEK[]" in call.args[2] for call in fetch.await_args_list)
        assert search.await_args.kwargs["subject"]
        assert await r.async_scan(account, cache, TODAY)
        assert fetch.await_count == 2
        account._folder_uidvalidity["INBOX"] = "8"
        assert await r.async_scan(account, cache, TODAY)
        assert fetch.await_count == 4
    await r.async_save()
    assert "Private payload" not in repr(store.async_save.call_args)
    assert len(r.processed) == 4


@pytest.mark.asyncio
async def test_aioimaplib_literal_and_missing_payload_retry():
    """Real aioimaplib FETCH literals are bytearrays; never skip their content."""
    r, _ = registry()
    account = SimpleNamespace(_folders=["INBOX"], _folder_uidvalidity={"INBOX": "7"})
    cache = MagicMock()
    cache.async_check_uidvalidity = AsyncMock()
    cache.get_cached.return_value = None

    async def offload(fn, *args):
        return fn(*args)

    cache.hass.async_add_executor_job = AsyncMock(side_effect=offload)
    raw = message(
        f"Your shipment is on the way {FEDEX}",
        "Estimated delivery date Sat 1/02/2027",
        sender="TrackingUpdates@fedex.com",
        html="<a href='https://www.fedex.com/fedextrack/?trknbr=111111111111'>Other link</a> Estimated delivery date Sat 1/02/2027",
    )
    command = Command("FETCH", "A1")
    command.begin_literal_data(len(raw), raw)
    parts = command.response.lines
    assert isinstance(parts[0], bytearray)
    with (
        patch(
            "custom_components.mail_and_packages.package_registry.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch(
            "custom_components.mail_and_packages.package_registry.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.package_registry._execute_uid_fetch",
            side_effect=[("OK", [b"1 FETCH (UID 1)"]), ("OK", parts)],
        ) as fetch,
    ):
        assert not await r.async_scan(account, cache, TODAY)
        assert not r.processed
        assert await r.async_scan(account, cache, TODAY)
        assert fetch.await_count == 2
        assert len(r.packages) == 1
        assert r.packages[0]["carrier"] == "fedex"
        assert r.packages[0]["identifier"] == FEDEX
        assert r.packages[0]["status"] == "in_transit"
        assert r.packages[0]["eta"] == "2027-01-02"
        assert len(r.processed) == 1


@pytest.mark.asyncio
async def test_scan_cap():
    """Scan cap."""
    r, _ = registry()
    account = SimpleNamespace(_folders=["INBOX"], _folder_uidvalidity={"INBOX": "7"})
    cache = MagicMock()
    cache.async_check_uidvalidity = AsyncMock()
    cache.get_cached.return_value = None
    cache.hass.async_add_executor_job = AsyncMock(return_value=[])
    payload = b" ".join(str(i).encode() for i in range(1, MAX_MESSAGES + 3))
    with (
        patch(
            "custom_components.mail_and_packages.package_registry.email_search",
            return_value=("OK", [payload]),
        ),
        patch(
            "custom_components.mail_and_packages.package_registry.selectfolder",
            return_value=True,
        ),
        patch(
            "custom_components.mail_and_packages.package_registry._execute_uid_fetch",
            return_value=("OK", [b"Subject: Example\r\n\r\nNo tracking"]),
        ) as fetch,
    ):
        assert not await r.async_scan(account, cache, TODAY)
        assert fetch.await_count == MAX_MESSAGES
        assert await r.async_scan(account, cache, TODAY)
        assert fetch.await_count == MAX_MESSAGES + 2


def test_registry_sensor_preserves_stable_id_and_separate_orders():
    """Registry sensor preserves stable id and separate orders."""
    r, _ = registry()
    r.observe(obs(), DAY)
    r.ingest({const.AMAZON_ORDER: [ORDER]}, {}, [], DAY)
    coordinator = MagicMock()
    coordinator.data = {
        REGISTRY_KEY: r.packages,
        REGISTRY_UPDATED: "2026-12-31T00:00:00Z",
    }
    entry = SimpleNamespace(
        entry_id="synthetic",
        data={"host": "mail.example", "username": "buyer@example.test"},
    )
    sensor = PackageRegistrySensor(entry, coordinator)
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["active_orders"] == 1
    assert sensor.unique_id.endswith("_package_registry_synthetic")
    assert len(sensor.extra_state_attributes["packages"]) == 2
    assert "packages" in sensor._unrecorded_attributes


@pytest.mark.asyncio
async def test_coordinator_opt_in_extends_existing_counts(hass):
    """Coordinator opt in extends existing counts."""
    config = {
        CONF_HOST: "mail.example",
        CONF_RESOURCES: ["ups_delivering", "ups_delivered", "ups_packages"],
        const.CONF_SCAN_INTERVAL: 5,
        const.CONF_IMAP_TIMEOUT: 30,
        const.CONF_REGISTRY: True,
        "entry_id": "registry_synthetic",
    }
    coordinator = MailDataUpdateCoordinator(hass, config)
    account = SimpleNamespace(_folders=["INBOX"])
    shipper_data = {
        "ups_delivering": 1,
        "ups_delivered": 1,
        "ups_packages": 2,
        "_tracking_details": {"ups_delivering": [UPS], "ups_delivered": [UPS2]},
    }
    cache = AsyncMock()
    cache.set_account = MagicMock()
    coordinator.email_cache = cache
    with (
        patch.object(coordinator, "_setup_image_config", return_value=config),
        patch.object(coordinator, "_get_imap_connection", return_value=account),
        patch.object(coordinator, "_update_shippers", return_value=shipper_data),
        patch.object(
            coordinator.package_registry, "async_scan", return_value=True
        ) as scan,
        patch("custom_components.mail_and_packages.coordinator.logout"),
    ):
        data = await coordinator.process_emails(hass, config)
    assert data["ups_delivering"] == 1
    assert data["ups_delivered"] == 1
    assert data["ups_packages"] == 2
    assert {p["status"] for p in data[REGISTRY_KEY]} == {"in_transit", "delivered"}
    scan.assert_awaited_once()
    disabled = MailDataUpdateCoordinator(hass, {**config, const.CONF_REGISTRY: False})
    assert disabled.package_registry is None


@pytest.mark.asyncio
async def test_registry_diagnostics_omits_private_parcels(hass):
    """Registry diagnostics omits private parcels."""
    entry = SimpleNamespace(
        data={},
        options={},
        runtime_data=SimpleNamespace(
            coordinator=SimpleNamespace(
                data={
                    REGISTRY_KEY: [
                        {"tracking_number": UPS, "merchant": "private.example"}
                    ],
                    "mail_updated": DAY,
                }
            )
        ),
    )
    result = await async_get_device_diagnostics(hass, entry, MagicMock())
    assert UPS not in repr(result)
    assert "private.example" not in repr(result)
    assert result["mail_updated"] == DAY


def test_fedex_delivery_manager_on_the_way_numeric_eta():
    """FedEx's genuine numeric subject ID is an in-transit parcel before delivery day."""
    raw = message(
        f"Your shipment is on the way {FEDEX}",
        "Estimated delivery date Sat 1/02/2027",
        sender="TrackingUpdates@fedex.com",
    )
    records = parse_shipment_message(raw, TODAY)
    assert len(records) == 1
    assert records[0]["carrier"] == "fedex"
    assert records[0]["identifier"] == FEDEX
    assert records[0]["status"] == "in_transit"
    assert records[0]["eta"] == "2027-01-02"
    # Bare numbers in merchant subjects must not become a FedEx shipment.
    assert (
        parse_shipment_message(
            message(
                f"Your shipment is on the way {FEDEX}",
                "Estimated delivery date Sat 1/02/2027",
            ),
            TODAY,
        )
        == []
    )


def test_usps_expected_delivery_subject():
    """Expected-delivery notice counts as inbound, not delivered or out for delivery."""
    raw = message(
        f"USPS® Expected Delivery by Saturday, January 2, 2027 arriving by 9:00pm {USPS}",
        "See tracking",
        sender="auto-reply@tracking.usps.com",
    )
    result = parse_shipment_message(raw, TODAY)
    assert len(result) == 1
    assert result[0]["identifier"] == USPS
    assert result[0]["status"] == "in_transit"
    assert result[0]["eta"] == "2027-01-02"


def test_usps_item_delivered_subject():
    """First-party USPS delivery notice clears an inbound tracking record."""
    raw = message(
        f"USPS® Item Delivered, In/At Mailbox {USPS}",
        "See tracking",
        sender="auto-reply@tracking.usps.com",
    )
    records = parse_shipment_message(raw, TODAY)
    assert len(records) == 1
    assert records[0]["identifier"] == USPS
    assert records[0]["status"] == "delivered"
