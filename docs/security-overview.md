# Security overview

For a security reviewer looking at the text-to-SQL service before a deployment. Every
claim below was checked against the code in this repository; where a control is partial,
it says so. File references are the places to verify each claim.

## What the service is

An HTTP API that turns a question into one read-only SQL statement, runs it against a
database the customer registers, and returns the rows and a short answer. It runs inside
the customer's own infrastructure (`deploy/helm/text2sql`, or `docker-compose.yml` on a
single host). It calls out to one LLM provider; nothing else leaves the network.

## What data it holds, and where

**Metadata store** — `T2S_METADATA_URL`, default `sqlite:///.t2s/metadata.db`, in a
cluster a PostgreSQL database you own. It holds:

| Table | Contents |
|---|---|
| `t2s_tenants` | tenant id, name, created-at |
| `t2s_api_keys` | SHA-256 hash of the key, a short display prefix, timestamps. The key itself is never stored (`api/auth.py`) |
| `t2s_connections` | connection name, type, non-secret parameters in clear, the secret parameters Fernet-encrypted (`database/registry.py`) |
| `t2s_policy_roles`, `t2s_policy_assignments` | role definitions and subject assignments (`governance/store.py`) |
| the audit table | one row per security-relevant event (`governance/audit.py`) |
| `t2s_query_log`, `t2s_lessons` | past questions and the SQL generated for them, used as few-shot examples. Result rows are not stored (`memory/service.py`) |

**Checkpoints** — `T2S_CHECKPOINT_URL`, default `memory://`. LangGraph writes the run
state per conversation thread. That state includes `user_query`, `generated_sql` **and
`db_results`** (`graph/state.py`), so with a persistent checkpoint URL the question text
and the result rows of each query are written to that database and stay there. Treat the
checkpoint store as holding customer data at the same sensitivity as the source database.
Nothing in the checkpoint path encrypts it; that is the store's job.

**Schema catalog** — in the metadata store (`catalog/store.py`). Table and column names,
types, keys, row counts, LLM-written descriptions, and sample and enum values. Columns
the profiler flags as personal or secret keep the flag and the reason but have their
sample and enum values cleared, so no PII sample value is stored (`catalog/profiler.py`,
`_mark_pii`). The flag is heuristic: column-name word matching plus value shapes (email,
phone, IP). It will miss things, so it is a reduction in exposure, not a guarantee.

**Redis**, if `T2S_REDIS_URL` is set — rate-limit counters and cache entries only. The
Redis cache fails open: if Redis is unreachable, reads miss and writes are dropped
(`infra/cache.py`). No part of the answer path writes result rows to it in this build.

**Logs** — see "What is logged" below.

## What leaves the customer's network

Only calls to the configured LLM provider (Groq or OpenAI; Ollama if pointed at a local
model), plus Langfuse if tracing keys are set. The chart's NetworkPolicy allows DNS, the
configured database ports and outbound 443, and nothing else by default.

What is in those calls:

- **The question**, as asked, and for later nodes the rewritten form of it.
- **Schema context**: table and column names, data types, primary and foreign keys,
  nullability, the catalog's table and column descriptions, and enum or sample values —
  for columns *not* flagged as personal or secret. A flagged column is rendered with a
  `[sensitive]` marker and no values (`catalog/render.py`, line 57: "PII values never
  reach a prompt").
- **The generated SQL**, when a correction or verification step needs it.
- **Result rows**, when `app.summarize_results_with_llm` is true in `config/config.yaml`
  (it is true by default): the formatter sends up to 20 rows, each cell truncated to 200
  characters, so the LLM can write the prose answer (`agents/nodes/formatter.py`,
  `MAX_ROWS_FOR_LLM = 20`). **Important:** those rows are sent as they came back from the
  database. The formatter does not consult the catalog's sensitive-column flags, so if
  the query selected a flagged column, its values go to the provider. The flags protect
  prompt *schema* context, not result rows. Set
  `app.summarize_results_with_llm: false` to keep result rows inside the network; the
  answer is then a deterministic row count and preview, and the API still returns the
  rows to the caller.
- Set `catalog.describe_with_llm: false` to stop the catalog build from sending schema
  and sample values to the provider as well.

Tracing, when enabled, sends identifiers and counters: tenant, connection, query id, db
type, provider, model, node, table names, row counts, token counts, cost, error type,
durations. Question text and SQL go on spans only with `T2S_TRACE_CONTENT=true` (default
false); otherwise only a length and a short hash (`observability/tracing.py`).

## How database credentials are stored

The secret parts of a registered connection are encrypted with Fernet (AES-128-CBC with
an HMAC, from `cryptography`) before they are written, and decrypted only to build a
connection (`database/credentials.py`). The key comes from `T2S_SECRET_KEY`. A
comma-separated list is a MultiFernet: the first key encrypts, every key is tried for
decryption, which is how a key is rotated. The module logs no key material, plaintext or
ciphertext, and the public `ConnectionInfo` returned by the API carries only non-secret
parameters — the connections route strips anything whose name looks like a secret as a
second line of defence (`api/routes/connections.py`).

Consequences a reviewer should weigh: the key sits in the pod environment, from a
Kubernetes Secret (so it is also in etcd — enable encryption at rest there, or use a
KMS-backed external secrets controller); the metadata store holds the ciphertext, so
whoever can read both the store and the environment can read the credentials; and losing
the key means every connection must be registered again. The Helm chart takes secrets by
reference only and refuses to render if a literal secret is passed (`deploy/helm/text2sql`).

## How read-only access is enforced

Two independent layers.

1. **A parser-based scanner** before execution (`database/safety.py`). The SQL is parsed
   with sqlglot and allowed only if it is exactly one read-only statement — `SELECT` or
   `WITH` by default. Multiple statements, DML, DDL, a denylisted function (file and
   network functions for PostgreSQL, MySQL, SQLite and DuckDB), or a file-looking path
   are rejected. It fails closed: SQL that cannot be parsed is reported as unsafe.
2. **Read-only sessions** in every connector. PostgreSQL connections are opened with
   `default_transaction_read_only=on`; MySQL sessions run `SET SESSION TRANSACTION READ
   ONLY`; SQLite files are opened through a `file:...?mode=ro` URI; DuckDB files are
   opened with `read_only=True` (a `:memory:` DuckDB database cannot be and stays
   writable). Neither layer is a substitute for giving the service a database account
   with only `SELECT` — do that as well.

On top of that, a role can narrow what a caller may read: `governance/policy.py` parses
the statement and rejects a table outside the role's allowlist or a denied column however
it is reached — through an alias, a derived table, a CTE, a subquery, or `WHERE` /
`GROUP BY` / `ORDER BY` / `HAVING`. `SELECT *` is expanded against the schema and checked
column by column, and is denied outright when the schema is unavailable and the role
denies any column at all. Unparseable SQL is denied. A subject with no role assigned gets
a permissive default role so that existing API keys keep working (`api/deps.py`) — that is
deliberate backward compatibility, and it means a policy is opt-in per subject.

## Tenant isolation

Authentication is an `X-API-Key` header, looked up by SHA-256 hash and compared with
`hmac.compare_digest` (`api/auth.py`). The tenant it resolves to scopes everything:

- every connection-registry statement filters on `tenant_id` in SQL, and the live
  connection cache is keyed by `(tenant_id, connection_id)`, so another tenant's
  connection id raises `ConnectionNotFound` — indistinguishable from a missing one
  (`database/registry.py`);
- catalog, query-memory, role and audit queries all name the tenant in SQL;
- the rate limit and the in-flight query cap are per tenant.

Isolation is logical, not physical: one process, one metadata database and one set of
connection pools serve every tenant. A code-level mistake, or a bug in the SQL scanner,
is not contained by a second boundary. For a customer who needs physical separation,
install the chart once per tenant.

A separate control limits where tenants may point the service: a host that is or resolves
to a loopback, link-local (including cloud metadata endpoints), private, CGNAT or
multicast address is refused unless `T2S_ALLOW_PRIVATE_HOSTS` is true. The check runs at
registration and again whenever a connection is built, which narrows but does not close
the DNS-rebinding window (`database/registry.py`). An in-cluster database needs
`T2S_ALLOW_PRIVATE_HOSTS=true`, and turning it on removes that protection for every
tenant — the trade-off is called out in the chart's NOTES and README. File databases
(SQLite, DuckDB paths) are refused unless `T2S_ALLOW_FILE_DATABASES` is true, and can be
confined to a directory with `T2S_FILE_DATABASE_ROOT`.

## What is logged

- **Access log**, one JSON line per request: request id, tenant id, method, route
  template, status, latency. Not the query string, not the body, not the question, not
  any key (`api/observability.py`). Every other log record carries the request id and
  tenant id (`api/context.py`).
- **Audit log**, append-only in the metadata store: authentication outcomes, policy
  denials, role changes, connection registration and deletion. A row holds timestamp,
  tenant, subject, event, route, outcome and, for a query, the SHA-256 hash of the SQL
  plus the names of the tables it reads. Result rows, question text and answer text
  cannot be written: the store drops credential-looking and content-looking field names
  and replaces secret-looking values with `[redacted]` inside `record()`, so no caller can
  write one by renaming a field (`governance/audit.py`). The store only inserts and
  selects — it has no update or delete method, which means retention has to be handled
  outside it.
- **Gap:** when the scanner blocks a statement, `audit_blocked_query` writes the full SQL
  *and the user's question* to the application log at WARNING
  (`database/safety.py`). That is the one place where question text and generated SQL
  reach ordinary logs regardless of `T2S_TRACE_CONTENT`. If your log pipeline is less
  trusted than your database, filter that logger or treat the application log as
  containing customer content.

## Known gaps

1. **Result rows reach the provider by default.** `app.summarize_results_with_llm` is
   true out of the box, the formatter sends up to 20 rows, and it does not exclude
   sensitive-flagged columns. Turn it off for a database with personal data.
2. **Checkpoints persist question text and result rows** when `T2S_CHECKPOINT_URL` points
   at a database, with no encryption or retention logic of their own.
3. **Blocked-query logging includes the question and the SQL** (above).
4. **Policy is opt-in per subject.** An API key with no role assigned may read every
   table in its tenant's connections.
5. **PII detection is heuristic**, and it only governs catalog samples and prompt schema
   context.
6. **Logical multi-tenancy only** — see above.
7. **No `/metrics` endpoint.** The chart can render a ServiceMonitor, but nothing will be
   scraped. Monitoring is the JSON access log plus optional Langfuse tracing.
8. **No retention or deletion job** for the audit log, the query log or checkpoints.
9. **Admin access is a single static bootstrap key** (`T2S_ADMIN_API_KEY`); the admin
   routes answer 404 while it is unset. There is no per-administrator identity on that
   path. OIDC single sign-on exists for user sessions (`governance/oidc.py`) and verifies
   the ID token against the provider's JWKS, rejecting `none` and symmetric algorithms;
   it deliberately does not implement JWE, `x5c` chain validation or `at_hash`/`c_hash`.
10. **The Helm chart has never been installed, and the image has never been built, in
    this repository's build environment** (no Helm, Docker or Kubernetes available). Both
    are validated by parsing and rendering only — see `tests/deploy/` and
    `docs/load-test-2026-11.md`.

## Load and capacity

`docs/load-test-2026-11.md` has the measured numbers, the hardware caveat and what they
do and do not justify. Answer quality is measured separately, in
`evaluation/reports/README.md`.
