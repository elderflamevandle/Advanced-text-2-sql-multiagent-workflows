"""Evaluation harness: golden datasets, a runner over the real pipeline, metrics, reports.

Entry points:
    python -m evaluation run   --datasets evaluation/datasets/chinook.yaml --llm real --out DIR
    python -m evaluation run   --datasets evaluation/datasets/chinook.yaml --llm none --out DIR
    python -m evaluation gate  --report DIR/report.json --baseline evaluation/baseline.json

Nothing here is imported by the answer path, and importing this package costs nothing
beyond the standard library.
"""
