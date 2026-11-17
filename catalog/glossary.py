"""Query vocabulary for table selection: a built-in synonym list plus per-connection terms.

Retrieval is lexical, so a question whose words do not appear in the schema reaches nothing
("how much came back from reimbursements" never reaches ``claim_payments``). The glossary
expands a question's words with words the schema is likely to use. Expanded terms are scored
at a lower weight than the words the user actually typed, so a glossary entry can only help a
table win against other tables, never outrank an exact name match.

Three layers, later ones win per term:

1. ``BUILTIN_GROUPS``: domain-neutral business and clinical vocabulary, shipped here.
2. the ``catalog.glossary`` section of ``config/config.yaml``, for a deployment::

       catalog:
         glossary_dir: config/glossary        # default; ``T2S_GLOSSARY_DIR`` overrides it
         glossary:
           synonyms:
             churn: [cancelled, canceled, terminated]
           groups:
             - [copay, copayment, coinsurance]

3. ``<glossary_dir>/<connection_id>.yaml`` (or ``.yml``), for one database. Same two keys::

       synonyms:
         reimbursement: [payment, paid, remittance]   # replaces the built-in entry
       groups:
         - [ward, department, unit]                   # every word maps to the others

A term defined in a later layer replaces that term's synonyms from an earlier one; terms a
layer does not mention keep their earlier meaning. An unknown connection id (or a missing or
unreadable file, which is logged once and never raised) leaves the built-in list in place.
Files are re-read when their size or modification time changes, so an operator can edit one
without restarting the service.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

GLOSSARY_DIR_ENV = "T2S_GLOSSARY_DIR"
DEFAULT_GLOSSARY_DIR = os.path.join("config", "glossary")
MAX_SYNONYMS_PER_TERM = 12

# Words that mean the same thing to a reader but not to a lexical index. Groups are
# symmetrical: every word expands to the others.
BUILTIN_GROUPS: tuple[tuple[str, ...], ...] = (
    # ------------------------------------------------------------------ commerce
    ("customer", "client", "buyer", "shopper"),
    ("order", "purchase"),
    ("revenue", "sales", "income", "turnover", "amount", "money", "cash", "takings"),
    ("employee", "staff", "worker", "headcount"),
    ("supplier", "vendor"),
    ("price", "cost", "charge", "rate"),
    ("address", "location"),
    ("invoice", "bill", "claim"),
    ("payment", "remittance", "reimbursement", "payout", "settlement", "paid"),
    ("salary", "wage", "payroll", "pay"),
    ("shipment", "shipping", "delivery", "parcel"),
    ("product", "item"),
    ("refund", "return"),
    ("quantity", "volume", "count"),
    ("discount", "coupon", "promotion"),
    # ------------------------------------------------------------------ clinical
    ("doctor", "physician", "provider", "clinician", "caregiver", "practitioner"),
    ("patient", "inpatient", "outpatient"),
    ("medication", "drug", "medicine", "prescription"),
    ("appointment", "visit", "encounter", "admission", "stay", "consultation"),
    ("department", "ward", "unit", "clinic", "service"),
    ("lab", "laboratory", "bloodwork", "labwork", "panel", "assay"),
    ("diagnosis", "condition", "ailment", "illness", "icd"),
    ("procedure", "operation", "surgery", "imaging", "scan"),
    ("allergy", "allergic", "intolerance"),
    ("insurer", "payer", "insurance", "carrier"),
    ("coverage", "policy", "plan", "benefit"),
    ("result", "reading", "measurement", "value"),
)


@dataclass(frozen=True)
class Glossary:
    """Stem -> other stems to add to a query, and where those entries came from."""
    terms: dict[str, tuple[str, ...]] = field(default_factory=dict)
    sources: tuple[str, ...] = ()

    def expand(self, term: str) -> tuple[str, ...]:
        return self.terms.get(term, ())

    def __len__(self) -> int:  # pragma: no cover - convenience
        return len(self.terms)


def _stemmer(stem=None):
    if stem is not None:
        return stem
    from catalog.retrieval import stem as default_stem  # noqa: PLC0415 - avoids a cycle

    return default_stem


def _groups_to_terms(groups, stem) -> dict[str, tuple[str, ...]]:
    terms: dict[str, tuple[str, ...]] = {}
    for group in groups:
        words = tuple(dict.fromkeys(stem(str(w).strip().lower()) for w in group
                                    if str(w).strip()))
        for word in words:
            others = tuple(w for w in words if w != word)
            if others:
                terms[word] = tuple(dict.fromkeys(terms.get(word, ()) + others))
    return terms


def _layer_to_terms(section, stem) -> dict[str, tuple[str, ...]]:
    """One ``{"synonyms": {...}, "groups": [[...]]}`` mapping, stemmed."""
    if not isinstance(section, dict):
        return {}
    terms = _groups_to_terms(section.get("groups") or (), stem)
    synonyms = section.get("synonyms") or {}
    if isinstance(synonyms, dict):
        for word, values in synonyms.items():
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, (list, tuple)):
                continue
            key = stem(str(word).strip().lower())
            if not key:
                continue
            terms[key] = tuple(dict.fromkeys(
                stem(str(v).strip().lower()) for v in values if str(v).strip()))[
                :MAX_SYNONYMS_PER_TERM]
    return {k: v for k, v in terms.items() if v}


def builtin_glossary(stem=None) -> Glossary:
    stem = _stemmer(stem)
    return Glossary(terms=_groups_to_terms(BUILTIN_GROUPS, stem), sources=("builtin",))


def glossary_dir(config=None) -> str:
    """Where per-connection glossary files live (env wins, then config, then the default)."""
    from_env = os.environ.get(GLOSSARY_DIR_ENV, "").strip()
    if from_env:
        return from_env
    if isinstance(config, dict):
        configured = str(config.get("glossary_dir") or "").strip()
        if configured:
            return configured
    return DEFAULT_GLOSSARY_DIR


def _config() -> dict:
    try:
        from llm.config import get_section  # noqa: PLC0415

        section = get_section("catalog")
        return section if isinstance(section, dict) else {}
    except Exception:  # noqa: BLE001 - config is optional
        return {}


def _read_yaml(path: str) -> dict:
    import yaml  # noqa: PLC0415

    with open(path, "r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle)
    return loaded if isinstance(loaded, dict) else {}


def _connection_file(directory: str, connection_id: str) -> str | None:
    if not connection_id or os.sep in connection_id or connection_id in (".", ".."):
        return None
    for suffix in (".yaml", ".yml"):
        path = os.path.join(directory, f"{connection_id}{suffix}")
        if os.path.isfile(path):
            return path
    return None


_cache: dict[tuple, Glossary] = {}
_cache_lock = threading.Lock()
_warned: set[str] = set()


def clear_cache() -> None:
    """Forget loaded glossaries (tests, and after editing a file in place)."""
    with _cache_lock:
        _cache.clear()
        _warned.clear()


def glossary_for(connection_id=None, *, config=None, stem=None) -> Glossary:
    """The glossary that applies to one connection: built-in, then config, then its file."""
    stem = _stemmer(stem)
    config = _config() if config is None else config
    directory = glossary_dir(config)
    path = _connection_file(directory, str(connection_id or ""))
    try:
        signature = os.stat(path) if path else None
    except OSError:
        signature, path = None, None
    key = (id(stem), repr(sorted((config or {}).get("glossary", {}).items())
                          if isinstance((config or {}).get("glossary"), dict) else None),
           path, None if signature is None else (signature.st_mtime_ns, signature.st_size))
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit

    terms = _groups_to_terms(BUILTIN_GROUPS, stem)
    sources = ["builtin"]
    section = (config or {}).get("glossary")
    if isinstance(section, dict):
        extra = _layer_to_terms(section, stem)
        if extra:
            terms.update(extra)
            sources.append("config:catalog.glossary")
    if path:
        try:
            extra = _layer_to_terms(_read_yaml(path), stem)
        except Exception as exc:  # noqa: BLE001 - a bad file must not break retrieval
            extra = {}
            if path not in _warned:
                _warned.add(path)
                logger.warning("Ignoring glossary file %s (%s)", path, type(exc).__name__)
        if extra:
            terms.update(extra)
            sources.append(path)
    glossary = Glossary(terms=terms, sources=tuple(sources))
    with _cache_lock:
        if len(_cache) > 64:
            _cache.clear()
        _cache[key] = glossary
    return glossary
