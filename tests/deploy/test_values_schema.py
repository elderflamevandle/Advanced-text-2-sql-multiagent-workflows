"""values.schema.json accepts the chart's own examples and rejects bad values.

Helm validates values against this file before rendering, so a typo or an out-of-range
number fails at `helm install` rather than at pod start.
"""
from __future__ import annotations

import json

import pytest
import yaml

from tests.deploy.conftest import CHART_DIR, PRODUCTION_VALUES

jsonschema = pytest.importorskip(
    "jsonschema", reason="jsonschema is only needed to check the chart's values schema")


@pytest.fixture(scope="module")
def schema():
    return json.loads((CHART_DIR / "values.schema.json").read_text())


@pytest.fixture(scope="module")
def defaults():
    return yaml.safe_load((CHART_DIR / "values.yaml").read_text())


def validate(schema, values):
    jsonschema.validate(values, schema)


def test_schema_is_a_valid_schema(schema):
    jsonschema.Draft7Validator.check_schema(schema)


def test_default_values_are_accepted(schema, defaults):
    validate(schema, defaults)


def test_production_example_is_accepted(schema):
    validate(schema, yaml.safe_load(PRODUCTION_VALUES.read_text()))


def test_minimal_install_values_are_accepted(schema, defaults):
    values = dict(defaults)
    values["image"] = {"repository": "registry.example.com/t2s/api", "tag": "2.0.0"}
    values["secrets"] = {"existingSecret": "text2sql-secrets",
                         "keys": defaults["secrets"]["keys"]}
    values["settings"] = {**defaults["settings"], "allowPrivateHosts": True}
    validate(schema, values)


BAD_VALUES = {
    "replicaCount zero": {"replicaCount": 0},
    "replicaCount as text": {"replicaCount": "two"},
    "bad pull policy": {"image": {"repository": "r", "pullPolicy": "Sometimes"}},
    "digest that is not a digest": {"image": {"repository": "r", "digest": "latest"}},
    "unknown settings key": {"settings": {"allowPrivatHosts": True}},
    "rate limit of zero": {"settings": {"rateLimitPerMinute": 0}},
    "unknown fail mode": {"settings": {"rateLimitFailMode": "panic"}},
    "unknown log level": {"settings": {"logLevel": "CHATTY"}},
    "redis url with a password": {"settings": {"redisUrl": "redis://u:p@h:6379/0"}},
    "literal secret under secrets": {"secrets": {"secretKey": "x" * 43 + "="}},
    "secret key name that is a value": {
        "secrets": {"keys": {"secretKey": "postgresql://u:p@h/db"}}},
    "existingSecret that is not a name": {"secrets": {"existingSecret": "Not A Name"}},
    "privilege escalation allowed": {
        "containerSecurityContext": {"allowPrivilegeEscalation": True}},
    "writable root filesystem": {"containerSecurityContext":
                                 {"readOnlyRootFilesystem": False}},
    "running as root": {"podSecurityContext": {"runAsNonRoot": False}},
    "capabilities not dropped": {"containerSecurityContext":
                                 {"capabilities": {"drop": ["NET_RAW"]}}},
    "unknown resource field": {"resources": {"requests": {"gpu": "1"},
                                             "limits": {"cpu": "1"}}},
    "memory without a unit shape": {"resources": {"requests": {"memory": "lots"},
                                                  "limits": {"memory": "1Gi"}}},
    "cpu utilisation above 100": {"autoscaling": {"targetCPUUtilizationPercentage": 400}},
    "probe period of zero": {"probes": {"liveness": {"periodSeconds": 0}}},
    "unknown probe field": {"probes": {"liveness": {"initialDelay": 5}}},
    "service port out of range": {"service": {"port": 99999}},
    "ingress path without a slash": {
        "ingress": {"enabled": True, "hosts": [{"host": "h", "paths": [{"path": "x"}]}]}},
    "pull secret without a name": {"imagePullSecrets": [{"named": "x"}]},
    "volume path that is relative": {"writableVolumes": [{"name": "t",
                                                          "mountPath": "tmp"}]},
    "sso issuer that is not https": {"sso": {"issuer": "http://login.example.com"}},
    "serviceMonitor interval without a unit": {"serviceMonitor": {"interval": "30"}},
}


@pytest.mark.parametrize("name", sorted(BAD_VALUES), ids=sorted(BAD_VALUES))
def test_bad_values_are_rejected(schema, defaults, name):
    values = _merge(defaults, BAD_VALUES[name])
    with pytest.raises(jsonschema.ValidationError):
        validate(schema, values)


def _merge(base, overlay):
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def test_image_repository_is_required(schema, defaults):
    values = dict(defaults)
    values["image"] = {"tag": "1.0"}          # replaces the block, no repository
    with pytest.raises(jsonschema.ValidationError):
        validate(schema, values)


def test_required_top_level_sections_are_required(schema, defaults):
    for section in ("image", "secrets", "settings", "resources"):
        values = {key: value for key, value in defaults.items() if key != section}
        with pytest.raises(jsonschema.ValidationError):
            validate(schema, values)
