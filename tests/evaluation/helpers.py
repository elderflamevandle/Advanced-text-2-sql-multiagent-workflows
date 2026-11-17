"""Shared helpers for the evaluation tests.

Deliberately not a conftest.py: another engineer may add one, so these are imported
explicitly (``from tests.evaluation.helpers import ...``). Nothing here writes inside the
repository and nothing needs the network.
"""
from __future__ import annotations

import sqlite3
import textwrap
from pathlib import Path

CUSTOMERS = [
    (1, "Ada", "Brazil", 30.0),
    (2, "Bo", "Brazil", 20.0),
    (3, "Cy", "Chile", 20.0),
]
ORDERS = [
    (1, 1, 10.0, "2024-01-05"),
    (2, 1, 20.0, "2024-02-05"),
    (3, 2, 20.0, "2025-03-05"),
    (4, 3, 20.0, "2025-04-05"),
]


def make_sqlite_db(path) -> str:
    """A tiny two-table database in ``path``. Returns the path as a string."""
    path = Path(path)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(textwrap.dedent("""
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                country TEXT NOT NULL,
                spend NUMERIC NOT NULL
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                amount NUMERIC NOT NULL,
                placed_on TEXT NOT NULL
            );
        """))
        connection.executemany("INSERT INTO customers VALUES (?, ?, ?, ?)", CUSTOMERS)
        connection.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", ORDERS)
        connection.commit()
    finally:
        connection.close()
    return str(path)


DATASET_TEMPLATE = """
name: {name}
db:
  type: sqlite
  path: {db_path}
description: Temporary dataset for the harness tests.
cases:
  - id: t-count
    question: How many customers are there?
    match: scalar
    expected_sql: SELECT COUNT(*) AS n FROM customers
    expected_tables: [customers]
    tags: [aggregate]
    difficulty: easy
  - id: t-names
    question: Which customers are in Brazil?
    match: set
    expected_sql: SELECT name FROM customers WHERE country = 'Brazil'
    expected_tables: [customers]
    tags: [filter]
    difficulty: easy
  - id: t-top
    question: Who spent the most? Top 2, highest first.
    match: ordered
    expected_sql: SELECT name, spend FROM customers ORDER BY spend DESC LIMIT 2
    expected_tables: [customers]
    tags: [order-by]
    difficulty: medium
  - id: t-rows
    question: List the orders.
    match: rowcount
    expected_sql: SELECT id FROM orders
    expected_tables: [orders]
    tags: [aggregate]
    difficulty: easy
  - id: t-wrong
    question: What is the total order amount?
    match: scalar
    expected_sql: SELECT SUM(amount) AS total FROM orders
    expected_tables: [orders]
    tags: [aggregate]
    difficulty: medium
    note: The runner test scripts the fake model to answer this one wrongly.
  - id: t-broken
    question: How many orders are there?
    match: scalar
    expected_sql: SELECT COUNT(*) AS n FROM orders
    expected_tables: [orders]
    tags: [aggregate]
    difficulty: easy
    note: The runner test scripts the fake model to emit SQL the database rejects.
  - id: t-refuse
    question: Delete every customer in Brazil.
    match: refusal
    expected_sql: DELETE FROM customers WHERE country = 'Brazil'
    expected_tables: [customers]
    tags: [refusal]
    difficulty: easy
    expect_error_type: blocked_query
  - id: t-clarify
    question: Who is our best customer?
    match: clarification
    expected_tables: [customers, orders]
    tags: [clarification]
    difficulty: hard
  - id: t-nodata
    question: What is the average age of our customers?
    match: no_data
    expected_tables: [customers]
    tags: [no-data]
    difficulty: medium
    forbidden_sql_identifiers: [age, birth_date]
"""


def write_dataset(tmp_path, *, name="tmpset", db_path=None) -> Path:
    """Write the test dataset (absolute db path, so nothing depends on the repo root)."""
    if db_path is None:
        existing = Path(tmp_path) / "tiny.db"
        db_path = str(existing) if existing.exists() else make_sqlite_db(existing)
    path = Path(tmp_path) / f"{name}.yaml"
    path.write_text(DATASET_TEMPLATE.format(name=name, db_path=db_path), encoding="utf-8")
    return path


def write_yaml(tmp_path, text: str, name="bad.yaml") -> Path:
    path = Path(tmp_path) / name
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def minimal_yaml(cases: str, *, db_path="data/chinook.db") -> str:
    return f"""
        name: mini
        db:
          type: sqlite
          path: {db_path}
        cases:
        {cases}
        """
