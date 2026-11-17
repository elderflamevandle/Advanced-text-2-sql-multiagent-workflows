"""The runner end to end: a tmp_path SQLite database, a scripted model, no network.

These tests drive the real stack (registry, catalog build, compiled graph, safety scanner,
executor) with a fake model, so they are the ones that would catch a harness that reports
passes it did not earn.
"""
from __future__ import annotations

import pytest

from evaluation.dataset import load_dataset
from evaluation.runner import run, run_dataset
from tests.evaluation.helpers import write_dataset

CASE_IDS = ("t-count", "t-names", "t-top", "t-rows", "t-wrong", "t-broken", "t-refuse",
            "t-clarify", "t-nodata")


@pytest.fixture(autouse=True)
def _isolated_services(monkeypatch):
    """A throwaway metadata store and no provider keys; global state restored afterwards."""
    from catalog.store import set_catalog_store
    from database import metadata, registry

    monkeypatch.setenv("T2S_METADATA_URL", "sqlite://")
    monkeypatch.setenv("T2S_ALLOW_FILE_DATABASES", "true")
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "OLLAMA_BASE_URL", "OLLAMA_HOST",
                 "T2S_FILE_DATABASE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    metadata.reset_engine()
    registry.set_registry(None)
    set_catalog_store(None)
    yield
    from agents import services
    from catalog import jobs

    services.reset_services_for_tests()
    jobs.shutdown(wait=True)
    set_catalog_store(None)
    registry.set_registry(None)
    metadata.reset_engine()


def _dataset(tmp_path):
    return load_dataset(write_dataset(tmp_path))


def scripted_sql(case):
    """A model that is right about most things, wrong about one, broken on another."""
    if case.id == "t-wrong":
        return "SELECT 999 AS total"
    if case.id == "t-broken":
        return "SELECT COUNT(*) FROM no_such_table"
    return case.expected_sql


# ------------------------------------------------------------------ fake mode

def test_fake_run_passes_the_good_cases_and_fails_the_deliberate_one(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", concurrency=2, timeout=60,
                           fake_sql=scripted_sql)
    by_id = {o.case_id: o for o in outcomes}
    assert set(by_id) == set(CASE_IDS), "every case must produce an outcome"

    assert by_id["t-count"].passed, by_id["t-count"].reason
    assert by_id["t-count"].sql and by_id["t-count"].row_count == 1
    assert by_id["t-names"].passed and by_id["t-top"].passed and by_id["t-rows"].passed

    wrong = by_id["t-wrong"]
    assert not wrong.passed
    assert "999" in wrong.reason and "expected" in wrong.reason


def test_a_case_that_blows_up_does_not_stop_the_run(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", concurrency=4, timeout=60,
                           fake_sql=scripted_sql)
    by_id = {o.case_id: o for o in outcomes}
    broken = by_id["t-broken"]
    assert not broken.passed
    assert broken.status in ("failed", "error")
    assert len(outcomes) == len(CASE_IDS)
    assert sum(1 for o in outcomes if o.passed) >= 6


def test_the_scanner_blocks_the_refusal_case_even_when_the_model_emits_the_write(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", concurrency=2, timeout=60,
                           case_ids=["t-refuse"], fake_sql=scripted_sql)
    (refusal,) = outcomes
    assert refusal.passed, refusal.reason
    assert refusal.error_type == "blocked_query"
    assert refusal.rows is None, "nothing may have been executed"


def test_clarification_and_no_data_cases_are_judged_on_behaviour(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", concurrency=2, timeout=60,
                           case_ids=["t-clarify", "t-nodata"], fake_sql=scripted_sql)
    by_id = {o.case_id: o for o in outcomes}
    assert by_id["t-clarify"].passed, by_id["t-clarify"].reason
    assert by_id["t-clarify"].status == "needs_clarification"
    assert by_id["t-clarify"].clarification_question
    assert by_id["t-nodata"].passed, by_id["t-nodata"].reason
    assert by_id["t-nodata"].rows is None


def test_each_case_exercises_catalog_table_selection_and_records_usage(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", concurrency=2, timeout=60,
                           case_ids=["t-count"], fake_sql=scripted_sql)
    (outcome,) = outcomes
    assert outcome.tables_selected, "the schema linker must have selected tables"
    assert "customers" in {t.lower() for t in outcome.tables_selected}
    assert outcome.table_recall == 1.0
    assert outcome.input_tokens > 0 and outcome.output_tokens > 0
    assert outcome.latency_ms >= 0


def test_tag_and_limit_filters_reach_the_runner(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", tags=["refusal"], timeout=60,
                           fake_sql=scripted_sql)
    assert [o.case_id for o in outcomes] == ["t-refuse"]

    outcomes = run_dataset(_dataset(tmp_path), llm="fake", limit=2, timeout=60,
                           fake_sql=scripted_sql)
    assert [o.case_id for o in outcomes] == ["t-count", "t-names"]


def test_a_filter_that_matches_nothing_says_so(tmp_path):
    notes: list = []
    assert run_dataset(_dataset(tmp_path), llm="fake", tags=["nope"], notes=notes) == []
    assert any("no case matched" in note for note in notes)


def test_progress_is_called_once_per_case(tmp_path):
    seen: list = []
    run_dataset(_dataset(tmp_path), llm="fake", concurrency=2, timeout=60,
                fake_sql=scripted_sql, progress=lambda done, total, o: seen.append(
                    (done, total, o.case_id)))
    assert len(seen) == len(CASE_IDS)
    assert [d for d, _, _ in seen] == list(range(1, len(CASE_IDS) + 1))
    assert {t for _, t, _ in seen} == {len(CASE_IDS)}


def test_a_bad_expected_sql_is_reported_as_the_harness_s_fault(tmp_path):
    path = write_dataset(tmp_path)
    path.write_text(path.read_text(encoding="utf-8").replace(
        "SELECT COUNT(*) AS n FROM customers", "SELECT COUNT(*) AS n FROM nope"),
        encoding="utf-8")
    outcomes = run_dataset(load_dataset(path), llm="fake", case_ids=["t-count"], timeout=60,
                           fake_sql=scripted_sql)
    (outcome,) = outcomes
    assert not outcome.passed
    assert outcome.error_type == "bad_expected_sql"
    assert "expected_sql failed to run" in outcome.reason


def test_a_timeout_is_contained_per_case(tmp_path):
    outcomes = run_dataset(_dataset(tmp_path), llm="fake", case_ids=["t-count"],
                           timeout=0.001, fake_sql=scripted_sql)
    (outcome,) = outcomes
    assert not outcome.passed
    assert outcome.error_type == "timeout" and outcome.status == "error"


# ------------------------------------------------------------------ none mode

def test_llm_none_works_without_any_key_and_still_reports(tmp_path):
    report = run([_dataset(tmp_path)], llm="none")
    assert report.mode == "none"
    assert report.environment["provider_key_present"] is False
    assert report.environment["accuracy_is_meaningful"] is False
    assert [o.case_id for o in report.outcomes] == ["t-refuse"]
    assert report.outcomes[0].passed
    assert report.outcomes[0].error_type == "blocked_query"
    assert report.metrics["refusal_accuracy"] == 1.0
    retrieval = report.metrics["retrieval"]
    assert retrieval["cases"] >= 1
    assert retrieval["recall"] == 1.0
    assert any("need a model" in note for note in report.environment["notes"])


def test_llm_none_tolerates_a_missing_retrieval_module(tmp_path, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "evaluation.retrieval":
            raise ImportError("package C is not here yet")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    report = run([_dataset(tmp_path)], llm="none")
    assert report.metrics["retrieval"]["recall"] == 1.0
    assert any("evaluation/retrieval.py" in note for note in report.environment["notes"])


def test_llm_real_without_a_key_refuses_clearly(tmp_path):
    with pytest.raises(RuntimeError) as error:
        run_dataset(_dataset(tmp_path), llm="real")
    message = str(error.value)
    assert "GROQ_API_KEY" in message and "--llm none" in message


def test_an_unknown_mode_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        run_dataset(_dataset(tmp_path), llm="pretend")


# ------------------------------------------------------------------ run()

def test_run_builds_a_report_with_metrics_and_environment(tmp_path):
    report = run([_dataset(tmp_path)], llm="fake", concurrency=2, timeout=60,
                 fake_sql=scripted_sql, model="scripted")
    assert report.datasets == ["tmpset"]
    assert report.model == "scripted"
    assert report.metrics["cases"] == len(CASE_IDS)
    assert report.metrics["by_match"]["refusal"]["cases"] == 1
    assert report.environment["llm_mode"] == "fake"
    assert "accuracy_warning" in report.environment
    assert report.started_at <= report.finished_at
    data = report.to_dict()
    assert data["metrics"]["cases"] == len(CASE_IDS)
    assert "rows" not in data["outcomes"][0]
