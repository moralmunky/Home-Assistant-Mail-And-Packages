# Polish carrier notifications

DPD Poland supports both the older delivery confirmation and the newer
`DPD Polska - doręczone!` subject. Its subjects are checked locally after a
sender/date IMAP search, so accent stripping cannot silently miss Polish text.
The original sender restrictions and the configured look-back window still apply.

InPost also accepts `Potwierdzenie odbioru paczki` without the old `InPost -`
prefix, and courier notifications containing `Kod do odbioru Twojej paczki`.
An email confirming creation of a shipping label alone does not count as a
package out for delivery.

Allegro One adds opt-in Delivering, Delivered and Packages sensors. Enable them
in the Mail and Packages options. Transit/pickup notifications must contain an
Allegro waybill (`A` followed by three digits and six uppercase letters/digits).
The body expression is checked locally: a regular expression must not be sent
to IMAP as a literal BODY search. This prevents ordinary Allegro orders shipped
by other carriers from being counted as Allegro One. Pickup reminders with the
same waybill are deduplicated. Delivery confirmations remove that waybill from
the active list. The carrier is registered for the global in-transit rollup.

## Pickup points and today's remaining deliveries

InPost locker-arrival notices (`Paczka już na Ciebie czeka` and `Paczka
umieszczona w Paczkomacie`) now populate Ready, not Delivered. Allegro One
pickup notices also populate Ready. ORLEN Paczka supports dispatch, ready at a
point, and collected confirmations from its own sender and Allegro forwarding.
This changes the previous treatment of InPost locker arrivals as deliveries.

Enable each carrier's Ready sensor together with its Delivered sensor. Waiting
waybills persist across midnight and restart in the existing tracking store.
Collection confirmations clear them; arrival and reminder messages are
deduplicated and are excluded from courier-delivery counts. The global Packages
Ready sensor counts all currently uncollected parcels, not only new arrivals.

Remaining Today sensors use today's DPD/InPost courier notifications and the
explicit expected date in Allegro One transit notifications. The latter is a
forecast from the email, not live courier tracking. Delivered/collected and
ready-at-point waybills are subtracted. These counters do not imply that every
enabled carrier supplies an explicit delivery-day notification.

Next Pickup Deadline and Pickup Hours Remaining use the earliest explicit
deadline among uncollected parcels. The parser supports InPost's day/month/time
format and Polish month abbreviations, with local timezone and year rollover.
Dates are retained across restart and removed when the parcel is collected.
Hours are recomputed when Home Assistant reads the sensor on a scan update.
When no explicit deadline is available, both time sensors remain unknown.
Relative ORLEN notices such as "3 business days" are deliberately not turned
into a guessed return timestamp. An overdue deadline returns zero hours; it
does not falsely mark an uncollected parcel as collected or returned.

All tests use synthetic examples; no mailbox contents, addresses, tokens or real
tracking numbers are included.

## Packeta Poland

Packeta In Transit recognizes `Przesyłka została przyjęta do wysyłki` from
`noreply@packeta.pl` and `info@packeta.pl`. This opt-in extension tracks an
acceptance-for-shipping stage through the existing delivering lifecycle; it
does not imply a delivery today and does not populate Remaining Today.
Canonical waybills are extracted from the HTML tracking URL, avoiding duplicate
identifiers caused by spaces in the displayed number. The current supported
sample format has a Z followed by ten digits. The configured look-back and
tracking TTL still apply. No pickup or delivered subject is assumed without
a confirmed notification format; missed completion notifications may leave a
parcel active until expiry. No Packeta-specific icon asset is bundled; sensors
use standard Material Design icons.
