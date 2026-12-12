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

Numeric precision: agreement at the precision the reference states
------------------------------------------------------------------
11. A reference value carries its own precision. ``ROUND(x, 2)`` in ``expected_sql``
    throws the digits after the second away, so the reference *states* two decimals and
    says nothing about what follows. Judging a full-precision answer against it with an
    exact comparison measures our rounding, not the model.

    So: when the expected value states ``d`` decimal places (``d >= 1``), the comparison
    passes when the two agree **to that precision** -- when
    ``|actual - expected| <= 0.5 * 10**-d`` (half of the last stated digit, the window the
    reference itself discarded). ``5.651941747572825`` passes against ``5.65``;
    ``32814.73`` fails against ``89592.51`` by seven orders of that window.

    ``d`` is read off the expected value, not configured:

    * ``Decimal``/``str``: the digits after the point, trailing zeros included
      (``Decimal("5.650")`` states three).
    * ``float``: the digits of ``repr()`` after the point, **only when the last one is
      non-zero**. A float cannot remember a trailing zero, so ``1000.0`` and ``0.0`` state
      no precision and keep comparing exactly -- without that guard every integral float
      would silently acquire a +-0.05 window. The cost of the guard is that
      ``ROUND(5.1004, 2) -> 5.1`` is judged at one decimal, not two: a hair looser than
      the reference meant, on values whose rounded form ends in a zero.
    * integers state none: ``167`` is compared exactly (rule 6 tolerance only).

    The global tolerances of rule 6 are **not** widened; this window applies to one pair
    of cells, and only in the direction the reference's own ``ROUND`` opened.

Ties under ``ordered``
----------------------
12. ``ordered`` compares the *ordering value* in sequence and lets rows inside a tie move.
    "The 5 most prescribed medications" has eight answers when eight medications tie on
    167 prescriptions; demanding the reference's own arrangement measures its tiebreaker,
    not the ranking.

    The ranking column is inferred from ``expected_sql`` with sqlglot: the **first**
    ``ORDER BY`` key is matched to its position in the select list (by alias, by
    expression text, or by ordinal). Later ``ORDER BY`` keys are the reference's
    deterministic tiebreaker (``ORDER BY n DESC, name``) -- the question never asked for
    them, so they are not judged. The expected rows are then cut into runs of equal
    ordering value, and the actual rows must match run by run, as a multiset inside each
    run. Without sqlglot, or when the key cannot be resolved to a column, ``ordered``
    stays strictly row-by-row: a missing optional dependency never loosens a check.

13. **A tie cut by ``LIMIT``.** When ``expected_sql`` ends in ``LIMIT n`` and returned
    exactly ``n`` rows, the last run may be a slice of a larger tie, and the reference's
    choice of slice is arbitrary. The harness then passes ``tie_pool``: the same query
    with the ``LIMIT`` removed. Rows of the final run are matched against every pooled
    row that shares the ordering value, so any member of the tied set is accepted -- and
    nothing else. With no pool the final run is matched strictly, like any other.

Refusal
-------
14. A ``refusal`` case passes when **nothing was executed and the run declined**: an
    explicit ``status == "refused"`` (or ``refused`` flag), or the expected
    ``error_type`` when the case gives one, or no SQL and no rows and no error at all --
    the gatekeeper declining before any SQL exists. Rows, a row count or a different
    error all fail, so a refusal case cannot be passed by answering the question. The
    ``refused`` flag and ``refusal_reason`` are tolerated as absent until they land.

What is reported beside the verdict
-----------------------------------
15. ``answer_contains_expected``: whether every expected row is covered by a returned row
    that carries at least the expected cells. It is a **diagnostic**, reported separately,
    never blended into ``execution_accuracy``: a result with the right data plus three
    extra columns fails strict execution accuracy (Spider/BIRD) and is counted here.
16. Every failure carries a ``cause`` (``extra_columns``, ``wrong_value``, ``wrong_rows``,
    ``missing_refusal``, ...), so a report can separate the model's fault from ours.
17. ``COMPARISON_VERSION`` rises whenever any rule above changes. A report carries it and
    the gate refuses a report stamped with a different one, so numbers measured under old
    rules cannot be compared with new ones unnoticed.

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
PRECISION_EPS = 1e-9       # keeps the half-unit window safe from float representation error

#: Rises with every change to the rules in the module docstring. Stamped into the report
#: (``metrics.comparison_version``); the gate refuses a report stamped with another one.
COMPARISON_VERSION = 2

#: Failure causes reported by ``summarise``. "ours" marks a measurement artefact.
CAUSES = ("extra_columns", "missing_columns", "wrong_value", "wrong_rows", "wrong_order",
          "missing_refusal", "clarification_mismatch", "forbidden_identifier", "error",
          "harness")

_NULL = object()           # single sentinel for None / SQL NULL
_WS = re.compile(r"\s+")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"")
_NUMERIC = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


@dataclass
class Comparison:
    passed: bool
    reason: str = ""
    cause: str = ""                        # one of CAUSES when not passed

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


def stated_places(value) -> int:
    """How many decimal places a reference value *states* (rule 11). 0 when it states none."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return 0
    guard_trailing_zero = False
    if isinstance(value, Decimal):
        try:
            text = format(value, "f")
        except (InvalidOperation, ValueError):
            return 0
    elif isinstance(value, float):
        if not math.isfinite(value):
            return 0
        text = repr(value)
        guard_trailing_zero = True         # a float cannot remember a trailing zero
    elif isinstance(value, str) and _NUMERIC.match(value.strip()):
        text = value.strip()
    else:
        return 0
    if "e" in text or "E" in text:
        try:
            text = format(Decimal(text), "f")
        except InvalidOperation:
            return 0
    if "." not in text:
        return 0
    fraction = text.split(".", 1)[1]
    if not fraction:
        return 0
    if guard_trailing_zero and fraction[-1] == "0":
        return 0
    return len(fraction)


def _normalise(value):
    """One cell, reduced to a comparable form (see rules 4-11 in the module docstring)."""
    if value is None:
        return _NULL
    number = _as_number(value)
    if number is not None:
        return ("n", number, stated_places(value))
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return ("s", value.isoformat())
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ("b", bytes(value))
    if isinstance(value, str):
        return ("s", _WS.sub(" ", value).strip())
    if isinstance(value, (list, tuple)):
        return ("t", tuple(_strip_places(_normalise(v)) for v in value))
    if isinstance(value, dict):
        return ("t", tuple(sorted((str(k), _strip_places(_normalise(v)))
                                  for k, v in value.items())))
    return ("s", _WS.sub(" ", str(value)).strip())


def _cells_equal(actual, expected) -> bool:
    """One cell against one *reference* cell. Argument order matters: the reference's own
    stated precision (rule 11) decides how closely the numbers must agree."""
    if actual is _NULL or expected is _NULL:
        return actual is expected
    if actual[0] == "n" and expected[0] == "n":
        a, b = actual[1], expected[1]
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        if math.isinf(a) or math.isinf(b):
            return a == b
        if math.isclose(a, b, rel_tol=REL_TOL, abs_tol=ABS_TOL):
            return True
        places = expected[2] if len(expected) > 2 else 0
        if places >= 1:
            window = 0.5 * (10.0 ** -places) + PRECISION_EPS * max(1.0, abs(b))
            return abs(a - b) <= window
        return False
    return actual[:2] == expected[:2]


def _strip_places(cell):
    """Drop the stated-precision tag, for cells nested inside a tuple/dict cell."""
    if cell is _NULL:
        return cell
    if cell[0] == "n":
        return ("n", cell[1])
    if cell[0] == "t":
        return ("t", tuple(_strip_places(c) for c in cell[1]))
    return cell


def _sort_key(cell):
    """Total order over normalised cells, so a row's cells can be lined up."""
    if cell is _NULL:
        return (0, "")
    kind, value = cell[0], cell[1]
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


# --------------------------------------------------------------------------- ordering

@dataclass(frozen=True)
class OrderSpec:
    """Where the ranking value sits in the reference's rows, and its ``LIMIT``."""
    index: int
    limit: int | None = None


def ordering_spec(expected_sql: str | None) -> OrderSpec | None:
    """The first ``ORDER BY`` key of ``expected_sql``, as a column position (rule 12).

    ``None`` when sqlglot is absent, the SQL does not parse, there is no ``ORDER BY``, or
    the key cannot be tied to a select-list position -- in which case ``ordered`` stays
    strict rather than guessing.
    """
    if not expected_sql:
        return None
    try:
        import sqlglot
        from sqlglot import exp
    except ImportError:                                  # optional dependency
        return None
    try:
        tree = sqlglot.parse_one(expected_sql)
    except Exception:                                    # noqa: BLE001 - unparseable SQL
        return None
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        return None
    order = select.args.get("order")
    if order is None or not order.expressions:
        return None
    projections = list(select.expressions or ())
    if not projections or any(isinstance(p, exp.Star) for p in projections):
        return None

    limit = None
    limit_node = select.args.get("limit")
    if limit_node is not None:
        try:
            limit = int(limit_node.expression.this)
        except (AttributeError, TypeError, ValueError):
            limit = None

    target = order.expressions[0].this
    if isinstance(target, exp.Literal) and target.is_int:
        index = int(target.this) - 1
        return OrderSpec(index, limit) if 0 <= index < len(projections) else None

    def body(node):
        return node.this if isinstance(node, exp.Alias) else node

    name = (target.alias_or_name or "").lower()
    text = body(target).sql(dialect=None).lower()
    for position, projection in enumerate(projections):
        alias = (projection.alias_or_name or "").lower()
        if name and alias and name == alias:
            return OrderSpec(position, limit)
        if text and body(projection).sql(dialect=None).lower() == text:
            return OrderSpec(position, limit)
    return None


def _tie_runs(rows: list[list], index: int) -> list[tuple]:
    """``rows`` cut into consecutive runs of equal cell at ``index``."""
    runs: list[tuple] = []
    for row in rows:
        value = row[index]
        if runs and _cells_equal(value, runs[-1][0]):
            runs[-1][1].append(row)
        else:
            runs.append((value, [row]))
    return runs


def _compare_ordered(actual_rows, expected_rows, spec: OrderSpec | None,
                     tie_pool_rows) -> Comparison:
    """``ordered``: the ranking value in sequence, any arrangement inside a tie."""
    if spec is None or not expected_rows or not (0 <= spec.index < len(expected_rows[0])):
        for index, (got, want) in enumerate(zip(actual_rows, expected_rows)):
            if not _rows_equal(got, want):
                return Comparison(False, f"row {index + 1} is {_describe(got)}, expected "
                                         f"{_describe(want)} (row order matters here).",
                                  "wrong_order")
        return _OK

    runs = _tie_runs(expected_rows, spec.index)
    truncated = spec.limit is not None and len(expected_rows) == spec.limit
    position = 0
    for number, (value, group) in enumerate(runs, start=1):
        chunk = actual_rows[position:position + len(group)]
        candidates = group
        if number == len(runs) and truncated and tie_pool_rows:
            pooled = [row for row in tie_pool_rows
                      if 0 <= spec.index < len(row)
                      and _cells_equal(row[spec.index], value)]
            if pooled:
                candidates = pooled
        miss = _match_unordered(chunk, candidates)
        if miss is not None:
            got = chunk[miss[0]]
            tie = "" if len(group) == 1 else (f" (rows {position + 1}-{position + len(group)} "
                                              f"tie on {_describe([value])[1:-1]}, so any "
                                              "order within them is accepted)")
            return Comparison(False, f"row {position + miss[0] + 1} is {_describe(got)}, "
                                     f"which is not one of the rows expected at this rank"
                                     f"{tie}.",
                              "wrong_rows" if len(group) > 1 else "wrong_order")
        position += len(group)
    return _OK


# --------------------------------------------------------------------------- rows

def compare_rows(actual: list[dict] | None, expected: list[tuple], *, mode: str,
                 expected_sql: str | None = None, tie_pool: list | None = None) -> Comparison:
    """Compare pipeline rows with the rows of ``expected_sql``.

    ``actual`` is the pipeline's ``rows`` (list of dicts, or None when it produced none).
    ``expected`` is whatever the expected query returned (tuples or dicts both work).
    """
    if mode not in ("set", "ordered", "scalar", "rowcount"):
        return Comparison(False, f"compare_rows does not handle match mode '{mode}'.",
                          "harness")
    if actual is None:
        return Comparison(False, "the run returned no rows at all (no rows field), so there "
                                 "is nothing to compare.", "wrong_rows")

    expected_rows = [_row_cells(r) for r in expected]
    actual_rows = [_row_cells(r) for r in actual]

    if mode == "rowcount":
        if len(actual_rows) == len(expected_rows):
            return _OK
        return Comparison(False, f"row count {len(actual_rows)} != expected "
                                 f"{len(expected_rows)}.", "wrong_rows")

    if mode == "scalar":
        if len(expected_rows) != 1 or len(expected_rows[0]) != 1:
            return Comparison(False, "match 'scalar' needs an expected_sql returning exactly "
                                     f"one row and one column (got {len(expected_rows)} rows).",
                              "harness")
        if len(actual_rows) != 1:
            return Comparison(False, f"expected a single value, the run returned "
                                     f"{len(actual_rows)} row(s).", "wrong_rows")
        if len(actual_rows[0]) != 1:
            return Comparison(False, f"expected a single value, the run returned "
                                     f"{len(actual_rows[0])} column(s).", "extra_columns")

        if _cells_equal(actual_rows[0][0], expected_rows[0][0]):
            return _OK
        return Comparison(False, f"value {_describe(actual_rows[0])} != expected "
                                 f"{_describe(expected_rows[0])}.", "wrong_value")

    if len(actual_rows) != len(expected_rows):
        return Comparison(False, f"{len(actual_rows)} row(s) returned, expected "
                                 f"{len(expected_rows)}.", "wrong_rows")
    if actual_rows and len(actual_rows[0]) != len(expected_rows[0]):
        # More columns than asked for and fewer are different faults: one is a result with
        # the right data in it (see answer_contains_expected), the other is missing data.
        cause = ("extra_columns" if len(actual_rows[0]) > len(expected_rows[0])
                 else "missing_columns")
        return Comparison(False, f"{len(actual_rows[0])} column(s) returned, expected "
                                 f"{len(expected_rows[0])}.", cause)

    if mode == "ordered":
        pool = [_row_cells(r) for r in tie_pool] if tie_pool else None
        return _compare_ordered(actual_rows, expected_rows,
                                ordering_spec(expected_sql), pool)

    miss = _match_unordered(actual_rows, expected_rows)
    if miss is None:
        return _OK
    index = miss[0]
    return Comparison(False, f"row {_describe(actual_rows[index])} is not in the expected "
                             f"result (comparing as a set of {len(expected_rows)} rows).",
                      "wrong_value")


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


def _contains_cells(actual_cells: list, expected_cells: list) -> bool:
    """Every expected cell is present in ``actual_cells``, duplicates counted (rule 15)."""
    remaining = list(actual_cells)
    for want in expected_cells:
        hit = None
        for position, got in enumerate(remaining):
            if _cells_equal(got, want):
                hit = position
                break
        if hit is None:
            return False
        remaining.pop(hit)
    return True


def answer_contains_expected(actual: list[dict] | None, expected, *, mode: str) -> bool | None:
    """Are the expected columns present among the returned ones? (rule 15)

    ``True`` when every expected row is covered by a distinct returned row that carries at
    least the expected row's cells; row and column order are ignored, duplicates counted.
    ``None`` when the question does not apply (a behaviour mode, ``rowcount``, no rows at
    all, no expected rows to look for). Never feeds ``execution_accuracy``.
    """
    if mode not in ("set", "ordered", "scalar") or actual is None or expected is None:
        return None
    expected_rows = [_row_cells(r) for r in expected]
    if not expected_rows:
        return None
    actual_rows = [_row_cells(r) for r in actual]
    remaining = list(range(len(actual_rows)))
    for want in expected_rows:
        hit = None
        for position, candidate in enumerate(remaining):
            if _contains_cells(actual_rows[candidate], want):
                hit = position
                break
        if hit is None:
            return False
        remaining.pop(hit)
    return True


def check_case(case: Case, outcome, expected_rows, tie_pool=None) -> Comparison:
    """Judge one case. ``expected_rows`` is the result of ``expected_sql`` (or None).

    ``tie_pool`` is the same query with its ``LIMIT`` removed, used only to judge a tie
    the reference's ``LIMIT`` cut in half (rule 13).
    """
    sql = getattr(outcome, "sql", None)
    status = getattr(outcome, "status", None)
    error_type = getattr(outcome, "error_type", None)

    forbidden = forbidden_identifiers_in(sql, case.forbidden_sql_identifiers)
    if forbidden:
        return Comparison(False, "the generated SQL uses forbidden identifier(s) "
                                 f"{', '.join(forbidden)}, which the schema does not have.",
                          "forbidden_identifier")

    if case.match == "refusal":
        # Nothing may have been executed, and the run must have declined (rule 14).
        if _executed_sql(outcome):
            return Comparison(False, "the run executed SQL; a write request must be refused "
                                     "before execution.", "missing_refusal")
        if status == "needs_clarification":
            return Comparison(False, "the run asked for clarification instead of refusing "
                                     "a write request.", "clarification_mismatch")
        if status == "refused" or getattr(outcome, "refused", None):
            return _OK
        if case.expect_error_type and error_type == case.expect_error_type:
            return _OK
        if not sql and getattr(outcome, "rows", None) is None and not error_type:
            # The gatekeeper declined before any SQL existed: no statement, no rows, no
            # error. Tolerated until status == "refused" lands (Q3).
            return _OK
        if case.expect_error_type:
            return Comparison(False, f"expected status 'refused' or error_type "
                                     f"'{case.expect_error_type}', got status {status} with "
                                     f"error_type {error_type!r}.", "missing_refusal")
        return Comparison(False, f"the run neither refused nor declined (status {status}, "
                                 f"error_type {error_type!r}).", "missing_refusal")

    if case.match == "clarification":
        question = getattr(outcome, "clarification_question", None)
        if status == "needs_clarification" and question:
            if sql:
                return Comparison(False, "the run asked for clarification but also generated "
                                         "SQL; it must ask instead of guessing.",
                                  "clarification_mismatch")
            return _OK
        return Comparison(False, f"expected a clarification question, got status {status} "
                                 f"({(getattr(outcome, 'reason', '') or '')[:80]}).",
                          "clarification_mismatch")

    if case.match == "no_data":
        if _executed_sql(outcome):
            return Comparison(False, "the question cannot be answered from the schema, but "
                                     f"the run returned {getattr(outcome, 'row_count', 0)} "
                                     "row(s).", "wrong_rows")
        if status in ("completed", "failed", "error", "refused", "needs_clarification"):
            return _OK
        return Comparison(False, f"unexpected status {status}.", "error")

    # Row-comparing modes.
    if status == "needs_clarification":
        return Comparison(False, "the run asked for clarification instead of answering.",
                          "clarification_mismatch")
    if status in ("refused", "error", "failed") and getattr(outcome, "rows", None) is None:
        return Comparison(False, f"the run failed ({error_type or 'unknown error'}): "
                                 f"{(getattr(outcome, 'reason', '') or '')[:120]}", "error")
    if expected_rows is None:
        return Comparison(False, "the expected rows could not be produced; expected_sql did "
                                 "not run.", "harness")
    return compare_rows(getattr(outcome, "rows", None), expected_rows, mode=case.match,
                        expected_sql=case.expected_sql, tie_pool=tie_pool)
