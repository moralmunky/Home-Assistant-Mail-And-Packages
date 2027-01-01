# Local package registry

This opt-in extension consumes the existing Mail and Packages coordinator's
exact carrier identifiers and Amazon order details. It does not replace the
daily delivery sensors, images, mailbox configuration, OAuth connections,
integration or entity IDs. It does not query carrier APIs, scrape retailers,
use cloud AI, or require extra credentials. The design draws inspiration from
Brandon Claps' original package registry proposal
[#1192](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/pull/1192).

## Enable detailed package tracking

In **Settings → Devices & Services → Mail and Packages → Configure →
General settings**, enable **Enable detailed package tracking (local)** for
the desired mailbox and save. This option is off by default and requires
0.6.13-b5 or newer. The existing config entry is kept.

The new `Tracked packages` sensor counts active, exact tracking identities
already found by the normal scan. `packages` contains local records, with
Amazon order-level records identified separately. The scope of the existing
`*_delivering`, `*_delivered`, `*_packages` and aggregate sensors is unchanged.
No new shipper search rules are installed.

- Default scope: today's identified expected deliveries, ready-for-pickup
  packages and confirmed deliveries. The registry uses `expected_today` when
  the existing parser establishes that a parcel is due today but does not
  distinguish a carrier scan from an expected-delivery notification.
- An exception refreshes a known record's exception flag; it does not create
  an active parcel by itself. Historical delivered-window evidence retires an
  active record, not a fabricated delivery today.
- Amazon identifiers are order-level, not individual parcels; an order may
  split across shipments. Existing Amazon order details can enrich them.
- **Include earlier shipment notices (experimental)** is a separate flag,
  disabled by default and effective only with the registry enabled. It
  optionally considers shipment evidence from full MIME messages that the
  *existing* scan has already fetched or reused from EmailCache. Only this
  opt-in registry can expose `detected`, `in_transit` or explicit
  `out_for_delivery` evidence from those messages. Initial shipping notices
  are not guaranteed to be fetched by the normal pipeline, so coverage is
  incomplete and varies by carrier. It never expands the core scan or changes
  legacy counts.

## Use the sensor in a dashboard or automation

After saving the option, wait for a successful mailbox scan. Open the mailbox
device under **Settings → Devices & services → Mail and Packages** and find
**Tracked packages**. Its entity ID depends on your mailbox and can be copied
from the entity settings. The state counts active tracking identifiers; it
does not count Amazon order-only records as individual parcels. To inspect or
use the parcel details, read its `packages` attribute in **Developer tools →
States**. A dashboard card or template can consume that attribute; a basic
entity card can display the active count. For example, replace
`sensor.your_mailbox_tracked_packages` with the entity ID in your installation:

```jinja
{{ state_attr('sensor.your_mailbox_tracked_packages', 'packages') or [] }}
```

Existing summary sensors remain the source for today's aggregate delivery
counts. Do not sum the detailed records into those counts because not every
email contains an exact tracking identity. Keep tracking identifiers on
authenticated dashboards only.

## Architecture boundary

No general shipment or intermediate transit email searches are added.
In particular, the existing architecture's same-day automation objective in
[architecture.md](architecture.md#3-why-general-shipped--in-transit-packages-are-not-tracked)
is unchanged. A comprehensive pre-delivery service that needs broader mailbox
searches or carrier API coverage would be a separate future extension, not part
of this proposal.

## Performance and scan budget

- Consume post-deduplication coordinator tracking and order details.
- If the extra flag is enabled, a bounded, transient observer receives full
  RFC822 responses already returned by the ordinary EmailCache fetch/cache-hit
  path. It does not invoke IMAP SEARCH, SELECT, FETCH or PEEK, trigger a
  supplemental folder pass, request attachments, or disable unchanged-folder
  scan skipping introduced in #1651.
- The observer accepts at most 40 previously unprocessed full messages per
  ordinary scan, bounds each MIME prefix to 256 KiB, and deduplicates by hashed
  folder/UIDVALIDITY/UID or content when UIDVALIDITY is unavailable. Missing
  payloads are ignored (normal pipeline owns retries). Parsing happens in one
  executor batch with at most one second of the remaining overall scan budget.
  If time is insufficient or the optional batch times out, skip it; never
  schedule another scan or retry IMAP to compensate.
- The registry only serializes changed metadata. No raw messages are copied
  into its persistent metadata store. Transient references are released when
  normal scanning ends, including error paths.

## Records and privacy

Rows carry exact tracking IDs, recognized carrier and fixed official tracking
links; observed state, source, date and optional expected date/item name when
present. Merchant domain is a source hint, not a verified merchant identity.
Numeric-only tracking IDs require explicit carrier context; order IDs and
ambiguous numbers do not become tracking IDs. Aggregated delivery counts never
identify an individual parcel. A later stale notice does not regress a
confirmed delivery.

A private, entry-scoped Home Assistant Store retains metadata for up to 30 days
for delivered records or 45 days without a sighting for earlier shipments.
Historical delivered records are not shown as deliveries today; the default
daily view only exposes current-day evidence. Earlier shipment observations
are email-derived and may remain unconfirmed when a carrier notification is
missing. No cloud tracking requests or new mailbox data are persisted by the
registry. Tracking details, email-derived item names, orders and source hints
are excluded from Recorder attributes and diagnostics. These details are
visible to authenticated Home Assistant users with sensor access; do not expose
the sensor to public dashboards or external agents.

Disabling tracking stops registry processing. Removing a config entry removes
its registry metadata. The default-off feature leaves existing integrations
and sensor IDs intact; no migration of the upstream config-entry schema is
needed.

## Validation

Synthetic tests verify exact-ID deduplication, daily scope, the separate
earlier-shipment flag, unchanged core counts, historical-delivery suppression,
cache-only enrichment, no additional network requests, bounded processing and
privacy. The broader beta was used in a real HA installation; this architectural
revision is tested locally with synthetic fixtures and has not been installed
on the live mailbox.
