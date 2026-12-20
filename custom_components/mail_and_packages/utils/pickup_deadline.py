"""Extract explicit pickup deadlines without guessing carrier retention periods."""

import datetime as dt
import email
import re
from email.utils import parsedate_to_datetime

import anyio
from bs4 import BeautifulSoup
from homeassistant.util import dt as dt_util

from .imap import email_fetch


def parse_deadline(text: str, sent: dt.datetime) -> str | None:
    """Read a Polish explicit day/month/time; roll December notices into January."""
    text = " ".join(text.split())
    for number, name in enumerate(
        (
            "sty",
            "lut",
            "mar",
            "kwi",
            "maj",
            "cze",
            "lip",
            "sie",  # codespell:ignore sie
            "wrz",
            "paź",
            "lis",
            "gru",
        ),
        1,
    ):
        text = re.sub(
            rf"(\d{{1,2}})\s+{name}\b", rf"\1.{number:02d}", text, flags=re.IGNORECASE
        )
    match = re.search(
        r"(?:czas na.{0,30}odbiór|odbierz do|będzie w punkcie do).{0,55}?"
        r"(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?\s*(?:godz\.?\s*)?(\d{1,2}):(\d{2})",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    day, month, year, hour, minute = match.groups()
    try:
        deadline = sent.replace(
            year=int(year or sent.year),
            month=int(month),
            day=int(day),
            hour=int(hour),
            minute=int(minute),
            second=0,
            microsecond=0,
        )
        if not year and deadline < sent - dt.timedelta(days=180):
            deadline = deadline.replace(year=deadline.year + 1)
        return deadline.isoformat()
    except ValueError:
        return None


def _message_deadlines(raw, pattern):
    """Extract exact dates from a single matched MIME message."""
    result = {}
    message = email.message_from_bytes(raw)
    try:
        sent = parsedate_to_datetime(message.get("Date", ""))
        if sent.tzinfo is None:
            return result
        sent = dt_util.as_local(sent)
    except (TypeError, ValueError):
        return result
    for part in message.walk():
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = BeautifulSoup(
            payload.decode(part.get_content_charset() or "utf-8", errors="replace"),
            "html.parser",
        ).get_text(" ")
        waybills = re.findall(pattern, text)
        if waybills and (deadline := parse_deadline(text, sent)):
            result[waybills[0]] = deadline
    return result


async def extract_deadlines(
    account, found_data, pattern: str, cache=None
) -> dict[str, str]:
    """Read only matched pickup messages and return waybill-to-deadline mappings."""
    result = {}
    for batch in found_data:
        for uid in batch.split():
            response = (
                await cache.fetch(uid, "(RFC822)")
                if cache
                else await email_fetch(account, uid, "(RFC822)")
            )
            if (
                not response
                or len(response) < 2
                or response[0] != "OK"
                or not response[1]
            ):
                continue
            for raw in response[1]:
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                result.update(
                    await anyio.to_thread.run_sync(_message_deadlines, raw, pattern)
                )
    return result
