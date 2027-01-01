# IMAP scan command-count regression harness

Issue [#1651](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/issues/1651)
describes the effect of IMAP round-trips on scans with many enabled carriers.
The test in `tests/test_imap_scan_budget.py` measures a small, reproducible
subset of that problem without depending on a real mail service or credentials:

- Four carriers, each with delivered, delivering and packages sensors, plus
  the three global rollups.
- Two folders (one with a space in its name), ten same-day shipping
  notifications, one unrelated sender, and one delivery outside the search
  window. A new FedEx notification arrives in the second folder later.
- Two advertised capability profiles: ordinary IMAP and
  `X-GM-EXT-1` (which currently permits wider subject batches), not a live
  Gmail account.
- A cold scan, unchanged folders, a new arrival, and another unchanged scan.
  The test asserts exact carrier and total sensor counts at each stage.

Run from the repository root after installing the test dependencies:

```sh
uv run pytest --no-cov --log-cli-level=INFO tests/test_imap_scan_budget.py
```

## Measured baseline

The following maxima were measured on the test branch based on dev
`4e03516`. The test accepts lower cold/new-arrival counts, since a genuine
optimization should not require increasing a budget.

| Scenario | Capability profile | SELECT | UID SEARCH | UID FETCH | LOGOUT | Total |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Cold | Ordinary IMAP | 20 | 66 | 19 | 1 | 106 |
| Cold | Gmail-capable | 20 | 16 | 19 | 1 | 56 |
| Unchanged | Both | 2 | 0 | 0 | 1 | 3 |
| New arrival | Ordinary IMAP | 18 | 66 | 2 | 1 | 87 |
| New arrival | Gmail-capable | 18 | 16 | 2 | 1 | 37 |

Each batched UID FETCH counts as one dispatched command, while individual
requested literals are tracked separately by folder, UID and section. The
cold scan must not download a literal twice; the new arrival must never
download any of the previously cached message literals. An unchanged scan
must verify both folder metadata snapshots, then avoid all SEARCH and FETCH
commands even after a changed scan. Cheap but incomplete scans cannot pass
because the tests also check resulting package counts.

## Extending the test

`tests/imap_budget.py` defines a reusable in-memory mailbox, command traces and
an authenticated `aioimaplib` client substitute. The actual coordinator,
folder selection, carrier search planning, carrier parsers and cache run
unchanged. The helper evaluates the fixture's FROM, SUBJECT, SINCE and OR
criteria, returns matching UID results and actual synthetic email payloads,
and increments UIDNEXT when the fixture receives mail.

The measured scope starts at the authenticated client boundary: authentication,
network latency, TLS, camera/image work and a full provider's IMAP behavior
are not benchmarked. This is a deterministic regression budget, not a
throughput or wall-clock SLA. Do not lower correctness assertions just to
reduce the counts. When changing the query path, extend the fixture only
for the relevant supported criteria, and inspect the trace before revising
a command budget.
