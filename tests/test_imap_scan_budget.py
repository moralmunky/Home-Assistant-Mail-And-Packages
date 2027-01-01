"""Regression budgets for actual mailbox scans, without network or timing."""

import datetime as dt
import logging
from collections import Counter
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time
from homeassistant.const import CONF_HOST, CONF_RESOURCES, CONF_SCAN_INTERVAL

from custom_components.mail_and_packages.const import (
    CONF_CUSTOM_DAYS,
    CONF_FOLDER,
    CONF_IMAP_TIMEOUT,
)
from custom_components.mail_and_packages.coordinator import MailDataUpdateCoordinator
from tests.imap_budget import HEADER_PARTS, Mailbox, Message

_LOGGER = logging.getLogger(__name__)

DAY = dt.date(2026, 12, 31)
ARCHIVE = "Delivery Archive"
CARRIERS = ("ups", "fedex", "capost", "dhl_parcel_nl")
RESOURCES = [
    *(
        f"{carrier}_{state}"
        for carrier in CARRIERS
        for state in ("delivering", "delivered", "packages")
    ),
    "zpackages_delivering",
    "zpackages_delivered",
    "zpackages_transit",
]


def make_mailbox(capabilities: frozenset[str]) -> Mailbox:
    """Create independent synthetic notices with distinct UIDs across folders."""
    return Mailbox(
        folders={
            "INBOX": [
                Message(
                    1,
                    "mcinfo@ups.com",
                    "Your UPS Package was delivered 1Z0000000000000001",
                    DAY,
                ),
                Message(
                    2,
                    "pkginfo@ups.com",
                    "UPS Update: Package Scheduled for Delivery Today 1Z0000000000000002",
                    DAY,
                ),
                Message(
                    3,
                    "TrackingUpdates@fedex.com",
                    "Your package is scheduled for delivery today 100000000001",
                    DAY,
                ),
                Message(
                    4,
                    "donotreply@canadapost.postescanada.ca",
                    "Delivery Notification 2000000000000001",
                    DAY,
                ),
                Message(
                    5,
                    "noise@example.invalid",
                    "Your UPS Package was delivered 1Z0000000000000099",
                    DAY,
                ),
                Message(
                    6,
                    "TrackingUpdates@fedex.com",
                    "Your package is scheduled for delivery today 100000000002",
                    DAY,
                ),
            ],
            ARCHIVE: [
                Message(
                    101,
                    "mcinfo@ups.com",
                    "Your UPS Package was delivered 1Z0000000000000003",
                    DAY,
                ),
                Message(
                    102,
                    "TrackingUpdates@fedex.com",
                    "Your package has been delivered 100000000003",
                    DAY,
                ),
                Message(
                    103,
                    "donotreply-nepasrepondre@notifications.canadapost-postescanada.ca",
                    "Your parcel is out for delivery 2000000000000002",
                    DAY,
                ),
                Message(
                    104,
                    "noreply@dhlparcel.nl",
                    "Je pakket is bezorgd DHL000000000001",
                    DAY,
                ),
                Message(
                    105,
                    "noreply@dhlparcel.nl",
                    "We staan vandaag DHL000000000002",
                    DAY,
                ),
                Message(
                    106,
                    "TrackingUpdates@fedex.com",
                    "Your package has been delivered 100000000099",
                    DAY - dt.timedelta(days=5),
                ),
            ],
        },
        capabilities=capabilities,
    )


def assert_counts(data: dict, additional_fedex: int) -> None:
    """Require complete delivery/rollup results, not solely cheap command counts."""
    assert {key: data[key] for key in RESOURCES} == {
        "ups_delivering": 1,
        "ups_delivered": 2,
        "ups_packages": 3,
        "fedex_delivering": 2 + additional_fedex,
        "fedex_delivered": 1,
        "fedex_packages": 3 + additional_fedex,
        "capost_delivering": 1,
        "capost_delivered": 1,
        "capost_packages": 2,
        "dhl_parcel_nl_delivering": 1,
        "dhl_parcel_nl_delivered": 1,
        "dhl_parcel_nl_packages": 2,
        "zpackages_delivering": 5 + additional_fedex,
        "zpackages_delivered": 5,
        "zpackages_transit": 5 + additional_fedex,
    }


@pytest.mark.parametrize(
    ("capabilities", "max_search"),
    [(frozenset(), 66), (frozenset({"X-GM-EXT-1"}), 16)],
    ids=["generic", "gmail-capable"],
)
@freeze_time("2026-12-31 12:00:00", real_asyncio=True)
async def test_imap_scan_command_budget(hass, capabilities, max_search):
    """Bound cold/repeat/new-arrival scans and ensure the cache retains real results."""
    mailbox = make_mailbox(capabilities)
    coordinator = MailDataUpdateCoordinator(
        hass,
        {
            CONF_HOST: "imap.example.invalid",
            CONF_SCAN_INTERVAL: 5,
            CONF_CUSTOM_DAYS: 3,
            CONF_IMAP_TIMEOUT: 60,
            CONF_RESOURCES: RESOURCES,
            CONF_FOLDER: list(mailbox.folders),
            "entry_id": "scan_budget",
        },
    )

    async def login(*_args, **_kwargs):
        return mailbox.connect()

    # Only replace network login and unrelated image setup; the real
    # coordinator selects folders, processes shippers and saves its cache.
    with (
        patch(
            "custom_components.mail_and_packages.coordinator.login", side_effect=login
        ),
        patch.object(
            coordinator, "_setup_image_config", return_value=coordinator.config
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.GenericShipper._setup_image_extraction",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        cold = await coordinator._async_update_data()
        assert_counts(cold, 0)
        cold_trace = mailbox.scans[-1]
        assert all(count == 1 for count in cold_trace.requested_literals.values())
        assert not any(
            uid in {"5", "106"} for _, uid, _ in cold_trace.requested_literals
        )
        assert cold_trace.counts <= Counter(
            {"SELECT": 20, "UID SEARCH": max_search, "UID FETCH": 19, "LOGOUT": 1}
        ), cold_trace.counts
        assert cold_trace.counts["LOGOUT"] == 1
        _LOGGER.info(
            "Cold scan commands: %s, literals: %s",
            cold_trace.counts,
            cold_trace.requested_literals,
        )

        warm = await coordinator._async_update_data()
        assert_counts(warm, 0)
        warm_trace = mailbox.scans[-1]
        assert warm_trace.counts == Counter({"SELECT": 2, "LOGOUT": 1})

        mailbox.folders[ARCHIVE].append(
            Message(
                107,
                "TrackingUpdates@fedex.com",
                "Your package is scheduled for delivery today 100000000004",
                DAY,
            )
        )
        changed = await coordinator._async_update_data()
        assert_counts(changed, 1)
        changed_trace = mailbox.scans[-1]
        _LOGGER.info(
            "Changed scan commands: %s, literals: %s",
            changed_trace.counts,
            changed_trace.requested_literals,
        )
        assert changed_trace.counts <= Counter(
            {"SELECT": 18, "UID SEARCH": max_search, "UID FETCH": 2, "LOGOUT": 1}
        ), changed_trace.counts
        assert changed_trace.counts["LOGOUT"] == 1
        # No older literal should be fetched again. A future optimization may
        # need fewer sections of the new message, so these are upper bounds.
        assert changed_trace.requested_literals
        assert changed_trace.requested_literals <= Counter(
            {
                (ARCHIVE, "107", HEADER_PARTS): 1,
                (ARCHIVE, "107", "(RFC822)"): 1,
            }
        )
        assert_counts(await coordinator._async_update_data(), 1)
        assert mailbox.scans[-1].counts == Counter({"SELECT": 2, "LOGOUT": 1})

    assert len(mailbox.scans) == 4
