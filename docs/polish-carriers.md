# Polish carriers

Allegro One Delivering matches the explicit expected delivery date in a transit
notification, only when that date is today and an Allegro One waybill is present.
It is a forecast from the email, not live courier tracking. Other dates and
orders shipped by other carriers are excluded. Delivered recognizes a delivery
confirmation containing the carrier's waybill. Packages is the standard computed
rollup. Body regexes are checked locally after sender/subject IMAP matching.

ORLEN Paczka supports confirmed collection (`Twoja paczka została odebrana`)
as Delivered, plus its computed Packages sensor. A 13-digit waybill is required.
Dispatch and pickup-ready messages do not populate Delivering or Delivered.
No ORLEN same-day courier subject is assumed from a dispatch notification.

Packeta acceptance-for-shipping is deliberately excluded: it is not evidence of
delivery today. There is no parallel *_today tier or general shipped tracking.
Pickup-ready state and deadlines are a separate architecture proposal.
No carrier-specific image assets are bundled; standard Material Design icons
are used. All test messages and waybills are synthetic.
