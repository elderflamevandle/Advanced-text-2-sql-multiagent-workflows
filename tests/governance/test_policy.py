"""check_sql_against_policy against a realistic schema."""
from __future__ import annotations

import pytest

from governance import check_sql_against_policy, make_role

ANALYST = make_role("analyst", True, ["patients", "visits"], ["patients.ssn", "dob"])


def check(sql, role=ANALYST, schema=None, db_type="sqlite"):
    from tests.governance.conftest import SCHEMA

    return check_sql_against_policy(sql, role,
                                    db_type=db_type,
                                    schema=SCHEMA if schema is None else schema)


def test_clean_query_passes():
    allowed, reason = check("SELECT p.id, p.name FROM patients p "
                            "JOIN visits v ON v.patient_id = p.id WHERE v.ward = 'A'")
    assert allowed, reason
    assert reason == ""


def test_denied_column_directly():
    allowed, reason = check("SELECT ssn FROM patients")
    assert not allowed
    assert "ssn" in reason and "analyst" in reason


def test_denied_column_through_alias():
    allowed, reason = check("SELECT p.ssn FROM patients AS p")
    assert not allowed
    assert "patients.ssn" in reason


def test_denied_column_through_select_star():
    allowed, reason = check("SELECT * FROM patients")
    assert not allowed
    assert "SELECT *" in reason


def test_qualified_star_is_expanded_too():
    allowed, reason = check("SELECT p.* FROM patients p")
    assert not allowed
    assert "patients.ssn" in reason


def test_select_star_denied_when_schema_is_unavailable():
    """Fail closed: a star that cannot be expanded is refused, not allowed."""
    allowed, reason = check("SELECT * FROM patients", schema={})
    assert not allowed
    assert "SELECT *" in reason and "patients" in reason


def test_select_star_allowed_when_table_has_no_denied_column():
    allowed, reason = check("SELECT * FROM visits")
    assert allowed, reason


def test_select_star_allowed_without_schema_when_role_denies_no_column():
    role = make_role("tables_only", True, ["visits"], [])
    allowed, reason = check("SELECT * FROM visits", role=role, schema={})
    assert allowed, reason


def test_denied_column_in_a_cte():
    allowed, reason = check(
        "WITH flagged AS (SELECT id, ssn FROM patients) "
        "SELECT f.id FROM flagged f")
    assert not allowed
    assert "ssn" in reason


def test_star_over_a_cte_resolves_to_the_base_table():
    allowed, reason = check(
        "WITH everyone AS (SELECT id, name FROM patients) SELECT * FROM everyone")
    assert not allowed, "a star over a CTE on a restricted table must not be allowed"


def test_denied_column_in_a_subquery():
    allowed, reason = check(
        "SELECT z.id FROM (SELECT id, ssn FROM patients) AS z")
    assert not allowed
    assert "ssn" in reason


def test_denied_column_in_a_scalar_subquery_predicate():
    allowed, reason = check(
        "SELECT id FROM visits WHERE patient_id IN "
        "(SELECT id FROM patients WHERE ssn = '123')")
    assert not allowed


@pytest.mark.parametrize("sql", [
    "SELECT id FROM patients WHERE ssn = '123'",
    "SELECT ward, COUNT(*) FROM patients GROUP BY ssn",
    "SELECT id FROM patients ORDER BY ssn DESC",
    "SELECT ward FROM patients GROUP BY ward HAVING MIN(ssn) > '1'",
    "SELECT id FROM patients WHERE dob > '2000-01-01'",
])
def test_denied_column_in_every_clause(sql):
    allowed, reason = check(sql)
    assert not allowed, sql


def test_bare_denial_cannot_be_dodged_by_qualifying_it():
    """``dob`` is denied bare, so it is denied however it is written."""
    for sql in ("SELECT dob FROM patients",
                "SELECT p.dob FROM patients p",
                'SELECT "patients"."dob" FROM patients'):
        allowed, _ = check(sql)
        assert not allowed, sql


def test_qualified_denial_cannot_be_dodged_by_dropping_the_qualifier():
    allowed, _ = check("SELECT ssn FROM patients p JOIN visits v ON v.patient_id = p.id")
    assert not allowed


def test_qualified_denial_does_not_leak_to_another_table():
    """``patients.ssn`` is denied; a column of the same name elsewhere is not."""
    role = make_role("r", True, ["staff"], ["patients.ssn"])
    allowed, reason = check("SELECT ssn FROM staff", role=role)
    assert allowed, reason


def test_table_outside_the_allowlist():
    allowed, reason = check("SELECT id FROM billing")
    assert not allowed
    assert "billing" in reason


def test_table_outside_the_allowlist_through_a_join():
    allowed, reason = check(
        "SELECT v.id FROM visits v JOIN billing b ON b.visit_id = v.id")
    assert not allowed
    assert "billing" in reason


def test_empty_allowlist_means_every_table():
    role = make_role("wide", True, [], ["patients.ssn"])
    allowed, reason = check("SELECT id FROM billing", role=role)
    assert allowed, reason


def test_role_that_may_not_query_at_all():
    role = make_role("suspended", can_query=False)
    allowed, reason = check("SELECT 1", role=role)
    assert not allowed
    assert "suspended" in reason


def test_no_role_denies():
    allowed, reason = check_sql_against_policy("SELECT 1", None, db_type="sqlite")
    assert not allowed and reason


def test_unparseable_sql_denies():
    allowed, reason = check("SELEKT ssn FROMM patients")
    assert not allowed
    assert "parsed" in reason


@pytest.mark.parametrize("sql", ["", "   ", None])
def test_empty_sql_denies(sql):
    allowed, _ = check(sql)
    assert not allowed


def test_case_insensitive_names():
    allowed, reason = check("SELECT SSN FROM PATIENTS")
    assert not allowed, reason


def test_count_star_is_not_a_column_read():
    allowed, reason = check("SELECT COUNT(*) FROM patients")
    assert allowed, reason


def test_reason_never_contains_a_literal_from_the_statement():
    allowed, reason = check("SELECT id FROM patients WHERE ssn = 'top-secret-value'")
    assert not allowed
    assert "top-secret-value" not in reason
