"""Value folding: the only notion of "the same value typed carelessly" in verify/.

A fold maps a user-typed literal and a stored value to one key by removing the
differences a user cannot be expected to reproduce: case, Unicode accents,
surrounding and repeated whitespace, and the apostrophe/quote characters that word
processors and phone keyboards substitute.

``fold('Holy') == fold('Holý')`` and ``fold('germany') == fold('Germany')``.
"""
from __future__ import annotations

import re
import unicodedata

# Characters a keyboard, a phone or a word processor swaps for a straight quote.
_APOSTROPHES = {
    "‘": "'", "’": "'", "‛": "'", "′": "'", "´": "'",
    "`": "'", "ʼ": "'", "‹": "'", "›": "'",
}
_WHITESPACE = re.compile(r"\s+")

_NUMBER_LIKE = re.compile(r"[-+]?\d+(?:[.,]\d+)?%?")
_DATE_LIKE = re.compile(
    r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?(?:[ T].*)?"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}(?:[ T].*)?"
)


def fold(value: object) -> str:
    """Return the comparison key of a value (never raises)."""
    text = "" if value is None else str(value)
    text = "".join(_APOSTROPHES.get(ch, ch) for ch in text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = _WHITESPACE.sub(" ", text).strip()
    return text.casefold()


def is_number_or_date_text(value: str) -> bool:
    """True for a literal that is a number or a date, which is never value-repaired.

    The check runs on the literal's *value*, never on raw SQL.
    """
    text = (value or "").strip()
    if not text:
        return True
    return bool(_NUMBER_LIKE.fullmatch(text) or _DATE_LIKE.fullmatch(text))
