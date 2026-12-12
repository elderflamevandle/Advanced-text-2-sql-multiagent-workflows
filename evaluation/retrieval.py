"""Measure table selection (catalog retrieval) on an evaluation dataset. No LLM.

One run registers the dataset's database through a real ``ConnectionRegistry``, builds the
catalog with the real builder and profiler, calls ``catalog.retrieval.select_context`` once
per case and compares the selected tables with the case's ``expected_tables``.

Isolation and cleanup: the registry and the catalog store live on a private, throwaway
metadata database (``database.metadata.create_ephemeral_engine``), so nothing is written to
the service's own metadata store and no encryption key is needed. The connection is deleted,
the engine disposed and ``catalog.jobs.shutdown(wait=True)`` called before returning, also on
failure. Registering a file database needs ``T2S_ALLOW_FILE_DATABASES``; it is set for the
duration of the run and restored afterwards.

The catalog is built without an LLM (``describe=False``) and without vectors
(``embedder=None``), which is how retrieval behaves on a fresh install: lexical ranking plus
the relationship graph. To measure vector-fused retrieval instead, build the catalog yourself
and pass it as ``catalog=``.

Cases without ``expected_tables`` (a ``clarification`` case, typically) carry no retrieval
signal and are skipped.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

DEFAULT_TENANT = "evaluation"
MAX_TABLES = 12
WORST_CASES = 5
_ALLOW_FILE_ENV = "T2S_ALLOW_FILE_DATABASES"


@dataclass
class RetrievalOutcome:
    case_id: str
    dataset: str
    expected: tuple[str, ...]
    selected: tuple[str, ...]
    recall: float
    precision: float
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    latency_ms: int
    reasons: dict = field(default_factory=dict)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_db_path(db_path: str) -> str:
    """A dataset's ``db.path`` (relative to the repository root) as an absolute path."""
    path = os.path.expanduser(str(db_path))
    return path if os.path.isabs(path) else os.path.join(_repo_root(), path)


def _cases(dataset) -> list:
    return [c for c in getattr(dataset, "cases", ()) or ()]


def _expected(case) -> tuple[str, ...]:
    return tuple(getattr(case, "expected_tables", ()) or ())


def _match(expected: tuple[str, ...], selected: list[str]) -> tuple[list[str], list[str]]:
    """(hit, missing) comparing expected against selected, ignoring case."""
    index = {name.lower(): name for name in selected}
    hit = [index[name.lower()] for name in expected if name.lower() in index]
    missing = [name for name in expected if name.lower() not in index]
    return hit, missing


def _build_catalog(dataset, tenant_id: str):
    """Register the dataset's database, build its catalog, return (catalog, cleanup)."""
    from catalog.builder import build_catalog
    from catalog.store import CatalogStore
    from database.credentials import generate_key
    from database.credentials import CredentialCipher
    from database.metadata import create_ephemeral_engine, dispose_engine
    from database.registry import ConnectionRegistry

    db_type = getattr(dataset, "db_type", "sqlite")
    db_path = resolve_db_path(getattr(dataset, "db_path", ""))
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Dataset {getattr(dataset, 'name', '?')}: {db_path} not found")

    engine = create_ephemeral_engine()
    registry = ConnectionRegistry(engine, cipher=CredentialCipher(generate_key()))
    store = CatalogStore(engine)
    previous = os.environ.get(_ALLOW_FILE_ENV)
    connection_id = None

    def cleanup() -> None:
        from catalog import jobs

        if previous is None:
            os.environ.pop(_ALLOW_FILE_ENV, None)
        else:
            os.environ[_ALLOW_FILE_ENV] = previous
        try:
            if connection_id is not None:
                registry.delete(tenant_id, connection_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask a result
            logger.warning("Could not delete the evaluation connection (%s)",
                           type(exc).__name__)
        finally:
            registry.close_all()
            dispose_engine(engine)
            jobs.shutdown(wait=True)

    try:
        # the flag is re-checked when the connection is opened, so it stays set for the
        # whole build and is restored by cleanup()
        os.environ[_ALLOW_FILE_ENV] = "true"
        info = registry.register(tenant_id, f"eval-{getattr(dataset, 'name', 'db')}",
                                 db_type, {"db_path": db_path})
        connection_id = info.id
        status = build_catalog(tenant_id, connection_id, registry=registry, store=store,
                              embedder=None, describe=False, force=True)
        catalog = store.load(tenant_id, connection_id)
        if catalog is None or not catalog.tables:
            raise RuntimeError(f"Catalog build did not produce tables (state={status.state}, "
                               f"error={status.error})")
    except Exception:
        cleanup()
        raise
    return catalog, cleanup


def evaluate_retrieval(dataset, *, tenant_id=None, catalog=None,
                       widen=False) -> list[RetrievalOutcome]:
    """Table selection for every case of ``dataset`` that names expected tables.

    ``catalog`` skips the registry and the build and measures the catalog given instead
    (useful for a catalog that carries vectors). ``widen=True`` measures the wider selection
    the pipeline asks for after a first attempt missed a table.
    """
    from catalog.retrieval import select_context

    name = getattr(dataset, "name", "dataset")
    tenant_id = tenant_id or DEFAULT_TENANT
    cleanup = None
    if catalog is None:
        catalog, cleanup = _build_catalog(dataset, tenant_id)
    outcomes: list[RetrievalOutcome] = []
    try:
        for case in _cases(dataset):
            expected = _expected(case)
            if not expected:
                continue                    # no retrieval signal (clarification cases)
            started = time.perf_counter()
            context = select_context(catalog, getattr(case, "question", "") or "",
                                     max_tables=MAX_TABLES, widen=widen)
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            selected = list(context.tables)
            hit, missing = _match(expected, selected)
            extra = [t for t in selected if t.lower() not in {e.lower() for e in expected}]
            outcomes.append(RetrievalOutcome(
                case_id=getattr(case, "id", ""), dataset=name, expected=expected,
                selected=tuple(selected),
                recall=len(hit) / len(expected),
                precision=(len(hit) / len(selected)) if selected else 0.0,
                missing=tuple(missing), extra=tuple(extra), latency_ms=latency_ms,
                reasons=dict(context.reasons),
            ))
    finally:
        if cleanup is not None:
            cleanup()
    return outcomes


def summarise_retrieval(outcomes) -> dict:
    """Mean recall and precision, the share of perfect cases, and the worst cases."""
    outcomes = list(outcomes or ())
    count = len(outcomes)
    if not count:
        return {"cases": 0, "recall": 0.0, "precision": 0.0, "perfect_rate": 0.0, "worst": []}
    perfect = sum(1 for o in outcomes if o.recall >= 1.0)
    worst = sorted((o for o in outcomes if o.recall < 1.0),
                   key=lambda o: (o.recall, o.case_id))[:WORST_CASES]
    return {
        "cases": count,
        "recall": sum(o.recall for o in outcomes) / count,
        "precision": sum(o.precision for o in outcomes) / count,
        "perfect_rate": perfect / count,
        "worst": [{"case_id": o.case_id, "dataset": o.dataset, "recall": o.recall,
                   "missing": list(o.missing), "selected": list(o.selected)} for o in worst],
    }
