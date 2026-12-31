"""Local, opt-in parcel registry.

Inspired by Brandon Claps' MIT-licensed package registry (upstream PR #1192).
This implementation uses the current coordinator's exact identifiers, not its
aggregate counts. No network tracking provider, LLM, or retailer session is used.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email
import hashlib
import json
import logging
import re
from email import policy
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from aioimaplib import AioImapException
from bs4 import BeautifulSoup
from homeassistant.helpers.storage import Store

from . import const
from .utils.imap import email_search, selectfolder
from .utils.imap_fetch import _execute_uid_fetch
from .utils.imap_utf7 import decode_folder_ref

_LOGGER = logging.getLogger(__name__)

REGISTRY_KEY = "package_registry"
REGISTRY_UPDATED = "package_registry_updated"
STORAGE_VERSION = 1
# Re-evaluate the bounded lookback after improving the parser; retain records.
PARSER_VERSION = 3
STORAGE_KEY = f"{const.DOMAIN}.package_registry"
MAX_RECORDS = 500
MAX_MESSAGE_BYTES = 262144
MAX_MESSAGES = 40
LOOKBACK_DAYS = 14
SCAN_SECONDS = 10
# A subject-only search in the existing selected folder(s); no mailbox-wide
# all-message fetch. The additional fetch uses PEEK and is never persisted raw.
SHIPPING_SUBJECTS = [
    "has shipped",
    "shipment",
    "shipped",
    "on its way",
    "on the way",
    "expected delivery",
    "out for delivery",
    "has been delivered",
    "package was delivered",
    "item delivered",
    "arriving today",
    "tracking number",
    "delivery exception",
    "package is coming",
    "scheduled for delivery",
    "package update",
    "package has arrived",
]
# Outlook cannot reliably batch complex OR searches. Keep extra IMAP searches
# short; existing carrier parsers handle their more specific subject patterns.
SHIPMENT_SEARCH = [
    "shipped",
    "shipment",
    "out for delivery",
    "on its way",
    "on the way",
    "expected delivery",
    "tracking number",
    "delivered",
]
TRACKING_LABEL = re.compile(
    r"\btracking\s*(?:number|no\.?|id|code|#)\s*[:#]?\s*([A-Z0-9]{8,34})\b",
    re.IGNORECASE,
)
ORDER_ID = re.compile(r"\d{3}-\d{7}-\d{7}")
# Bare number guessing is restricted to formats with recognizable carrier
# prefixes. Numeric-only FedEx/DHL IDs require explicit carrier context.
DISTINCT_IDS = {
    "ups": re.compile(r"1Z[A-Z0-9]{16}"),
    "usps": re.compile(r"(?:9[0-9]{19,21}|[A-Z]{2}[0-9]{9}US)"),
    "amazon": re.compile(r"TBA\d{10,14}"),
}
CARRIER_FORMATS = {
    **DISTINCT_IDS,
    "fedex": re.compile(r"(?:\d{12}|\d{15}|\d{20}|\d{22})"),
    "dhl": re.compile(r"(?:\d{10}|JD\d{16,20}|JJD\d{16,20}|GM\d{14,24}|420\d{26,28})"),
    "ontrac": re.compile(r"[CD]\d{14}"),
}
CARRIER_HOSTS = {
    "ups": ("ups.com",),
    "usps": ("usps.com",),
    "fedex": ("fedex.com",),
    "dhl": ("dhl.com", "dhl.de", "dhlglobalmail.com"),
    "ontrac": ("ontrac.com",),
    "amazon": ("amazon.com", "amazon.co.uk", "amazon.ca", "amazon.de"),
}
TRACK_URLS = {
    "ups": "https://www.ups.com/track?tracknum={}",
    "usps": "https://tools.usps.com/go/TrackConfirmAction?tLabels={}",
    "fedex": "https://www.fedex.com/fedextrack/?trknbr={}",
    "dhl": "https://www.dhl.com/us-en/home/tracking.html?tracking-id={}",
    "ontrac": "https://www.ontrac.com/tracking/?number={}",
}
QUERY_KEYS = {
    "tracknum",
    "trackingnumber",
    "trackingid",
    "tracking-id",
    "trknbr",
    "tlabels",
    "number",
    "tracking_number",
    "tracknumbers",
}
STATUS_RANK = {
    "detected": 0,
    "in_transit": 1,
    "out_for_delivery": 2,
    "ready_for_pickup": 3,
    "delivered": 4,
}


def normalize_number(value: Any) -> str | None:
    """Normalize a clearly delimited tracking token, never arbitrary text."""
    if not isinstance(value, str):
        return None
    token = value.strip().upper()
    return token if re.fullmatch(r"[A-Z0-9]{8,34}", token) else None


def _carrier_for(value: str, hint: str | None = None) -> str | None:
    if hint in CARRIER_FORMATS and CARRIER_FORMATS[hint].fullmatch(value):
        return hint
    return next(
        (name for name, pattern in DISTINCT_IDS.items() if pattern.fullmatch(value)),
        None,
    )


def _carrier_from_host(host: str) -> str | None:
    return next(
        (
            carrier
            for carrier, domains in CARRIER_HOSTS.items()
            if any(host == d or host.endswith("." + d) for d in domains)
        ),
        None,
    )


def _carrier_in_text(text: str) -> str | None:
    names = set(
        re.findall(
            r"\b(UPS|USPS|FedEx|DHL|OnTrac|Amazon Logistics)\b", text, re.IGNORECASE
        )
    )
    normalized = {name.lower().replace("amazon logistics", "amazon") for name in names}
    return next(iter(normalized)) if len(normalized) == 1 else None


def _iso_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _expected_date(subject: str, body: str, sent: dt.date) -> str | None:  # noqa: C901 -- explicit supported estimate formats
    """Only return explicit delivery estimates, never dates from order numbers."""
    if re.search(
        r"\b(?:arriv(?:es|ing)|deliver(?:y|ed|ing))\s+today\b", subject, re.IGNORECASE
    ):
        return sent.isoformat()
    if re.search(
        r"\b(?:arriv(?:es|ing)|deliver(?:y|ed|ing))\s+tomorrow\b",
        subject,
        re.IGNORECASE,
    ):
        return (sent + dt.timedelta(days=1)).isoformat()
    # FedEx Delivery Manager includes estimates such as "Sat 1/02/2027".
    # Only parse a numeric date immediately following a delivery-estimate label.
    text = f"{subject}\n{body}"
    numeric = re.search(
        r"\b(?:estimated|expected|scheduled)\s+delivery(?:\s+date)?\s*[:\-]?\s*(?:[A-Za-z]{3,9}\s+)?(\d{1,2}/\d{1,2}/\d{4})\b",
        text,
        re.IGNORECASE,
    )
    if numeric:
        try:
            parsed = dt.datetime.strptime(numeric.group(1), "%m/%d/%Y").date()
            if sent - dt.timedelta(days=1) <= parsed <= sent + dt.timedelta(days=120):
                return parsed.isoformat()
        except ValueError:
            pass
    match = re.search(
        r"\b(?:estimated|expected|scheduled)\s+delivery(?:\s+date)?\s*[:\-]?\s*(\d{4}-\d{2}-\d{2})\b",
        text,
        re.IGNORECASE,
    )
    if match and (value := _iso_date(match.group(1))):
        parsed = dt.date.fromisoformat(value)
        if sent - dt.timedelta(days=1) <= parsed <= sent + dt.timedelta(days=120):
            return value
    month = re.search(
        r"\b(?:estimated|expected|scheduled)\s+delivery(?:\s+date)?\s*(?:by|on)?\s*[:\-]?\s*(?:[A-Za-z]+,?\s+)?"
        r"([A-Za-z]{3,9})\s+(\d{1,2})(?:,?\s+(\d{4}))?\b",
        text,
        re.IGNORECASE,
    )
    if month:
        month_name, day, year = month.groups()
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                parsed = dt.datetime.strptime(
                    f"{month_name} {day} {year or sent.year}", fmt
                ).date()
                if not year and parsed < sent - dt.timedelta(days=2):
                    parsed = parsed.replace(year=sent.year + 1)
                if (
                    sent - dt.timedelta(days=1)
                    <= parsed
                    <= sent + dt.timedelta(days=120)
                ):
                    return parsed.isoformat()
            except ValueError:
                continue
    return None


def _email_status(subject: str, carrier_sender: bool) -> tuple[str, bool]:
    """Classify only explicit shipment-language subject lines."""
    if re.search(
        r"\b(?:delivery exception|delivery attempted|unable to deliver)\b",
        subject,
        re.IGNORECASE,
    ):
        return "in_transit", True
    if re.search(
        r"\b(?:has been delivered|was delivered|your (?:package|order|shipment) (?:is )?delivered)\b",
        subject,
        re.IGNORECASE,
    ):
        return "delivered", False
    if re.search(r"\bout for delivery\b", subject, re.IGNORECASE):
        return "out_for_delivery", False
    if re.search(
        r"\b(?:label created|pre-shipment|tracking number)\b", subject, re.IGNORECASE
    ):
        return "detected", False
    # A merchant shipping confirmation denotes detection, not proof that the
    # courier has received the package.
    if carrier_sender and re.search(
        r"\b(?:in transit|on (?:its|the) way|shipped|expected delivery|scheduled for delivery)\b",
        subject,
        re.IGNORECASE,
    ):
        return "in_transit", False
    return "detected", False


def parse_shipment_message(raw: bytes, today: dt.date) -> list[dict[str, Any]]:  # noqa: C901 -- validate and project one MIME message
    """Extract only parcel metadata from one bounded, matched shipment email."""
    if not raw or len(raw) > MAX_MESSAGE_BYTES:
        return []
    msg = email.message_from_bytes(raw, policy=policy.default)
    subject = str(msg.get("Subject", ""))
    if not any(word in subject.casefold() for word in SHIPPING_SUBJECTS):
        return []
    try:
        stamp = parsedate_to_datetime(str(msg.get("Date", ""))).date()
    except (TypeError, ValueError, OverflowError):
        # A missing/unreliable message date cannot advance a shipment.
        return []
    if stamp < today - dt.timedelta(
        days=LOOKBACK_DAYS + 1
    ) or stamp > today + dt.timedelta(days=1):
        return []
    sender = parseaddr(str(msg.get("From", "")))[1].rsplit("@", 1)[-1].lower()
    if not re.fullmatch(r"[a-z0-9.-]{3,120}", sender) or "." not in sender:
        return []
    sender_carrier = _carrier_from_host(sender)
    carrier_hint = sender_carrier or _carrier_in_text(subject)
    body_parts: list[str] = []
    links: list[tuple[str, str]] = []
    for part in msg.walk():
        if part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        try:
            content = part.get_content()
        except (LookupError, UnicodeError, ValueError):
            continue
        if not isinstance(content, str):
            continue
        if part.get_content_type() == "text/html":
            soup = BeautifulSoup(content, "html.parser")
            for anchor in soup.find_all("a", href=True):
                try:
                    url = urlsplit(str(anchor["href"]))
                    if url.scheme != "https" or url.username or url.password:
                        continue
                    host_carrier = _carrier_from_host(url.hostname or "")
                    if host_carrier:
                        for key, values in parse_qs(
                            url.query, max_num_fields=30
                        ).items():
                            if key.lower() in QUERY_KEYS:
                                links.extend((host_carrier, value) for value in values)
                        links.append((host_carrier, anchor.get_text(strip=True)))
                except ValueError:
                    continue
            for element in soup(["script", "style", "noscript"]):
                element.decompose()
            body_parts.append(soup.get_text(" ", strip=True))
        else:
            body_parts.append(content)
    body = "\n".join(body_parts)[:MAX_MESSAGE_BYTES]
    found: dict[str, str] = {}
    for hint, candidate in links:
        if (number := normalize_number(candidate)) and (
            carrier := _carrier_for(number, hint)
        ):
            found[number] = carrier
    # Require an explicit tracking label or an unambiguous carrier-shaped
    # token on a carrier's own shipment email. Never fish for bare digits.
    text = f"{subject}\n{body}"
    for match in TRACKING_LABEL.finditer(text):
        number = normalize_number(match.group(1))
        context = text[max(0, match.start() - 48) : match.end() + 24]
        hint = sender_carrier or _carrier_in_text(context) or carrier_hint
        if number and (carrier := _carrier_for(number, hint)):
            found.setdefault(number, carrier)
    if sender_carrier in DISTINCT_IDS:
        for match in DISTINCT_IDS[sender_carrier].finditer(subject.upper()):
            found.setdefault(match.group(0), sender_carrier)
    # Numeric FedEx identifiers are not distinctive in arbitrary text. A
    # first-party shipment subject ending in an explicit 12-digit ID is
    # specific enough, including Delivery Manager "on the way" notices.
    if sender_carrier == "fedex":
        subject_id = re.fullmatch(
            r"Your shipment (?:is on the way|was delivered|is out for delivery today|is scheduled for delivery tomorrow) (\d{12})",
            subject,
            re.IGNORECASE,
        )
        if subject_id:
            found = {subject_id.group(1): "fedex"}
    status, exception = _email_status(subject, bool(sender_carrier))
    if sender_carrier == "usps" and re.search(
        r"\bitem delivered\b", subject, re.IGNORECASE
    ):
        status, exception = "delivered", False
    # An email mentioning several identifiers is not proof that every parcel
    # was delivered/out for delivery; only add the IDs in this situation.
    if len(found) != 1:
        status, exception = "detected", False
    expected = _expected_date(subject, body, stamp) if len(found) == 1 else None
    return [
        {
            "carrier": carrier,
            "identifier": number,
            "kind": "tracking",
            "status": status,
            "exception": exception,
            "evidence_date": stamp.isoformat(),
            "source": "shipment_email",
            "merchant": None if sender_carrier else sender,
            "eta": expected,
        }
        for number, carrier in found.items()
    ]


class PackageRegistry:
    """A private, per-mailbox store. Old observations never undo delivery."""

    def __init__(self, hass, entry_id: str):
        """Create the independent store for a single config entry."""
        self._store = Store(
            hass,
            STORAGE_VERSION,
            f"{STORAGE_KEY}.{entry_id}",
            private=True,
            atomic_writes=True,
        )
        self.records: dict[str, dict] = {}
        self.processed: dict[str, str] = {}
        self.loaded = False
        self._saved_json = None

    async def async_load(self):
        """Load saved parcel metadata once per coordinator lifetime."""
        if self.loaded:
            return
        saved = await self._store.async_load()
        if isinstance(saved, dict):
            records = saved.get("records", {})
            self.records = (
                {
                    k: v
                    for k, v in records.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
                if isinstance(records, dict)
                else {}
            )
            processed = saved.get("processed", {})
            self.processed = (
                {
                    k: v
                    for k, v in processed.items()
                    if isinstance(k, str) and _iso_date(v)
                }
                if isinstance(processed, dict)
                else {}
            )
        self.loaded = True
        self._saved_json = self._serialized()

    def _serialized(self):
        return json.dumps(
            {"records": self.records, "processed": self.processed}, sort_keys=True
        )

    async def async_save(self):
        """Write only changed metadata, without retaining any raw messages."""
        snapshot = self._serialized()
        if snapshot != self._saved_json:
            await self._store.async_save(
                {"records": self.records, "processed": self.processed}
            )
            self._saved_json = snapshot

    def observe(self, observation: dict[str, Any], today: str) -> None:  # noqa: C901 -- explicit status and evidence transition rules
        """Merge one exact-ID observation with the stored parcel."""
        carrier, identifier = observation.get("carrier"), observation.get("identifier")
        kind = observation.get("kind", "tracking")
        status = observation.get("status")
        evidence = _iso_date(observation.get("evidence_date"))
        if not isinstance(carrier, str) or not re.fullmatch(
            r"[a-z0-9_]{2,32}", carrier
        ):
            return
        if kind == "order":
            if (
                carrier != "amazon"
                or not isinstance(identifier, str)
                or not ORDER_ID.fullmatch(identifier)
            ):
                return
        elif kind == "tracking":
            identifier = normalize_number(identifier)
            if identifier is None:
                return
        else:
            return
        if status not in STATUS_RANK or evidence is None:
            return
        key = f"{carrier}:{kind}:{identifier}"
        old = self.records.get(key)
        if old is None:
            if len(self.records) >= MAX_RECORDS:
                return
            old = {
                "id": key,
                "carrier": carrier,
                "identifier": identifier,
                "tracking_number": identifier if kind == "tracking" else None,
                "kind": kind,
                "first_seen": today,
                "status": status,
                "status_date": evidence,
                "last_seen": today,
                "source": observation["source"],
                "exception": bool(observation.get("exception")),
            }
            self.records[key] = old
        else:
            # Do not refresh already delivered records with repeated lookback emails.
            if old.get("status") != "delivered":
                old["last_seen"] = today
            if evidence >= old.get("status_date", "") and STATUS_RANK[
                status
            ] >= STATUS_RANK.get(old.get("status"), 0):
                if status != old["status"]:
                    old.update(
                        status=status,
                        status_date=evidence,
                        source=observation["source"],
                    )
                if status == "delivered":
                    old["exception"] = False
                elif observation.get("exception"):
                    old["exception"] = True
            elif (
                observation.get("exception")
                and old.get("status") != "delivered"
                and evidence >= old.get("status_date", "")
            ):
                old["exception"] = True
        if observation.get("merchant") and not old.get("merchant"):
            old["merchant"] = str(observation["merchant"])[:120]
        if observation.get("description") and not old.get("description"):
            old["description"] = str(observation["description"])[:200]
        if (eta := _iso_date(observation.get("eta"))) and evidence >= old.get(
            "eta_date", ""
        ):
            old.update(eta=eta, eta_date=evidence)
        if kind == "tracking" and carrier in TRACK_URLS:
            old["tracking_url"] = TRACK_URLS[carrier].format(quote(identifier, safe=""))

    def ingest(self, data: dict, tracking: dict, digest: list[str], today: str) -> None:  # noqa: C901 -- separate carrier and Amazon order evidence
        """Consume exact upstream tracking identifiers, never aggregate counts."""
        statuses = {
            "_delivering": "in_transit",
            "_ready": "ready_for_pickup",
            "_exception": "in_transit",
            "_delivered_window": "delivered",
            "_delivered": "delivered",
        }
        for suffix, status in statuses.items():
            for name, identifiers in tracking.items():
                if not name.endswith(suffix) or not isinstance(identifiers, list):
                    continue
                carrier = name.removesuffix(suffix)
                # Other marketplace IDs need a proven carrier mapping; don't
                # pass an order number off as a tracking number.
                if carrier in const.MARKETPLACE_CARRIER_TRACKING or carrier == "amazon":
                    continue
                if carrier not in CARRIER_FORMATS:
                    continue
                for raw in identifiers:
                    number = normalize_number(raw)
                    if number and CARRIER_FORMATS[carrier].fullmatch(number):
                        self.observe(
                            {
                                "carrier": carrier,
                                "identifier": number,
                                "status": status,
                                "exception": suffix == "_exception",
                                "source": "carrier_email",
                                "evidence_date": today,
                            },
                            today,
                        )
        for number in digest:
            if (token := normalize_number(number)) and CARRIER_FORMATS[
                "usps"
            ].fullmatch(token):
                self.observe(
                    {
                        "carrier": "usps",
                        "identifier": token,
                        "status": "in_transit",
                        "source": "informed_delivery",
                        "evidence_date": today,
                        "eta": today,
                    },
                    today,
                )

        # Amazon's existing integration reports order IDs, not necessarily
        # shipment IDs. One order may contain multiple parcels. Preserve an
        # order-level row with its own kind, never invent a tracking number.
        def orders(key):
            value = data.get(key, [])
            return (
                {v for v in value if isinstance(v, str) and ORDER_ID.fullmatch(v)}
                if isinstance(value, list)
                else set()
            )

        active = orders(const.AMAZON_ORDER)
        delivering = orders("amazon_delivering_order")
        delivered = orders(const.AMAZON_DELIVERED_ORDER)
        exceptions = orders(const.AMAZON_EXCEPTION_ORDER) | orders(
            const.AMAZON_ATTEMPTED_ORDER
        )
        details = data.get(const.AMAZON_ORDER_DETAILS) or {}
        for number in active | delivering | delivered | exceptions:
            # A split order can be both arrived and still in transit. A
            # delivered email is not confirmation the entire order arrived.
            if number in delivering:
                status = "out_for_delivery"
            elif number in active or number in exceptions:
                status = "in_transit"
            else:
                status = "delivered"
            info = details.get(number, {}) if isinstance(details, dict) else {}
            if not isinstance(info, dict):
                info = {}
            key = f"amazon:order:{number}"
            if (
                number in active | delivering
                and number in delivered
                and self.records.get(key, {}).get("status") == "delivered"
            ):
                # Explicit split-order evidence can reopen an order-level row.
                self.records[key].update(status=status, status_date=today)
            self.observe(
                {
                    "carrier": "amazon",
                    "identifier": number,
                    "kind": "order",
                    "status": status,
                    "exception": number in exceptions,
                    "source": "amazon_order_email",
                    "evidence_date": today,
                    "merchant": "Amazon",
                    "description": info.get("name"),
                    "eta": info.get("delivery_date"),
                },
                today,
            )

    def prune(self, today: str) -> None:
        """Remove expired observations and processed-message hashes."""
        now = dt.date.fromisoformat(today)
        for key, record in list(self.records.items()):
            stamp = _iso_date(
                record.get("status_date")
                if record.get("status") == "delivered"
                else record.get("last_seen")
            )
            if stamp is None or dt.date.fromisoformat(stamp) < now - dt.timedelta(
                days=30 if record.get("status") == "delivered" else 45
            ):
                del self.records[key]
        cutoff = (now - dt.timedelta(days=LOOKBACK_DAYS + 2)).isoformat()
        self.processed = dict(
            sorted(
                ((k, v) for k, v in self.processed.items() if v >= cutoff),
                key=lambda item: item[1],
                reverse=True,
            )[:4000]
        )

    @property
    def packages(self) -> list[dict]:
        """Return a stable projection without exposing mutable store records."""
        return [
            dict(v)
            for v in sorted(
                self.records.values(),
                key=lambda r: (
                    r.get("status") == "delivered",
                    r.get("eta") or "9999",
                    r.get("id", ""),
                ),
            )
        ]

    async def async_scan(  # noqa: C901 -- check the bounded IMAP/UID path explicitly
        self, account, cache, today: dt.date, budget: float = SCAN_SECONDS
    ) -> bool:
        """Bounded email enrichment. Return True only when no backlog remains."""
        cutoff = (today - dt.timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
        try:
            async with asyncio.timeout(min(SCAN_SECONDS, budget)):
                result, rows = await email_search(
                    account, None, cutoff, subject=SHIPMENT_SEARCH
                )
                if result != "OK" or not isinstance(rows, list):
                    return False
                tokens = list(
                    dict.fromkeys(
                        token
                        for row in rows
                        if isinstance(row, bytes)
                        for token in row.split()
                    )
                )
                tokens.sort(
                    key=lambda x: (
                        int(x.rsplit(b"/", 1)[-1])
                        if x.rsplit(b"/", 1)[-1].isdigit()
                        else 0
                    ),
                    reverse=True,
                )
                processed_now = 0
                folders = getattr(account, "_folders", ["INBOX"])
                if not isinstance(folders, list) or not folders:
                    return False
                complete = True
                for token in tokens:
                    encoded = token.decode("ascii", "ignore")
                    if "/" in encoded:
                        ref, uid = encoded.rsplit("/", 1)
                        folder = decode_folder_ref(ref)
                    else:
                        folder, uid = folders[0], encoded
                    if folder not in folders or not uid.isdigit():
                        continue
                    if not await selectfolder(account, folder):
                        complete = False
                        continue
                    versions = getattr(account, "_folder_uidvalidity", {})
                    uidvalidity = (
                        versions.get(folder) if isinstance(versions, dict) else None
                    )
                    if not uidvalidity:
                        # Without UIDVALIDITY we cannot safely tell whether a
                        # persisted UID refers to the same email.
                        continue
                    await cache.async_check_uidvalidity(folder, uidvalidity)
                    fingerprint = hashlib.sha256(
                        f"{PARSER_VERSION}|{folder}|{uidvalidity}|{uid}".encode()
                    ).hexdigest()
                    if fingerprint in self.processed:
                        continue
                    if processed_now >= MAX_MESSAGES:
                        return False
                    processed_now += 1
                    cached = cache.get_cached(token, "(RFC822)")
                    status, parts = (
                        cached
                        if cached is not None
                        else await _execute_uid_fetch(
                            account, uid, f"(BODY.PEEK[]<0.{MAX_MESSAGE_BYTES}>)"
                        )
                    )
                    if status != "OK" or not isinstance(parts, list):
                        complete = False
                        continue
                    # aioimaplib delivers FETCH literals as bytearray, not bytes.
                    # Cached responses can also contain (prefix, literal) tuples.
                    # A successful FETCH without a MIME literal must be retried.
                    literal_seen = False
                    for part in parts:
                        candidates = (
                            part if isinstance(part, (tuple, list)) else (part,)
                        )
                        for candidate in candidates:
                            if (
                                not isinstance(candidate, (bytes, bytearray))
                                or b"\n" not in candidate
                            ):
                                continue
                            literal_seen = True
                            # Use the same bounded prefix for cached full messages
                            # and new PEEK responses; never retain raw bytes here.
                            raw = bytes(candidate[:MAX_MESSAGE_BYTES])
                            observations = await cache.hass.async_add_executor_job(
                                parse_shipment_message, raw, today
                            )
                            for observation in observations:
                                self.observe(observation, today.isoformat())
                    if literal_seen:
                        self.processed[fingerprint] = today.isoformat()
                    else:
                        complete = False
                return complete
        except (AioImapException, TimeoutError, OSError, ValueError):
            _LOGGER.debug("Package metadata scan incomplete; will resume later")
            return False


async def async_remove_registry(hass, entry_id: str):
    """Delete only the opt-in registry for a removed config entry."""
    store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{entry_id}", private=True)
    await store.async_remove()
