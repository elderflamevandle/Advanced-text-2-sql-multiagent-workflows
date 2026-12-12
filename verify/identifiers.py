"""Identifier check: every table and column named in the SQL must exist.

A clearly unambiguous near-miss is repaired (one candidate, case-insensitive, within a
small edit distance). Everything else becomes a problem string that names the real
candidates, so the model or the user can fix it.

Aliases, CTE names and subquery output columns are resolved through ``verify.resolve``
and are never reported as missing schema columns.
"""
from __future__ import annotations

from sqlglot import exp

from verify.models import IDENTIFIER, Repair

MAX_CANDIDATES_SHOWN = 5


def _distance(a: str, b: str) -> int:
    """Levenshtein distance, case-insensitive."""
    a, b = a.lower(), b.lower()
    if a == b:
        return 0
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1,
                               previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def _threshold(name: str) -> int:
    """How far a near-miss may be: tight, so two different names never collapse."""
    length = len(name)
    if length <= 3:
        return 0
    if length <= 6:
        return 1
    return 2


def _near(name: str, candidates) -> list[str]:
    limit = _threshold(name)
    scored = [(c, _distance(name, c)) for c in candidates]
    exact = [c for c, d in scored if d == 0]
    if exact:
        return exact
    return [c for c, d in scored if d <= limit]


def _closest(name: str, candidates, count: int = MAX_CANDIDATES_SHOWN) -> list[str]:
    return [c for c, _ in sorted(((c, _distance(name, c)) for c in candidates),
                                 key=lambda item: (item[1], item[0]))[:count]]


def _rename(node: exp.Expression, new_name: str) -> None:
    """Replace the identifier's text, keeping its quoting."""
    identifier = node.this
    if isinstance(identifier, exp.Identifier):
        identifier.set("this", new_name)
    else:
        node.set("this", exp.to_identifier(new_name))


def _checkable(source, view) -> bool:
    """True when we know the full column list behind a source."""
    if source.kind == "derived":
        return source.columns is not None
    table = view.table(source.name)
    return bool(table and table.columns)


def _source_columns(source, view) -> list[str]:
    if source.kind == "derived":
        return list(source.columns or ())
    table = view.table(source.name)
    return table.column_names if table else []


def check_identifiers(root: exp.Expression, resolution, view) -> tuple[list[Repair],
                                                                      list[str], bool]:
    """Check and (conservatively) repair identifiers in place.

    Returns ``(repairs, problems, changed)``.
    """
    repairs: list[Repair] = []
    problems: list[str] = []
    changed = False
    if not view or not resolution.ok:
        return repairs, problems, changed

    known_tables = view.table_names
    broken_tables: set[str] = set()
    renamed_tables: dict[str, str] = {}      # old (lower) -> repaired real name

    # --- tables ------------------------------------------------------------
    for node in resolution.physical_tables if view.complete else ():
        name = node.name
        if not name or view.table(name) is not None:
            continue
        matches = _near(name, known_tables)
        if len(matches) == 1:
            _rename(node, matches[0])
            changed = True
            renamed_tables[name.lower()] = matches[0]
            repairs.append(Repair(kind=IDENTIFIER, before=name, after=matches[0],
                                  note="table name did not exist; one close match"))
            continue
        broken_tables.add(name.lower())
        candidates = matches or _closest(name, known_tables)
        problems.append(
            f"table '{name}' does not exist"
            + (f"; candidates: {', '.join(candidates)}" if candidates else "")
        )

    # --- columns -----------------------------------------------------------
    for node, target, sources in resolution.columns():
        name = node.name
        if not name or name == "*":
            continue
        if target is not None and target.kind == "table":
            if target.table.lower() in broken_tables:
                continue
            table = view.table(renamed_tables.get(target.table.lower(), target.table))
            if table is None or not table.columns:
                continue
            if table.column(name) is not None:
                continue
            matches = _near(name, table.column_names)
            if len(matches) == 1:
                _rename(node, matches[0])
                changed = True
                repairs.append(Repair(
                    kind=IDENTIFIER, before=f"{table.name}.{name}",
                    after=f"{table.name}.{matches[0]}",
                    note="column name did not exist; one close match"))
                continue
            candidates = matches or _closest(name, table.column_names)
            problems.append(
                f"column '{name}' does not exist in table '{table.name}'"
                + (f"; candidates: {', '.join(candidates)}" if candidates else "")
            )
            continue

        if target is not None and target.kind == "derived":
            source = sources.get(target.table.lower())
            if source is None or source.columns is None:
                continue
            if name.lower() in {c.lower() for c in source.columns}:
                continue
            problems.append(
                f"column '{name}' is not produced by '{target.table}'"
                f"; candidates: {', '.join(_closest(name, source.columns))}"
            )
            continue

        # Unqualified in a join: only judged when every source's columns are known.
        if node.table:
            continue
        if not sources or not all(_checkable(s, view) for s in sources.values()):
            continue
        owners = [s for s in sources.values()
                  if name.lower() in {c.lower() for c in _source_columns(s, view)}]
        if owners:
            continue
        everything = [c for s in sources.values() for c in _source_columns(s, view)]
        matches = _near(name, everything)
        if len(matches) == 1:
            _rename(node, matches[0])
            changed = True
            repairs.append(Repair(kind=IDENTIFIER, before=name, after=matches[0],
                                  note="column name did not exist; one close match"))
            continue
        where = ", ".join(sorted(s.name for s in sources.values()))
        candidates = matches or _closest(name, everything)
        problems.append(
            f"column '{name}' does not exist in {where}"
            + (f"; candidates: {', '.join(candidates)}" if candidates else "")
        )
    return repairs, problems, changed
