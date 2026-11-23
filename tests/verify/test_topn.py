"""Top-N and ordering: the row count the question asked for."""
import pytest

from tests.verify.conftest import DIALECTS
from verify import verify_sql
from verify.topn import wanted_row_count

ORDERED = ("SELECT Country, COUNT(*) AS n FROM Customer GROUP BY Country "
           "ORDER BY n DESC")


def _run(sql, question, db_type="sqlite", **kwargs):
    return verify_sql(sql, db_type=db_type, question=question, **kwargs)


# ------------------------------------------------------------------ question parsing
@pytest.mark.parametrize("question,expected", [
    ("Which 5 wards treated the most people?", 5),
    ("Top 10 artists by sales", 10),
    ("the 3 most expensive tracks", 3),
    ("Which 2 cities have the highest spend?", 2),
    ("List the five longest tracks", 5),
    ("Show me the top three customers", 3),
    ("What are the bottom 4 genres?", 4),
    ("Which customers spent the most?", None),
    ("How many invoices are there?", None),
    ("Total sales in 2009", None),
    ("Customers with more than 5 invoices", None),
    ("", None),
])
def test_wanted_row_count(question, expected):
    assert wanted_row_count(question) == expected


# ------------------------------------------------------------------ limit behaviour
def test_missing_limit_is_added():
    result = _run(ORDERED, "Which 5 countries have the most customers?")
    assert result.sql.rstrip().endswith("LIMIT 5")
    assert [(r.kind, r.before, r.after) for r in result.repairs] == [
        ("limit", "(no LIMIT)", "LIMIT 5")]
    assert result.problems == []


def test_matching_limit_is_left_alone():
    sql = ORDERED + " LIMIT 5"
    result = _run(sql, "top 5 countries")
    assert result.sql == sql and result.repairs == [] and result.problems == []


def test_smaller_explicit_limit_is_kept_with_a_problem():
    sql = ORDERED + " LIMIT 3"
    result = _run(sql, "Which 5 countries have the most customers?")
    assert result.sql == sql and result.repairs == []
    assert any("asks for 5 rows but the query limits to 3" in p for p in result.problems)


def test_larger_explicit_limit_is_kept_with_a_problem():
    sql = ORDERED + " LIMIT 10"
    result = _run(sql, "top 5 countries")
    assert result.sql == sql
    assert any("limits to 10" in p for p in result.problems)


def test_no_number_in_the_question_leaves_the_sql_untouched():
    result = _run(ORDERED, "Which countries have the most customers?")
    assert result.sql == ORDERED and result.repairs == []


def test_limit_is_added_to_the_outermost_query_only():
    sql = ("WITH c AS (SELECT Country FROM Customer LIMIT 100) "
           "SELECT Country FROM c ORDER BY Country")
    result = _run(sql, "List the first 3 countries")
    assert result.sql.rstrip().endswith("LIMIT 3")
    assert "LIMIT 100" in result.sql


def test_superlative_without_order_by_is_reported():
    sql = "SELECT Country, COUNT(*) AS n FROM Customer GROUP BY Country"
    result = _run(sql, "Which countries have the most customers?")
    assert result.repairs == []
    assert any("no ORDER BY" in p for p in result.problems)


def test_superlative_with_order_by_is_silent():
    assert _run(ORDERED, "Which country has the most customers?").problems == []


def test_add_missing_limit_switch_off(monkeypatch):
    monkeypatch.setattr("verify.core.settings",
                        lambda: {"enabled": True, "repair_literals": True,
                                 "add_missing_limit": False})
    result = _run(ORDERED, "Which 5 countries have the most customers?")
    assert result.sql == ORDERED and result.repairs == []
    assert any("no LIMIT" in p for p in result.problems)


def test_non_query_statement_is_not_limited():
    sql = "DROP TABLE Customer"
    result = _run(sql, "top 5 tables")
    assert result.sql == sql and result.repairs == []


@pytest.mark.parametrize("db_type", DIALECTS)
def test_every_dialect_gets_a_limit(db_type):
    result = verify_sql(ORDERED, db_type=db_type,
                        question="Which 5 countries have the most customers?")
    assert result.repairs and result.repairs[0].kind == "limit"
    assert "5" in result.sql
