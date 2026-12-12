"""scripts/loadtest.py: statistics on known data, and argument parsing.

No server is started here. The percentile and summary functions are fed synthetic
latencies whose percentiles are known by hand.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    """Import a script from scripts/ without putting scripts/ on sys.path for good."""
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_t2s_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def lt():
    return _load("loadtest")


# --------------------------------------------------------------------------- percentiles

def test_percentile_of_one_value(lt):
    assert lt.percentile([42.0], 50) == 42.0
    assert lt.percentile([42.0], 99) == 42.0


def test_percentile_is_nearest_rank(lt):
    # 1..100: the nearest-rank p-th percentile is the p-th value.
    values = list(range(1, 101))
    assert lt.percentile(values, 50) == 50
    assert lt.percentile(values, 95) == 95
    assert lt.percentile(values, 99) == 99
    assert lt.percentile(values, 100) == 100


def test_percentile_never_interpolates(lt):
    # Ten values: p95 is index ceil(0.95*10)-1 = 9, the largest.
    values = [1, 1, 1, 1, 1, 1, 1, 1, 1, 100]
    assert lt.percentile(values, 50) == 1
    assert lt.percentile(values, 95) == 100
    assert lt.percentile(values, 99) == 100
    assert lt.percentile(values, 90) == 1
    assert all(value in values for value in
               (lt.percentile(values, p) for p in (10, 50, 90, 95, 99)))


def test_percentile_does_not_need_sorted_input(lt):
    assert lt.percentile([9, 1, 5, 3, 7], 50) == 5


def test_percentile_of_nothing_is_none(lt):
    assert lt.percentile([], 50) is None


@pytest.mark.parametrize("p", [0, -1, 101, 1000])
def test_percentile_rejects_an_impossible_p(lt, p):
    with pytest.raises(ValueError):
        lt.percentile([1, 2, 3], p)


# --------------------------------------------------------------------------- summarize

def samples(lt, pairs):
    return [lt.Sample(status, seconds) for status, seconds in pairs]


def test_summarize_on_known_latencies(lt):
    # 100 served requests at 1..100 ms, over 10 seconds of wall clock.
    data = samples(lt, [(200, index / 1000) for index in range(1, 101)])
    stats = lt.summarize(data, concurrency=4, wall_seconds=10.0)
    assert stats.requests == 100
    assert stats.served == 100
    assert stats.shed == 0
    assert stats.errors == 0
    assert stats.error_rate == 0.0
    assert stats.throughput_rps == 10.0
    assert stats.p50_ms == 50.0
    assert stats.p95_ms == 95.0
    assert stats.p99_ms == 99.0
    assert stats.min_ms == 1.0
    assert stats.max_ms == 100.0
    assert stats.mean_ms == 50.5
    assert stats.status_codes == {"200": 100}


def test_429_is_shed_not_an_error(lt):
    data = samples(lt, [(200, 0.1)] * 10 + [(429, 0.001)] * 90)
    stats = lt.summarize(data, concurrency=32, wall_seconds=1.0)
    assert stats.shed == 90
    assert stats.errors == 0
    assert stats.error_rate == 0.0
    assert stats.status_codes == {"200": 10, "429": 90}
    # The instant 429s must not drag the served-request percentiles down.
    assert stats.p50_ms == 100.0


def test_throughput_counts_served_requests_only(lt):
    data = samples(lt, [(200, 0.1)] * 5 + [(429, 0.001)] * 5)
    stats = lt.summarize(data, concurrency=10, wall_seconds=2.0)
    assert stats.throughput_rps == 2.5


def test_errors_and_transport_failures_are_counted(lt):
    data = samples(lt, [(200, 0.1)] * 7 + [(500, 0.2), (503, 0.2)]) + \
        [lt.Sample(0, 0.5, "ConnectError: boom")]
    stats = lt.summarize(data, concurrency=2, wall_seconds=1.0)
    assert stats.served == 7
    assert stats.errors == 3
    assert stats.error_rate == 0.3
    assert stats.status_codes == {"0": 1, "200": 7, "500": 1, "503": 1}
    assert stats.error_examples == ["ConnectError: boom"]


def test_summarize_with_nothing_served(lt):
    stats = lt.summarize(samples(lt, [(429, 0.001)] * 4), concurrency=8,
                         wall_seconds=0.5)
    assert stats.p50_ms is None and stats.mean_ms is None
    assert stats.throughput_rps == 0.0
    assert stats.error_rate == 0.0


def test_summarize_of_an_empty_run(lt):
    stats = lt.summarize([], concurrency=1, wall_seconds=1.0)
    assert stats.requests == 0 and stats.error_rate == 0.0


def test_format_stats_mentions_every_status_code(lt):
    data = samples(lt, [(200, 0.1), (429, 0.01), (500, 0.3)])
    text = lt.format_stats(lt.summarize(data, concurrency=3, wall_seconds=1.0))
    for code in ("200", "429", "500"):
        assert code in text
    assert "error rate" in text


# --------------------------------------------------------------------------- requests

def test_requests_are_deterministic(lt):
    first = lt.build_requests(10, endpoint="query", connection_id="c1")
    second = lt.build_requests(10, endpoint="query", connection_id="c1")
    assert first == second
    assert len(first) == 10
    assert all(body["connection_id"] == "c1" for body in first)
    # The fixed question set rotates in order.
    assert first[0]["question"] == lt.QUESTIONS[0]
    assert first[len(lt.QUESTIONS)]["question"] == lt.QUESTIONS[0]


def test_refusal_endpoint_sends_refusal_questions(lt):
    bodies = lt.build_requests(4, endpoint="refusal", connection_id="c1")
    assert [body["question"] for body in bodies] == list(lt.REFUSAL_QUESTIONS)


def test_thread_ids_are_unique_per_request(lt):
    bodies = lt.build_requests(5, endpoint="query", connection_id="c1",
                               thread_prefix="load-c8")
    assert len({body["thread_id"] for body in bodies}) == 5


# --------------------------------------------------------------------------- arguments

def test_defaults(lt):
    args = lt.resolve_args([])
    assert args.base_url == "http://127.0.0.1:8000"
    assert args.concurrency == [1, 8, 32]
    assert args.endpoint == "query"
    assert args.requests >= 1


def test_concurrency_list_is_parsed(lt):
    assert lt.parse_concurrency("1,4,16") == [1, 4, 16]
    assert lt.parse_concurrency(" 2 , 8 ") == [2, 8]
    assert lt.resolve_args(["--concurrency", "1,2,3"]).concurrency == [1, 2, 3]


@pytest.mark.parametrize("text", ["0", "-1", "", "x", "1,0"])
def test_bad_concurrency_is_rejected(lt, text):
    with pytest.raises(Exception):
        lt.parse_concurrency(text)


def test_bad_endpoint_is_rejected(lt):
    with pytest.raises(SystemExit):
        lt.resolve_args(["--endpoint", "everything"])


def test_zero_requests_is_rejected(lt):
    with pytest.raises(SystemExit):
        lt.resolve_args(["--requests", "0"])


def test_session_file_supplies_the_connection(lt, tmp_path):
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"base_url": "http://127.0.0.1:8099",
                                   "api_key": "k", "connection_id": "c"}))
    args = lt.resolve_args(["--session", str(session)])
    assert args.base_url == "http://127.0.0.1:8099"
    assert args.api_key == "k"
    assert args.connection_id == "c"


def test_command_line_wins_over_the_session_file(lt, tmp_path):
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"base_url": "http://127.0.0.1:8099",
                                   "api_key": "from-file"}))
    args = lt.resolve_args(["--session", str(session),
                            "--base-url", "http://example.internal:80",
                            "--api-key", "from-flag"])
    assert args.base_url == "http://example.internal:80"
    assert args.api_key == "from-flag"


# --------------------------------------------------------------------------- the server

def test_server_script_scripts_every_node():
    server = _load("loadtest_server")
    for node in ("gatekeeper", "query_planner", "sql_generator", "formatter",
                 "correction_plan", "correction_sql"):
        reply = server.scripted_reply(node)
        assert reply and isinstance(reply, str)
    assert server.SCRIPTED_SQL.lower().startswith("select")
    # The planner reply and the gatekeeper reply must be JSON the nodes can read.
    for node in ("gatekeeper", "query_planner", "correction_plan"):
        json.loads(server.scripted_reply(node))
    assert "SQL:" in server.scripted_reply("sql_generator")
