"""The eval agent's UCP platform profile: its shape, and publishing it.

The schema validation itself is the SDK's (OpisSchemaValidator against
`profile.json#/$defs/platform_schema`) and needs a lane. These pin the members
that validation is known to require, so a refactor cannot drop one unnoticed.
"""

import json
from pathlib import Path
from typing import cast

import pytest

import env_file
import ucp
import ucp_signing
from eval.result_schema import as_list, as_object
from tests.stubs import const


def _entries(profile: object, section: str) -> dict[str, list[object]]:
    return {
        name: as_list(entries)
        for name, entries in as_object(as_object(as_object(profile).get("ucp")).get(section)).items()
    }


def test_the_profile_negotiates_every_capability_the_store_suite_uses() -> None:
    capabilities = _entries(ucp.platform_profile("2026-08-25"), "capabilities")

    assert set(capabilities) == {
        "dev.ucp.shopping.catalog.search",
        "dev.ucp.shopping.catalog.lookup",
        "dev.ucp.shopping.cart",
        "dev.ucp.shopping.checkout",
        "dev.ucp.shopping.discount",
        "dev.ucp.shopping.fulfillment",
        "dev.ucp.shopping.order",
    }
    discount = as_object(capabilities["dev.ucp.shopping.discount"][0])
    assert discount["extends"] == ["dev.ucp.shopping.cart", "dev.ucp.shopping.checkout"]
    assert as_object(capabilities["dev.ucp.shopping.fulfillment"][0])["extends"] == ["dev.ucp.shopping.checkout"]


def test_every_entry_carries_what_the_platform_schema_requires() -> None:
    """`spec` and `schema` on every handler are the two the business schema
    leaves optional, and their absence is the 422 this profile exists to fix."""
    profile = ucp.platform_profile("2026-08-25")

    assert ucp.platform_profile_gaps(profile) == []
    handlers = _entries(profile, "payment_handlers")
    assert set(handlers) == set(ucp.OFFLINE_PAYMENT_HANDLERS)
    for name, entries in handlers.items():
        entry = as_object(entries[0])
        assert entry["id"] == name
        assert str(entry["schema"]).startswith("https://") and str(entry["spec"]).startswith("https://")


def test_the_version_is_the_one_asked_for_everywhere() -> None:
    profile = ucp.platform_profile("2026-04-08")
    ucp_block = as_object(profile["ucp"])

    assert ucp_block["version"] == "2026-04-08"
    for section in ("capabilities", "payment_handlers"):
        for entries in _entries(profile, section).values():
            assert as_object(entries[0])["version"] == "2026-04-08"


def test_gaps_name_each_missing_member_by_path() -> None:
    business = {"ucp": {"payment_handlers": {"com.shopware.invoice": [{"id": "x", "version": "v", "spec": "s"}]}}}

    assert ucp.platform_profile_gaps(business) == ["$.ucp.payment_handlers.com.shopware.invoice.0 lacks schema"]
    assert ucp.platform_profile_gaps({"no": "ucp"}) == ["$.ucp is missing"]


class _Resp:
    def __init__(self, payload: object, status: int = 200) -> None:
        self._payload: object = payload
        self.status_code: int = status

    def json(self) -> object:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")


def test_the_shops_version_is_read_from_its_own_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    seen: list[str] = []

    def get(url: str, timeout: float) -> _Resp:
        assert timeout > 0
        seen.append(url)
        return _Resp({"ucp": {"version": "2026-08-25"}})

    monkeypatch.setattr(requests, "get", get)

    assert ucp.shop_protocol_version("http://shop/") == "2026-08-25"
    assert seen == ["http://shop/.well-known/ucp"]


def test_a_shop_profile_without_a_version_is_refused_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    monkeypatch.setattr(requests, "get", const(_Resp({"ucp": {}})))

    with pytest.raises(ValueError, match="names no ucp.version"):
        _ = ucp.shop_protocol_version("http://shop")


def test_the_cli_writes_the_profile_where_the_shop_serves_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ucp.main(["--public-dir", str(tmp_path), "--version", "2026-08-25"]) == 0

    written = cast(object, json.loads((tmp_path / ucp.AGENT_PROFILE_FILE).read_text()))
    key = ucp_signing.load_key()
    assert key is not None, "publishing creates the signing key where the runners read it"
    assert written == ucp.platform_profile("2026-08-25", [ucp_signing.public_jwk(key)])
    out = capsys.readouterr().out
    assert "version 2026-08-25" in out and "Created the signing key" in out


def test_a_second_publish_reuses_the_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A new key is a new platform URI (?kid=), and orders placed under the old
    one would stop reading back, so publishing never replaces a key."""
    assert ucp.main(["--public-dir", str(tmp_path), "--version", "2026-08-25"]) == 0
    first = ucp_signing.load_key()
    assert ucp.main(["--public-dir", str(tmp_path), "--version", "2026-08-25"]) == 0
    second = ucp_signing.load_key()

    assert first is not None and second is not None
    assert ucp_signing.thumbprint(first) == ucp_signing.thumbprint(second)
    assert "Reused the signing key" in capsys.readouterr().out


def test_unsigned_publishes_no_keys_and_creates_none(tmp_path: Path) -> None:
    assert ucp.main(["--public-dir", str(tmp_path), "--version", "2026-08-25", "--unsigned"]) == 0

    assert "keys" not in json.loads((tmp_path / ucp.AGENT_PROFILE_FILE).read_text())
    assert ucp_signing.load_key() is None


def test_the_cli_reads_the_version_from_sw_base_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SW_BASE_URL", "http://shop")

    def version_of(url: str) -> str:
        return f"from {url}"

    monkeypatch.setattr(ucp, "shop_protocol_version", version_of)

    assert ucp.main(["--public-dir", str(tmp_path)]) == 0
    assert json.loads((tmp_path / ucp.AGENT_PROFILE_FILE).read_text())["ucp"]["version"] == "from http://shop"


def test_the_cli_reads_sw_base_url_from_the_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented setup keeps SW_BASE_URL in `.env`, which the runners load on
    import of mcp_client and this entry point never imported."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _ = (repo / ".env").write_text("SW_BASE_URL=http://from-env-file\n")
    monkeypatch.setattr(env_file, "BASE", repo)
    monkeypatch.delenv("SW_BASE_URL", raising=False)

    def version_of(url: str) -> str:
        return f"from {url}"

    monkeypatch.setattr(ucp, "shop_protocol_version", version_of)

    assert ucp.main(["--public-dir", str(tmp_path), "--unsigned"]) == 0
    assert json.loads((tmp_path / ucp.AGENT_PROFILE_FILE).read_text())["ucp"]["version"] == "from http://from-env-file"


def test_the_cli_needs_somewhere_to_read_the_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env_file, "BASE", tmp_path)  # no .env there
    monkeypatch.delenv("SW_BASE_URL", raising=False)

    with pytest.raises(SystemExit):
        _ = ucp.main(["--public-dir", str(tmp_path)])
