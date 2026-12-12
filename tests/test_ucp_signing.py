"""RFC 9421 request signing for the UCP agent.

Anchored on published vectors wherever one exists (RFC 9421 B.2.6 for an Ed25519
signature, RFC 8037 A.3 for a thumbprint, RFC 9530 for a Content-Digest), so the
signer is checked against the specifications rather than against itself. The
rest pins what ucp-php-sdk's `Rfc9421RequestVerifier` requires of a UCP request.
"""

import base64
from pathlib import Path
from typing import cast

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import mcp_client as C
import ucp
import ucp_signing as S
from eval.result_schema import JsonObject


def _key(d: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(d + "=" * (-len(d) % 4)))


# RFC 9421 Appendix B.1.4, test-key-ed25519, and the request of Appendix B.2.
RFC9421_KEY = _key("n4Ni-HpISpVObnQMW0wOhCKROaIKqKtW_2ZYb2p9KcU")
RFC9421_URL = "https://example.com/foo?param=Value&Pet=dog"
RFC9421_HEADERS = {
    "Date": "Tue, 20 Apr 2021 02:07:55 GMT",
    "Content-Type": "application/json",
    "Content-Digest": (
        "sha-512=:WZDPaVn/7XgHaAy8pmojAkGWoRx2UFChF41A2svX+TaPm+AbwAgBWnrIiYllu7BNNyealdVLvRwEmTHWXvJwew==:"
    ),
    "Content-Length": "18",
}
CREATED = 1618884473


def test_the_rfc_9421_ed25519_example_signs_to_the_rfcs_signature() -> None:
    """B.2.6. Ed25519 is deterministic, so the bytes are reproduced, not only verified."""
    components = ["date", "@method", "@path", "@authority", "content-type", "content-length"]
    params = (
        '("date" "@method" "@path" "@authority" "content-type" "content-length");'
        'created=1618884473;keyid="test-key-ed25519"'
    )

    base = S.signature_base("POST", RFC9421_URL, RFC9421_HEADERS, components, params)

    assert base64.b64encode(RFC9421_KEY.sign(base.encode())).decode() == (
        "wqcAqbmYJ2ji2glfAMaRy4gruYYnx2nEFN2HN6jrnDnQCK1u02Gb04v9EDgwUPiu4A0w6vuQv5lIp5WPpBKRCw=="
    )


def test_the_full_coverage_base_matches_the_rfc() -> None:
    """B.2.2's component values, @query with its `?` included."""
    components = ["date", "@method", "@path", "@query", "@authority", "content-type", "content-digest"]
    params = "(...)"

    base = S.signature_base("POST", RFC9421_URL, RFC9421_HEADERS, components, params)

    assert base.splitlines() == [
        '"date": Tue, 20 Apr 2021 02:07:55 GMT',
        '"@method": POST',
        '"@path": /foo',
        '"@query": ?param=Value&Pet=dog',
        '"@authority": example.com',
        '"content-type": application/json',
        f'"content-digest": {RFC9421_HEADERS["Content-Digest"]}',
        '"@signature-params": (...)',
    ]


def test_content_digest_is_rfc_9530s() -> None:
    assert S.content_digest(b'{"hello": "world"}') == "sha-256=:X48E9qOokqqrvdts8nOJRJN3OWDUoyWxBf7kbu9DBPE=:"


def test_the_kid_is_the_rfc_7638_thumbprint() -> None:
    """RFC 8037 A.3. The verifier matches a keyid against kid or thumbprint; making
    them one string means either lookup finds the key."""
    jwk = S.public_jwk(_key("nWGxne_9WmC6hEr0kuwsxERJxWl7MmkZcDusAxyuf2A"))

    assert jwk["x"] == "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"
    assert jwk["kid"] == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"
    assert (jwk["kty"], jwk["crv"], jwk["alg"], jwk["use"]) == ("OKP", "Ed25519", "EdDSA", "sig")
    assert "d" not in jwk, "the profile is public"


MCP_URL = "https://shop.example:8443/store-api/_mcp?toolsets=ucp"
MCP_HEADERS = {"Content-Type": "application/json", "UCP-Agent": 'profile="https://agent.example/p.json"'}
MCP_BODY = b'{"jsonrpc": "2.0"}'


def test_a_fixed_key_and_time_give_a_known_signature() -> None:
    signed = S.sign(RFC9421_KEY, "POST", MCP_URL, MCP_HEADERS, MCP_BODY, created=CREATED)

    assert signed["Content-Digest"] == "sha-256=:xDJYqTbxVStLG32ZYbA0MPNDEcaefGCjnmSl3Nf9SJg=:"
    assert signed["Signature-Input"] == (
        'sig1=("@method" "@authority" "@path" "@query" "ucp-agent" "content-digest" "content-type")'
        ';created=1618884473;keyid="poqkLGiymh_W0uP6PZFw-dvez3QJT5SolqXBCW38r0U"'
    )
    assert signed["Signature"] == (
        "sig1=:+iYwzWYMibA2YqEYKrn1CNQ9/s2KR5uA9chdHdTDBilouokoiP+7SPizfCE+j28AgCm8kyuArMaWP7FG9txvCA==:"
    )


def test_the_signature_verifies_over_the_base_the_verifier_rebuilds() -> None:
    """The base spelled out by hand, as Rfc9421RequestVerifier rebuilds it: the
    port is kept because it is not the scheme default, the query with its `?`."""
    signed = S.sign(RFC9421_KEY, "POST", MCP_URL, MCP_HEADERS, MCP_BODY, created=CREATED)
    params = signed["Signature-Input"].removeprefix("sig1=")
    base = "\n".join(
        [
            '"@method": POST',
            '"@authority": shop.example:8443',
            '"@path": /store-api/_mcp',
            '"@query": ?toolsets=ucp',
            '"ucp-agent": profile="https://agent.example/p.json"',
            f'"content-digest": {S.content_digest(MCP_BODY)}',
            '"content-type": application/json',
            f'"@signature-params": {params}',
        ]
    )
    signature = base64.b64decode(signed["Signature"].removeprefix("sig1=:").removesuffix(":"))

    RFC9421_KEY.public_key().verify(signature, base.encode())
    with pytest.raises(InvalidSignature):
        RFC9421_KEY.public_key().verify(signature, base.replace("POST", "GET").encode())


@pytest.mark.parametrize(
    ("url", "authority"),
    [("https://shop.example:443/x", "shop.example"), ("http://Shop.Example:80/x", "shop.example")],
)
def test_a_default_port_is_not_part_of_the_authority(url: str, authority: str) -> None:
    assert S.signature_base("GET", url, {}, ["@authority"], "()").splitlines()[0] == f'"@authority": {authority}'


def test_coverage_follows_what_the_request_carries() -> None:
    """What the verifier demands: @query only with a query, a header only when
    sent, content-digest and content-type only with a body."""
    assert S.covered_components("https://s/p", {}, has_body=False) == ["@method", "@authority", "@path"]
    assert S.covered_components("https://s/p?a=1", {"Idempotency-Key": "k", "UCP-Agent": "x"}, has_body=True) == [
        "@method",
        "@authority",
        "@path",
        "@query",
        "ucp-agent",
        "idempotency-key",
        "content-digest",
        "content-type",
    ]


def test_a_body_without_a_content_type_gets_one() -> None:
    signed = S.sign(RFC9421_KEY, "POST", "https://s/p", {}, b"{}", created=CREATED)

    assert signed["Content-Type"] == "application/json"


def test_a_bodyless_request_carries_no_digest() -> None:
    signed = S.sign(RFC9421_KEY, "DELETE", "https://s/p", MCP_HEADERS, None, created=CREATED)

    assert "Content-Digest" not in signed
    assert '"content-digest"' not in signed["Signature-Input"]


def test_a_covered_header_that_is_missing_is_refused() -> None:
    with pytest.raises(ValueError, match="does not carry"):
        _ = S.signature_base("GET", "https://s/p", {}, ["ucp-agent"], "()")


# ---------------------------------------------------------------------------
# The key file
# ---------------------------------------------------------------------------
def test_no_key_file_means_no_key() -> None:
    assert S.load_key() is None


def test_ensure_key_creates_once_and_reuses() -> None:
    first, created = S.ensure_key()
    again, created_again = S.ensure_key()

    assert created and not created_again
    assert S.thumbprint(first) == S.thumbprint(again)
    assert S.key_file().stat().st_mode & 0o077 == 0, "a private key is readable by its owner only"


def test_a_key_that_is_not_ed25519_is_refused(tmp_path: Path) -> None:
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    path = tmp_path / "ec.pem"
    _ = path.write_bytes(pem)

    with pytest.raises(ValueError, match="not an Ed25519"):
        _ = S.load_key(path)


# ---------------------------------------------------------------------------
# ucp: the profile URI names the key, and the hook signs UCP requests only
# ---------------------------------------------------------------------------
def test_the_profile_uri_names_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server caches a profile by URI for up to 600 s; a new key under the same
    URI would be checked against the cached old one."""
    monkeypatch.delenv("UCP_PROFILE_URI", raising=False)
    assert ucp.profile_uri_for("http://shop") == "http://shop/mcp-evals-ucp-agent.json"

    key, _ = S.ensure_key()

    assert ucp.profile_uri_for("http://shop") == f"http://shop/mcp-evals-ucp-agent.json?kid={S.thumbprint(key)}"
    assert ucp.profile_uri_for("http://shop", "http://a/p.json?v=1").endswith(f"?v=1&kid={S.thumbprint(key)}")


def test_the_hook_signs_only_requests_carrying_ucp_agent() -> None:
    assert ucp.signed_headers("POST", MCP_URL, MCP_HEADERS, MCP_BODY) is None, "no key, no signature"

    _ = S.ensure_key()

    assert ucp.signed_headers("POST", MCP_URL, {"Content-Type": "application/json"}, MCP_BODY) is None
    signed = ucp.signed_headers("POST", MCP_URL, MCP_HEADERS, MCP_BODY)
    assert signed is not None and signed["Signature"].startswith("sig1=:")


def test_the_published_profile_carries_the_key() -> None:
    key, _ = S.ensure_key()

    profile = ucp.platform_profile("2026-08-25", [S.public_jwk(key)])

    assert profile["keys"] == [S.public_jwk(key)]
    assert "keys" not in ucp.platform_profile("2026-08-25")


# ---------------------------------------------------------------------------
# mcp_client: a signed request goes out as the bytes it signed
# ---------------------------------------------------------------------------
class _Resp:
    status_code: int = 200
    headers: dict[str, str] = {"Content-Type": "application/json"}  # noqa: RUF012
    text: str = "{}"

    def json(self) -> object:
        return {"jsonrpc": "2.0", "id": 99, "result": {"content": []}}

    def raise_for_status(self) -> None:
        return None


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    sent: list[dict[str, object]] = []

    def post(_url: str, **kwargs: object) -> _Resp:
        sent.append(kwargs)
        return _Resp()

    monkeypatch.setattr(C.requests, "post", post)
    return sent


STORE = C.store_endpoint(access_key="k", context_token="t", base_url="https://shop.example:8443")


def test_a_signed_store_call_sends_the_signed_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = S.ensure_key()
    sent = _capture(monkeypatch)

    _ = C.mcp_call("s", "get_cart", {"id": "c"}, STORE)

    headers = cast(dict[str, str], sent[0]["headers"])
    data = cast(bytes, sent[0]["data"])
    assert "json" not in sent[0]
    assert headers["Content-Digest"] == S.content_digest(data), "the digest covers exactly what was sent"
    assert '"ucp-agent"' in headers["Signature-Input"]
    arguments = cast(JsonObject, cast(JsonObject, C.json.loads(data)["params"])["arguments"])
    assert arguments["id"] == "c"


def test_an_unsigned_endpoint_and_the_admin_endpoint_send_no_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = S.ensure_key()
    sent = _capture(monkeypatch)

    _ = C.mcp_call("s", "get_cart", {"id": "c"}, STORE.unsigned())
    _ = C.mcp_call("s", "shopware-entity-search", {"entity": "product"})

    for request in sent:
        assert "Signature" not in cast(dict[str, str], request["headers"])
        assert "json" in request


def test_the_clones_keep_the_choice() -> None:
    unsigned = STORE.unsigned()

    assert not unsigned.with_toolsets("ucp").signs
    assert not unsigned.with_protocol("2024-11-05").signs
    assert STORE.signs


def test_closing_a_store_session_is_signed_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = S.ensure_key()
    seen: list[dict[str, str]] = []

    def delete(_url: str, headers: dict[str, str], timeout: int) -> _Resp:
        assert timeout
        seen.append(headers)
        return _Resp()

    monkeypatch.setattr(C.requests, "delete", delete)

    _ = C.mcp_close("s", STORE)

    assert "Signature" in seen[0] and "Content-Digest" not in seen[0]
