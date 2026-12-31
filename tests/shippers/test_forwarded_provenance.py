"""Regression tests for shared-forwarder retailer misattribution."""

from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import SENSOR_DATA
from custom_components.mail_and_packages.shippers.generic import GenericShipper
from custom_components.mail_and_packages.shippers.generic.helpers import SearchContext
from custom_components.mail_and_packages.shippers.generic.provenance import (
    addresses,
    filter_forwarded_candidates,
    original_senders,
    sender_matches,
)

FWD = "forwarder@example.test"


def msg(sender, subject, body, html=None):
    """Synthetic no-private-data mail."""
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    return message.as_bytes()


def forward(sender, subject="Delivered: test order"):
    """Create an Outlook-style forward with an original-sender block."""
    return msg(
        FWD,
        subject,
        f"From: Service <{sender}>\nSent: Thursday\nTo: Example buyer\nSubject: Delivered\nYour package was delivered.",
    )


@pytest.mark.asyncio
async def test_shared_forwarder_does_not_count_amazon_or_ups_as_retailers():
    """Three generic delivery messages cannot become Walmart or Home Depot orders."""
    messages = {
        b"1": forward("ship-confirm@amazon.com"),
        b"2": forward("ship-confirm@amazon.com"),
        b"3": forward("mcinfo@ups.com"),
        b"4": forward("homedepot@order.homedepot.com"),
        b"5": forward("help@walmart.com"),
        b"6": msg("help@walmart.com", "Delivered: test order", "Delivered"),
        b"7": msg(
            FWD,
            "Delivered: test order",
            "See homedepot@order.homedepot.com in an unrelated quote",
        ),
    }
    cache = SimpleNamespace(forwarded_origin_cache={}, get_cached=lambda *args: None)
    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward",
        side_effect=lambda account, uid: ("OK", [messages[uid]]),
    ) as fetch:
        assert await filter_forwarded_candidates(
            None,
            list(messages),
            addresses(SENSOR_DATA["home_depot_delivered"]["email"]),
            [FWD],
            cache,
        ) == [b"4"]
        assert await filter_forwarded_candidates(
            None,
            list(messages),
            addresses(SENSOR_DATA["walmart_delivered"]["email"]),
            [FWD],
            cache,
        ) == [b"5", b"6"]
        assert await filter_forwarded_candidates(
            None,
            list(messages),
            addresses(SENSOR_DATA["ups_delivered"]["email"]),
            [FWD],
            cache,
        ) == [b"3"]
        assert fetch.await_count == len(messages)  # only once per UID per scan


def test_html_and_plain_forwarding_and_exact_domain():
    """Decode Outlook HTML and reject a domain suffix spoof or an ambiguous alternative."""
    raw = msg(
        FWD,
        "Delivered",
        "",
        html="<div><b>From:</b> Home Depot &lt;homedepot@order.homedepot.com&gt;<br><b>Sent:</b> Thursday<br><b>Subject:</b> Delivered</div>",
    )
    assert original_senders(raw) == (FWD, ("homedepot@order.homedepot.com",))
    assert sender_matches("notice@order.homedepot.com", ["order.homedepot.com"])
    assert not sender_matches(
        "notice@order.homedepot.com.example.test", ["order.homedepot.com"]
    )
    assert not sender_matches("notice@not-order.homedepot.com", ["order.homedepot.com"])
    assert original_senders(
        msg(FWD, "Delivered", "A forwarded message without the sender")
    ) == (FWD, ())


@pytest.mark.asyncio
async def test_search_filters_before_counting(hass):
    """Exercise the actual GenericShipper search path before legacy counts/images."""
    s = GenericShipper(hass, {"forwarded_emails": [FWD]})
    config = SENSOR_DATA["home_depot_delivered"]
    ctx = SearchContext("home_depot_delivered", config, None, {})
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b"1 2 3"]),
        ),
        patch.object(
            s,
            "_verify_matched_subjects",
            new=AsyncMock(return_value=[b"1", b"2", b"3"]),
        ),
        patch(
            "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward",
            side_effect=[
                ("OK", [forward("ship-confirm@amazon.com")]),
                ("OK", [forward("mcinfo@ups.com")]),
                ("OK", [forward("homedepot@order.homedepot.com")]),
            ],
        ),
        patch.object(
            s, "_process_matched_emails", new=AsyncMock(return_value=(1, False))
        ) as process,
    ):
        count, _, _ = await s._search_for_emails(
            None, [FWD] + config["email"], "today", config["subject"], ctx
        )
        assert count == 1
        assert process.await_args.args[1] == [b"3"]
