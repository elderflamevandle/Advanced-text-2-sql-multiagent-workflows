"""Identifier resolution: missing names, near-misses, aliases, CTEs, subqueries."""
import pytest

from tests.verify.conftest import DIALECTS
from verify import verify_sql


def _run(sql, shop_catalog, **kwargs):
    return verify_sql(sql, catalog=shop_catalog, db_type="sqlite", **kwargs)


# ------------------------------------------------------------------ nothing to report
@pytest.mark.parametrize("sql", [
    "SELECT CustomerId FROM Customer",
    "SELECT c.LastName, i.Total FROM Customer c JOIN Invoice i "
    "ON i.CustomerId = c.CustomerId",
    'SELECT "LastName" FROM "Customer"',
    "WITH recent AS (SELECT CustomerId AS cid, Total AS amount FROM Invoice) "
    "SELECT r.cid, r.amount FROM recent r",
    "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
    "SELECT COUNT(*) AS n FROM c",
    "SELECT s.n FROM (SELECT COUNT(*) AS n FROM Invoice) s",
    "SELECT t.* FROM (SELECT * FROM Invoice) t WHERE t.whatever > 1",
    "SELECT c.LastName, (SELECT MAX(i.Total) FROM Invoice i "
    "WHERE i.CustomerId = c.CustomerId) AS mx FROM Customer c",
    "SELECT Total FROM Invoice GROUP BY Total HAVING COUNT(*) > 1",
    "SELECT LastName AS surname FROM Customer ORDER BY surname",
])
def test_valid_sql_is_reported_clean(sql, shop_catalog):
    result = _run(sql, shop_catalog)
    assert result.problems == [], sql
    assert result.repairs == [], sql


# ------------------------------------------------------------------ real misses
def test_missing_column_is_reported_with_candidates(shop_catalog):
    result = _run("SELECT Nationality FROM Customer", shop_catalog)
    assert result.repairs == []
    assert len(result.problems) == 1
    problem = result.problems[0]
    assert "Nationality" in problem and "Customer" in problem and "candidates:" in problem
    assert "Country" in problem


def test_missing_table_is_reported_with_candidates(shop_catalog):
    result = _run("SELECT Total FROM Invoices2024", shop_catalog)
    assert any("Invoices2024" in p and "Invoice" in p for p in result.problems)


def test_missing_unqualified_column_in_a_join_names_the_tables(shop_catalog):
    result = _run("SELECT c.LastName FROM Customer c JOIN Invoice i "
                  "ON i.CustomerId = c.CustomerId WHERE Nationality = 'x'", shop_catalog)
    assert any("Customer, Invoice" in p for p in result.problems)


def test_subquery_output_column_that_does_not_exist(shop_catalog):
    result = _run("SELECT s.nope FROM (SELECT Total AS amount FROM Invoice) s",
                  shop_catalog)
    assert any("nope" in p and "amount" in p for p in result.problems)


# ------------------------------------------------------------------ near-miss repairs
def test_near_miss_column_is_repaired(shop_catalog):
    result = _run("SELECT LastNam FROM Customer", shop_catalog)
    assert "LastName" in result.sql
    assert [(r.kind, r.after) for r in result.repairs] == [
        ("identifier", "Customer.LastName")]


def test_case_only_difference_is_accepted(shop_catalog):
    """Names are matched case-insensitively, so a case difference is not a miss."""
    result = _run("SELECT lastname FROM customer", shop_catalog)
    assert result.sql == "SELECT lastname FROM customer"
    assert result.problems == [] and result.repairs == []


def test_near_miss_table_is_repaired(shop_catalog):
    result = _run("SELECT Total FROM Invoce", shop_catalog)
    assert "Invoice" in result.sql
    assert result.repairs[0].before == "Invoce"


def test_table_repair_then_its_columns_are_checked(shop_catalog):
    result = _run("SELECT Totl FROM Invoce", shop_catalog)
    assert [r.after for r in result.repairs] == ["Invoice", "Invoice.Total"]


def test_a_name_too_short_to_judge_is_not_repaired(shop_catalog):
    """Three characters: any candidate is a guess, so it is reported, not repaired."""
    result = _run("SELECT Nam FROM Track", shop_catalog)
    assert result.repairs == []
    assert any("Nam" in p and "Name" in p for p in result.problems)


def test_two_candidates_are_refused(shop_catalog):
    ambiguous = verify_sql(
        "SELECT valu FROM T",
        catalog={"tables": [{"name": "T", "columns": [{"name": "value"},
                                                      {"name": "valueX"},
                                                      {"name": "valu1"}]}]},
        db_type="sqlite")
    assert ambiguous.repairs == []
    assert any("valu" in p and "candidates:" in p for p in ambiguous.problems)


def test_a_distant_name_is_not_repaired(shop_catalog):
    result = _run("SELECT Elephant FROM Customer", shop_catalog)
    assert result.repairs == [] and result.problems


# ------------------------------------------------------------------ incomplete schema
def test_legacy_schema_only_never_reports_a_missing_table():
    """The legacy schema dict is narrowed to the selected tables, so an unknown table
    there proves nothing — and must never be renamed to a near-miss sibling."""
    schema = {"Invoice": {"columns": [{"name": "Total", "type": "NUMERIC"}]}}
    result = verify_sql("SELECT i FROM n", schema=schema, db_type="sqlite")
    assert result.sql == "SELECT i FROM n"
    assert result.problems == [] and result.repairs == []


def test_legacy_schema_still_checks_columns_of_a_table_it_knows():
    schema = {"Invoice": {"columns": [{"name": "Total"}, {"name": "InvoiceId"}]}}
    result = verify_sql("SELECT Totl FROM Invoice", schema=schema, db_type="sqlite")
    assert "Total" in result.sql and result.repairs[0].kind == "identifier"


def test_no_catalog_and_no_schema_changes_nothing():
    sql = "SELECT Whatever FROM Nowhere WHERE x = 'y'"
    result = verify_sql(sql, db_type="sqlite")
    assert result.sql == sql and result.repairs == [] and result.problems == []


@pytest.mark.parametrize("db_type", DIALECTS)
def test_every_dialect_resolves_identifiers(shop_catalog, db_type):
    good = verify_sql("SELECT c.LastName FROM Customer c JOIN Invoice i "
                      "ON i.CustomerId = c.CustomerId", catalog=shop_catalog,
                      db_type=db_type)
    assert good.problems == [] and good.repairs == []
    bad = verify_sql("SELECT Nationality FROM Customer", catalog=shop_catalog,
                     db_type=db_type)
    assert bad.problems
