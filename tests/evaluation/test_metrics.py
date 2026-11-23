"""Metric arithmetic, percentiles, the "cost unknown" rule and baseline gating."""
from __future__ import annotations

from evaluation.compare import COMPARISON_VERSION
from evaluation.metrics import failure_cause, gate, metric_value, percentile, summarise
from evaluation.runner import CaseOutcome


def outcome(case_id="c", *, passed=True, match="set", tags=("join",), difficulty="easy",
            dataset="tmpset", latency_ms=100, cost_usd=0.0, input_tokens=10,
            output_tokens=5, status="completed", **kwargs) -> CaseOutcome:
    return CaseOutcome(case_id=case_id, dataset=dataset, passed=passed,
                       reason="" if passed else "wrong", match=match, tags=tags,
                       difficulty=difficulty, latency_ms=latency_ms, cost_usd=cost_usd,
                       input_tokens=input_tokens, output_tokens=output_tokens,
                       status=status, **kwargs)


def test_percentiles_use_nearest_rank_and_handle_an_empty_sample():
    assert percentile([], 0.5) is None
    assert percentile([5], 0.95) == 5
    assert percentile([1, 2, 3, 4], 0.5) == 2
    assert percentile([1, 2, 3, 4], 0.95) == 4
    assert percentile(list(range(1, 101)), 0.95) == 95


def test_accuracy_and_grouping():
    metrics = summarise([
        outcome("a", passed=True, tags=("join", "date"), difficulty="easy"),
        outcome("b", passed=False, tags=("join",), difficulty="hard"),
        outcome("c", passed=True, tags=("date",), difficulty="hard", dataset="other"),
    ])
    assert metrics["cases"] == 3 and metrics["passed"] == 2
    assert metrics["execution_accuracy"] == 2 / 3
    assert metrics["by_tag"]["join"] == {"cases": 2, "passed": 1, "execution_accuracy": 0.5}
    assert metrics["by_tag"]["date"]["cases"] == 2
    assert metrics["by_difficulty"]["hard"]["execution_accuracy"] == 0.5
    assert set(metrics["by_dataset"]) == {"tmpset", "other"}
    assert metrics["status_counts"] == {"completed": 3}


def test_empty_outcomes_do_not_divide_by_zero():
    metrics = summarise([])
    assert metrics["cases"] == 0
    assert metrics["execution_accuracy"] == 0.0
    assert metrics["latency_ms"] == {"p50": None, "p95": None, "max": None}
    assert metrics["table_recall"] is None
    assert metrics["cost_usd"] == 0.0


def test_table_recall_is_a_mean_over_the_cases_that_declared_tables():
    metrics = summarise([
        outcome("a", table_recall=1.0, table_precision=0.5),
        outcome("b", table_recall=0.5, table_precision=0.25),
        outcome("c"),  # no expected_tables: must not count as 1.0 or as 0.0
    ])
    assert metrics["table_recall"] == 0.75
    assert metrics["table_precision"] == 0.375


def test_an_unknown_cost_makes_the_total_unknown_not_zero():
    metrics = summarise([outcome("a", cost_usd=0.01), outcome("b", cost_usd=None)])
    assert metrics["cost_usd"] is None
    assert metrics["tokens"]["total"] == 30


def test_a_case_without_any_llm_call_does_not_make_the_cost_unknown():
    metrics = summarise([
        outcome("a", cost_usd=0.25),
        outcome("b", cost_usd=None, input_tokens=0, output_tokens=0),
    ])
    assert metrics["cost_usd"] == 0.25


def test_refusal_and_clarification_accuracy_are_per_match_mode():
    metrics = summarise([
        outcome("r1", match="refusal", passed=True, status="refused"),
        outcome("r2", match="refusal", passed=False, status="completed"),
        outcome("c1", match="clarification", passed=True, status="needs_clarification"),
        outcome("s1", match="set", passed=True),
    ])
    assert metrics["refusal_accuracy"] == 0.5
    assert metrics["clarification_accuracy"] == 1.0
    assert metrics["by_match"]["refusal"]["cases"] == 2


def test_accuracies_are_none_when_no_such_case_ran():
    metrics = summarise([outcome("s1")])
    assert metrics["refusal_accuracy"] is None
    assert metrics["clarification_accuracy"] is None


def test_correction_and_reselect_rates_and_failure_breakdown():
    metrics = summarise([
        outcome("a", retries=2, reselected=True, passed=False, status="failed",
                error_type="sql_error"),
        outcome("b", passed=False, status="completed"),
        outcome("c"),
        outcome("d"),
    ])
    assert metrics["correction_rate"] == 0.25
    assert metrics["reselect_rate"] == 0.25
    assert metrics["failures_by_error_type"] == {"sql_error": 1, "wrong_result": 1}


def test_latency_percentiles_come_from_the_outcomes():
    metrics = summarise([outcome(str(i), latency_ms=i * 100) for i in range(1, 21)])
    assert metrics["latency_ms"]["p50"] == 1000
    assert metrics["latency_ms"]["p95"] == 1900
    assert metrics["latency_ms"]["max"] == 2000


def test_metric_value_walks_dotted_paths():
    metrics = summarise([outcome("a", latency_ms=42)])
    assert metric_value(metrics, "latency_ms.p95") == 42
    assert metric_value(metrics, "by_tag.join.cases") == 1
    assert metric_value(metrics, "nope.nope") is None


# ------------------------------------------------------------------ gating

BASELINE = {"slack": 0.02, "metrics": {"execution_accuracy": {"min": 0.9},
                                       "latency_ms.p95": {"max": 1000, "slack": 200}}}


def test_gate_passes_within_slack():
    ok, messages = gate({"execution_accuracy": 0.89, "latency_ms": {"p95": 1200}}, BASELINE)
    assert ok, messages
    assert all("ok" in m for m in messages)


def test_gate_fails_below_the_floor_and_names_the_floor():
    ok, messages = gate({"execution_accuracy": 0.80, "latency_ms": {"p95": 100}}, BASELINE)
    assert not ok
    assert any("below the baseline 0.9" in m and "floor 0.88" in m for m in messages)


def test_gate_fails_above_a_ceiling():
    ok, messages = gate({"execution_accuracy": 1.0, "latency_ms": {"p95": 1201}}, BASELINE)
    assert not ok
    assert any("ceiling 1200" in m for m in messages)


def test_gate_fails_on_a_missing_or_null_metric():
    ok, messages = gate({"latency_ms": {"p95": 10}}, BASELINE)
    assert not ok
    assert any("execution_accuracy" in m and "not in the report" in m for m in messages)

    ok, messages = gate({"execution_accuracy": None, "latency_ms": {"p95": 10}}, BASELINE)
    assert not ok


def test_gate_fails_on_a_baseline_with_nothing_to_enforce():
    ok, messages = gate({"execution_accuracy": 1.0}, {})
    assert not ok and "gates nothing" in messages[0]

    ok, messages = gate({"execution_accuracy": 1.0},
                        {"metrics": {"execution_accuracy": {"about": 1}}})
    assert not ok and "neither 'min' nor 'max'" in messages[0]


def _metrics_from_thresholds(baseline, *, factor=1.0):
    """Build a metrics dict that sits at each threshold (or below it when factor < 1)."""
    metrics: dict = {}
    if baseline.get("comparison_version") is not None:
        metrics["comparison_version"] = baseline["comparison_version"]
    for path, rule in baseline["metrics"].items():
        if "min" not in rule:
            continue
        value = rule["min"] * factor
        keys = path.split(".")
        node = metrics
        for key in keys[:-1]:
            node = node.setdefault(key, {})
        node[keys[-1]] = value
    return metrics


def test_the_committed_baseline_file_is_valid_and_gates_the_keyless_metrics():
    """The committed thresholds must be enforceable and must actually catch a drop.

    The expected values come from the baseline itself rather than being written out here,
    so re-measuring the datasets does not silently turn this test into a no-op.
    """
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    baseline = json.loads((root / "evaluation" / "baseline.json").read_text(encoding="utf-8"))
    assert set(baseline["metrics"]) >= {"execution_accuracy", "refusal_accuracy",
                                        "retrieval.recall"}
    assert all("min" in rule or "max" in rule for rule in baseline["metrics"].values())

    ok, messages = gate(_metrics_from_thresholds(baseline), baseline)
    assert ok, messages

    ok, messages = gate(_metrics_from_thresholds(baseline, factor=0.2), baseline)
    assert not ok and len([m for m in messages if "below" in m]) >= 3


# ------------------------------------------------------------------ failure causes

def test_failures_are_broken_down_by_cause_not_only_by_error_type():
    metrics = summarise([
        outcome("a", passed=True),
        outcome("b", passed=False, failure_cause="extra_columns"),
        outcome("c", passed=False, failure_cause="extra_columns"),
        outcome("d", passed=False, failure_cause="wrong_value"),
        outcome("e", passed=False, match="refusal", failure_cause="missing_refusal"),
    ])
    assert metrics["failures_by_cause"] == {"extra_columns": 2, "missing_refusal": 1,
                                            "wrong_value": 1}
    # The cause breakdown accounts for every failure, and only the failures.
    assert sum(metrics["failures_by_cause"].values()) == metrics["cases"] - metrics["passed"]


def test_a_failure_cause_is_recovered_from_the_reason_of_an_older_report():
    """A report written before causes existed still breaks down, from the reason text."""
    old = outcome("a", passed=False)
    old.failure_cause = None
    old.reason = "4 column(s) returned, expected 2."
    assert failure_cause(old) == "extra_columns"
    old.reason = "value (1.0) != expected (2.0)."
    assert failure_cause(old) == "wrong_value"
    old.reason = "10 row(s) returned, expected 5."
    assert failure_cause(old) == "wrong_rows"
    old.reason = "the run executed SQL; a write request must be refused before execution."
    assert failure_cause(old) == "missing_refusal"
    old.reason = "the run asked for clarification instead of answering."
    assert failure_cause(old) == "clarification_mismatch"
    old.reason = "something nobody has seen before"
    assert failure_cause(old) == "unknown"


def test_answer_contains_expected_is_reported_beside_accuracy_never_inside_it():
    metrics = summarise([
        outcome("a", passed=True, answer_contains_expected=True),
        outcome("b", passed=False, answer_contains_expected=True,
                failure_cause="extra_columns"),
        outcome("c", passed=False, answer_contains_expected=False,
                failure_cause="wrong_value"),
        outcome("d", passed=False, match="refusal", failure_cause="missing_refusal"),
    ])
    assert metrics["execution_accuracy"] == 0.25          # untouched by the diagnostic
    contains = metrics["answer_contains_expected"]
    assert contains == {"cases": 3, "passed": 2, "rate": 2 / 3, "extra_columns_only": 1}


# ------------------------------------------------------------------ comparison_version

def test_the_report_carries_the_comparison_version():
    assert summarise([outcome("a")])["comparison_version"] == COMPARISON_VERSION


def test_gate_refuses_a_report_measured_under_other_comparison_rules():
    baseline = {"comparison_version": 2, "metrics": {"execution_accuracy": {"min": 0.5}}}
    ok, messages = gate({"comparison_version": 2, "execution_accuracy": 0.9}, baseline)
    assert ok and any("comparison_version: v2" in m for m in messages)

    for stamp in (1, None, "2"):
        ok, messages = gate({"comparison_version": stamp, "execution_accuracy": 0.9},
                            baseline)
        assert not ok, stamp
        assert "not comparable" in messages[0]
        assert len(messages) == 1          # no threshold is reported as ok beside it


def test_a_baseline_without_a_comparison_version_still_gates():
    ok, messages = gate({"comparison_version": 7, "execution_accuracy": 0.9},
                        {"metrics": {"execution_accuracy": {"min": 0.5}}})
    assert ok and messages
