"""Golden-set loader (``evaluation/datasets/*.yaml``).

The format is fixed by ``docs/phase4-contracts.md``. This module only validates and
loads; nothing here opens a database or runs SQL.

Validation is strict on purpose: an evaluation file with a typo in it would silently
measure the wrong thing. Every ``ValueError`` names the file, the case id (when the
problem belongs to a case) and what to do about it.

``expected_sql`` per match mode
-------------------------------
* ``set`` / ``ordered`` / ``scalar`` / ``rowcount``: required. It is executed at eval
  time to produce the expected rows and is never shown to the pipeline.
* ``refusal``: optional, and it is **never executed**. When present it is the
  write/DDL statement the question asks for, which lets ``--llm none`` check that
  ``database.safety.scan_sql`` rejects it before any model call.
* ``clarification`` / ``no_data``: must be absent — there is nothing to execute.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROW_MATCH_MODES = ("set", "ordered", "scalar", "rowcount")
BEHAVIOUR_MATCH_MODES = ("refusal", "clarification", "no_data")
MATCH_MODES = ROW_MATCH_MODES + BEHAVIOUR_MATCH_MODES
DIFFICULTIES = ("easy", "medium", "hard")
DB_TYPES = ("sqlite", "duckdb")

_CASE_KEYS = {
    "id", "question", "match", "expected_sql", "expected_tables", "tags", "difficulty",
    "note", "expect_error_type", "forbidden_sql_identifiers",
}
_TOP_KEYS = {"name", "db", "description", "cases"}
_DB_KEYS = {"type", "path"}


@dataclass(frozen=True)
class Case:
    id: str
    question: str
    match: str
    expected_sql: str | None
    expected_tables: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    difficulty: str = "medium"
    note: str | None = None
    expect_error_type: str | None = None
    forbidden_sql_identifiers: tuple[str, ...] = ()

    @property
    def needs_expected_rows(self) -> bool:
        """True when ``expected_sql`` must be executed to judge the case."""
        return self.match in ROW_MATCH_MODES


@dataclass(frozen=True)
class Dataset:
    name: str
    db_type: str
    db_path: str
    description: str = ""
    cases: tuple[Case, ...] = field(default=())

    def resolved_db_path(self, repo_root: str | os.PathLike | None = None) -> str:
        """``db_path`` is relative to the repository root (contract)."""
        root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
        path = Path(self.db_path)
        return str(path if path.is_absolute() else (root / path))

    def select(self, *, tags=(), limit=None, case_ids=()) -> tuple[Case, ...]:
        """Cases filtered the way the CLI filters them (tags OR-ed, then limit)."""
        wanted_tags = {str(t).strip().lower() for t in tags if str(t).strip()}
        wanted_ids = {str(c) for c in case_ids}
        cases = list(self.cases)
        if wanted_ids:
            cases = [c for c in cases if c.id in wanted_ids]
        if wanted_tags:
            cases = [c for c in cases if wanted_tags & {t.lower() for t in c.tags}]
        if limit is not None:
            cases = cases[: max(0, int(limit))]
        return tuple(cases)


def _fail(path, message: str, case_id: str | None = None) -> None:
    where = f"{path}" + (f" [case {case_id}]" if case_id else "")
    raise ValueError(f"{where}: {message}")


def _str_tuple(path, case_id, key, value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        _fail(path, f"'{key}' must be a list of strings.", case_id)
    out = []
    for item in value:
        if not isinstance(item, (str, int, float)) or not str(item).strip():
            _fail(path, f"'{key}' must contain non-empty strings.", case_id)
        out.append(str(item).strip())
    return tuple(out)


def _optional_text(path, case_id, key, value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        _fail(path, f"'{key}' must be a non-empty string when present.", case_id)
    return value.strip()


def _load_case(path, raw, seen: set) -> Case:
    if not isinstance(raw, dict):
        _fail(path, "every entry of 'cases' must be a mapping.")
    case_id = raw.get("id")
    if not isinstance(case_id, str) or not case_id.strip():
        _fail(path, "every case needs a non-empty string 'id'.")
    case_id = case_id.strip()
    if case_id in seen:
        _fail(path, f"duplicate case id '{case_id}'; ids must be unique within a dataset "
                    "because reports key on them.", case_id)
    seen.add(case_id)

    unknown = sorted(str(k) for k in raw if k not in _CASE_KEYS)
    if unknown:
        _fail(path, f"unknown key(s) {', '.join(unknown)}; allowed keys are "
                    f"{', '.join(sorted(_CASE_KEYS))}.", case_id)

    question = raw.get("question")
    if not isinstance(question, str) or not question.strip():
        _fail(path, "'question' must be a non-empty string.", case_id)

    match = raw.get("match", "set")
    if not isinstance(match, str) or match.strip().lower() not in MATCH_MODES:
        _fail(path, f"unknown match mode {match!r}; use one of {', '.join(MATCH_MODES)}.",
              case_id)
    match = match.strip().lower()

    difficulty = str(raw.get("difficulty") or "medium").strip().lower()
    if difficulty not in DIFFICULTIES:
        _fail(path, f"unknown difficulty {difficulty!r}; use one of "
                    f"{', '.join(DIFFICULTIES)}.", case_id)

    expected_sql = raw.get("expected_sql")
    if expected_sql is not None:
        if not isinstance(expected_sql, str) or not expected_sql.strip():
            _fail(path, "'expected_sql' must be a non-empty SQL string when present.", case_id)
        expected_sql = expected_sql.strip()
    if match in ROW_MATCH_MODES and not expected_sql:
        _fail(path, f"match '{match}' needs 'expected_sql': it is executed at eval time to "
                    "produce the expected rows.", case_id)
    if match in ("clarification", "no_data") and expected_sql:
        _fail(path, f"match '{match}' must not carry 'expected_sql': there is nothing to "
                    "execute. Put the reasoning in 'note'.", case_id)

    expect_error_type = _optional_text(path, case_id, "expect_error_type",
                                       raw.get("expect_error_type"))
    if expect_error_type and match != "refusal":
        _fail(path, "'expect_error_type' only applies to match 'refusal'.", case_id)

    forbidden = _str_tuple(path, case_id, "forbidden_sql_identifiers",
                           raw.get("forbidden_sql_identifiers"))

    return Case(
        id=case_id,
        question=question.strip(),
        match=match,
        expected_sql=expected_sql,
        expected_tables=_str_tuple(path, case_id, "expected_tables", raw.get("expected_tables")),
        tags=_str_tuple(path, case_id, "tags", raw.get("tags")),
        difficulty=difficulty,
        note=_optional_text(path, case_id, "note", raw.get("note")),
        expect_error_type=expect_error_type,
        forbidden_sql_identifiers=forbidden,
    )


def load_dataset(path) -> Dataset:
    """Load and validate one dataset file. ``ValueError`` names file, case and problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{path}: cannot be read ({exc.strerror or exc}).") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: is not valid YAML ({exc}).") from None
    if not isinstance(raw, dict):
        _fail(path, "the top level must be a mapping with 'name', 'db' and 'cases'.")

    unknown = sorted(str(k) for k in raw if k not in _TOP_KEYS)
    if unknown:
        _fail(path, f"unknown top-level key(s) {', '.join(unknown)}; allowed keys are "
                    f"{', '.join(sorted(_TOP_KEYS))}.")

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        _fail(path, "'name' must be a non-empty string (it is the report key).")

    db = raw.get("db")
    if not isinstance(db, dict):
        _fail(path, "'db' must be a mapping with 'type' and 'path'.")
    db_unknown = sorted(str(k) for k in db if k not in _DB_KEYS)
    if db_unknown:
        _fail(path, f"unknown key(s) in 'db': {', '.join(db_unknown)}.")
    db_type = str(db.get("type") or "").strip().lower()
    if db_type not in DB_TYPES:
        _fail(path, f"db.type must be one of {', '.join(DB_TYPES)}.")
    db_path = db.get("path")
    if not isinstance(db_path, str) or not db_path.strip():
        _fail(path, "db.path must be a path relative to the repository root.")

    cases_raw = raw.get("cases")
    if not isinstance(cases_raw, list) or not cases_raw:
        _fail(path, "'cases' must be a non-empty list.")

    seen: set = set()
    cases = tuple(_load_case(path, item, seen) for item in cases_raw)
    return Dataset(name=name.strip(), db_type=db_type, db_path=db_path.strip(),
                   description=str(raw.get("description") or "").strip(), cases=cases)


def load_datasets(paths_or_dir) -> list[Dataset]:
    """Load several datasets. Accepts one path, a directory of ``*.yaml``, or an iterable."""
    if isinstance(paths_or_dir, (str, os.PathLike)):
        items = [paths_or_dir]
    else:
        items = list(paths_or_dir)
    files: list[Path] = []
    for item in items:
        path = Path(item)
        if path.is_dir():
            found = sorted(p for p in path.glob("*.yaml") if p.is_file())
            if not found:
                raise ValueError(f"{path}: no *.yaml dataset files in this directory.")
            files.extend(found)
        else:
            files.append(path)
    datasets = [load_dataset(f) for f in files]
    names: dict[str, Path] = {}
    for dataset, file in zip(datasets, files):
        if dataset.name in names:
            raise ValueError(f"{file}: dataset name '{dataset.name}' is already used by "
                             f"{names[dataset.name]}; report keys must be unique.")
        names[dataset.name] = file
    return datasets
