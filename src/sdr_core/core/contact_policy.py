"""Role mailboxes that are not sales contacts."""

import re

_RESERVED = re.compile(
    r"(?:^|[._+-])(?:press|presse|prensa|stampa|ufficiostampa|media|pr|bookings?|buchungs?"
    r"|buchungen|reservations?|reservas?|reservierungs?|reservierungen|reserveringen"
    r"|prenota|prenotazion[ei]|support|supporto|assistenza|help|helpdesk|customer[._-]?"
    r"(?:care|service)|servizioclienti|(?:do[._-]?not|no)[._-]?reply)(?=$|[._+-])",
    re.I,
)


def reserved_mailbox(address: str) -> bool:
    return bool(_RESERVED.search(address.strip().rpartition("@")[0]))
