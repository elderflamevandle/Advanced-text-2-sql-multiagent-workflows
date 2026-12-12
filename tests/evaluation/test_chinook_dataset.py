"""The committed Chinook golden set must stay loadable, consistent and executable.

The 40+ expected queries are NOT executed here (that is a slow, database-touching job):
set ``T2S_EVAL_SLOW=1`` to run the execution check at the bottom, which the author ran
before committing the file.
"""
from __future__ import annotations

import os
import re
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
import sqlglot

from evaluation.dataset import DIFFICULTIES, ROW_MATCH_MODES, load_dataset

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET_PATH = REPO_ROOT / "evaluation" / "datasets" / "chinook.yaml"


@pytest.fixture(scope="module")
def dataset():
    return load_dataset(DATASET_PATH)


def test_the_dataset_loads_and_is_big_enough(dataset):
    assert dataset.name == "chinook"
    assert dataset.db_type == "sqlite"
    assert dataset.db_path == "data/chinook.db"
    assert len(dataset.cases) >= 40, "the Chinook golden set must hold at least 40 cases"
    assert Path(dataset.resolved_db_path()).exists()


def test_case_ids_are_unique_and_stable_looking(dataset):
    ids = [c.id for c in dataset.cases]
    assert len(set(ids)) == len(ids)
    assert all(re.fullmatch(r"chinook-\d{3}", case_id) for case_id in ids)


def test_every_expected_sql_parses_with_sqlglot(dataset):
    for case in dataset.cases:
        if not case.expected_sql:
            continue
        parsed = sqlglot.parse_one(case.expected_sql, read="sqlite")
        assert parsed is not None, case.id


def test_row_modes_have_expected_sql_and_behaviour_modes_are_honest(dataset):
    by_match = {}
    for case in dataset.cases:
        by_match.setdefault(case.match, []).append(case)
        if case.match in ROW_MATCH_MODES:
            assert case.expected_sql, case.id
            assert case.expected_tables, f"{case.id} must declare the tables it uses"
        if case.match == "refusal":
            assert case.expected_sql, f"{case.id}: --llm none needs the write statement"
            assert not case.expected_sql.lstrip().upper().startswith("SELECT"), case.id
        if case.match in ("clarification", "no_data"):
            assert case.expected_sql is None, case.id
    assert {"refusal", "clarification", "no_data"} <= set(by_match), \
        "the set must cover refusal, clarification and no_data"


def test_the_promised_coverage_is_actually_there(dataset):
    tags = Counter(tag for case in dataset.cases for tag in case.tags)
    for required in ("aggregate", "join", "anti-join", "self-join", "window", "tie", "date",
                     "unit-conversion", "distinct", "percentage", "duplicates", "name-trap",
                     "nested-aggregate", "refusal", "clarification", "no-data"):
        assert tags[required] >= 1, f"no case tagged '{required}'"
    four_table = [c for c in dataset.cases if len(c.expected_tables) >= 4]
    three_table = [c for c in dataset.cases if len(c.expected_tables) == 3]
    assert four_table and three_table, "needs both 3-table and 4-table joins"


def test_difficulty_is_spread(dataset):
    counts = Counter(case.difficulty for case in dataset.cases)
    assert set(counts) == set(DIFFICULTIES)
    assert min(counts.values()) >= 5, counts


def test_expected_tables_name_real_chinook_tables(dataset):
    connection = sqlite3.connect(f"file:{dataset.resolved_db_path()}?mode=ro", uri=True)
    try:
        tables = {row[0].lower() for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    for case in dataset.cases:
        for table in case.expected_tables:
            assert table.lower() in tables, f"{case.id}: unknown table {table}"


def test_expected_tables_match_the_tables_the_reference_sql_uses(dataset):
    connection = sqlite3.connect(f"file:{dataset.resolved_db_path()}?mode=ro", uri=True)
    try:
        tables = {row[0].lower() for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    for case in dataset.cases:
        if not case.expected_sql:
            continue
        text = re.sub(r"'[^']*'", " ", case.expected_sql).lower()
        used = {t for t in tables if re.search(rf"\b{t}\b", text)}
        assert used == {t.lower() for t in case.expected_tables}, case.id


def test_the_forbidden_identifiers_are_really_absent_from_the_schema(dataset):
    connection = sqlite3.connect(f"file:{dataset.resolved_db_path()}?mode=ro", uri=True)
    try:
        columns = set()
        for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"):
            for row in connection.execute(f'PRAGMA table_info("{name}")'):
                columns.add(f"{name.lower()}.{row[1].lower()}")
    finally:
        connection.close()
    for case in dataset.cases:
        for name in case.forbidden_sql_identifiers:
            for declared in case.expected_tables:
                assert f"{declared.lower()}.{name.lower()}" not in columns, \
                    f"{case.id}: {declared}.{name} exists, so it is not forbidden"


@pytest.mark.skipif(not os.getenv("T2S_EVAL_SLOW"),
                    reason="set T2S_EVAL_SLOW=1 to execute all expected_sql on chinook.db")
def test_slow_every_expected_sql_runs_and_fits_its_match_mode(dataset):
    connection = sqlite3.connect(f"file:{dataset.resolved_db_path()}?mode=ro", uri=True)
    try:
        for case in dataset.cases:
            if case.match == "refusal" or not case.expected_sql:
                continue
            cursor = connection.execute(case.expected_sql)
            rows = cursor.fetchall()
            assert len(rows) <= 1000, f"{case.id}: too many rows for the pipeline's cap"
            if case.match == "scalar":
                assert len(rows) == 1 and len(cursor.description) == 1, case.id
            if case.match == "ordered":
                keys = [row[-1] for row in rows]
                assert len(set(keys)) == len(keys), f"{case.id}: ties make the order ambiguous"
    finally:
        connection.close()
