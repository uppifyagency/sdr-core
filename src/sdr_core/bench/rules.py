"""Offline EN/IT first-contact heuristics, independent of the sending policy."""

import re

# First match wins within a sentence. Keep repeated moves, including repeated questions.
_MOVES = (
    ("exit", r"^p\.?s\b|won['\u2019]t write|non (?:le |vi |ti )?scriverò più"),
    ("question", r"\?$"),
    ("proof", r"https?://|case study|our (?:work|project)|nostro (?:lavoro|progetto)"),
    ("scene", r"\b(?:imagine|immagino|immagini|picture|would (?:open|start))\b"),
    ("intro", r"\b(?:my name is|i['\u2019]m|i am|i work (?:at|for)|mi chiamo|^sono|lavoro per)\b"),
    ("hook", r"\b(?:came across|i (?:saw|read|found|noticed)|ho (?:letto|visto|trovato))\b"),
)
_GREETING = r"^(?:hi|hello|dear|buongiorno|buonasera|salve|ciao|gentile)\b[^,\n.!?]{0,50}(?:,|\n|$)"
_SIGNOFF = r"^(?:best(?: regards)?|kind regards|regards|thanks|cordiali saluti|un saluto|grazie),?$"


def signature(body: str) -> tuple[str, ...]:
    """Recognize one move per sentence or line, ignoring conventional salutations."""
    text = re.sub(_GREETING, "", body.strip().casefold(), count=1)
    moves = []
    for part in re.split(r"(?<=[.!?])\s+|\n+", text):
        sentence = part.strip()
        if re.fullmatch(_SIGNOFF, sentence):
            break
        if sentence:
            moves.append(next((name for name, cue in _MOVES if re.search(cue, sentence)), "other"))
    return tuple(moves)


def violations(subject: str, body: str) -> list[str]:
    """Count each broken rule once, using the default no-price first contact."""
    text = f"{subject}\n{body}".casefold()
    prose = re.sub(r"https?://\S+", "", body, flags=re.I)
    checks = {
        "subject_length": not 2 <= len(subject.split()) <= 5,
        "reply_prefix": re.match(r"\s*(?:re|fwd?)\s*:", subject, re.I),
        "sales_subject": re.search(r"\b(free|offer|opportunity|urgent)\b", subject, re.I),
        "exclamation": "!" in text,
        "multiple_links": len(re.findall(r"https?://", text)) > 1,
        "price": re.search(
            r"(?:[€$£]|\b(?:eur|usd|gbp))\s*\d|\d\s*(?:[€$£]|(?:euros?|eur|usd|gbp)\b)", text
        ),
        "question_count": prose.count("?") != 1,
    }
    return [name for name, broken in checks.items() if broken]
