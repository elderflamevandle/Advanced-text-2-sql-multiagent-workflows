"""Metric arithmetic over ``CaseOutcome`` objects, and baseline gating arithmetic.

Conventions worth knowing before reading a number from here:

* ``execution_accuracy`` is ``passed / cases`` over the outcomes handed in. In ``--llm
  none`` mode only the cases that can run without a model are handed in, so the number
  describes those cases and the report says so.
* ``table_recall`` / ``table_precision`` are means over the cases that declared
  ``expected_tables``; cases without them are left out rather than counted as 1.0.
* ``cost_usd`` is ``None``, never ``0.0``, as soon as one case with real token usage
  reports an unknown cost (an unpriced model). Cases with no LLM call at all do not make
  the total unknown.
* ``failures_by_cause`` splits the failures by *what went wrong*, as
  ``evaluation.compare`` classified each verdict: ``extra_columns`` and ``wrong_order``
  are usually ours (how we judge or how the prompt shapes the answer), ``wrong_value``,
  ``wrong_rows`` and ``missing_refusal`` are the model's. An older report with no cause on
  its outcomes is classified from the reason text instead, so the breakdown still works.
* ``answer_contains_expected`` is a **diagnostic beside** ``execution_accuracy``, never
  inside it: ``rate`` over the cases where the question applies, and ``extra_columns_only``
  counting the cases that failed the strict check while carrying all the expected cells.
* ``comparison_version`` stamps the rules the numbers were measured under
  (``compare.COMPARISON_VERSION``). ``gate`` refuses a report measured under another one.
* Percentiles use the nearest-rank method on the sorted sample (p50 of 4 samples is the
  2nd value). No interpolation, so a percentile is always an observed latency.
"""
from __future__ import annotations

import math
import re
from collections import Counter

from evaluation.compare import COMPARISON_VERSION

_STATUS_FAIL = ("failed", "error")

#: Reason-text patterns, for an outcome that carries no ``failure_cause`` (an old report).
_CAUSE_PATTERNS = (
    ("extra_columns", r"column\(s\) returned, expected"),   # direction unknown from text
    ("wrong_rows", r"row\(s\) returned, expected|row count \d+ != expected|returned \d+ row"),
    ("wrong_order", r"row order matters|expected at this rank"),
    ("clarification_mismatch", r"clarification"),
    ("missing_refusal", r"refus|executed SQL"),
    ("forbidden_identifier", r"forbidden identifier"),
    ("harness", r"expected_sql|expected rows could not be produced"),
    ("wrong_value", r"!= expected|is not in the expected result"),
)


def failure_cause(outcome) -> str:
    """The cause of one failure: the comparison's own classification where there is one."""
    cause = getattr(outcome, "failure_cause", None)
    if cause:
        return str(cause)
    status = getattr(outcome, "status", "") or ""
    reason = str(getattr(outcome, "reason", "") or "")
    for name, pattern in _CAUSE_PATTERNS:
        if re.search(pattern, reason, re.IGNORECASE):
            return name
    if status in _STATUS_FAIL:
        return "error"
    return "unknown"


def percentile(values, fraction: float):
    """Nearest-rank percentile of ``values`` (0.5 -> p50). None for an empty sample."""
    data = sorted(float(v) for v in values if v is not None)
    if not data:
        return None
    rank = max(1, math.ceil(fraction * len(data)))
    return data[min(rank, len(data)) - 1]


def _mean(values):
    data = [float(v) for v in values if v is not None]
    return (sum(data) / len(data)) if data else None


def _accuracy(outcomes) -> float:
    total = len(outcomes)
    if not total:
        return 0.0
    return sum(1 for o in outcomes if o.passed) / total


def _group(outcomes, key):
    groups: dict[str, list] = {}
    for outcome in outcomes:
        value = key(outcome)
        for name in (value if isinstance(value, (list, tuple)) else [value]):
            if name:
                groups.setdefault(str(name), []).append(outcome)
    return {
        name: {"cases": len(items), "passed": sum(1 for o in items if o.passed),
               "execution_accuracy": _accuracy(items)}
        for name, items in sorted(groups.items())
    }


def _match_subset(outcomes, mode):
    return [o for o in outcomes if getattr(o, "match", "") == mode]


def summarise(outcomes) -> dict:
    """The metrics block of a run report (see ``docs/phase4-contracts.md``)."""
    outcomes = list(outcomes)
    latencies = [o.latency_ms for o in outcomes if o.latency_ms is not None]
    input_tokens = sum(int(o.input_tokens or 0) for o in outcomes)
    output_tokens = sum(int(o.output_tokens or 0) for o in outcomes)

    unknown_cost = any(
        o.cost_usd is None and (int(o.input_tokens or 0) + int(o.output_tokens or 0)) > 0
        for o in outcomes)
    cost = None if unknown_cost else round(
        sum(float(o.cost_usd or 0.0) for o in outcomes), 6)

    refusals = _match_subset(outcomes, "refusal")
    clarifications = _match_subset(outcomes, "clarification")

    failures = Counter()
    for outcome in outcomes:
        if outcome.passed:
            continue
        failures[outcome.error_type or ("wrong_result" if outcome.status == "completed"
                                       else outcome.status or "unknown")] += 1

    causes = Counter(failure_cause(o) for o in outcomes if not o.passed)
    contains = [o for o in outcomes
                if getattr(o, "answer_contains_expected", None) is not None]
    contained = [o for o in contains if o.answer_contains_expected]

    return {
        "cases": len(outcomes),
        "passed": sum(1 for o in outcomes if o.passed),
        "execution_accuracy": _accuracy(outcomes),
        "comparison_version": COMPARISON_VERSION,
        "failures_by_cause": dict(sorted(causes.items())),
        "answer_contains_expected": {
            "cases": len(contains),
            "passed": len(contained),
            "rate": (len(contained) / len(contains)) if contains else None,
            "extra_columns_only": sum(1 for o in contained if not o.passed),
        },
        "table_recall": _mean(o.table_recall for o in outcomes),
        "table_precision": _mean(o.table_precision for o in outcomes),
        "by_tag": _group(outcomes, lambda o: tuple(getattr(o, "tags", ()) or ())),
        "by_difficulty": _group(outcomes, lambda o: getattr(o, "difficulty", "") or "unknown"),
        "by_dataset": _group(outcomes, lambda o: o.dataset),
        "by_match": _group(outcomes, lambda o: getattr(o, "match", "") or "unknown"),
        "refusal_accuracy": _accuracy(refusals) if refusals else None,
        "clarification_accuracy": _accuracy(clarifications) if clarifications else None,
        "correction_rate": (sum(1 for o in outcomes if (o.retries or 0) > 0) / len(outcomes)
                            if outcomes else 0.0),
        "reselect_rate": (sum(1 for o in outcomes if o.reselected) / len(outcomes)
                          if outcomes else 0.0),
        "latency_ms": {
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "max": max(latencies) if latencies else None,
        },
        "tokens": {"input": input_tokens, "output": output_tokens,
                   "total": input_tokens + output_tokens,
                   "per_case": round((input_tokens + output_tokens) / len(outcomes), 2)
                   if outcomes else 0.0},
        "cost_usd": cost,
        "failures_by_error_type": dict(sorted(failures.items())),
        "status_counts": dict(sorted(Counter(o.status for o in outcomes).items())),
    }


# --------------------------------------------------------------------------- gating

def metric_value(metrics: dict, name: str):
    """Look a metric up by dotted path, e.g. ``latency_ms.p95`` or ``by_tag.join.passed``."""
    node = metrics
    for part in str(name).split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node


def gate(metrics: dict, baseline: dict) -> tuple[bool, list[str]]:
    """Check ``metrics`` against a baseline document. Returns ``(ok, messages)``.

    Baseline format (``evaluation/baseline.json``)::

        {"slack": 0.02,                      # default slack for every threshold
         "metrics": {
            "execution_accuracy": {"min": 0.9},              # may not drop below 0.9-slack
            "latency_ms.p95":     {"max": 9000, "slack": 1000},   # may not rise above max+slack
            "cases":              {"min": 40, "slack": 0}}}
    """
    messages: list[str] = []
    ok = True
    wanted_version = baseline.get("comparison_version")
    if wanted_version is not None:
        found = metrics.get("comparison_version")
        if found != wanted_version:
            return False, [
                f"comparison_version: the report was measured with comparison rules "
                f"v{found!r}, the baseline was recorded under v{wanted_version!r}. The two "
                "sets of numbers are not comparable: re-measure, then update the baseline "
                "in the same commit."]
        messages.append(f"comparison_version: v{found}. ok")

    default_slack = float(baseline.get("slack", 0.0) or 0.0)
    thresholds = baseline.get("metrics") or {}
    if not isinstance(thresholds, dict) or not thresholds:
        return False, ["the baseline file has no 'metrics' thresholds, so it gates nothing."]

    for name, spec in sorted(thresholds.items()):
        if not isinstance(spec, dict):
            ok = False
            messages.append(f"{name}: threshold must be an object with 'min' or 'max'.")
            continue
        value = metric_value(metrics, name)
        if value is None:
            ok = False
            messages.append(f"{name}: not in the report (or null), so it cannot be gated.")
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            ok = False
            messages.append(f"{name}: value {value!r} is not a number.")
            continue
        slack = float(spec.get("slack", default_slack) or 0.0)
        if "min" in spec:
            floor = float(spec["min"]) - slack
            if value < floor:
                ok = False
                messages.append(f"{name}: {value:.4g} is below the baseline "
                                f"{float(spec['min']):.4g} minus slack {slack:.4g} "
                                f"(floor {floor:.4g}).")
            else:
                messages.append(f"{name}: {value:.4g} >= floor {floor:.4g}. ok")
        if "max" in spec:
            ceiling = float(spec["max"]) + slack
            if value > ceiling:
                ok = False
                messages.append(f"{name}: {value:.4g} is above the baseline "
                                f"{float(spec['max']):.4g} plus slack {slack:.4g} "
                                f"(ceiling {ceiling:.4g}).")
            else:
                messages.append(f"{name}: {value:.4g} <= ceiling {ceiling:.4g}. ok")
        if "min" not in spec and "max" not in spec:
            ok = False
            messages.append(f"{name}: threshold has neither 'min' nor 'max'.")
    return ok, messages
