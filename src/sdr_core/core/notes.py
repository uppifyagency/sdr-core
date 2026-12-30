"""Owner notes: what the owner tells the agent by writing from the send mailbox to itself.

A model reads each note. The CRM holds it to what the note says: the prospect is the one its
quoted words name, a date is the one date it gives, and only parking and deal moves run.
A note never sends, releases a block or qualifies a deal.
"""

import re
import unicodedata
from calendar import monthrange
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import NamedTuple
from urllib.parse import urlsplit

from sdr_core.core import inbound, suppression, work
from sdr_core.core.codec import JsonObject, decode
from sdr_core.core.model import (
    Blocked,
    CommandRejected,
    CrmState,
    Direction,
    MessageId,
    NoteOutcome,
    NoteReading,
    OutreachStatus,
    OwnerNote,
    Prospect,
    ProspectId,
    Reply,
)

MAX_TEXT = 2000
MAX_UNDERSTOOD = 1000
FORGED = "not read in the agent's Sent folder: the owner must write it again from the send mailbox"
# The agent writes to the prospect after these moves. A blocked contact stays blocked.
WRITES = (work.Transition.NURTURE, work.Transition.HAND_BACK)


def is_note(crm: CrmState, message: inbound.IngestMessage) -> bool:
    """Mail from the send mailbox to itself alone, which no attempt of the CRM can claim.

    When the owner reads the send mailbox, the daily report is such mail too: no notes then.
    """
    if not crm.operations or message.body_unverified or message.blind_copied:
        return False
    boxes = crm.operations.profile.mailboxes
    send = boxes.send
    return (
        boxes.owner != send
        and message.sender == send
        and message.to == (send,)
        and not message.cc
        and not any(o.to == send for o in crm.outbox.values())
    )


def note_text(body: str) -> str:
    """The owner's words above any quoted, forwarded or `>` marked text."""
    head = re.split(r"(?m)^[ \t]*>", body, maxsplit=1)[0]
    return inbound.evidence_text(head).strip()[:MAX_TEXT]


def record(crm: CrmState, message: inbound.IngestMessage) -> CrmState:
    forged = message.direction is not Direction.OUTBOUND
    note = OwnerNote(message.id, message.at, note_text(message.body), FORGED if forged else None)
    return replace(crm, owner_notes={**crm.owner_notes, note.message_id: note})


def unread(crm: CrmState) -> list[OwnerNote]:
    rows = (n for n in crm.owner_notes.values() if n.status == "unread")
    return sorted(rows, key=lambda n: (n.at, n.message_id))


def to_confirm(crm: CrmState) -> list[OwnerNote]:
    """Every note the owner has not yet been told about, invalid ones included."""
    rows = (n for n in crm.owner_notes.values() if n.status != "unread" and not n.confirmed)
    return sorted(rows, key=lambda n: (n.at, n.message_id))


# Quoted words


def _fold(text: str) -> str:
    """Compare without case or accents. Both sides of every match are folded the same way."""
    text = unicodedata.normalize("NFD", text.replace("\u2019", "'"))
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def _spans(quote: str, text: str) -> list[tuple[int, int]]:
    """Where the quote occurs in the folded text as whole words."""
    words = _fold(quote).split()
    if not words:
        return []
    pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)"
    return [m.span() for m in re.finditer(pattern, _fold(text))]


def _vocabulary(prospect: Prospect) -> set[str]:
    host = urlsplit(prospect.website).hostname if prospect.website else None
    parts = [prospect.name, host or "", *(c.email for c in prospect.contacts)]
    return set(re.findall(r"\w+", _fold(" ".join(parts))))


def resolve(crm: CrmState, note: OwnerNote, quote: str | None, given: ProspectId | None):
    """The one prospect whose name, website and addresses hold every long word of the quote.

    A word that also names another prospect written in full in the note still counts for
    both: the agent must quote the words that tell them apart, or ask.
    """
    if not quote or not _spans(quote, note.text):
        raise CommandRejected("quote must be whole words of the note that name the prospect")
    words = {w for w in re.findall(r"\w+", _fold(quote)) if len(w) > 2}
    if not words:
        raise CommandRejected("quote needs a word of more than two letters")
    matches = {p.id for p in crm.prospects.values() if words <= _vocabulary(p)}
    hidden = {
        pid
        for pid in matches
        if (parked := crm.parked.get(pid))
        and parked.duplicate_of in matches
        and not work.worked(crm, pid)
    }
    found = sorted(matches - hidden)
    if not found:
        raise CommandRejected("no prospect matches the quote")
    if len(found) > 1:
        raise CommandRejected("the quote names more than one prospect: use ask")
    if given is not None and given != found[0]:
        raise CommandRejected("prospectId is not the prospect the quote names")
    return found[0]


# Dates

# English and Italian. Other languages give only numeric dates; otherwise the agent asks.
# fmt: off
_EN_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
              "september", "october", "november", "december")
_IT_MONTHS = ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto",
              "settembre", "ottobre", "novembre", "dicembre")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
             "lunedi", "martedi", "mercoledi", "giovedi", "venerdi", "sabato", "domenica")
# A bare number is a day only after one of these words, a weekday, or "or" after a date.
PREPOSITIONS = frozenset(("il", "dal", "al", "entro", "del", "per", "fino", "on", "by", "the",
                          "from", "until", "till", "before", "since", "starting",
                          "l'", "dall'", "all'", "dell'", "nell'", "sull'"))
# fmt: on


def _abbreviations(names: tuple[str, ...]) -> dict[str, int]:
    return {name[:n]: i + 1 for i, name in enumerate(names) for n in range(3, len(name) + 1)}


_EN = _abbreviations(_EN_MONTHS)
MONTHS = _abbreviations(_IT_MONTHS) | _EN
if any(_EN[key] != month for key, month in _abbreviations(_IT_MONTHS).items() if key in _EN):
    raise RuntimeError("an abbreviation names two months")
WEEKDAYS = {name: i % 7 for i, name in enumerate(_WEEKDAYS)}
RELATIVE = {"today": 0, "oggi": 0, "tomorrow": 1, "domani": 1, "dopodomani": 2}
RELATIVE["day after tomorrow"] = 2
CONTINUATION = re.compile(r"\s*(?:or|o|oppure|and|e|to|a|,)\s*")
# What may follow a bare day: the end of a clause, a time or "or" another day.
FOLLOW = re.compile(
    r"\s*(?:$|[,;:!?)]|\.(?!\d)|(?:alle|all'|at|ore|h|verso|around|or|o|oppure|and|e|to|in"
    r"|nel|nella|di|del|della|per|for|morning|afternoon|evening|mattina|pomeriggio|sera)(?!\w))"
)


def _names(keys) -> str:
    return "|".join(sorted(map(re.escape, keys), key=len, reverse=True))


SUFFIX = r"(?:st|nd|rd|th|°|º)?"
PATTERNS = {
    "iso": re.compile(r"(?<![\w/.-])(\d{4})-(\d{1,2})-(\d{1,2})(?![\w/-]|[.:,]\d)"),
    "numeric": re.compile(r"(?<![\w/.,-])(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?![\w/]|[.,]\d)"),
    "day_month": re.compile(
        rf"(?<![\w.,/-])(\d{{1,2}}){SUFFIX}\s*(?:(?:di|of)\s+)?({_names(MONTHS)})"
        r"(?:\s+(\d{4}))?(?!\w)"
    ),
    "month_day": re.compile(
        rf"(?<!\w)({_names(_EN)})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?"
        r"(?![\w:]|[.,]\d)"
    ),
    "relative": re.compile(rf"(?<!\w)({_names(RELATIVE)})(?!\w)"),
    "weekday": re.compile(rf"(?<!\w)({_names(WEEKDAYS)})(?!\w)"),
    "day": re.compile(rf"(?<![\w.,/€$£%-])(\d{{1,2}}){SUFFIX}(?![\w°º%]|[.,:/]\d|\s*%)"),
}


class Found(NamedTuple):
    start: int
    end: int
    kind: str
    day: date | None  # None when the words name no real day


def _on(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _next_date(today: date, month: int, day: int) -> date | None:
    this = _on(today.year, month, day)
    return this if this and this >= today else _on(today.year + 1, month, day)


def _next_day(today: date, day: int) -> date | None:
    if not 1 <= day <= 31:
        return None
    for ahead in range(13):
        year, month = divmod(today.month - 1 + ahead, 12)
        if day <= monthrange(today.year + year, month + 1)[1]:
            found = date(today.year + year, month + 1, day)
            if found >= today:
                return found
    return None


def _year(text: str | None) -> int | None:
    if text is None:
        return None
    return int(text) + 2000 if len(text) == 2 else int(text)


def _value(kind: str, m: re.Match[str], today: date) -> date | None:
    if kind == "iso":
        return _on(int(m[1]), int(m[2]), int(m[3]))
    if kind in ("numeric", "day_month", "month_day"):
        day, month = (m[2], m[1]) if kind == "month_day" else (m[1], m[2])
        number = int(month) if kind == "numeric" else MONTHS[month]
        year = _year(m[3])
        return _on(year, number, int(day)) if year else _next_date(today, number, int(day))
    if kind == "relative":
        return today + timedelta(days=RELATIVE[m[1]])
    if kind == "weekday":
        return today + timedelta(days=(WEEKDAYS[m[1]] - today.weekday() - 1) % 7 + 1)
    return _next_day(today, int(m[1]))


def _candidates(text: str, today: date) -> Iterator[Found]:
    for kind, pattern in PATTERNS.items():
        for m in pattern.finditer(text):
            yield Found(m.start(), m.end(), kind, _value(kind, m, today))


def _bare_day(text: str, found: Found, last: Found | None) -> bool:
    if not FOLLOW.match(text, found.end):
        return False
    before = re.search(r"([\w']+)\s*$", text[: found.start])
    word = before[1] if before else ""
    after_date = last is not None and CONTINUATION.fullmatch(text[last.end : found.start])
    return word in PREPOSITIONS or word in WEEKDAYS or bool(after_date)


def dates(text: str, today: date) -> list[Found]:
    """Each date expression in the folded text, in order. `today` dates relative words."""
    kept: list[Found] = []
    for found in sorted(_candidates(text, today), key=lambda f: (f.start, f.start - f.end)):
        if kept and found.start < kept[-1].end:
            continue
        if found.kind == "day" and not _bare_day(text, found, kept[-1] if kept else None):
            continue
        kept.append(found)
    # A weekday before a date names the same day.
    kept = [
        f
        for i, f in enumerate(kept)
        if not (
            f.kind == "weekday"
            and i + 1 < len(kept)
            and re.fullmatch(r"[\s,]*", text[f.end : kept[i + 1].start])
        )
    ]
    # "Today" beside another date says when they spoke.
    others = [
        f for f in kept if not (f.kind == "relative" and RELATIVE[text[f.start : f.end]] == 0)
    ]
    return others or kept


def note_date(crm: CrmState, note: OwnerNote, quote: str | None) -> date:
    if not quote:
        raise CommandRejected("a command date needs dateQuote: the words of the note that give it")
    spans = _spans(quote, note.text)
    if not spans:
        raise CommandRejected("dateQuote must be whole words of the note")
    found = dates(_fold(note.text), work.rules_of(crm).profile.calendar.local_date(note.at))
    if len(found) != 1:
        raise CommandRejected("the note must give exactly one date the CRM can read: use ask")
    (only,) = found
    if not any(start <= only.start and only.end <= end for start, end in spans):
        raise CommandRejected("dateQuote is not the date the note gives")
    if only.day is None:
        raise CommandRejected("the date in the note is not a real day: use ask")
    return only.day


# Commands


@dataclass(frozen=True)
class NoteCommand:
    type: str
    payload: JsonObject


@dataclass(frozen=True)
class ApplyNote:
    message_id: MessageId
    outcome: NoteOutcome
    understood: str
    question: str | None = None
    wont_do: tuple[str, ...] = ()
    quote: str | None = None
    prospect_id: ProspectId | None = None
    commands: tuple[NoteCommand, ...] = ()
    date_quote: str | None = None


def _blocked(crm: CrmState, pid: ProspectId) -> tuple[Blocked, ...]:
    return tuple(
        Blocked(contact.email, reason)
        for contact in crm.prospects[pid].contacts
        if (reason := suppression.is_suppressed(crm, contact.email))
    )


def _check_answered(crm: CrmState, note: OwnerNote, pid: ProspectId) -> None:
    """The prospect may have said something since that the note did not know."""
    latest = work._latest_reply(crm, pid)
    reply = crm.messages[latest] if latest else None
    if not reply or reply.at <= note.at:
        return
    answered = any(
        o.purpose == Reply(reply.id) and o.status is OutreachStatus.SENT
        for o in crm.outbox.values()
    ) or any(
        m.direction is Direction.OUTBOUND and pid in m.prospect_ids and m.at > reply.at
        for m in crm.messages.values()
    )
    if not answered:
        raise CommandRejected("the prospect wrote after the note: answer the prospect first")


def _steps(
    crm: CrmState,
    note: OwnerNote,
    payload: ApplyNote,
    pid: ProspectId,
    evidence: str,
    blocked: tuple[Blocked, ...],
) -> list[work.Park | work.UpdateDeal]:
    """The commands the note may run on its prospect, checked before any of them runs."""
    steps: list[work.Park | work.UpdateDeal] = []
    for item in payload.commands:
        fields = item.payload
        if item.type not in ("park", "update_deal"):
            raise CommandRejected("a note runs only park and update_deal: put the rest in wontDo")
        if "prospectId" in fields:
            raise CommandRejected("a note command takes no prospectId: the quote names it")
        if item.type == "park":
            if "reason" in fields:
                raise CommandRejected("the CRM writes the reason of a note command")
            steps.append(
                decode(work.Park, fields | {"prospectId": pid, "reason": evidence[:500]}, "$.park")
            )
            continue
        if {"evidence", "qualification", "request"} & fields.keys():
            raise CommandRejected(
                "the CRM writes the evidence, and qualification needs a prospect reply"
            )
        step = decode(work.UpdateDeal, fields | {"prospectId": pid, "evidence": evidence}, "$.deal")
        if step.transition is work.Transition.QUALIFY:
            raise CommandRejected("qualification needs a prospect reply, never a note")
        if blocked and step.transition in WRITES:
            raise CommandRejected("a note does not release a block, use request")
        steps.append(step)
    dated = [
        day
        for step in steps
        if (day := step.until if isinstance(step, work.Park) else step.resume_on)
    ]
    if dated and any(day != note_date(crm, note, payload.date_quote) for day in dated):
        raise CommandRejected("every command date must be the date the note gives")
    return steps


def apply_note(crm: CrmState, payload: ApplyNote, at: datetime) -> tuple[CrmState, JsonObject]:
    note = crm.owner_notes.get(payload.message_id)
    if note is None:
        raise CommandRejected("unknown owner note")
    if note.invalid:
        raise CommandRejected(note.invalid)
    if note.reading:
        raise CommandRejected("a note acts once, and this one was already read")
    understood = payload.understood.strip()
    if not 1 <= len(understood) <= MAX_UNDERSTOOD:
        raise CommandRejected(f"understood must be 1 to {MAX_UNDERSTOOD} characters")
    outcome = payload.outcome
    question = (payload.question or "").strip() or None
    wont_do = tuple(phrase.strip() for phrase in payload.wont_do)
    if outcome is NoteOutcome.ASK and not question:
        raise CommandRejected("ask needs the question for the owner")
    if outcome is NoteOutcome.REFUSE and (not wont_do or not all(wont_do)):
        raise CommandRejected("refuse needs wontDo: what you will not do, one phrase each")
    if payload.commands and outcome is not NoteOutcome.APPLY:
        raise CommandRejected("only apply runs commands")
    pid, blocked, results = None, (), []
    if outcome in (NoteOutcome.APPLY, NoteOutcome.REQUEST):
        pid = resolve(crm, note, payload.quote, payload.prospect_id)
        blocked = _blocked(crm, pid)
    if outcome is NoteOutcome.REQUEST and not blocked:
        raise CommandRejected("request is only for a blocked contact")
    if outcome is NoteOutcome.APPLY:
        if not payload.commands:
            raise CommandRejected("apply needs at least one command")
        _check_answered(crm, note, pid)
        day = work.rules_of(crm).profile.calendar.local_date(note.at)
        evidence = f"Owner note of {day.isoformat()}: {understood}"
        for step in _steps(crm, note, payload, pid, evidence, blocked):
            if isinstance(step, work.Park):
                crm, result = work.park(crm, step, at)
            else:
                crm, result = work.update_deal(crm, step, at)
            results.append(result)
    reading = NoteReading(outcome, understood, at, question, wont_do, pid, tuple(results), blocked)
    crm = replace(
        crm, owner_notes={**crm.owner_notes, note.message_id: replace(note, reading=reading)}
    )
    return crm, {"messageId": note.message_id, "status": outcome.value} | (
        {"prospectId": pid} if pid else {}
    )


@dataclass(frozen=True)
class ConfirmNotes:
    message_ids: tuple[MessageId, ...]
    receipt: MessageId  # the report that listed them


def confirm_notes(
    crm: CrmState, payload: ConfirmNotes, at: datetime
) -> tuple[CrmState, JsonObject]:
    keys = payload.message_ids
    if not keys or len(set(keys)) != len(keys):
        raise CommandRejected("list each note once, at least one")
    for key in keys:
        note = crm.owner_notes.get(key)
        if note is None or note.status == "unread":
            raise CommandRejected(f"note {key} is unknown or unread")
        if note.confirmed:
            raise CommandRejected(f"note {key} was already confirmed")
    confirmed = {key: replace(crm.owner_notes[key], confirmed=payload.receipt) for key in keys}
    return replace(crm, owner_notes={**crm.owner_notes, **confirmed}), {
        "confirmed": len(keys),
        "receipt": payload.receipt,
    }
