"""Regression tests for shared-forwarder retailer misattribution."""

from email import message_from_bytes, policy
from email.contentmanager import ContentManager, raw_data_manager
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.mail_and_packages.const import ATTR_COUNT, SENSOR_DATA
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
    account = SimpleNamespace()
    cache = SimpleNamespace(get_cached=lambda *args: None)
    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward",
        side_effect=lambda account, uid: ("OK", [messages[uid]]),
    ) as fetch:
        assert await filter_forwarded_candidates(
            account,
            list(messages),
            addresses(SENSOR_DATA["home_depot_delivered"]["email"]),
            [FWD],
            cache,
        ) == [b"4"]
        assert await filter_forwarded_candidates(
            account,
            list(messages),
            addresses(SENSOR_DATA["walmart_delivered"]["email"]),
            [FWD],
            cache,
        ) == [b"5", b"6"]
        assert await filter_forwarded_candidates(
            account,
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


def test_french_forwarded_subject_label():
    """Recognize the French forwarded subject label."""
    raw = msg(
        FWD,
        "Delivered",
        "De: Service <help@walmart.com>\nObjet: Livraison",  # codespell:ignore objet
    )
    assert original_senders(raw) == (FWD, ("help@walmart.com",))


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
            SimpleNamespace(), [FWD] + config["email"], "today", config["subject"], ctx
        )
        assert count == 1
        assert process.await_args.args[1] == [b"3"]


@pytest.mark.asyncio
async def test_missing_payload_is_not_negative_evidence():
    """A successful FETCH status alone does not justify dropping a candidate."""
    account = SimpleNamespace()
    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward",
        side_effect=[
            ("OK", [b"1 (UID 1", b")"]),
            ("OK", [forward("help@walmart.com")]),
        ],
    ):
        with pytest.raises(OSError, match="Missing forwarded message sender payload"):
            await filter_forwarded_candidates(
                account, [b"1"], ["help@walmart.com"], [FWD]
            )
        assert await filter_forwarded_candidates(
            account, [b"1"], ["help@walmart.com"], [FWD]
        ) == [b"1"]


@pytest.mark.asyncio
async def test_header_mode_unchanged(hass):
    """Configured original-sender header bypasses address-list verification."""
    s = GenericShipper(hass, {"forwarded_emails": [FWD]})
    config = SENSOR_DATA["home_depot_delivered"]
    ctx = SearchContext(
        "home_depot_delivered", config, None, {}, forwarding_header="X-Original-From"
    )
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b"1"]),
        ),
        patch.object(s, "_verify_matched_subjects", new=AsyncMock(return_value=[b"1"])),
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.filter_forwarded_candidates"
        ) as verify,
        patch.object(
            s, "_process_matched_emails", new=AsyncMock(return_value=(1, False))
        ) as process,
    ):
        count, _, _ = await s._search_for_emails(
            SimpleNamespace(), config["email"], "today", config["subject"], ctx
        )
        assert count == 1
        verify.assert_not_called()
        assert process.await_args.args[1] == [b"1"]


@pytest.mark.asyncio
async def test_folder_qualified_uid_fetch_uses_peek():
    """Verify real UID command, mailbox selection and bounded bytearray literal."""
    account = SimpleNamespace(
        select=AsyncMock(return_value=SimpleNamespace(result="OK", lines=[])),
        uid=AsyncMock(
            return_value=SimpleNamespace(
                result="OK",
                lines=[
                    b"1 (UID 1 BODY[]<0> {100}",
                    bytearray(forward("help@walmart.com")),
                    b")",
                ],
            )
        ),
    )
    assert await filter_forwarded_candidates(
        account, [b"INBOX/1"], ["help@walmart.com"], [FWD]
    ) == [b"INBOX/1"]
    account.select.assert_awaited_once()
    account.uid.assert_awaited_once_with("FETCH", "1", "(BODY.PEEK[]<0.262144>)")


@pytest.mark.asyncio
async def test_process_counts_only_attributed_delivery(hass):
    """Exercise public shipper processing with decoded subjects and real counting."""
    s = GenericShipper(hass, {"forwarded_emails": [FWD]})
    account = SimpleNamespace(
        host="imap.example.test",
        uid=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    result="OK",
                    lines=[
                        b"1 (UID 1 BODY[HEADER.FIELDS (SUBJECT)] {27}",
                        b"Subject: Delivered: test\r\n\r\n",
                        b")",
                        b"2 (UID 2 BODY[HEADER.FIELDS (SUBJECT)] {27}",
                        b"Subject: Delivered: test\r\n\r\n",
                        b")",
                    ],
                ),
                SimpleNamespace(
                    result="OK", lines=[forward("ship-confirm@amazon.com")]
                ),
                SimpleNamespace(
                    result="OK", lines=[forward("homedepot@order.homedepot.com")]
                ),
            ]
        ),
    )
    with (
        patch(
            "custom_components.mail_and_packages.shippers.generic.search.email_search",
            return_value=("OK", [b"1 2"]),
        ),
        patch.object(s, "_setup_image_extraction", return_value=None),
        patch.object(s, "_check_amazon_mentions", return_value=None),
        patch.object(s, "_process_tracking_numbers", return_value=[]) as tracking,
        patch.object(s, "_collect_carrier_tracking", return_value={}),
        patch.object(s, "_ready_deadlines", return_value={}),
        patch.object(s, "_digest_packages", return_value={}),
        patch.object(s, "_fetch_carrier_photo", return_value=False),
    ):
        result = await s.process(account, "today", "home_depot_delivered")
        assert result[ATTR_COUNT] == 1
        assert tracking.await_args.args[1] == [b"2"]


def test_attached_original_and_conflicting_alternatives():
    """An attached original yields its sender; ambiguous alternatives both survive."""
    original = EmailMessage()
    original["From"] = "help@walmart.com"
    original.set_content("Delivered")
    attached = EmailMessage()
    attached["From"] = FWD
    attached.set_content("Forwarding the original")
    attached.add_attachment(original)
    assert original_senders(attached.as_bytes()) == (FWD, ("help@walmart.com",))
    ambiguous = msg(
        FWD,
        "Delivered",
        "From: Service <help@walmart.com>\nSent: Thursday",
        html="<div>From: Sender &lt;ship-confirm@amazon.com&gt;<br>Sent: Thursday</div>",
    )
    assert original_senders(ambiguous) == (
        FWD,
        ("help@walmart.com", "ship-confirm@amazon.com"),
    )


def test_legacy_forwarder_config_rejects_malformed_addresses():
    """Legacy comma-separated forwarders must not match invalid envelopes."""
    assert addresses(f" {FWD.upper()}, (none), , billing@example.test ") == [
        FWD,
        "billing@example.test",
    ]
    assert addresses(None) == []
    assert not sender_matches("walmart.com", ["walmart.com"])
    assert not sender_matches("", [FWD])


def test_forwarded_sender_survives_undecodable_alternative():
    """An unrelated broken MIME alternative cannot hide a valid original sender."""
    raw = (
        f"From: {FWD}\r\n".encode() + b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=forwarded\r\n\r\n"
        b"--forwarded\r\n"
        b"Content-Type: text/plain; charset=x-unknown\r\n\r\n"
        b"From: Unrelated <ship-confirm@amazon.com>\r\nSent: Thursday\r\n"
        b"--forwarded\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<div>From: Service &lt;help@walmart.com&gt;<br>Sent: Thursday</div>\r\n"
        b"--forwarded--\r\n"
    )
    assert original_senders(raw) == (FWD, ("help@walmart.com",))


def test_hidden_html_is_not_sender_evidence():
    """Script, style and noscript data cannot substitute for a visible forward."""
    hidden_sender = "From: Sender &lt;ship-confirm@amazon.com&gt; Sent: Thursday"
    raw = msg(
        FWD,
        "Delivered",
        "",
        html=(
            f"<script>{hidden_sender}</script>"
            f"<style>{hidden_sender}</style>"
            f"<noscript>{hidden_sender}</noscript>"
            "<div>From: Service &lt;help@walmart.com&gt;<br>Sent: Thursday</div>"
        ),
    )
    assert original_senders(raw) == (FWD, ("help@walmart.com",))
    assert original_senders(
        msg(FWD, "Delivered", "", html=f"<noscript>{hidden_sender}</noscript>")
    ) == (FWD, ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidates", "forwarders"),
    [([], [FWD]), ([b"1"], [])],
)
async def test_provenance_skips_unneeded_mailbox_reads(candidates, forwarders):
    """No candidates or no configured forwarder means no extra IMAP requests."""
    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward"
    ) as peek:
        assert (
            await filter_forwarded_candidates(
                SimpleNamespace(), candidates, ["help@walmart.com"], forwarders
            )
            == candidates
        )
    peek.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_folder_selection_cannot_fetch_wrong_uid():
    """A folder-selection failure must not read the same UID in another folder."""
    account = SimpleNamespace(
        select=AsyncMock(
            side_effect=[
                SimpleNamespace(result="NO", lines=[b"Mailbox unavailable"]),
                SimpleNamespace(result="OK", lines=[]),
            ]
        ),
        uid=AsyncMock(
            return_value=SimpleNamespace(
                result="OK", lines=[bytearray(forward("help@walmart.com"))]
            )
        ),
    )
    with pytest.raises(OSError, match="Unable to verify forwarded message provenance"):
        await filter_forwarded_candidates(
            account, [b"INBOX/5"], ["help@walmart.com"], [FWD]
        )
    account.uid.assert_not_awaited()

    assert await filter_forwarded_candidates(
        account, [b"INBOX/5"], ["help@walmart.com"], [FWD]
    ) == [b"INBOX/5"]
    assert account.select.await_count == 2
    account.uid.assert_awaited_once_with("FETCH", "5", "(BODY.PEEK[]<0.262144>)")


@pytest.mark.asyncio
async def test_unparseable_message_is_retryable():
    """A malformed MIME message must not turn into cached negative attribution."""
    account = SimpleNamespace()
    raw = forward("help@walmart.com")
    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance._peek_forward",
        return_value=("OK", [raw]),
    ) as peek:
        with (
            patch(
                "custom_components.mail_and_packages.shippers.generic.provenance.email.message_from_bytes",
                side_effect=ValueError("Invalid MIME structure"),
            ),
            pytest.raises(OSError, match="Missing forwarded message sender payload"),
        ):
            await filter_forwarded_candidates(
                account, [b"5"], ["help@walmart.com"], [FWD]
            )
        assert await filter_forwarded_candidates(
            account, [b"5"], ["help@walmart.com"], [FWD]
        ) == [b"5"]
        assert peek.await_count == 2


def test_forwarded_sender_survives_non_string_text_alternative():
    """A content manager returning bytes must not override decodable sender evidence."""
    raw = msg(
        FWD,
        "Delivered",
        "From: Unrelated <ship-confirm@amazon.com>\nSent: Thursday",
        html="<div>From: Service &lt;help@walmart.com&gt;<br>Sent: Thursday</div>",
    )
    manager = ContentManager()
    manager.add_get_handler("text/plain", lambda part: part.get_payload(decode=True))
    manager.add_get_handler("text/html", raw_data_manager.get_content)
    parsed = message_from_bytes(
        raw, policy=policy.default.clone(content_manager=manager)
    )
    parts = list(parsed.iter_parts())
    assert isinstance(parts[0].get_content(), bytes)
    assert isinstance(parts[1].get_content(), str)

    with patch(
        "custom_components.mail_and_packages.shippers.generic.provenance.email.message_from_bytes",
        return_value=parsed,
    ):
        assert original_senders(raw) == (FWD, ("help@walmart.com",))
