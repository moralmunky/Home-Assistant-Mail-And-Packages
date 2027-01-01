"""Attribute address-list forwards to the original service, not the forwarder."""

from __future__ import annotations

import asyncio
import email
import re
from email import policy
from email.utils import parseaddr
from typing import Any

from bs4 import BeautifulSoup

from custom_components.mail_and_packages.utils.imap import selectfolder
from custom_components.mail_and_packages.utils.imap_fetch import _execute_uid_fetch
from custom_components.mail_and_packages.utils.imap_utf7 import decode_folder_ref

# Fetch only the leading MIME message using PEEK. The parser needs the original
# sender block, not images or attachments. Only the derived sender pair is kept
# in transient memory; no new persistent raw-message cache is created.
MAX_FORWARD_BYTES = 262144
EMAIL_ADDRESS = re.compile(
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE
)
FORWARDED_FROM = re.compile(
    r"(?:^|\s)(?:from|von|de|fra):\s*(.{1,500}?)"
    r"(?=\s+(?:sent|date|to|subject|gesendet|datum|an|betreff|envoyé|objet):)",  # codespell:ignore objet
    re.IGNORECASE | re.DOTALL,
)


def addresses(value: Any) -> list[str]:
    """Normalize legacy comma-separated config without broadening sender rules."""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        return []
    return [
        v.strip().lower()
        for v in value
        if isinstance(v, str) and v.strip() not in ("", "(none)")
    ]


def sender_matches(sender: str, allowed: list[str]) -> bool:
    """Accept exact email addresses or boundary-matched sender domains."""
    sender = sender.lower()
    if "@" not in sender:
        return False
    domain = sender.rsplit("@", 1)[1]
    return any(
        sender == rule if "@" in rule else domain == rule or domain.endswith("." + rule)
        for rule in allowed
    )


def original_senders(raw: bytes) -> tuple[str, tuple[str, ...]]:  # noqa: C901 -- MIME alternatives and attached forwards
    """Return the outer sender and first explicit forwarded sender, if present."""
    try:
        msg = email.message_from_bytes(raw[:MAX_FORWARD_BYTES], policy=policy.default)
        outer = parseaddr(str(msg.get("From", "")))[1].lower()
        originals: set[str] = set()
        for part in msg.walk():
            if part.get_content_type() == "message/rfc822":
                nested = part.get_payload()
                if isinstance(nested, list) and nested:
                    address = parseaddr(str(nested[0].get("From", "")))[1].lower()
                    # An attached original message is stronger evidence than quoted text.
                    return outer, (address,) if address else ()
            if (
                part.get_content_disposition() == "attachment"
                or part.get_content_type() not in ("text/plain", "text/html")
            ):
                continue
            try:
                content = part.get_content()
            except (LookupError, TypeError, ValueError):
                continue
            if not isinstance(content, str):
                continue
            if part.get_content_type() == "text/html":
                soup = BeautifulSoup(content, "html.parser")
                for element in soup(["script", "style", "noscript"]):
                    element.decompose()
                content = soup.get_text(" ", strip=True)
            # One forwarded header per MIME alternative; never search arbitrary
            # links, merchant mentions or older quoted conversation history.
            match = FORWARDED_FROM.search(content[:MAX_FORWARD_BYTES])
            if match:
                found = EMAIL_ADDRESS.findall(match.group(1))
                if found:
                    originals.add(found[0].lower())
        return outer, tuple(sorted(originals))
    except (TypeError, ValueError, UnicodeError, AttributeError):
        return "", ()


async def _peek_forward(account, uid):
    """Read a folder-qualified UID without marking it read, including iCloud."""
    uid = uid.decode("ascii") if isinstance(uid, bytes) else uid
    if "/" in uid:
        folder, uid = uid.rsplit("/", 1)
        if not await selectfolder(account, decode_folder_ref(folder)):
            return "NO", []
    return await _execute_uid_fetch(
        account, uid, f"(BODY.PEEK[]<0.{MAX_FORWARD_BYTES}>)"
    )


async def filter_forwarded_candidates(
    account, candidates, allowed, forwarders, cache=None
):
    """Require original-service sender evidence when a shared forwarding address matched."""
    if not candidates or not forwarders:
        return candidates
    # The coordinator establishes a new connection per scan. Scope the
    # derived sender metadata to that connection (and folder-qualified UIDs),
    # not to EmailCache, which persists across scans.
    evidence = getattr(account, "_forwarded_origin_cache", None)
    if not isinstance(evidence, dict):
        evidence = {}
        account._forwarded_origin_cache = evidence  # noqa: SLF001
    verified = []
    for uid in candidates:
        if uid not in evidence:
            cached = cache.get_cached(uid, "(RFC822)") if cache else None
            status, parts = (
                cached
                if isinstance(cached, tuple)
                else await _peek_forward(account, uid)
            )
            if status != "OK" or not isinstance(parts, list):
                # Do not mistake a transient fetch error for proof of no deliveries.
                raise OSError("Unable to verify forwarded message provenance")
            # IMAP clients may return literal bytes directly or as a tuple with
            # the FETCH response prefix. Never parse response metadata as mail.
            payloads = (
                raw
                for part in parts
                for raw in (part if isinstance(part, tuple) else (part,))
                if isinstance(raw, (bytes, bytearray)) and b"\n" in raw
            )
            for raw in payloads:
                result = await asyncio.to_thread(original_senders, bytes(raw))
                if result[0]:
                    evidence[uid] = result
                    break
            else:
                # Do not cache an empty/invalid FETCH response as negative
                # attribution. A later scan can retry rather than reset counts.
                raise OSError("Missing forwarded message sender payload")
        outer, originals = evidence[uid]
        if sender_matches(outer, allowed) or (
            sender_matches(outer, forwarders)
            and bool(originals)
            and all(sender_matches(original, allowed) for original in originals)
        ):
            verified.append(uid)
    return verified
