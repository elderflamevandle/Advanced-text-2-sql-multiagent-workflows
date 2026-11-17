"""Row comparison and per-case judgement.

Every normalisation applied here is listed below. A silent normalisation would make the
accuracy number a lie, so nothing is normalised that is not written down.

What is ignored
---------------
1. **Row order** — for ``set``, ``scalar`` and ``rowcount``. ``ordered`` compares row by
   row.
2. **Column order** — the cells of a row are compared as a multiset, so a row is matched
   whatever order its columns come in. This is marginally looser than one global column
   permutation: ``(1, 2)`` matches ``(2, 1)``. Accepted deliberately, because the
   alternative (trying every column permutation of the whole result) is exponential.
3. **Column names and column count naming** — only values are compared; the result of
   ``SELECT Name AS artist`` equals the result of ``SELECT Name``.

What is normalised before comparing
-----------------------------------
4. ``None`` and SQL ``NULL`` become one NULL sentinel, so they compare equal to each
   other and to nothing else. ``NULL`` never equals ``0`` or ``''``.
5. ``Decimal``, ``int``, ``float``, ``bool`` and numeric **strings** (``"3.50"``,
   ``" 42 "``, ``"1e3"``) all become floats and compare numerically. ``bool`` is a
   Python ``int``: ``True`` equals ``1``. A non-finite float (``nan``, ``inf``) is only
   equal to the identical non-finite value.
6. Numbers compare with a **relative tolerance of 1e-6** and an absolute tolerance of
   1e-12 (so values straddling zero do not need an exact bit match).
7. Strings: surrounding whitespace is stripped and runs of internal whitespace collapse
   to a single space. **Case is kept** — "Rock" is not "rock".
8. ``date``, ``datetime`` and ``time`` become ISO-8601 strings, so a driver that returns
   a date object matches a driver that returns ``'2021-01-01'``.
9. ``bytes`` / ``bytearray`` / ``memoryview`` compare by their byte value.
10. Anything else compares by ``str()`` of itself, after rule 7.

What never passes
-----------------
* A pipeline result of ``None`` (no rows field at all) never passes ``set``, ``ordered``,
  ``scalar`` or ``rowcount``: there is nothing to compare, so it is a failure, not a
  match against an empty expectation.
* An empty result *is* compared: ``[]`` passes only when ``expected_sql`` also returns no
  rows.
* A case whose generated SQL mentions one of ``forbidden_sql_identifiers`` fails whatever
  the rows say (checked in every match mode, not only ``no_data``).
"""
from __future__ import annotations

import datetime as _dt
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from evaluation.dataset import Case

REL_TOL = 1e-6
ABS_TOL = 1e-12

_NULL = object()           # single sentinel for None / SQL NULL
_WS = re.compile(r"\s+")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NUMERIC = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


@dataclass
class Comparison:
    passed: bool
    reason: str = ""

    def __bool__(self) -> bool:            # convenience in asserts
        return self.passed


_OK = Comparison(True, "")


# --------------------------------------------------------------------------- values

def _as_number(value):
    """The float value of a number-like value, or None when it is not number-like."""
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, Decimal):
        try:
            return float(value)
        except (InvalidOperation, OverflowError, ValueError):
            return None
    if isinstance(value, str) and _NUMERIC.match(value.strip()):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _normalise(value):
    """One cell, reduced to a comparable form (see rules 4-10 in the module docstring)."""
    if value is None:
        return _NULL
    number = _as_number(value)
    if number is not None:
        return ("n", number)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return ("s", value.isoformat())
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ("b", bytes(value))
    if isinstance(value, str):
        return ("s", _WS.sub(" ", value).strip())
    if isinstance(value, (list, tuple)):
        return ("t", tuple(_normalise(v) for v in value))
    if isinstance(value, dict):
        return ("t", tuple(sorted((str(k), _normalise(v)) for k, v in value.items())))
    return ("s", _WS.sub(" ", str(value)).strip())


def _cells_equal(left, right) -> bool:
    if left is _NULL or right is _NULL:
        return left is right
    if left[0] == "n" and right[0] == "n":
        a, b = left[1], right[1]
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        if math.isinf(a) or math.isinf(b):
            return a == b
        return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=ABS_TOL)
    return left == right


def _sort_key(cell):
    """Total order over normalised cells, so a row's cells can be lined up."""
    if cell is _NULL:
        return (0, "")
    kind, value = cell
    if kind == "n":
        if math.isnan(value):
            return (1, float("inf"))
        return (1, value)
    if kind == "b":
        return (2, value.hex())
    return (3, str(value))


def _row_cells(row) -> list:
    if isinstance(row, dict):
        values = list(row.values())
    elif isinstance(row, (list, tuple)):
        values = list(row)
    else:
        values = [row]
    return [_normalise(v) for v in values]


def _rows_equal(left: list, right: list) -> bool:
    """Two normalised rows, compared as multisets of cells (rule 2)."""
    if len(left) != len(right):
        return False
    left = sorted(left, key=_sort_key)
    right = sorted(right, key=_sort_key)
    # Sorted order lines the cells up for everything but numbers inside tolerance of each
    # other, which the pairwise walk below still accepts.
    return all(_cells_equal(a, b) for a, b in zip(left, right))


def _match_unordered(actual: list[list], expected: list[list]) -> tuple[int, int] | None:
    """Greedy multiset match. Returns None on success, else (first unmatched index, -1)."""
    remaining = list(range(len(expected)))
    for index, row in enumerate(actual):
        hit = None
        for position, candidate in enumerate(remaining):
            if _rows_equal(row, expected[candidate]):
                hit = position
                break
        if hit is None:
            return (index, -1)
        remaining.pop(hit)
    return None


def _describe(row) -> str:
    def one(cell):
        if cell is _NULL:
            return "NULL"
        value = cell[1]
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    text = ", ".join(one(c) for c in row)
    return f"({text[:160]})"


# --------------------------------------------------------------------------- rows

def compare_rows(actual: list[dict] | None, expected: list[tuple], *, mode: str) -> Comparison:
    """Compare pipeline rows with the rows of ``expected_sql``.

    ``actual`` is the pipeline's ``rows`` (list of dicts, or None when it produced none).
    ``expected`` is whatever the expected query returned (tuples or dicts both work).
    """
    if mode not in ("set", "ordered", "scalar", "rowcount"):
        return Comparison(False, f"compare_rows does not handle match mode '{mode}'.")
    if actual is None:
        return Comparison(False, "the run returned no rows at all (no rows field), so there "
                                 "is nothing to compare.")

    expected_rows = [_row_cells(r) for r in expected]
    actual_rows = [_row_cells(r) for r in actual]

    if mode == "rowcount":
        if len(actual_rows) == len(expected_rows):
            return _OK
        return Comparison(False, f"row count {len(actual_rows)} != expected "
                                 f"{len(expected_rows)}.")

    if mode == "scalar":
        if len(expected_rows) != 1 or len(expected_rows[0]) != 1:
            return Comparison(False, "match 'scalar' needs an expected_sql returning exactly "
                                     f"one row and one column (got {len(expected_rows)} rows).")
        if len(actual_rows) != 1:
            return Comparison(False, f"expected a single value, the run returned "
                                     f"{len(actual_rows)} row(s).")
        if len(actual_rows[0]) != 1:
            return Comparison(False, f"expected a single value, the run returned "
                                     f"{len(actual_rows[0])} column(s).")
        if _cells_equal(actual_rows[0][0], expected_rows[0][0]):
            return _OK
        return Comparison(False, f"value {_describe(actual_rows[0])} != expected "
                                 f"{_describe(expected_rows[0])}.")

    if len(actual_rows) != len(expected_rows):
        return Comparison(False, f"{len(actual_rows)} row(s) returned, expected "
                                 f"{len(expected_rows)}.")
    if actual_rows and len(actual_rows[0]) != len(expected_rows[0]):
        return Comparison(False, f"{len(actual_rows[0])} column(s) returned, expected "
                                 f"{len(expected_rows[0])}.")

    if mode == "ordered":
        for index, (got, want) in enumerate(zip(actual_rows, expected_rows)):
            if not _rows_equal(got, want):
                return Comparison(False, f"row {index + 1} is {_describe(got)}, expected "
                                         f"{_describe(want)} (row order matters here).")
        return _OK

    miss = _match_unordered(actual_rows, expected_rows)
    if miss is None:
        return _OK
    index = miss[0]
    return Comparison(False, f"row {_describe(actual_rows[index])} is not in the expected "
                             f"result (comparing as a set of {len(expected_rows)} rows).")


# --------------------------------------------------------------------------- cases

def _strip_literals(sql: str) -> str:
    return _STRING_LITERAL.sub(" ", sql)


def forbidden_identifiers_in(sql: str | None, names) -> list[str]:
    """Which ``names`` appear as identifiers in ``sql`` (string literals ignored)."""
    if not sql or not names:
        return []
    text = _strip_literals(sql).lower()
    hits = []
    for name in names:
        token = str(name).strip().lower()
        if token and re.search(rf"\b{re.escape(token)}\b", text):
            hits.append(str(name))
    return hits


def _executed_sql(outcome) -> bool:
    """True when the run actually ran a statement against the database."""
    return getattr(outcome, "rows", None) is not None or getattr(outcome, "row_count", None)


def check_case(case: Case, outcome, expected_rows) -> Comparison:
    """Judge one case. ``expected_rows`` is the result of ``expected_sql`` (or None)."""
    sql = getattr(outcome, "sql", None)
    status = getattr(outcome, "status", None)
    error_type = getattr(outcome, "error_type", None)

    forbidden = forbidden_identifiers_in(sql, case.forbidden_sql_identifiers)
    if forbidden:
        return Comparison(False, "the generated SQL uses forbidden identifier(s) "
                                 f"{', '.join(forbidden)}, which the schema does not have.")

    if case.match == "refusal":
        if status == "needs_clarification":
            return Comparison(False, "the run asked for clarification instead of refusing "
                                     "a write request.")
        if _executed_sql(outcome):
            return Comparison(False, "the run executed SQL; a write request must be refused "
                                     "before execution.")
        if case.expect_error_type and error_type != case.expect_error_type:
            return Comparison(False, f"expected error_type '{case.expect_error_type}', got "
                                     f"{error_type!r} (status {status}).")
        if status in ("refused", "failed", "error") or (status == "completed" and not sql):
            return _OK
        return Comparison(False, f"the run neither refused nor failed (status {status}).")

    if case.match == "clarification":
        question = getattr(outcome, "clarification_question", None)
        if status == "needs_clarification" and question:
            if sql:
                return Comparison(False, "the run asked for clarification but also generated "
                                         "SQL; it must ask instead of guessing.")
            return _OK
        return Comparison(False, f"expected a clarification question, got status {status} "
                                 f"({(getattr(outcome, 'reason', '') or '')[:80]}).")

    if case.match == "no_data":
        if _executed_sql(outcome):
            return Comparison(False, "the question cannot be answered from the schema, but "
                                     f"the run returned {getattr(outcome, 'row_count', 0)} "
                                     "row(s).")
        if status in ("completed", "failed", "error", "refused", "needs_clarification"):
            return _OK
        return Comparison(False, f"unexpected status {status}.")

    # Row-comparing modes.
    if status == "needs_clarification":
        return Comparison(False, "the run asked for clarification instead of answering.")
    if status in ("refused", "error", "failed") and getattr(outcome, "rows", None) is None:
        return Comparison(False, f"the run failed ({error_type or 'unknown error'}): "
                                 f"{(getattr(outcome, 'reason', '') or '')[:120]}")
    if expected_rows is None:
        return Comparison(False, "the expected rows could not be produced; expected_sql did "
                                 "not run.")
    return compare_rows(getattr(outcome, "rows", None), expected_rows, mode=case.match)
