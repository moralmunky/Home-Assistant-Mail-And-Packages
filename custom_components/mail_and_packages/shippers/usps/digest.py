"""Package parsing for USPS Informed Delivery Daily Digests."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

# Forwarding clients prefix element ids ("m_123today-package-div"), so ids are
# matched on their ending.
_TODAY_ID = re.compile(r"today-package-div$")
_NUMBER_ID = re.compile(r"pra-tracking-number-id$")
_NUMBER = re.compile(r"[A-Z0-9]{10,34}")


def expected_today_numbers(html: str) -> list[str]:
    """Return tracking numbers listed under "Expected Today" in a digest.

    Only that block is read. "Expected 1-2 Days", "Awaiting From Sender" and
    "Outbound" are not same-day deliveries.
    """
    if "today-package-div" not in html:
        return []
    block = BeautifulSoup(html, "html.parser").find(id=_TODAY_ID)
    if block is None:
        return []
    numbers: dict[str, None] = {}
    for tag in block.find_all(id=_NUMBER_ID):
        number = "".join(tag.get_text().split()).upper()
        if _NUMBER.fullmatch(number):
            numbers[number] = None
    return list(numbers)
