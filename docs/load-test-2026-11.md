# Load test, November 2026

What the numbers below are: the API's own overhead on the answer path, measured against a
scripted model. What they are not: a capacity figure for a real deployment. Read the
caveats before quoting any of them.

## How it was run

```bash
# a server with a scripted model, a throwaway metadata store and one seeded tenant
python scripts/loadtest_server.py --out /tmp/t2s-load.json --port 8099 &

# the driver
python scripts/loadtest.py --session /tmp/t2s-load.json \
    --concurrency 1,4,8,16,32 --requests 40 --warmup 4
```

`scripts/loadtest_server.py` starts the real FastAPI application and replaces one thing:
`llm.fallback.get_llm` returns a `FallbackClient` around langchain's
`GenericFakeChatModel`, which answers each graph node with a fixed string. No provider
key is needed and no network call is made. Everything else is the production path —
API-key auth, the rate limiter, the per-tenant admission gate, the LangGraph run with a
checkpointer, the SQL safety scanner, the executor and a real SQLite database (the
bundled Chinook file, opened read-only). Each request runs the same one-statement query
(`SELECT CustomerId, FirstName, LastName FROM Customer ORDER BY CustomerId LIMIT 20`) and
returns 20 rows, so two runs are comparable.

Settings: `T2S_METADATA_URL=sqlite://` (throwaway file), `T2S_CHECKPOINT_URL=memory://`,
no Redis, so the rate limiter and the cache are in-process. Eight fixed questions,
rotated in order; one thread id per request.

## Hardware caveat, first and loudest

This ran in a shared build container: 2 CPUs visible, 3.8 GB of memory, a container
filesystem, no Redis, no PostgreSQL, SQLite instead of a customer warehouse, and other
work happening on the same host. It is not a deployment, not a sized node, and not a
quiet machine. The absolute rps numbers mean very little; the *shape* of the curve and
the per-request CPU cost are the useful parts.

## Results

Run A — `T2S_MAX_CONCURRENT_QUERIES=8` (the shipped default), 40 requests per level:

| Clients | Served | 429 | Errors | Throughput (rps) | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|---|---|---|
| 1 | 40 | 0 | 0 | 7.42 | 136 | 162 | 233 |
| 4 | 40 | 0 | 0 | 9.01 | 428 | 548 | 562 |
| 8 | 40 | 0 | 0 | 9.23 | 773 | 1128 | 1223 |
| 16 | 16 | 24 | 0 | 8.14 | 963 | 1615 | 1615 |
| 32 | 8 | 32 | 0 | 7.52 | 1036 | 1055 | 1055 |

Status codes seen: `200` and `429`. No other code, and no transport failure, in any run.

At 16 and 32 clients most requests came back 429 with `Retry-After`. That is the
admission gate doing its job, not a failure: the tenant had 8 queries in flight, so the
rest were shed immediately. The error rate stayed 0% because a 429 is not an error. The
percentiles above cover served (2xx) requests only — mixing in the instant 429s would
make a loaded service look faster than it is.

Run B — the same build with `--max-concurrent 64`, to see where throughput actually
plateaus when nothing sheds, 48 requests per level:

| Clients | Served | 429 | Throughput (rps) | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|---|---|
| 16 | 48 | 0 | 8.69 | 1724 | 2108 | 2286 |
| 32 | 48 | 0 | 10.75 | 2727 | 3152 | 3179 |

Throughput is flat from 4 clients onwards at roughly 9–11 rps while latency grows almost
linearly with concurrency. That is a queue, not capacity: raising the admission limit buys
no throughput, it only converts 429s into slow 200s. On this machine the shipped limit of
8 is the better trade — a client learns at once that it must back off.

Process cost, measured from `/proc/<pid>/stat` and `/proc/<pid>/status` around each run:

| Measure | Value |
|---|---|
| CPU used, run A | 11.03 s over 18.92 s wall → 0.58 cores mean |
| CPU used, run B | 6.68 s over 11.43 s wall → 0.59 cores mean |
| CPU per request | ≈ 67 ms (run B: 6.68 s over 100 requests) |
| RSS after startup, idle | 140 MiB |
| Peak RSS (`VmHWM`) under load | 175 MiB |

The process never used more than about 0.6 of a core even with 32 clients queued, so it
is not CPU-bound at that point: one event loop plus a bounded thread pool for the
synchronous database work is the limit. Memory was flat — this schema is 11 small tables.

A third run of the same command on the same machine produced p50 132 ms / p95 185 ms at
one client and 0.68 cores mean, against 136 ms / 162 ms and 0.58 cores above. That is the
noise floor of a shared host: treat anything inside ±15% as the same measurement.

## What set the chart's resource defaults

`deploy/helm/text2sql/values.yaml`:

```yaml
resources:
  requests: { cpu: 500m, memory: 512Mi }
  limits:   { cpu: "2",  memory: 1Gi }
```

- **CPU request 500m** is the measured mean, 0.58 cores, rounded down to the nearest
  sensible request. A pod that gets half a core will do roughly what was measured here.
- **CPU limit 2** is deliberately much higher than the measured mean. A real deployment
  adds TLS to the provider, larger JSON result sets, and a schema-catalog build that can
  run next to live traffic; 67 ms of CPU per request also means a single core tops out
  near 15 rps, so a limit at the mean would throttle any burst.
- **Memory request 512Mi, limit 1Gi** sit well above the 175 MiB peak because the peak
  was measured against 11 small tables. The catalog, the schema cache and the connection
  pool all grow with the customer's schema, and the load test did not vary it at all.
  `values-production.example.yaml` raises the limit to 2Gi for that reason.

Re-measure before trusting these against a real warehouse and a real provider.

## What the numbers justify, and what they do not

They justify:

- the request and limit values above as a *starting point* for a first install;
- the shipped `T2S_MAX_CONCURRENT_QUERIES=8`, which turned overload into immediate 429s
  rather than a growing queue;
- the claim that the service sheds load rather than failing: 0 errors and 0 timeouts
  across every level, including the ones where four requests in five were rejected;
- a readiness probe on `/readyz` with a loose failure threshold: a request already takes
  up to 3 s under queueing with a model that costs nothing.

They do not justify:

- any statement about requests per second with a real LLM. The provider call dominates
  real latency, and it is absent here: the p50 of 136 ms is this service's own overhead,
  not a query. `evaluation/reports/README.md` holds the real-model runs and their
  latencies; read those for what a real query costs. Expect provider latency, not this
  service, to set the pace;
- any statement about answer quality or accuracy. The model is a fixed string; accuracy
  from this harness would be meaningless. Quality lives in `evaluation/reports/`;
- any sizing for a wide schema, a large result set, PostgreSQL metadata, Redis-backed
  limits, more than one replica, or a catalog build under load. None of those was
  exercised;
- anything about memory over time. The longest run here was 19 seconds, which says
  nothing about leaks.

## Reproducing

```bash
pip install -e ".[service]"            # needs httpx and uvicorn
python scripts/loadtest_server.py --out /tmp/t2s-load.json --port 8099 &
python scripts/loadtest.py --session /tmp/t2s-load.json \
    --concurrency 1,4,8,16,32 --requests 40 --warmup 4 --json results.json
```

`--endpoint healthz` measures the HTTP layer alone. `--endpoint refusal` sends the
questions a real model should decline — against the scripted server they are answered
rather than refused, because the scripted gatekeeper classifies everything as a question,
so use that endpoint against a server with a real provider key. `scripts/loadtest.py` exits non-zero if the error rate
of any level goes above 1%, so it can run in CI as a smoke test.
