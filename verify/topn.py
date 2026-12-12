"""Top-N and ordering check.

"Which 5 wards treated the most people" came back with ten rows. When the question names
a row count, the outermost query must carry that ``LIMIT``; when it asks for a superlative,
the outermost query must be ordered. The count is read from the question conservatively:
no number, no action — and an explicit limit the model chose is never overwritten, only
reported.

The regular expressions here run on the *question*, never on SQL.
"""
from __future__ import annotations

import re

from sqlglot import exp

from verify.models import LIMIT, Repair

_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
    "twenty": 20,
}
_NUM = r"(\d{1,3}|" + "|".join(_WORDS) + r")"

_SUPERLATIVES = (
    "most", "least", "highest", "lowest", "largest", "smallest", "biggest", "best",
    "worst", "busiest", "longest", "shortest", "cheapest", "greatest", "maximum",
    "minimum", "max", "min", "top", "bottom", "leading", "fewest",
)

_PATTERNS = (
    re.compile(r"\b(?:top|first|bottom|last)\s+" + _NUM + r"\b", re.I),
    re.compile(r"\b" + _NUM + r"\s+(?:" + "|".join(_SUPERLATIVES) + r")\b", re.I),
    re.compile(r"\b(?:which|what|list|show|name|return|find|display|give\s+me|"
               r"give)\s+(?:the\s+|me\s+the\s+|us\s+the\s+)?" + _NUM + r"\b", re.I),
)
_SUPERLATIVE_RE = re.compile(r"\b(?:" + "|".join(_SUPERLATIVES) + r")\b", re.I)


def wanted_row_count(question: str) -> int | None:
    """Row count the question asks for, or None when it does not ask for one."""
    if not question:
        return None
    for pattern in _PATTERNS:
        match = pattern.search(question)
        if not match:
            continue
        token = match.group(1)
        if token.isdigit():
            if len(token) >= 4:
                continue                      # a year or an id, not a row count
            value = int(token)
        else:
            value = _WORDS[token.lower()]
        if 1 <= value <= 1000:
            return value
    return None


def asks_for_superlative(question: str) -> bool:
    return bool(question) and bool(_SUPERLATIVE_RE.search(question))


def outer_limit(root: exp.Expression) -> int | None:
    """Row count of the outermost LIMIT / FETCH FIRST when it is a plain integer."""
    node = root.args.get("limit")
    if node is None:
        return None
    options = node.args.get("limit_options")
    if options is not None and options.args.get("percent"):
        return None
    count = node.args.get("count") if isinstance(node, exp.Fetch) else node.expression
    if isinstance(count, exp.Literal) and not count.is_string:
        try:
            return int(count.this)
        except (TypeError, ValueError):
            return None
    return None


def check_top_n(root: exp.Expression, question: str, *,
                add_missing_limit: bool = True) -> tuple[list[Repair], list[str], bool]:
    """Check LIMIT and ORDER BY of the outermost query against the question.

    Returns ``(repairs, problems, changed)``.
    """
    repairs: list[Repair] = []
    problems: list[str] = []
    changed = False
    if not isinstance(root, exp.Query):
        return repairs, problems, changed

    wanted = wanted_row_count(question)
    if wanted is not None:
        has_limit = root.args.get("limit") is not None
        current = outer_limit(root)
        if not has_limit:
            if add_missing_limit:
                try:
                    root.limit(wanted, copy=False)
                    changed = True
                    repairs.append(Repair(
                        kind=LIMIT, before="(no LIMIT)", after=f"LIMIT {wanted}",
                        note=f"the question asks for {wanted} rows"))
                except Exception:                 # noqa: BLE001 - never fail the query
                    problems.append(
                        f"the question asks for {wanted} rows but no LIMIT could be added")
            else:
                problems.append(
                    f"the question asks for {wanted} rows and the query has no LIMIT")
        elif current is None:
            problems.append(
                f"the question asks for {wanted} rows; the query's LIMIT is not a "
                "plain number, so it was left alone")
        elif current != wanted:
            problems.append(
                f"the question asks for {wanted} rows but the query limits to "
                f"{current}; the explicit limit was left alone")

    if asks_for_superlative(question) and root.args.get("order") is None:
        problems.append(
            "the question asks for a superlative (most/least/highest/...) but the "
            "outermost query has no ORDER BY, so which rows come back is arbitrary")
    return repairs, problems, changed
