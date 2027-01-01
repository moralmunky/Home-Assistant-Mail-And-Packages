# Local IMAP protocol tests

The IMAP unit tests isolate query builders, response parsing and mailbox
behavior with mocks. The loopback tests complement them by sending actual
IMAP bytes through `aioimaplib` and the integration's login, search, FETCH
and cache helpers.

With the usual test dependencies installed (see [AGENTS.md](../AGENTS.md)),
run just the protocol tests:

```console
uv run pytest -o addopts='' tests/utils/test_imap_protocol.py -q
```

They also run with the existing complete pytest suite (`tox`); no service
container, external IMAP account, extra dependency, or separate CI job is
needed.

## What is exercised

- CAPABILITY negotiation and subject batching with and without
  `X-GM-EXT-1`, plus rejection of an advertised Gmail-specific query.
- Exact UID SEARCH commands without a CHARSET parameter and exact UID
  FETCH commands.
- Actual RFC822 literals, including bytes that are not ASCII, and batch
  UID-to-message association. Multiple response writes exercise the
  library's literal parser; TCP may coalesce adjacent writes.
- Sequential folder searching and the MULTISEARCH capability path,
  including a mailbox name containing Unicode, spaces and a slash.
  The same numeric UID in distinct folders returns different messages.
- A missing search completion reaches the actual client's timeout;
  reconnecting and observing a new UIDVALIDITY invalidates an earlier
  cached message even if UIDNEXT and the message UID are unchanged.
- Exiting a completed transcript with a client still connected closes
  the socket and all peer-owned handler tasks within a bounded timeout.

## Adding a transcript

`tests/utils/imap_protocol.py` is a strict, intentionally small scripted
peer. Each connection receives a sequence of expected command bytes
(without the generated command tag), followed by response fragments. For
example, `reply(b"UID SEARCH ALL", b"* SEARCH 2 7\r\n")` generates a
response with a matching tagged OK completion. Use `Exchange(command)`
without response fragments to reproduce a server that never answers.

Scripts assert that all expected commands and connections were consumed.
Use `authenticate()`, `select_mailbox()`, `fetch_literal()` and `LOGOUT`
to build standard exchanges rather than duplicating protocol framing.

The peer binds only to the numeric IPv4 loopback address on an ephemeral
port, uses synthetic messages and credentials and limits client
connections to loopback through pytest-socket. No real mail, credentials
or external endpoints are involved. The harness is not an IMAP
implementation or proof of compatibility with production mail services:
it does not emulate every IMAP command, TLS, OAuth or provider-specific
behavior. Add focused protocol transcripts when regressions are found.
