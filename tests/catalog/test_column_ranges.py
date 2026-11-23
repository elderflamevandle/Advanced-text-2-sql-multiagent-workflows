"""Date/time column ranges: profiling, the PII rule, rendering and the prompt budget.

The range exists so a model can anchor "the last full quarter" to the end of the data
instead of to the wall clock. These tests cover the qualification rule (declared type, plus
ISO-8601 text), the columns that must never get one, and the rendered line.
"""
from __future__ import annotations

import sqlite3

import sqlalchemy as sa

from catalog.models import Catalog, CatalogColumn, CatalogTable
from catalog.profiler import ProfileOptions, _range_sql, profile_table
from catalog.render import render_context, to_legacy_schema
from catalog.store import CatalogStore
from database.manager import DatabaseManager
from tests.catalog.conftest_build import CountingManager, memory_engine

DDL = """
CREATE TABLE visits (
    id INTEGER PRIMARY KEY,
    visit_date DATE,
    admitted_at TIMESTAMP,
    date_of_birth DATE,
    iso_text TEXT,
    us_text TEXT,
    epoch_seconds INTEGER,
    amount NUMERIC,
    closed_on DATE
);
CREATE TABLE lookup (id INTEGER PRIMARY KEY, label TEXT);
CREATE TABLE no_rows (id INTEGER PRIMARY KEY, happened_on DATE);
"""


def _visit_rows():
    """30 rows. Dates run 2024-01-03 .. 2026-08-29; ``closed_on`` is entirely NULL."""
    days = ["2024-01-03", "2025-06-15", "2026-08-29"] + [f"2025-03-{d:02d}" for d in range(1, 28)]
    rows = []
    for i, day in enumerate(days, start=1):
        rows.append((
            i, day, f"{day} 08:30:00", f"19{50 + i % 40}-02-1{i % 9}", day,
            f"{day[5:7]}/{day[8:10]}/{day[:4]}", 1_693_267_200 + i * 86_400, 10.5 * i, None,
        ))
    return rows


def _visits_table() -> CatalogTable:
    return CatalogTable(name="visits", primary_keys=["id"], columns=[
        CatalogColumn(name="id", data_type="INTEGER", is_primary_key=True),
        CatalogColumn(name="visit_date", data_type="DATE"),
        CatalogColumn(name="admitted_at", data_type="TIMESTAMP"),
        CatalogColumn(name="date_of_birth", data_type="DATE"),
        CatalogColumn(name="iso_text", data_type="TEXT"),
        CatalogColumn(name="us_text", data_type="TEXT"),
        CatalogColumn(name="epoch_seconds", data_type="INTEGER"),
        CatalogColumn(name="amount", data_type="NUMERIC"),
        CatalogColumn(name="closed_on", data_type="DATE"),
    ])


def _db(tmp_path):
    """A throwaway SQLite database. Never the read-only fixtures under data/."""
    path = str(tmp_path / "ranges.sqlite")
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    conn.executemany("INSERT INTO visits VALUES (?,?,?,?,?,?,?,?,?)", _visit_rows())
    conn.executemany("INSERT INTO lookup VALUES (?,?)",
                     [(i, f"label {i}") for i in range(1, 31)])
    conn.commit()
    conn.close()
    manager = DatabaseManager(db_type="sqlite", db_path=path)
    return manager, CountingManager(manager)


# ---------------------------------------------------------------------------
# profiling
# ---------------------------------------------------------------------------

def test_profiler_fills_ranges_for_date_and_timestamp_columns(tmp_path):
    manager, counting = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(counting, "sqlite", table, options=ProfileOptions())
    finally:
        manager.dispose()

    assert table.row_count == 30
    assert table.column("visit_date").min_value == "2024-01-03"
    assert table.column("visit_date").max_value == "2026-08-29"
    assert table.column("admitted_at").min_value == "2024-01-03 08:30:00"
    assert table.column("admitted_at").max_value == "2026-08-29 08:30:00"
    # a date kept as ISO-8601 text: lexicographic MIN/MAX is chronological here
    assert table.column("iso_text").min_value == "2024-01-03"
    assert table.column("iso_text").max_value == "2026-08-29"


def test_columns_whose_type_does_not_qualify_get_no_range(tmp_path):
    manager, counting = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(counting, "sqlite", table, options=ProfileOptions())
    finally:
        manager.dispose()

    for name in ("id", "us_text", "epoch_seconds", "amount"):
        column = table.column(name)
        assert (column.min_value, column.max_value) == (None, None), name


def test_no_range_available(tmp_path):
    """An all-NULL date column and a table with no rows leave the range unset."""
    manager, counting = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(counting, "sqlite", table, options=ProfileOptions())
        assert (table.column("closed_on").min_value,
                table.column("closed_on").max_value) == (None, None)

        empty = CatalogTable(name="no_rows", columns=[
            CatalogColumn(name="id", data_type="INTEGER"),
            CatalogColumn(name="happened_on", data_type="DATE"),
        ])
        before = len(counting.queries)
        profile_table(counting, "sqlite", empty, options=ProfileOptions())
    finally:
        manager.dispose()

    assert empty.row_count == 0
    assert (empty.column("happened_on").min_value,
            empty.column("happened_on").max_value) == (None, None)
    assert len(counting.queries) - before == 1       # no range query on an empty table


def test_range_costs_one_extra_query_per_table(tmp_path):
    manager, counting = _db(tmp_path)
    try:
        dated = _visits_table()
        profile_table(counting, "sqlite", dated, options=ProfileOptions())
        with_dates = list(counting.queries)

        counting.queries.clear()
        undated = CatalogTable(name="lookup", primary_keys=["id"], columns=[
            CatalogColumn(name="id", data_type="INTEGER", is_primary_key=True),
            CatalogColumn(name="label", data_type="TEXT"),
        ])
        profile_table(counting, "sqlite", undated, options=ProfileOptions())
        without_dates = list(counting.queries)
    finally:
        manager.dispose()

    assert sum("MIN(" in sql for sql in with_dates) == 1
    assert not any("MIN(" in sql for sql in without_dates)
    # one statement covers every qualifying column of the table: the two declared date/time
    # columns, the ISO-8601 text one, and closed_on (whose values turn out to be all NULL)
    range_sql = next(sql for sql in with_dates if "MIN(" in sql)
    assert range_sql.count("MIN(") == 4 and range_sql.count("MAX(") == 4
    assert range_sql.count("FROM") == 1


def test_range_respects_the_profiled_column_limit(tmp_path):
    manager, counting = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(counting, "sqlite", table,
                      options=ProfileOptions(profile_columns_limit=2))
    finally:
        manager.dispose()

    assert table.column("visit_date").min_value == "2024-01-03"   # second profiled column
    assert table.column("admitted_at").min_value is None          # beyond the limit


def test_range_failure_is_contained(tmp_path):
    class Failing:
        def __init__(self, inner):
            self._inner = inner

        def execute_query(self, sql, timeout=None, max_rows=None):
            if "MIN(" in sql:
                raise RuntimeError("password=hunter2 statement timeout")
            return self._inner.execute_query(sql, timeout=timeout, max_rows=max_rows)

    manager, _ = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(Failing(manager), "sqlite", table, options=ProfileOptions())
    finally:
        manager.dispose()

    assert table.row_count == 30                                  # the rest still profiled
    assert table.column("visit_date").min_value is None


def test_range_sql_is_quoted_for_every_dialect():
    import sqlglot

    from database.dialects import to_sqlglot_dialect

    table = CatalogTable(name="order items", schema_name="sales", columns=[])
    for dialect, quote in (("postgresql", '"'), ("mysql", "`"), ("sqlite", '"'),
                           ("duckdb", '"')):
        sql = _range_sql(table, [(0, "select"), (1, 'we"ird')], dialect)
        sqlglot.parse_one(sql, read=to_sqlglot_dialect(dialect))
        assert f"{quote}order items{quote}" in sql and f"{quote}select{quote}" in sql


# ---------------------------------------------------------------------------
# the PII rule
# ---------------------------------------------------------------------------

def test_pii_date_column_never_gets_a_range(tmp_path):
    """HARD RULE: a date of birth is PII, and its min/max is the age distribution."""
    manager, counting = _db(tmp_path)
    try:
        table = _visits_table()
        profile_table(counting, "sqlite", table, options=ProfileOptions())
    finally:
        manager.dispose()

    dob = table.column("date_of_birth")
    assert dob.is_pii and dob.pii_reason
    assert dob.min_value is None and dob.max_value is None
    assert dob.sample_values == [] and dob.enum_values is None
    assert all("date_of_birth" not in sql for sql in counting.queries if "MIN(" in sql)


def test_a_range_set_by_hand_on_a_pii_column_is_never_rendered_or_stored(tmp_path):
    table = CatalogTable(name="patients", primary_keys=["id"], row_count=3, columns=[
        CatalogColumn(name="id", data_type="INTEGER", is_primary_key=True),
        CatalogColumn(name="date_of_birth", data_type="DATE", is_pii=True,
                      pii_reason="column name suggests date of birth",
                      min_value="1931-04-02", max_value="2009-11-30"),
    ])
    catalog = Catalog("tenant-a", "c1", "sqlite", "h", tables={"patients": table})

    text = render_context(catalog, ["patients"], [], [])
    assert "1931-04-02" not in text and "2009-11-30" not in text
    assert "  date_of_birth DATE [nullable] [sensitive]" in text
    assert "1931-04-02" not in str(to_legacy_schema(catalog, ["patients"]))

    engine = memory_engine()
    try:
        CatalogStore(engine).save(catalog)
        with engine.connect() as conn:
            dump = "".join(repr(conn.execute(sa.text(f'SELECT * FROM "{name}"')).all())
                           for name in sa.inspect(conn).get_table_names())
        assert "1931-04-02" not in dump and "2009-11-30" not in dump
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

def _rendered_catalog() -> Catalog:
    table = CatalogTable(
        name="encounters", primary_keys=["encounter_id"], row_count=48_000,
        description="One row per hospital encounter.",
        columns=[
            CatalogColumn(name="encounter_id", data_type="INTEGER", nullable=False,
                          is_primary_key=True),
            CatalogColumn(name="admitted_at", data_type="TIMESTAMP",
                          description="When the patient was admitted.",
                          sample_values=["2026-08-29 08:30:00"],
                          min_value="2024-01-03 00:12:00", max_value="2026-08-29 21:40:00"),
            CatalogColumn(name="status", data_type="TEXT", enum_values=["open", "closed"]),
        ],
    )
    return Catalog("tenant-a", "c1", "sqlite", "h", tables={"encounters": table})


def test_rendered_range_line():
    text = render_context(_rendered_catalog(), ["encounters"], [], [])
    assert ("  admitted_at TIMESTAMP [nullable] -- When the patient was admitted.; "
            "range: 2024-01-03 00:12:00 to 2026-08-29 21:40:00 (newest value in table)"
            ) in text
    # the range replaces the "e.g." samples of the same column rather than doubling them
    assert "e.g. 2026-08-29" not in text
    assert "  status TEXT [nullable] -- values: open, closed" in text
    assert "range" not in text.split("status TEXT")[1]


def test_range_survives_the_steps_that_drop_samples_and_descriptions():
    catalog = _rendered_catalog()
    full = render_context(catalog, ["encounters"], [], [])
    tight = render_context(catalog, ["encounters"], [], [], max_chars=len(full) - 30)
    assert "When the patient was admitted." not in tight      # descriptions went
    assert "range: 2024-01-03 00:12:00 to 2026-08-29 21:40:00" in tight


def test_max_chars_budget_is_still_respected_with_ranges():
    catalog = _rendered_catalog()
    for name in ("one", "two", "three", "four"):
        table = CatalogTable(name=f"events_{name}", row_count=1000, columns=[
            CatalogColumn(name=f"{name}_id", data_type="INTEGER", is_primary_key=True),
            CatalogColumn(name="happened_on", data_type="DATE", min_value="2024-01-03",
                          max_value="2026-08-29"),
            CatalogColumn(name="note", data_type="TEXT", description="A note. " * 10),
        ])
        catalog.tables[table.name] = table
    tables = list(catalog.tables)
    hints = [{"from": "encounters", "to": "events_one", "on": "a.x = b.y"}]
    full = render_context(catalog, tables, hints, [])
    for budget in list(range(len(full), 100, -37)) + [80, 40, 0]:
        text = render_context(catalog, tables, hints, [], max_chars=budget)
        assert len(text) <= budget, budget
