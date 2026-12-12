"""Check a statement against a role: table allowlist and denied columns.

The check parses with sqlglot and works on the AST, so it sees a denied column however
it is reached: directly, through a table alias, through a derived table, through a CTE,
inside a subquery, and in ``WHERE`` / ``GROUP BY`` / ``ORDER BY`` / ``HAVING`` as well as
in the select list.

``SELECT *``
-----------
A star is expanded against the schema when one is supplied, and the expanded columns are
checked one by one. When no schema is available for a table the star covers **and the
role denies any column at all**, the statement is denied outright. Allowing it would mean
guessing that the star does not reach a denied column, and a policy that can be bypassed
by writing ``SELECT *`` is not a policy. A role with no denied columns is unaffected, so
the common case (table allowlist only) still accepts ``SELECT *``.

Failure is always closed: SQL that cannot be parsed is denied, and an alias that cannot
be resolved is treated as if it could be any table in the statement.

Denial messages name a table or a column, never a value read from the database and never
a literal from the statement.
"""
from __future__ import annotations

import re
from collections import defaultdict

import sqlglot
from sqlglot import exp

from database.dialects import to_sqlglot_dialect
from governance.roles import Role, normalize_table

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def _schema_columns(schema, table: str) -> tuple[str, ...] | None:
    """Column names for ``table`` from a catalog/schema mapping, or None when unknown.

    Accepts the shapes used in this repo: ``{table: {"columns": [{"name": ...}, ...]}}``,
    ``{table: {"columns": ["a", "b"]}}`` and ``{table: ["a", "b"]}``.
    """
    if not schema:
        return None
    lookup = {normalize_table(k): v for k, v in dict(schema).items()}
    entry = lookup.get(normalize_table(table))
    if entry is None:
        return None
    if isinstance(entry, dict):
        entry = entry.get("columns") or entry.get("column_names") or []
    names = []
    for column in entry or []:
        name = column.get("name") if isinstance(column, dict) else column
        if name:
            names.append(str(name).lower())
    return tuple(names)


def _physical_tables(node: exp.Expression, cte_names: frozenset[str]) -> set[str]:
    found = set()
    for table in node.find_all(exp.Table):
        name = normalize_table(table.name)
        if name and name not in cte_names:
            found.add(name)
    return found


def _cte_sources(root: exp.Expression, cte_names: frozenset[str]) -> dict[str, set[str]]:
    """Base tables each CTE ultimately reads, resolving CTEs that reference CTEs."""
    direct: dict[str, set[str]] = {}
    refs: dict[str, set[str]] = {}
    for cte in root.find_all(exp.CTE):
        name = normalize_table(cte.alias_or_name)
        if not name:
            continue
        body = cte.this
        direct[name] = _physical_tables(body, cte_names)
        refs[name] = {normalize_table(t.name) for t in body.find_all(exp.Table)
                      if normalize_table(t.name) in cte_names}
    resolved = {name: set(tables) for name, tables in direct.items()}
    for _ in range(len(resolved) + 1):           # fixed point; CTE graphs are small
        changed = False
        for name, referenced in refs.items():
            for other in referenced:
                extra = resolved.get(other, set()) - resolved[name]
                if extra:
                    resolved[name] |= extra
                    changed = True
        if not changed:
            break
    return resolved


def _alias_map(root: exp.Expression, cte_names: frozenset[str],
               cte_sources: dict[str, set[str]]) -> dict[str, set[str]]:
    """alias (or bare table name) -> the base tables it stands for."""
    aliases: dict[str, set[str]] = defaultdict(set)
    for table in root.find_all(exp.Table):
        name = normalize_table(table.name)
        alias = normalize_table(table.alias) or name
        if not name:
            continue
        targets = cte_sources.get(name, set()) if name in cte_names else {name}
        aliases[alias] |= targets
        aliases[name] |= targets
    for subquery in root.find_all(exp.Subquery):
        alias = normalize_table(subquery.alias)
        if alias:
            aliases[alias] |= _physical_tables(subquery, cte_names)
    return aliases


def _enclosing_tables(node: exp.Expression, cte_names: frozenset[str],
                      cte_sources: dict[str, set[str]], every: set[str]) -> set[str]:
    """Base tables of the nearest enclosing SELECT, falling back to the whole statement."""
    parent = node
    while parent is not None and not isinstance(parent, exp.Select):
        parent = parent.parent
    if parent is None:
        return set(every)
    tables: set[str] = set()
    for table in parent.find_all(exp.Table):
        name = normalize_table(table.name)
        if not name:
            continue
        tables |= cte_sources.get(name, set()) if name in cte_names else {name}
    return tables or set(every)


def _star_is_row_count(star: exp.Expression) -> bool:
    """``COUNT(*)`` counts rows; it reads no column, so it is not a star expansion."""
    parent = star.parent
    return isinstance(parent, exp.Count)


def check_sql_against_policy(sql: str, role: Role, *, db_type: str | None = None,
                             schema=None) -> tuple[bool, str]:
    """Return ``(allowed, reason)``. ``reason`` is empty when the statement is allowed.

    ``schema`` is optional and only used to expand ``SELECT *`` (see the module docstring).
    """
    if role is None:
        return False, "No role is assigned, so no query is permitted."
    if not role.can_query:
        return False, f"Role {role.name!r} may not run queries."
    if not isinstance(sql, str) or not sql.strip():
        return False, "No SQL provided."

    dialect = to_sqlglot_dialect(db_type)
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except Exception as exc:  # noqa: BLE001 - any parser failure denies
        detail = " ".join(_ANSI_ESCAPE.sub("", str(exc)).split())[:160]
        return False, ("SQL could not be parsed, so it cannot be checked against the "
                       f"access policy: {detail}")
    if not statements:
        return False, "No SQL statement found."

    for root in statements:
        allowed, reason = _check_statement(root, role, schema)
        if not allowed:
            return False, reason
    return True, ""


def _check_statement(root: exp.Expression, role: Role, schema) -> tuple[bool, str]:
    cte_names = frozenset(
        normalize_table(cte.alias_or_name) for cte in root.find_all(exp.CTE)
        if normalize_table(cte.alias_or_name)
    )
    cte_sources = _cte_sources(root, cte_names)
    every_table = _physical_tables(root, cte_names)
    aliases = _alias_map(root, cte_names, cte_sources)
    candidates = tuple(sorted(every_table))

    # 1. table allowlist
    for table in sorted(every_table):
        if not role.allows_table(table):
            return False, (f"Table {table!r} is not in the tables role {role.name!r} "
                           "may read.")

    # 2. explicit column references
    for column in root.find_all(exp.Column):
        name = str(column.name or "").lower()
        if not name or isinstance(column.this, exp.Star):
            continue
        qualifier = normalize_table(column.table)
        if qualifier:
            targets = aliases.get(qualifier)
            if targets:
                for table in sorted(targets):
                    if role.denies_column(table, name):
                        return False, _column_denied(role, table, name)
                continue
            # unknown qualifier: treat it as any table in the statement
        if role.denies_column(None, name, candidates):
            return False, _column_denied(role, None, name)

    # 3. SELECT * / t.*
    if role.denied_columns:
        for star in root.find_all(exp.Star):
            if _star_is_row_count(star):
                continue
            parent = star.parent
            if isinstance(parent, exp.Column) and normalize_table(parent.table):
                qualifier = normalize_table(parent.table)
                covered = aliases.get(qualifier) or set(every_table)
            else:
                covered = _enclosing_tables(star, cte_names, cte_sources, every_table)
            for table in sorted(covered):
                columns = _schema_columns(schema, table)
                if columns is None:
                    return False, (
                        f"SELECT * cannot be checked for table {table!r}: the schema is "
                        f"not available here and role {role.name!r} denies columns. "
                        "List the columns explicitly.")
                for name in columns:
                    if role.denies_column(table, name, candidates):
                        return False, _column_denied(role, table, name,
                                                     through="SELECT *")
    return True, ""


def _column_denied(role: Role, table: str | None, column: str,
                   through: str | None = None) -> str:
    where = f"{table}.{column}" if table else column
    via = f" (reached through {through})" if through else ""
    return f"Column {where!r} is not readable by role {role.name!r}{via}."


__all__ = ["check_sql_against_policy"]
