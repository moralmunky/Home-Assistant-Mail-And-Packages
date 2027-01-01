"""Deterministic in-memory IMAP client for command-count regression tests.

This is intentionally not an IMAP server or a protocol conformance suite.
The small SEARCH grammar supports the synthetic delivery scenarios only; an
unexpected command fails the test rather than quietly returning fake totals.
"""

from __future__ import annotations

import datetime as dt
import shlex
from collections import Counter
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime

from aioimaplib import Response

HEADER_PARTS = "(BODY[HEADER.FIELDS (SUBJECT)])"
DATE_PARTS = "(BODY[HEADER.FIELDS (DATE)])"


@dataclass(frozen=True)
class Message:
    """One synthetic mailbox message with an IMAP UID and internal date."""

    uid: int
    sender: str
    subject: str
    date: dt.date
    body: str = "Synthetic delivery notification."

    def literal(self, parts: str) -> bytes:
        """Return the requested message section as real MIME bytes."""
        if parts == HEADER_PARTS:
            return f"Subject: {self.subject}\r\n\r\n".encode()
        if parts == DATE_PARTS:
            date = format_datetime(
                dt.datetime.combine(self.date, dt.time(12)).astimezone()
            )
            return f"Date: {date}\r\n\r\n".encode()
        assert parts == "(RFC822)", f"Unsupported FETCH section: {parts}"
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = "test@example.invalid"
        msg["Subject"] = self.subject
        msg["Date"] = format_datetime(
            dt.datetime.combine(self.date, dt.time(12)).astimezone()
        )
        msg.set_content(self.body)
        return msg.as_bytes(policy=SMTP)

    def matches(self, query: str) -> bool:
        """Evaluate the FROM, SUBJECT, SINCE and prefix OR subset of SEARCH."""
        tokens = shlex.split(query)
        assert tokens, "Empty SEARCH query"
        terms = iter(tokens)

        def match_term(term: str) -> bool:
            if term == "OR":
                left = match_term(next(terms))
                right = match_term(next(terms))
                return left or right
            value = next(terms)
            if term == "FROM":
                return value.casefold() in self.sender.casefold()
            if term == "SUBJECT":
                return value.casefold() in self.subject.casefold()
            if term == "SINCE":
                return self.date >= dt.datetime.strptime(value, "%d-%b-%Y").date()
            raise AssertionError(f"Unsupported SEARCH criterion: {term}")

        # Evaluate every term, even after a nonmatch, to validate syntax.
        matches = [match_term(term) for term in terms]
        return all(matches)


@dataclass(frozen=True)
class Command:
    """A command dispatched at the IMAP client boundary, not an estimated cost."""

    name: str
    folder: str | None = None
    argument: str = ""
    parts: str = ""


@dataclass
class ScanTrace:
    """Recorded commands for one connection/scan."""

    commands: list[Command] = field(default_factory=list)

    @property
    def counts(self) -> Counter[str]:
        """Return the command histogram."""
        return Counter(command.name for command in self.commands)

    @property
    def requested_literals(self) -> Counter[tuple[str | None, str, str]]:
        """Count literal requests by folder, UID and FETCH section.

        A batched UID FETCH still costs one command, but each literal is
        counted separately here to detect repeated downloads.
        """
        return Counter(
            (command.folder, uid, command.parts)
            for command in self.commands
            if command.name == "UID FETCH"
            for uid in command.argument.split(",")
        )


@dataclass
class Mailbox:
    """Retain mailbox contents across fresh per-scan client connections."""

    folders: dict[str, list[Message]]
    capabilities: frozenset[str] = frozenset()
    scans: list[ScanTrace] = field(default_factory=list)

    def connect(self) -> CountingImapClient:
        """Supply a new client and trace, as a new IMAP login would."""
        trace = ScanTrace()
        self.scans.append(trace)
        return CountingImapClient(self, trace)


class CountingImapClient:
    """Stand-in for authenticated aioimaplib clients.

    SELECT, UID SEARCH, UID FETCH and LOGOUT are the actual entry points
    dispatched by the production coordinator, planner and cache.
    """

    host = "imap.example.invalid"

    def __init__(self, mailbox: Mailbox, trace: ScanTrace) -> None:
        """Initialize connection-local state."""
        self.mailbox = mailbox
        self.trace = trace
        self.selected: str | None = None

    def has_capability(self, capability: str) -> bool:
        """Expose synthetic advertised capabilities to the real planner."""
        return capability in self.mailbox.capabilities

    async def select(self, folder: str) -> Response:
        """Select the requested folder and expose changing mailbox metadata."""
        folder = folder.strip('"')
        assert folder in self.mailbox.folders
        self.selected = folder
        self.trace.commands.append(Command("SELECT", folder))
        messages = self.mailbox.folders[folder]
        uid_next = max((message.uid for message in messages), default=0) + 1
        return Response(
            "OK",
            [
                f"{len(messages)} EXISTS".encode(),
                b"OK [UIDVALIDITY 42] Valid UIDs",
                f"OK [UIDNEXT {uid_next}] Predicted next UID".encode(),
            ],
        )

    async def uid_search(self, query: str, *, charset: str | None = None) -> Response:
        """Record each UID SEARCH and return only genuinely matching UIDs."""
        assert self.selected is not None
        assert charset is None
        self.trace.commands.append(Command("UID SEARCH", self.selected, query))
        matching = [
            str(message.uid)
            for message in self.mailbox.folders[self.selected]
            if message.matches(query)
        ]
        return Response("OK", [" ".join(["SEARCH", *matching]).encode()])

    async def uid(self, command: str, uid_set: str, parts: str) -> Response:
        """Record one UID FETCH and supply each requested MIME literal."""
        assert command == "FETCH"
        assert self.selected is not None
        self.trace.commands.append(Command("UID FETCH", self.selected, uid_set, parts))
        messages = {
            str(message.uid): (index, message)
            for index, message in enumerate(
                self.mailbox.folders[self.selected], start=1
            )
        }
        lines = []
        for uid in uid_set.split(","):
            sequence, message = messages[uid]
            literal = message.literal(parts)
            # aioimaplib separates response metadata from the literal payload.
            lines.extend(
                [
                    f"{sequence} FETCH (UID {uid} {parts[1:-1]} {{{len(literal)}}}".encode(),
                    bytearray(literal),
                    b")",
                ]
            )
        return Response("OK", lines)

    async def logout(self) -> Response:
        """Record connection cleanup."""
        self.trace.commands.append(Command("LOGOUT", self.selected))
        self.selected = None
        return Response("OK", [b"LOGOUT completed"])
