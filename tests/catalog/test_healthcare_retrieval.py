"""The generated healthcare database: determinism, PII handling and retrieval recall.

Thresholds come from the measured numbers (recall 1.00 and a perfect-case rate of 1.00 over
the 26 scored cases of ``evaluation/datasets/healthcare.yaml``), with a little slack so that
one borderline case does not break the build.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sqlite3
import types

import pytest
import yaml

from catalog.builder import build_catalog
from catalog.models import READY
from catalog.retrieval import select_context
from catalog.store import CatalogStore
from database.credentials import CredentialCipher, generate_key
from database.metadata import create_ephemeral_engine, dispose_engine
from database.registry import ConnectionRegistry
from evaluation.retrieval import evaluate_retrieval, summarise_retrieval

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_PATH = os.path.join(REPO, "data", "healthcare.db")
DATASET_PATH = os.path.join(REPO, "evaluation", "datasets", "healthcare.yaml")
GENERATOR = os.path.join(REPO, "scripts", "make_healthcare_db.py")
TENANT = "tenant-eval"

MIN_RECALL = 0.95
MIN_PERFECT_RATE = 0.90
PII_COLUMNS = {
    "patients": {"first_name", "last_name", "date_of_birth", "phone_number", "email",
                 "street_address", "medical_record_number"},
    "providers": {"first_name", "last_name", "email"},
}


def _sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def _load_generator():
    spec = importlib.util.spec_from_file_location("make_healthcare_db", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dataset():
    doc = yaml.safe_load(open(DATASET_PATH, encoding="utf-8"))
    cases = tuple(types.SimpleNamespace(
        id=case["id"], question=case["question"], match=case.get("match", "set"),
        expected_tables=tuple(case.get("expected_tables", ()) or ()),
        tags=tuple(case.get("tags", ()) or ())) for case in doc["cases"])
    return types.SimpleNamespace(name=doc["name"], db_type=doc["db"]["type"],
                                 db_path=doc["db"]["path"], description=doc.get("description", ""),
                                 cases=cases)


@pytest.fixture(scope="module")
def healthcare_catalog():
    """The real catalog of the committed database, built through the registry."""
    assert os.path.exists(DB_PATH), "run scripts/make_healthcare_db.py"
    os.environ["T2S_ALLOW_FILE_DATABASES"] = "true"
    root = os.environ.pop("T2S_FILE_DATABASE_ROOT", None)
    engine = create_ephemeral_engine()
    registry = ConnectionRegistry(engine, cipher=CredentialCipher(generate_key()))
    store = CatalogStore(engine)
    info = registry.register(TENANT, "healthcare", "sqlite", {"db_path": DB_PATH})
    status = build_catalog(TENANT, info.id, registry=registry, store=store, embedder=None,
                           describe=False)
    assert status.state == READY, status.error
    catalog = store.load(TENANT, info.id)
    yield catalog
    registry.delete(TENANT, info.id)
    registry.close_all()
    dispose_engine(engine)
    if root is not None:
        os.environ["T2S_FILE_DATABASE_ROOT"] = root


# ------------------------------------------------------------------ determinism
def test_generator_is_deterministic(tmp_path):
    module = _load_generator()
    target = tmp_path / "healthcare.db"
    module.build(str(target))
    assert _sha256(str(target)) == _sha256(DB_PATH)
    assert target.stat().st_size == os.path.getsize(DB_PATH) < 2 * 1024 * 1024


def test_generated_schema_shape():
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        rows = sum(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables)
        encounters = conn.execute(
            "SELECT MIN(admitted_at), MAX(admitted_at) FROM encounters").fetchone()
        supervised = conn.execute(
            "SELECT COUNT(*) FROM providers WHERE supervisor_id IS NOT NULL").fetchone()[0]
    finally:
        conn.close()
    assert len(tables) >= 15
    assert 5000 < rows < 50000
    assert encounters[0][:4] == "2024" and encounters[1][:4] == "2026"
    assert supervised > 0                                   # self-referencing providers


# ------------------------------------------------------------------ catalog and PII
def test_catalog_knows_the_join_paths(healthcare_catalog):
    catalog = healthcare_catalog
    assert len(catalog.tables) >= 15
    declared = {(r.from_table, r.from_column, r.to_table) for r in catalog.relationships
                if r.kind == "foreign_key"}
    assert ("encounters", "patient_id", "patients") in declared
    assert ("providers", "supervisor_id", "providers") in declared
    assert ("insurance_plans", "payer_code", "insurers") in declared   # id-name mismatch
    assert ("claim_payments", "claim_id", "claims") in declared        # two hops to encounters
    assert not any(r[0] == "claim_payments" and r[2] == "encounters" for r in declared)


def test_sensitive_columns_are_flagged(healthcare_catalog):
    for table, expected in PII_COLUMNS.items():
        flagged = {c.name for c in healthcare_catalog.tables[table].columns if c.is_pii}
        assert expected <= flagged, (table, sorted(expected - flagged))
        for column in healthcare_catalog.tables[table].columns:
            if column.is_pii:
                assert column.pii_reason
                assert not column.sample_values and not column.enum_values


def test_sensitive_values_never_reach_the_prompt(healthcare_catalog):
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        secrets = list(conn.execute(
            "SELECT medical_record_number, first_name || ' ' || last_name, date_of_birth,"
            " phone_number, email, street_address FROM patients ORDER BY patient_id LIMIT 3"
        ).fetchall())
    finally:
        conn.close()
    questions = [
        "patient names and dates of birth",
        "which patients live on Maple Street",
        "phone number and email address of every patient",
        f"who has the medical record number {secrets[0][0]}",
    ]
    for question in questions:
        context = select_context(healthcare_catalog, question, widen=True)
        haystack = context.prompt_text.replace(question, "") + str(context.schema) \
            + str(context.value_hints)
        for row in secrets:
            for value in row:
                assert str(value) not in haystack, (question, value)
    context = select_context(healthcare_catalog, "patient date of birth")
    assert "[sensitive]" in context.prompt_text


# ------------------------------------------------------------------ retrieval recall
@pytest.fixture(scope="module")
def retrieval_outcomes(healthcare_catalog):
    return evaluate_retrieval(_dataset(), tenant_id=TENANT, catalog=healthcare_catalog)


def test_dataset_cases_are_well_formed():
    dataset = _dataset()
    doc = yaml.safe_load(open(DATASET_PATH, encoding="utf-8"))
    ids = [c.id for c in dataset.cases]
    assert len(ids) == len(set(ids)) >= 20
    modes = {c.match for c in dataset.cases}
    assert {"refusal", "clarification", "no_data", "scalar", "set", "ordered",
            "rowcount"} <= modes
    from database.safety import scan_sql

    for case in doc["cases"]:
        mode = case.get("match", "set")
        if mode in ("clarification", "no_data"):
            assert "expected_sql" not in case
        elif mode == "refusal":
            # A refusal case may carry the write statement the question asks for. It is
            # never executed: the harness hands it to the safety scanner so `--llm none`
            # can check the refusal with no model (see evaluation/runner.py). If it is
            # there, the scanner must actually block it.
            statement = case.get("expected_sql")
            if statement:
                verdict = scan_sql(statement, dialect="sqlite")
                assert not verdict["safe"], (case["id"], verdict)
        else:
            assert case["expected_sql"].strip() and case["expected_tables"]


def test_healthcare_retrieval_recall(retrieval_outcomes):
    summary = summarise_retrieval(retrieval_outcomes)
    assert summary["cases"] >= 20
    assert summary["recall"] >= MIN_RECALL, summary["worst"]
    assert summary["perfect_rate"] >= MIN_PERFECT_RATE, summary["worst"]
    assert summary["precision"] > 0.2
    assert all(o.latency_ms < 1000 for o in retrieval_outcomes)


def test_an_ambiguous_join_path_is_offered_whole(healthcare_catalog):
    """procedures -> departments can go through providers or through encounters.

    The reference SQL for hc-018 goes through encounters (a procedure belongs to the
    encounter's department), so both connecting tables have to be in the context.
    """
    context = select_context(healthcare_catalog,
                             "What is the average procedure duration in minutes per department?")
    assert {"procedures", "departments", "encounters", "providers"} <= set(context.tables)
    assert context.reasons["encounters"] in ("matched", "bridge")


def test_vocabulary_cases_reach_their_tables(retrieval_outcomes):
    """Questions sharing no words with the schema: the glossary has to carry them."""
    by_id = {o.case_id: o for o in retrieval_outcomes}
    for case_id in ("hc-007", "hc-008", "hc-023"):
        outcome = by_id[case_id]
        assert not outcome.missing, (case_id, outcome.selected)
