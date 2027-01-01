"""Email caching utility for Mail and Packages."""

import datetime as dt
import logging
from typing import Any

from aioimaplib import IMAP4_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .imap import (
    email_fetch,
    email_fetch_batch,
    email_fetch_headers,
    email_fetch_text,
    parse_batch_fetch_lines,
)
from .imap_fetch import has_fetch_payload
from .imap_utf7 import decode_folder_ref

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY = "mail_and_packages.email_cache"


def get_cache_store_key(entry_id: str | None = None) -> str:
    """Return the persistent storage key for an email cache instance."""
    if entry_id:
        return f"{STORAGE_KEY}.{entry_id}"
    return STORAGE_KEY


async def async_remove_cache(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the persistent email cache store for a config entry."""
    store: Store[dict[str, Any]] = Store(
        hass, STORAGE_VERSION, get_cache_store_key(entry_id)
    )
    try:
        await store.async_remove()
    except OSError as err:
        _LOGGER.warning("Failed to remove email cache for entry %s: %s", entry_id, err)


class EmailCache:
    """Cache for IMAP email fetches to avoid duplicate downloads across scans."""

    def __init__(
        self,
        account: IMAP4_SSL | None = None,
        hass: HomeAssistant | None = None,
        store_key: str = STORAGE_KEY,
    ) -> None:
        """Initialize the cache."""
        self.account = account
        self.hass = hass
        self._store: Store | None = (
            Store(hass, STORAGE_VERSION, store_key) if hass else None
        )
        self._cache_rfc822: dict[str, tuple] = {}
        self._cache_text: dict[str, tuple] = {}
        self._cache_headers: dict[str, tuple] = {}
        # Persistent metadata mapping: eid_str -> {"fetched_at": iso_str, "shipper": name, "data": tuple}
        self._persistent_store: dict[str, dict[str, Any]] = {}
        self._uidvalidity: dict[str, str] = {}
        self._uidnext: dict[str, str] = {}
        self._full_message_observer = None

    def set_account(self, account: IMAP4_SSL) -> None:
        """Set active IMAP account for the current scan cycle."""
        self.account = account
        # Clear transient per-scan caches while preserving persistent records
        self._cache_rfc822.clear()
        self._cache_text.clear()
        self._cache_headers.clear()
        self._full_message_observer = None

    async def async_load(self) -> None:
        """Load persistent cache from storage."""
        if not self._store:
            return
        try:
            data = await self._store.async_load()
            if isinstance(data, dict):
                self._persistent_store = data.get("entries", {})
                self._uidvalidity = data.get("uidvalidity", {})
                self._uidnext = data.get("uidnext", {})
        except OSError as err:
            _LOGGER.warning("Failed to load email cache: %s", err)
            self._persistent_store = {}
            self._uidvalidity = {}
            self._uidnext = {}

    async def async_save(self) -> None:
        """Save persistent cache to storage."""
        if not self._store:
            return
        try:
            await self._store.async_save(
                {
                    "entries": self._persistent_store,
                    "uidvalidity": self._uidvalidity,
                    "uidnext": self._uidnext,
                }
            )
        except OSError as err:
            _LOGGER.warning("Failed to save email cache: %s", err)

    async def async_check_uidvalidity(
        self, folder: str, current_uidvalidity: str | None
    ) -> None:
        """Check if UIDVALIDITY changed for a folder and invalidate cache if so."""
        if not current_uidvalidity:
            return

        stored_uidvalidity = self._uidvalidity.get(folder)
        if stored_uidvalidity and stored_uidvalidity != current_uidvalidity:
            _LOGGER.warning(
                "UIDVALIDITY changed for folder %s (was %s, now %s). Invalidating email cache.",
                folder,
                stored_uidvalidity,
                current_uidvalidity,
            )
            self.clear_all()
            self._uidnext.pop(folder, None)

        self._uidvalidity[folder] = current_uidvalidity

    def is_folder_unchanged(
        self, folder: str, uidvalidity: str | None, uidnext: str | None
    ) -> bool:
        """Return True if folder UIDVALIDITY and UIDNEXT match the last stored values."""
        if not uidvalidity or not uidnext:
            return False
        return (
            self._uidvalidity.get(folder) == uidvalidity
            and self._uidnext.get(folder) == uidnext
        )

    def update_folder_uidnext(self, folder: str, uidnext: str | None) -> None:
        """Store the latest UIDNEXT value observed for a folder."""
        if uidnext:
            self._uidnext[folder] = uidnext

    async def async_purge_expired(self, custom_days: int = 3) -> None:
        """Purge expired cache entries based on carrier expiration rules."""
        now = dt.datetime.now(dt.UTC)
        midnight_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        custom_days_cutoff = now - dt.timedelta(days=custom_days)

        expired_keys = []
        for key, entry in self._persistent_store.items():
            fetched_at_str = entry.get("fetched_at")
            if not fetched_at_str:
                expired_keys.append(key)
                continue
            try:
                fetched_at = dt.datetime.fromisoformat(fetched_at_str)
            except ValueError:
                expired_keys.append(key)
                continue

            shipper = entry.get("shipper", "unknown")
            if shipper == "amazon":
                if fetched_at < custom_days_cutoff:
                    expired_keys.append(key)
            elif fetched_at < midnight_today:
                expired_keys.append(key)

        for key in expired_keys:
            self._persistent_store.pop(key, None)

        if expired_keys and self._store:
            await self.async_save()

    def _get_persistent_cache(self, cache_key: str) -> tuple | None:
        """Retrieve and decode data from persistent cache if present."""
        if cache_key not in self._persistent_store:
            return None
        entry = self._persistent_store[cache_key]
        cached_data = entry.get("data")
        if not (
            cached_data and isinstance(cached_data, list) and len(cached_data) == 2
        ):
            return None

        status, response_list = cached_data
        if not isinstance(response_list, list):
            return (status, response_list)

        restored_list = []
        for item in response_list:
            if isinstance(item, (list, tuple)):
                restored_list.append(
                    tuple(
                        x.encode("latin-1") if isinstance(x, str) else x for x in item
                    )
                )
            elif isinstance(item, str):
                restored_list.append(item.encode("latin-1"))
            else:
                restored_list.append(item)
        return (status, restored_list)

    async def _fetch_from_imap(self, eid_str: str, parts: str) -> tuple:
        """Fetch email parts from IMAP server."""
        if "HEADER" in parts:
            return await email_fetch_headers(self.account, eid_str)
        if "TEXT" in parts or parts == "(BODY[1])":
            return await email_fetch_text(self.account, eid_str, parts)
        return await email_fetch(self.account, eid_str, parts)

    def set_full_message_observer(self, observer) -> None:
        """Observe full messages already requested by the normal scan, until set_account."""
        self._full_message_observer = observer

    def _observe_full_message(self, eid: str, parts: str, result: tuple | None) -> None:
        """Notify an optional local consumer; this never reads the mailbox itself."""
        if (
            self._full_message_observer is None
            or parts not in ("(RFC822)", "BODY[]")
            or not result
            or result[0] != "OK"
        ):
            return
        try:
            if "/" in eid:
                folder_ref, uid = eid.rsplit("/", 1)
                folder = decode_folder_ref(folder_ref)
            else:
                uid = eid
                folders = getattr(self.account, "_folders", [])
                folder = (
                    folders[0]
                    if isinstance(folders, list) and len(folders) == 1
                    else None
                )
            epoch = self._uidvalidity.get(folder) if folder else None
            scope = f"{folder}|{epoch}|{uid}" if epoch and uid.isdigit() else None
            self._full_message_observer(scope, result)
        except (TypeError, KeyError, AttributeError, ValueError) as err:
            _LOGGER.debug(
                "Optional full-message observer skipped: %s", type(err).__name__
            )

    def _get_memory_cache(self, eid_str: str, parts: str) -> tuple | None:
        """Check in-memory tier caches."""
        if parts in ("(RFC822)", "BODY[]"):
            return self._cache_rfc822.get(eid_str)
        if "HEADER" in parts:
            return self._cache_headers.get(eid_str) or self._cache_rfc822.get(eid_str)
        if "TEXT" in parts or parts == "(BODY[1])":
            return self._cache_text.get(eid_str) or self._cache_rfc822.get(eid_str)
        return None

    def _store_memory_cache(self, eid_str: str, parts: str, res: tuple) -> None:
        """Store successful result in memory tier caches."""
        if parts in ("(RFC822)", "BODY[]"):
            self._cache_rfc822[eid_str] = res
        elif "HEADER" in parts:
            self._cache_headers[eid_str] = res
        elif "TEXT" in parts or parts == "(BODY[1])":
            self._cache_text[eid_str] = res

    async def fetch(
        self,
        email_id: str | bytes,
        parts: str = "(RFC822)",
        shipper: str = "generic",
    ) -> tuple:
        """Fetch email content or return from cache."""
        eid_str = email_id.decode() if isinstance(email_id, bytes) else str(email_id)
        cached = self.get_cached(eid_str, parts)
        if cached is not None:
            return cached

        if self.account is None:
            return ("NO", ["No active IMAP connection"])

        res = await self._fetch_from_imap(eid_str, parts)
        if res[0] == "OK" and not has_fetch_payload(res[1]):
            # Retry once within the coordinator's existing scan deadline. Do
            # not cache a server's successful status without the message.
            res = await self._fetch_from_imap(eid_str, parts)
        if res[0] == "OK" and has_fetch_payload(res[1]):
            self.store(eid_str, parts, res, shipper=shipper)
        return res

    def get_cached(self, email_id: str | bytes, parts: str) -> tuple | None:
        """Get cached email data if present in memory or persistent store."""
        eid_str = email_id.decode() if isinstance(email_id, bytes) else str(email_id)
        cache_key = f"{eid_str}:{parts}"
        persistent = self._get_persistent_cache(cache_key)
        if persistent is not None and has_fetch_payload(persistent[1]):
            self._observe_full_message(eid_str, parts, persistent)
            return persistent
        memory = self._get_memory_cache(eid_str, parts)
        result = memory if memory is not None and has_fetch_payload(memory[1]) else None
        self._observe_full_message(eid_str, parts, result)
        return result

    def store(
        self,
        email_id: str | bytes,
        parts: str,
        data: tuple,
        shipper: str = "generic",
    ) -> None:
        """Store email data into memory and persistent cache."""
        if data[0] != "OK" or not has_fetch_payload(data[1]):
            return
        eid_str = email_id.decode() if isinstance(email_id, bytes) else str(email_id)
        cache_key = f"{eid_str}:{parts}"
        self._store_memory_cache(eid_str, parts, data)
        self._store_persistent(cache_key, data, shipper)
        self._observe_full_message(eid_str, parts, data)

    def _store_persistent(self, eid_str: str, data: tuple, shipper: str) -> None:
        """Store fetched email data in persistent structure."""
        # Convert bytes objects inside tuple response for JSON serialization safety using latin-1 encoding to preserve exact 1-to-1 byte representations
        status, response_list = data
        serializable_list = []
        if isinstance(response_list, list):
            for item in response_list:
                if isinstance(item, tuple):
                    serialized_tuple = tuple(
                        x.decode("latin-1") if isinstance(x, (bytes, bytearray)) else x
                        for x in item
                    )
                    serializable_list.append(serialized_tuple)
                elif isinstance(item, (bytes, bytearray)):
                    serializable_list.append(item.decode("latin-1"))
                else:
                    serializable_list.append(item)
        else:
            serializable_list = response_list

        self._persistent_store[eid_str] = {
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(),
            "shipper": shipper,
            "data": [status, serializable_list],
        }

    def _assemble_batch_lines(
        self,
        email_ids: list[str | bytes],
        cached_by_id: dict[str, list[Any]],
        extra_lines: list[Any] | None = None,
    ) -> list[Any]:
        """Assemble cached and fetched lines in the order of requested email_ids."""
        combined_lines = []
        for eid in email_ids:
            eid_str = eid.decode() if isinstance(eid, bytes) else str(eid)
            raw_uid = eid_str.rsplit("/", 1)[-1]
            if raw_uid in cached_by_id:
                combined_lines.extend(cached_by_id[raw_uid])
        if extra_lines:
            combined_lines.extend(extra_lines)
        return combined_lines

    async def fetch_batch(
        self,
        email_ids: list[str | bytes],
        parts: str = "(RFC822)",
        shipper: str = "generic",
    ) -> tuple[str, list[Any]]:
        """Fetch multiple emails in a batch with cache awareness."""
        if not email_ids:
            return ("OK", [])

        missing_ids: list[str | bytes] = []
        cached_by_id: dict[str, list[Any]] = {}

        for eid in email_ids:
            cached = self.get_cached(eid, parts)
            if cached and cached[0] == "OK" and isinstance(cached[1], list):
                eid_str = eid.decode() if isinstance(eid, bytes) else str(eid)
                raw_uid = eid_str.rsplit("/", 1)[-1]
                cached_by_id[raw_uid] = cached[1]
            else:
                missing_ids.append(eid)

        if not missing_ids:
            return ("OK", self._assemble_batch_lines(email_ids, cached_by_id))

        if self.account is None:
            return ("NO", ["No active IMAP connection"])

        res = await email_fetch_batch(self.account, missing_ids, parts)
        if res[0] != "OK":
            return res

        fetched_lines = res[1] if isinstance(res[1], list) else []
        parsed_map = parse_batch_fetch_lines(fetched_lines)

        for eid in missing_ids:
            eid_str = eid.decode() if isinstance(eid, bytes) else str(eid)
            raw_uid = eid_str.rsplit("/", 1)[-1]
            if raw_uid in parsed_map:
                entry_data = parsed_map[raw_uid]
                self.store(eid_str, parts, ("OK", entry_data), shipper=shipper)
                cached_by_id[raw_uid] = entry_data

        # If parsed_map is completely empty (e.g. server omitted UID delimiters in lines),
        # preserve all raw fetched_lines as extra_lines so callers still receive the payload.
        # Note: RFC-compliant IMAP servers return all requested UIDs delimited with 'UID <n>'.
        extra_lines = fetched_lines if not parsed_map else None
        return (
            "OK",
            self._assemble_batch_lines(email_ids, cached_by_id, extra_lines),
        )

    def clear(self) -> None:
        """Clear the transient per-scan cache."""
        self._cache_rfc822.clear()
        self._cache_text.clear()
        self._cache_headers.clear()

    def clear_all(self) -> None:
        """Clear all cached emails from both transient and persistent tiers."""
        self.clear()
        self._persistent_store.clear()
