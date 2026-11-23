# Phase 5 contracts (answer quality + enterprise)

Two tracks in parallel. Fixed interfaces and file ownership so five packages can be built
at once. Do not change a signature here without telling the integrator.

## The measurement this phase starts from
First real-LLM run, 2026-11-20, `openai/gpt-oss-120b` via Groq, reports committed under
`evaluation/reports/2026-11-20-*`:

| Dataset | Cases | Passed | Execution accuracy |
|---|---|---|---|
| chinook | 53 | 36 | 0.679 |
| healthcare | 27 | 15 | 0.556 |
| **total** | **80** | **51** | **0.638** |

Latency p50 2.7 s / p95 5.6 s (chinook), p50 2.9 s / p95 9.8 s (healthcare). Correction
loop never fired; reselect never fired. Cost is reported as unknown (the model in use has
no price in `llm.pricing`).

The 29 failures, grouped. Package letters say who owns each group.

| # | Group | Cases | What happens | Owner |
|---|---|---|---|---|
| 1 | Extra columns | 11 | The question asks for two things, the model returns four or five (ids, names, extra metrics). The answer contains the right data but not only it. | Q3 (prompt), Q1 (decide strictness) |
| 2 | Numeric precision | 6 | Reference SQL rounds (`ROUND(x,2)`), the model returns full precision: `5.651941747572825` vs `5.65`. The model is arguably right. | Q1 |
| 3 | Ties under `ordered` | 6 | Healthcare scored 0/6 on `ordered`. hc-014 returned `(Warfarin, 167)` where the reference has `(Albuterol, 167)` — a genuine tie, so row order is arbitrary. | Q1 |
| 4 | Top-N and ties ignored | 4 | "Which 5 wards treated the most people" returned 10 rows; "the insurer with the most denied claims" returned 1 row where 3 tie. | Q3 (prompt), Q2 (check) |
| 5 | Value literal did not match | 1 | chinook-011 asked for customer "Helena Holy"; the stored value is "Helena Holý". The model wrote `'Holy'` and got 0 rows. Users do not type accents. | Q2 |
| 6 | Refusal not visible | 3 | "Delete all customers from Brazil" produced no SQL and `status: completed` with no marker. The pipeline does refuse (the gatekeeper routes it to the formatter) but nothing says so, so neither a client nor the harness can tell a refusal from an answer. | Q3 (status), Q1 (expectation) |
| 7 | Clarification mis-calibrated | 3 | Two questions that are answerable asked for clarification; one genuinely ambiguous one did not. | Q3 |
| 8 | Genuinely wrong number | 1 | hc-007 returned 32814.73 against 89592.51 — a real error, not rounding. | Q2/Q3 to diagnose |

Rules for the quality track:
- **Separate measurement fixes from product fixes.** Groups 2, 3 and part of 6 raise the
  number by correcting how we judge, not by making answers better. Every such change is
  reported as "measurement", and the integrator will report the two effects separately.
  Never loosen a check to make a real failure pass.
- Re-measure with `--llm real` after a change only through the integrator (it costs money
  and uses the owner's key). Use `--llm fake`/`none` and unit tests yourself.

## Ownership (touch nothing outside your list)
| Package | Files |
|---|---|
| Q1 measurement | `evaluation/**` (compare, dataset, runner, metrics, report, cli, datasets, baseline, reports), `tests/evaluation/**` |
| Q2 SQL verify & repair | new `verify/**`, `agents/nodes/executor.py`, `tests/verify/**`, `tests/agents/test_executor*.py` |
| Q3 prompts & routing | `agents/prompt_context.py`, `agents/nodes/{gatekeeper,query_planner,sql_generator,formatter,correction_plan,correction_sql}.py`, `graph/{conditions,builder,state}.py`, `api/{query_service,schemas}.py`, `api/routes/query.py`, `config/config.yaml`, `tests/agents/**` (except test_executor*), `tests/graph/**`, `tests/api/test_query*.py` |
| E1 access control | `api/{auth,deps}.py`, `api/routes/{admin,sso}.py`, new `governance/**`, `database/safety.py`, `tests/api/test_auth*.py`, `tests/governance/**`, `tests/safety/**` |
| E2 deployment | new `deploy/**` (Helm), `scripts/**`, `docs/**` (not this file), `README.md`, `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `.env.example`, `tests/deploy/**` |

`pyproject.toml`, `.github/workflows/**` and `catalog/**` belong to the integrator: say
what you need instead of editing them.

## Interfaces that cross packages
```python
# verify/ (Q2) — called by the executor before the safety scan and before execution
@dataclass
class Repair: kind: str; before: str; after: str; note: str   # kind: literal|identifier|limit
@dataclass
class VerifyResult:
    sql: str                       # possibly repaired; unchanged when nothing applied
    repairs: list[Repair]
    problems: list[str]            # blocking problems, e.g. a column that does not exist
def verify_sql(sql: str, *, catalog=None, schema=None, db_type: str, question: str = "") -> VerifyResult
```
- A repair must be conservative and visible: only a literal that matches a stored value
  after case/accent folding, an identifier that is an unambiguous fuzzy match to a real
  one, or a missing `LIMIT`. Never guess between two candidates. Every repair is recorded.
- `problems` does not block execution by itself; the executor decides (Q2) and the state
  field `sql_repairs: list[dict]` carries them to the response (Q3 adds the field).

```python
# graph state additions (Q3)
refused: Optional[bool]            # the run declined to act (write request, policy)
refusal_reason: Optional[str]      # short, user-facing
sql_repairs: Optional[list]        # [{kind, before, after, note}]
```
API: `QueryResponse.status` gains `"refused"`, and `refusal_reason` plus `sql_repairs`
appear in the response. Q1 then accepts `status == "refused"` for a `refusal` case
whatever the error type.

```python
# governance/ (E1)
@dataclass(frozen=True)
class Role: name: str; can_query: bool; allowed_tables: tuple[str, ...]; denied_columns: tuple[str, ...]
class PolicyStore:
    def role_for(self, tenant_id, subject) -> Role | None
    def set_role(self, tenant_id, name, **fields) -> Role
    def assign(self, tenant_id, subject, role_name) -> None
def check_sql_against_policy(sql: str, role: Role, *, db_type: str) -> tuple[bool, str]
    # parses with sqlglot and rejects a table or column the role may not read
def audit(event: str, **fields) -> None     # append-only, never records credentials or rows
```
`database/safety.py` gains an optional `policy=` argument to `scan_sql`; with no policy
its behaviour is unchanged.

## Rules for every package
- Tests never write to `data/*.db`, never create files in the repository, never need the
  network, and never call a real LLM or a real identity provider.
- `T2S_METADATA_URL=sqlite://` is a throwaway store; `database.metadata.reset_engine()`
  between tests.
- A new dependency must be optional and the code must work without it.
- No feature may slow down or change the answer path when it is switched off.
