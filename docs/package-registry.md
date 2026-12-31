# Detailed package tracking (experimental)

An opt-in extension to Mail and Packages' existing local mailbox processing.
It does not replace the existing carrier counts, images, mailboxes, OAuth
connections, integrations or entity IDs. No additional mail permission or
external tracking service is required. It is intentionally narrower than
the original package registry proposal [#1192](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/pull/1192)
by Brandon Claps: no cloud AI, retailer cookie scraping, automated forwarding,
or changes to the underlying mailbox authentication.

## Enable detailed tracking

Back up Home Assistant before installing a development version, then update the
existing integration and restart Home Assistant. Keep the existing **Mail and
Packages** config entry; do not remove or re-add the integration.

In **Settings → Devices & Services → Mail and Packages → Configure →
General settings**, enable **Detailed package tracking (local)** for the desired
mailbox. Disabled by default. The integration reloads, keeping its current
mailbox folders, carrier selections and email credentials.

The new `Tracked packages` sensor appears under that mailbox. Its state is the
number of active **identified parcels** (not the existing aggregate delivery
count). Its `packages` attribute contains local records; the existing daily
summary sensors are unchanged. Entities can acquire a mailbox prefix, so
find the name by integration/device rather than a hard-coded entity ID.

Each row includes:

- Carrier and exact tracking number when recognized, or an explicit Amazon
  **order** identifier where the existing Amazon email parser reports only an
  order number. A split order must not be presented as one definite parcel.
- Status: detected, in transit, out for delivery, ready for pickup, delivered;
  an independent exception flag. Status is derived from email evidence, not
  a live carrier tracking query. A shipping-label email is detected, not
  carrier-confirmed transit. Date reflects the email or observation date, not
  necessarily the physical scan timestamp.
- Merchant sender domain (the domain is a source hint, not a verified merchant
  identity), Amazon item name when present, expected delivery date only when
  explicitly available, and a fixed official carrier tracking link for supported
  carriers. Missing details remain unknown rather than guessed.
- First and most recent observation dates. A previously delivered parcel is
  not regressed by stale shipment emails. Amazon order-level data may show
  partial delivery when split-order evidence is present.

The original carrier parser supplies exact identifiers for UPS, USPS, FedEx,
DHL and OnTrac. Amazon shipping/arrival/delivery notifications are incorporated
using the existing order parser. A bounded subject-only search in the already
configured folders finds merchant messages from the last 14 days and extracts
explicitly labelled UPS, USPS, FedEx, DHL, OnTrac and Amazon TBA identifiers or
recognized official carrier links. Ambiguous digits, order IDs and unrelated
emails are not treated as tracking numbers. If several tracking numbers occur
in one merchant delivery email, each is detected but its individual delivery
status is not inferred. Other carriers may still appear in the established
summary but aren't supported by this initial registry.

This extra search is bounded to 40 messages and at most 10 seconds per scan
within the existing timeout, and uses IMAP PEEK for additional downloads.
Processed IDs are scoped by mailbox folder and UIDVALIDITY. It can take multiple
polls to catch up on the lookback. Mailbox credential scopes are unchanged.

## Forwarded messages and inbound carrier notices

Address-list forwarding now requires evidence of the original service sender
from an attached original message or a forwarded sender header. The shared
forwarder and a generic subject such as “delivered” are not enough to attribute
an email to Home Depot, Walmart, UPS, FedEx or other generic shipper rules.
Direct messages and original-sender-header forwarding retain their respective
matching paths. If a forwarding service strips original sender information,
configure its original-sender header rather than guessing the retailer.

The registry recognizes first-party FedEx Delivery Manager shipment subjects
with a trailing 12-digit tracking ID and explicit numeric delivery estimates.
USPS expected-delivery notices also produce inbound records rather than waiting
for out-for-delivery mail. The bounded lookback is reevaluated after parser
improvements; existing records are retained. Both byte and bytearray IMAP
FETCH literals are handled; successful fetch responses without a message
literal are retried instead of being recorded as processed. Parcel and Amazon order-level
counts remain separate; one order can have multiple shipments.

## Data and security

The registry uses a private, entry-scoped HA Store, holding only package metadata
and hashed IMAP message identifiers, not email bodies, OAuth tokens, tracking
provider credentials, pickup codes, mail images, or saved Amazon sessions.
It survives reloads and restarts. Recently delivered rows expire after 30 days;
active rows expire after 45 days without a sighting. The state is an email-derived
view, so a missing carrier notification can leave a shipment unconfirmed until
it expires or a newer exact notification arrives. No counts are used to guess
which individual parcel was delivered.

Detailed data is excluded from Recorder's attributes, and registry contents are
redacted in device diagnostics. It is visible to authenticated HA users who can
read the sensor; do not expose it to public dashboards or an external voice
agent without choosing appropriate access. The optional card can group records
and link to carrier pages without polling or forwarding email. There are no
new remote requests to a package-tracking provider. Only the existing mail
connection is used for discovery.

Multiple mailbox entries each have a local registry; consumers can deduplicate
by `id` and show Amazon order-level entries separately from identified parcels.

## Testing and rollback

Verify the original aggregate counts and mail camera still work; enable tracking
on a single mailbox; check exact tracking numbers, carrier, date and status
against the original mail. Test a real delivery and duplicate forwarded message,
then reload and confirm the same record persists. A known account may have
shipping messages with no usable tracking number; the aggregate count can
therefore exceed the registry count. This is expected.

Disable the tracking option to stop extra scanning. It retains the local
metadata so reenabling can resume; removal of the config entry removes its
registry. To roll back, reinstall the prior **upstream** release and restart,
without removing the config entry. If the beta upgraded upstream config-entry
schema, restore the pre-beta backup or use an upstream version supporting that
schema. No migration specific to the new registry is needed.
