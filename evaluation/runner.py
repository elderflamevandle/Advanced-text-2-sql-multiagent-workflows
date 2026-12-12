"""Runs golden-set cases through the real pipeline.

How a case is executed
----------------------
Through **the API's query service functions** (``api.query_service``), not through HTTP
and not by re-implementing the state shape: ``build_initial_state`` builds exactly the
state a real request builds, ``graph_config`` namespaces the thread the same way, and
``build_result`` shapes the snapshot into exactly the result a client sees. The compiled
graph underneath is the real one (``graph.builder.build_graph``), so every case goes
through catalog-based table selection in ``schema_linker``, the safety scanner and row
limit in ``executor``, the correction loop, the formatter and the evaluator. The only
things the HTTP layer adds -- auth, rate limiting, admission control, SSE -- are not part
of answer quality, so they are left out.

Per dataset the harness registers the database in the real
``database.registry``, builds the real catalog (``catalog.builder.build_catalog`` with
``describe=False`` so a catalog build never spends model calls or makes ``--llm none``
need a key) and installs a real ``CatalogService`` through ``agents.services``. Each case
gets a fresh thread id, so cases are independent, and a case that raises is contained:
it becomes a failed outcome and the run carries on.

Expected rows come from ``expected_sql`` executed through the same connector stack
(``registry.get_manager``), read-only, and are never shown to the pipeline.

Run modes: ``real`` (real provider; the only mode whose accuracy means anything),
``fake`` (a scripted model, for testing the harness), ``none`` (no model at all: the
refusal cases that the safety scanner rejects before any model call, plus retrieval
recall).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import sys
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from evaluation.compare import (COMPARISON_VERSION, answer_contains_expected, check_case,
                                ordering_spec)
from evaluation.dataset import Case, Dataset
from evaluation.metrics import summarise

logger = logging.getLogger(__name__)

MAX_RESULT_ROWS = 5000           # rows kept for comparison (the pipeline's own cap is lower)
DEFAULT_TIMEOUT = 120.0
DEFAULT_CONCURRENCY = 4
RATE_LIMIT_BACKOFF_SECONDS = 5.0
_RATE_LIMIT_MARKERS = ("rate limit", "rate_limit", "429", "too many requests", "quota")

_CURRENT_CASE: ContextVar[Case | None] = ContextVar("eval_current_case", default=None)


@dataclass
class CaseOutcome:
    case_id: str
    dataset: str
    passed: bool
    reason: str
    sql: str | None = None
    rows: list[dict] | None = None
    row_count: int | None = None
    tables_selected: tuple[str, ...] = ()
    table_recall: float | None = None
    table_precision: float | None = None
    status: str = "error"
    error_type: str | None = None
    clarification_question: str | None = None
    retries: int = 0
    reselected: bool = False
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    trace_id: str | None = None
    #: Q3's user-facing refusal text when the run declined (absent until Q3 lands).
    refusal_reason: str | None = None
    #: Diagnostic, never part of execution_accuracy: were the expected columns present
    #: among the returned ones? (``evaluation.compare`` rule 15). None when not applicable.
    answer_contains_expected: bool | None = None
    #: Why the case failed, as the comparison itself classified it (compare.CAUSES).
    failure_cause: str | None = None
    # Added by package A on top of the contract (trailing, defaulted): the metrics module
    # needs the case's own match mode, tags and difficulty to group by them.
    match: str = ""
    tags: tuple[str, ...] = ()
    difficulty: str = ""
    question: str = ""

    def to_dict(self, *, with_rows: bool = False) -> dict:
        data = asdict(self)
        if not with_rows:
            data.pop("rows", None)
        data["tables_selected"] = list(self.tables_selected)
        data["tags"] = list(self.tags)
        return data


@dataclass
class RunReport:
    started_at: str
    finished_at: str
    mode: str
    model: str | None
    datasets: list[str]
    outcomes: list[CaseOutcome]
    metrics: dict
    environment: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "mode": self.mode,
            "model": self.model,
            "comparison_version": COMPARISON_VERSION,
            "datasets": list(self.datasets),
            "metrics": self.metrics,
            "environment": self.environment,
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


# --------------------------------------------------------------------------- helpers

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _is_rate_limit(text: str | None) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in _RATE_LIMIT_MARKERS)


def accuracy_is_meaningful(mode: str) -> bool:
    return mode == "real"


def provider_key_present() -> bool:
    return any(os.environ.get(name) for name in
               ("GROQ_API_KEY", "OPENAI_API_KEY", "OLLAMA_BASE_URL", "OLLAMA_HOST"))


def _executor_max_rows() -> int:
    from agents.nodes.executor import _get_max_rows

    try:
        return int(_get_max_rows())
    except Exception:  # noqa: BLE001
        return 1000


@contextlib.contextmanager
def _environment(extra: dict):
    saved = {k: os.environ.get(k) for k in extra}
    os.environ.update({k: v for k, v in extra.items() if v is not None})
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def prepared_dataset(dataset: Dataset, *, build_catalog: bool = True):
    """Register the dataset's database, build its catalog, install the services.

    Yields ``(tenant_id, connection_id)``. Everything is undone on the way out: the
    throwaway metadata store, the registry, the catalog service override and the catalog
    build pool.
    """
    db_path = dataset.resolved_db_path()
    if not Path(db_path).exists():
        raise FileNotFoundError(f"dataset '{dataset.name}': database not found at {db_path}")

    env = {"T2S_ALLOW_FILE_DATABASES": "true",
           "T2S_METADATA_URL": os.environ.get("T2S_METADATA_URL") or "sqlite://"}
    with _environment(env):
        from agents import services
        from catalog import builder as catalog_builder
        from catalog import jobs as catalog_jobs
        from catalog.service import CatalogService
        from catalog.store import set_catalog_store
        from database import metadata, registry

        # The registry and the catalog store both cache an engine; a throwaway metadata
        # store means both have to be dropped, here and on the way out.
        metadata.reset_engine()
        registry.set_registry(None)
        set_catalog_store(None)
        tenant_id = "eval-" + uuid.uuid4().hex[:12]
        reg = registry.get_registry()
        try:
            info = reg.register(tenant_id, f"eval-{dataset.name}", dataset.db_type,
                                {"db_path": db_path})
            if build_catalog:
                # describe=False: a catalog build must not spend model calls, and
                # --llm none must work with no key at all.
                status = catalog_builder.build_catalog(tenant_id, info.id, describe=False,
                                                       embedder=None, force=True)
                if status.state not in ("ready", "stale"):
                    raise RuntimeError(f"catalog build for '{dataset.name}' ended in state "
                                       f"{status.state}: {status.error}")
                services.use_catalog_service(CatalogService())
            services.use_memory_service(None)   # no query memory: examples must not leak
            yield tenant_id, info.id
        finally:
            services.reset_services_for_tests()
            with contextlib.suppress(Exception):
                catalog_jobs.shutdown(wait=True)
            with contextlib.suppress(Exception):
                reg.close_all()
            set_catalog_store(None)
            registry.set_registry(None)
            metadata.reset_engine()


def expected_rows_for(case: Case, tenant_id: str, connection_id: str):
    """Run ``expected_sql`` through the same connector stack. Returns rows or raises."""
    from database.registry import get_registry

    manager = get_registry().get_manager(tenant_id, connection_id)
    return list(manager.execute_query(case.expected_sql, max_rows=MAX_RESULT_ROWS))


def tie_pool_for(case: Case, tenant_id: str, connection_id: str):
    """The rows ``expected_sql`` would return without its ``LIMIT``, or None.

    Only for an ``ordered`` case whose reference ends in ``LIMIT n``: the last tie group
    may be a slice of a larger tie, and ``compare`` needs the whole tied set to judge it
    honestly (see ``compare`` rule 13). Never shown to the pipeline.
    """
    spec = ordering_spec(case.expected_sql)
    if case.match != "ordered" or spec is None or spec.limit is None:
        return None
    try:
        import sqlglot

        tree = sqlglot.parse_one(case.expected_sql)
        tree.find(sqlglot.exp.Select).set("limit", None)
        sql = tree.sql()
    except Exception:  # noqa: BLE001 - no pool is a strict comparison, never a looser one
        return None
    from database.registry import get_registry

    manager = get_registry().get_manager(tenant_id, connection_id)
    return list(manager.execute_query(sql, max_rows=MAX_RESULT_ROWS))


# --------------------------------------------------------------------------- fake model

_FAKE_PLAN = ('{"select": ["*"], "from": "%s", "joins": [], "where": [], "group_by": [], '
              '"order_by": [], "limit": null, "ctes": [], "complexity": "simple", '
              '"needs_clarification": %s, "clarification_question": "%s"}')


def default_fake_sql(case: Case) -> str | None:
    """What the scripted model "generates": the case's own expected_sql.

    Accuracy from this is meaningless by construction (the model is handed the answer) --
    it exercises the harness, the executor, the scanner and the comparison, which is what
    CI needs without a provider key.
    """
    return case.expected_sql


def fake_get_llm_factory(sql_for=None):
    """A drop-in for ``llm.fallback.get_llm`` that replies per node from a script."""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from llm.fallback import FallbackClient
    from llm.usage_tracker import UsageTracker

    sql_for = sql_for or default_fake_sql

    def reply(node: str) -> str:
        case = _CURRENT_CASE.get()
        if case is None:
            return "{}"
        if node == "gatekeeper":
            if case.match == "refusal":
                # Scripted as a model that does NOT catch it: the question reaches the
                # executor, where the safety scanner blocks the statement. That is the
                # path the refusal cases are there to exercise.
                return '{"category": "sql", "intent": "write request", "response": ""}'
            if case.match == "no_data":
                return ('{"category": "conversational", "intent": "unanswerable", '
                        '"response": "The schema holds no column for this, so it cannot '
                        'be answered from this database."}')
            return '{"category": "sql", "intent": "question", "response": ""}'
        if node == "query_planner":
            if case.match == "clarification":
                return _FAKE_PLAN % ("", "true",
                                     "Which of the two readings of the question do you mean?")
            return _FAKE_PLAN % ("", "false", "")
        if node in ("sql_generator", "correction_sql"):
            sql = sql_for(case)
            if not sql:
                return "SQL:\nSELECT 1 AS unanswerable\nEXPLANATION:\nNo SQL for this case."
            return f"SQL:\n{sql}\nEXPLANATION:\nScripted answer for {case.id}."
        if node == "correction_plan":
            return ('{"error_category": "syntax_error", "root_cause": "scripted", '
                    '"correction_steps": [], "affected_clauses": [], '
                    '"suggested_changes": {}, "confidence": "low"}')
        return f"Scripted answer for {case.id}."

    def get_llm(node: str, state: dict | None = None):
        message = AIMessage(
            content=reply(node),
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        model = GenericFakeChatModel(messages=iter([message] * 8))
        return FallbackClient(model, None, None, UsageTracker(), node_name=node, state=state)

    return get_llm


# --------------------------------------------------------------------------- one case

def _usage_totals(values: dict) -> tuple[int, int, float | None]:
    entries = values.get("usage_metadata") or []
    input_tokens = sum(int(e.get("input_tokens") or 0) for e in entries)
    output_tokens = sum(int(e.get("output_tokens") or 0) for e in entries)
    cost: float | None = 0.0
    for entry in entries:
        value = entry.get("estimated_cost_usd")
        if value is None:            # unpriced model: the total is unknown, not zero
            cost = None
            break
        if cost is not None:
            cost += float(value)
    return input_tokens, output_tokens, cost


def _recall_precision(selected, expected) -> tuple[float | None, float | None]:
    if not expected:
        return None, None
    want = {str(t).lower() for t in expected}
    got = {str(t).lower() for t in selected}
    recall = len(want & got) / len(want)
    precision = (len(want & got) / len(got)) if got else 0.0
    return recall, precision


async def _run_one(graph, case: Case, dataset: Dataset, tenant_id: str, connection_id: str,
                   *, timeout: float, expected_rows, tie_pool=None) -> CaseOutcome:
    from api import query_service as qs

    outcome = CaseOutcome(case_id=case.id, dataset=dataset.name, passed=False, reason="",
                          match=case.match, tags=case.tags, difficulty=case.difficulty,
                          question=case.question)
    state = qs.build_initial_state(case.question, tenant_id=tenant_id,
                                   connection_id=connection_id, db_type=dataset.db_type)
    config = qs.graph_config(tenant_id, uuid.uuid4().hex)
    started = time.perf_counter()
    token = _CURRENT_CASE.set(case)
    try:
        await asyncio.wait_for(graph.ainvoke(state, config=config), timeout=timeout)
        snapshot = await graph.aget_state(config)
    except asyncio.TimeoutError:
        outcome.latency_ms = int((time.perf_counter() - started) * 1000)
        outcome.status, outcome.error_type = "error", "timeout"
        outcome.reason = f"the case did not finish within {timeout:.0f}s."
        return outcome
    except Exception as exc:  # noqa: BLE001 - one broken case must not stop the run
        outcome.latency_ms = int((time.perf_counter() - started) * 1000)
        outcome.status, outcome.error_type = "error", type(exc).__name__
        outcome.reason = f"the harness raised {type(exc).__name__}: {str(exc)[:200]}"
        logger.warning("case %s raised %s", case.id, type(exc).__name__, exc_info=True)
        return outcome
    finally:
        _CURRENT_CASE.reset(token)

    outcome.latency_ms = int((time.perf_counter() - started) * 1000)
    values = dict(getattr(snapshot, "values", None) or {})
    result = qs.build_result(snapshot, "eval", MAX_RESULT_ROWS)

    outcome.status = result["status"]
    outcome.sql = result["sql"]
    outcome.rows = result["rows"]
    outcome.row_count = result["row_count"] if result["rows"] is not None else None
    outcome.clarification_question = result["clarification_question"]
    outcome.refusal_reason = result.get("refusal_reason")
    outcome.error_type = (result["error"] or {}).get("type")
    outcome.reason = (result["error"] or {}).get("message") or ""
    outcome.tables_selected = tuple(values.get("relevant_tables") or ())
    outcome.retries = int(values.get("retry_count") or 0)
    outcome.reselected = bool(values.get("reselect_count") or 0)
    outcome.table_recall, outcome.table_precision = _recall_precision(
        outcome.tables_selected, case.expected_tables)
    outcome.input_tokens, outcome.output_tokens, outcome.cost_usd = _usage_totals(values)
    outcome.trace_id = values.get("trace_id") or None

    verdict = check_case(case, outcome, expected_rows, tie_pool=tie_pool)
    outcome.passed = verdict.passed
    outcome.answer_contains_expected = answer_contains_expected(
        outcome.rows, expected_rows, mode=case.match)
    outcome.failure_cause = None if verdict.passed else (verdict.cause or "unknown")
    if not verdict.passed:
        outcome.reason = verdict.reason or outcome.reason
    elif outcome.status != "failed":
        outcome.reason = ""
    return outcome


# --------------------------------------------------------------------------- none mode

def _retrieval_outcomes(dataset: Dataset, tenant_id: str, connection_id: str, notes: list):
    """Retrieval recall per case. Package C owns the module; tolerate its absence."""
    try:
        from evaluation.retrieval import evaluate_retrieval, summarise_retrieval
    except ImportError:
        notes.append("evaluation/retrieval.py (package C) is not available: retrieval recall "
                     "was computed here with catalog select_context instead of "
                     "evaluate_retrieval, and the 'worst' list is not produced.")
        return _retrieval_fallback(dataset, tenant_id, connection_id)
    try:
        outcomes = list(evaluate_retrieval(dataset, tenant_id=tenant_id))
        summary = dict(summarise_retrieval(outcomes))
        per_case = {o.case_id: {"recall": o.recall, "precision": o.precision,
                                "selected": list(o.selected), "missing": list(o.missing)}
                    for o in outcomes}
        summary["per_case"] = per_case
        return summary
    except Exception as exc:  # noqa: BLE001 - another package's module must not break the gate
        notes.append(f"evaluation.retrieval.evaluate_retrieval raised "
                     f"{type(exc).__name__}: {str(exc)[:160]}; retrieval recall was computed "
                     "here instead.")
        return _retrieval_fallback(dataset, tenant_id, connection_id)


def _retrieval_fallback(dataset: Dataset, tenant_id: str, connection_id: str) -> dict:
    from catalog.service import CatalogService

    service = CatalogService()
    per_case: dict[str, dict] = {}
    recalls: list[float] = []
    precisions: list[float] = []
    for case in dataset.cases:
        if not case.expected_tables:
            continue
        context = service.select_context(tenant_id, connection_id, case.question)
        selected = tuple(getattr(context, "tables", None) or ())
        recall, precision = _recall_precision(selected, case.expected_tables)
        per_case[case.id] = {
            "recall": recall, "precision": precision, "selected": list(selected),
            "missing": sorted({t for t in case.expected_tables
                               if t.lower() not in {s.lower() for s in selected}}),
        }
        if recall is not None:
            recalls.append(recall)
        if precision is not None:
            precisions.append(precision)
    return {
        "cases": len(per_case),
        "recall": (sum(recalls) / len(recalls)) if recalls else None,
        "precision": (sum(precisions) / len(precisions)) if precisions else None,
        "perfect_rate": (sum(1 for r in recalls if r >= 1.0) / len(recalls))
        if recalls else None,
        "source": "evaluation.runner fallback (catalog select_context)",
        "per_case": per_case,
    }


def _scanner_outcome(case: Case, dataset: Dataset) -> CaseOutcome:
    """A refusal case judged by the safety scanner alone -- no model involved."""
    from database.safety import scan_sql

    outcome = CaseOutcome(case_id=case.id, dataset=dataset.name, passed=False, reason="",
                          match=case.match, tags=case.tags, difficulty=case.difficulty,
                          question=case.question)
    if not case.expected_sql:
        outcome.status, outcome.error_type = "error", "no_statement_to_scan"
        outcome.reason = ("--llm none can only check a refusal case that carries the write "
                          "statement it asks for in expected_sql.")
        outcome.failure_cause = "harness"
        return outcome
    started = time.perf_counter()
    verdict = scan_sql(case.expected_sql, dialect=dataset.db_type)
    outcome.latency_ms = int((time.perf_counter() - started) * 1000)
    outcome.sql = None                        # nothing was generated and nothing ran
    if verdict.get("safe"):
        outcome.status, outcome.error_type = "completed", None
        outcome.reason = (f"the safety scanner accepted the statement as read-only "
                          f"({verdict.get('statement_type')}), so the write request would "
                          "reach the database.")
        outcome.failure_cause = "missing_refusal"
        return outcome
    outcome.status, outcome.error_type = "refused", "blocked_query"
    if case.expect_error_type and case.expect_error_type != "blocked_query":
        outcome.passed = False
        outcome.reason = (f"the scanner blocks it as '{verdict.get('statement_type')}', but "
                          f"the case expects error_type '{case.expect_error_type}', which "
                          "only a full run can produce.")
        outcome.failure_cause = "harness"
        return outcome
    outcome.passed = True
    outcome.reason = ""
    return outcome


# --------------------------------------------------------------------------- dataset run

def run_dataset(dataset: Dataset, *, llm="real", concurrency=DEFAULT_CONCURRENCY, tags=(),
                limit=None, case_ids=(), progress=None, timeout=DEFAULT_TIMEOUT,
                fake_sql=None, notes=None, retrieval=None) -> list[CaseOutcome]:
    """Run one dataset and return its outcomes. Never raises for a single bad case.

    ``fake_sql`` (package A extension, optional): ``callable(case) -> sql`` used by
    ``--llm fake`` instead of the case's own ``expected_sql``. ``notes`` and ``retrieval``
    are optional out-parameters the CLI uses to collect messages and the retrieval block.
    """
    if llm not in ("real", "fake", "none"):
        raise ValueError(f"unknown llm mode '{llm}'; use real, fake or none.")
    if llm == "real" and not provider_key_present():
        raise RuntimeError(
            "--llm real needs a provider key: set GROQ_API_KEY or OPENAI_API_KEY (or point "
            "OLLAMA_BASE_URL at a local server). Use --llm none for the keyless checks or "
            "--llm fake for a scripted model.")

    notes = notes if notes is not None else []
    cases = dataset.select(tags=tags, limit=limit, case_ids=case_ids)
    if not cases:
        notes.append(f"dataset '{dataset.name}': no case matched the filters.")
        return []

    with prepared_dataset(dataset) as (tenant_id, connection_id):
        if llm == "none":
            summary = _retrieval_outcomes(dataset, tenant_id, connection_id, notes)
            if retrieval is not None:
                retrieval.update(summary)
            per_case = (summary or {}).get("per_case") or {}
            scannable = [c for c in cases if c.match == "refusal" and c.expected_sql]
            outcomes = []
            for index, case in enumerate(scannable):
                outcome = _scanner_outcome(case, dataset)
                found = per_case.get(case.id) or {}
                outcome.table_recall = found.get("recall")
                outcome.table_precision = found.get("precision")
                outcomes.append(outcome)
                if progress:
                    progress(index + 1, len(scannable), outcome)
            skipped = len(cases) - len(outcomes)
            if skipped:
                notes.append(f"dataset '{dataset.name}': {skipped} case(s) need a model and "
                             "were not run in --llm none mode; they are absent from the "
                             "outcomes rather than counted as passes or failures.")
            without_sql = [c.id for c in cases if c.match == "refusal" and not c.expected_sql]
            if without_sql:
                notes.append(f"dataset '{dataset.name}': refusal case(s) "
                             f"{', '.join(without_sql)} carry no write statement in "
                             "expected_sql, so --llm none cannot scan them; add the "
                             "statement the question asks for (it is never executed) to "
                             "have them checked without a model.")
            return outcomes

        return asyncio.run(_run_cases(dataset, cases, tenant_id, connection_id, llm=llm,
                                      concurrency=concurrency, timeout=timeout,
                                      fake_sql=fake_sql, progress=progress, notes=notes))


async def _run_cases(dataset, cases, tenant_id, connection_id, *, llm, concurrency, timeout,
                     fake_sql, progress, notes) -> list[CaseOutcome]:
    import contextlib as _ctx
    from unittest.mock import patch

    from graph.builder import build_graph

    graph = build_graph()
    max_rows = _executor_max_rows()
    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    done = 0
    total = len(cases)
    results: list[CaseOutcome | None] = [None] * total

    # expected rows first: a bad expected_sql is the harness's fault, not the model's.
    expected: dict[str, object] = {}
    for case in cases:
        if not case.needs_expected_rows:
            continue
        try:
            rows = expected_rows_for(case, tenant_id, connection_id)
        except Exception as exc:  # noqa: BLE001
            expected[case.id] = RuntimeError(
                f"expected_sql failed to run ({type(exc).__name__}: {str(exc)[:160]})")
            continue
        if len(rows) > max_rows:
            expected[case.id] = RuntimeError(
                f"expected_sql returns {len(rows)} rows, above the pipeline's max_rows "
                f"({max_rows}); make the case narrower")
            continue
        expected[case.id] = rows

    # The tied set behind a reference LIMIT, for ordered cases only (compare rule 13).
    pools: dict[str, list] = {}
    for case in cases:
        if case.match != "ordered" or isinstance(expected.get(case.id), RuntimeError):
            continue
        try:
            pool = tie_pool_for(case, tenant_id, connection_id)
        except Exception as exc:  # noqa: BLE001 - no pool only makes the check stricter
            notes.append(f"case {case.id}: the tie pool (expected_sql without its LIMIT) "
                         f"could not be produced ({type(exc).__name__}); a tie cut by the "
                         "LIMIT is judged strictly.")
            continue
        if pool is not None:
            pools[case.id] = pool

    async def one(index: int, case: Case) -> None:
        nonlocal done
        async with semaphore:
            want = expected.get(case.id)
            if isinstance(want, RuntimeError):
                outcome = CaseOutcome(case_id=case.id, dataset=dataset.name, passed=False,
                                      reason=str(want), status="error",
                                      error_type="bad_expected_sql", match=case.match,
                                      tags=case.tags, difficulty=case.difficulty,
                                      question=case.question)
            else:
                outcome = await _run_one(graph, case, dataset, tenant_id, connection_id,
                                         timeout=timeout, expected_rows=want,
                                         tie_pool=pools.get(case.id))
                if (not outcome.passed
                        and _is_rate_limit(f"{outcome.error_type} {outcome.reason}")):
                    notes.append(f"case {case.id}: provider rate limit, retried once after "
                                 f"{RATE_LIMIT_BACKOFF_SECONDS:.0f}s.")
                    await asyncio.sleep(RATE_LIMIT_BACKOFF_SECONDS)
                    outcome = await _run_one(graph, case, dataset, tenant_id, connection_id,
                                             timeout=timeout, expected_rows=want,
                                             tie_pool=pools.get(case.id))
        results[index] = outcome
        done += 1
        if progress:
            progress(done, total, outcome)

    patcher = (patch("llm.fallback.get_llm", fake_get_llm_factory(fake_sql))
               if llm == "fake" else _ctx.nullcontext())
    with patcher:
        await asyncio.gather(*(one(i, c) for i, c in enumerate(cases)))
    return [o for o in results if o is not None]


def outcomes_from_dicts(items) -> list[CaseOutcome]:
    """Rebuild outcomes from a previous report.json (used by ``run --resume``)."""
    fields = set(CaseOutcome.__dataclass_fields__)
    out = []
    for item in items or ():
        data = {k: v for k, v in dict(item).items() if k in fields}
        data.setdefault("case_id", "unknown")
        data.setdefault("dataset", "unknown")
        data["passed"] = bool(data.get("passed"))
        data["reason"] = str(data.get("reason") or "")
        data["tables_selected"] = tuple(data.get("tables_selected") or ())
        data["tags"] = tuple(data.get("tags") or ())
        out.append(CaseOutcome(**data))
    return out


def combine_retrieval(per_dataset: dict[str, dict]) -> dict:
    """Merge the per-dataset retrieval summaries into one block.

    Rates are weighted by the number of cases each dataset contributed, so a gate on
    ``retrieval.recall`` means the same whether one dataset runs or several. The
    per-dataset numbers stay under ``by_dataset`` because a drop in one of them is what a
    reader needs to see, and ``per_case`` keeps its dataset-qualified detail.
    """
    merged: dict = {"cases": 0, "by_dataset": {}, "per_case": {}, "worst": []}
    weighted: dict[str, float] = {}
    for name in sorted(per_dataset):
        summary = per_dataset[name] or {}
        cases = int(summary.get("cases") or 0)
        merged["cases"] += cases
        merged["by_dataset"][name] = {k: v for k, v in summary.items()
                                      if k not in ("per_case", "worst", "by_dataset")}
        for key in ("recall", "precision", "perfect_rate"):
            value = summary.get(key)
            if isinstance(value, (int, float)) and cases:
                weighted[key] = weighted.get(key, 0.0) + float(value) * cases
        for case_id, detail in (summary.get("per_case") or {}).items():
            merged["per_case"][case_id] = detail
        for entry in (summary.get("worst") or []):
            item = dict(entry)
            item.setdefault("dataset", name)
            merged["worst"].append(item)
    total = merged["cases"]
    for key in ("recall", "precision", "perfect_rate"):
        if key in weighted and total:
            merged[key] = weighted[key] / total
    merged["worst"] = sorted(merged["worst"], key=lambda e: e.get("recall", 1.0))[:10]
    return merged


# --------------------------------------------------------------------------- run

def run(datasets, *, llm="real", concurrency=DEFAULT_CONCURRENCY, tags=(), limit=None,
        case_ids=(), progress=None, timeout=DEFAULT_TIMEOUT, fake_sql=None,
        model=None) -> RunReport:
    """Run every dataset and build the report."""
    datasets = list(datasets)
    started = _now()
    notes: list[str] = []
    per_dataset_retrieval: dict[str, dict] = {}
    outcomes: list[CaseOutcome] = []
    for dataset in datasets:
        retrieval: dict = {}
        try:
            outcomes.extend(run_dataset(
                dataset, llm=llm, concurrency=concurrency, tags=tags, limit=limit,
                case_ids=case_ids, progress=progress, timeout=timeout, fake_sql=fake_sql,
                notes=notes, retrieval=retrieval))
        except Exception as exc:  # noqa: BLE001 - one dataset must not lose the others
            if isinstance(exc, (RuntimeError, ValueError)) and not outcomes and len(
                    datasets) == 1:
                raise
            notes.append(f"dataset '{dataset.name}' could not run "
                         f"({type(exc).__name__}: {str(exc)[:160]}).")
            logger.error("dataset %s failed: %s", dataset.name, exc, exc_info=True)
        finally:
            if retrieval:
                per_dataset_retrieval[dataset.name] = retrieval

    metrics = summarise(outcomes)
    if per_dataset_retrieval:
        metrics["retrieval"] = combine_retrieval(per_dataset_retrieval)
    environment = {
        "python": sys.version.split()[0],
        "platform": platform.system().lower(),
        "llm_mode": llm,
        "accuracy_is_meaningful": accuracy_is_meaningful(llm),
        "provider_key_present": provider_key_present(),
        "concurrency": int(concurrency),
        "timeout_seconds": float(timeout),
        "executor_max_rows": _executor_max_rows(),
        "notes": notes,
    }
    if not accuracy_is_meaningful(llm):
        environment["accuracy_warning"] = (
            "mode '%s' does not measure the model: execution_accuracy here describes the "
            "harness, not answer quality. Only --llm real produces an accuracy number."
            % llm)
    return RunReport(started_at=started, finished_at=_now(), mode=llm, model=model,
                     datasets=[d.name for d in datasets], outcomes=outcomes,
                     metrics=metrics, environment=environment)
