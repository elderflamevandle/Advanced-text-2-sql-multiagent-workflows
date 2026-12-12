"""``verify_sql``: check and repair generated SQL before it is executed.

Three checks run on one sqlglot parse tree (never on raw SQL text):

1. literal repair     — a filter value that does not match the stored data;
2. identifier check   — a table or column that does not exist;
3. top-N and ordering — a row count the question asked for.

Nothing here touches the database or an LLM: the only knowledge used is the catalog and
the schema the caller already has. SQL that sqlglot cannot parse is returned untouched
with a problem; this function never raises.
"""
from __future__ import annotations

import logging

import sqlglot
from sqlglot import exp

from database.dialects import to_sqlglot_dialect
from verify.identifiers import check_identifiers
from verify.literals import repair_literals
from verify.models import Repair, VerifyResult
from verify.resolve import Resolution
from verify.schema_view import build_schema_view
from verify.topn import check_top_n

logger = logging.getLogger(__name__)

DEFAULTS = {"enabled": True, "repair_literals": True, "add_missing_limit": True}


def settings() -> dict:
    """``verify`` section of config/config.yaml, with every switch defaulting to on."""
    values = dict(DEFAULTS)
    try:
        from llm.config import get_section  # noqa: PLC0415

        section = get_section("verify") or {}
    except Exception:                      # noqa: BLE001 - config must never break a query
        return values
    for key in DEFAULTS:
        if key in section:
            values[key] = bool(section[key])
    return values


def _parse_single(sql: str, dialect: str | None) -> exp.Expression | None:
    try:
        statements = [
            node for node in sqlglot.parse(sql, read=dialect)
            if node is not None and not isinstance(node, exp.Semicolon)
        ]
    except Exception:                      # noqa: BLE001
        return None
    return statements[0] if len(statements) == 1 else None


def verify_sql(sql: str, *, catalog=None, schema=None, db_type: str,
               question: str = "") -> VerifyResult:
    """Verify ``sql`` and return the statement that should be executed.

    Args:
        sql: the generated statement.
        catalog: a ``catalog.models.Catalog``, the dict of ``CatalogService.describe()``,
            or None. The only source of column values.
        schema: the legacy schema dict ``{table: {"columns": [...]}}``, or None.
        db_type: the project's db_type ("sqlite", "duckdb", "postgresql", "mysql").
        question: the user's question, used only for the top-N check.

    Returns:
        A ``VerifyResult``. ``sql`` is the input unchanged unless a repair applied.
    """
    if not isinstance(sql, str) or not sql.strip():
        return VerifyResult(sql=sql if isinstance(sql, str) else "")

    config = settings()
    if not config["enabled"]:
        return VerifyResult(sql=sql)

    dialect = to_sqlglot_dialect(db_type)
    root = _parse_single(sql, dialect)
    if root is None:
        return VerifyResult(sql=sql, problems=[
            f"the SQL could not be parsed as a single {db_type or 'generic'} statement, "
            "so it was not verified"])

    repairs: list[Repair] = []
    problems: list[str] = []
    unmatched: list[dict] = []
    changed = False

    view = build_schema_view(catalog, schema)
    resolution = Resolution(root)

    if view:
        if config["repair_literals"]:
            found, unmatched, notes, touched = repair_literals(root, resolution, view)
            repairs += found
            problems += notes
            changed = changed or touched
        found, notes, touched = check_identifiers(root, resolution, view)
        repairs += found
        problems += notes
        changed = changed or touched

    found, notes, touched = check_top_n(
        root, question, add_missing_limit=config["add_missing_limit"])
    repairs += found
    problems += notes
    changed = changed or touched

    final_sql = sql
    if changed:
        rendered = _render(root, dialect)
        if rendered is None:
            logger.warning("verify_sql: could not render the repaired statement; "
                           "returning the original SQL")
            return VerifyResult(
                sql=sql, repairs=[], unmatched_literals=unmatched,
                problems=problems + ["a repair could not be rendered back to SQL, so the "
                                     "statement was executed unchanged"])
        final_sql = rendered

    return VerifyResult(sql=final_sql, repairs=repairs, problems=problems,
                        unmatched_literals=unmatched)


def _render(root: exp.Expression, dialect: str | None) -> str | None:
    """Render the repaired tree and prove it still parses. None when it does not."""
    try:
        rendered = root.sql(dialect=dialect)
    except Exception:                      # noqa: BLE001
        return None
    if not rendered.strip():
        return None
    return rendered if _parse_single(rendered, dialect) is not None else None
