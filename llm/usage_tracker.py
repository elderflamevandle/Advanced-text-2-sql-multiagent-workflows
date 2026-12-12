"""Per-query token and cost accounting.

Prices live in ``config/config.yaml`` under ``llm.pricing`` (USD per 1,000 tokens), not in
this module. A model that is not priced there is reported as **unknown**, not as free:
``estimated_cost_usd`` is ``None``, and a warning is logged once per model name. Callers
must show "unknown" rather than $0.00 for such a call -- see ``total_cost`` for summing a
list of entries that may contain unknowns.
"""
import logging
import threading
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_warned_models: set[str] = set()
_warn_lock = threading.Lock()


def _pricing() -> dict[str, tuple[float, float]]:
    """``{model: (input_per_1k, output_per_1k)}`` from config/config.yaml (cached by mtime)."""
    from llm.config import get_section

    table: dict[str, tuple[float, float]] = {}
    for model, rates in (get_section("llm").get("pricing") or {}).items():
        if not isinstance(rates, dict):
            continue
        try:
            table[str(model)] = (float(rates.get("input_per_1k", 0.0)),
                                 float(rates.get("output_per_1k", 0.0)))
        except (TypeError, ValueError):
            logger.warning("llm.pricing: ignoring malformed rates for model %r", model)
    return table


def __getattr__(name):
    # Backwards compatibility: llm.COST_TABLE used to be a module-level dict literal.
    if name == "COST_TABLE":
        return _pricing()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def price_for(model: str) -> tuple[float, float] | None:
    """Rates for a model, or None when its price is unknown.

    Providers may report dated variants (e.g. "gpt-4o-mini-2024-07-18"): the longest known
    model name that prefixes the reported one is used.
    """
    table = _pricing()
    rates = table.get(model)
    if rates is None and isinstance(model, str):
        matches = [name for name in table if model.startswith(name)]
        rates = table[max(matches, key=len)] if matches else None
    return rates


def _warn_unpriced(model: str) -> None:
    with _warn_lock:
        if model in _warned_models:
            return
        _warned_models.add(model)
    logger.warning(
        "No price for model %r in llm.pricing (config/config.yaml): its cost is reported "
        "as unknown. Add the model's per-1k input and output prices to switch cost "
        "reporting on for it.", model)


def cost_for(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """Estimated USD cost of one call, or None when the model's price is unknown."""
    rates = price_for(model)
    if rates is None:
        _warn_unpriced(str(model))
        return None
    return (input_tokens / 1000) * rates[0] + (output_tokens / 1000) * rates[1]


def calculate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Backwards-compatible float cost: an unpriced model counts as 0.0.

    Prefer ``cost_for``, which distinguishes "free" from "price unknown".
    """
    return cost_for(model, input_tokens, output_tokens) or 0.0


def total_cost(entries) -> float | None:
    """Sum ``estimated_cost_usd`` over usage entries; None when any entry is unknown.

    An empty list totals 0.0: nothing was spent, and nothing is unknown.
    """
    total = 0.0
    for entry in entries or ():
        value = entry.get("estimated_cost_usd") if isinstance(entry, dict) else None
        if value is None:
            return None
        total += float(value)
    return total


def format_cost(value: float | None, digits: int = 6) -> str:
    """Render a cost for a human: "unknown" when it is None."""
    return "unknown" if value is None else f"${value:.{digits}f}"


def reset_price_warnings() -> None:
    """Forget which models have been warned about (tests)."""
    with _warn_lock:
        _warned_models.clear()


class UsageTracker:
    """In-memory per-query token/cost accumulator. Phase 9 adds DB persistence."""

    def __init__(self):
        self._entries: list[dict] = []

    def record(
        self,
        provider: str,
        model: str,
        node_name: str,
        input_tokens: int,
        output_tokens: int,
        state: dict | None = None,
    ) -> dict:
        entry = {
            "provider": provider,
            "model": model,
            "node_name": node_name,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            # None means "price unknown", not free. Consumers show "unknown".
            "estimated_cost_usd": cost_for(model, input_tokens, output_tokens),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._entries.append(entry)
        if state is not None:
            # Rebinds the key on the dict the node was given. LangGraph does not persist
            # in-place state mutation; graph.resilience.resilient_node hands each node a
            # shallow copy and returns the entries added here as a state update.
            existing = state.get("usage_metadata") or []
            state["usage_metadata"] = list(existing) + [entry]
        logger.debug("UsageTracker.record: %s/%s node=%s tokens=%d cost=%s",
                     provider, model, node_name, input_tokens + output_tokens,
                     format_cost(entry["estimated_cost_usd"]))
        return entry

    @property
    def entries(self) -> list[dict]:
        return list(self._entries)

    @property
    def total_cost_usd(self) -> float | None:
        """Total cost of the recorded calls, or None when any model's price is unknown."""
        return total_cost(self._entries)
