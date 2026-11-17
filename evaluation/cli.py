"""``python -m evaluation ...``: run a golden set, measure retrieval, or gate on a baseline.

    python -m evaluation run --datasets evaluation/datasets/chinook.yaml --llm real --out out/
    python -m evaluation run --datasets evaluation/datasets --llm none --out out/
    python -m evaluation retrieval --datasets evaluation/datasets/chinook.yaml
    python -m evaluation gate --report out/report.json --baseline evaluation/baseline.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from evaluation.dataset import load_datasets
from evaluation.report import (compare_to_baseline, load_baseline, load_report, write_json,
                               write_markdown)
from evaluation.metrics import summarise
from evaluation.runner import (DEFAULT_CONCURRENCY, DEFAULT_TIMEOUT, outcomes_from_dicts,
                               run)

DEFAULT_BASELINE = "evaluation/baseline.json"


def configure_logging(verbose: bool) -> None:
    """One progress line, not a wall of logs: the pipeline's own warnings (blocked-query
    audits, retriever fallbacks) are quietened unless --verbose is given."""
    import logging

    logging.basicConfig(level=logging.DEBUG if verbose else logging.ERROR,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    if not verbose:
        for name in ("database", "agents", "catalog", "graph", "llm", "evaluation", "api",
                     "memory", "vector", "httpx"):
            logging.getLogger(name).setLevel(logging.ERROR)


def _progress_printer(stream=None, every: int = 10):
    """One line, rewritten in place on a terminal; every Nth case in a log file."""
    stream = stream or sys.stderr
    interactive = bool(getattr(stream, "isatty", lambda: False)())
    state = {"passed": 0}

    def progress(done: int, total: int, outcome) -> None:
        if outcome.passed:
            state["passed"] += 1
        if not interactive and done % every and done != total:
            return
        mark = "ok  " if outcome.passed else "FAIL"
        line = (f"[{done}/{total}] passed {state['passed']}  last: {outcome.case_id} "
                f"{mark} ({outcome.latency_ms} ms)")
        stream.write(("\r" + line[:118].ljust(118)) if interactive else (line + "\n"))
        stream.flush()
        if done == total and interactive:
            stream.write("\n")
            stream.flush()

    return progress


def _split(value) -> tuple[str, ...]:
    if not value:
        return ()
    items: list[str] = []
    for chunk in value:
        items.extend(part.strip() for part in str(chunk).split(",") if part.strip())
    return tuple(items)


def _resume_filter(args, datasets):
    """Cases still to run after a previous report, plus the outcomes to carry over."""
    previous = load_report(args.resume)
    done = outcomes_from_dicts(previous.get("outcomes") or [])
    passed = {o.case_id for o in done if o.passed}
    carry = [o for o in done if o.passed]
    todo = [case.id for dataset in datasets
            for case in dataset.select(tags=_split(args.tags), limit=args.limit,
                                       case_ids=_split(args.case_ids))
            if case.id not in passed]
    return tuple(todo), carry


def cmd_run(args) -> int:
    configure_logging(args.verbose)
    datasets = load_datasets(_split(args.datasets) or [Path("evaluation/datasets")])
    case_ids = _split(args.case_ids)
    carry: list = []
    if args.resume:
        case_ids, carry = _resume_filter(args, datasets)
        print(f"resuming: {len(carry)} case(s) already passed, {len(case_ids)} to run")
        if not case_ids:
            print("nothing left to run.")
    report = run(datasets, llm=args.llm, concurrency=args.concurrency, tags=_split(args.tags),
                 limit=args.limit, case_ids=case_ids, timeout=args.timeout,
                 model=args.model, progress=None if args.quiet else _progress_printer())
    if carry:
        retrieval = report.metrics.get("retrieval")
        report.outcomes = carry + report.outcomes
        report.metrics = summarise(report.outcomes)
        if retrieval:
            report.metrics["retrieval"] = retrieval
        report.environment.setdefault("notes", []).append(
            f"resumed from {args.resume}: {len(carry)} case(s) were carried over as passes "
            "and not re-run.")
    metrics = report.metrics
    print(f"mode={report.mode} cases={metrics['cases']} passed={metrics['passed']} "
          f"execution_accuracy={metrics['execution_accuracy']:.3f}")
    if not report.environment.get("accuracy_is_meaningful"):
        print(f"note: {report.environment.get('accuracy_warning', '')}")
    for note in report.environment.get("notes") or []:
        print(f"note: {note}")
    if args.out:
        out = Path(args.out)
        write_json(report, out / "report.json")
        write_markdown(report, out / "report.md")
        print(f"wrote {out / 'report.json'} and {out / 'report.md'}")
    if args.gate:
        ok, messages = compare_to_baseline(report, load_baseline(args.gate))
        for message in messages:
            print(f"gate: {message}")
        return 0 if ok else 1
    return 0


def cmd_retrieval(args) -> int:
    """Retrieval accuracy only (package C). No model, no key."""
    datasets = load_datasets(_split(args.datasets) or [Path("evaluation/datasets")])
    try:
        from evaluation.retrieval import evaluate_retrieval, summarise_retrieval
    except ImportError:
        print("evaluation/retrieval.py is not available in this checkout (package C owns "
              "it). Run 'python -m evaluation run --llm none' for the recall numbers the "
              "harness can compute on its own.", file=sys.stderr)
        return 2
    from evaluation.runner import prepared_dataset

    failed = 0
    for dataset in datasets:
        with prepared_dataset(dataset) as (tenant_id, _connection_id):
            outcomes = list(evaluate_retrieval(dataset, tenant_id=tenant_id))
        summary = summarise_retrieval(outcomes)
        print(f"{dataset.name}: {json.dumps(summary, default=str)}")
        if not outcomes:
            failed += 1
    return 1 if failed else 0


def cmd_gate(args) -> int:
    report = load_report(args.report)
    ok, messages = compare_to_baseline(report, load_baseline(args.baseline))
    for message in messages:
        print(f"gate: {message}")
    print("gate: PASS" if ok else "gate: FAIL")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evaluation",
                                     description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run golden-set cases")
    run_parser.add_argument("--datasets", action="append", default=[],
                            help="dataset file(s) or a directory (default evaluation/datasets)")
    run_parser.add_argument("--llm", choices=("real", "fake", "none"), default="real")
    run_parser.add_argument("--tags", action="append", default=[], help="only cases with a tag")
    run_parser.add_argument("--limit", type=int, default=None, help="first N cases per dataset")
    run_parser.add_argument("--case-ids", action="append", default=[], help="only these ids")
    run_parser.add_argument("--out", default=None, help="directory for report.json/report.md")
    run_parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    run_parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                            help="seconds per case")
    run_parser.add_argument("--model", default=None, help="label for the report only")
    run_parser.add_argument("--gate", default=None,
                            help="baseline file: gate this run and exit non-zero on a drop")
    run_parser.add_argument("--resume", default=None,
                            help="a previous report.json: skip the cases that passed in it "
                                 "and carry them into the new report")
    run_parser.add_argument("--quiet", action="store_true", help="no progress line")
    run_parser.add_argument("--verbose", action="store_true",
                            help="pipeline logs instead of a quiet progress line")
    run_parser.set_defaults(func=cmd_run)

    retrieval_parser = subparsers.add_parser("retrieval", help="retrieval accuracy (package C)")
    retrieval_parser.add_argument("--datasets", action="append", default=[])
    retrieval_parser.set_defaults(func=cmd_retrieval)

    gate_parser = subparsers.add_parser("gate", help="compare a report with the baseline")
    gate_parser.add_argument("--report", required=True)
    gate_parser.add_argument("--baseline", default=DEFAULT_BASELINE)
    gate_parser.set_defaults(func=cmd_gate)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (RuntimeError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":   # pragma: no cover
    raise SystemExit(main())
