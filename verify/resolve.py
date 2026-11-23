"""Resolve the column references of a parsed statement to real tables.

The hard part of both the identifier check and the literal repair is knowing what a name
in the SQL actually points at. ``Customer.LastName`` may be a table column, an alias of a
subquery, a CTE column or a correlated reference to an outer query. Getting that wrong
means reporting a column as missing when it is not, which is worse than saying nothing,
so everything that cannot be attributed with certainty resolves to ``None``.

Built on sqlglot's scope optimizer, never on string matching.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


@dataclass(frozen=True)
class Source:
    """One thing a qualifier can point at inside a scope."""

    kind: str                       # "table" | "derived"
    name: str                       # real table name, or the alias of the derived source
    columns: tuple[str, ...] | None = None   # derived output names; None = unknown


@dataclass(frozen=True)
class Target:
    """What a column reference resolves to."""

    kind: str                       # "table" | "derived"
    table: str                      # real table name, or the derived alias
    column: str


def _table_name(node: exp.Table) -> str:
    """Real (possibly schema-qualified) name of a table node, without its alias."""
    parts = [p.name for p in (node.args.get("catalog"), node.args.get("db")) if p]
    parts.append(node.name)
    return ".".join(p for p in parts if p)


def _derived_columns(scope) -> tuple[str, ...] | None:
    """Output column names of a derived source, or None when they cannot be listed.

    An explicit column list wins (``WITH c(x) AS ...``, ``(SELECT ...) AS t(a, b)``).
    Otherwise only aliased expressions and plain column references name an output; any
    other projection (a bare literal, a function call, ``*``) makes the list unknown, and
    an unknown list is never used to call a column missing.
    """
    expression = scope.expression
    parent = expression.parent
    if isinstance(parent, (exp.CTE, exp.Subquery)):
        alias = parent.args.get("alias")
        if isinstance(alias, exp.TableAlias) and alias.columns:
            return tuple(c.name for c in alias.columns)
    selects = getattr(expression, "selects", None)
    if not selects:
        return None
    names: list[str] = []
    for item in selects:
        if isinstance(item, exp.Alias):
            name = item.alias
        elif isinstance(item, exp.Column) and not isinstance(item.this, exp.Star):
            name = item.name
        else:
            return None
        if not name:
            return None
        names.append(name)
    return tuple(names)


def _sources_of(scope) -> dict[str, Source]:
    out: dict[str, Source] = {}
    for alias, source in (scope.sources or {}).items():
        if isinstance(source, exp.Table):
            out[str(alias).lower()] = Source("table", _table_name(source))
        else:                                   # a CTE or subquery scope
            out[str(alias).lower()] = Source("derived", str(alias),
                                             _derived_columns(source))
    return out


class Resolution:
    """Scopes of one statement plus the resolution of every column reference in it."""

    def __init__(self, root: exp.Expression) -> None:
        self.ok = True
        self.scopes: list = []
        self._sources: list[dict[str, Source]] = []
        self.cte_names: set[str] = set()
        self.physical_tables: list[exp.Table] = []
        try:
            self.scopes = list(traverse_scope(root))
        except Exception:                        # noqa: BLE001 - scope building is best effort
            self.ok = False
            return
        visible: list[dict[str, Source]] = []
        for scope in self.scopes:
            sources = _sources_of(scope)
            self._sources.append(sources)
            visible.append(sources)
        for cte in root.find_all(exp.CTE):
            self.cte_names.add(cte.alias_or_name.lower())
        for scope in self.scopes:
            for alias, source in (scope.sources or {}).items():
                if isinstance(source, exp.Table) and \
                        _table_name(source).lower() not in self.cte_names:
                    self.physical_tables.append(source)

    # ------------------------------------------------------------------ helpers
    def _merged(self, index: int) -> dict[str, Source]:
        """Sources visible in scope ``index``: its own, then every ancestor's."""
        merged = dict(self._sources[index])
        scope = self.scopes[index]
        parent = getattr(scope, "parent", None)
        while parent is not None:
            for i, candidate in enumerate(self.scopes):
                if candidate is parent:
                    for key, value in self._sources[i].items():
                        merged.setdefault(key, value)
                    break
            parent = getattr(parent, "parent", None)
        return merged

    def columns(self):
        """Yield ``(column_node, Target | None, sources)`` for every column reference.

        ``sources`` is every source visible where the reference stands, so a caller that
        knows the schema can finish the job for an unqualified name in a join.
        """
        for index, scope in enumerate(self.scopes):
            sources = self._merged(index)
            for node in scope.columns:
                yield node, self._resolve(node, sources), sources

    def resolve_in_same_scope(self, node: exp.Column) -> Target | None:
        """Resolve one column node (used by the literal repair)."""
        for index, scope in enumerate(self.scopes):
            for candidate in scope.columns:
                if candidate is node:
                    return self._resolve(node, self._merged(index))
        return None

    # ------------------------------------------------------------------ core
    def _resolve(self, node: exp.Column, sources: dict[str, Source]) -> Target | None:
        name = node.name
        if not name:
            return None
        qualifier = node.table
        if qualifier:
            source = sources.get(qualifier.lower())
            if source is None:
                return None                     # unknown qualifier: say nothing
            return Target(source.kind, source.name, name)
        if len(sources) == 1:
            source = next(iter(sources.values()))
            return Target(source.kind, source.name, name)
        # Unqualified in a join: only safe when exactly one source can own the name.
        owners = [
            source for source in sources.values()
            if source.kind == "derived" and source.columns is not None
            and name.lower() in {c.lower() for c in source.columns}
        ]
        if len(owners) == 1 and not any(s.kind == "table" for s in sources.values()):
            return Target(owners[0].kind, owners[0].name, name)
        return None
