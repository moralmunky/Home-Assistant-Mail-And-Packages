"""Run Mail and Packages IMAP operations against a real loopback wire peer."""

import asyncio
import socket

import pytest
import pytest_socket

from custom_components.mail_and_packages.utils.cache import EmailCache
from custom_components.mail_and_packages.utils.imap import (
    email_fetch,
    email_fetch_batch,
    email_search,
    get_subject_batch_size,
    login,
    logout,
    parse_batch_fetch_lines,
    selectfolder,
)
from custom_components.mail_and_packages.utils.imap_search import (
    _execute_gmail_raw_search,
)
from tests.utils.imap_protocol import (
    LOCALHOST,
    LOGOUT,
    TAG,
    Exchange,
    ScriptedImapServer,
    authenticate,
    fetch_literal,
    reply,
    select_mailbox,
)

pytestmark = pytest.mark.asyncio

FROM = b'FROM "carrier@example.invalid"'
DATE = b"SINCE 31-Dec-2026"
MSG_A = b"From: carrier@example.invalid\r\nSubject: Delivered\r\n\r\nFirst synthetic mail\r\n"
MSG_B = b"From: carrier@example.invalid\r\nSubject: Delivered\r\n\r\nSecond synthetic mail\r\n"
SEARCH = b"UID SEARCH " + FROM + b' SUBJECT "Delivered" ' + DATE


@pytest.fixture(autouse=True)
def loopback_only(socket_enabled, monkeypatch):
    """Permit local sockets only for this test and restore its prior guard."""
    with monkeypatch.context() as scoped_patch:
        # Save the current connect implementation for fixture teardown:
        # pytest-socket replaces the method directly when narrowing hosts.
        scoped_patch.setattr(socket.socket, "connect", socket.socket.connect)
        pytest_socket.socket_allow_hosts([LOCALHOST], allow_unix_socket=True)
        yield


async def connect(hass, peer, *, timeout=2):
    """Use the production login path with the fixture's synthetic credentials."""
    return await login(
        hass,
        LOCALHOST,
        peer.port,
        "fixture-user",
        "fixture-password",
        "NONE",
        timeout=timeout,
    )


async def test_real_fetch_literals(hass):
    """The library decodes literal octets, not fabricated response tuples."""
    # Include non-ASCII MIME header text and body bytes to verify exact
    # octet preservation through the client parser, including bare CR/LF.
    message = MSG_A + b"raw bytes: \xff\x00\r\n"
    async with ScriptedImapServer(
        (
            *authenticate(),
            select_mailbox(b"INBOX", 100, 8, exists=2),
            reply(SEARCH, b"* SEARCH 4 7\r\n"),
            reply(
                b"UID FETCH 4,7 (RFC822)",
                *fetch_literal(1, 4, message),
                *fetch_literal(2, 7, MSG_B),
            ),
            LOGOUT,
        )
    ) as peer:
        account = await connect(hass, peer)
        try:
            assert await selectfolder(account, "INBOX")
            assert await email_search(
                account, ["carrier@example.invalid"], "31-Dec-2026", "Delivered"
            ) == ("OK", [b"4 7"])
            status, lines = await email_fetch_batch(account, [b"4", b"7"])
            assert status == "OK"
            literals = [line for line in lines if isinstance(line, bytearray)]
            assert literals == [message, MSG_B]
            parsed = parse_batch_fetch_lines(lines)
            assert message in parsed["4"]
            assert MSG_B in parsed["7"]
        finally:
            await logout(account)


@pytest.mark.parametrize("advertised", [False, True])
async def test_advertised_gmail_batching(hass, advertised):
    """Capability negotiation controls subject batching without host heuristics."""
    capabilities = (b"X-GM-EXT-1",) if advertised else ()
    if advertised:
        queries = (
            reply(
                b"UID SEARCH "
                + FROM
                + b' OR SUBJECT "Delivered" SUBJECT "Out for delivery" '
                + DATE,
                b"* SEARCH 4 7\r\n",
            ),
        )
    else:
        queries = (
            reply(SEARCH, b"* SEARCH 4\r\n"),
            reply(
                b"UID SEARCH " + FROM + b' SUBJECT "Out for delivery" ' + DATE,
                b"* SEARCH 7\r\n",
            ),
        )
    async with ScriptedImapServer(
        (
            *authenticate(*capabilities),
            select_mailbox(b"INBOX", 100, 8),
            *queries,
            LOGOUT,
        )
    ) as peer:
        account = await connect(hass, peer)
        try:
            assert account.has_capability("X-GM-EXT-1") is advertised
            assert get_subject_batch_size(account) == (10 if advertised else 1)
            assert await selectfolder(account, "INBOX")
            assert await email_search(
                account,
                ["carrier@example.invalid"],
                "31-Dec-2026",
                ["Delivered", "Out for delivery"],
            ) == ("OK", [b"4 7"])
        finally:
            await logout(account)


async def test_real_gmail_raw_rejection_and_standard_search(hass):
    """A tagged BAD is parsed as a rejected extension rather than success."""
    raw_search = (
        b'UID SEARCH X-GM-RAW "in:anywhere after:2026/12/31 '
        b'from:(carrier@example.invalid)"'
    )
    async with ScriptedImapServer(
        (
            *authenticate(b"X-GM-EXT-1"),
            select_mailbox(b"INBOX", 100, 8),
            reply(raw_search, status=b"BAD"),
            reply(SEARCH, b"* SEARCH 4\r\n"),
            LOGOUT,
        )
    ) as peer:
        account = await connect(hass, peer)
        try:
            assert await selectfolder(account, "INBOX")
            assert (
                await _execute_gmail_raw_search(
                    account, ["carrier@example.invalid"], "31-Dec-2026"
                )
                is None
            )
            assert await email_search(
                account, ["carrier@example.invalid"], "31-Dec-2026", "Delivered"
            ) == ("OK", [b"4"])
        finally:
            await logout(account)


@pytest.mark.parametrize("multisearch", [False, True])
async def test_folder_qualified_search_and_fetch(hass, multisearch):
    """The same UID in two folders must fetch the correct message."""
    # A mailbox containing a space, slash and Unicode needs both modified
    # UTF-7 on the wire and percent encoding in a returned composite UID.
    mailbox = b'"Archive/&AOk- mail"'
    folder_ids = [b"INBOX/4", b"Archive%2F%C3%A9%20mail/4"]
    if multisearch:
        search = (
            reply(
                b"ESEARCH IN (INBOX "
                + mailbox
                + b") "
                + FROM
                + b' SUBJECT "Delivered" '
                + DATE,
                b'* ESEARCH (TAG "'
                + TAG
                + b'" MAILBOX "INBOX" UIDVALIDITY 100) UID ALL 4\r\n',
                b'* ESEARCH (TAG "'
                + TAG
                + b'" MAILBOX '
                + mailbox
                + b" UIDVALIDITY 200) UID ALL 4\r\n",
            ),
        )
        capabilities = (b"MULTISEARCH",)
    else:
        search = (
            select_mailbox(b"INBOX", 100, 5),
            reply(SEARCH, b"* SEARCH 4\r\n"),
            select_mailbox(mailbox, 200, 10),
            reply(SEARCH, b"* SEARCH 4\r\n"),
        )
        capabilities = ()
    async with ScriptedImapServer(
        (
            *authenticate(*capabilities),
            *search,
            select_mailbox(b"INBOX", 100, 5),
            reply(b"UID FETCH 4 (RFC822)", *fetch_literal(1, 4, MSG_A)),
            select_mailbox(mailbox, 200, 10),
            reply(b"UID FETCH 4 (RFC822)", *fetch_literal(1, 4, MSG_B)),
            LOGOUT,
        )
    ) as peer:
        account = await connect(hass, peer)
        account._folders = ["INBOX", "Archive/é mail"]
        try:
            status, lines = await email_search(
                account, ["carrier@example.invalid"], "31-Dec-2026", "Delivered"
            )
            assert status == "OK"
            assert lines[0].split() == folder_ids
            for identifier, message in zip(folder_ids, [MSG_A, MSG_B], strict=True):
                status, lines = await email_fetch(account, identifier)
                assert status == "OK"
                assert [line for line in lines if isinstance(line, bytearray)] == [
                    message
                ]
            assert account._folder_uidvalidity == {
                "INBOX": "100",
                "Archive/é mail": "200",
            }
            assert account._folder_uidnext == {"INBOX": "5", "Archive/é mail": "10"}
        finally:
            await logout(account)


async def test_search_timeout_reconnect_and_uidvalidity(hass):
    """A timeout propagates, and UIDVALIDITY reset invalidates a stale cache."""
    async with ScriptedImapServer(
        (
            *authenticate(),
            select_mailbox(b"INBOX", 100, 5),
            reply(b"UID FETCH 4 (RFC822)", *fetch_literal(1, 4, MSG_A)),
            Exchange(SEARCH),  # no response, forcing the client deadline
        ),
        (
            *authenticate(),
            select_mailbox(b"INBOX", 200, 5),
            reply(b"UID FETCH 4 (RFC822)", *fetch_literal(1, 4, MSG_B)),
            LOGOUT,
        ),
    ) as peer:
        first = await connect(hass, peer)
        cache = EmailCache(first)
        try:
            assert await selectfolder(first, "INBOX")
            await cache.async_check_uidvalidity("INBOX", first._uidvalidity)
            cache.update_folder_uidnext("INBOX", first._uidnext)
            assert cache.is_folder_unchanged("INBOX", "100", "5")
            status, lines = await cache.fetch("INBOX/4")
            assert status == "OK"
            assert MSG_A in lines
            first.timeout = 0.25
            with pytest.raises(TimeoutError):
                await email_search(
                    first, ["carrier@example.invalid"], "31-Dec-2026", "Delivered"
                )
        finally:
            # A timed-out SEARCH remains pending in aioimaplib. Discard this
            # fixture connection rather than queue a LOGOUT behind it.
            first.protocol.transport.close()

        second = await connect(hass, peer)
        cache.set_account(second)
        try:
            assert await selectfolder(second, "INBOX")
            assert not cache.is_folder_unchanged(
                "INBOX", second._uidvalidity, second._uidnext
            )
            await cache.async_check_uidvalidity("INBOX", second._uidvalidity)
            status, lines = await cache.fetch("INBOX/4")
            assert status == "OK"
            assert MSG_B in lines
            assert MSG_A not in lines
        finally:
            await logout(second)


async def test_protocol_peer_closes_open_client_at_context_exit():
    """Completed scripts need not send LOGOUT for the peer to close cleanly."""
    writer = None
    try:
        async with asyncio.timeout(3):
            async with ScriptedImapServer((reply(b"NOOP"),)) as peer:
                reader, writer = await asyncio.open_connection(LOCALHOST, peer.port)
                assert await reader.readline() == b"* OK fixture IMAP ready\r\n"
                writer.write(b"A1 NOOP\r\n")
                await writer.drain()
                assert await reader.readline() == b"A1 OK completed\r\n"
                assert not reader.at_eof()
                assert len(peer._clients) == 1
                assert len(peer._tasks) == 1 and not peer._tasks[0].done()

            # Let the peer perform the shutdown, not the client. The
            # transcript was consumed, so its ordinary exit checks still run.
            assert await reader.read() == b""
            assert not peer._server.is_serving()
            assert not peer._clients
            assert all(task.done() for task in peer._tasks)
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
