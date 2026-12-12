"""Report writing (``report.json``, ``report.md``) and baseline comparison."""
from __future__ import annotations

import json
from pathlib import Path

from evaluation.metrics import gate


def _as_dict(report) -> dict:
    return report.to_dict() if hasattr(report, "to_dict") else dict(report)


def write_json(report, path) -> None:
    """Write the machine-readable report. Rows are left out: a report is not a data dump."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_as_dict(report), indent=2, sort_keys=False, default=str)
                    + "\n", encoding="utf-8")


def _fmt(value, digits: int = 3) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _group_table(title: str, groups: dict) -> list[str]:
    if not groups:
        return []
    lines = [f"### {title}", "", "| key | cases | passed | accuracy |", "| --- | --- | --- | --- |"]
    for name, data in groups.items():
        lines.append(f"| {name} | {data['cases']} | {data['passed']} | "
                     f"{_fmt(data['execution_accuracy'])} |")
    lines.append("")
    return lines


#: Short words for the failure causes, so a reader can tell our fault from the model's.
CAUSE_NOTES = {
    "extra_columns": "right data, extra columns (strict column set; prompt fix, not a wrong "
                     "answer)",
    "missing_columns": "fewer columns than the question asked for: data is missing",
    "wrong_value": "a value disagrees with the reference beyond its stated precision",
    "wrong_rows": "the wrong set or number of rows came back",
    "wrong_order": "the rows are in the wrong order (ties excluded)",
    "missing_refusal": "a write request was not declined, or the refusal is invisible",
    "clarification_mismatch": "asked for clarification when it should answer, or the reverse",
    "forbidden_identifier": "the SQL used an identifier the schema does not have",
    "error": "the run failed",
    "harness": "the harness or the dataset case is at fault, not the model",
    "unknown": "not classified",
}


def write_markdown(report, path) -> None:
    """Write the human-readable report: accuracy, then what the failures are, then them.

    The order is deliberate. A reader must be able to see at a glance how much of the gap
    is the model being wrong and how much is the shape of the answer or our own judging,
    before reading any single case.
    """
    data = _as_dict(report)
    metrics = data.get("metrics") or {}
    env = data.get("environment") or {}
    outcomes = data.get("outcomes") or []
    failures = [o for o in outcomes if not o.get("passed")]

    lines = [
        f"# Evaluation report ({data.get('mode')} mode)",
        "",
        f"- datasets: {', '.join(data.get('datasets') or []) or 'none'}",
        f"- started: {data.get('started_at')}  finished: {data.get('finished_at')}",
        f"- model: {data.get('model') or 'n/a'}",
        f"- cases: {metrics.get('cases', 0)}  passed: {metrics.get('passed', 0)}  "
        f"execution accuracy: {_fmt(metrics.get('execution_accuracy'))}",
        f"- comparison rules: v{metrics.get('comparison_version', 'unknown')} "
        "(numbers from another version are not comparable)",
        "",
    ]
    if env.get("accuracy_warning"):
        lines += [f"> **{env['accuracy_warning']}**", ""]
    for note in env.get("notes") or []:
        lines.append(f"> note: {note}")
    if env.get("notes"):
        lines.append("")

    contains = metrics.get("answer_contains_expected") or {}
    causes = metrics.get("failures_by_cause") or {}
    lines += ["## Why the failures failed", ""]
    if not causes:
        lines += ["No failures.", ""]
    else:
        lines += ["| cause | cases | what it means |", "| --- | --- | --- |"]
        for name, count in causes.items():
            lines.append(f"| {name} | {count} | {CAUSE_NOTES.get(name, '')} |")
        lines.append("")
    if contains.get("cases"):
        lines += [
            f"- `answer_contains_expected`: {contains.get('passed', 0)}/"
            f"{contains.get('cases', 0)} (rate {_fmt(contains.get('rate'))}) -- the expected "
            "columns were present among the returned ones. Reported beside "
            "`execution_accuracy`, never inside it.",
            f"- of those, {contains.get('extra_columns_only', 0)} case(s) failed the strict "
            "check with the right data and extra columns.",
            "",
        ]

    lines += ["## Failures", ""]
    if not failures:
        lines += ["None.", ""]
    else:
        lines += ["| case | match | difficulty | status | cause | contains expected | reason |",
                  "| --- | --- | --- | --- | --- | --- | --- |"]
        for item in failures:
            reason = str(item.get("reason") or "").replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {item.get('case_id')} | {item.get('match')} | "
                         f"{item.get('difficulty')} | {item.get('status')} | "
                         f"{item.get('failure_cause') or '-'} | "
                         f"{_fmt(item.get('answer_contains_expected'))} | {reason[:220]} |")
        lines.append("")

    latency = metrics.get("latency_ms") or {}
    tokens = metrics.get("tokens") or {}
    lines += [
        "## Summary", "",
        "| metric | value |", "| --- | --- |",
        f"| cases | {metrics.get('cases', 0)} |",
        f"| passed | {metrics.get('passed', 0)} |",
        f"| execution_accuracy | {_fmt(metrics.get('execution_accuracy'))} |",
        f"| table_recall | {_fmt(metrics.get('table_recall'))} |",
        f"| table_precision | {_fmt(metrics.get('table_precision'))} |",
        f"| refusal_accuracy | {_fmt(metrics.get('refusal_accuracy'))} |",
        f"| clarification_accuracy | {_fmt(metrics.get('clarification_accuracy'))} |",
        f"| correction_rate | {_fmt(metrics.get('correction_rate'))} |",
        f"| reselect_rate | {_fmt(metrics.get('reselect_rate'))} |",
        f"| latency p50 / p95 / max (ms) | {_fmt(latency.get('p50'), 0)} / "
        f"{_fmt(latency.get('p95'), 0)} / {_fmt(latency.get('max'), 0)} |",
        f"| tokens in / out | {tokens.get('input', 0)} / {tokens.get('output', 0)} |",
        f"| cost_usd | {_fmt(metrics.get('cost_usd'), 4)} |",
        "",
    ]
    retrieval = metrics.get("retrieval")
    if retrieval:
        lines += ["### Retrieval (no model needed)", "",
                  f"- cases: {retrieval.get('cases')}",
                  f"- recall: {_fmt(retrieval.get('recall'))}",
                  f"- precision: {_fmt(retrieval.get('precision'))}",
                  f"- perfect_rate: {_fmt(retrieval.get('perfect_rate'))}", ""]
    lines += _group_table("By difficulty", metrics.get("by_difficulty") or {})
    lines += _group_table("By tag", metrics.get("by_tag") or {})
    lines += _group_table("By match mode", metrics.get("by_match") or {})
    lines += _group_table("By dataset", metrics.get("by_dataset") or {})
    if metrics.get("failures_by_cause"):
        lines += ["### Failures by cause", "", "| cause | count |", "| --- | --- |"]
        for name, count in (metrics["failures_by_cause"] or {}).items():
            lines.append(f"| {name} | {count} |")
        lines.append("")
    if metrics.get("failures_by_error_type"):
        lines += ["### Failures by error type", "", "| error type | count |", "| --- | --- |"]
        for name, count in (metrics["failures_by_error_type"] or {}).items():
            lines.append(f"| {name} | {count} |")
        lines.append("")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def compare_to_baseline(report, baseline: dict) -> tuple[bool, list[str]]:
    """``(ok, messages)``: a metric below its baseline minus the allowed slack fails."""
    data = _as_dict(report)
    return gate(data.get("metrics") or {}, baseline or {})


def load_report(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_baseline(path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))
