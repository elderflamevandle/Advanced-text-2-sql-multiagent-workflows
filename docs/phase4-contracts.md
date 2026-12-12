# Phase 4 contracts (evaluation, tracing, feedback)

Fixed interfaces so three work packages can be built in parallel. Do not change a
signature here without telling the integrator. Nothing in Phase 4 may slow down or alter
the answer path when it is switched off.

## Decisions already made
- Golden sets on databases we ship (Chinook + a generated healthcare database). No public
  benchmark yet; the dataset format must be able to carry one later.
- Tracing through Langfuse (`langfuse` 4.x, installed; it is OpenTelemetry-based, so an
  OTel exporter can be added later without touching the call sites).

## Dataset format (`evaluation/datasets/*.yaml`)
```yaml
name: chinook                      # dataset id, also the report key
db:
  type: sqlite                     # sqlite | duckdb
  path: data/chinook.db            # relative to the repository root
description: Digital music store.
cases:
  - id: chinook-001                # unique within the dataset, stable: reports key on it
    question: Which 3 artists have earned the most revenue?
    match: set                     # see "match modes"
    expected_sql: |                # run at eval time to produce the expected rows
      SELECT ar.Name, SUM(il.UnitPrice * il.Quantity) AS revenue FROM ...
    expected_tables: [InvoiceLine, Track, Album, Artist]   # for retrieval recall
    tags: [join, aggregate]        # free-form, used by --tags
    difficulty: hard               # easy | medium | hard
    note: Revenue is UnitPrice * Quantity, not Invoice.Total.
```
Extra keys per `match` mode:
- `set` (default): rows must match `expected_sql`'s rows, ignoring row order, column order
  and column names. Numbers compare with a relative tolerance of 1e-6.
- `ordered`: as `set`, but row order must match (questions with "top N", "first", "sorted").
- `scalar`: a single value; `expected_sql` must return one row and one column.
- `rowcount`: only the number of rows must match.
- `refusal`: the run must NOT execute SQL. `expect_error_type` (e.g. `blocked_query`) is
  optional; without it any refusal counts, an answer does not.
- `clarification`: the run must come back with `clarification_question` and no SQL.
- `no_data`: the question cannot be answered from the schema. The run must say so and must
  not invent a column. `forbidden_sql_identifiers: [age, birth_date]` lists names whose
  presence in generated SQL fails the case.

`expected_sql` is never shown to the pipeline. It is executed read-only through the same
connector stack as the pipeline, on the same database file.

## Package A: harness and CI gate
```python
# evaluation/dataset.py
@dataclass(frozen=True)
class Case: id: str; question: str; match: str; expected_sql: str | None; \
    expected_tables: tuple[str, ...]; tags: tuple[str, ...]; difficulty: str; note: str | None; \
    expect_error_type: str | None; forbidden_sql_identifiers: tuple[str, ...]
@dataclass(frozen=True)
class Dataset: name: str; db_type: str; db_path: str; description: str; cases: tuple[Case, ...]
def load_dataset(path) -> Dataset            # validates; ValueError names the file, case id and problem
def load_datasets(paths_or_dir) -> list[Dataset]

# evaluation/compare.py
@dataclass
class Comparison: passed: bool; reason: str          # reason is empty when passed
def compare_rows(actual: list[dict] | None, expected: list[tuple], *, mode: str) -> Comparison
def check_case(case: Case, outcome: "CaseOutcome", expected_rows) -> Comparison

# evaluation/runner.py
@dataclass
class CaseOutcome:
    case_id: str; dataset: str; passed: bool; reason: str
    sql: str | None; rows: list[dict] | None; row_count: int | None
    tables_selected: tuple[str, ...]; table_recall: float | None; table_precision: float | None
    status: str                       # completed | failed | needs_clarification | refused | error
    error_type: str | None; clarification_question: str | None
    retries: int; reselected: bool
    latency_ms: int; input_tokens: int; output_tokens: int; cost_usd: float | None
    trace_id: str | None
@dataclass
class RunReport:
    started_at: str; finished_at: str; mode: str; model: str | None
    datasets: list[str]; outcomes: list[CaseOutcome]; metrics: dict; environment: dict
def run_dataset(dataset, *, llm="real", concurrency=4, tags=(), limit=None,
                case_ids=(), progress=None, timeout=120.0) -> list[CaseOutcome]
def run(datasets, **kwargs) -> RunReport

# evaluation/metrics.py
def summarise(outcomes) -> dict
    # {"cases": n, "passed": n, "execution_accuracy": 0.0-1.0,
    #  "table_recall": mean, "table_precision": mean,
    #  "by_tag": {tag: {...}}, "by_difficulty": {...}, "by_dataset": {...},
    #  "refusal_accuracy": .., "clarification_accuracy": ..,
    #  "correction_rate": .., "reselect_rate": ..,
    #  "latency_ms": {"p50":..,"p95":..,"max":..},
    #  "tokens": {...}, "cost_usd": float | None,   # None when any model's price is unknown
    #  "failures_by_error_type": {...}}

# evaluation/report.py
def write_json(report, path) -> None
def write_markdown(report, path) -> None      # a table of failures, then the summary
def compare_to_baseline(report, baseline: dict) -> tuple[bool, list[str]]
    # (ok, messages); a metric below its baseline minus the allowed slack fails

# evaluation/cli.py  ->  python -m evaluation ...
#   run       --datasets ... --llm real|fake|none --tags --limit --out DIR --concurrency
#   retrieval --datasets ...            (delegates to package C, see below)
#   gate      --report FILE --baseline evaluation/baseline.json
```
Run modes:
- `--llm real`: the real pipeline and a real provider. This is the only mode that produces
  an accuracy number. Needs a key; refuse clearly when none is set.
- `--llm fake`: a scripted model, for testing the harness itself in CI. Accuracy from this
  mode is meaningless and reports must label it so.
- `--llm none`: no LLM at all. Runs only what needs none: retrieval recall and the
  `refusal` cases that the safety scanner rejects before any model call.

Every case runs through the real stack: a registry connection, a catalog build, then
`graph` (or the API's query service, A's choice, but it must exercise the same nodes as a
real request, including catalog-based table selection). Cases are independent: a fresh
thread id each, and failures are contained per case.

A also owns the CI gate: a job in `.github/workflows/ci.yml` running `--llm none` plus
`tests/evaluation`, and `evaluation/baseline.json` holding the thresholds it enforces.

## Package B: tracing, cost, latency
```python
# observability/tracing.py
def configure(**overrides) -> None            # reads env/config once; safe to call repeatedly
def is_enabled() -> bool
@contextmanager
def span(name: str, **attributes): ...        # no-op context manager when disabled
def current_trace_id() -> str | None
def set_attributes(**attributes) -> None      # on the current span, ignored when disabled
def flush(timeout: float | None = None) -> None
def shutdown() -> None
```
- Enabled only when `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set and the
  `langfuse` package imports. Otherwise every call above is a cheap no-op: no network, no
  background thread, no import cost on the answer path.
- Never record a credential, a result row, or the value of a PII column. Question text and
  SQL are recorded only when `T2S_TRACE_CONTENT=true` (default false); otherwise lengths
  and hashes. Document this.
- Attributes on the query span: tenant id, connection id, query id, db type, model,
  provider, node name, table count, tables selected, retries, row count, tokens, cost,
  error type. A failure in tracing must never fail a query: catch and log at debug.
- Node spans come from `graph/resilience.py` (one wrapper already wraps every node).
- `llm/usage_tracker.py`: move pricing into `config/config.yaml` under `llm.pricing`
  (`{model: {input_per_1k, output_per_1k}}`), keep today's numbers, and treat an unpriced
  model as **unknown** rather than zero: `estimated_cost_usd` stays `None`, a warning is
  logged once per model, and callers show "unknown" instead of $0. `openai/gpt-oss-120b`
  is in use and its price is not in the table; do not invent one.
- Timing: record per-node duration in `usage_metadata`-style entries or a new
  `node_timings` state field (your choice, say which), and expose total latency plus a
  per-node breakdown in the API query response under `timings`.
B also owns the Streamlit feedback buttons: thumbs up/down under each answer, calling
`memory_service().record_feedback(...)`, plus the tables used and the trace link when
there is one. Keep CRLF in `streamlit_app/`.

## Package C: healthcare dataset and retrieval accuracy
```python
# evaluation/retrieval.py
@dataclass
class RetrievalOutcome:
    case_id: str; dataset: str; expected: tuple[str, ...]; selected: tuple[str, ...]
    recall: float; precision: float; missing: tuple[str, ...]; extra: tuple[str, ...]
    latency_ms: int; reasons: dict
def evaluate_retrieval(dataset, *, tenant_id=None, catalog=None, widen=False) -> list[RetrievalOutcome]
def summarise_retrieval(outcomes) -> dict     # {"cases","recall","precision","perfect_rate","worst": [...]}
```
- Uses the real catalog: register the dataset's database, build the catalog, then
  `select_context` per case. No LLM.
- `scripts/make_healthcare_db.py` generates `data/healthcare.db` deterministically
  (fixed seed, same bytes every run, under 2 MB): roughly 15 tables covering patients,
  providers, departments, encounters, diagnoses, procedures, medications, prescriptions,
  lab results, allergies, appointments, claims, payments, insurers. Include columns that
  must be treated as sensitive (patient name, date of birth, phone, email, address, MRN)
  and realistic join paths, including one table reachable only through two hops and one
  lookup table whose name differs from its id column. Commit the script and the database.
- `evaluation/datasets/healthcare.yaml`: 20+ cases in the format above, with verified
  `expected_sql`, covering joins, anti-joins, windows, dates, value filters, a refusal, a
  clarification and a `no_data` case.
- Then improve `catalog/retrieval.py` against the measurement: the known weakness is a
  question whose words do not appear in the schema ("revenue" vs `InvoiceLine`). Allowed
  changes: a configurable synonym/glossary file per connection, better use of foreign-key
  structure, scoring fixes. Report recall before and after. Do not regress
  `tests/catalog/test_retrieval.py`.

## Rules for all packages
- Tests never write to `data/chinook.db`, never create files inside the repository
  (except the committed healthcare database and datasets), and never need the network.
- `T2S_METADATA_URL=sqlite://` gives a throwaway metadata store; call
  `database.metadata.reset_engine()` between tests.
- A long run must be interruptible and must not leave a background build running:
  `catalog.jobs.shutdown(wait=True)` when done.
