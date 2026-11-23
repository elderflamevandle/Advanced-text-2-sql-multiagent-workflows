"""Result types of the SQL verifier. Dependency-free on purpose.

Exports:
    Repair      — one applied change (literal | identifier | limit)
    VerifyResult — verified SQL plus repairs, problems and empty-result evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field

LITERAL = "literal"
IDENTIFIER = "identifier"
LIMIT = "limit"


@dataclass
class Repair:
    """One change the verifier applied to the SQL. Always reported, never silent."""

    kind: str          # "literal" | "identifier" | "limit"
    before: str
    after: str
    note: str = ""

    def as_dict(self) -> dict:
        return {"kind": self.kind, "before": self.before, "after": self.after,
                "note": self.note}


@dataclass
class VerifyResult:
    """Outcome of ``verify_sql``.

    ``sql`` is the statement that should be executed: the repaired text when a repair
    applied, the input unchanged otherwise. ``problems`` are advisory, they do not block
    execution; the executor decides.

    ``unmatched_literals`` carries the empty-result evidence: a filter whose value could
    not be found among a column's known values can never match a row, so an empty result
    is not "nothing matched your question", it is "this filter is wrong".
    """

    sql: str
    repairs: list[Repair] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    unmatched_literals: list[dict] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.repairs)

    def repairs_as_dicts(self) -> list[dict]:
        """``sql_repairs`` payload: plain dicts, JSON-safe, in the order applied."""
        return [r.as_dict() for r in self.repairs]

    def empty_result_note(self) -> str | None:
        """Why an empty result may not mean "no data", or None when there is no reason.

        Used by the executor when a query returns zero rows, so the answer can say that a
        filter value did not match instead of reporting a confident "no results".
        """
        parts: list[str] = []
        for item in self.unmatched_literals:
            parts.append(
                f"the value {item['value']!r} does not appear in "
                f"{item['table']}.{item['column']}, so that filter cannot match any row"
            )
        for repair in self.repairs:
            if repair.kind == LITERAL:
                parts.append(
                    f"the filter value {repair.before} was corrected to {repair.after}"
                )
        if not parts:
            return None
        return "; ".join(parts)
