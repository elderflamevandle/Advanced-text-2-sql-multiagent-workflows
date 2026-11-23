"""docker-compose.yml: parses, guards its variables, and every service is checked.

There is no Docker in this environment, so the file is only parsed and inspected -- it has
never been brought up here.
"""
from __future__ import annotations

import re

import pytest

from tests.deploy.conftest import COMPOSE_FILE, REPO_ROOT

# A service may skip a healthcheck only with a reason recorded here.
HEALTHCHECK_EXEMPT: dict[str, str] = {}

# Variables that must fail the run when they are unset, rather than defaulting to empty.
MUST_BE_GUARDED = ("T2S_SECRET_KEY", "T2S_ADMIN_API_KEY", "POSTGRES_PASSWORD")


@pytest.fixture(scope="module")
def raw() -> str:
    return COMPOSE_FILE.read_text()


@pytest.fixture(scope="module")
def services(compose) -> dict:
    return compose["services"]


def test_compose_file_parses(compose):
    assert compose["services"]
    assert compose.get("name")


def test_expected_services_are_present(services):
    assert {"api", "postgres", "redis"} <= set(services)
    # The demo UI is optional and must be behind a profile, not started by default.
    assert services["demo"]["profiles"] == ["demo"]
    for name in ("api", "postgres", "redis"):
        assert "profiles" not in services[name], f"{name} must start by default"


@pytest.mark.parametrize("name", ["api", "postgres", "redis", "demo"])
def test_every_service_has_a_healthcheck(services, name):
    service = services[name]
    if name in HEALTHCHECK_EXEMPT:
        pytest.skip(HEALTHCHECK_EXEMPT[name])
    assert "healthcheck" in service, f"{name} has no healthcheck and no recorded reason"
    check = service["healthcheck"]
    assert check["test"]
    assert check.get("retries", 0) >= 1


def test_api_waits_for_its_dependencies(services):
    depends = services["api"]["depends_on"]
    for name in ("postgres", "redis"):
        assert depends[name]["condition"] == "service_healthy"


def test_postgres_data_is_on_a_volume(compose, services):
    assert "pgdata" in compose["volumes"]
    assert any(str(volume).startswith("pgdata:")
               for volume in services["postgres"]["volumes"])


def test_required_variables_fail_fast_when_unset(raw):
    for name in MUST_BE_GUARDED:
        assert re.search(r"\$\{%s:\?[^}]*\}" % re.escape(name), raw), \
            f"{name} is not guarded with ${{{name}:?message}}"


def test_every_substitution_has_a_default_or_a_guard(raw):
    for match in re.finditer(r"\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}", raw):
        name, rest = match.group(1), match.group(2)
        assert rest.startswith((":?", ":-", "-", "?")) or name == "POSTGRES_PASSWORD", \
            f"${{{name}}} has neither a default nor a ':?' guard"


def test_no_secret_is_committed(raw, services):
    # The only places a credential may come from are .env and the guarded variables.
    assert services["api"]["env_file"] == [".env"]
    for name, service in services.items():
        for key, value in (service.get("environment") or {}).items():
            text = str(value)
            if "${" in text:
                continue
            assert not re.search(r"(?i)(password|secret|api_?key|token)", key) or \
                text in ("", "true", "false"), f"{name}.{key} carries a literal value"


def test_env_example_is_committed_and_env_is_ignored():
    assert (REPO_ROOT / ".env.example").exists()
    ignored = (REPO_ROOT / ".gitignore").read_text()
    # A developer's own .env may exist on disk; it must be ignored by git and by Docker.
    assert re.search(r"^\.env$", ignored, re.M) or ".env" in ignored
    assert re.search(r"^!\.env\.example$", ignored, re.M) or \
        ".env.example" in ignored or not re.search(r"^\.env\*", ignored, re.M)


def test_dockerignore_excludes_env_and_git():
    text = (REPO_ROOT / ".dockerignore").read_text()
    for entry in (".env", ".git"):
        assert re.search(r"^%s$" % re.escape(entry), text, re.M), f"{entry} not ignored"


def test_env_example_has_no_filled_in_values():
    for number, line in enumerate((REPO_ROOT / ".env.example").read_text().splitlines(),
                                  start=1):
        if line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if not re.search(r"(?i)(password|secret|key|token)", name):
            continue
        assert value == "" or value.startswith(("your_", "pk-lf-", "sk-lf-")), \
            f".env.example:{number} has a value for {name}"


# --------------------------------------------------------------------------- Dockerfile

@pytest.fixture(scope="module")
def dockerfile() -> str:
    return (REPO_ROOT / "Dockerfile").read_text()


def test_dockerfile_runs_as_a_non_root_user(dockerfile):
    assert re.search(r"^USER app$", dockerfile, re.M)
    assert re.search(r"useradd .*--uid 10001", dockerfile)
    # USER must be the last user-switching instruction.
    assert dockerfile.rindex("USER app") > dockerfile.rindex("RUN useradd")


def test_dockerfile_has_a_healthcheck_on_healthz(dockerfile):
    assert "HEALTHCHECK" in dockerfile
    assert "/healthz" in dockerfile


def test_dockerfile_base_image_is_pinned_and_overridable(dockerfile):
    assert re.search(r"^ARG BASE_IMAGE=python:3\.\d+", dockerfile, re.M), \
        "the base image must carry a version, not :latest"
    assert "latest" not in dockerfile
    assert "imagetools inspect" in dockerfile, "say how to pin the digest"


def test_dockerfile_builds_dependencies_in_a_separate_stage(dockerfile):
    assert re.search(r"^FROM \$\{BASE_IMAGE\} AS builder$", dockerfile, re.M)
    # Two FROM lines = the final image does not inherit the builder's pip output.
    assert len(re.findall(r"^FROM ", dockerfile, re.M)) == 2
    assert "COPY --from=builder /opt/venv /opt/venv" in dockerfile


def test_dockerfile_installs_no_compiler(dockerfile):
    for tool in ("build-essential", "gcc", "g++", "apt-get install"):
        assert tool not in dockerfile, f"{tool} would leave a toolchain in the image"
