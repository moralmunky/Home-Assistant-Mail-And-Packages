"""Tracking and marketplace helpers for Mail and Packages data update coordinator."""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass

from custom_components.mail_and_packages import const

_LOGGER = logging.getLogger(__name__)


def update_tracking_for_prefix(
    in_transit_tracking: dict[str, dict[str, str]],
    prefix: str,
    delivering: list[str],
    delivered: list[str],
    today_iso: str,
    ttl_days: int,
) -> None:
    """Add/expire delivering tracking numbers and remove delivered ones."""
    if prefix not in in_transit_tracking:
        in_transit_tracking[prefix] = {}

    in_transit = in_transit_tracking[prefix]

    # Add or update delivering tracking numbers (record last-seen date)
    for tid in delivering:
        if tid:
            in_transit[tid] = today_iso

    # Remove delivered tracking numbers
    for tid in delivered:
        in_transit.pop(tid, None)

    # Expire entries older than TTL
    cutoff = (
        dt.date.fromisoformat(today_iso) - dt.timedelta(days=ttl_days)
    ).isoformat()
    expired = [tid for tid, seen in in_transit.items() if seen < cutoff]
    for tid in expired:
        del in_transit[tid]


def _refresh_tracked_from_exceptions(
    in_transit_tracking: dict[str, dict[str, str]],
    open_exception_tracking: dict[str, dict[str, str]],
    prefix: str,
    exceptions: list[str],
    today_iso: str,
) -> None:
    """Record exception sightings and refresh already-tracked packages.

    An exception sighting for a package that is already in transit
    refreshes its last-seen date, so the package stays in today's
    delivering view past midnight. Sightings are also remembered as
    open exceptions (used to keep a later delivery confirmed), but they
    never create in-transit entries and never affect delivering counts
    on their own.
    """
    if not exceptions:
        return

    open_exceptions = open_exception_tracking.setdefault(prefix, {})
    in_transit = in_transit_tracking.get(prefix, {})
    for tid in exceptions:
        if not tid:
            continue
        open_exceptions[tid] = today_iso
        if tid in in_transit:
            in_transit[tid] = today_iso


def _update_delivered_records(
    delivered_tracking: dict[str, dict[str, str]],
    open_exception_tracking: dict[str, dict[str, str]],
    prefix: str,
    delivering: list[str],
    delivered: list[str],
    today_iso: str,
    cutoff: str,
) -> int:
    """Maintain persistent delivered records; return the confirmed count.

    A delivered tracking number is recorded the first day it is seen
    delivered. The record stays confirmed while it was delivered today
    or an open exception still references it; it is cleared once
    nothing references it, when the number starts a new delivering
    cycle, or when it ages past the tracking TTL.
    """
    records = delivered_tracking.setdefault(prefix, {})

    # A number seen delivering again starts a new cycle; the old
    # delivery confirmation no longer applies to it.
    for tid in delivering:
        records.pop(tid, None)

    open_exceptions = open_exception_tracking.get(prefix, {})
    for tid in delivered:
        if tid:
            records.setdefault(tid, today_iso)
            open_exceptions.pop(tid, None)

    for tid, seen in list(open_exceptions.items()):
        if seen < cutoff:
            del open_exceptions[tid]

    confirmed = 0
    for tid, delivered_date in list(records.items()):
        if delivered_date < cutoff or (
            delivered_date != today_iso and tid not in open_exceptions
        ):
            del records[tid]
        else:
            confirmed += 1
    return confirmed


def _apply_confirmed_delivered(data: dict, prefix: str, confirmed: int) -> None:
    """Raise a prefix's delivered count to cover confirmed delivered records."""
    delivered_count = data.get(f"{prefix}_delivered")
    if confirmed and isinstance(delivered_count, int):
        data[f"{prefix}_delivered"] = max(delivered_count, confirmed)


def apply_amazon_attempted_state(
    data: dict,
    open_attempted: dict[str, str],
    today_iso: str,
    max_tracking_age_days: int,
) -> None:
    """Persist Amazon attempted orders as open until delivered.

    The attempted search only sees today's emails, so without this an
    attempted order vanishes at midnight even though the delivery is
    still outstanding. Attempted sightings add (or refresh) an open
    record keyed by order number; a delivered sighting for the same
    order closes it. Records expire on the tracking TTL like the
    in-transit state.
    """
    if (
        const.AMAZON_ATTEMPTED_ORDER not in data
        and const.AMAZON_DELIVERED_ORDER not in data
    ):
        return

    for order in data.get(const.AMAZON_ATTEMPTED_ORDER) or []:
        if order:
            open_attempted[order] = today_iso
    for order in data.get(const.AMAZON_DELIVERED_ORDER) or []:
        open_attempted.pop(order, None)

    cutoff = (
        dt.date.fromisoformat(today_iso) - dt.timedelta(days=max_tracking_age_days)
    ).isoformat()
    for order, seen in list(open_attempted.items()):
        if seen < cutoff:
            del open_attempted[order]

    data[const.AMAZON_ATTEMPTED_ORDER] = list(open_attempted)
    if isinstance(data.get(const.AMAZON_ATTEMPTED), int):
        data[const.AMAZON_ATTEMPTED] = len(open_attempted)
    if isinstance(data.get(const.AMAZON_ATTEMPTED_COUNT), int):
        data[const.AMAZON_ATTEMPTED_COUNT] = len(open_attempted)


def _state_or_empty[T](state: dict[str, T] | None) -> dict[str, T]:
    """Return the passed persistent state dict, or a throwaway empty one."""
    return state if state is not None else {}


def _apply_ready_state(
    in_transit_tracking,
    data,
    tracking_details,
    prefix,
    delivered_window,
    delivering,
    today_iso,
    max_tracking_age_days,
):
    """Keep pickup-ready parcels out of transit and retain explicit deadlines."""
    # Keep look-back confirmations separate from today's Delivered sensor.
    if delivered_window and f"{prefix}_ready" in const.SENSOR_TYPES:
        data[f"{prefix}_collected_tracking"] = list(delivered_window)
    ready = list(tracking_details.get(f"{prefix}_ready", []))
    if ready or f"{prefix}_ready" in data or f"{prefix}_ready" in in_transit_tracking:
        update_tracking_for_prefix(
            in_transit_tracking,
            f"{prefix}_ready",
            ready,
            delivered_window,
            today_iso,
            max_tracking_age_days,
        )
        waiting = in_transit_tracking.get(f"{prefix}_ready", {})
        data[f"{prefix}_ready"] = len(waiting)
        data[f"{prefix}_ready_tracking"] = list(waiting)
        deadlines = in_transit_tracking.setdefault(f"{prefix}_ready_deadlines", {})
        deadlines.update(data.pop(f"{prefix}_ready_deadlines", {}))
        for tid in list(deadlines):
            if tid not in waiting:
                del deadlines[tid]
        data[f"{prefix}_ready_deadlines"] = dict(deadlines)
        delivering = [tid for tid in delivering if tid not in waiting]
        delivered_window = list(set(delivered_window) | set(waiting))

    return delivered_window, delivering


def apply_tracking_state(
    in_transit_tracking: dict[str, dict[str, str]],
    data: dict,
    tracking_details: dict[str, list[str]],
    today_iso: str,
    max_tracking_age_days: int,
    delivered_tracking: dict[str, dict[str, str]] | None = None,
    open_exception_tracking: dict[str, dict[str, str]] | None = None,
    amazon_open_attempted: dict[str, str] | None = None,
) -> None:
    """Update in-transit tracking state and override sensor counts."""
    delivered_tracking = _state_or_empty(delivered_tracking)
    open_exception_tracking = _state_or_empty(open_exception_tracking)
    amazon_open_attempted = _state_or_empty(amazon_open_attempted)

    prefixes: set[str] = set(in_transit_tracking.keys())
    prefixes.update(delivered_tracking.keys(), open_exception_tracking.keys())
    prefixes = {
        prefix
        for prefix in prefixes
        if not prefix.endswith(("_ready", "_ready_deadlines"))
    }
    for sensor_key in tracking_details:
        if sensor_key.endswith("_delivered_window"):
            prefix = sensor_key.removesuffix("_delivered_window")
        else:
            prefix = "_".join(sensor_key.split("_")[:-1])
        if prefix:
            prefixes.add(prefix)

    cutoff = (
        dt.date.fromisoformat(today_iso) - dt.timedelta(days=max_tracking_age_days)
    ).isoformat()

    for prefix in prefixes:
        if prefix in in_transit_tracking and not (
            f"{prefix}_delivering" in tracking_details
            or f"{prefix}_exception" in tracking_details
            or f"{prefix}_delivered" in tracking_details
        ):
            _LOGGER.debug(
                "Prefix '%s' has no tracking_details entries — "
                "may be a removed carrier; tracking will persist until TTL expiry",
                prefix,
            )

        delivering = list(tracking_details.get(f"{prefix}_delivering", []))
        delivered = list(tracking_details.get(f"{prefix}_delivered", []))
        delivered_window = list(
            tracking_details.get(f"{prefix}_delivered_window", delivered)
        )
        exceptions = list(tracking_details.get(f"{prefix}_exception", []))
        delivered_window, delivering = _apply_ready_state(
            in_transit_tracking,
            data,
            tracking_details,
            prefix,
            delivered_window,
            delivering,
            today_iso,
            max_tracking_age_days,
        )

        _refresh_tracked_from_exceptions(
            in_transit_tracking,
            open_exception_tracking,
            prefix,
            exceptions,
            today_iso,
        )

        update_tracking_for_prefix(
            in_transit_tracking,
            prefix,
            delivering,
            delivered_window,
            today_iso,
            max_tracking_age_days,
        )

        confirmed_delivered = _update_delivered_records(
            delivered_tracking,
            open_exception_tracking,
            prefix,
            delivering,
            delivered,
            today_iso,
            cutoff,
        )
        _apply_confirmed_delivered(data, prefix, confirmed_delivered)

        in_transit = in_transit_tracking.get(prefix, {})
        has_delivering_details = f"{prefix}_delivering" in tracking_details
        if in_transit or has_delivering_details:
            if not in_transit and data.get(f"{prefix}_delivering"):
                _LOGGER.debug(
                    "Prefix '%s': no tracked packages remain in transit — "
                    "overriding delivering count %s -> 0",
                    prefix,
                    data.get(f"{prefix}_delivering"),
                )
            data[f"{prefix}_tracking"] = list(in_transit.keys())
            data[f"{prefix}_delivering"] = sum(
                1 for seen in in_transit.values() if seen == today_iso
            )
        ready_count = data.get(f"{prefix}_ready", 0)
        if in_transit or (
            f"{prefix}_ready_tracking" in data and f"{prefix}_packages" in data
        ):
            delivered_count = data.get(f"{prefix}_delivered", 0)
            data[f"{prefix}_packages"] = (
                len(in_transit)
                + ready_count
                + (delivered_count if isinstance(delivered_count, int) else 0)
            )

    apply_amazon_attempted_state(
        data, amazon_open_attempted, today_iso, max_tracking_age_days
    )


@dataclass(frozen=True, slots=True)
class MailDeliveredLatchState:
    """State for latched USPS mail delivered sensor."""

    date: str | None = None
    latched: bool = False


def latch_mail_delivered(
    latch_state: MailDeliveredLatchState | dict[str, object],
    data: dict,
    today_iso: str,
) -> MailDeliveredLatchState:
    """Latch usps_mail_delivered on for the rest of the day once seen."""
    if "usps_mail_delivered" not in data:
        if isinstance(latch_state, MailDeliveredLatchState):
            return latch_state
        return MailDeliveredLatchState(
            date=str(latch_state.get("date")) if latch_state.get("date") else None,
            latched=bool(latch_state.get("latched")),
        )

    if isinstance(latch_state, dict):
        date = latch_state.get("date")
        latched = bool(latch_state.get("latched"))
    else:
        date = latch_state.date
        latched = latch_state.latched

    if date != today_iso:
        date = today_iso
        latched = False

    latched = latched or bool(data["usps_mail_delivered"])
    data["usps_mail_delivered"] = int(latched)

    # For backward compatibility with dict mutations if a dict was passed
    if isinstance(latch_state, dict):
        latch_state["date"] = date
        latch_state["latched"] = latched

    return MailDeliveredLatchState(date=today_iso, latched=latched)


def unreported_digest_packages(
    data: dict,
    tracking_details: dict[str, list],
) -> list[str]:
    """Take digest "Expected Today" numbers no other email accounts for.

    The digest never says a package arrived, so it only fills a gap: a number
    that a carrier or marketplace email already reports as delivering, ready or
    delivered is left to that email. An exception does not count as a report,
    because it never sets a delivering count.

    Must run before dedupe_marketplace_duplicates, which consumes the
    marketplace carrier-number mappings this step reads.
    """
    numbers = data.pop(const.ATTR_USPS_DIGEST_PACKAGES, None) or []
    reported = {
        str(num).upper()
        for sensor, ids in tracking_details.items()
        if not sensor.endswith("_exception")
        for num in ids or []
    }
    for prefix in const.MARKETPLACE_CARRIER_TRACKING:
        mapping = data.get(f"{prefix}_carrier_tracking") or {}
        reported.update(str(num).upper() for num in mapping.values())
    return [num for num in numbers if num not in reported]


def add_digest_packages(data: dict, numbers: list[str]) -> None:
    """Add digest-only packages to today's USPS counts.

    Runs after apply_tracking_state and stays out of its saved state: the
    numbers are read again from today's digest on every scan, so they clear at
    midnight instead of waiting for a delivered email that may never come.
    """
    if not numbers or not isinstance(data.get("usps_delivering"), int):
        return
    tracked = data.get("usps_tracking") or []
    new = [num for num in numbers if num not in tracked]
    data["usps_delivering"] += len(numbers)
    data["usps_tracking"] = [*tracked, *new]
    if isinstance(data.get("usps_packages"), int):
        data["usps_packages"] += len(new)


def dedupe_marketplace_duplicates(
    data: dict,
    tracking_details: dict[str, list],
) -> None:
    """Drop marketplace packages already counted by a carrier shipper."""
    marketplace_prefixes = tuple(const.MARKETPLACE_CARRIER_TRACKING)
    if not marketplace_prefixes:
        return

    carrier_numbers = {
        str(num).upper()
        for sensor, ids in tracking_details.items()
        if not sensor.startswith(marketplace_prefixes)
        for num in ids or []
    }

    for prefix in marketplace_prefixes:
        mapping = data.pop(f"{prefix}_carrier_tracking", None) or {}
        for marketplace_id, carrier_num in mapping.items():
            if str(carrier_num).upper() in carrier_numbers:
                remove_marketplace_package(
                    data, tracking_details, prefix, marketplace_id, carrier_num
                )


def release_claimed_marketplace_packages(
    data: dict,
    tracking_details: dict[str, list],
    in_transit_tracking: dict[str, dict[str, str]],
    delivered_tracking: dict[str, dict[str, str]],
    marketplace_carriers: dict[str, dict[str, str]],
) -> None:
    """Drop stored marketplace packages that a carrier now counts.

    dedupe_marketplace_duplicates only edits the current scan's lists. A
    package an earlier scan stored for the marketplace would otherwise stay
    counted there until it expires, next to the carrier's own count.

    A marketplace email is only searched on the day it arrives, so
    ``marketplace_carriers`` remembers each stored package's carrier number
    for a carrier that reports it on a later day. An exception notice is not a
    claim: it never adds to a carrier's packages, so releasing on one would
    leave the package uncounted.

    Runs after attribution, which adds DHL and 4PX numbers to the carrier
    lists, and before dedupe_marketplace_duplicates, which pops the mappings.
    """
    marketplace_prefixes = tuple(const.MARKETPLACE_CARRIER_TRACKING)
    if not marketplace_prefixes:
        return

    claimed = {
        str(num).upper()
        for sensor, ids in tracking_details.items()
        if not sensor.startswith(marketplace_prefixes)
        and not sensor.endswith("_exception")
        for num in ids or []
    }

    for prefix in marketplace_prefixes:
        in_transit = in_transit_tracking.get(prefix, {})
        delivered = delivered_tracking.get(prefix, {})
        carriers = {
            marketplace_id: number
            for marketplace_id, number in marketplace_carriers.get(prefix, {}).items()
            if marketplace_id in in_transit or marketplace_id in delivered
        }
        carriers.update(data.get(f"{prefix}_carrier_tracking") or {})

        for marketplace_id, number in list(carriers.items()):
            if str(number).upper() not in claimed:
                continue
            del carriers[marketplace_id]
            was_in_transit = in_transit.pop(marketplace_id, None)
            was_delivered = delivered.pop(marketplace_id, None)
            if was_in_transit or was_delivered:
                _LOGGER.debug(
                    "Released stored %s package %s (carrier tracking %s now "
                    "counted by a carrier shipper)",
                    prefix,
                    marketplace_id,
                    number,
                )
        marketplace_carriers[prefix] = carriers


def attribute_dhl_marketplace_packages(
    data: dict,
    tracking_details: dict[str, list],
) -> None:
    """Move marketplace-reported DHL eCommerce packages to the DHL sensors.

    Runs before dedupe_marketplace_duplicates, which consumes (pops) the
    carrier-tracking mappings this step reads: when a marketplace email's
    embedded carrier number is a full DHL eCommerce number and no carrier
    shipper already holds that number, the package was really shipped by
    DHL, so it counts under DHL instead of the marketplace. Numbers a
    carrier already holds are left for the dedup pass to drop from the
    marketplace side. Counts move in
    ``data``; the tracking number joins the DHL tracking-details list for
    its state, so the coordinator's tracking-state step picks it up as
    DHL in-transit/delivered. Marketplace ids are kept on the marketplace
    tracking lists (they are how the marketplace email is referenced);
    the DHL side is keyed by the carrier number itself.
    """
    marketplace_prefixes = tuple(const.MARKETPLACE_CARRIER_TRACKING)

    ecommerce_re = re.compile(const.DHL_ECOMMERCE_TRACKING_PATTERN)
    carrier_numbers = {
        str(num).upper()
        for sensor, ids in tracking_details.items()
        if not sensor.startswith(marketplace_prefixes)
        for num in ids or []
    }

    for prefix in marketplace_prefixes:
        mapping = data.get(f"{prefix}_carrier_tracking") or {}
        if not isinstance(mapping, dict):
            continue
        for marketplace_id, carrier_num in list(mapping.items()):
            carrier_num = str(carrier_num)
            if not ecommerce_re.fullmatch(carrier_num):
                continue
            if carrier_num.upper() in carrier_numbers:
                # A carrier shipper already holds this number; the dedup
                # pass owns that case.
                continue
            if _attribute_dhl_number(
                data,
                tracking_details,
                prefix,
                marketplace_id,
                carrier_num,
                carrier_numbers,
            ):
                _adjust_packages_rollup(data, prefix, -1)
                _adjust_packages_rollup(data, "dhl", 1)


def _attribute_dhl_number(
    data: dict,
    tracking_details: dict[str, list],
    prefix: str,
    marketplace_id: str,
    carrier_num: str,
    carrier_numbers: set[str],
) -> bool:
    """Move one marketplace package to the DHL sensors for its state.

    Returns True when the marketplace id sat on a delivering or
    delivered list and the package moved; the caller then adjusts the
    packages rollups. The carrier number joins the DHL tracking list
    for that state and the carrier-held set, so a second marketplace
    reporting the same number defers to the DHL record.
    """
    moved = False
    for suffix in ("_delivering", "_delivered"):
        sensor = f"{prefix}{suffix}"
        ids = tracking_details.get(sensor)
        if not ids or marketplace_id not in ids:
            continue
        moved = True
        if isinstance(data.get(sensor), int):
            data[sensor] = max(0, data[sensor] - 1)
        dhl_sensor = f"dhl{suffix}"
        if isinstance(data.get(dhl_sensor), int):
            data[dhl_sensor] += 1
        tracking_details.setdefault(dhl_sensor, []).append(carrier_num)
        carrier_numbers.add(carrier_num.upper())
        _LOGGER.debug(
            "Attributed %s package %s to DHL (DHL eCommerce tracking %s)",
            prefix,
            marketplace_id,
            carrier_num,
        )
    return moved


def attribute_fourpx_pledgebox_packages(
    data: dict,
    tracking_details: dict[str, list],
) -> None:
    """Move PledgeBox-reported 4PX packages to the 4PX sensors.

    Runs before dedupe_marketplace_duplicates, which consumes (pops) the
    carrier-tracking mapping this step reads: when a PledgeBox email's
    tracking number is a full 4PX number and no carrier shipper already
    holds that number, the package was really shipped by 4PX, so it
    counts under 4PX instead of the pledge platform. Numbers a carrier
    already holds are left for the dedup pass to drop from the
    PledgeBox side. Counts move in ``data``; the tracking number joins
    the 4PX tracking-details list, so the coordinator's tracking-state
    step picks it up as 4PX in-transit. The PledgeBox id is kept on the
    PledgeBox tracking list (it is how the PledgeBox email is
    referenced); the dedup pass removes it there because the 4PX side
    now holds the same number, so the package is counted exactly once.
    Only the delivering state exists: no delivered sample is on file
    for PledgeBox or for 4PX.
    """
    mapping = data.get("pledgebox_carrier_tracking") or {}
    if not isinstance(mapping, dict):
        return

    marketplace_prefixes = tuple(const.MARKETPLACE_CARRIER_TRACKING)
    fourpx_re = re.compile(const.FOURPX_TRACKING_PATTERN)
    carrier_numbers = {
        str(num).upper()
        for sensor, ids in tracking_details.items()
        if not sensor.startswith(marketplace_prefixes)
        for num in ids or []
    }

    for marketplace_id, carrier_num in list(mapping.items()):
        carrier_num = str(carrier_num)
        if not fourpx_re.fullmatch(carrier_num):
            continue
        if carrier_num.upper() in carrier_numbers:
            # A carrier shipper already holds this number; the dedup
            # pass owns that case.
            continue
        if _attribute_fourpx_number(
            data,
            tracking_details,
            marketplace_id,
            carrier_num,
            carrier_numbers,
        ):
            _adjust_packages_rollup(data, "pledgebox", -1)
            _adjust_packages_rollup(data, "fourpx", 1)


def _attribute_fourpx_number(
    data: dict,
    tracking_details: dict[str, list],
    marketplace_id: str,
    carrier_num: str,
    carrier_numbers: set[str],
) -> bool:
    """Move one PledgeBox package to the 4PX sensors.

    Returns True when the PledgeBox id sat on the delivering list and
    the package moved; the caller then adjusts the packages rollups.
    The carrier number joins the 4PX delivering list and the
    carrier-held set, so a second source reporting the same number
    defers to the 4PX record.
    """
    ids = tracking_details.get("pledgebox_delivering")
    if not ids or marketplace_id not in ids:
        return False
    if isinstance(data.get("pledgebox_delivering"), int):
        data["pledgebox_delivering"] = max(0, data["pledgebox_delivering"] - 1)
    if isinstance(data.get("fourpx_delivering"), int):
        data["fourpx_delivering"] += 1
    tracking_details.setdefault("fourpx_delivering", []).append(carrier_num)
    carrier_numbers.add(carrier_num.upper())
    _LOGGER.debug(
        "Attributed pledgebox package %s to 4PX (4PX tracking %s)",
        marketplace_id,
        carrier_num,
    )
    return True


def _adjust_packages_rollup(data: dict, prefix: str, delta: int) -> None:
    """Adjust a computed ``<prefix>_packages`` rollup by delta.

    Only applies when the rollup is a computed sensor (empty SENSOR_DATA
    entry), mirroring remove_marketplace_package.
    """
    packages_sensor = f"{prefix}_packages"
    # Computed <prefix>_packages rollups are the SENSOR_DATA entries whose
    # config is an empty dict, so this truthiness check identifies them
    # (mirroring remove_marketplace_package).
    if not const.SENSOR_DATA.get(packages_sensor) and isinstance(
        data.get(packages_sensor), int
    ):
        data[packages_sensor] = max(0, data[packages_sensor] + delta)


def remove_marketplace_package(
    data: dict,
    tracking_details: dict[str, list],
    prefix: str,
    marketplace_id: str,
    carrier_num: str,
) -> None:
    """Remove one de-duplicated package from a marketplace's sensors."""
    removed = False
    for suffix in ("_delivering", "_delivered"):
        sensor = f"{prefix}{suffix}"
        ids = tracking_details.get(sensor)
        if ids and marketplace_id in ids:
            ids.remove(marketplace_id)
            if isinstance(data.get(sensor), int):
                data[sensor] = max(0, data[sensor] - 1)
            removed = True
            _LOGGER.debug(
                "De-duplicated %s package %s (carrier tracking %s already "
                "counted by a carrier shipper)",
                prefix,
                marketplace_id,
                carrier_num,
            )
    packages_sensor = f"{prefix}_packages"
    if (
        removed
        and not const.SENSOR_DATA.get(packages_sensor)
        and isinstance(data.get(packages_sensor), int)
    ):
        data[packages_sensor] = max(0, data[packages_sensor] - 1)
