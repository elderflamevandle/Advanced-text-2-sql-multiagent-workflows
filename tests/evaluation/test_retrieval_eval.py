"""evaluate_retrieval / summarise_retrieval on a throwaway database and an inline dataset."""
from __future__ import annotations

import os
import sqlite3
import types

import pytest

from catalog import jobs
from database import metadata as metadata_module
from database import registry as registry_module
from evaluation.retrieval import evaluate_retrieval, resolve_db_path, summarise_retrieval

TENANT = "tenant-eval-test"


def make_db(path) -> str:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE wards (
            ward_id INTEGER PRIMARY KEY, ward_name TEXT NOT NULL, bed_count INTEGER);
        CREATE TABLE patients (
            patient_id INTEGER PRIMARY KEY, full_name TEXT, email TEXT,
            date_of_birth DATE);
        CREATE TABLE stays (
            stay_id INTEGER PRIMARY KEY,
            patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
            ward_id INTEGER NOT NULL REFERENCES wards(ward_id),
            admitted_on DATE NOT NULL, status TEXT NOT NULL);
    """)
    conn.executemany("INSERT INTO wards VALUES (?,?,?)",
                     [(i, f"Ward {i}", 10 + i) for i in range(1, 5)])
    conn.executemany("INSERT INTO patients VALUES (?,?,?,?)",
                     [(i, f"Person {i}", f"p{i}@example.org", "1980-01-01")
                      for i in range(1, 21)])
    conn.executemany("INSERT INTO stays VALUES (?,?,?,?,?)",
                     [(i, 1 + i % 20, 1 + i % 4, "2026-01-%02d" % (1 + i % 28),
                       ["Open", "Closed"][i % 2]) for i in range(1, 41)])
    conn.commit()
    conn.close()
    return str(path)


def make_dataset(db_path: str):
    case = types.SimpleNamespace
    return types.SimpleNamespace(
        name="tiny", db_type="sqlite", db_path=db_path, description="",
        cases=(
            # all three tables are expected, so the extra lookup tables are the only extras
            case(id="t-001", question="How many stays per ward?",
                 expected_tables=("stays", "wards")),
            # a table the database does not have: counts as missing
            case(id="t-002", question="Total billed amount per ledger entry",
                 expected_tables=("ledger",)),
            # no expected tables: skipped entirely
            case(id="t-003", question="Show me the top ones", expected_tables=()),
        ))


@pytest.fixture
def db(tmp_path):
    return make_db(tmp_path / "tiny.db")


@pytest.fixture(autouse=True)
def file_databases_allowed(monkeypatch):
    monkeypatch.delenv("T2S_FILE_DATABASE_ROOT", raising=False)
    monkeypatch.delenv("T2S_ALLOW_FILE_DATABASES", raising=False)
    yield


def test_evaluate_retrieval_reports_recall_missing_and_extras(db):
    outcomes = evaluate_retrieval(make_dataset(db), tenant_id=TENANT)
    assert [o.case_id for o in outcomes] == ["t-001", "t-002"]     # t-003 is skipped

    stays = outcomes[0]
    assert stays.dataset == "tiny"
    assert {"stays", "wards"} <= set(stays.selected)
    assert stays.recall == 1.0 and not stays.missing
    assert 0 < stays.precision <= 1.0
    assert set(stays.extra) == set(stays.selected) - {"stays", "wards"}
    assert stays.reasons and set(stays.reasons) == set(stays.selected)
    assert stays.latency_ms >= 0

    ledger = outcomes[1]
    assert ledger.recall == 0.0 and ledger.precision == 0.0
    assert ledger.missing == ("ledger",)
    assert ledger.selected and "ledger" not in ledger.selected


def test_summarise_retrieval():
    assert summarise_retrieval([]) == {"cases": 0, "recall": 0.0, "precision": 0.0,
                                       "perfect_rate": 0.0, "worst": []}
    outcome = types.SimpleNamespace
    outcomes = [
        outcome(case_id="a", dataset="d", recall=1.0, precision=0.5, missing=(),
                selected=("x", "y")),
        outcome(case_id="b", dataset="d", recall=0.5, precision=0.25, missing=("z",),
                selected=("x",)),
    ]
    summary = summarise_retrieval(outcomes)
    assert summary["cases"] == 2
    assert summary["recall"] == 0.75 and summary["precision"] == 0.375
    assert summary["perfect_rate"] == 0.5
    assert summary["worst"] == [{"case_id": "b", "dataset": "d", "recall": 0.5,
                                 "missing": ["z"], "selected": ["x"]}]


def test_the_environment_is_left_clean(db, monkeypatch):
    """No connection stays registered, no metadata file survives, no build pool is left."""
    created: list[tuple[str, object]] = []
    real_engine = metadata_module.create_ephemeral_engine

    def recording_engine():
        engine = real_engine()
        created.append((metadata_module._temp_files[id(engine)], engine))
        return engine

    monkeypatch.setattr(metadata_module, "create_ephemeral_engine", recording_engine)

    registered: list[str] = []
    deleted: list[str] = []
    closed: list[bool] = []
    real_registry = registry_module.ConnectionRegistry

    class Recording(real_registry):
        def register(self, *args, **kwargs):
            info = super().register(*args, **kwargs)
            registered.append(info.id)
            return info

        def delete(self, tenant_id, connection_id):
            super().delete(tenant_id, connection_id)
            deleted.append(connection_id)

        def close_all(self):
            closed.append(True)
            return super().close_all()

    monkeypatch.setattr(registry_module, "ConnectionRegistry", Recording)
    jobs.shutdown(wait=True)

    outcomes = evaluate_retrieval(make_dataset(db), tenant_id=TENANT)

    assert outcomes and registered and deleted == registered and closed
    assert created and all(not os.path.exists(path) for path, _ in created)
    assert jobs._executor is None
    assert "T2S_ALLOW_FILE_DATABASES" not in os.environ      # restored, not leaked


def test_a_missing_database_file_fails_loudly(tmp_path):
    dataset = make_dataset(str(tmp_path / "nope.db"))
    with pytest.raises(FileNotFoundError):
        evaluate_retrieval(dataset, tenant_id=TENANT)


def test_resolve_db_path_is_relative_to_the_repository_root():
    resolved = resolve_db_path("data/healthcare.db")
    assert os.path.isabs(resolved) and resolved.endswith(os.path.join("data", "healthcare.db"))
    assert resolve_db_path("/tmp/x.db") == "/tmp/x.db"
