"""Literal repair: what may be repaired, and everything that may not."""
import pytest

from tests.verify.conftest import DIALECTS
from verify import verify_sql
from verify.folding import fold


def _run(sql, shop_catalog, question="", **kwargs):
    return verify_sql(sql, catalog=shop_catalog, db_type="sqlite", question=question,
                      **kwargs)


# --------------------------------------------------------------------------- folding
def test_fold_ignores_case_accents_whitespace_and_apostrophes():
    assert fold("Holy") == fold("Holý") == fold(" holy ") == fold("HOLY")
    assert fold("O'Brien") == fold("O’brien")
    assert fold("Resume") == fold("Résumé")
    assert fold("Germany") != fold("Germanys")


# --------------------------------------------------------------------------- repairs
def test_repairs_an_accent(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE LastName = 'Holy'", shop_catalog)
    assert "'Holý'" in result.sql
    assert [(r.kind, r.before, r.after) for r in result.repairs] == [
        ("literal", "'Holy'", "'Holý'")]
    assert result.repairs[0].note


def test_repairs_case(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE Country = 'germany'", shop_catalog)
    assert "'Germany'" in result.sql and result.repairs[0].kind == "literal"


def test_repairs_a_curly_apostrophe(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE LastName = 'O’brien'", shop_catalog)
    assert "O''Brien" in result.sql          # correctly escaped for the dialect
    assert len(result.repairs) == 1 and result.repairs[0].after == "'O'Brien'"


def test_repairs_surrounding_whitespace(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE LastName = 'mixed'", shop_catalog)
    assert "'Mixed'" in result.sql
    padded = _run("SELECT * FROM Customer WHERE LastName = 'padded'", shop_catalog)
    assert "' Padded '" in padded.sql


def test_repairs_inside_in_list_and_inequality(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE Country IN ('brazil', 'CANADA')",
                  shop_catalog)
    assert "'Brazil'" in result.sql and "'Canada'" in result.sql
    assert len(result.repairs) == 2
    neq = _run("SELECT * FROM Customer WHERE Country <> 'brazil'", shop_catalog)
    assert "'Brazil'" in neq.sql


def test_repairs_a_like_without_wildcards(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE LastName LIKE 'holy'", shop_catalog)
    assert "'Holý'" in result.sql


def test_exact_value_is_left_alone(shop_catalog):
    sql = "SELECT * FROM Customer WHERE Country = 'Germany'"
    result = _run(sql, shop_catalog)
    assert result.sql == sql and result.repairs == [] and result.problems == []


# --------------------------------------------------------------------------- refusals
def test_ambiguous_fold_is_refused_with_a_problem(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE Ambiguous = 'resume'", shop_catalog)
    assert result.repairs == []
    assert "'resume'" in result.sql
    assert any("2 stored values" in p for p in result.problems)


def test_pii_column_is_never_repaired(shop_catalog):
    sql = "SELECT * FROM Customer WHERE FirstName = 'helena'"
    result = _run(sql, shop_catalog)
    assert result.sql == sql and result.repairs == [] and result.unmatched_literals == []


def test_like_pattern_with_wildcards_is_untouched(shop_catalog):
    for pattern in ("'hol%'", "'hol_'", "'%holy%'"):
        sql = f"SELECT * FROM Customer WHERE LastName LIKE {pattern}"
        assert _run(sql, shop_catalog).sql == sql


def test_numeric_and_date_literals_untouched(shop_catalog):
    for sql in (
        "SELECT * FROM Customer WHERE Score = 10",
        "SELECT * FROM Customer WHERE Score = '10'",
        "SELECT * FROM Customer WHERE SignupDate = '2009-01-01'",
        "SELECT * FROM Customer WHERE SignupDate > '2009-1-1'",
    ):
        result = _run(sql, shop_catalog)
        assert result.sql == sql and result.repairs == []


def test_column_less_and_unattributable_comparisons_untouched(shop_catalog):
    for sql in (
        "SELECT * FROM Customer WHERE 'holy' = 'holy'",
        "SELECT * FROM Customer WHERE LOWER(LastName) = 'holy'",
        "SELECT * FROM Customer c, Invoice i WHERE LastName = 'holy'",
        "SELECT * FROM Customer WHERE LastName = (SELECT 'holy')",
    ):
        result = _run(sql, shop_catalog)
        assert result.repairs == [], sql


def test_alias_and_cte_columns_are_not_schema_columns(shop_catalog):
    sql = ("WITH c AS (SELECT LastName AS Country FROM Customer) "
           "SELECT * FROM c WHERE c.Country = 'germany'")
    result = _run(sql, shop_catalog)
    assert result.repairs == [] and result.problems == []


def test_values_without_a_full_list_make_no_empty_claim(shop_catalog):
    """A sample is not the whole value set, so "not found" proves nothing."""
    result = _run("SELECT * FROM Customer WHERE City = 'Paris'", shop_catalog)
    assert result.unmatched_literals == [] and result.empty_result_note() is None
    # ... but a sample value may still be repaired.
    assert "'Berlin'" in _run("SELECT * FROM Customer WHERE City = 'berlin'",
                              shop_catalog).sql


# --------------------------------------------------------------------- empty honesty
def test_unmatched_value_on_a_low_cardinality_column_is_reported(shop_catalog):
    result = _run("SELECT * FROM Customer WHERE Country = 'Atlantis'", shop_catalog)
    assert result.repairs == []
    assert result.unmatched_literals == [{
        "table": "Customer", "column": "Country", "value": "Atlantis",
        "reason": "not among the column's known values"}]
    note = result.empty_result_note()
    assert "Atlantis" in note and "cannot match" in note


def test_applied_repair_is_in_the_empty_result_note(shop_catalog):
    note = _run("SELECT * FROM Customer WHERE LastName = 'Holy'",
                shop_catalog).empty_result_note()
    assert "'Holy'" in note and "'Holý'" in note


# --------------------------------------------------------------------------- switches
def test_repair_literals_switch_off(shop_catalog, monkeypatch):
    monkeypatch.setattr("verify.core.settings",
                        lambda: {"enabled": True, "repair_literals": False,
                                 "add_missing_limit": True})
    sql = "SELECT * FROM Customer WHERE LastName = 'Holy'"
    assert _run(sql, shop_catalog).sql == sql


def test_disabled_verifier_changes_nothing(shop_catalog, monkeypatch):
    monkeypatch.setattr("verify.core.settings",
                        lambda: {"enabled": False, "repair_literals": True,
                                 "add_missing_limit": True})
    sql = "SELECT * FROM Customer WHERE LastName = 'Holy'"
    result = _run(sql, shop_catalog, question="top 3 customers")
    assert result.sql == sql and result.repairs == [] and result.problems == []


@pytest.mark.parametrize("db_type", DIALECTS)
def test_every_dialect_repairs_the_literal(shop_catalog, db_type):
    result = verify_sql("SELECT * FROM Customer WHERE LastName = 'Holy'",
                        catalog=shop_catalog, db_type=db_type)
    assert "Holý" in result.sql and result.repairs[0].kind == "literal"
