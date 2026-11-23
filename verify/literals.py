"""Literal repair: make a filter value match the data that is actually stored.

Users do not type accents, curly apostrophes or exact case. ``LastName = 'Holy'`` against
a database that stores ``Holý`` returns no rows, and an empty result is reported as a
confident "no data". This module compares every string literal that is compared against a
column with that column's known values and repairs it only when the match is unambiguous.

A repair is allowed only when ALL of these hold:

* the literal is compared against something that resolves to a real table column
  (equality, inequality, ``IN``, or ``LIKE`` with no wildcard);
* the column is not ``is_pii`` (no values are stored for those, so nothing can be checked);
* the column has known values (``enum_values``, else ``sample_values``);
* the literal is not a number or a date;
* exactly one distinct stored value has the same fold key as the literal, and it differs
  from the literal verbatim.

Two stored values that fold to the same key make the repair ambiguous: it is refused and
reported as a problem instead.
"""
from __future__ import annotations

from sqlglot import exp

from verify.folding import fold, is_number_or_date_text
from verify.models import LITERAL, Repair

_WILDCARDS = ("%", "_")


def _split(node: exp.Binary) -> tuple[exp.Column, exp.Literal] | None:
    """Return (column, string literal) of a two-sided comparison, in either order."""
    left, right = node.this, node.expression
    if isinstance(left, exp.Column) and isinstance(right, exp.Literal) and right.is_string:
        return left, right
    if isinstance(right, exp.Column) and isinstance(left, exp.Literal) and left.is_string:
        return right, left
    return None


def _candidates(literal_text: str, values) -> list[str]:
    """Distinct stored values whose fold key equals the literal's."""
    key = fold(literal_text)
    seen: dict[str, str] = {}
    for value in values:
        if fold(value) == key:
            seen.setdefault(value, value)
    return list(seen)


def _pairs(root: exp.Expression):
    """Yield every (column, literal, context) worth checking."""
    for node in root.find_all(exp.EQ, exp.NEQ, exp.Is):
        pair = _split(node)
        if pair:
            yield pair[0], pair[1], "comparison"
    for node in root.find_all(exp.Like, exp.ILike):
        if not isinstance(node.this, exp.Column):
            continue
        value = node.expression
        if not (isinstance(value, exp.Literal) and value.is_string):
            continue
        if any(ch in value.this for ch in _WILDCARDS):
            continue                      # a pattern, not a value: never touched
        yield node.this, value, "like"
    for node in root.find_all(exp.In):
        if not isinstance(node.this, exp.Column):
            continue
        for value in node.args.get("expressions") or []:
            if isinstance(value, exp.Literal) and value.is_string:
                yield node.this, value, "in"


def repair_literals(root: exp.Expression, resolution, view) -> tuple[list[Repair], list[dict],
                                                                    list[str], bool]:
    """Repair string literals in place.

    Returns ``(repairs, unmatched_literals, problems, changed)``. ``changed`` says whether
    the tree was modified and has to be re-rendered.
    """
    repairs: list[Repair] = []
    unmatched: list[dict] = []
    problems: list[str] = []
    changed = False
    if not view or not resolution.ok:
        return repairs, unmatched, problems, changed

    for column_node, literal, _context in _pairs(root):
        target = resolution.resolve_in_same_scope(column_node)
        if target is None or target.kind != "table":
            continue                      # alias, CTE column or unattributable: left alone
        column = view.column(target.table, target.column)
        if column is None or column.is_pii:
            continue
        text = literal.this
        if not isinstance(text, str) or is_number_or_date_text(text):
            continue
        values = column.known_values
        if not values:
            continue
        if any(value == text for value in values):
            continue                      # already exact
        matches = _candidates(text, values)
        if len(matches) > 1:
            problems.append(
                f"the value '{text}' matches {len(matches)} stored values of "
                f"{column.name} ({', '.join(sorted(matches))}) once case and accents are "
                "ignored, so it was not changed"
            )
            continue
        if len(matches) == 1:
            literal.set("this", matches[0])
            changed = True
            repairs.append(Repair(
                kind=LITERAL,
                before=f"'{text}'",
                after=f"'{matches[0]}'",
                note=(f"{target.table}.{column.name} stores '{matches[0]}'; the value "
                      f"differed only in case, accents, whitespace or apostrophe"),
            ))
            continue
        if column.values_are_complete:
            unmatched.append({
                "table": target.table,
                "column": column.name,
                "value": text,
                "reason": "not among the column's known values",
            })
    return repairs, unmatched, problems, changed
