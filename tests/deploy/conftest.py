"""Shared paths and fixtures for the deployment tests."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART_DIR = REPO_ROOT / "deploy" / "helm" / "text2sql"
DEPLOY_DIR = REPO_ROOT / "deploy"
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
PRODUCTION_VALUES = CHART_DIR / "values-production.example.yaml"

# API groups the chart's objects need. Without monitoring.coreos.com/v1 the ServiceMonitor
# template refuses to render, which is intentional.
DEFAULT_API_VERSIONS = ("v1", "apps/v1", "networking.k8s.io/v1", "policy/v1",
                        "autoscaling/v2")
WITH_PROMETHEUS = DEFAULT_API_VERSIONS + ("monitoring.coreos.com/v1",)


@pytest.fixture(scope="session")
def chart_dir() -> Path:
    return CHART_DIR


@pytest.fixture(scope="session")
def production_values() -> dict:
    return yaml.safe_load(PRODUCTION_VALUES.read_text())


@pytest.fixture(scope="session")
def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text())
