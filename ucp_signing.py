#!/usr/bin/env python3
"""RFC 9421 request signatures for the UCP agent, the way ucp-php-sdk verifies them.

Part of the optional agentic-commerce support: `ucp.py` is the only importer, and
dropping the plugin means deleting both files.

Why the suite signs at all: on SDK v1 an order is served only to the platform that
placed it, and the credential is a verified request signature from that platform
(agentic-commerce `ShopwareOrderProvider::isSignedBy`). "That platform" is the
profile URI: the order remembers `sha256(profile URI)` at completion, and a read
must be signed with a key published in the profile at that same URI. Unsigned, the
read answers `not_found` whoever asks.

What the verifier (`Rfc9421RequestVerifier`; read in SDK 1.0.0-beta10/11, the lane
pins 1.0.0-beta12) requires, read from its source rather than guessed:

  * covered components, in this order: `@method`, `@authority`, `@path`, `@query`
    when the URL has one, `ucp-agent` and `idempotency-key` when those headers are
    sent, and `content-digest` plus `content-type` whenever there is a body. It
    rejects a signature missing any of them (`coverage_insufficient`).
  * `@authority` is the lower-cased host, with the port only when it is not the
    scheme's default. `@query` keeps its leading `?`.
  * `keyid` names a key in the profile's `keys` (2026-08-25), matched against its
    `kid` or its RFC 7638 thumbprint. Here the two are the same string.
  * `created` is optional, and checked against a 60 s clock skew and the 300 s
    maximum lifetime when present. `alg` is optional; no `tag` (`web-bot-auth`
    would make `expires` mandatory too).
  * Content-Digest: `sha-256=:<base64>:` of the exact body bytes.

MCP and REST verify the same way: the plugin hands the kernel the HTTP request a
`tools/call` arrived in (`UcpMcpToolContext`), headers and body included, so the
JSON-RPC body is what Content-Digest covers. The MCP idempotency key travels in
`meta`, not as a header, so `idempotency-key` is not covered here.

Ed25519 rather than the ES256 the plugin's acceptance tests use: the SDK verifies
both (`SignatureAlgorithm::Ed25519`, sodium), the profile schema recommends OKP
keys, and an Ed25519 signature is deterministic, so a fixed key and a fixed
`created` give one known signature a unit test can pin.
"""

import base64
import hashlib
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eval.result_schema import JsonObject

# Where the private key lives. Never committed (.gitignore); `python -m ucp`
# creates it when it publishes the profile, and every runner reads it from here.
KEY_FILE_ENV = "UCP_SIGNING_KEY_FILE"
DEFAULT_KEY_FILE = Path(__file__).resolve().parent / ".ucp-agent-key.pem"

LABEL = "sig1"
# The verifier's own maximum lifetime is 300 s; nothing here waits that long
# between signing and sending, so `created` alone is enough.
_DEFAULT_PORTS = {"http": 80, "https": 443}


def key_file() -> Path:
    return Path(os.environ.get(KEY_FILE_ENV) or DEFAULT_KEY_FILE)


def load_key(path: Path | None = None) -> Ed25519PrivateKey | None:
    """The agent's private key, or None when there is none to sign with."""
    target = path or key_file()
    if not target.is_file():
        return None
    key = serialization.load_pem_private_key(target.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{target} is not an Ed25519 private key")
    return key


def ensure_key(path: Path | None = None) -> tuple[Ed25519PrivateKey, bool]:
    """The key at `path`, created if absent. Returns (key, created).

    An existing key is reused, never replaced: the profile URI carries the key's
    thumbprint (see `ucp.profile_uri_for`), so a new key would be a new platform,
    and orders placed under the old one would stop reading back.
    """
    target = path or key_file()
    existing = load_key(target)
    if existing is not None:
        return existing, False
    key = Ed25519PrivateKey.generate()
    target.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    target.write_bytes(pem)
    target.chmod(0o600)
    return key, True


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def thumbprint(key: Ed25519PrivateKey) -> str:
    """RFC 7638 JWK SHA-256 thumbprint: the required members, sorted, no spaces."""
    x = _b64url(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    canonical = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x}, separators=(",", ":"), sort_keys=True)
    return _b64url(hashlib.sha256(canonical.encode()).digest())


def public_jwk(key: Ed25519PrivateKey) -> JsonObject:
    """The public half as the profile's `keys` entry. `kid` is the thumbprint, which
    the verifier matches whether it looks the key up by kid or by thumbprint."""
    x = _b64url(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    return {"kid": thumbprint(key), "kty": "OKP", "crv": "Ed25519", "x": x, "alg": "EdDSA", "use": "sig"}


def content_digest(body: bytes) -> str:
    return f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"


def _authority(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.port is None or parts.port == _DEFAULT_PORTS.get(parts.scheme.lower()):
        return host
    return f"{host}:{parts.port}"


def _header(headers: Mapping[str, str], name: str) -> str | None:
    return next((value.strip() for key, value in headers.items() if key.lower() == name), None)


def covered_components(url: str, headers: Mapping[str, str], has_body: bool) -> list[str]:
    components = ["@method", "@authority", "@path"]
    if urlsplit(url).query:
        components.append("@query")
    components += [name for name in ("ucp-agent", "idempotency-key") if _header(headers, name) is not None]
    if has_body:
        components += ["content-digest", "content-type"]
    return components


def _value(component: str, method: str, url: str, headers: Mapping[str, str]) -> str:
    parts = urlsplit(url)
    if component == "@method":
        return method.upper()
    if component == "@authority":
        return _authority(url)
    if component == "@path":
        return parts.path or "/"
    if component == "@query":
        return f"?{parts.query}"
    value = _header(headers, component)
    if value is None:
        raise ValueError(f"the signature covers {component!r}, which the request does not carry")
    return value


def signature_base(method: str, url: str, headers: Mapping[str, str], components: list[str], params: str) -> str:
    """RFC 9421 section 2.5: one line per component, the parameters line last and unterminated."""
    lines = [f'"{c}": {_value(c, method, url, headers)}' for c in components]
    return "\n".join([*lines, f'"@signature-params": {params}'])


def sign(
    key: Ed25519PrivateKey,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    created: int | None = None,
) -> dict[str, str]:
    """`headers` plus Content-Digest (with a body), Signature-Input and Signature."""
    signed = dict(headers)
    if body is not None:
        signed["Content-Digest"] = content_digest(body)
        if _header(signed, "content-type") is None:
            signed["Content-Type"] = "application/json"
    components = covered_components(url, signed, body is not None)
    inner = " ".join(f'"{c}"' for c in components)
    params = f'({inner});created={int(time.time()) if created is None else created};keyid="{thumbprint(key)}"'
    signature = key.sign(signature_base(method, url, signed, components, params).encode())
    signed["Signature-Input"] = f"{LABEL}={params}"
    signed["Signature"] = f"{LABEL}=:{base64.b64encode(signature).decode()}:"
    return signed
