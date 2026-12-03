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

All tests use synthetic examples; no mailbox contents, addresses, tokens or real
tracking numbers are included.
