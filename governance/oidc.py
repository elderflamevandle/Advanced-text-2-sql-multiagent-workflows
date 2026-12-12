"""OpenID Connect authorization-code login: configuration, PKCE and ID-token checks.

Configuration comes from the environment only (no YAML, no database):

===========================  ===========================================================
``T2S_SSO_ISSUER``           provider issuer URL, e.g. ``https://login.example.com``
``T2S_SSO_CLIENT_ID``        client id
``T2S_SSO_CLIENT_SECRET``    client secret (used only on the back-channel token request)
``T2S_SSO_REDIRECT_URI``     this service's callback URL
``T2S_SSO_GROUP_CLAIM``      claim holding group names (default ``groups``)
``T2S_SSO_ALLOWED_DOMAINS``  comma-separated email domains; empty means "any"
``T2S_SSO_SCOPES``           optional, default ``openid email profile``
===========================  ===========================================================

SSO is configured only when issuer, client id, client secret and redirect URI are all
present; otherwise the SSO routes answer 404, exactly as the admin routes do when
``T2S_ADMIN_API_KEY`` is unset.

The ID token is verified here, against the provider's JWKS, using ``cryptography``
(already a dependency); no JWT library is required. Checks performed, all of them
fail-closed:

* exactly three JWS segments, and a header whose ``alg`` is an asymmetric algorithm this
  module implements (RS256/384/512, PS256/384/512, ES256/384/512). ``none`` and every
  symmetric or unknown algorithm is rejected before any parsing of the payload, so an
  unsigned token can never be accepted;
* the signing key is taken from the provider's JWKS by ``kid``; an unknown ``kid``
  refreshes the JWKS once and is then rejected;
* the signature must verify over the exact ``header.payload`` bytes;
* ``iss`` equals the configured issuer exactly; ``aud`` contains the configured client id
  (and ``azp``, when present, equals it); ``exp`` is in the future and ``iat``/``nbf`` are
  not in the future, each with a small clock leeway; ``nonce`` equals the nonce this
  service generated for the login; ``sub`` is present and non-empty.

Deliberately not implemented here (left to a JWT/JOSE library if ever needed): encrypted
tokens (JWE), ``x5c`` certificate-chain validation, symmetric ``HS*`` client-secret
signatures, and ``at_hash``/``c_hash`` checks. Unsupported input is rejected, never
accepted unverified. No token, code, secret or verifier is ever logged.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

DEFAULT_SCOPES = "openid email profile"
DEFAULT_GROUP_CLAIM = "groups"
CLOCK_LEEWAY_SECONDS = 60
JWKS_CACHE_SECONDS = 300
HTTP_TIMEOUT_SECONDS = 5.0
MAX_TOKEN_CHARS = 8000

_RSA_ALGS = {"RS256": hashes.SHA256, "RS384": hashes.SHA384, "RS512": hashes.SHA512}
_PSS_ALGS = {"PS256": hashes.SHA256, "PS384": hashes.SHA384, "PS512": hashes.SHA512}
_EC_ALGS = {"ES256": (hashes.SHA256, ec.SECP256R1, 32),
            "ES384": (hashes.SHA384, ec.SECP384R1, 48),
            "ES512": (hashes.SHA512, ec.SECP521R1, 66)}
SUPPORTED_ALGS = frozenset({*_RSA_ALGS, *_PSS_ALGS, *_EC_ALGS})
_EC_CURVES = {"P-256": ec.SECP256R1, "P-384": ec.SECP384R1, "P-521": ec.SECP521R1}


class OidcError(Exception):
    """A login could not be completed. The message is safe to show a caller."""


@dataclass(frozen=True)
class SsoConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    group_claim: str = DEFAULT_GROUP_CLAIM
    allowed_domains: tuple[str, ...] = field(default=())
    scopes: str = DEFAULT_SCOPES
    session_ttl_seconds: int = 3600

    @property
    def discovery_url(self) -> str:
        return self.issuer.rstrip("/") + "/.well-known/openid-configuration"


def sso_config_from_env(env=None) -> SsoConfig | None:
    """Build the config from T2S_SSO_*; None when SSO is not fully configured."""
    env = os.environ if env is None else env

    def value(name: str) -> str:
        return str(env.get(name) or "").strip()

    issuer = value("T2S_SSO_ISSUER").rstrip("/")
    client_id = value("T2S_SSO_CLIENT_ID")
    client_secret = value("T2S_SSO_CLIENT_SECRET")
    redirect_uri = value("T2S_SSO_REDIRECT_URI")
    if not (issuer and client_id and client_secret and redirect_uri):
        return None
    domains = tuple(sorted({d.strip().lower().lstrip("@")
                            for d in value("T2S_SSO_ALLOWED_DOMAINS").split(",")
                            if d.strip()}))
    try:
        ttl = int(value("T2S_SSO_SESSION_TTL_SECONDS") or 3600)
    except ValueError:
        ttl = 3600
    return SsoConfig(
        issuer=issuer, client_id=client_id, client_secret=client_secret,
        redirect_uri=redirect_uri,
        group_claim=value("T2S_SSO_GROUP_CLAIM") or DEFAULT_GROUP_CLAIM,
        allowed_domains=domains,
        scopes=value("T2S_SSO_SCOPES") or DEFAULT_SCOPES,
        session_ttl_seconds=max(60, min(ttl, 86400)),
    )


# -- small helpers ------------------------------------------------------------

def b64url_decode(segment: str) -> bytes:
    text = str(segment)
    padding_needed = (-len(text)) % 4
    return base64.urlsafe_b64decode(text + "=" * padding_needed)


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge) for PKCE S256."""
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _int_from_b64(segment: str) -> int:
    return int.from_bytes(b64url_decode(segment), "big")


def public_key_from_jwk(jwk: dict):
    """Build a cryptography public key from a JWKS entry (RSA or EC only)."""
    kty = str(jwk.get("kty") or "").upper()
    if kty == "RSA":
        try:
            return rsa.RSAPublicNumbers(e=_int_from_b64(jwk["e"]),
                                        n=_int_from_b64(jwk["n"])).public_key()
        except (KeyError, ValueError, TypeError) as exc:
            raise OidcError("The provider's signing key could not be read.") from exc
    if kty == "EC":
        curve = _EC_CURVES.get(str(jwk.get("crv") or ""))
        if curve is None:
            raise OidcError("Unsupported signing key curve.")
        try:
            return ec.EllipticCurvePublicNumbers(x=_int_from_b64(jwk["x"]),
                                                 y=_int_from_b64(jwk["y"]),
                                                 curve=curve()).public_key()
        except (KeyError, ValueError, TypeError) as exc:
            raise OidcError("The provider's signing key could not be read.") from exc
    raise OidcError("Unsupported signing key type.")


def _verify_signature(alg: str, jwk: dict, signing_input: bytes, signature: bytes) -> None:
    key = public_key_from_jwk(jwk)
    try:
        if alg in _RSA_ALGS:
            if not isinstance(key, rsa.RSAPublicKey):
                raise OidcError("Signing key does not match the token algorithm.")
            key.verify(signature, signing_input, padding.PKCS1v15(), _RSA_ALGS[alg]())
        elif alg in _PSS_ALGS:
            if not isinstance(key, rsa.RSAPublicKey):
                raise OidcError("Signing key does not match the token algorithm.")
            hash_alg = _PSS_ALGS[alg]()
            key.verify(signature, signing_input,
                       padding.PSS(mgf=padding.MGF1(hash_alg),
                                   salt_length=hash_alg.digest_size), hash_alg)
        else:
            hash_cls, curve_cls, size = _EC_ALGS[alg]
            if not isinstance(key, ec.EllipticCurvePublicKey) \
                    or not isinstance(key.curve, curve_cls):
                raise OidcError("Signing key does not match the token algorithm.")
            if len(signature) != 2 * size:
                raise OidcError("The ID token signature is malformed.")
            der = encode_dss_signature(int.from_bytes(signature[:size], "big"),
                                       int.from_bytes(signature[size:], "big"))
            key.verify(der, signing_input, ec.ECDSA(hash_cls()))
    except InvalidSignature as exc:
        raise OidcError("The ID token signature is not valid.") from exc


def _claim_list(claims: dict, name: str) -> list[str]:
    value = claims.get(name)
    if value is None:
        return []
    if isinstance(value, str):
        return [p for p in value.replace(",", " ").split() if p]
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)]


def verify_claims(claims: dict, config: SsoConfig, *, nonce: str | None,
                  now: float | None = None) -> dict:
    """Check the registered claims. Raises OidcError on the first failure."""
    now = time.time() if now is None else now
    leeway = CLOCK_LEEWAY_SECONDS
    if str(claims.get("iss") or "").rstrip("/") != config.issuer:
        raise OidcError("The ID token was issued by a different issuer.")
    audience = claims.get("aud")
    audiences = [audience] if isinstance(audience, str) else list(audience or [])
    if config.client_id not in [str(a) for a in audiences]:
        raise OidcError("The ID token was issued for a different audience.")
    azp = claims.get("azp")
    if azp and str(azp) != config.client_id:
        raise OidcError("The ID token was issued for a different audience.")
    try:
        expires = float(claims["exp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise OidcError("The ID token has no usable expiry.") from exc
    if expires + leeway < now:
        raise OidcError("The ID token has expired.")
    for name in ("iat", "nbf"):
        if claims.get(name) is not None:
            try:
                moment = float(claims[name])
            except (TypeError, ValueError) as exc:
                raise OidcError(f"The ID token has an invalid {name} claim.") from exc
            if moment - leeway > now:
                raise OidcError(f"The ID token is not valid yet ({name}).")
    if nonce is not None:
        presented = str(claims.get("nonce") or "")
        if not presented or not secrets.compare_digest(presented, nonce):
            raise OidcError("The ID token nonce does not match this login.")
    if not str(claims.get("sub") or "").strip():
        raise OidcError("The ID token has no subject.")
    return claims


class OidcClient:
    """Discovery, token exchange and ID-token verification for one configuration."""

    def __init__(self, config: SsoConfig, client_factory=None):
        self.config = config
        self._client_factory = client_factory or _default_client_factory
        self._discovery: dict | None = None
        self._jwks: dict | None = None
        self._jwks_fetched_at = 0.0

    # -- HTTP ------------------------------------------------------------------

    async def _get_json(self, url: str) -> dict:
        client = self._client_factory()
        try:
            response = await client.get(url)
            if response.status_code >= 400:
                raise OidcError("The identity provider could not be reached.")
            return response.json()
        except OidcError:
            raise
        except Exception as exc:  # noqa: BLE001 - network/JSON failures look the same
            raise OidcError("The identity provider could not be reached.") from exc
        finally:
            await _maybe_close(client, self._client_factory)

    async def discover(self) -> dict:
        if self._discovery is None:
            document = await self._get_json(self.config.discovery_url)
            issuer = str(document.get("issuer") or "").rstrip("/")
            if issuer and issuer != self.config.issuer:
                raise OidcError("The provider's metadata names a different issuer.")
            self._discovery = document
        return self._discovery

    async def jwks(self, *, force: bool = False) -> list[dict]:
        now = time.time()
        fresh = self._jwks is not None and now - self._jwks_fetched_at < JWKS_CACHE_SECONDS
        if force or not fresh:
            document = await self.discover()
            uri = document.get("jwks_uri")
            if not uri:
                raise OidcError("The provider's metadata has no jwks_uri.")
            self._jwks = await self._get_json(uri)
            self._jwks_fetched_at = now
        return [k for k in (self._jwks or {}).get("keys", []) if isinstance(k, dict)]

    async def authorization_url(self, *, state: str, nonce: str,
                                code_challenge: str) -> str:
        from urllib.parse import urlencode

        document = await self.discover()
        endpoint = document.get("authorization_endpoint")
        if not endpoint:
            raise OidcError("The provider's metadata has no authorization_endpoint.")
        query = urlencode({
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": self.config.scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        })
        joiner = "&" if "?" in endpoint else "?"
        return f"{endpoint}{joiner}{query}"

    async def exchange_code(self, code: str, code_verifier: str) -> dict:
        document = await self.discover()
        endpoint = document.get("token_endpoint")
        if not endpoint:
            raise OidcError("The provider's metadata has no token_endpoint.")
        client = self._client_factory()
        try:
            response = await client.post(endpoint, data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.config.redirect_uri,
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                "code_verifier": code_verifier,
            })
            if response.status_code >= 400:
                raise OidcError("The authorization code could not be exchanged.")
            payload = response.json()
        except OidcError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise OidcError("The authorization code could not be exchanged.") from exc
        finally:
            await _maybe_close(client, self._client_factory)
        if not isinstance(payload, dict) or not payload.get("id_token"):
            raise OidcError("The provider returned no ID token.")
        return payload

    async def verify_id_token(self, token: str, *, nonce: str | None,
                              now: float | None = None) -> dict:
        """Verify signature and claims. Returns the claims; raises OidcError otherwise."""
        if not isinstance(token, str) or not token.strip():
            raise OidcError("No ID token was presented.")
        if len(token) > MAX_TOKEN_CHARS:
            raise OidcError("The ID token is too large.")
        parts = token.split(".")
        if len(parts) != 3 or not parts[2]:
            # Two segments means an unsecured JWS ("alg": "none"): never acceptable.
            raise OidcError("The ID token is not a signed JWT.")
        try:
            header = json.loads(b64url_decode(parts[0]))
            payload = json.loads(b64url_decode(parts[1]))
            signature = b64url_decode(parts[2])
        except Exception as exc:  # noqa: BLE001
            raise OidcError("The ID token could not be decoded.") from exc
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise OidcError("The ID token could not be decoded.")
        alg = str(header.get("alg") or "")
        if alg not in SUPPORTED_ALGS:
            raise OidcError(f"ID token algorithm {alg or 'missing'!r} is not accepted.")
        kid = header.get("kid")
        keys = await self.jwks()
        jwk = _select_key(keys, kid, alg)
        if jwk is None:
            keys = await self.jwks(force=True)
            jwk = _select_key(keys, kid, alg)
        if jwk is None:
            raise OidcError("The ID token was signed by an unknown key.")
        signing_input = (parts[0] + "." + parts[1]).encode("ascii")
        _verify_signature(alg, jwk, signing_input, signature)
        return verify_claims(payload, self.config, nonce=nonce, now=now)

    # -- identity mapping ------------------------------------------------------

    def identity(self, claims: dict) -> dict:
        """Subject, email and groups from verified claims, plus the domain check."""
        subject = str(claims.get("sub") or "").strip()
        email = str(claims.get("email") or "").strip().lower()
        groups = _claim_list(claims, self.config.group_claim)
        if self.config.allowed_domains:
            domain = email.rsplit("@", 1)[-1] if "@" in email else \
                str(claims.get("hd") or "").strip().lower()
            if domain not in self.config.allowed_domains:
                raise OidcError("This account's domain is not allowed to sign in.")
        return {"subject": subject, "email": email, "groups": groups}


def _select_key(keys, kid, alg: str) -> dict | None:
    usable = [k for k in keys
              if str(k.get("use") or "sig") == "sig"
              and str(k.get("alg") or alg) == alg]
    if kid:
        for key in usable:
            if str(key.get("kid")) == str(kid):
                return key
        return None
    return usable[0] if len(usable) == 1 else None


_client_factory = None


def set_http_client_factory(factory) -> None:
    """Install the HTTP client factory (tests inject a transport to a fake provider)."""
    global _client_factory
    _client_factory = factory


def _default_client_factory():
    import httpx

    return httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False)


def http_client_factory():
    return _client_factory or _default_client_factory


async def _maybe_close(client, factory) -> None:
    """Close clients this module created; leave an injected long-lived client open."""
    if factory is _default_client_factory:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 - closing must never fail a login
            pass


__all__ = ["CLOCK_LEEWAY_SECONDS", "DEFAULT_GROUP_CLAIM", "OidcClient", "OidcError",
           "SUPPORTED_ALGS", "SsoConfig", "b64url_encode", "http_client_factory",
           "pkce_pair", "public_key_from_jwk", "random_token",
           "set_http_client_factory", "sso_config_from_env", "verify_claims"]
