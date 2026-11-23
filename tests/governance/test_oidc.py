"""Unit tests for the OIDC primitives: configuration, PKCE and claim checks."""
from __future__ import annotations

import base64
import hashlib
import time

import pytest

from governance.oidc import (SUPPORTED_ALGS, OidcError, SsoConfig, pkce_pair,
                             public_key_from_jwk, sso_config_from_env, verify_claims)

CONFIG = SsoConfig(issuer="https://idp.test", client_id="client-1",
                   client_secret="shh", redirect_uri="https://svc.test/cb",
                   allowed_domains=("example.com",))


def claims(**overrides) -> dict:
    now = int(time.time())
    base = {"iss": "https://idp.test", "aud": "client-1", "sub": "user-1",
            "exp": now + 300, "iat": now, "nonce": "nonce-1"}
    base.update(overrides)
    return base


def test_config_from_env_requires_all_four_secrets(monkeypatch):
    env = {"T2S_SSO_ISSUER": "https://idp.test/", "T2S_SSO_CLIENT_ID": "c",
           "T2S_SSO_CLIENT_SECRET": "s", "T2S_SSO_REDIRECT_URI": "https://x/cb",
           "T2S_SSO_ALLOWED_DOMAINS": " Example.com , other.test ",
           "T2S_SSO_GROUP_CLAIM": "roles"}
    config = sso_config_from_env(env)
    assert config.issuer == "https://idp.test"          # trailing slash removed
    assert config.allowed_domains == ("example.com", "other.test")
    assert config.group_claim == "roles"
    assert config.discovery_url.endswith("/.well-known/openid-configuration")
    for missing in ("T2S_SSO_ISSUER", "T2S_SSO_CLIENT_ID", "T2S_SSO_CLIENT_SECRET",
                    "T2S_SSO_REDIRECT_URI"):
        partial = dict(env)
        partial[missing] = ""
        assert sso_config_from_env(partial) is None


def test_session_ttl_is_bounded(monkeypatch):
    env = {"T2S_SSO_ISSUER": "https://idp.test", "T2S_SSO_CLIENT_ID": "c",
           "T2S_SSO_CLIENT_SECRET": "s", "T2S_SSO_REDIRECT_URI": "https://x/cb"}
    assert sso_config_from_env(env).session_ttl_seconds == 3600
    assert sso_config_from_env({**env, "T2S_SSO_SESSION_TTL_SECONDS": "1"}
                               ).session_ttl_seconds == 60
    assert sso_config_from_env({**env, "T2S_SSO_SESSION_TTL_SECONDS": "999999"}
                               ).session_ttl_seconds == 86400
    assert sso_config_from_env({**env, "T2S_SSO_SESSION_TTL_SECONDS": "nonsense"}
                               ).session_ttl_seconds == 3600


def test_pkce_challenge_is_the_s256_of_the_verifier():
    verifier, challenge = pkce_pair()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == expected
    assert pkce_pair()[0] != verifier


def test_no_symmetric_or_none_algorithm_is_supported():
    assert "none" not in SUPPORTED_ALGS
    assert not [a for a in SUPPORTED_ALGS if a.startswith("HS")]
    assert "RS256" in SUPPORTED_ALGS


def test_good_claims_pass():
    assert verify_claims(claims(), CONFIG, nonce="nonce-1")


@pytest.mark.parametrize("overrides,nonce", [
    ({"iss": "https://evil.test"}, "nonce-1"),
    ({"aud": "someone-else"}, "nonce-1"),
    ({"aud": ["a", "b"]}, "nonce-1"),
    ({"azp": "someone-else"}, "nonce-1"),
    ({"exp": time.time() - 3600}, "nonce-1"),
    ({"iat": time.time() + 3600}, "nonce-1"),
    ({"nbf": time.time() + 3600}, "nonce-1"),
    ({"nonce": "other"}, "nonce-1"),
    ({}, "other-nonce"),
    ({"nonce": None}, "nonce-1"),
    ({"sub": ""}, "nonce-1"),
])
def test_bad_claims_are_rejected(overrides, nonce):
    with pytest.raises(OidcError):
        verify_claims(claims(**overrides), CONFIG, nonce=nonce)


def test_missing_exp_is_rejected():
    payload = claims()
    payload.pop("exp")
    with pytest.raises(OidcError):
        verify_claims(payload, CONFIG, nonce="nonce-1")


def test_audience_list_containing_the_client_id_is_accepted():
    assert verify_claims(claims(aud=["client-1", "other"]), CONFIG, nonce="nonce-1")


def test_small_clock_skew_is_tolerated():
    assert verify_claims(claims(exp=time.time() - 10), CONFIG, nonce="nonce-1")


def test_trailing_slash_in_the_issuer_claim_is_tolerated():
    assert verify_claims(claims(iss="https://idp.test/"), CONFIG, nonce="nonce-1")


@pytest.mark.parametrize("jwk", [
    {"kty": "oct", "k": "c2VjcmV0"},
    {"kty": "RSA"},
    {"kty": "EC", "crv": "P-192", "x": "AA", "y": "AA"},
    {},
])
def test_unsupported_or_broken_keys_are_refused(jwk):
    with pytest.raises(OidcError):
        public_key_from_jwk(jwk)
