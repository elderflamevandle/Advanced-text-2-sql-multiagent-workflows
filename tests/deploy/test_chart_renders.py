"""Every chart template renders, for the default values and for a production values file.

Rendering is done by tests/deploy/helmlite.py, a small Go-template subset interpreter --
there is no Helm binary in this environment. Its module docstring lists what it does not
cover; these tests are not a substitute for `helm lint`.
"""
from __future__ import annotations

import pytest
import yaml

from tests.deploy import helmlite
from tests.deploy.conftest import CHART_DIR, DEFAULT_API_VERSIONS, WITH_PROMETHEUS

SECRET_NAME = "text2sql-secrets"
MINIMAL = {"secrets": {"existingSecret": SECRET_NAME}}


def render(overrides=None, api_versions=DEFAULT_API_VERSIONS):
    return helmlite.render_chart(CHART_DIR, overrides, api_versions=api_versions)


@pytest.fixture(scope="module")
def default_docs():
    return helmlite.documents(render())


@pytest.fixture(scope="module")
def prod_docs(production_values):
    return helmlite.documents(render(production_values))


# --------------------------------------------------------------------------- rendering

# Templates that are allowed to render nothing, because a value switches them off.
OPTIONAL = {"ingress.yaml", "servicemonitor.yaml", "secret.yaml", "hpa.yaml", "pdb.yaml",
            "networkpolicy.yaml", "serviceaccount.yaml"}


def _check_all_render(rendered, label):
    assert rendered, "nothing rendered"
    for name, text in rendered.items():
        if text.strip():
            continue
        assert name.rsplit("/", 1)[-1] in OPTIONAL, \
            f"{name} rendered empty with {label} and is not an optional object"


def test_every_template_renders_with_default_values():
    rendered = render()
    _check_all_render(rendered, "the default values")
    # These are not optional: they must always produce something.
    for name in ("deployment.yaml", "service.yaml", "configmap.yaml", "NOTES.txt"):
        assert rendered[f"text2sql/templates/{name}"].strip(), name


def test_every_template_renders_with_production_values(production_values):
    _check_all_render(render(production_values), "the production values")


def test_every_template_renders_with_everything_switched_on(production_values):
    overrides = dict(production_values)
    overrides["serviceMonitor"] = {"enabled": True}
    rendered = render(overrides, api_versions=WITH_PROMETHEUS)
    for name, text in rendered.items():
        if name.rsplit("/", 1)[-1] == "secret.yaml":
            continue          # createPlaceholderSecret is off with an existing Secret
        assert text.strip(), f"{name} rendered empty with everything enabled"


def test_rendered_yaml_parses(default_docs, prod_docs):
    for docs in (default_docs, prod_docs):
        for key, doc in docs.items():
            assert doc["apiVersion"] and doc["kind"], key
            assert doc["metadata"]["name"], key


def test_default_values_render_the_expected_objects(default_docs):
    kinds = {key.split("/")[0] for key in default_docs}
    assert {"Deployment", "Service", "ConfigMap", "ServiceAccount",
            "HorizontalPodAutoscaler", "PodDisruptionBudget", "NetworkPolicy"} <= kinds
    # Off by default.
    assert "Ingress" not in kinds
    assert "ServiceMonitor" not in kinds
    assert "Secret" not in kinds


def test_optional_objects_appear_when_enabled():
    docs = helmlite.documents(render(
        {"secrets": {"existingSecret": ""}, "createPlaceholderSecret": True,
         "ingress": {"enabled": True}, "serviceMonitor": {"enabled": True}},
        api_versions=WITH_PROMETHEUS))
    kinds = {key.split("/")[0] for key in docs}
    assert {"Ingress", "ServiceMonitor", "Secret"} <= kinds


def test_placeholder_secret_is_empty():
    docs = helmlite.documents(render({"secrets": {"existingSecret": ""},
                                      "createPlaceholderSecret": True}))
    secret = next(doc for key, doc in docs.items() if key.startswith("Secret/"))
    assert "data" not in secret and "stringData" not in secret
    assert secret["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


def test_placeholder_secret_conflicts_with_existing_secret():
    with pytest.raises(helmlite.TemplateFail) as error:
        render({"createPlaceholderSecret": True,
                "secrets": {"existingSecret": SECRET_NAME}})
    assert "mutually exclusive" in str(error.value)


def test_service_monitor_needs_the_operator_crds():
    with pytest.raises(helmlite.TemplateFail) as error:
        render({"serviceMonitor": {"enabled": True}}, api_versions=DEFAULT_API_VERSIONS)
    assert "monitoring.coreos.com/v1" in str(error.value)


# --------------------------------------------------------------------------- the pod

def container(docs):
    deployment = next(doc for key, doc in docs.items() if key.startswith("Deployment/"))
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return deployment, containers[0]


def test_probes_point_at_the_right_endpoints(default_docs):
    _, api = container(default_docs)
    assert api["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert api["startupProbe"]["httpGet"]["path"] == "/healthz"
    assert api["readinessProbe"]["httpGet"]["path"] == "/readyz"


def test_probe_delays_leave_room_for_startup(default_docs):
    _, api = container(default_docs)
    startup = api["startupProbe"]
    # The catalog is built on demand after startup, but the lifespan still has to build
    # the metadata schema, the registry and the checkpointer before anything answers.
    assert startup["periodSeconds"] * startup["failureThreshold"] >= 60
    assert api["livenessProbe"]["initialDelaySeconds"] >= 10
    # /readyz pings the metadata database with its own 5 s timeout.
    assert api["readinessProbe"]["timeoutSeconds"] > 5
    assert api["readinessProbe"]["failureThreshold"] >= 3


def test_security_context_is_locked_down(default_docs):
    deployment, api = container(default_docs)
    pod = deployment["spec"]["template"]["spec"]["securityContext"]
    assert pod["runAsNonRoot"] is True
    assert pod["runAsUser"] > 0
    assert pod["seccompProfile"]["type"] == "RuntimeDefault"
    ctx = api["securityContext"]
    assert ctx["allowPrivilegeEscalation"] is False
    assert ctx["readOnlyRootFilesystem"] is True
    assert ctx["runAsNonRoot"] is True
    assert ctx["capabilities"]["drop"] == ["ALL"]


def test_read_only_root_filesystem_has_writable_mounts(default_docs):
    deployment, api = container(default_docs)
    volumes = deployment["spec"]["template"]["spec"]["volumes"]
    assert volumes, "a read-only root filesystem needs somewhere to write"
    for volume in volumes:
        assert "emptyDir" in volume, f"{volume['name']} is not an emptyDir"
    mounted = {mount["mountPath"] for mount in api["volumeMounts"]}
    assert {"/app/.t2s", "/tmp"} <= mounted
    assert {volume["name"] for volume in volumes} == \
           {mount["name"] for mount in api["volumeMounts"]}


def test_resources_have_requests_and_limits(default_docs):
    _, api = container(default_docs)
    for section in ("requests", "limits"):
        assert api["resources"][section]["cpu"]
        assert api["resources"][section]["memory"]


def test_service_account_token_is_not_mounted(default_docs):
    deployment, _ = container(default_docs)
    assert deployment["spec"]["template"]["spec"]["automountServiceAccountToken"] is False


def test_rollout_does_not_drop_capacity(default_docs):
    deployment, _ = container(default_docs)
    assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0


def test_replicas_are_left_to_the_hpa_when_autoscaling_is_on(default_docs):
    deployment, _ = container(default_docs)
    assert "replicas" not in deployment["spec"]
    hpa = next(doc for key, doc in default_docs.items()
               if key.startswith("HorizontalPodAutoscaler/"))
    assert hpa["spec"]["scaleTargetRef"]["name"] == deployment["metadata"]["name"]
    assert hpa["spec"]["minReplicas"] >= 1


def test_replicas_are_set_when_autoscaling_is_off():
    docs = helmlite.documents(render({"autoscaling": {"enabled": False},
                                      "replicaCount": 4}))
    deployment = next(doc for key, doc in docs.items() if key.startswith("Deployment/"))
    assert deployment["spec"]["replicas"] == 4


def test_config_checksum_changes_with_the_settings():
    def checksum(overrides):
        docs = helmlite.documents(render(overrides))
        deployment = next(doc for key, doc in docs.items()
                          if key.startswith("Deployment/"))
        return deployment["spec"]["template"]["metadata"]["annotations"]["checksum/config"]

    assert checksum(MINIMAL) != checksum({**MINIMAL,
                                          "settings": {"allowPrivateHosts": True}})


# --------------------------------------------------------------------------- settings

def test_secret_environment_is_by_reference_and_optional():
    docs = helmlite.documents(render(MINIMAL))
    _, api = container(docs)
    env = {entry["name"]: entry for entry in api["env"]}
    assert "T2S_SECRET_KEY" in env
    for name, entry in env.items():
        assert "value" not in entry, f"{name} carries a literal value"
        ref = entry["valueFrom"]["secretKeyRef"]
        assert ref["name"] == SECRET_NAME
        assert ref["optional"] is True


def test_empty_key_names_are_not_emitted():
    docs = helmlite.documents(render({"secrets": {"existingSecret": SECRET_NAME,
                                                  "keys": {"openaiApiKey": ""}}}))
    _, api = container(docs)
    assert "OPENAI_API_KEY" not in {entry["name"] for entry in api["env"]}


def test_allow_private_hosts_reaches_the_configmap():
    docs = helmlite.documents(render({"settings": {"allowPrivateHosts": True}}))
    config = next(doc for key, doc in docs.items() if key.startswith("ConfigMap/"))
    assert config["data"]["T2S_ALLOW_PRIVATE_HOSTS"] == "true"
    # Every value in a ConfigMap must be a string, or the API server rejects it.
    for key, value in config["data"].items():
        assert isinstance(value, str), key


def test_sso_settings_are_all_or_nothing():
    with pytest.raises(helmlite.TemplateFail) as error:
        render({"sso": {"issuer": "https://login.example.com"}})
    assert "clientId" in str(error.value)
    docs = helmlite.documents(render(
        {"sso": {"issuer": "https://login.example.com", "clientId": "abc",
                 "redirectUri": "https://t2s.example.com/v1/sso/callback"}}))
    config = next(doc for key, doc in docs.items() if key.startswith("ConfigMap/"))
    assert config["data"]["T2S_SSO_ISSUER"] == "https://login.example.com"
    assert "T2S_SSO_CLIENT_SECRET" not in config["data"]


def test_image_digest_wins_over_tag():
    digest = "sha256:" + "a" * 64
    docs = helmlite.documents(render({"image": {"digest": digest}}))
    _, api = container(docs)
    assert api["image"].endswith("@" + digest)
    assert ":2.0.0" not in api["image"]


def test_network_policy_is_default_deny_with_explicit_holes(default_docs):
    policy = next(doc for key, doc in default_docs.items()
                  if key.startswith("NetworkPolicy/"))
    assert set(policy["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    ports = [port["port"] for rule in policy["spec"]["egress"]
             for port in rule.get("ports", [])]
    assert 53 in ports, "the API resolves provider and database hostnames"
    assert 443 in ports, "the API calls the LLM provider"


def test_production_values_are_coherent(prod_docs, production_values):
    deployment, api = container(prod_docs)
    assert api["resources"]["limits"]["memory"]
    assert deployment["spec"]["template"]["spec"]["imagePullSecrets"]
    pdb = next(doc for key, doc in prod_docs.items()
               if key.startswith("PodDisruptionBudget/"))
    assert pdb["spec"]["minAvailable"] <= production_values["autoscaling"]["minReplicas"]
    ingress = next(doc for key, doc in prod_docs.items() if key.startswith("Ingress/"))
    assert ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"] \
           == deployment["metadata"]["name"]


def test_notes_tell_the_operator_what_to_do():
    notes = render()["text2sql/templates/NOTES.txt"]
    assert "ACTION REQUIRED" in notes, "no Secret referenced: the operator must be told"
    assert "/readyz" in notes
    assert "allowPrivateHosts" in notes
    with_secret = render(MINIMAL)["text2sql/templates/NOTES.txt"]
    assert "ACTION REQUIRED" not in with_secret
    assert SECRET_NAME in with_secret


def test_chart_metadata_is_complete():
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text())
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "text2sql"
    assert chart["version"] and chart["appVersion"]
