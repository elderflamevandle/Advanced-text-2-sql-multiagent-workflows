#!/usr/bin/env python3
"""Start the API with a scripted model, a throwaway metadata store and one seeded tenant.

For `scripts/loadtest.py`: the pipeline calls an LLM on the answer path, so measuring the
service needs either a provider key or a model that is not a provider. This starts the
real FastAPI application, unchanged, with one substitution:

    llm.fallback.get_llm  ->  a FallbackClient wrapping langchain_core's
                              GenericFakeChatModel, which returns a fixed reply per node

Everything else is the production path: the HTTP layer, auth, the rate limiter, the
admission gate, the LangGraph run, the safety scanner, the executor and a real SQLite
database. The replies are fixed strings, so the SQL that is executed is the same on every
run and the numbers are comparable between runs. What it does NOT measure: provider
latency, provider token streaming, prompt size effects, or anything about answer quality.

    python scripts/loadtest_server.py --out /tmp/t2s-loadtest.json &
    python scripts/loadtest.py --session /tmp/t2s-loadtest.json

The JSON file holds base_url, api_key and connection_id. The API key is generated for
this process only and the metadata store is a throwaway SQLite file that is deleted on
exit; nothing is written to the repository.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# The SQL the scripted "model" generates. One statement, read-only, cheap, and valid
# against the bundled Chinook database, so the executor and the scanner do real work.
SCRIPTED_SQL = ("SELECT CustomerId, FirstName, LastName FROM Customer "
                "ORDER BY CustomerId LIMIT 20")

_PLAN = ('{"select": ["*"], "from": "Customer", "joins": [], "where": [], '
         '"group_by": [], "order_by": [], "limit": 20, "ctes": [], '
         '"complexity": "simple", "needs_clarification": false, '
         '"clarification_question": ""}')


def scripted_reply(node: str) -> str:
    """The fixed reply for each graph node."""
    if node == "gatekeeper":
        return '{"category": "sql", "intent": "question", "response": ""}'
    if node == "query_planner":
        return _PLAN
    if node in ("sql_generator", "correction_sql"):
        return f"SQL:\n{SCRIPTED_SQL}\nEXPLANATION:\nScripted answer for the load test."
    if node == "correction_plan":
        return ('{"error_category": "syntax_error", "root_cause": "scripted", '
                '"correction_steps": [], "affected_clauses": [], '
                '"suggested_changes": {}, "confidence": "low"}')
    # formatter and anything else
    return "Twenty customers, ordered by id."


def scripted_get_llm_factory():
    """A drop-in for ``llm.fallback.get_llm``: no network, no key, no provider."""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    from llm.fallback import FallbackClient
    from llm.usage_tracker import UsageTracker

    def get_llm(node: str, state: dict | None = None):
        message = AIMessage(
            content=scripted_reply(node),
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        model = GenericFakeChatModel(messages=iter([message] * 8))
        return FallbackClient(model, None, None, UsageTracker(), node_name=node,
                              state=state)

    return get_llm


def install_scripted_model() -> None:
    """Patch every module that already imported get_llm, plus llm.fallback itself."""
    import llm.fallback

    scripted = scripted_get_llm_factory()
    llm.fallback.get_llm = scripted
    for name, module in list(sys.modules.items()):
        if name.startswith(("agents.", "graph.")) and getattr(module, "get_llm", None):
            module.get_llm = scripted


def seed(db_path: Path, rate_limit: int) -> dict:
    """Create a tenant, an API key and a connection to a local SQLite database."""
    from api.auth import AuthStore
    from database.registry import get_registry

    store = AuthStore()
    store.ensure_schema()
    tenant = store.create_tenant("loadtest")
    _record, api_key = store.create_key(tenant.id)
    info = get_registry().register(
        tenant.id, "loadtest", "sqlite", {"db_path": str(db_path)})
    return {"tenant_id": tenant.id,
            "api_key": api_key,
            "connection_id": info.id,
            "rate_limit_per_minute": rate_limit}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the API with a scripted model for scripts/loadtest.py.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--db", type=Path, default=REPO_ROOT / "data" / "chinook.db",
                        help="SQLite/DuckDB file the questions run against (opened "
                             "read-only by the connector)")
    parser.add_argument("--out", type=Path, required=True,
                        help="Where to write base_url/api_key/connection_id as JSON")
    parser.add_argument("--rate-limit", type=int, default=100000,
                        help="T2S_RATE_LIMIT_PER_MINUTE. The default is deliberately "
                             "high: measure the service, then lower it to see the "
                             "shedding behaviour (default: %(default)s)")
    parser.add_argument("--max-concurrent", type=int, default=8,
                        help="T2S_MAX_CONCURRENT_QUERIES (default: %(default)s)")
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args(argv)

    if not args.db.exists():
        parser.error(f"{args.db} does not exist; build it first "
                     f"(scripts/make_healthcare_db.py, or ship data/chinook.db)")

    # A throwaway metadata store: a private temporary SQLite file, removed at exit, and
    # no encryption key required (database/metadata.py).
    os.environ["T2S_METADATA_URL"] = "sqlite://"
    os.environ["T2S_CHECKPOINT_URL"] = "memory://"
    os.environ["T2S_ALLOW_FILE_DATABASES"] = "true"
    os.environ["T2S_ALLOW_PRIVATE_HOSTS"] = "true"
    os.environ["T2S_RATE_LIMIT_PER_MINUTE"] = str(args.rate_limit)
    os.environ["T2S_MAX_CONCURRENT_QUERIES"] = str(args.max_concurrent)
    os.environ.pop("T2S_REDIS_URL", None)
    # Make sure no real provider can be reached even if a key is in the environment.
    for key in ("GROQ_API_KEY", "OPENAI_API_KEY"):
        os.environ.pop(key, None)

    sys.path.insert(0, str(REPO_ROOT))
    import uvicorn

    from api.main import app

    install_scripted_model()
    session = seed(args.db, args.rate_limit)
    session["base_url"] = f"http://{args.host}:{args.port}"
    args.out.write_text(json.dumps(session, indent=2) + "\n")
    print(f"loadtest server on {session['base_url']}; session written to {args.out}",
          flush=True)

    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level,
                access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
