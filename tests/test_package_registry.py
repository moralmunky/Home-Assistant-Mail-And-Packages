"""Local parcel registry regression tests using synthetic mail only."""

import datetime as dt
from datetime import date
from email import message_from_bytes, policy
from email.contentmanager import ContentManager, raw_data_manager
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
    MAX_MESSAGE_BYTES,
    MAX_MESSAGES,
    MAX_RECORDS,
    REGISTRY_KEY,
    REGISTRY_UPDATED,
    PackageRegistry,
    parse_shipment_message,
)
from custom_components.mail_and_packages.sensor import (
    PackageRegistrySensor,
    async_setup_entry,
)
from custom_components.mail_and_packages.utils.cache import EmailCache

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


def registry(*, include_inbound=True):
    """Registry."""
    store = AsyncMock()
    store.async_load.return_value = None
    with patch(
        "custom_components.mail_and_packages.package_registry.Store", return_value=store
    ):
        return PackageRegistry(
            MagicMock(), "synthetic", include_inbound=include_inbound
        ), store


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
    r.ingest({}, {"ups_delivered": [UPS]}, [], DAY)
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
async def test_normal_cache_fetch_reused_without_extra_imap():
    """Only normal pipeline fetch requests reach IMAP, even with inbound opt-in."""
    r, store = registry()
    r.begin_scan(DAY)
    cache = EmailCache(SimpleNamespace(_folders=["INBOX"]))
    cache.set_full_message_observer(r.queue_cached_message)
    cache._uidvalidity["INBOX"] = "7"
    raw = message("Your order has shipped", f"Tracking number: {UPS}\nPrivate payload")

    async def offload(fn, *args):
        return fn(*args)

    r.hass.async_add_executor_job = AsyncMock(side_effect=offload)
    with patch.object(
        cache, "_fetch_from_imap", return_value=("OK", [bytearray(raw)])
    ) as fetch:
        await cache.fetch("1", "(RFC822)")
        await cache.fetch("1", "(RFC822)")
        assert fetch.await_count == 1
        await r.async_ingest_cached(TODAY)
        assert len(r.packages) == 1
        assert r.hass.async_add_executor_job.await_count == 1
        await cache.fetch("1", "(RFC822)")
        await r.async_ingest_cached(TODAY)
        assert fetch.await_count == 1
        assert r.hass.async_add_executor_job.await_count == 1
    await r.async_save()
    assert "Private payload" not in repr(store.async_save.call_args)
    assert len(r.processed) == 1


@pytest.mark.asyncio
async def test_cached_literal_input_missing_payload_and_budget():
    """Ignore protocol framing and limit optional parsing, never initiate a retry."""
    r, _ = registry()
    r.begin_scan(DAY)

    async def offload(fn, *args):
        return fn(*args)

    r.hass.async_add_executor_job = AsyncMock(side_effect=offload)
    raw = message(
        f"Your shipment is on the way {FEDEX}",
        "Estimated delivery date Sat 1/02/2027",
        sender="TrackingUpdates@fedex.com",
    )
    command = Command("FETCH", "A1")
    command.begin_literal_data(len(raw), raw)
    r.queue_cached_message("INBOX|7|1", ("OK", [b"1 FETCH (UID 1)"]))
    assert not r._pending
    r.queue_cached_message("INBOX|7|1", ("OK", command.response.lines))
    for i in range(2, MAX_MESSAGES + 6):
        r.queue_cached_message(f"INBOX|7|{i}", ("OK", [raw]))
    assert len(r._pending) == MAX_MESSAGES
    await r.async_ingest_cached(TODAY)
    assert r.hass.async_add_executor_job.await_count == 1
    assert len(r.processed) == MAX_MESSAGES
    assert r.packages[0]["status"] == "in_transit"
    assert r.packages[0]["eta"] == "2027-01-02"


def test_daily_registry_default_does_not_expose_early_shipment():
    """Separate flag preserves established daily delivery scope by default."""
    r, _ = registry(include_inbound=False)
    r.begin_scan(DAY)
    raw = message("Your order has shipped", f"Tracking number: {UPS}")
    r.queue_cached_message("INBOX|7|1", ("OK", [raw]))
    assert not r._pending
    r.ingest({const.AMAZON_ORDER: [ORDER]}, {"ups_delivering": [UPS]}, [], DAY)
    assert len(r.packages) == 1
    assert r.packages[0]["status"] == "expected_today"
    r.prune("2027-01-01")
    assert not r.packages


def test_delivered_window_does_not_invent_today_delivery():
    """Historical matches retire an active record, not create a fake delivery."""
    r, _ = registry()
    r.ingest({}, {"ups_delivering": [UPS]}, [], DAY)
    r.ingest(
        {}, {"ups_delivered_window": [UPS], "ups_delivering": [UPS]}, [], "2027-01-01"
    )
    assert not r.packages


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
        patch("custom_components.mail_and_packages.coordinator.logout"),
    ):
        data = await coordinator.process_emails(hass, config)
    assert data["ups_delivering"] == 1
    assert data["ups_delivered"] == 1
    assert data["ups_packages"] == 2
    assert {p["status"] for p in data[REGISTRY_KEY]} == {"expected_today", "delivered"}
    cache.set_full_message_observer.assert_not_called()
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


@pytest.mark.asyncio
async def test_coordinator_inbound_flag_only_observes_existing_fetch(hass):
    """Both modes use exactly the same coordinator search/fetch pipeline."""
    config = {
        CONF_HOST: "mail.example",
        CONF_RESOURCES: ["ups_delivering"],
        const.CONF_SCAN_INTERVAL: 5,
        const.CONF_IMAP_TIMEOUT: 30,
        const.CONF_REGISTRY: True,
        const.CONF_REGISTRY_INBOUND: True,
        "entry_id": "registry_inbound_synthetic",
    }
    coordinator = MailDataUpdateCoordinator(hass, config)
    account = SimpleNamespace(_folders=["INBOX"])
    cache = coordinator.email_cache
    raw = message("Your order has shipped", f"Tracking number: {UPS}")

    async def shippers(account, config, today, since_date, cache):
        await cache.fetch("1", "(RFC822)")
        return {"ups_delivering": 0, "_tracking_details": {}}

    with (
        patch.object(coordinator, "_setup_image_config", return_value=config),
        patch.object(coordinator, "_get_imap_connection", return_value=account),
        patch.object(coordinator, "_update_shippers", side_effect=shippers) as scan,
        patch.object(cache, "_fetch_from_imap", return_value=("OK", [raw])) as fetch,
        patch("custom_components.mail_and_packages.coordinator.logout"),
    ):
        data = await coordinator.process_emails(hass, config)
    scan.assert_awaited_once()
    fetch.assert_awaited_once()
    assert data["ups_delivering"] == 0
    assert len(data[REGISTRY_KEY]) == 1
    assert data[REGISTRY_KEY][0]["status"] == "detected"
    assert cache._full_message_observer is None
    assert not coordinator.package_registry._pending


@pytest.mark.parametrize(
    ("subject", "body", "eta"),
    [
        ("Your shipment is arriving today", "", DAY),
        ("Your shipment is arriving tomorrow", "", "2027-01-01"),
        ("Your order has shipped", "Estimated delivery: 2027-01-03", "2027-01-03"),
        ("Your order has shipped", "Estimated delivery: Jan 4", "2027-01-04"),
        ("Your order has shipped", "Estimated delivery date 2/31/2027", None),
        ("Your order has shipped", "Estimated delivery: 2027-02-31", None),
        ("Your order has shipped", "Estimated delivery: 2028-01-01", None),
    ],
)
def test_delivery_estimate_dates_are_explicit_and_bounded(subject, body, eta):
    """Handle local relative, ISO, rollover and malformed estimates."""
    raw = message(subject, f"Tracking number: {UPS}\n{body}")
    assert parse_shipment_message(raw, TODAY)[0]["eta"] == eta


@pytest.mark.parametrize("raw", [b"", b"x" * (MAX_MESSAGE_BYTES + 1)])
def test_empty_or_overlong_mime_is_ignored(raw):
    """Reject unusable input before parsing a message."""
    assert not parse_shipment_message(raw, TODAY)


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("Date", "not a date"),
        ("Date", "Mon, 30 Nov 2026 12:00:00 -0600"),
        ("Date", "Sun, 3 Jan 2027 12:00:00 -0600"),
        ("From", "someone@localhost"),
    ],
)
def test_unreliable_message_metadata_cannot_advance_parcel(header, value):
    """Require reliable source and recent dated evidence."""
    raw = message("Your package was delivered", f"Tracking number: {UPS}")
    msg = message_from_bytes(raw)
    msg.replace_header(header, value)
    assert not parse_shipment_message(msg.as_bytes(), TODAY)


def test_attachment_and_untrusted_links_do_not_disclose_or_invent_tracking():
    """Exclude attached payload, active markup, and unsafe tracking links."""
    msg = EmailMessage()
    msg["From"] = "shipping@merchant.example"
    msg["Date"] = "Thu, 31 Dec 2026 12:00:00 -0600"
    msg["Subject"] = "Your order has shipped"
    msg.set_content("Shipping confirmation")
    msg.add_alternative(
        f'<a href="http://www.fedex.com/?trknbr={FEDEX}">Track</a>'
        f'<a href="https://user:password@fedex.com/?trknbr={FEDEX}">Track</a>'
        '<a href="https://[bad-host/">Invalid URL</a>'
        f"<script>Tracking number: {UPS}</script>",
        subtype="html",
    )
    msg.add_attachment(
        f"Tracking number: {UPS2}", subtype="plain", filename="private.txt"
    )
    assert parse_shipment_message(msg.as_bytes(), TODAY) == []


@pytest.mark.parametrize(
    ("subject", "expected", "exception"),
    [
        ("Delivery exception for your shipment", "in_transit", True),
        ("Tracking number for your shipment", "detected", False),
    ],
)
def test_carrier_shipment_status_distinguishes_exception_and_label(
    subject, expected, exception
):
    """Label creation is not transit, and exceptions are explicit evidence."""
    raw = message(subject, f"Tracking number: {UPS}", sender="alerts@ups.com")
    parcel = parse_shipment_message(raw, TODAY)[0]
    assert parcel["status"] == expected
    assert parcel["exception"] is exception


@pytest.mark.parametrize(
    "changes",
    [
        {"carrier": "invalid carrier"},
        {"carrier": "ups", "kind": "order", "identifier": ORDER},
        {"identifier": 123456789012},
        {"kind": "unsupported"},
        {"status": "bogus"},
        {"evidence_date": "not-a-date"},
    ],
)
def test_registry_rejects_malformed_observations(changes):
    """Protect the local store from malformed observed metadata."""
    r, _ = registry()
    r.observe({**obs(), **changes}, DAY)
    assert r.records == {}


def test_registry_capacity_updates_existing_entries_only():
    """Bound retained identities without discarding updates to existing parcels."""
    r, _ = registry()
    for i in range(MAX_RECORDS):
        r.observe(obs(f"1Z{i:016d}"), DAY)
    assert len(r.records) == MAX_RECORDS
    r.observe(obs(f"1Z{MAX_RECORDS:016d}"), DAY)
    assert len(r.records) == MAX_RECORDS
    r.observe(obs("1Z0000000000000000", "delivered"), DAY)
    assert r.records["ups:tracking:1Z0000000000000000"]["status"] == "delivered"


def test_exception_remains_without_regressing_furthest_confirmed_status():
    """Both same-stage exception and lower-ranked exception update the flag."""
    r, _ = registry()
    r.observe(obs(status="out_for_delivery"), DAY)
    r.observe(obs(status="out_for_delivery", exception=True), DAY)
    assert r.packages[0]["exception"]
    r2, _ = registry()
    r2.observe(obs(status="out_for_delivery"), DAY)
    r2.observe(obs(status="in_transit", exception=True), "2027-01-01")
    assert r2.packages[0]["status"] == "out_for_delivery"
    assert r2.packages[0]["exception"]


def test_registry_ignores_marketplace_ids_and_ingests_valid_usps_digest():
    """Do not conflate marketplace orders with carrier IDs or accept bad IDs."""
    r, _ = registry()
    r.ingest(
        {},
        {
            "amazon_delivering": [UPS],
            "home_depot_delivering": [UPS],
            "unknown_delivering": [UPS],
            "ups_exception": [None],
        },
        [USPS, "INVALID", None],
        DAY,
    )
    assert len(r.packages) == 1
    assert r.packages[0]["identifier"] == USPS
    assert r.packages[0]["source"] == "informed_delivery"
    assert r.packages[0]["eta"] == DAY


def test_split_amazon_order_reopens_when_delivering_and_delivered():
    """Split orders cannot be counted entirely delivered until active parcels end."""
    r, _ = registry()
    r.ingest({const.AMAZON_DELIVERED_ORDER: [ORDER]}, {}, [], DAY)
    assert r.packages[0]["status"] == "delivered"
    r.ingest(
        {
            const.AMAZON_DELIVERED_ORDER: [ORDER],
            "amazon_delivering_order": [ORDER],
            const.AMAZON_ORDER_DETAILS: {ORDER: "malformed"},
        },
        {},
        [],
        DAY,
    )
    assert r.packages[0]["status"] == "expected_today"
    assert "description" not in r.packages[0]


@pytest.mark.asyncio
async def test_queued_cache_inputs_and_timeout_preserve_registry():
    """Skip protocol-only/failed input and do not mark timed-out work processed."""
    r, _ = registry()
    raw = message("Your order has shipped", f"Tracking number: {UPS}")
    r.begin_scan(DAY)
    r.queue_cached_message("INBOX|7|1", ("NO", [raw]))
    r.queue_cached_message("INBOX|7|1", ("OK", "not literal data"))
    assert not r._pending
    r.queue_cached_message("INBOX|7|1", ("OK", [(3, raw)]))
    assert len(r._pending) == 1
    r.hass.async_add_executor_job = AsyncMock(side_effect=TimeoutError)
    await r.async_ingest_cached(TODAY)
    assert not r.processed
    assert not r.packages
    assert not r._pending


@pytest.mark.asyncio
async def test_cache_observer_resolves_folder_scope_and_isolation():
    """A folder-qualified message retains its UIDVALIDITY and optional failure is local."""
    cache = EmailCache(SimpleNamespace(_folders=["INBOX", "Other Folder"]))
    cache._uidvalidity["Other Folder"] = "7"
    raw = message("Your order has shipped", f"Tracking number: {UPS}")
    result = ("OK", [raw])
    observer = MagicMock()
    cache.set_full_message_observer(observer)
    with patch.object(cache, "_fetch_from_imap", return_value=result) as fetch:
        await cache.fetch("Other%20Folder/1", "(RFC822)")
        observer.assert_called_once_with("Other Folder|7|1", result)
        assert fetch.await_count == 1
        observer.side_effect = ValueError("observer error")
        assert await cache.fetch("Other%20Folder/1", "(RFC822)") == result
        assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_optional_registry_errors_preserve_existing_coordinator_data(
    hass, caplog
):
    """A failed local registry never tears down the ordinary delivery scan."""
    config = {
        CONF_HOST: "mail.example",
        CONF_RESOURCES: ["ups_delivering"],
        const.CONF_SCAN_INTERVAL: 5,
        const.CONF_IMAP_TIMEOUT: 30,
        const.CONF_REGISTRY: True,
        const.CONF_REGISTRY_INBOUND: True,
        "entry_id": "registry_error_synthetic",
    }
    coordinator = MailDataUpdateCoordinator(hass, config)
    r = coordinator.package_registry
    cache = MagicMock()
    now = dt.datetime(2026, 12, 31, tzinfo=dt.UTC)
    prior = [{"identifier": UPS, "kind": "tracking"}]
    coordinator._data = {REGISTRY_KEY: prior, REGISTRY_UPDATED: "previous"}
    data = {"ups_delivering": 1}
    with patch.object(r, "async_load", side_effect=OSError("private mailbox value")):
        await coordinator._async_prepare_package_observer(cache, DAY)
        cache.set_full_message_observer.assert_not_called()
        await coordinator._async_update_package_registry(data, {}, [], now, 0)
    assert data == {
        "ups_delivering": 1,
        REGISTRY_KEY: prior,
        REGISTRY_UPDATED: "previous",
    }
    assert "Optional package enrichment unavailable" in caplog.text
    assert "Package registry could not complete: OSError" in caplog.text
    assert "private mailbox value" not in caplog.text


@pytest.mark.asyncio
async def test_registry_sensor_enrollment_and_pending_first_scan(hass):
    """Opt-in adds one stable mailbox sensor without claiming a value before sync."""
    coordinator = MagicMock()
    coordinator.config = {const.CONF_REGISTRY: True, CONF_RESOURCES: []}
    coordinator.data = {}
    entry = SimpleNamespace(
        entry_id="synthetic",
        data={CONF_HOST: "mail.example", "username": "buyer@example.test"},
        options={},
        runtime_data=SimpleNamespace(coordinator=coordinator),
    )
    add_entities = MagicMock()
    await async_setup_entry(hass, entry, add_entities)
    sensors = add_entities.call_args.args[0]
    registry_sensors = [s for s in sensors if isinstance(s, PackageRegistrySensor)]
    assert len(registry_sensors) == 1
    sensor = registry_sensors[0]
    assert sensor.native_value is None
    assert sensor.device_info["name"] == "buyer@example.test"
    assert sensor.device_info["connections"] == {(const.DOMAIN, "synthetic")}
    coordinator.config[const.CONF_REGISTRY] = False
    await async_setup_entry(hass, entry, add_entities)
    assert not any(
        isinstance(s, PackageRegistrySensor) for s in add_entities.call_args.args[0]
    )


@pytest.mark.parametrize("bad_charset", [True, False])
def test_shipment_parser_skips_invalid_text_alternative(bad_charset):
    """A bad plain-text alternative cannot override valid HTML tracking evidence."""
    raw = message(
        "Your order has shipped",
        f"UPS tracking number: {UPS2}",
        html=f'<a href="https://www.ups.com/track?tracknum={UPS}">Track</a>',
    )
    if bad_charset:
        parsed = message_from_bytes(raw, policy=policy.default)
        list(parsed.iter_parts())[0].set_param("charset", "unknown-synthetic-charset")
        parcels = parse_shipment_message(parsed.as_bytes(), TODAY)
    else:
        manager = ContentManager()
        manager.add_get_handler(
            "text/plain", lambda part: part.get_payload(decode=True)
        )
        manager.add_get_handler("text/html", raw_data_manager.get_content)
        parsed = message_from_bytes(
            raw, policy=policy.default.clone(content_manager=manager)
        )
        with patch(
            "custom_components.mail_and_packages.package_registry.email.message_from_bytes",
            return_value=parsed,
        ):
            parcels = parse_shipment_message(raw, TODAY)
    assert [parcel["identifier"] for parcel in parcels] == [UPS]


@pytest.mark.asyncio
async def test_registry_observer_receives_only_complete_fetches():
    """The merged bounded retry must not feed protocol-only literals to the registry."""
    cache = EmailCache(SimpleNamespace(_folders=["INBOX"]))
    cache._uidvalidity["INBOX"] = "7"
    observer = MagicMock()
    cache.set_full_message_observer(observer)
    empty = ("OK", [b"FETCH completed"])
    raw = message("Your order has shipped", f"Tracking number: {UPS}")
    complete = ("OK", [raw])
    with patch.object(
        cache, "_fetch_from_imap", side_effect=[empty, empty, empty, complete]
    ) as fetch:
        assert await cache.fetch("1") == empty
        observer.assert_not_called()
        assert await cache.fetch("1") == complete
        observer.assert_called_once_with("INBOX|7|1", complete)
        assert fetch.await_count == 4
        assert await cache.fetch("1") == complete
        assert observer.call_count == 2
        assert fetch.await_count == 4
