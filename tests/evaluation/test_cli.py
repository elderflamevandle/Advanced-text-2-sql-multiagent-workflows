"""The CLI surface: exit codes, the gate command and the progress line."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from evaluation.cli import _progress_printer, _split, build_parser, main
from evaluation.runner import CaseOutcome

# configure_logging() quietens the pipeline's loggers process-wide, which is right for a
# CLI and wrong to leave behind in a test process: it silenced an unrelated logging
# assertion in tests/vector when this file ran first. Put every level back afterwards.
_QUIETENED = ("database", "agents", "catalog", "graph", "llm", "evaluation", "api",
              "memory", "vector", "httpx")


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    before = {name: logging.getLogger(name).level for name in _QUIETENED}
    root_level, root_handlers = root.level, list(root.handlers)
    yield
    for name, level in before.items():
        logging.getLogger(name).setLevel(level)
    root.setLevel(root_level)
    root.handlers[:] = root_handlers

BASELINE = {"slack": 0.0, "metrics": {"execution_accuracy": {"min": 0.9}}}
REPORT = {"mode": "none", "metrics": {"execution_accuracy": 0.95}, "outcomes": []}


def _write(tmp_path, name, data) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_gate_exits_zero_when_the_report_clears_the_baseline(tmp_path, capsys):
    code = main(["gate", "--report", str(_write(tmp_path, "r.json", REPORT)),
                 "--baseline", str(_write(tmp_path, "b.json", BASELINE))])
    assert code == 0
    assert "gate: PASS" in capsys.readouterr().out


def test_gate_exits_one_when_a_metric_dropped(tmp_path, capsys):
    report = {"mode": "none", "metrics": {"execution_accuracy": 0.5}, "outcomes": []}
    code = main(["gate", "--report", str(_write(tmp_path, "r.json", report)),
                 "--baseline", str(_write(tmp_path, "b.json", BASELINE))])
    assert code == 1
    out = capsys.readouterr().out
    assert "gate: FAIL" in out and "below the baseline" in out


def test_gate_on_a_missing_file_is_an_error_exit_not_a_traceback(tmp_path, capsys):
    assert main(["gate", "--report", str(tmp_path / "nope.json")]) == 2
    assert "error:" in capsys.readouterr().err


def test_run_without_a_key_in_real_mode_exits_two(tmp_path, monkeypatch, capsys):
    for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "OLLAMA_BASE_URL", "OLLAMA_HOST"):
        monkeypatch.delenv(name, raising=False)
    from tests.evaluation.helpers import write_dataset

    code = main(["run", "--datasets", str(write_dataset(tmp_path)), "--llm", "real"])
    assert code == 2
    assert "GROQ_API_KEY" in capsys.readouterr().err


def test_the_parser_knows_the_contract_s_flags():
    parser = build_parser()
    args = parser.parse_args(["run", "--datasets", "a.yaml", "--datasets", "b.yaml",
                              "--llm", "none", "--tags", "join,date", "--limit", "5",
                              "--out", "o", "--concurrency", "2", "--timeout", "30"])
    assert args.datasets == ["a.yaml", "b.yaml"]
    assert args.llm == "none" and args.limit == 5 and args.concurrency == 2
    assert _split(args.tags) == ("join", "date")
    assert parser.parse_args(["gate", "--report", "r.json"]).baseline.endswith(
        "baseline.json")
    assert parser.parse_args(["retrieval"]).func is not None


def test_progress_printer_writes_one_line_per_case_in_a_log(capsys):
    import io

    stream = io.StringIO()
    progress = _progress_printer(stream, every=2)
    for index in range(1, 5):
        progress(index, 4, CaseOutcome(case_id=f"c{index}", dataset="d", passed=True,
                                       reason=""))
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2, lines
    assert "[4/4] passed 4" in lines[-1]
    assert "\r" not in stream.getvalue(), "no carriage returns when the output is not a tty"


def test_resume_skips_the_cases_that_already_passed(tmp_path, capsys):
    from tests.evaluation.helpers import write_dataset

    dataset_path = write_dataset(tmp_path)
    previous = {"mode": "fake", "metrics": {}, "outcomes": [
        {"case_id": "t-count", "dataset": "tmpset", "passed": True, "reason": "",
         "match": "scalar", "tags": ["aggregate"], "difficulty": "easy",
         "status": "completed", "latency_ms": 10, "tables_selected": ["customers"]},
        {"case_id": "t-names", "dataset": "tmpset", "passed": False, "reason": "wrong",
         "match": "set", "tags": [], "difficulty": "easy", "status": "completed"},
    ]}
    code = main(["run", "--datasets", str(dataset_path), "--llm", "none", "--quiet",
                 "--resume", str(_write(tmp_path, "prev.json", previous)),
                 "--out", str(tmp_path / "out")])
    assert code == 0
    out = capsys.readouterr().out
    assert "resuming: 1 case(s) already passed" in out
    report = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
    ids = [o["case_id"] for o in report["outcomes"]]
    assert "t-count" in ids, "a carried-over pass must stay in the report"
    assert any("resumed from" in note for note in report["environment"]["notes"])
