"""Inbound mail: classify each message, then apply what its category means to the CRM.

The patterns cover Italian, English, French, Spanish, Portuguese and German. Every guard leans
toward blocking: a person who asked not to be written to must never get another email.

A stranger chooses the length of a message. Nothing here may read the same text again for each
match or each line, so a search that starts at a line start stays on that line.
"""

import dataclasses
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from typing import NamedTuple

from sdr_core.core.codec import JsonObject, decode, encode
from sdr_core.core.model import (
    Category,
    Classification,
    CommandRejected,
    CrmState,
    Direction,
    EmailAddress,
    Message,
    MessageId,
    ProspectId,
    SequenceStep,
    Stage,
    ThreadId,
)
from sdr_core.core.suppression import open_erasure_task, prospects_of, stop_ready, suppress

# A request to delete the writer's own data: a deletion verb followed by a possessive and a kind of
# personal data ("i miei dati", "my data"). Without the possessive it does not fire, so "cancellate
# la riunione" or someone else's data stays with the ordinary classification.
ERASURE = re.compile(
    r"\b(?:(?:cancell|elimin)(?:are|ate|iate|aste|i|a|azione)|rimuov(?:ere|ete|iate|a|i)|rimozione)\s+"
    r"(?:(?:tutt[ie]|ogni|qualsiasi|qualunque|i|il|la|le|lo|gli|dei|del|della|delle|degli|di)\s+)*"
    r"(?:mi(?:o|a|ei|e)|nostr[oaie])\s+(?:dat[oi]|recapit[oi]|indirizz[oi]|e-?mail|mail|contatt[oi]"
    r"|informazioni|nominativ[oi])\b"
    r"|\b(?:delete|erase|remove|purge)\s+(?:all\s+(?:of\s+)?)?my\s+(?:personal\s+)?"
    r"(?:data|details|information|e-?mail|address|contact)"
    r"|\b(?:have|get|want) my (?:personal )?(?:data|details|information) (?:deleted|erased)"
    r"|\b(?:deletion|erasure)\s+of\s+my\s+(?:personal\s+)?(?:data|details|information)"
    r"|\bl[öo]schen\s+sie\s+(?:bitte\s+)?(?:alle\s+)?meine\s+(?:\w+\s+)?daten"
    r"|\bl[öo]schung\s+meiner\s+(?:\w+\s+)?daten"
    r"|\b(?:supprim|effac)(?:er|ez)\s+(?:toutes\s+)?mes\s+(?:donn[ée]es|coordonn[ée]es)"
    r"|\bsuppression\s+de\s+mes\s+donn[ée]es"
    r"|\b(?:borr|elimin|suprim)(?:ar|en|ad)\s+(?:todos\s+)?mis\s+datos"
    r"|\b(?:apagu?|elimin|exclu)(?:ar|em|ir|am)\s+(?:todos\s+)?(?:os\s+)?meus\s+dados",
    re.I,
)
# Negation guard: in the same clause, before the request, a negation or a hypothesis cancels it
# ("non vi chiedo di", "if one day I ask you to").
ERASURE_DENIED = re.compile(
    r"\b(?:non|se|qualora|caso|not|don['\u2019]t|never|if|whether|nicht|niemals|nunca|n[ãa]o|jamais"
    r"|pas)\b",
    re.I,
)
# Question guard: these stop wordings count only when the text asks nothing. "Can you send the
# link? After that, send me no more offers" first wants an answer.
STOP_WITHOUT_QUESTION = re.compile(
    r"\bnon (?:mi |ci )?(?:mand|invi)ate(?:mi|ci)? (?:pi[uù]|altr[ei]|ulteriori)\b"
    r"|^[^\w\n]*basta cos[iì]\W*(?:grazie\W*)?$",
    re.I | re.M,
)
# "Cancellami" alone is an opt-out; "cancellami la riunione" is not (the lookahead). "Non
# scrivermi più" needs punctuation or the end after it, so "non scrivermi più tardi" is not one.
OPT_OUT = re.compile(
    r"\b(non (?:mi |ci )?(?:contattat(?:emi|eci|e|i)|contattare)|non desidero (?:pi[uù]|ricevere)"
    r"|non voglio pi[uù] ricevere|rimuov(?:ete|imi|etemi|erci)"
    r"|cancella(?:temi|teci|mi)\b(?!\s+(?:l['\u2019]|la |il |lo |le |gli |i |un |una |quest))"
    r"|toglietemi|togliete(?:mi|ci)? dall[ae] (?:vostr[ae] )?(?:lista|mailing)"
    r"|disiscriv(?:etemi|imi|ermi)|non (?:mi |ci )?scriv(?:ete|etemi|eteci) pi[uù]"
    r"|(?:di |^\s*)non scriver(?:mi|ci) pi[uù](?=\s*(?:[.!?,;]|$))"
    r"|stop (?:contacting|emailing|sending)|do not (?:contact|email)"
    r"|don['\u2019]t (?:contact|email) me"
    r"|(?:please )?remove me from|please remove me|take me off|unsubscribe me"
    r"|d[ée]sinscri(?:vez|re|ption)|d[ée]sabonn|retirez[- ]moi"
    r"|ne (?:me )?(?:contactez|[ée]crivez) plus"
    r"|ne (?:plus|souhaite plus) recevoir"
    r"|d[ae]rme de baja|dadme de baja|no me (?:contacte[ns]?|escrib[ao]n?) m[aá]s"
    r"|no (?:deseo|quiero) recibir|elim[ií]n(?:en|e|ad)me de"
    r"|descadastr|remov(?:a|am)-me|n[aã]o me (?:contate|contactem?|escrevam?) mais"
    r"|n[aã]o (?:quero|desejo) (?:mais )?receber"
    r"|abmelden|austragen|keine (?:weiteren )?(?:e-?mails|nachrichten)"
    r"|nicht mehr (?:kontaktieren|anschreiben|schreiben)|entfernen sie mich"
    # Further ways to withdraw consent, grouped by language.
    r"|non (?:contattar(?:mi|ci)|voglio pi[uù] essere contattat[oa])"
    r"|smettet[ea] di (?:inviar|mandar|scriver|contattar)(?:mi|ci)"
    r"|rimuover(?:mi|ci) dall"
    r"|no longer (?:wish|want) to receive|(?:do not|don['\u2019]t) send (?:me|us) (?:any )?more"
    r"|take us off|opt (?:me|us) out|never (?:contact|email|write to) (?:me|us)"
    r"|(?:kontaktieren|schreiben) sie (?:mich|mir|uns) (?:bitte )?nicht mehr"
    r"|(?:nehmen|streichen) sie (?:mich|uns) aus (?:\w+ ){0,3}(?:verteiler|mailingliste|liste)"
    r"|melden sie (?:mich|uns) (?:\w+ ){0,5}ab\b"
    r"|no vuelva[n]? a (?:escribir|contactar)(?:me|nos)|(?:den|de|dad)me de baja"
    r"|dejen? de (?:enviar|escribir|contactar)(?:me|nos)|s[áa]quen?me de (?:su |la )?lista"
    r"|parem? de (?:me |nos )?(?:enviar|escrever|contactar)|n[aã]o me enviem? mais"
    r"|n[aã]o (?:quero|desejo) mais ser conta[c]?tad[oa]"
    r"|retirem? (?:o )?meu (?:endere[çc]o|e-?mail) da lista"
    r"|ne plus (?:me |nous )?contacter|ne m['\u2019][ée]crivez plus"
    r"|(?:me|nous) retirer de (?:votre |la )?liste|ne veux plus recevoir"
    r"|cessez de (?:m['\u2019]|nous )(?:envoyer|[ée]crire)"
    # The same requests made by a company, "us" instead of "me". "We do not want to receive" also
    # starts ordinary sentences, so it needs "more", "nothing" or your mail.
    r"|non (?:desideriamo|vogliamo) (?:pi[uù] (?:ricevere|essere contattat[ei])"
    r"|essere contattat[ei]|ricevere (?:pi[uù]|altr[eai]|ulteriori|alcun\w*|nessun\w*|nulla|niente"
    r"|(?:le )?(?:vostr|quest)\w+ (?:e-?mail|mail|messagg|comunicazion|offert)))"
    r"|(?:rimuover|toglier|cancellar|disiscriver)(?:mi|ci) d\w+(?:['\u2019]\s*| )(?:\w+ ){0,2}"
    r"(?:list|mailing|elenc|newsletter|rubric|database|contatt|indirizz)"
    r"|remove us from (?!the (?:waiting|guest))(?:\w+ ){0,3}(?:\w*list|mailing|database|newsletter"
    r"|contacts|records|crm|system|e-?mail)|remove us(?=\s*(?:[.!,;]|$))|unsubscribe us"
    r"|don['\u2019]t (?:contact|email|write to) us|stop writing to (?:me|us)"
    r"|ne nous (?:contactez|[ée]crivez) plus|ne (?:souhaitons|voulons) plus recevoir"
    r"|(?:elim[ií]n(?:en|e|ad)|b[oó]rr(?:en|e|ad))nos de|(?:d[ae]r|den|de|dad)nos de baja"
    r"|no nos (?:contacte[ns]?|escrib[ao]n?) m[aá]s"
    r"|no (?:deseamos|queremos) recibir (?:m[aá]s\b|nada|ning[uú]n\w*|otr[oa]s"
    r"|(?:sus|vuestr[oa]s|est[oa]s) (?:correo|e-?mail|mensaj|ofert))"
    r"|remov(?:a|am)-nos|n[aã]o nos (?:contate|contactem?|escrevam?) mais"
    r"|n[aã]o (?:queremos|desejamos) (?:mais receber|receber (?:mais\b|nada|nenhum\w*|outr[oa]s"
    r"|(?:os |as )?(?:seus|suas|vossos|vossas|est[ea]s|ess[ea]s) (?:e-?mail|mensage|propost"
    r"|ofert)))|entfernen sie uns"
    r")"
    r"|^[^\w\n]*(?:please\s+)?(?:unsubscribe|stop)\W*$",
    re.I | re.M,
)
MONTHS = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
    r"|gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|dicembre"
    r"|janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|octobre|novembre"
    r"|d[ée]cembre|januar|februar|märz|juni|juli|oktober|dezember"
    r"|enero|febrero|abril|mayo|junio|julio|septiembre|octubre|noviembre|diciembre"
    r"|janeiro|fevereiro|março|maio|junho|julho|setembro|outubro|novembro|dezembro)\b"
)
# A stop has a limit only when the limit follows it at once: "do not contact me by phone", "stop
# sending me PDFs", "do not write to us before June". A phone or a date elsewhere in the text, such
# as "as I said on the phone" or opening hours in a signature, limits nothing.
STOP_LIMIT = re.compile(
    r"(?:\s+(?:me|us|mi|ci|again|any ?more|pi[uù]|plus|m[aá]s|mais|mehr|mich|uns"
    r"|essere contattat\w))*\s+(?:(?:(?:by|over the|on the|via) (?:tele)?phone"
    r"|(?:per|al|via) telefono|telefonicamente"
    r"|(?:par|au) t[ée]l[ée]phone|por tel[ée]fon[oe]|telefonisch|per telefon)\b(?!\s*[:+(\d])"
    r"|(?:the |your |these )?(?:pdfs?|attachments?|allegati)\b"
    r"|(?:before|until|till|prima d\w+|fino a\w*|avant|jusqu\S*|antes d\w+|hasta|at[ée]|vor|bis)"
    r"\s+(?:[\w.]+\s+){0,3}(?:\d{1,2}[./]\d|" + MONTHS + r")"
    # An hour counts only on the same line: a signature can start with opening hours.
    r"|(?<=[ \t])(?:before|until|till|prima delle|fino alle|avant|antes de las|vor|bis) \d{1,2}\b)",
    re.I,
)
# Words after the limit, or a sentence elsewhere, that make the stop a full one.
WRITING = (
    r"(?:mail|correo|mess?a[gj]|nachricht|writ|scriv|[ée]cri[rtv]|schreib|escrib|escrev|disturb)"
)
STOP_EVERYTHING = re.compile(
    WRITING + r"|\bany(?!\s*more)|\bever\b"
    r"|\b(?:or|nor|and|o|e|né|ou|oder|und|et|y|ni)\b",
    re.I,
)
NO_WORD = re.compile(
    r"\b(?:no|not|never|stop|non|nessun\w*|niente|basta|ne|pas|nicht|nie|kein\w*|n[aã]o|ni|sin"
    r"|neanche|nemmeno|neppure|tampoco|neither|nor)\b|n['\u2019]t\b",
    re.I,
)
WRITING_WORD = re.compile(WRITING, re.I)
LEAVE_ALONE = re.compile(r"\bleave (?:me|us) alone\b", re.I)
# "Only" guard: "not interested only in X, we also want Y" asks for more, it does not refuse.
REFUSAL = re.compile(
    r"\b(non siamo interessat[ie]|non sono interessat[oa]|non ci interessa|non fa per noi"
    r"|not interested)\b(?!\s+(?:solo|soltanto|unicamente|esclusivamente|only|just)\b)"
)
# Strict on purpose: a human reply mistaken for an automatic one would let a follow-up go out.
AUTO_REPLY_SUBJECT = re.compile(
    r"\b(fuori ufficio|risposta automatica|out of (?:the )?office|automatic reply|auto[- ]?reply"
    r"|autoreply|r[ée]ponse automatique|absent(?:e)? du bureau|respuesta autom[aá]tica"
    r"|fuera de la oficina|resposta autom[aá]tica|fora do escrit[oó]rio|abwesenheitsnotiz"
    r"|automatische antwort)\b",
    re.I,
)
AUTO_REPLY_BODY = re.compile(
    r"\b(messaggio (?:generato )?automatico|risposta automatica|automatic reply"
    r"|this is an automated"
    r"|auto-?generated|r[ée]ponse automatique|message automatique|respuesta autom[aá]tica"
    r"|mensaje autom[aá]tico|resposta autom[aá]tica|mensagem autom[aá]tica|automatische antwort"
    r"|automatisch generiert)",
    re.I,
)
# Whoever answers an automatic reply writes "Re: Automatic reply": the subject is theirs.
REPLY_PREFIX = re.compile(r"^(?:re|fw|fwd|aw|sv|r):", re.I)
ADMIN_SUBJECT = re.compile(r"\b(fattura|invoice|pagamento|payment|scadenza pagamento)\b")
NON_COMMERCIAL = re.compile(
    r"\b(newsletter|otp|verification code|codice di verifica|security alert|avviso di sicurezza)\b"
)
BOUNCE_SENDER = re.compile(r"mailer-daemon|postmaster")
BOUNCE_SUBJECT = re.compile(r"undeliver|delivery (?:status|failure)|mancata consegna")
DSN_STATUS = re.compile(r"^Status:[ \t]*([45]\.\d{1,3}\.\d{1,3})\b", re.I | re.M)
DSN_RECIPIENT = re.compile(
    r"^(?:Final|Original)-Recipient:\s*rfc822;\s*([^\s<>]+@[^\s<>]+)", re.I | re.M
)
# The current text ends where the quoted conversation starts.
QUOTE_START = re.compile(r"\s*(On .+wrote:|Il .+ha scritto:|Da:|From:|[-_]{3,})", re.I)
# Other languages, Dutch too, and long headers that a mail client wrapped. The long ones carry a
# date and end with a colon; looking for both first keeps the slow search away from ordinary lines.
QUOTE_HEADER = re.compile(
    r"(?:(?:Da|From|Von|De|Van) ?:.*|(?=.*\d)(?=.*:\s*$)"
    r"(?:On .+ wrote|Il .+ ha scritto|Am .+ schrieb(?: .+)?|Le .+ a [ée]crit"
    r"|El .+ escribi[óo]|Em .+ escreveu|Op .+ schreef(?: .+)?)\s*:\s*)",
    re.I,
)
QUOTE_HEADER_LINES = 3
MAX_HEADER = 500
# A mail client may have broken a quoted line this long, or an unfinished one of half the length.
WRAPPED_LINE = 60
# The other lines of a header that starts with "From:".
QUOTE_FIELD = re.compile(
    r"\s*(?:sent|date|to|cc|subject|inviato|data|a|oggetto|gesendet|datum|an|betreff|envoy[ée]"
    r"|[àa]|objet|enviad[oa]|fecha|para|as+unto|verzonden|aan|onderwerp) ?:",
    re.I,
)
STATUS_SHAPE = re.compile(r"\d\.\d{1,3}\.\d{1,3}")


@dataclass(frozen=True)
class DeliveryStatus:
    recipient: EmailAddress
    status: str  # RFC 3464 status such as 5.1.1

    def __post_init__(self) -> None:
        if not STATUS_SHAPE.fullmatch(self.status):
            raise ValueError(f"invalid delivery status {self.status!r}")


@dataclass(frozen=True)
class IngestMessage:
    id: MessageId
    direction: Direction
    sender: EmailAddress
    to: tuple[EmailAddress, ...]
    subject: str
    at: datetime
    cc: tuple[EmailAddress, ...] = ()
    thread_id: ThreadId | None = None
    body: str = ""
    in_reply_to: str | None = None
    references: tuple[str, ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    delivery_status: tuple[DeliveryStatus, ...] = ()
    is_delivery_report: bool = False
    # The adapter could not verify the text: `body` is empty and a person reads the mailbox.
    body_unverified: bool = field(default=False, metadata={"omit_empty": True})
    # The reader could not read this message whole for an hour while it read others. Only
    # its sender is known: it holds every prospect of that address and company for a person.
    set_aside: bool = field(default=False, metadata={"omit_empty": True})
    # Mail addressed to its own sender alone carried a Bcc, so it reached someone else. Set only
    # for that shape, so rescans of every other message keep their command fingerprint.
    blind_copied: bool = field(default=False, metadata={"omit_empty": True})

    def __post_init__(self) -> None:
        if self.body_unverified and self.body:
            raise ValueError("an unverified message carries no body")
        if self.set_aside and (
            self.direction is not Direction.INBOUND
            or self.body
            or self.subject
            or self.to
            or self.cc
            or self.thread_id
            or self.in_reply_to
            or self.references
            or self.headers
            or self.delivery_status
            or self.is_delivery_report
        ):
            raise ValueError("a message set aside carries only its sender")

    def header(self, name: str) -> str | None:
        found = [value for key, value in self.headers.items() if key.lower() == name.lower()]
        return found[0].strip().lower() if found else None


def _quote_header(lines: list[str]) -> int:
    """How many lines the quote header at the start of `lines` takes; 0 when there is none."""
    if not lines[0].strip():
        return 0
    if QUOTE_START.match(lines[0]):
        return 1
    for size in range(1, QUOTE_HEADER_LINES + 1):
        header = " ".join(lines[:size])
        if len(header) <= MAX_HEADER and QUOTE_HEADER.fullmatch(header.lstrip()):
            return size
    return 0


class _Split(NamedTuple):
    written: str  # what the sender wrote now
    sure: str  # the same without lines that may be the broken end of a quoted line
    below: str  # the text below a quote header that has no ">" marks


def _split_quote(body: str) -> _Split:
    """Separate the sender's words from the quoted conversation.

    When the quote has ">" marks, the text below it is an answer like the text above it.
    Without marks, nothing shows where the quote ends. A mail client can also wrap a long
    quoted line and leave its end without a mark.
    """
    written, sure = [], []
    broken = blank = False
    lines = body.splitlines()
    at = 0
    while at < len(lines):
        if size := _quote_header(lines[at : at + QUOTE_HEADER_LINES]):
            # These headers always ended the text. Our own closing line below them can look like
            # a stop, so they stay as they are.
            certain = QUOTE_START.match(lines[at])
            below = at = at + size
            while at < len(lines) and (not lines[at].strip() or QUOTE_FIELD.match(lines[at])):
                at += 1
            if at == len(lines) or not lines[at].lstrip().startswith(">"):
                rest = "" if certain else "\n".join(lines[below:])
                return _Split("\n".join(written), "\n".join(sure), rest)
        line = lines[at]
        at += 1
        text = line.strip()
        if text.startswith(">"):
            finished = text.endswith((".", "!", "?", ":"))
            broken = len(text) > (WRAPPED_LINE if finished else WRAPPED_LINE / 2)
            continue
        if not text and blank:
            continue  # one blank line says as much as many, and is faster to search
        blank = not text
        broken = broken and not blank
        written.append(line)
        sure.append("" if broken else line)
    return _Split("\n".join(written), "\n".join(sure), "")


def current_text(body: str) -> str:
    """The text the sender wrote now: quoted lines and the quoted conversation are dropped."""
    return _split_quote(body).written


def evidence_text(body: str) -> str:
    """Exclude possible continuations of wrapped quotes as well as marked history."""
    return _split_quote(body).sure


def _request_text(message: IngestMessage) -> str:
    # A new subject can itself be the request. Ignore inherited conversation titles.
    body = evidence_text(message.body)
    if REPLY_PREFIX.match(message.subject.strip()):
        return body
    return message.subject + "\n" + body


def erasure_request(text: str) -> str | None:
    read, denied = 0, False
    for match in ERASURE.finditer(text):
        # An earlier request in the same clause was denied, and its denial still holds.
        *ended, clause = re.split(r"[.!?;:,\n]", text[read : match.start()])
        denied = (denied and not ended) or bool(ERASURE_DENIED.search(clause))
        if not denied:
            return match.group()
        read = match.start()
    return None


def _refuses_mail(text: str) -> bool:
    """A word like "no" and, later in the same clause, a word about writing."""
    for clause in re.split(r"[.!?;\n]", text):
        no = NO_WORD.search(clause)
        if no and WRITING_WORD.search(clause, no.end()):
            return True
    return bool(LEAVE_ALONE.search(text))


def _stop_is_limited(text: str) -> bool:
    """Every stop in the text has a limit, so a person must read what it leaves open."""
    if _refuses_mail(text) or REFUSAL.search(text) or STOP_WITHOUT_QUESTION.search(text):
        return False
    limits = [STOP_LIMIT.match(text, stop.end()) for stop in OPT_OUT.finditer(text)]
    if not all(limits):
        return False
    # What follows a limit, up to the next one: the text after that is the next one's to read.
    ends = [*sorted(limit.end() for limit in limits if limit), len(text)]
    tails = (re.split(r"[.!?;]|\n\s*\n", text[a:b], maxsplit=1)[0] for a, b in pairwise(ends))
    return bool(limits) and not any(STOP_EVERYTHING.search(tail) for tail in tails)


def _is_auto_reply(message: IngestMessage, subject: str, text: str) -> bool:
    return (
        (message.header("Auto-Submitted") or "").startswith("auto-replied")
        or bool(message.header("X-Autoreply"))
        or message.header("Precedence") == "auto_reply"
        or bool(AUTO_REPLY_SUBJECT.search(subject) and not REPLY_PREFIX.match(subject.strip()))
        or bool(AUTO_REPLY_BODY.search(text[:300]))
    )


def _delivery_blocks(body: str) -> tuple[DeliveryStatus, ...]:
    statuses = []
    for block in re.split(r"\r?\n[ \t]*\r?\n", body):
        status = DSN_STATUS.search(block)
        recipient = DSN_RECIPIENT.search(block)
        if status and recipient:
            try:
                statuses.append(DeliveryStatus(EmailAddress(recipient[1]), status[1]))
            except ValueError:
                continue
    return tuple(statuses)


def _category(message: IngestMessage) -> tuple[Category, str, tuple[EmailAddress, ...]]:
    """The source's rule order; the first rule that matches decides."""
    if message.direction is Direction.OUTBOUND:
        return Category.OUTBOUND, "sent from one of our addresses", message.to
    sender = (message.sender,)
    subject = message.subject.lower()
    # DSNs can also carry Auto-Submitted. Keep each status with its own recipient.
    report = message.is_delivery_report or BOUNCE_SENDER.search(message.sender)
    possible = report or BOUNCE_SUBJECT.search(subject)
    statuses = message.delivery_status or (_delivery_blocks(message.body) if possible else ())
    for prefix, category in (("5.", Category.HARD_BOUNCE), ("4.", Category.SOFT_BOUNCE)):
        failed = tuple(s.recipient for s in statuses if s.status.startswith(prefix))
        if failed:
            return category, f"delivery status {prefix}x for the failed recipient", failed
    if possible and (report or not OPT_OUT.search(_request_text(message))):
        return (
            Category.NEEDS_REVIEW,
            "possible bounce without a failed recipient and status",
            sender,
        )
    text = _request_text(message).lower()
    written, _, below = _split_quote(message.body.lower())
    if _stop_is_limited(text):
        return Category.NEEDS_REVIEW, "a request to stop that has a limit", sender
    if (
        OPT_OUT.search(text)
        or re.search(r"^\s*(?:please\s+)?unsubscribe[.!](?:\s|$)", text, re.M)
        or ("?" not in written and STOP_WITHOUT_QUESTION.search(text))
    ):
        return Category.OPT_OUT, "explicit request not to be contacted in the current text", sender
    if _is_auto_reply(message, subject, text) and not erasure_request(text):
        if not message.body.strip():
            # Only a header or a subject says it is automatic. A person may be behind it.
            return Category.NEEDS_REVIEW, "an automatic reply without text", sender
        if REFUSAL.search(text):
            # Nobody wrote it, so it blocks nobody. Someone may have, so nothing goes out unread.
            return Category.NEEDS_REVIEW, "a refusal in an automatic reply", sender
        return Category.AUTO_REPLY, "automatic reply header or wording; not a person", sender
    if REFUSAL.search(text):
        if re.search(r"\?(?!\S)", written):  # not the "?" inside a link
            return Category.NEEDS_REVIEW, "a refusal beside a question", sender
        return Category.REFUSAL, "explicit refusal in the current text", sender
    if any(
        OPT_OUT.search(part) or erasure_request(part) for part in (written, below)
    ) or REFUSAL.search(written):
        # The sender's request or our own quoted words: the mail does not say which.
        return Category.NEEDS_REVIEW, "a possible request to stop in the quoted text", sender
    if "\ufffd" in text + written:
        return Category.NEEDS_REVIEW, "some characters of the text are lost", sender
    # Someone who answers us writes to us, whatever the subject says.
    linked = message.in_reply_to or message.references
    if not linked and ADMIN_SUBJECT.search(subject):
        return Category.ADMIN, "administrative subject", sender
    if not linked and NON_COMMERCIAL.search(subject + "\n" + text[:300]):
        return Category.NON_COMMERCIAL, "newsletter, code or security notice", sender
    if (text + written).strip() and linked:
        return Category.REPLY, "inbound message linked to a conversation", sender
    return Category.NEEDS_REVIEW, "not enough to classify automatically", sender


UNVERIFIED = "the text or a repeated header could not be verified: read it in the mailbox"
SET_ASIDE = "set aside after an hour unreadable: read it in the mailbox"


def classify(message: IngestMessage) -> Classification:
    if message.set_aside:
        return Classification(message.id, Category.NEEDS_REVIEW, SET_ASIDE, (message.sender,))
    if message.body_unverified and message.direction is Direction.INBOUND:
        # A cut text proves neither a stop nor its absence. The review halts only this sequence.
        return Classification(message.id, Category.NEEDS_REVIEW, UNVERIFIED, (message.sender,))
    category, evidence, subjects = _category(message)
    if category.is_human and not (
        message.is_delivery_report or BOUNCE_SENDER.search(message.sender)
    ):
        request = erasure_request(_request_text(message))
        if request:
            return Classification(
                message.id, Category.OPT_OUT, "erasure request", subjects, erasure_request=request
            )
    return Classification(message.id, category, evidence, subjects)


def _referred(message: IngestMessage, category: Category) -> tuple[EmailAddress, ...]:
    if (
        message.direction != Direction.INBOUND
        or message.is_delivery_report
        or message.delivery_status
        or BOUNCE_SENDER.search(message.sender)
        or category not in (Category.REPLY, Category.AUTO_REPLY, Category.NON_COMMERCIAL)
    ):
        return ()
    text = current_text(message.body)
    request = (message.subject + "\n" + text).lower()
    if (
        REFUSAL.search(request)
        or OPT_OUT.search(request)
        or erasure_request(request)
        or STOP_WITHOUT_QUESTION.search(request)
        or _refuses_mail(request)
    ):
        return ()
    addresses = re.findall(
        r"(?<![\w.+@%-])[a-z0-9_.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+(?![\w@-]|\.\w)", text, re.I
    )
    return tuple(
        sorted({*map(EmailAddress, addresses), *message.to, *message.cc} - {message.sender})
    )


def _linked(
    state: CrmState, message: IngestMessage, subjects: tuple[EmailAddress, ...]
) -> set[ProspectId]:
    linked = set().union(*(prospects_of(state, address) for address in subjects))
    references = {*message.references, message.in_reply_to} - {None}
    for ref in references:
        if ref in state.messages:
            linked.update(state.messages[ref].prospect_ids)
    if message.thread_id is not None:
        linked |= {o.prospect_id for o in state.outbox.values() if o.thread_id == message.thread_id}
        linked |= {
            prospect_id
            for earlier in state.messages.values()
            if earlier.thread_id == message.thread_id
            for prospect_id in earlier.prospect_ids
        }
    return linked


def _soft_bounced_before(state: CrmState, classification: Classification) -> bool:
    return any(
        other.message_id != classification.message_id
        and other.category is Category.SOFT_BOUNCE
        and set(other.subjects) & set(classification.subjects)
        for other in state.classifications.values()
    )


def halts_sequence(state: CrmState, classification: Classification) -> bool:
    """A soft bounce halts the sequence only the second time for the same address."""
    if classification.message_id in state.reviewed:
        return False
    if classification.category is Category.SOFT_BOUNCE:
        return _soft_bounced_before(state, classification)
    return classification.category.halts_sequence


def bounced(state: CrmState, address: EmailAddress) -> bool:
    """One permanent failure or two temporary ones ended the sequence to this address."""
    return any(
        address in item.subjects and halts_sequence(state, item)
        for item in state.classifications.values()
        if item.category in (Category.HARD_BOUNCE, Category.SOFT_BOUNCE)
    )


def sequence_halt(state: CrmState, prospect_id: ProspectId) -> Classification | None:
    """The latest inbound classification linked to the prospect that halts its sequence.
    The bounce of an address that left the record says nothing about the new one."""
    prospect = state.prospects.get(prospect_id)
    current = {contact.email for contact in prospect.contacts} if prospect else set()
    linked = sorted(
        (m for m in state.messages.values() if prospect_id in m.prospect_ids),
        key=lambda m: (m.at, m.id),
    )
    halting = [
        state.classifications[m.id]
        for m in linked
        if m.direction is Direction.INBOUND and halts_sequence(state, state.classifications[m.id])
    ]
    halting = [
        item
        for item in halting
        if item.category not in (Category.HARD_BOUNCE, Category.SOFT_BOUNCE)
        or not current.isdisjoint(item.subjects)
    ]
    return halting[-1] if halting else None


def _result(classification: Classification, message: Message) -> JsonObject:
    encoded = encode(classification)
    assert isinstance(encoded, dict)
    return encoded | {"prospectIds": [str(p) for p in message.prospect_ids]}


def recorded(result: JsonObject) -> Classification | None:
    """The classification a past ingest returned. A replay keeps it when the rules change."""
    try:
        return decode(Classification, {k: v for k, v in result.items() if k != "prospectIds"})
    except ValueError:
        return None


CONFIRMED = "confirmed as a reply: "


def confirm(crm: CrmState, message: Message, evidence: str) -> CrmState:
    """Store a person's reading of a message: a human reply from its linked prospect."""
    linked = set(message.prospect_ids)
    item = Classification(message.id, Category.REPLY, CONFIRMED + evidence, (message.sender,))
    crm = dataclasses.replace(
        crm,
        messages={**crm.messages, message.id: message},
        classifications={**crm.classifications, message.id: item},
    )
    return _mark_replied(_stop_steps(crm, linked), linked)


def _stop_steps(crm: CrmState, linked: set[ProspectId]) -> CrmState:
    return stop_ready(
        crm, lambda o: o.prospect_id in linked and isinstance(o.purpose, SequenceStep)
    )


def ingest_message(
    crm: CrmState,
    payload: IngestMessage,
    at: datetime,
    recorded: Classification | None = None,
    *,
    unlinked: bool = False,
) -> tuple[CrmState, JsonObject]:
    """`unlinked`: the message concerns no prospect, whatever its thread or addresses say."""
    classification = recorded or classify(payload)
    if recorded is None and crm.operations:
        boxes = crm.operations.profile.mailboxes
        external = set(_referred(payload, classification.category)) - {
            boxes.owner,
            boxes.send,
            *boxes.read_only,
        }
        classification = dataclasses.replace(classification, referred=tuple(sorted(external)))
    stored = crm.messages.get(payload.id)
    if stored is not None:
        # The same mailbox message seen again under another command id changes nothing.
        known = crm.classifications.get(payload.id)
        if known:
            classification = dataclasses.replace(classification, referred=known.referred)
        confirmed = known is not None and known.evidence.startswith(CONFIRMED)
        if stored.sender != payload.sender or (known != classification and not confirmed):
            raise CommandRejected(f"conflicting message for id {payload.id}")
        return crm, _result(classification, stored)
    category = classification.category
    linked = set() if unlinked else _linked(crm, payload, classification.subjects)
    halts = payload.direction is Direction.INBOUND and halts_sequence(crm, classification)
    message = Message(
        id=payload.id,
        direction=payload.direction,
        sender=payload.sender,
        to=payload.to,
        subject=payload.subject,
        at=payload.at,
        cc=payload.cc,
        thread_id=payload.thread_id,
        prospect_ids=tuple(sorted(linked)),
        received_at=at,
    )
    crm = dataclasses.replace(
        crm,
        messages={**crm.messages, message.id: message},
        classifications={**crm.classifications, message.id: classification},
    )
    if category.blocks is not None:
        for address in classification.subjects:
            crm = suppress(crm, address, category.blocks, str(message.id), at, message.id)
    if classification.erasure_request is not None:
        crm, _ = open_erasure_task(
            crm,
            payload.sender,
            linked,
            classification.erasure_request,
            at,
            message.id,
        )
    if category is Category.SOFT_BOUNCE:
        # The first soft bounce cancels only what is ready for that address; the sequence retries.
        bounced = set(classification.subjects)
        crm = stop_ready(crm, lambda outreach: outreach.to in bounced)
    if halts:
        crm = _stop_steps(crm, linked)
    if category is Category.REPLY:
        crm = _mark_replied(crm, linked)
    return crm, _result(classification, message)


def _mark_replied(crm: CrmState, linked: set[ProspectId]) -> CrmState:
    replied = {
        prospect.id: dataclasses.replace(prospect, stage=Stage.REPLIED)
        for prospect in crm.prospects.values()
        if prospect.id in linked and prospect.stage in (Stage.TO_CONTACT, Stage.CONTACTED)
    }
    return dataclasses.replace(crm, prospects={**crm.prospects, **replied})
