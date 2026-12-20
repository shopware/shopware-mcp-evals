#!/usr/bin/env python3
"""Switch the Store API MCP endpoint on for the suite's sales channel.

/store-api/_mcp is off by default and switched on per sales channel with the
system config `core.mcp.storeApiEnabled` (shopware/shopware#24093). Without it
every call answers 404 MCP__STORE_API_DISABLED, and the store arm of the suite
fails on a lane that has the switch.

CI writes the same key in `.github/actions/setup-lane`, where a failed write is
an error. This module is the local half, run by `scripts/trunk-lane.sh`, and it
is best effort and harmless: a Shopware without the config key stores a row
nothing reads, and without integration credentials it only says so. Every
outcome exits 0, because the store preflight that runs next names the real
cause of a Store endpoint that does not answer.

Usage:
    python -m functional.store_api_switch
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlencode

from eval.result_schema import JsonObject, as_list, as_object
from functional.principals import AdminApi, ProvisioningFailed
from mcp_client import SW_ACCESS_KEY, SW_BASE_URL, SW_SC_ACCESS_KEY, SW_SECRET_ACCESS_KEY

CONFIG_KEY = "core.mcp.storeApiEnabled"
DISABLED = "the store arm fails with 404 MCP__STORE_API_DISABLED if the lane has the switch"


class AdminCalls(Protocol):
    """The part of functional.principals.AdminApi this module uses."""

    def call(self, method: str, path: str, body: JsonObject | None = None) -> JsonObject: ...


def sales_channel_id(api: AdminCalls, access_key: str) -> str:
    """The id of the sales channel that owns `access_key`, or '' when none does."""
    body = api.call(
        "POST",
        "/api/search/sales-channel",
        {"limit": 1, "filter": [{"type": "equals", "field": "accessKey", "value": access_key}]},
    )
    rows = as_list(body.get("data"))
    return str(as_object(rows[0]).get("id", "")) if rows else ""


def enable(
    base_url: str,
    access_key: str,
    secret_key: str,
    sc_access_key: str,
    connect: Callable[[str, str, str], AdminCalls] = AdminApi,
) -> str:
    """Write the switch for the sales channel of `sc_access_key`; what happened, as one line."""
    if not (access_key and secret_key and sc_access_key):
        return (
            "NOTE: SW_ACCESS_KEY, SW_SECRET_ACCESS_KEY or SW_SC_ACCESS_KEY is unset, "
            f"so {CONFIG_KEY} was not written.\n"
            "      If the lane has the Store API MCP switch, enable it for the sales channel yourself."
        )
    try:
        api = connect(base_url, access_key, secret_key)
    except ProvisioningFailed as exc:
        return f"WARNING: could not get an admin token, so {CONFIG_KEY} was not written ({exc})."
    try:
        sc_id = sales_channel_id(api, sc_access_key)
        if not sc_id:
            return f"WARNING: no sales channel has the access key SW_SC_ACCESS_KEY, so {CONFIG_KEY} was not written."
        query = urlencode({"salesChannelId": sc_id, "silent": "false"})
        _ = api.call("POST", f"/api/_action/system-config?{query}", {CONFIG_KEY: True})
    except ProvisioningFailed as exc:
        return f"WARNING: writing {CONFIG_KEY} failed ({exc}); {DISABLED}."
    return f"=== Store API MCP endpoint switched on for sales channel {sc_id}"


def main() -> int:
    print(enable(SW_BASE_URL, SW_ACCESS_KEY, SW_SECRET_ACCESS_KEY, SW_SC_ACCESS_KEY))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
