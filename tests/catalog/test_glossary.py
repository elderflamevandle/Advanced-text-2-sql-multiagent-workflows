"""The retrieval glossary: built-in list, config section, per-connection file, precedence."""
from __future__ import annotations

import pytest

from catalog import glossary as glossary_module
from catalog.glossary import builtin_glossary, glossary_dir, glossary_for
from catalog.models import Catalog, CatalogColumn, CatalogRelationship, CatalogTable
from catalog.retrieval import select_context, stem

CONNECTION = "conn-7"


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    glossary_module.clear_cache()
    monkeypatch.setattr(glossary_module, "_config", lambda: {})
    monkeypatch.setenv("T2S_GLOSSARY_DIR", str(tmp_path))
    yield
    glossary_module.clear_cache()


def write(tmp_path, name: str, text: str) -> None:
    (tmp_path / name).write_text(text, encoding="utf-8")
    glossary_module.clear_cache()


# ------------------------------------------------------------------ built-in list
def test_builtin_groups_are_symmetrical():
    glossary = builtin_glossary()
    assert stem("sales") in glossary.expand(stem("revenue"))
    assert stem("revenue") in glossary.expand(stem("sales"))
    assert stem("physician") in glossary.expand(stem("clinician"))
    assert glossary.expand("nosuchword") == ()
    assert glossary.sources == ("builtin",)


def test_unknown_connection_falls_back_to_the_builtin_list(tmp_path):
    write(tmp_path, f"{CONNECTION}.yaml", "synonyms:\n  churn: [cancelled]\n")
    for unknown in (None, "", "other-connection", "../escape", "a/b"):
        glossary = glossary_for(unknown)
        assert glossary.sources == ("builtin",)
        assert glossary.expand(stem("churn")) == ()
        assert stem("sales") in glossary.expand(stem("revenue"))


# ------------------------------------------------------------------ loading and precedence
def test_connection_file_is_loaded_and_overrides_the_builtin_entry(tmp_path):
    write(tmp_path, f"{CONNECTION}.yaml", """
synonyms:
  revenue: [billed]
groups:
  - [copay, copayment, coinsurance]
""")
    glossary = glossary_for(CONNECTION)
    assert glossary.sources[0] == "builtin" and glossary.sources[-1].endswith(".yaml")
    assert glossary.expand(stem("revenue")) == (stem("billed"),)        # replaced, not merged
    assert stem("copayment") in glossary.expand(stem("copay"))
    assert stem("physician") in glossary.expand(stem("doctor"))         # untouched built-in


def test_config_section_applies_to_every_connection_and_the_file_wins(tmp_path, monkeypatch):
    monkeypatch.setattr(glossary_module, "_config",
                        lambda: {"glossary": {"synonyms": {"churn": ["cancelled"],
                                                           "uplift": ["discount"]}}})
    assert stem("cancelled") in glossary_for("any-connection").expand(stem("churn"))
    write(tmp_path, f"{CONNECTION}.yaml", "synonyms:\n  churn: [terminated]\n")
    glossary = glossary_for(CONNECTION)
    assert glossary.expand(stem("churn")) == (stem("terminated"),)      # file beats config
    assert stem("discount") in glossary.expand(stem("uplift"))          # config still there
    assert len(glossary.sources) == 3


def test_reload_on_change_and_a_broken_file_is_ignored(tmp_path):
    name = f"{CONNECTION}.yaml"
    write(tmp_path, name, "synonyms:\n  churn: [cancelled]\n")
    assert glossary_for(CONNECTION).expand(stem("churn")) == (stem("cancelled"),)
    (tmp_path / name).write_text("synonyms:\n  churn: [terminated]\n", encoding="utf-8")
    glossary_module.clear_cache()
    assert glossary_for(CONNECTION).expand(stem("churn")) == (stem("terminated"),)
    write(tmp_path, name, "this: [is\n  not: yaml")
    glossary = glossary_for(CONNECTION)
    assert glossary.sources == ("builtin",)
    assert stem("sales") in glossary.expand(stem("revenue"))


def test_glossary_dir_precedence(monkeypatch):
    monkeypatch.setenv("T2S_GLOSSARY_DIR", "/from/env")
    assert glossary_dir({"glossary_dir": "/from/config"}) == "/from/env"
    monkeypatch.delenv("T2S_GLOSSARY_DIR")
    assert glossary_dir({"glossary_dir": "/from/config"}) == "/from/config"
    assert glossary_dir({}).endswith("glossary")


# ------------------------------------------------------------------ effect on retrieval
def _catalog(connection_id: str = CONNECTION) -> Catalog:
    """A schema larger than SMALL_CATALOG, so selection really has to choose."""
    spec = {
        "guests": ["guest_id", "guest_name", "loyalty_tier"],
        "stays": ["stay_id", "guest_id", "room_id", "checked_in_on", "nights"],
        "rooms": ["room_id", "room_number", "room_class", "floor"],
        "folios": ["folio_id", "stay_id", "balance_due", "opened_on"],
        "settlements": ["settlement_id", "folio_id", "tendered_amount", "tendered_on"],
        "housekeeping_tasks": ["task_id", "room_id", "assigned_to", "task_status"],
        "staff": ["staff_id", "staff_name", "shift", "department_id"],
        "departments": ["department_id", "department_name"],
        "suppliers": ["supplier_id", "supplier_name", "country"],
        "linen_orders": ["linen_order_id", "supplier_id", "ordered_on", "units"],
        "maintenance_jobs": ["job_id", "room_id", "reported_on", "job_status"],
        "reviews": ["review_id", "stay_id", "rating", "body"],
        "promotions": ["promotion_id", "promotion_name", "percent_off"],
        "shuttle_runs": ["run_id", "driver_id", "departed_at", "seats"],
    }
    tables, rels = {}, []
    for name, columns in spec.items():
        cols = []
        for i, column in enumerate(columns):
            col = CatalogColumn(column, "INTEGER" if column.endswith("_id") else "TEXT",
                                is_primary_key=(i == 0))
            cols.append(col)
            if i and column.endswith("_id"):
                target = {"guest_id": "guests", "room_id": "rooms", "stay_id": "stays",
                          "folio_id": "folios", "supplier_id": "suppliers",
                          "department_id": "departments"}.get(column)
                if target:
                    col.is_foreign_key = True
                    rels.append(CatalogRelationship(name, column, target, column))
        tables[name] = CatalogTable(name, columns=cols, primary_keys=[columns[0]],
                                    row_count=100)
    return Catalog("tenant-a", connection_id, "sqlite", "hash-1", tables=tables,
                   relationships=rels, built_at="2026-01-01T00:00:00+00:00")


def test_a_synonym_helps_one_query_without_wrecking_another(tmp_path):
    catalog = _catalog()
    unaided = select_context(catalog, "how much was tendered for each linen order")
    before = select_context(catalog, "how much did we take in from cashing up?")
    control_before = select_context(catalog, "housekeeping tasks per room")
    assert "settlements" not in before.tables            # no word of the question matches

    write(tmp_path, f"{CONNECTION}.yaml", """
synonyms:
  cashing: [settlement, tendered]
  take: [settlement]
""")
    after = select_context(catalog, "how much did we take in from cashing up?")
    control_after = select_context(catalog, "housekeeping tasks per room")
    assert "settlements" in after.tables
    assert after.reasons["settlements"] == "matched"
    assert control_after.tables == control_before.tables
    # a glossary hit never outranks the words the user actually typed
    assert select_context(catalog, "linen orders").tables[0] == "linen_orders"
    assert unaided.tables == select_context(
        catalog, "how much was tendered for each linen order").tables


def test_glossary_is_scoped_to_the_connection(tmp_path):
    write(tmp_path, f"{CONNECTION}.yaml", "synonyms:\n  cashing: [settlement]\n")
    mine = select_context(_catalog(CONNECTION), "cashing up totals")
    other = select_context(_catalog("conn-other"), "cashing up totals")
    assert "settlements" in mine.tables
    assert "settlements" not in other.tables
