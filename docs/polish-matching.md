# Polish notification matching

DPD Poland verifies decoded subjects locally after the existing sender/date
IMAP search. This recognizes `DPD Polska - doręczone!` without sending an
accent-stripped subject that cannot match the original text. Existing body
restrictions remain in force. InPost also recognizes `Potwierdzenie odbioru
paczki` and courier notifications containing `Kod do odbioru Twojej paczki`.
This change preserves the current sensor lifecycle and InPost locker-arrival
classification; pickup-ready semantics are proposed separately.
