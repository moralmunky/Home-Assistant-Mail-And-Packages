"""Tests for persistent EmailCache utility."""

import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from aioimaplib.aioimaplib import Command, Response

from custom_components.mail_and_packages.utils.cache import (
    STORAGE_KEY,
    EmailCache,
    async_remove_cache,
    get_cache_store_key,
)


@pytest.mark.asyncio
async def test_email_cache_persistent_store_and_purge(hass):
    """Test EmailCache persistence, load, save, and carrier expiration rules."""
    with patch(
        "custom_components.mail_and_packages.utils.cache.Store"
    ) as mock_store_cls:
        mock_store = AsyncMock()
        mock_store.async_load.return_value = {"entries": {}}
        mock_store_cls.return_value = mock_store

        cache = EmailCache(hass=hass)
        await cache.async_load()

        now = dt.datetime.now(dt.UTC)
        yesterday = now - dt.timedelta(days=1)
        four_days_ago = now - dt.timedelta(days=4)

        # Seed entries including malformed / invalid dates
        cache._persistent_store = {
            "usps_yesterday": {
                "fetched_at": yesterday.isoformat(),
                "shipper": "usps",
                "data": ["OK", ["usps mail"]],
            },
            "amazon_old": {
                "fetched_at": four_days_ago.isoformat(),
                "shipper": "amazon",
                "data": ["OK", ["amazon old"]],
            },
            "amazon_recent": {
                "fetched_at": yesterday.isoformat(),
                "shipper": "amazon",
                "data": ["OK", ["amazon recent"]],
            },
            "invalid_date": {
                "fetched_at": "invalid_iso_string",
                "shipper": "generic",
                "data": ["OK", ["invalid date"]],
            },
            "no_date": {
                "shipper": "generic",
                "data": ["OK", ["no date"]],
            },
        }

        # Purge expired entries
        await cache.async_purge_expired(custom_days=3)

        assert "usps_yesterday" not in cache._persistent_store
        assert "amazon_old" not in cache._persistent_store
        assert "invalid_date" not in cache._persistent_store
        assert "no_date" not in cache._persistent_store
        assert "amazon_recent" in cache._persistent_store


@pytest.mark.asyncio
async def test_email_cache_load_and_save_errors(caplog):
    """Test EmailCache OSError handling on load and save."""
    # Test when self._store is None
    cache_no_store = EmailCache()
    await cache_no_store.async_load()
    await cache_no_store.async_save()

    mock_store = AsyncMock()
    mock_store.async_load.side_effect = OSError("Load error")
    mock_store.async_save.side_effect = OSError("Save error")

    cache = EmailCache()
    cache._store = mock_store

    await cache.async_load()
    assert cache._persistent_store == {}
    assert "Failed to load email cache" in caplog.text

    await cache.async_save()
    assert "Failed to save email cache" in caplog.text


@pytest.mark.asyncio
async def test_email_cache_fetch_variations(hass):
    """Test EmailCache fetch branches, restored byte structures, and fallback behavior."""
    mock_account = AsyncMock()

    cache = EmailCache(account=mock_account, hass=hass)

    # 1. Test restoration from persistent store (tuples, bytes, lists, non-string items)
    cache._persistent_store = {
        "1:(RFC822)": {
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(),
            "shipper": "generic",
            "data": ["OK", [["header", "body"], "plain_str", 123, None]],
        },
        "2:HEADER": {
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(),
            "shipper": "generic",
            "data": ["OK", "non_list_response"],
        },
    }

    res_rfc822 = await cache.fetch("1", "(RFC822)")
    assert res_rfc822[0] == "OK"
    assert res_rfc822[1][0] == (b"header", b"body")
    assert res_rfc822[1][1] == b"plain_str"
    assert res_rfc822[1][2] == 123

    assert cache.get_cached("2", "HEADER") is None

    # 2. Test transient cache hits (RFC822, HEADER, TEXT)
    cache._cache_rfc822["3"] = ("OK", [b"rfc822 cached"])
    assert await cache.fetch("3", "(RFC822)") == ("OK", [b"rfc822 cached"])
    assert await cache.fetch("3", "HEADER") == ("OK", [b"rfc822 cached"])
    assert await cache.fetch("3", "TEXT") == ("OK", [b"rfc822 cached"])

    cache._cache_headers["4"] = ("OK", [b"header cached"])
    assert await cache.fetch("4", "HEADER") == ("OK", [b"header cached"])

    cache._cache_text["5"] = ("OK", [b"text cached"])
    assert await cache.fetch("5", "TEXT") == ("OK", [b"text cached"])

    # 3. Test IMAP fetch execution & persistent storage serialization
    with (
        patch(
            "custom_components.mail_and_packages.utils.cache.email_fetch",
            AsyncMock(return_value=("OK", [(b"header", b"body"), b"raw_bytes", 456])),
        ),
        patch(
            "custom_components.mail_and_packages.utils.cache.email_fetch_headers",
            AsyncMock(return_value=("OK", "string_resp")),
        ),
        patch(
            "custom_components.mail_and_packages.utils.cache.email_fetch_text",
            AsyncMock(return_value=("OK", [b"text_body"])),
        ),
    ):
        res_fetch = await cache.fetch("6", "(RFC822)")
        assert res_fetch[0] == "OK"
        assert "6:(RFC822)" in cache._persistent_store

        res_h_fetch = await cache.fetch("7", "HEADER")
        assert res_h_fetch[0] == "OK"
        assert "7:HEADER" not in cache._persistent_store

        res_t_fetch = await cache.fetch("8", "TEXT")
        assert res_t_fetch[0] == "OK"
        assert "8:TEXT" in cache._persistent_store

        res_other = await cache.fetch("9", "OTHER_PARTS")
        assert res_other[0] == "OK"

    # 3b. Test IMAP fetch with bytearray response data
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch",
        AsyncMock(
            return_value=(
                "OK",
                [
                    (b"header", bytearray(b"bytearray_body")),
                    bytearray(b"raw_bytearray"),
                ],
            )
        ),
    ):
        res_ba_fetch = await cache.fetch("12", "(RFC822)")
        assert res_ba_fetch[0] == "OK"
        assert "12:(RFC822)" in cache._persistent_store
        # Verify store entry contains JSON-serializable strings instead of bytearray
        stored_entry = cache._persistent_store["12:(RFC822)"]["data"]
        assert stored_entry[1][0] == ("header", "bytearray_body")
        assert stored_entry[1][1] == "raw_bytearray"

        # Verify restoration on re-fetch returns bytes
        res_ba_restore = await cache.fetch("12", "(RFC822)")
        assert res_ba_restore[0] == "OK"
        assert res_ba_restore[1][0] == (b"header", b"bytearray_body")
        assert res_ba_restore[1][1] == b"raw_bytearray"

    # 4. Test fetch_batch with active account
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch_batch",
        AsyncMock(return_value=("OK", [b"batch response"])),
    ):
        assert (await cache.fetch_batch(["11"], "(RFC822)")) == (
            "OK",
            [b"batch response"],
        )

    # 5. Test no active IMAP connection fallbacks
    cache.account = None
    assert (await cache.fetch("10", "(RFC822)")) == (
        "NO",
        ["No active IMAP connection"],
    )
    assert (await cache.fetch("10", "HEADER")) == ("NO", ["No active IMAP connection"])
    assert (await cache.fetch("10", "TEXT")) == ("NO", ["No active IMAP connection"])
    assert (await cache.fetch("10", "OTHER_PARTS")) == (
        "NO",
        ["No active IMAP connection"],
    )
    assert (await cache.fetch_batch(["10"], "(RFC822)")) == (
        "NO",
        ["No active IMAP connection"],
    )

    # 6. Test set_account and clear
    cache._cache_rfc822["test"] = ("OK", [])
    cache.set_account(mock_account)
    assert cache.account == mock_account
    assert len(cache._cache_rfc822) == 0

    cache._cache_text["test"] = ("OK", [])
    cache.clear()
    assert len(cache._cache_text) == 0


@pytest.mark.asyncio
async def test_persistent_cache_corrupted_structure(hass):
    """Test _get_persistent_cache returns None for corrupted data format."""
    cache = EmailCache(hass=hass)
    cache._persistent_store = {
        "bad_len": {"data": ["OK"]},
        "not_list": {"data": "invalid"},
        "no_data": {},
    }
    assert cache._get_persistent_cache("bad_len") is None
    assert cache._get_persistent_cache("not_list") is None
    assert cache._get_persistent_cache("no_data") is None


@pytest.mark.asyncio
async def test_email_cache_get_cached_and_store():
    """Test EmailCache get_cached and store public methods."""
    cache = EmailCache()
    assert cache.get_cached("50", "HEADER") is None

    # Store in memory and persistent cache
    cache.store("50", "HEADER", ("OK", [b"Subject: Test\r\n"]), shipper="generic")
    cached = cache.get_cached("50", "HEADER")
    assert cached == ("OK", [b"Subject: Test\r\n"])
    assert "50:HEADER" in cache._persistent_store

    # Test get_cached from persistent cache when memory cache is cleared
    cache._cache_headers.clear()
    cached_persistent = cache.get_cached("50", "HEADER")
    assert cached_persistent == ("OK", [b"Subject: Test\r\n"])


@pytest.mark.asyncio
async def test_email_cache_fetch_batch_coherence():
    """Test EmailCache.fetch_batch partitioning, cache hits, and write-back."""
    mock_account = AsyncMock()
    cache = EmailCache(mock_account)

    # 1. Empty list
    assert await cache.fetch_batch([]) == ("OK", [])

    # 2. Pre-populate cache for UID "100"
    cache.store(
        "100",
        "(BODY[HEADER.FIELDS (SUBJECT)])",
        ("OK", [b"* 1 FETCH (UID 100 ...)\r\n", b"Subject: First\r\n\r\n", b")"]),
        shipper="ups",
    )

    # 3. All cached (UID 100) -> zero IMAP calls
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch_batch"
    ) as mock_fetch:
        res = await cache.fetch_batch(
            ["100"], parts="(BODY[HEADER.FIELDS (SUBJECT)])", shipper="ups"
        )
        assert res[0] == "OK"
        assert b"Subject: First\r\n\r\n" in res[1]
        assert not mock_fetch.called

    # 4. Partial cache hit: UID 100 is cached, UID 101 is missing
    batch_lines = [
        b"* 2 FETCH (UID 101 BODY[HEADER.FIELDS (SUBJECT)] {24}\r\n",
        b"Subject: Second\r\n\r\n",
        b")",
    ]
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch_batch",
        AsyncMock(return_value=("OK", batch_lines)),
    ) as mock_fetch:
        res = await cache.fetch_batch(
            ["100", "101"], parts="(BODY[HEADER.FIELDS (SUBJECT)])", shipper="ups"
        )
        assert res[0] == "OK"
        # Only missing UID "101" was queried over IMAP
        mock_fetch.assert_called_once_with(
            mock_account, ["101"], "(BODY[HEADER.FIELDS (SUBJECT)])"
        )
        # Combined result contains both
        assert b"Subject: First\r\n\r\n" in res[1]
        assert b"Subject: Second\r\n\r\n" in res[1]

        # Verify UID 101 was stored in cache
        cached_101 = cache.get_cached("101", "(BODY[HEADER.FIELDS (SUBJECT)])")
        assert cached_101 is not None
        assert cached_101[0] == "OK"

    # 5. IMAP error propagation
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch_batch",
        AsyncMock(return_value=("BAD", ["IMAP error"])),
    ):
        res = await cache.fetch_batch(["999"], "(RFC822)")
        assert res == ("BAD", ["IMAP error"])

    # 6. Fallback when batch response lines have no UID delimiters
    with patch(
        "custom_components.mail_and_packages.utils.cache.email_fetch_batch",
        AsyncMock(return_value=("OK", [b"Raw undelimited message bytes"])),
    ):
        res = await cache.fetch_batch(["200"], "(RFC822)")
        assert res == ("OK", [b"Raw undelimited message bytes"])


@pytest.mark.asyncio
async def test_email_cache_clear_all():
    """Test EmailCache clear_all clears both transient and persistent stores."""
    cache = EmailCache()
    cache.store("10", "(RFC822)", ("OK", [b"email data"]))
    assert "10:(RFC822)" in cache._persistent_store
    assert "10" in cache._cache_rfc822

    cache.clear_all()
    assert len(cache._persistent_store) == 0
    assert len(cache._cache_rfc822) == 0


@pytest.mark.asyncio
async def test_email_cache_uidvalidity_invalidation(hass, caplog):
    """Test EmailCache invalidates cache when UIDVALIDITY changes."""
    with patch(
        "custom_components.mail_and_packages.utils.cache.Store"
    ) as mock_store_cls:
        mock_store = AsyncMock()
        mock_store.async_load.return_value = {
            "entries": {"101:(RFC822)": {"data": ["OK", ["data"]]}},
            "uidvalidity": {"INBOX": "12345"},
        }
        mock_store_cls.return_value = mock_store

        cache = EmailCache(hass=hass)
        await cache.async_load()

        assert "101:(RFC822)" in cache._persistent_store
        assert cache._uidvalidity == {"INBOX": "12345"}

        # Same UIDVALIDITY: no invalidation
        await cache.async_check_uidvalidity("INBOX", "12345")
        assert "101:(RFC822)" in cache._persistent_store

        # Changed UIDVALIDITY: cache invalidated
        await cache.async_check_uidvalidity("INBOX", "67890")
        assert len(cache._persistent_store) == 0
        assert cache._uidvalidity["INBOX"] == "67890"
        assert (
            "UIDVALIDITY changed for folder INBOX (was 12345, now 67890)" in caplog.text
        )

        # None current_uidvalidity: no action taken
        await cache.async_check_uidvalidity("INBOX", None)
        assert cache._uidvalidity["INBOX"] == "67890"


def test_get_cache_store_key():
    """Test get_cache_store_key returns entry-scoped or default storage key."""
    assert get_cache_store_key() == STORAGE_KEY
    assert get_cache_store_key(None) == STORAGE_KEY
    assert get_cache_store_key("") == STORAGE_KEY
    assert get_cache_store_key("abc123") == f"{STORAGE_KEY}.abc123"


@pytest.mark.asyncio
async def test_email_cache_isolated_between_entries(hass, caplog):
    """Test two EmailCache instances with entry-scoped keys do not collide on UIDVALIDITY."""
    cache_a = EmailCache(hass=hass, store_key=get_cache_store_key("entry_a"))
    cache_b = EmailCache(hass=hass, store_key=get_cache_store_key("entry_b"))

    assert cache_a._store.key == f"{STORAGE_KEY}.entry_a"
    assert cache_b._store.key == f"{STORAGE_KEY}.entry_b"

    cache_a.store("101", "(RFC822)", ("OK", [b"mail a"]))
    cache_b.store("101", "(RFC822)", ("OK", [b"mail b"]))

    await cache_a.async_check_uidvalidity("INBOX", "657910205")
    await cache_b.async_check_uidvalidity("INBOX", "1")
    await cache_a.async_save()
    await cache_b.async_save()

    # Reload from disk into fresh instances and verify alternating scans don't invalidate
    reloaded_a = EmailCache(hass=hass, store_key=get_cache_store_key("entry_a"))
    reloaded_b = EmailCache(hass=hass, store_key=get_cache_store_key("entry_b"))
    await reloaded_a.async_load()
    await reloaded_b.async_load()

    await reloaded_a.async_check_uidvalidity("INBOX", "657910205")
    await reloaded_b.async_check_uidvalidity("INBOX", "1")

    assert "UIDVALIDITY changed" not in caplog.text
    assert reloaded_a.get_cached("101", "(RFC822)") == ("OK", [b"mail a"])
    assert reloaded_b.get_cached("101", "(RFC822)") == ("OK", [b"mail b"])


@pytest.mark.asyncio
async def test_async_remove_cache(hass, caplog):
    """Test async_remove_cache removes the entry store and logs on OSError."""
    with patch(
        "custom_components.mail_and_packages.utils.cache.Store"
    ) as mock_store_cls:
        mock_store = AsyncMock()
        mock_store_cls.return_value = mock_store

        await async_remove_cache(hass, "entry_to_remove")
        mock_store_cls.assert_called_once_with(
            hass, 1, f"{STORAGE_KEY}.entry_to_remove"
        )
        mock_store.async_remove.assert_awaited_once()

        # Verify OSError is caught and logged
        mock_store.async_remove.side_effect = OSError("Remove failed")
        await async_remove_cache(hass, "entry_to_remove")
        assert (
            "Failed to remove email cache for entry entry_to_remove: Remove failed"
            in caplog.text
        )


@pytest.mark.asyncio
async def test_cache_uidnext_tracking_and_invalidation(hass):
    """Test UIDNEXT tracking, is_folder_unchanged, and invalidation on UIDVALIDITY change."""
    cache = EmailCache(hass=hass, store_key="test_uidnext_cache")

    # Missing values return False
    assert cache.is_folder_unchanged("INBOX", None, "10") is False
    assert cache.is_folder_unchanged("INBOX", "100", None) is False
    assert cache.is_folder_unchanged("INBOX", "100", "10") is False

    await cache.async_check_uidvalidity("INBOX", "100")
    cache.update_folder_uidnext("INBOX", None)
    assert cache.is_folder_unchanged("INBOX", "100", "10") is False

    cache.update_folder_uidnext("INBOX", "10")
    assert cache.is_folder_unchanged("INBOX", "100", "10") is True
    assert cache.is_folder_unchanged("INBOX", "100", "11") is False

    # Changing UIDVALIDITY clears stored UIDNEXT for that folder
    await cache.async_check_uidvalidity("INBOX", "200")
    assert cache.is_folder_unchanged("INBOX", "200", "10") is False
    assert "INBOX" not in cache._uidnext


@pytest.mark.asyncio
async def test_fetch_literal_retry_and_cache():
    """Retry a successful FETCH missing the literal, then reuse its real payload."""
    account = AsyncMock()
    account.host = "example.invalid"
    cache = EmailCache(account)
    raw = b"Subject: Test UID 25\r\n\r\nSynthetic message."
    prefix = f"1 FETCH (UID 5 RFC822 {{{len(raw)}}}".encode()
    command = Command("FETCH", "A1")
    command.begin_literal_data(len(raw), raw)
    literal = command.response.lines[0]
    assert isinstance(literal, bytearray)
    empty = [prefix, b")", b"FETCH completed"]
    complete = [prefix, literal, b")", b"FETCH completed"]
    account.uid.side_effect = [Response("OK", empty), Response("OK", complete)]

    # A previous incomplete response must not poison the persistent cache.
    cache._persistent_store["5:(RFC822)"] = {
        "data": ["OK", [part.decode() for part in empty]]
    }
    assert cache.get_cached("5", "(RFC822)") is None

    assert await cache.fetch("5") == ("OK", complete)
    assert account.uid.await_count == 2
    cache.clear()
    assert raw in (await cache.fetch("5"))[1]
    assert account.uid.await_count == 2


@pytest.mark.asyncio
async def test_missing_fetch_is_not_cached_and_retry_is_bounded():
    """An absent literal stays retryable without repeated requests in one fetch."""
    account = AsyncMock()
    account.host = "example.invalid"
    account.uid.return_value = Response("OK", [b"FETCH completed"])
    cache = EmailCache(account)

    assert (await cache.fetch("5"))[0] == "OK"
    assert account.uid.await_count == 2
    assert cache.get_cached("5", "(RFC822)") is None
    cache.store("5", "(RFC822)", ("OK", [b"FETCH completed"]))
    assert cache.get_cached("5", "(RFC822)") is None
    account.uid.return_value = Response("OK", [bytearray(b"Subject: Test\r\n")])
    assert (await cache.fetch("5"))[0] == "OK"
    assert account.uid.await_count == 3


@pytest.mark.asyncio
async def test_fetch_retry_propagates_timeout():
    """Never swallow the coordinator's scan deadline during a retry."""
    account = AsyncMock()
    account.host = "example.invalid"
    account.uid.side_effect = [Response("OK", []), TimeoutError()]
    cache = EmailCache(account)
    with pytest.raises(TimeoutError):
        await cache.fetch("5")
    assert cache.get_cached("5", "(RFC822)") is None


@pytest.mark.asyncio
async def test_batch_missing_literal_is_not_cached():
    """Retain successful batch payloads, fetching only missing IDs next time."""
    account = AsyncMock()
    account.host = "example.invalid"
    cache = EmailCache(account)
    complete = [b"1 FETCH (UID 1 RFC822 {20}", bytearray(b"Subject: One\r\n"), b")"]
    missing = [b"2 FETCH (UID 2 RFC822 {20}", b")", b"FETCH completed"]
    recovered = [
        b"2 FETCH (UID 2 RFC822 {20}",
        bytearray(b"Subject: Two\r\n"),
        b")",
    ]
    account.uid.side_effect = [
        Response("OK", complete + missing),
        Response("OK", recovered),
    ]
    await cache.fetch_batch(["1", "2"])
    assert cache.get_cached("1", "(RFC822)") is not None
    assert cache.get_cached("2", "(RFC822)") is None
    status, lines = await cache.fetch_batch(["1", "2"])
    assert status == "OK"
    assert b"Subject: One\r\n" in lines
    assert b"Subject: Two\r\n" in lines
    assert account.uid.await_count == 2
    account.uid.assert_awaited_with("FETCH", "2", "(RFC822)")
