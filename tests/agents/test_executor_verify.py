"""executor_node runs verify/ before the safety scan (Q2, docs/phase5-contracts.md).

The end-to-end case is chinook-011: the model filtered on ``LastName = 'Holy'`` while the
database stores ``Holý``, got no rows, and the run reported a successful empty answer.
Everything here uses a *copy* of data/chinook.db; the repository database is opened
read-only and never written.
"""
import asyncio
import shutil
import sqlite3

import pytest
import sqlalchemy as sa

import database.manager as manager_module
from agents import services
from agents.nodes.executor import executor_node
from catalog.models import Catalog, CatalogColumn, CatalogTable
from catalog.profiler import ProfileOptions, profile_table
from database.credentials import CredentialCipher, generate_key
from database.registry import ConnectionRegistry, set_registry

QUESTION = "Which track names did the customer Helena Holy buy? List each track once."
CHINOOK_011_SQL = (
    "SELECT DISTINCT Track.Name AS track "
    "FROM Customer "
    "JOIN Invoice ON Invoice.CustomerId = Customer.CustomerId "
    "JOIN InvoiceLine ON InvoiceLine.InvoiceId = Invoice.InvoiceId "
    "JOIN Track ON Track.TrackId = InvoiceLine.TrackId "
    "WHERE Customer.FirstName = 'Helena' AND Customer.LastName = 'Holy'"
)
PROFILED_TABLES = ("Customer",)


class _CatalogServiceStub:
    """The slice of CatalogService the executor uses: ``catalog(tenant, connection)``."""

    def __init__(self, catalog):
        self._catalog = catalog
        self.calls = 0

    def catalog(self, tenant_id, connection_id):
        self.calls += 1
        return self._catalog


def _build_catalog(manager, db_type="sqlite"):
    """A catalog built from the real database: real schema, real profiled values."""
    tables = {}
    for name, spec in manager.get_schema().items():
        columns = [
            CatalogColumn(name=col["name"], data_type=str(col.get("type") or ""),
                          nullable=bool(col.get("nullable", True)))
            for col in spec.get("columns") or []
        ]
        tables[name] = CatalogTable(name=name, columns=columns,
                                    primary_keys=list(spec.get("primary_keys") or []))
    for name in PROFILED_TABLES:
        profile_table(manager, db_type, tables[name],
                      options=ProfileOptions(enum_max_distinct=100))
    return Catalog(tenant_id="t1", connection_id="c1", db_type=db_type,
                   schema_hash="real", tables=tables)


@pytest.fixture
def chinook(tmp_path, monkeypatch, chinook_db_path):
    """A writable copy of chinook, registered for one tenant, with a real catalog.

    ``detect_pii`` is switched off while profiling: with the default detector
    ``Customer.LastName`` is flagged as a person name, so the catalog stores no values for
    it and the repair below is (correctly) refused. The repair therefore only happens for
    a tenant whose catalog carries values for that column.
    """
    monkeypatch.setenv("T2S_ALLOW_FILE_DATABASES", "true")
    monkeypatch.setattr(manager_module, "_active_manager", None)
    monkeypatch.setattr("catalog.profiler.detect_pii",
                        lambda *args, **kwargs: (False, None))

    copy_path = tmp_path / "chinook-copy.db"
    shutil.copyfile(chinook_db_path, copy_path)          # never touch the original
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'meta.db'}")
    registry = ConnectionRegistry(engine, cipher=CredentialCipher(generate_key()))
    connection = registry.register("t1", "main", "sqlite", {"db_path": str(copy_path)})
    set_registry(registry)

    catalog = _build_catalog(registry.get_manager("t1", connection.id))
    stub = _CatalogServiceStub(catalog)
    services.set_catalog_service_for_tests(stub)
    yield {"connection_id": connection.id, "catalog": catalog, "service": stub,
           "path": str(copy_path)}
    services.reset_services_for_tests()
    set_registry(None)
    registry.close_all()
    engine.dispose()


def _state(connection_id, sql=CHINOOK_011_SQL, question=QUESTION):
    return {"user_query": question, "db_type": "sqlite", "generated_sql": sql,
            "tenant_id": "t1", "connection_id": connection_id}


def _run(state):
    return asyncio.run(executor_node(state))


# --------------------------------------------------------------------------- catalog
def test_the_real_catalog_stores_the_accented_value(chinook):
    column = chinook["catalog"].tables["Customer"].column("LastName")
    assert "Holý" in column.enum_values
    assert chinook["catalog"].tables["Customer"].column("FirstName").enum_values


def test_the_default_pii_detector_would_refuse_this_repair():
    """Documents the production limit: no values are stored for a person-name column."""
    from catalog.profiler import detect_pii

    assert detect_pii("LastName", "NVARCHAR(20)", (), table_name="Customer")[0] is True


# ------------------------------------------------------------------------ chinook-011
def test_chinook_011_returns_no_rows_without_the_verifier(chinook, monkeypatch):
    monkeypatch.setattr("verify.core.settings",
                        lambda: {"enabled": False, "repair_literals": True,
                                 "add_missing_limit": True})
    result = _run(_state(chinook["connection_id"]))
    assert result["error_log"] is None
    assert result["db_results"] == []                     # the measured failure
    assert result["execution_metadata"]["row_count"] == 0


def test_chinook_011_returns_38_rows_after_the_repair(chinook):
    result = _run(_state(chinook["connection_id"]))
    assert result["error_log"] is None
    assert len(result["db_results"]) == 38
    assert result["execution_metadata"]["row_count"] == 38

    repairs = result["sql_repairs"]
    assert repairs == result["execution_metadata"]["sql_repairs"]
    assert [(r["kind"], r["before"], r["after"]) for r in repairs] == [
        ("literal", "'Holy'", "'Holý'")]
    assert "Customer.LastName" in repairs[0]["note"]
    assert chinook["service"].calls == 1                  # one lookup, no DB round trip


def test_an_impossible_filter_is_not_reported_as_a_successful_empty_answer(chinook):
    sql = CHINOOK_011_SQL.replace("'Holy'", "'Nobodyhere'")
    result = _run(_state(chinook["connection_id"], sql=sql))
    assert result["db_results"] == []
    reason = result["execution_metadata"]["empty_result_reason"]
    assert "Nobodyhere" in reason and "Customer.LastName" in reason
    assert result["sql_repairs"] == []


def test_top_n_limit_is_added_end_to_end(chinook):
    sql = ("SELECT BillingCountry, COUNT(*) AS n FROM Invoice "
           "GROUP BY BillingCountry ORDER BY n DESC")
    result = _run(_state(chinook["connection_id"], sql=sql,
                         question="Which 3 countries have the most invoices?"))
    assert result["error_log"] is None
    assert len(result["db_results"]) == 3
    assert [r["kind"] for r in result["sql_repairs"]] == ["limit"]


# ------------------------------------------------------------- the scanner still runs
def test_the_safety_scan_sees_the_sql_that_is_really_executed(chinook, monkeypatch):
    import database.safety as safety

    scanned: list[str] = []
    real = safety.scan_sql

    def spy(sql, dialect=None):
        scanned.append(sql)
        return real(sql, dialect)

    monkeypatch.setattr(safety, "scan_sql", spy)
    executed: list[str] = []
    manager = manager_module.DatabaseManager(db_type="sqlite", db_path=chinook["path"])
    real_execute = manager.execute_query

    def record(sql, **kwargs):
        executed.append(sql)
        return real_execute(sql, **kwargs)

    monkeypatch.setattr(manager, "execute_query", record)
    monkeypatch.setattr("database.registry.get_registry",
                        lambda: type("R", (), {"get_manager": staticmethod(
                            lambda *a, **k: manager)})())

    result = _run(_state(chinook["connection_id"]))
    assert len(result["db_results"]) == 38
    assert executed and executed[-1] == scanned[-1]       # scanned exactly what ran
    assert "Holý" in scanned[-1] and "LIMIT" in scanned[-1].upper()
    manager.dispose()


def test_a_repair_that_turned_unsafe_would_still_be_blocked(chinook, monkeypatch):
    """A repair can only rewrite a literal, an identifier or a LIMIT, so it cannot make a
    statement unsafe — but the scan runs after it, so it would be caught if it could."""
    from verify.models import Repair, VerifyResult

    monkeypatch.setattr(
        "verify.verify_sql",
        lambda sql, **kwargs: VerifyResult(
            sql="DROP TABLE Customer",
            repairs=[Repair(kind="identifier", before="x", after="y", note="n")]))
    result = _run(_state(chinook["connection_id"]))
    assert result["db_results"] is None
    assert result["error_log"]["error_type"] == "blocked_query"
    assert result["error_log"]["failed_sql"] == "DROP TABLE Customer"
    assert result["sql_repairs"] == [
        {"kind": "identifier", "before": "x", "after": "y", "note": "n"}]
    with sqlite3.connect(f"file:{chinook['path']}?mode=ro", uri=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM Customer").fetchone()[0] == 59


# ------------------------------------------------------------------ no catalog at all
def test_without_a_catalog_or_schema_nothing_changes(chinook, monkeypatch):
    services.set_catalog_service_for_tests(None)
    executed: list[str] = []

    class Manager:
        def execute_query(self, sql, **kwargs):
            executed.append(sql)
            return []

    monkeypatch.setattr("database.registry.get_registry",
                        lambda: type("R", (), {"get_manager": staticmethod(
                            lambda *a, **k: Manager())})())
    state = _state(chinook["connection_id"], question="list the tracks")
    result = _run(state)
    assert result["error_log"] is None
    assert "'Holy'" in executed[0]                        # untouched
    assert "sql_repairs" not in result or result["sql_repairs"] == []
    assert result["execution_metadata"] == {
        "execution_time_ms": result["execution_metadata"]["execution_time_ms"],
        "row_count": 0, "truncated": False}
