"""``scan_sql(policy=...)``: the access policy inside the existing verdict shape."""
from __future__ import annotations

import pytest

from database.safety import scan_sql
from governance import make_role

SCHEMA = {"patients": {"columns": [{"name": "id"}, {"name": "ssn"}]},
          "visits": {"columns": [{"name": "id"}, {"name": "cost"}]}}
ROLE = make_role("analyst", True, ["patients", "visits"], ["patients.ssn"])
VERDICT_KEYS = {"safe", "statement_type", "reason"}


@pytest.mark.parametrize("sql", [
    "SELECT id FROM patients",
    "DROP TABLE patients",
    "SELECT * FROM patients; SELECT 1",
    "SELEKT 1",
    "",
    "SELECT load_file('/etc/passwd')",
])
def test_without_a_policy_the_verdict_is_unchanged(sql):
    """No policy argument: byte-identical to the call that existed before."""
    assert scan_sql(sql, "sqlite") == scan_sql(sql, "sqlite", None, None)
    assert scan_sql(sql, "sqlite", policy=None) == scan_sql(sql, "sqlite")


def test_policy_allows_a_clean_query():
    verdict = scan_sql("SELECT id FROM patients", "sqlite", policy=ROLE, schema=SCHEMA)
    assert verdict == {"safe": True, "statement_type": "SELECT", "reason": None}


def test_policy_denial_uses_the_existing_verdict_shape():
    verdict = scan_sql("SELECT ssn FROM patients", "sqlite", policy=ROLE, schema=SCHEMA)
    assert set(verdict) == VERDICT_KEYS
    assert verdict["safe"] is False
    assert verdict["statement_type"] == "POLICY"
    assert "ssn" in verdict["reason"]


def test_policy_denies_a_table_outside_the_allowlist():
    verdict = scan_sql("SELECT id FROM billing", "sqlite", policy=ROLE, schema=SCHEMA)
    assert verdict["safe"] is False and verdict["statement_type"] == "POLICY"
    assert "billing" in verdict["reason"]


def test_policy_denies_select_star_that_covers_a_denied_column():
    verdict = scan_sql("SELECT * FROM patients", "sqlite", policy=ROLE, schema=SCHEMA)
    assert verdict["safe"] is False and verdict["statement_type"] == "POLICY"


def test_safety_verdict_wins_over_the_policy_verdict():
    """A write is reported as a write, not as a policy denial."""
    verdict = scan_sql("DELETE FROM patients", "sqlite", policy=ROLE, schema=SCHEMA)
    assert verdict["statement_type"] == "DELETE"


def test_a_role_that_cannot_query_denies_a_safe_select():
    verdict = scan_sql("SELECT 1", "sqlite", policy=make_role("suspended", False))
    assert verdict["safe"] is False and verdict["statement_type"] == "POLICY"


def test_policy_denial_does_not_echo_literals():
    verdict = scan_sql("SELECT id FROM patients WHERE ssn = 'top-secret'", "sqlite",
                       policy=ROLE, schema=SCHEMA)
    assert verdict["safe"] is False
    assert "top-secret" not in verdict["reason"]
