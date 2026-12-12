"""Report writing and the baseline comparison wrapper."""
from __future__ import annotations

import json

from evaluation.metrics import summarise
from evaluation.report import compare_to_baseline, load_report, write_json, write_markdown
from evaluation.runner import CaseOutcome, RunReport


def _report() -> RunReport:
    outcomes = [
        CaseOutcome(case_id="t-ok", dataset="tmpset", passed=True, reason="", match="set",
                    tags=("join",), difficulty="easy", status="completed", latency_ms=120,
                    sql="SELECT 1", rows=[{"a": 1}], row_count=1, input_tokens=10,
                    output_tokens=5, cost_usd=0.001),
        CaseOutcome(case_id="t-bad", dataset="tmpset", passed=False,
                    reason="value 3 != expected 4 | with a pipe", match="scalar",
                    tags=("aggregate",), difficulty="hard", status="failed",
                    error_type="sql_error", latency_ms=800),
    ]
    return RunReport(started_at="2026-01-01T00:00:00+00:00",
                     finished_at="2026-01-01T00:01:00+00:00", mode="fake", model="fake-model",
                     datasets=["tmpset"], outcomes=outcomes, metrics=summarise(outcomes),
                     environment={"llm_mode": "fake", "accuracy_is_meaningful": False,
                                  "accuracy_warning": "fake mode measures the harness",
                                  "notes": ["a note"]})


def test_write_json_is_loadable_and_leaves_result_rows_out(tmp_path):
    path = tmp_path / "report.json"
    write_json(_report(), path)
    data = load_report(path)
    assert data["mode"] == "fake"
    assert data["metrics"]["cases"] == 2
    assert [o["case_id"] for o in data["outcomes"]] == ["t-ok", "t-bad"]
    assert "rows" not in data["outcomes"][0], "a report is not a data dump"
    assert json.dumps(data), "the report must be JSON-serialisable"


def test_write_json_creates_the_directory(tmp_path):
    write_json(_report(), tmp_path / "deep" / "dir" / "report.json")
    assert (tmp_path / "deep" / "dir" / "report.json").exists()


def test_write_markdown_lists_failures_first_then_the_summary(tmp_path):
    path = tmp_path / "report.md"
    write_markdown(_report(), path)
    text = path.read_text(encoding="utf-8")
    assert text.index("## Failures") < text.index("## Summary")
    assert "t-bad" in text and "t-ok" not in text.split("## Summary")[0]
    assert "fake mode measures the harness" in text
    assert "> note: a note" in text
    assert "\\|" in text, "a pipe in a reason must be escaped so the table survives"
    assert "| execution_accuracy | 0.500 |" in text
    assert "| cost_usd | 0.0010 |" in text


def test_markdown_says_none_when_everything_passed(tmp_path):
    report = _report()
    report.outcomes = [report.outcomes[0]]
    report.metrics = summarise(report.outcomes)
    write_markdown(report, tmp_path / "r.md")
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "## Failures\n\nNone." in text


def test_markdown_shows_unknown_for_an_unknown_cost(tmp_path):
    report = _report()
    report.metrics["cost_usd"] = None
    write_markdown(report, tmp_path / "r.md")
    assert "| cost_usd | unknown |" in (tmp_path / "r.md").read_text(encoding="utf-8")


def test_markdown_includes_the_retrieval_block_when_there_is_one(tmp_path):
    report = _report()
    report.metrics["retrieval"] = {"cases": 9, "recall": 1.0, "precision": 0.2,
                                   "perfect_rate": 1.0}
    write_markdown(report, tmp_path / "r.md")
    text = (tmp_path / "r.md").read_text(encoding="utf-8")
    assert "### Retrieval (no model needed)" in text and "perfect_rate: 1.000" in text


def test_compare_to_baseline_accepts_a_report_object_or_a_dict(tmp_path):
    baseline = {"slack": 0.0, "metrics": {"execution_accuracy": {"min": 0.5}}}
    ok, messages = compare_to_baseline(_report(), baseline)
    assert ok, messages

    write_json(_report(), tmp_path / "report.json")
    ok, _ = compare_to_baseline(load_report(tmp_path / "report.json"), baseline)
    assert ok

    ok, messages = compare_to_baseline(_report(), {"metrics": {"execution_accuracy":
                                                               {"min": 0.9}}})
    assert not ok and "below the baseline" in messages[0]
