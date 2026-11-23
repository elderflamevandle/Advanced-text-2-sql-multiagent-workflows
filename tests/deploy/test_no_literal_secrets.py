"""The chart must refuse a literal secret, and no file may carry one.

Two separate things are checked:
  * the template guard: a values path that could carry a secret fails the render with an
    explanation rather than quietly producing a manifest;
  * the files on disk: everything under deploy/ plus docker-compose.yml is walked and
    scanned for values that look like real credentials.
"""
from __future__ import annotations

import re

import pytest
import yaml

from tests.deploy import helmlite
from tests.deploy.conftest import CHART_DIR, COMPOSE_FILE, DEPLOY_DIR

# Values that look like a real credential rather than a placeholder.
SECRET_SHAPES = (
    # Fernet key: 44 url-safe base64 characters ending in '='
    re.compile(r"\b[A-Za-z0-9_-]{43}=\b"),
    # OpenAI / Groq style keys
    re.compile(r"\b(?:sk|pk|gsk|rk)-[A-Za-z0-9_-]{16,}\b"),
    # AWS access key id
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Private key block
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    # A URL with real-looking embedded credentials (a placeholder is upper case or ...)
    re.compile(r"[a-z][a-z0-9+.-]*://[^\s:/@]+:(?!PASSWORD\b|password\b|\.\.\.)"
               r"[^\s:/@]{6,}@"),
    # JWT
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
)

# Lines that legitimately mention a secret name or a placeholder.
PLACEHOLDER_HINTS = ("PASSWORD", "password", "...", "<", "example", "CHANGEME",
                     "your-", "redacted")


def _files_to_scan():
    files = sorted(path for path in DEPLOY_DIR.rglob("*")
                   if path.is_file() and not path.name.startswith("."))
    return files + [COMPOSE_FILE]


def test_there_is_something_to_scan():
    assert len(_files_to_scan()) > 5


@pytest.mark.parametrize("path", _files_to_scan(), ids=lambda p: p.name)
def test_file_carries_no_literal_secret(path):
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        for shape in SECRET_SHAPES:
            match = shape.search(line)
            if not match:
                continue
            if any(hint in line for hint in PLACEHOLDER_HINTS):
                continue
            pytest.fail(f"{path}:{number} looks like a literal secret "
                        f"({match.group()[:12]}...)")


def test_no_secret_manifest_under_deploy_carries_data():
    """A Secret in the chart's output may never have data or stringData."""
    for path in DEPLOY_DIR.rglob("*.yaml"):
        text = path.read_text()
        if "kind: Secret" not in text:
            continue
        assert "stringData:" not in text, f"{path} writes stringData"
        # `data` may appear in a ConfigMap in the same file; only reject it for a Secret.
        for block in text.split("kind: Secret")[1:]:
            head = block.split("kind:")[0]
            assert not re.search(r"^\s*(data|stringData):", head, re.M), \
                f"{path} gives a Secret a data block"


def test_values_yaml_secrets_block_has_no_room_for_a_value():
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    assert set(values["secrets"]) == {"existingSecret", "keys"}
    assert values["secrets"]["existingSecret"] == ""
    for field, key in values["secrets"]["keys"].items():
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key), (field, key)


# --------------------------------------------------------------------------- the guard

def render(overrides):
    return helmlite.render_chart(CHART_DIR, overrides)


FERNET_LOOKALIKE = "x" * 43 + "="


@pytest.mark.parametrize("overrides, expected", [
    # A secret passed as a new key under `secrets`.
    ({"secrets": {"secretKey": FERNET_LOOKALIKE}}, "not a chart value"),
    ({"secrets": {"groqApiKey": "gsk_abcdefghijklmnop"}}, "not a chart value"),
    # A secret passed as the *value* of a key name.
    ({"secrets": {"keys": {"secretKey": FERNET_LOOKALIKE}}}, "must be the NAME of a key"),
    ({"secrets": {"keys": {"metadataUrl":
                           "postgresql://t2s:hunter2@db:5432/t2s"}}},
     "must be the NAME of a key"),
    # A connection URL with a password in the ConfigMap half of the values.
    ({"settings": {"redisUrl": "redis://default:hunter2@redis:6379/0"}},
     "embedded password"),
    # extraEnv with a literal value for a secret-looking name.
    ({"extraEnv": [{"name": "VENDOR_API_KEY", "value": "abc123"}]},
     "literal value for what looks like a secret"),
    ({"extraEnv": [{"name": "DB_PASSWORD", "value": "hunter2"}]},
     "literal value for what looks like a secret"),
])
def test_literal_secret_fails_the_render(overrides, expected):
    with pytest.raises(helmlite.TemplateFail) as error:
        render(overrides)
    message = str(error.value)
    assert expected in message
    # The message has to tell the operator what to do instead.
    assert "Secret" in message


def test_the_guard_runs_before_any_manifest_is_produced():
    """A bad value must not produce a partially rendered Deployment."""
    with pytest.raises(helmlite.TemplateFail):
        render({"secrets": {"keys": {"adminApiKey": FERNET_LOOKALIKE}}})


@pytest.mark.parametrize("overrides", [
    {"extraEnv": [{"name": "VENDOR_API_KEY",
                   "valueFrom": {"secretKeyRef": {"name": "vendor", "key": "k"}}}]},
    {"extraEnv": [{"name": "PYTHONHASHSEED", "value": "0"}]},
    {"settings": {"redisUrl": "redis://redis:6379/0"}},
    {"secrets": {"existingSecret": "text2sql-secrets"}},
])
def test_legitimate_values_still_render(overrides):
    assert helmlite.documents(render(overrides))
