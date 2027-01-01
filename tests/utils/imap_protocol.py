"""Small scripted IMAP peer for tests using the real aioimaplib client.

The peer binds to an ephemeral port on numeric IPv4 loopback only. Scripts
specify exact commands (excluding client-generated tags) and byte fragments
to send back. It is intentionally not a complete IMAP implementation.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Self

LOCALHOST = "127.0.0.1"
TAG = b"<tag>"


@dataclass(frozen=True)
class Exchange:
    """One expected command and its ordered response fragments."""

    command: bytes
    fragments: tuple[bytes, ...] = ()


def reply(command: bytes, *fragments: bytes, status: bytes = b"OK") -> Exchange:
    """Append a tagged completion to optional untagged response fragments."""
    return Exchange(command, (*fragments, TAG + b" " + status + b" completed\r\n"))


def authenticate(*capabilities: bytes) -> tuple[Exchange, ...]:
    """Use fixed synthetic login data and advertised server capabilities."""
    return (
        reply(
            b"CAPABILITY",
            b"* CAPABILITY " + b" ".join((b"IMAP4rev1", *capabilities)) + b"\r\n",
        ),
        reply(b'LOGIN fixture-user "fixture-password"'),
    )


def select_mailbox(
    mailbox: bytes, uidvalidity: int, uidnext: int, exists: int = 1
) -> Exchange:
    """Script a standard SELECT response with UID metadata."""
    return reply(
        b"SELECT " + mailbox,
        f"* {exists} EXISTS\r\n".encode(),
        f"* OK [UIDVALIDITY {uidvalidity}] valid\r\n".encode(),
        f"* OK [UIDNEXT {uidnext}] next\r\n".encode(),
    )


def fetch_literal(sequence: int, uid: int, literal: bytes) -> tuple[bytes, ...]:
    """Return an RFC822 FETCH response split across write boundaries."""
    prefix = f"* {sequence} FETCH (UID {uid} RFC822 {{{len(literal)}}}\r\n".encode()
    split = len(literal) // 2
    return (prefix, literal[:split], literal[split:], b")\r\n")


LOGOUT = reply(b"LOGOUT", b"* BYE fixture logout\r\n")


class ScriptedImapServer:
    """Serve ordered transcripts, one complete script per client connection."""

    def __init__(self, *connections: tuple[Exchange, ...]) -> None:
        """Initialize scripts and observed commands without opening sockets."""
        self.scripts = deque(deque(script) for script in connections)
        self.seen: list[list[bytes]] = []
        self.errors: list[str] = []
        self._clients: set[asyncio.StreamWriter] = set()
        self._tasks: list[asyncio.Task] = []
        self._remaining: list[deque[Exchange]] = []

    async def __aenter__(self) -> Self:
        """Start an ephemeral local listener."""
        self._server = await asyncio.start_server(self._accept, LOCALHOST, 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Track each client and the task serving it."""
        self._clients.add(writer)
        self._tasks.append(asyncio.create_task(self._serve(reader, writer)))

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Validate commands and write the corresponding raw response bytes."""
        seen: list[bytes] = []
        self.seen.append(seen)
        try:
            if not self.scripts:
                self.errors.append("Unexpected client connection")
                return
            script = self.scripts.popleft()
            self._remaining.append(script)
            writer.write(b"* OK fixture IMAP ready\r\n")
            await writer.drain()
            while raw := await reader.readline():
                tag, separator, command = raw.rstrip(b"\r\n").partition(b" ")
                seen.append(command)
                if not separator or not script or script[0].command != command:
                    expected = script[0].command if script else b"<end of script>"
                    self.errors.append(f"Expected {expected!r}, received {command!r}")
                    writer.write(tag + b" BAD unexpected fixture command\r\n")
                    await writer.drain()
                    return
                step = script.popleft()
                for fragment in step.fragments:
                    writer.write(fragment.replace(TAG, tag))
                    await writer.drain()
                    # Let the real protocol consume fragments instead of
                    # forcing all bytes into one write. TCP may still coalesce.
                    await asyncio.sleep(0)
                if command == b"LOGOUT":
                    return
        finally:
            writer.close()
            await writer.wait_closed()
            self._clients.discard(writer)

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        """Close every local socket and surface unexpected protocol exchanges."""
        self._server.close()
        for writer in tuple(self._clients):
            writer.close()
        async with asyncio.timeout(2):
            await asyncio.gather(*self._tasks)
            # Python 3.13+ waits for active connections as well as the
            # listener. Waiting before closing the writers can deadlock.
            await self._server.wait_closed()
        if exc_type is None:
            assert not self.errors, self.errors
            assert not self.scripts, "Unused client connection scripts"
            assert not any(self._remaining), "Unconsumed IMAP exchanges"
