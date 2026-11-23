"""Roles: what a caller may read.

A role is immutable and carries three things:

``can_query``
    False means the caller may not run any query at all.
``allowed_tables``
    Table names the role may read. Empty means "every table" (the default, so that
    nothing breaks for callers who have no policy).
``denied_columns``
    Columns the role may never read, in qualified ``table.column`` or bare ``column``
    form. A bare entry denies that column name in every table.

Names are compared case-insensitively; they are normalised to lower case on the way in.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

DEFAULT_ROLE_NAME = "default"
DENYING_ROLE_NAME = "no-role"


def _norm(value) -> str:
    return str(value or "").strip().strip('"').strip("`").strip("[]").lower()


def normalize_table(name) -> str:
    """``"Sales"."Patients"`` / ``db.patients`` -> ``patients`` (the bare table name)."""
    text = _norm(name)
    return text.rsplit(".", 1)[-1] if text else ""


def normalize_column(name) -> str:
    """Keep at most ``table.column``; drop any catalog/schema qualifier in front."""
    parts = [p for p in (_norm(name)).split(".") if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return f"{parts[-2]}.{parts[-1]}"


@dataclass(frozen=True)
class Role:
    """An immutable access rule. Use :func:`make_role` to build a normalised one."""

    name: str
    can_query: bool = True
    allowed_tables: tuple[str, ...] = field(default=())
    denied_columns: tuple[str, ...] = field(default=())

    # -- derived views used by the policy checker ------------------------------

    @property
    def denied_bare(self) -> frozenset[str]:
        return frozenset(c for c in self.denied_columns if "." not in c)

    @property
    def denied_qualified(self) -> frozenset[tuple[str, str]]:
        pairs = []
        for entry in self.denied_columns:
            if "." in entry:
                table, column = entry.rsplit(".", 1)
                pairs.append((table, column))
        return frozenset(pairs)

    def allows_table(self, table: str) -> bool:
        return not self.allowed_tables or normalize_table(table) in self.allowed_tables

    def denies_column(self, table: str | None, column: str,
                      candidates: tuple[str, ...] = ()) -> bool:
        """True when this role may not read ``column``.

        ``table`` is the table the column was resolved to, or None when the statement
        does not say. With no table, every candidate table in scope is considered, so a
        denial cannot be dodged by leaving the column unqualified (or by qualifying it
        through an alias that cannot be resolved).
        """
        column = _norm(column)
        if not column:
            return False
        if column in self.denied_bare:
            return True
        qualified = self.denied_qualified
        if table:
            return (normalize_table(table), column) in qualified
        return any((normalize_table(t), column) in qualified for t in candidates)

    def with_fields(self, **fields) -> "Role":
        return make_role(**{**as_fields(self), **fields})


def make_role(name: str, can_query: bool = True, allowed_tables=(),
              denied_columns=()) -> Role:
    """Build a Role with normalised, de-duplicated, order-stable name sets."""
    tables = tuple(sorted({normalize_table(t) for t in (allowed_tables or ()) if _norm(t)}))
    columns = tuple(sorted({normalize_column(c) for c in (denied_columns or ()) if _norm(c)}))
    return Role(name=str(name).strip(), can_query=bool(can_query),
                allowed_tables=tables, denied_columns=columns)


def as_fields(role: Role) -> dict:
    return {"name": role.name, "can_query": role.can_query,
            "allowed_tables": role.allowed_tables, "denied_columns": role.denied_columns}


def default_role() -> Role:
    """The role an authenticated caller gets when no policy has been set for it.

    Security-relevant default: it can read everything. Existing API keys keep working
    exactly as before this package existed; a deployment that wants least privilege must
    assign a role explicitly.
    """
    return Role(name=DEFAULT_ROLE_NAME, can_query=True, allowed_tables=(), denied_columns=())


def denying_role() -> Role:
    """The default for a deployment that wants least privilege: read nothing.

    Used when ``T2S_DENY_QUERIES_WITHOUT_A_ROLE`` is set, so a caller with no assignment
    -- a brand-new key, or one whose assignment was deleted or whose subject is a typo --
    is refused rather than given everything.
    """
    return Role(name=DENYING_ROLE_NAME, can_query=False, allowed_tables=(),
                denied_columns=())


__all__ = ["DEFAULT_ROLE_NAME", "DENYING_ROLE_NAME", "Role", "as_fields", "default_role",
           "denying_role", "make_role", "normalize_column", "normalize_table", "replace"]
