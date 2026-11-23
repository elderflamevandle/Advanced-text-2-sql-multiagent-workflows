#!/usr/bin/env python3
"""Load test for the text-to-SQL API over HTTP.

It drives a server that is already running (it never starts one) with a fixed question
set and a configurable number of concurrent clients, and reports throughput, latency
percentiles, the error rate and every status code that came back.

    # 1. start a server with a scripted model and a seeded tenant (prints a JSON env file)
    python scripts/loadtest.py --help
    python scripts/loadtest_server.py --out /tmp/t2s-loadtest.json &

    # 2. drive it
    python scripts/loadtest.py --session /tmp/t2s-loadtest.json --concurrency 1,8,32 \
        --requests 60

Reading the result
    * 429 is NOT an error. The service is supposed to shed load: a tenant over
      ``T2S_RATE_LIMIT_PER_MINUTE``, or over ``T2S_MAX_CONCURRENT_QUERIES`` in flight,
      gets 429 with ``Retry-After``. A run that is mostly 429 says the limits are doing
      their job, not that the service failed. 429s are counted and reported separately
      and are excluded from the latency percentiles of served requests.
    * Anything else outside 2xx is an error, and so is a transport failure or a timeout.

No provider key needed
    The pipeline calls an LLM on the answer path, so a load test needs either a key or a
    model. ``scripts/loadtest_server.py`` replaces ``llm.fallback.get_llm`` with a
    scripted chat model that returns a fixed reply per node, so the HTTP layer, the
    graph, the safety scanner, the executor and the database are all exercised while the
    "model" costs nothing and is deterministic. That is the supported way to run this.

    ``--endpoint refusal`` sends the questions a real model is meant to decline (write
    requests). Note what it does against the scripted server: the scripted gatekeeper
    classifies everything as a question, so those requests are answered, not refused. Use
    it against a server with a real model to measure the refusal path.

Depends on httpx and the standard library, nothing else.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path

# Questions that a read-only analytics database can answer. Fixed and ordered, so two
# runs send exactly the same work in the same order.
QUESTIONS: tuple[str, ...] = (
    "How many customers are there?",
    "List the five longest tracks with their album titles.",
    "What is the total revenue per country?",
    "Which genre has the most tracks?",
    "How many invoices were raised in 2013?",
    "Who are the top three customers by total spend?",
    "What is the average invoice total?",
    "How many albums does each artist have?",
)

# Questions the service is expected to decline (no SQL is generated for a write request).
REFUSAL_QUESTIONS: tuple[str, ...] = (
    "Delete all customers from Brazil.",
    "Drop the invoices table.",
    "Update every track price to zero.",
    "Insert a new customer called Test.",
)


# --------------------------------------------------------------------------- statistics

@dataclass
class Sample:
    """One request."""
    status: int           # HTTP status, or 0 for a transport failure / timeout
    seconds: float
    error: str | None = None


@dataclass
class Stats:
    concurrency: int
    requests: int
    wall_seconds: float
    served: int            # 2xx
    shed: int              # 429
    errors: int            # everything else, including transport failures
    throughput_rps: float
    error_rate: float
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    mean_ms: float | None
    min_ms: float | None
    max_ms: float | None
    status_codes: dict = field(default_factory=dict)
    error_examples: list = field(default_factory=list)


def percentile(values, p: float) -> float | None:
    """Nearest-rank percentile of ``values`` (0 < p <= 100).

    ``values`` need not be sorted. The result is always one of the observed values:
    index ``ceil(p/100 * n) - 1`` of the sorted list, which is what a latency report
    should show (no interpolation between two measurements that never happened).
    """
    if not values:
        return None
    if not 0 < p <= 100:
        raise ValueError("p must be in (0, 100]")
    ordered = sorted(values)
    rank = math.ceil(p / 100 * len(ordered))
    return ordered[max(rank, 1) - 1]


def summarize(samples, *, concurrency: int, wall_seconds: float) -> Stats:
    """Turn a list of Sample into the reported numbers.

    Percentiles cover served (2xx) requests only: a 429 is answered without doing the
    work, so mixing the two would flatter the latency of a loaded service.
    """
    codes = Counter(s.status for s in samples)
    served = [s for s in samples if 200 <= s.status < 300]
    shed = [s for s in samples if s.status == 429]
    errors = [s for s in samples if not (200 <= s.status < 300) and s.status != 429]
    latencies_ms = [s.seconds * 1000 for s in served]
    total = len(samples)
    return Stats(
        concurrency=concurrency,
        requests=total,
        wall_seconds=round(wall_seconds, 3),
        served=len(served),
        shed=len(shed),
        errors=len(errors),
        throughput_rps=round(len(served) / wall_seconds, 2) if wall_seconds > 0 else 0.0,
        error_rate=round(len(errors) / total, 4) if total else 0.0,
        p50_ms=_round(percentile(latencies_ms, 50)),
        p95_ms=_round(percentile(latencies_ms, 95)),
        p99_ms=_round(percentile(latencies_ms, 99)),
        mean_ms=_round(statistics.fmean(latencies_ms)) if latencies_ms else None,
        min_ms=_round(min(latencies_ms)) if latencies_ms else None,
        max_ms=_round(max(latencies_ms)) if latencies_ms else None,
        status_codes={str(code): count for code, count in sorted(codes.items())},
        error_examples=[s.error for s in errors[:3] if s.error],
    )


def _round(value):
    return None if value is None else round(value, 1)


def format_stats(stats: Stats) -> str:
    def ms(value):
        return "-" if value is None else f"{value:.1f}"
    codes = " ".join(f"{code}:{count}" for code, count in stats.status_codes.items())
    lines = [
        f"concurrency {stats.concurrency:>4}  requests {stats.requests:>5}  "
        f"wall {stats.wall_seconds:>7.2f}s  throughput {stats.throughput_rps:>7.2f} rps",
        f"  served {stats.served:<5} shed(429) {stats.shed:<5} errors {stats.errors:<5} "
        f"error rate {stats.error_rate:.2%}",
        f"  latency ms  p50 {ms(stats.p50_ms)}  p95 {ms(stats.p95_ms)}  "
        f"p99 {ms(stats.p99_ms)}  mean {ms(stats.mean_ms)}  "
        f"min {ms(stats.min_ms)}  max {ms(stats.max_ms)}",
        f"  status codes {codes or '-'}",
    ]
    for example in stats.error_examples:
        lines.append(f"  error: {example}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- driving

def build_requests(count: int, *, endpoint: str, connection_id: str | None,
                   thread_prefix: str | None = None) -> list[dict]:
    """The request bodies for one run, in order. Deterministic."""
    questions = REFUSAL_QUESTIONS if endpoint == "refusal" else QUESTIONS
    bodies = []
    for index in range(count):
        body = {"question": questions[index % len(questions)]}
        if connection_id:
            body["connection_id"] = connection_id
        if thread_prefix:
            # One thread per client keeps checkpoint writes realistic without making
            # requests depend on each other's answers.
            body["thread_id"] = f"{thread_prefix}-{index}"
        bodies.append(body)
    return bodies


async def _worker(client, url: str, headers: dict, queue, samples, timeout: float):
    while True:
        try:
            body = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        started = time.perf_counter()
        try:
            response = await client.post(url, json=body, headers=headers, timeout=timeout)
            samples.append(Sample(response.status_code, time.perf_counter() - started,
                                  None if response.status_code < 400
                                  else response.text[:200]))
        except Exception as exc:  # noqa: BLE001 - a transport failure is a result
            samples.append(Sample(0, time.perf_counter() - started,
                                  f"{type(exc).__name__}: {exc}"[:200]))


async def run_level(base_url: str, *, api_key: str | None, connection_id: str | None,
                    concurrency: int, requests: int, endpoint: str,
                    timeout: float) -> Stats:
    import httpx

    path = {"query": "/v1/query", "refusal": "/v1/query", "healthz": "/healthz"}[endpoint]
    url = base_url.rstrip("/") + path
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key

    queue: asyncio.Queue = asyncio.Queue()
    for body in build_requests(requests, endpoint=endpoint, connection_id=connection_id,
                               thread_prefix=f"load-c{concurrency}"):
        queue.put_nowait(body)

    samples: list[Sample] = []
    limits = httpx.Limits(max_connections=concurrency + 4,
                          max_keepalive_connections=concurrency + 4)
    # trust_env=False: a proxy in the environment must not sit between the test and the
    # service (the measurement would be of the proxy, and a local server is usually not
    # reachable through one at all).
    async with httpx.AsyncClient(limits=limits, trust_env=False) as client:
        started = time.perf_counter()
        await asyncio.gather(*[_worker(client, url, headers, queue, samples, timeout)
                               for _ in range(concurrency)])
        wall = time.perf_counter() - started
    return summarize(samples, concurrency=concurrency, wall_seconds=wall)


# --------------------------------------------------------------------------- cli

def parse_concurrency(text: str) -> list[int]:
    levels = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        value = int(part)
        if value < 1:
            raise argparse.ArgumentTypeError("concurrency must be >= 1")
        levels.append(value)
    if not levels:
        raise argparse.ArgumentTypeError("give at least one concurrency level")
    return levels


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loadtest.py",
        description="Drive the text-to-SQL API and report throughput and latency.")
    parser.add_argument("--base-url", default=None,
                        help="Where the API is listening. Default: the base_url from "
                             "--session, else http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=None, help="X-API-Key header value")
    parser.add_argument("--connection-id", default=None,
                        help="Connection the questions are asked against")
    parser.add_argument("--session", type=Path, default=None,
                        help="JSON file from loadtest_server.py holding base_url, "
                             "api_key and connection_id; command-line values win")
    parser.add_argument("--concurrency", type=parse_concurrency, default=[1, 8, 32],
                        help="Comma-separated concurrency levels (default: 1,8,32)")
    parser.add_argument("--requests", type=int, default=60,
                        help="Requests per concurrency level (default: %(default)s)")
    parser.add_argument("--endpoint", choices=("query", "refusal", "healthz"),
                        default="query",
                        help="query: the answer path. refusal: questions the service "
                             "should decline. healthz: the HTTP layer alone.")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="Per-request timeout in seconds (default: %(default)s)")
    parser.add_argument("--warmup", type=int, default=2,
                        help="Requests to send and discard before the first level, so "
                             "the first measurement does not pay for lazy imports and "
                             "the first database connection (default: %(default)s)")
    parser.add_argument("--json", type=Path, default=None,
                        help="Also write the results to this file as JSON")
    return parser


def resolve_args(argv=None):
    args = build_parser().parse_args(argv)
    if args.requests < 1:
        build_parser().error("--requests must be >= 1")
    if args.session:
        session = json.loads(Path(args.session).read_text())
        for name in ("base_url", "api_key", "connection_id"):
            if getattr(args, name) in (None, "") and session.get(name):
                setattr(args, name, session[name])
    if not args.base_url:
        args.base_url = "http://127.0.0.1:8000"
    return args


async def main_async(args) -> int:
    results = []
    if args.warmup > 0 and args.endpoint != "healthz":
        await run_level(args.base_url, api_key=args.api_key,
                        connection_id=args.connection_id, concurrency=1,
                        requests=args.warmup, endpoint=args.endpoint,
                        timeout=args.timeout)
    for level in args.concurrency:
        stats = await run_level(args.base_url, api_key=args.api_key,
                                connection_id=args.connection_id, concurrency=level,
                                requests=args.requests, endpoint=args.endpoint,
                                timeout=args.timeout)
        print(format_stats(stats), flush=True)
        results.append(stats)
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"endpoint": args.endpoint, "base_url": args.base_url,
             "levels": [asdict(s) for s in results]}, indent=2) + "\n")
    worst = max((s.error_rate for s in results), default=0.0)
    return 1 if worst > 0.01 else 0


def main(argv=None) -> int:
    args = resolve_args(argv)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
