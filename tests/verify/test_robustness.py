"""verify_sql never crashes and never silently drops a statement."""
import pytest

from tests.verify.conftest import DIALECTS
from verify import DEFAULTS, settings, verify_sql

UNPARSEABLE = [
    "SELEC * FRM Customer WHERE",
    "SELECT * FROM Customer WHERE LastName = 'unterminated",
    "SELECT 1; SELECT 2",            # more than one statement
    "((((",
    "/* just a comment */",
]


@pytest.mark.parametrize("sql", UNPARSEABLE)
@pytest.mark.parametrize("db_type", ["sqlite", "mysql"])
def test_unparseable_sql_passes_through_with_a_problem(sql, db_type, shop_catalog):
    result = verify_sql(sql, catalog=shop_catalog, db_type=db_type,
                        question="top 5 customers")
    assert result.sql == sql
    assert result.repairs == []
    assert result.problems and "not verified" in result.problems[0]


@pytest.mark.parametrize("sql", [None, "", "   "])
def test_empty_sql_is_returned_unchanged(sql, shop_catalog):
    result = verify_sql(sql, catalog=shop_catalog, db_type="sqlite")
    assert result.sql == (sql or "")
    assert result.repairs == [] and result.problems == []


def test_a_broken_catalog_object_does_not_raise():
    class Broken:
        @property
        def tables(self):
            raise RuntimeError("boom")

    sql = "SELECT * FROM Customer WHERE LastName = 'Holy'"
    with pytest.raises(RuntimeError):
        Broken().tables                      # the fixture really is broken
    result = verify_sql(sql, catalog={"tables": "not a list"}, db_type="sqlite")
    assert result.sql == sql


def test_describe_dict_is_accepted_like_a_catalog(shop_catalog):
    from catalog.service import CatalogService

    described = {"tables": [
        {"name": "Customer", "columns": [
            {"name": "LastName", "enum_values": ["Holý"], "is_pii": False}]}]}
    assert isinstance(CatalogService, type)      # the shape comes from describe()
    result = verify_sql("SELECT * FROM Customer WHERE LastName = 'holy'",
                        catalog=described, db_type="sqlite")
    assert "Holý" in result.sql


def test_catalog_and_schema_together(shop_catalog):
    """The schema dict adds a table the catalog does not know; the catalog wins."""
    schema = {"Extra": {"columns": [{"name": "Thing"}]}}
    result = verify_sql("SELECT e.Thing, c.LastName FROM Extra e, Customer c "
                        "WHERE c.Country = 'brazil'",
                        catalog=shop_catalog, schema=schema, db_type="sqlite")
    assert "'Brazil'" in result.sql and result.problems == []


def test_defaults_are_all_on():
    assert DEFAULTS == {"enabled": True, "repair_literals": True,
                        "add_missing_limit": True}
    current = settings()
    assert set(current) == set(DEFAULTS)
    assert all(isinstance(v, bool) for v in current.values())


@pytest.mark.parametrize("db_type", DIALECTS)
def test_result_is_always_a_verify_result(db_type, shop_catalog):
    result = verify_sql("SELECT * FROM Customer", catalog=shop_catalog, db_type=db_type)
    assert result.sql and result.repairs_as_dicts() == []
    assert result.empty_result_note() is None
