"""Switching the Store API MCP endpoint on for scripts/trunk-lane.sh.

Offline: the Admin API is a fake that records what was asked of it. Every
outcome is a line to print, never an exception, because the script runs the
store preflight next and that names the real cause.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from eval.result_schema import JsonObject, as_list, as_object
from functional import store_api_switch as S
from functional.principals import ProvisioningFailed

SC_ID = "0190c0ffee0000000000000000000001"
SC_KEY = "SWSCabc"


class FakeApi:
    """The Admin API calls the switch makes, with a sales channel table and a failing path."""

    def __init__(self, channels: dict[str, str] | None = None, fail_on: str = "") -> None:
        self.channels: dict[str, str] = {SC_KEY: SC_ID} if channels is None else channels
        self.fail_on: str = fail_on
        self.calls: list[tuple[str, str, JsonObject | None]] = []

    def call(self, method: str, path: str, body: JsonObject | None = None) -> JsonObject:
        self.calls.append((method, path, body))
        if self.fail_on and path.startswith(self.fail_on):
            raise ProvisioningFailed(f"{method} {path} answered HTTP 403: forbidden")
        if path == "/api/search/sales-channel":
            key = str(as_object(as_list(as_object(body).get("filter"))[0]).get("value", ""))
            channel = self.channels.get(key)
            return {"data": [{"id": channel}] if channel else []}
        return {}


def connect_to(api: FakeApi) -> Callable[[str, str, str], S.AdminCalls]:
    def connect(_base: str, _key: str, _secret: str) -> S.AdminCalls:
        return api

    return connect


def test_the_switch_is_written_for_the_sales_channel_of_the_access_key() -> None:
    api = FakeApi()

    line = S.enable("http://shop.example", "SWIAkey", "secret", SC_KEY, connect=connect_to(api))

    assert line == f"=== Store API MCP endpoint switched on for sales channel {SC_ID}"
    assert api.calls[-1] == (
        "POST",
        f"/api/_action/system-config?salesChannelId={SC_ID}&silent=false",
        {S.CONFIG_KEY: True},
    )


@pytest.mark.parametrize(
    ("access_key", "secret", "sc_key"), [("", "secret", SC_KEY), ("SWIAkey", "", SC_KEY), ("SWIAkey", "secret", "")]
)
def test_missing_credentials_only_say_so(access_key: str, secret: str, sc_key: str) -> None:
    def never(_base: str, _key: str, _secret: str) -> S.AdminCalls:
        raise AssertionError("no Admin API call without credentials")

    line = S.enable("http://shop.example", access_key, secret, sc_key, connect=never)

    assert line.startswith("NOTE:") and "was not written" in line


def test_no_admin_token_is_a_warning() -> None:
    def refused(_base: str, _key: str, _secret: str) -> S.AdminCalls:
        raise ProvisioningFailed("no Admin API token for the suite's credential (HTTP 401)")

    line = S.enable("http://shop.example", "SWIAkey", "secret", SC_KEY, connect=refused)

    assert line.startswith("WARNING: could not get an admin token") and "HTTP 401" in line


def test_an_access_key_no_sales_channel_owns_writes_nothing() -> None:
    api = FakeApi(channels={})

    line = S.enable("http://shop.example", "SWIAkey", "secret", SC_KEY, connect=connect_to(api))

    assert line.startswith("WARNING: no sales channel has the access key")
    assert [path for _, path, _ in api.calls] == ["/api/search/sales-channel"]


def test_a_refused_write_is_a_warning_naming_the_consequence() -> None:
    api = FakeApi(fail_on="/api/_action/system-config")

    line = S.enable("http://shop.example", "SWIAkey", "secret", SC_KEY, connect=connect_to(api))

    assert line.startswith("WARNING: writing core.mcp.storeApiEnabled failed") and "HTTP 403" in line
    assert "MCP__STORE_API_DISABLED" in line


def test_main_always_exits_zero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(S, "SW_ACCESS_KEY", "")

    assert S.main() == 0
    assert "was not written" in capsys.readouterr().out
