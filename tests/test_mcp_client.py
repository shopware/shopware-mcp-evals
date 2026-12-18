"""The MCP HTTP client: response parsing, throttle retry, pagination, and the
session/toolset/prompt calls every runner is built on.

Everything is driven through a fake `requests.post`, so these cover the transport
edge cases that only show up against a real server: an SSE body carrying a
notification alongside the response, a cursor that repeats a tool, a tool-level
error that is not a protocol error.
"""

import json
from pathlib import Path
from typing import cast, override

import pytest
import requests

import mcp_client as C
from eval.result_schema import JsonObject, McpResponse
from tests.stubs import const


def reply(body: JsonObject) -> McpResponse:
    """A JSON-RPC reply built key by key, including the shapes a well-formed one
    could not have — a null `_meta`, an `error` with no message."""
    return cast(McpResponse, cast(object, body))


class FakeResp:
    """A stand-in for the four things mcp_client reads off a reply — see
    C.HttpReply, which is the contract this satisfies."""

    def __init__(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        body: object = None,
        text: str = "",
    ) -> None:
        self.status_code: int = status_code
        self.headers: dict[str, str] = headers or {}
        self._body: object = body if body is not None else {}
        self.text: str = text

    def json(self) -> object:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} error")


# --- response parsing: application/json object, SSE stream, and (defensive) array ---
SSE_BODY = (
    "event: message\n"
    'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n'
    "\n"
    "event: message\n"
    'data: {"jsonrpc":"2.0","id":4,"result":{"tools":[{"name":"x"}]}}\n'
    "\n"
)


def test_parse_sse_extracts_all_messages() -> None:
    msgs = C._parse_sse(SSE_BODY)
    assert len(msgs) == 2
    assert cast(JsonObject, cast(object, msgs[0]))["method"] == "notifications/tools/list_changed"
    assert msgs[1].get("id") == 4


def test_pick_returns_matching_id() -> None:
    msgs = [reply({"method": "notifications/tools/list_changed"}), reply({"id": 4, "result": {"ok": True}})]
    assert C._pick(msgs, 4).get("result") == {"ok": True}


def test_pick_empty_when_no_match() -> None:
    assert C._pick([reply({"method": "notifications/x"})], 4) == {}


def test_response_json_object() -> None:
    resp = FakeResp(
        200, headers={"Content-Type": "application/json"}, body={"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}
    )
    assert C._response(resp, 2).get("result") == {"tools": []}


def test_response_sse_stream_picks_response_over_notification() -> None:
    resp = FakeResp(200, headers={"Content-Type": "text/event-stream; charset=UTF-8"}, text=SSE_BODY)
    assert (C._response(resp, 4).get("result") or {}).get("tools") == [{"name": "x"}]


def test_response_tolerates_json_array() -> None:
    resp = FakeResp(
        200,
        headers={"Content-Type": "application/json"},
        body=[{"method": "notifications/x"}, {"id": 4, "result": {"ok": 1}}],
    )
    assert C._response(resp, 4).get("result") == {"ok": 1}


def test_throttle_wait_from_retry_after_header() -> None:
    assert C._throttle_wait(FakeResp(429, headers={"Retry-After": "16"})) == 16.0


def test_throttle_wait_caps_retry_after() -> None:
    assert C._throttle_wait(FakeResp(429, headers={"Retry-After": "999"})) == C.THROTTLE_MAX_WAIT_S


def test_throttle_wait_parses_body_hint() -> None:
    resp = FakeResp(429, body={"error": {"message": "MCP endpoint throttled for 8 seconds."}})
    assert C._throttle_wait(resp) == 8.0


def test_throttle_wait_caps_body_hint() -> None:
    resp = FakeResp(429, body={"error": {"message": "throttled for 999 seconds"}})
    assert C._throttle_wait(resp) == C.THROTTLE_MAX_WAIT_S


def test_throttle_wait_default_when_no_hint() -> None:
    assert C._throttle_wait(FakeResp(429, body={})) == 5.0


def test_rpc_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch):
    throttled = FakeResp(429, body={"error": {"message": "throttled for 1 seconds"}})
    ok = FakeResp(200, body={"result": {}})
    responses = [throttled, throttled, ok]
    calls = {"post": 0, "sleep": 0}

    def sleep(_seconds: float) -> None:
        calls["sleep"] += 1

    def fake_post(*_args: object, **_kwargs: object) -> FakeResp:
        calls["post"] += 1
        return responses.pop(0)

    monkeypatch.setattr(C.requests, "post", fake_post)
    monkeypatch.setattr(C.time, "sleep", sleep)

    resp = C._rpc("tools/list", {})
    assert resp is ok
    assert calls["post"] == 3
    assert calls["sleep"] == 2  # slept before each retry


def test_rpc_raises_after_exhausting_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        C.requests, "post", const(FakeResp(429, body={"error": {"message": "throttled for 1 seconds"}}))
    )
    monkeypatch.setattr(C.time, "sleep", const(None))

    with pytest.raises(requests.exceptions.HTTPError):
        C._rpc("tools/list", {})


# ---------------------------------------------------------------------------
# Endpoint construction
# ---------------------------------------------------------------------------
# ADMIN/STORE are built once at import from the process environment. That is
# right for the runners — the Store token in particular must stay stable for the
# whole run or a second endpoint means a second cart — but it left no way to
# point at a different server, so these factories exist alongside the constants.


def test_admin_endpoint_defaults_to_the_process_configuration() -> None:
    assert C.admin_endpoint().url == C.ADMIN.url
    assert C.admin_endpoint().auth_headers == C.ADMIN.auth_headers


def test_endpoint_can_target_another_server_without_touching_the_environment() -> None:
    ep = C.admin_endpoint(access_key="k", secret_access_key="s", base_url="http://other:9000")

    assert ep.url == "http://other:9000/api/_mcp"
    assert ep.auth_headers["sw-access-key"] == "k"
    assert ep.auth_headers["sw-secret-access-key"] == "s"
    # The module-level default is unchanged — no global was mutated.
    assert C.ADMIN.url != ep.url


def test_base_url_trailing_slash_does_not_double_up() -> None:
    assert C.admin_endpoint(base_url="http://x:8000/").url == "http://x:8000/api/_mcp"


def test_every_endpoint_carries_the_json_content_type() -> None:
    for ep in (C.admin_endpoint(), C.store_endpoint()):
        assert ep.auth_headers["Content-Type"] == "application/json"


def test_store_endpoints_get_distinct_context_tokens() -> None:
    """Two endpoints mean two carts; that is why the runner reuses one STORE."""
    a, b = C.store_endpoint(), C.store_endpoint()

    assert a.auth_headers["sw-context-token"] != b.auth_headers["sw-context-token"]


def test_store_context_token_can_be_pinned() -> None:
    ep = C.store_endpoint(context_token="fixed-token")

    assert ep.auth_headers["sw-context-token"] == "fixed-token"


def test_endpoint_by_name_returns_the_shared_defaults_not_fresh_ones() -> None:
    """A runner that rebuilt its endpoint mid-run would lose the cart it had
    been filling, so lookup must hand back the same object every time."""
    assert C.endpoint_by_name("store") is C.STORE
    assert C.endpoint_by_name("admin") is C.ADMIN


# ---------------------------------------------------------------------------
# Session init
# ---------------------------------------------------------------------------
def json_resp(body: object, headers: dict[str, str] | None = None) -> FakeResp:
    return FakeResp(200, headers={"Content-Type": "application/json", **(headers or {})}, body=body)


def test_init_returns_the_session_id_and_server_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        C.requests,
        "post",
        const(
            json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"protocolVersion": C.DEFAULT_PROTOCOL_VERSION, "instructions": "Use entity tools."},
                },
                headers={"Mcp-Session-Id": "sid-1"},
            )
        ),
    )

    assert C.mcp_init() == ("sid-1", "Use entity tools.")


def test_init_without_a_session_header_is_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every later call is keyed by Mcp-Session-Id; continuing without one would
    silently run each request in a fresh session."""
    monkeypatch.setattr(C.requests, "post", const(json_resp({"jsonrpc": "2.0", "id": 1, "result": {}})))

    with pytest.raises(RuntimeError, match="No Mcp-Session-Id"):
        C.mcp_init()


def test_init_tolerates_a_server_that_sends_no_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        C.requests,
        "post",
        const(
            json_resp(
                {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": C.DEFAULT_PROTOCOL_VERSION}},
                headers={"Mcp-Session-Id": "s"},
            )
        ),
    )

    assert C.mcp_init() == ("s", "")


# ---------------------------------------------------------------------------
# Protocol revision
# ---------------------------------------------------------------------------
def recording_server(
    monkeypatch: pytest.MonkeyPatch, negotiated: str | None = None
) -> list[tuple[JsonObject, dict[str, str]]]:
    """A fake server answering initialize with `negotiated` (or the requested
    revision), and recording every request body and its headers."""
    sent: list[tuple[JsonObject, dict[str, str]]] = []

    def post(_url: str, **kwargs: object) -> FakeResp:
        body = cast(JsonObject, kwargs["json"])
        sent.append((body, cast(dict[str, str], kwargs["headers"])))
        if body["method"] == "initialize":
            asked = cast(JsonObject, body["params"])["protocolVersion"]
            result: JsonObject = {"protocolVersion": negotiated or asked}
            return json_resp({"jsonrpc": "2.0", "id": 1, "result": result}, headers={"Mcp-Session-Id": "s"})
        return json_resp({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}})

    monkeypatch.setattr(C.requests, "post", post)
    return sent


def test_a_session_asks_for_the_newest_handshake_revision_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a current client negotiates. The stateless revision is not one: it
    has no initialize to ask in."""
    sent = recording_server(monkeypatch)

    _ = C.mcp_init(C.admin_endpoint())

    assert cast(JsonObject, sent[0][0]["params"])["protocolVersion"] == C.PROTOCOL_REVISIONS[-1] == "2025-11-25"


def test_a_session_asks_for_the_endpoints_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recording_server(monkeypatch)

    _ = C.mcp_init(C.admin_endpoint().with_protocol("2025-11-25"))

    assert cast(JsonObject, sent[0][0]["params"])["protocolVersion"] == "2025-11-25"


def test_a_downgraded_session_is_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server answering an older revision than asked would make every
    per-revision check report a revision it never measured."""
    _ = recording_server(monkeypatch, negotiated="2025-03-26")

    with pytest.raises(RuntimeError, match="for protocol 2025-11-25, it negotiated 2025-03-26"):
        _ = C.mcp_init(C.admin_endpoint().with_protocol("2025-11-25"))


def test_a_reply_naming_no_revision_is_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The spec requires protocolVersion in the initialize result. Without it,
    a per-revision job would file its checks under a revision never confirmed."""
    monkeypatch.setattr(
        C.requests,
        "post",
        const(json_resp({"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"Mcp-Session-Id": "s"})),
    )

    with pytest.raises(RuntimeError, match="its reply named no protocolVersion"):
        _ = C.mcp_init(C.admin_endpoint().with_protocol("2024-11-05"))


@pytest.mark.parametrize(
    ("revision", "header"),
    [("2024-11-05", None), ("2025-03-26", None), ("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25")],
)
def test_the_protocol_header_follows_initialize_from_2025_06_18(
    monkeypatch: pytest.MonkeyPatch, revision: str, header: str | None
) -> None:
    """The 2025-06-18 transport requires it on every later request; a server that
    gets none assumes 2025-03-26. Older revisions never had it."""
    sent = recording_server(monkeypatch)
    endpoint = C.admin_endpoint().with_protocol(revision)

    session, _ = C.mcp_init(endpoint)
    _ = C.mcp_tools_list_all(session, endpoint=endpoint)

    init_headers, list_headers = sent[0][1], sent[1][1]
    assert C.PROTOCOL_HEADER not in init_headers, "initialize is what negotiates it"
    assert list_headers.get(C.PROTOCOL_HEADER) == header


def test_an_unknown_revision_is_refused_when_the_endpoint_is_built() -> None:
    """The stateless 2026-07-28 revision included: it has no initialize, and this
    client would send one."""
    with pytest.raises(ValueError, match="unknown protocol revision '2026-07-28'"):
        _ = C.admin_endpoint().with_protocol("2026-07-28")


def test_a_revision_clone_keeps_credentials_and_pinned_toolsets() -> None:
    """On store, rebuilding would mint a new context token: a different cart."""
    base = C.store_endpoint(context_token="tok").with_toolsets("ucp")

    clone = base.with_protocol("2025-06-18")

    assert clone.auth_headers == base.auth_headers
    assert clone.toolsets == ("ucp",)
    assert clone.url == base.url
    assert clone.protocol_version == "2025-06-18"


def test_a_toolset_clone_keeps_the_revision() -> None:
    clone = C.admin_endpoint().with_protocol("2025-11-25").with_toolsets("order")

    assert clone.protocol_version == "2025-11-25"


# ---------------------------------------------------------------------------
# tools/list pagination
# ---------------------------------------------------------------------------
def paginated(monkeypatch: pytest.MonkeyPatch, pages: list[object]) -> dict[str, int]:
    """Serve `pages` in order, one per tools/list request."""
    calls = {"n": 0}

    def post(*_args: object, **_kwargs: object) -> FakeResp:
        page = pages[min(calls["n"], len(pages) - 1)]
        calls["n"] += 1
        return json_resp({"jsonrpc": "2.0", "id": 2, "result": page})

    monkeypatch.setattr(C.requests, "post", post)
    return calls


def test_tools_list_follows_next_cursor_across_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = paginated(
        monkeypatch,
        [
            {"tools": [{"name": "a"}, {"name": "b"}], "nextCursor": "p2"},
            {"tools": [{"name": "c"}]},
        ],
    )

    tools = C.mcp_tools_list_all("sid")

    assert [t["name"] for t in tools] == ["a", "b", "c"]
    assert calls["n"] == 2


def test_tools_list_stops_on_a_single_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = paginated(monkeypatch, [{"tools": [{"name": "a"}]}])

    assert len(C.mcp_tools_list_all("sid")) == 1
    assert calls["n"] == 1


def test_tools_list_treats_an_empty_next_cursor_as_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = paginated(monkeypatch, [{"tools": [{"name": "a"}], "nextCursor": ""}])

    C.mcp_tools_list_all("sid")

    assert calls["n"] == 1, "an empty cursor string must not trigger another page"


def test_tools_list_rejects_a_tool_repeated_across_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that repeats a tool is paginating wrong; silently de-duplicating
    it would hide the bug and undercount the catalogue."""
    paginated(
        monkeypatch,
        [{"tools": [{"name": "a"}], "nextCursor": "p2"}, {"tools": [{"name": "a"}]}],
    )

    with pytest.raises(RuntimeError, match="Duplicate tool 'a'"):
        C.mcp_tools_list_all("sid")


def test_tools_list_gives_up_on_a_cursor_that_never_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the guard a server that always returns a cursor loops forever."""
    n = {"i": 0}

    def post(*_args: object, **_kwargs: object) -> FakeResp:
        n["i"] += 1
        return json_resp({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": f"t{n['i']}"}], "nextCursor": "c"}})

    monkeypatch.setattr(C.requests, "post", post)

    with pytest.raises(RuntimeError, match="did not terminate within 50 pages"):
        C.mcp_tools_list_all("sid")
    assert n["i"] == 50


def test_tools_list_of_an_empty_surface_is_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    paginated(monkeypatch, [{"tools": []}])

    assert C.mcp_tools_list_all("sid") == []


# ---------------------------------------------------------------------------
# Toolsets
# ---------------------------------------------------------------------------
def tool_call_resp(
    monkeypatch: pytest.MonkeyPatch,
    payload: object = None,
    error: str | None = None,
    capture: list[JsonObject] | None = None,
) -> None:
    def post(_url: str, **kwargs: object) -> FakeResp:
        body_sent = cast(JsonObject, kwargs["json"])
        if capture is not None:
            capture.append(body_sent)
        if error:
            return json_resp({"jsonrpc": "2.0", "id": 99, "error": {"message": error}})
        body = {"result": {"content": [{"type": "text", "text": json.dumps(payload)}]}, "jsonrpc": "2.0", "id": 99}
        return json_resp(body)

    monkeypatch.setattr(C.requests, "post", post)


def test_toolsets_list_parses_the_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    tool_call_resp(monkeypatch, {"data": {"toolsets": [{"name": "entity", "enabled": False}]}})

    assert C.mcp_toolsets_list("sid") == [{"name": "entity", "enabled": False}]


def test_toolsets_list_raises_when_the_meta_tool_itself_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    tool_call_resp(monkeypatch, error="Tool not found")

    with pytest.raises(RuntimeError, match="shopware-toolsets-list failed: Tool not found"):
        C.mcp_toolsets_list("sid")


def test_toolsets_list_of_a_payload_without_toolsets_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    tool_call_resp(monkeypatch, {"data": {}})

    assert C.mcp_toolsets_list("sid") == []


def test_enable_toolset_sends_the_toolset_name(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[JsonObject] = []
    tool_call_resp(monkeypatch, {"success": True}, capture=sent)

    C.enable_toolset("sid", "entity")

    assert sent[0]["params"] == {"name": "shopware-toolset-enable", "arguments": {"toolset": "entity"}}


def test_enable_all_toolsets_skips_the_ones_already_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-enabling is wasted round trips against a throttled endpoint."""
    sent: list[str] = []

    def post(_url: str, **kwargs: object) -> FakeResp:
        params = cast(JsonObject, cast(JsonObject, kwargs["json"])["params"])
        sent.append(str(params.get("name", "")))
        if params.get("name") == "shopware-toolsets-list":
            payload = {"data": {"toolsets": [{"name": "a", "enabled": True}, {"name": "b", "enabled": False}]}}
        else:
            payload = {"success": True}
        return json_resp(
            {"jsonrpc": "2.0", "id": 99, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
        )

    monkeypatch.setattr(C.requests, "post", post)

    assert C.enable_all_toolsets("sid") == ["a", "b"]
    assert sent.count("shopware-toolset-enable") == 1, "only the disabled toolset needs a call"


def test_enable_all_toolsets_names_the_toolset_that_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def post(_url: str, **kwargs: object) -> FakeResp:
        params = cast(JsonObject, cast(JsonObject, kwargs["json"])["params"])
        if params.get("name") == "shopware-toolsets-list":
            payload = {"data": {"toolsets": [{"name": "broken", "enabled": False}]}}
            return json_resp(
                {"jsonrpc": "2.0", "id": 99, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
            )
        return json_resp({"jsonrpc": "2.0", "id": 99, "error": {"message": "unknown toolset"}})

    monkeypatch.setattr(C.requests, "post", post)

    with pytest.raises(RuntimeError, match="Failed to enable toolset 'broken': unknown toolset"):
        C.enable_all_toolsets("sid")


# ---------------------------------------------------------------------------
# System prompt assembly
# ---------------------------------------------------------------------------
def prompts_server(monkeypatch: pytest.MonkeyPatch, prompts: list[str], bodies: dict[str, JsonObject]) -> None:
    def post(_url: str, **kwargs: object) -> FakeResp:
        body = cast(JsonObject, kwargs["json"])
        if body["method"] == "prompts/list":
            result: JsonObject = {"prompts": [{"name": n} for n in prompts]}
        else:
            params = cast(JsonObject, body["params"])
            result = bodies[str(params["name"])]
        return json_resp({"jsonrpc": "2.0", "id": body["id"], "result": result})

    monkeypatch.setattr(C.requests, "post", post)


def test_system_prompt_joins_instructions_and_every_context_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts_server(
        monkeypatch,
        ["ctx-a", "ctx-b"],
        {
            "ctx-a": {"messages": [{"content": {"text": "A body"}}]},
            "ctx-b": {"messages": [{"content": {"text": "B body"}}]},
        },
    )

    out = C.mcp_fetch_system_prompt("sid", "Server says hello")

    assert out == "Server says hello\n\n---\n\nA body\n\n---\n\nB body"


def test_system_prompt_omits_absent_server_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts_server(monkeypatch, ["ctx"], {"ctx": {"messages": [{"content": {"text": "only body"}}]}})

    assert C.mcp_fetch_system_prompt("sid", "") == "only body"


def test_system_prompt_drops_blank_prompt_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registered prompt with no text would otherwise contribute an empty
    section and a stray separator."""
    prompts_server(monkeypatch, ["empty"], {"empty": {"messages": [{"content": {"text": "   "}}]}})

    assert C.mcp_fetch_system_prompt("sid", "instructions") == "instructions"


def test_system_prompt_accepts_a_non_dict_content_block(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts_server(monkeypatch, ["odd"], {"odd": {"messages": [{"content": "bare string"}]}})

    assert "bare string" in C.mcp_fetch_system_prompt("sid", "")


def test_system_prompt_with_no_prompts_registered_is_just_the_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts_server(monkeypatch, [], {})

    assert C.mcp_fetch_system_prompt("sid", "instructions only") == "instructions only"


# ---------------------------------------------------------------------------
# SSE parsing and env loading — the remaining transport edges
# ---------------------------------------------------------------------------
def test_sse_parses_an_event_terminated_by_a_blank_line() -> None:
    body = 'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n\n'

    assert C._parse_sse(body) == [{"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}]


def test_sse_parses_a_trailing_event_with_no_blank_line() -> None:
    """The server does not always terminate the last event, and dropping it would
    lose the response while keeping the notification."""
    assert C._parse_sse('data: {"id":1}') == [{"id": 1}]


def test_sse_joins_a_payload_split_across_data_lines() -> None:
    assert C._parse_sse('data: {"id":\ndata: 1}\n\n') == [{"id": 1}]


def test_sse_skips_a_malformed_event_rather_than_failing_the_call() -> None:
    body = 'data: not json\n\ndata: {"id":2}\n\n'

    assert C._parse_sse(body) == [{"id": 2}]


def test_sse_skips_a_malformed_trailing_event() -> None:
    assert C._parse_sse('data: {"id":1}\n\ndata: {oops') == [{"id": 1}]


def test_sse_ignores_non_data_lines() -> None:
    body = 'event: message\nid: 7\ndata: {"id":1}\n\n'

    assert C._parse_sse(body) == [{"id": 1}]


def test_response_picks_the_reply_and_ignores_a_pushed_notification() -> None:
    """After a toolset-enable the server pushes tools/list_changed alongside the
    response; matching on id is what keeps them apart."""
    body = (
        'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'
        'data: {"jsonrpc":"2.0","id":99,"result":{"ok":1}}\n\n'
    )
    resp = FakeResp(200, headers={"Content-Type": "text/event-stream"}, text=body)

    assert C._response(resp, 99) == {"jsonrpc": "2.0", "id": 99, "result": {"ok": 1}}


def test_response_is_empty_when_no_message_matches_the_id() -> None:
    resp = FakeResp(200, headers={"Content-Type": "text/event-stream"}, text='data: {"id":1}\n\n')

    assert C._response(resp, 99) == {}


def test_response_tolerates_a_top_level_json_array() -> None:
    """A spec-removed batch shape, accepted defensively."""
    batch: list[JsonObject] = [{"id": 5, "result": {}}]
    resp = FakeResp(200, headers={"Content-Type": "application/json"}, body=batch)

    assert C._response(resp, 5) == {"id": 5, "result": {}}


def test_response_of_a_non_object_json_body_is_empty() -> None:
    resp = FakeResp(200, headers={"Content-Type": "application/json"}, body="just a string")

    assert C._response(resp, 1) == {}


def test_throttle_wait_falls_back_when_neither_hint_is_parseable() -> None:
    assert C._throttle_wait(FakeResp(429, body={"error": {"message": "slow down"}})) == 5.0


def test_throttle_wait_survives_a_body_that_is_not_json() -> None:
    """raise_for_status has not run yet, so a proxy's HTML 429 page reaches here."""

    class NoJson(FakeResp):
        @override
        def json(self) -> object:
            raise ValueError("not json")

    assert C._throttle_wait(NoJson(429)) == 5.0


def test_load_env_is_a_no_op_without_an_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(C, "BASE", tmp_path)

    C.load_env()  # must not raise


# ---------------------------------------------------------------------------
# Connect-time toolset selection (?toolsets=)
# ---------------------------------------------------------------------------
def test_a_bare_toolset_name_is_one_name_not_a_sequence_of_letters() -> None:
    """`str` satisfies `Sequence[str]`, which makes the most natural call wrong.

    `admin_endpoint(toolsets=ALL_TOOLSETS)` type-checks, and without normalizing
    it tuple()s into ('a', 'l', 'l') and asks for `?toolsets=a,l,l`. Every name
    is then unknown, unknown names are ignored by design, and the caller silently
    receives the bare default surface it was trying to widen — no error anywhere.
    """
    assert C.admin_endpoint(base_url="http://x", toolsets=C.ALL_TOOLSETS).url.endswith("?toolsets=all")
    assert C.admin_endpoint(base_url="http://x", toolsets="order").toolsets == ("order",)
    assert C.store_endpoint(base_url="http://x", toolsets=C.ALL_TOOLSETS).url.endswith("?toolsets=all")


@pytest.mark.parametrize(
    "given,expected",
    [
        (None, ()),
        ([], ()),
        ("order", ("order",)),
        (["order"], ("order",)),
        (("order", "media"), ("order", "media")),
    ],
)
def test_toolsets_normalize_to_a_tuple_of_names(given: object, expected: tuple[str, ...]) -> None:
    endpoint = C.admin_endpoint(base_url="http://x", toolsets=cast(str | list[str] | None, given))

    assert endpoint.toolsets == expected
    assert ("?" in endpoint.url) is bool(expected), "a query string appears only when names were asked for"


def test_a_toolset_name_cannot_forge_a_second_query_parameter() -> None:
    """Toolset names are server data. One containing `&` must not become its own
    parameter; the comma separator stays literal because the server splits on it."""
    url = C.admin_endpoint(base_url="http://x", toolsets=["a&b=c", "ok"]).url

    assert url.endswith("?toolsets=a%26b%3Dc,ok")


def test_with_toolsets_keeps_the_credentials_and_the_store_context_token() -> None:
    """Rebuilding through store_endpoint() would mint a fresh sw-context-token,
    handing back an endpoint pointing at a different cart."""
    original = C.store_endpoint(base_url="http://x")
    pinned = original.with_toolsets(C.ALL_TOOLSETS)

    assert pinned.auth_headers == original.auth_headers
    assert pinned.url.endswith("?toolsets=all")
    assert pinned.path == original.path and pinned.name == original.name


# ---------------------------------------------------------------------------
# resources/list and prompts/list
# ---------------------------------------------------------------------------
def test_list_names_follows_the_cursor_and_reads_the_allowlisted_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resources are named by `uri`, which is what the allowlist stores for them."""
    pages: dict[object, JsonObject] = {
        None: {"resources": [{"uri": "shopware://a", "name": "a"}], "nextCursor": "p2"},
        "p2": {"resources": [{"uri": "shopware://b", "name": "b"}]},
    }

    def post(_url: str, **kwargs: object) -> FakeResp:
        body = cast(JsonObject, kwargs["json"])
        cursor = cast(JsonObject, body["params"]).get("cursor")
        return json_resp({"jsonrpc": "2.0", "id": body["id"], "result": pages[cursor]})

    monkeypatch.setattr(C.requests, "post", post)

    assert C.mcp_list_names("sid", "resources/list") == ["shopware://a", "shopware://b"]


def test_list_names_raises_on_an_error_instead_of_reading_it_as_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a principal that should be blocked, an empty list is the passing
    answer — a server error must not be able to produce it."""
    monkeypatch.setattr(
        C.requests, "post", const(json_resp({"jsonrpc": "2.0", "id": 4, "error": {"message": "Method not found"}}))
    )

    with pytest.raises(RuntimeError, match="prompts/list failed: Method not found"):
        _ = C.mcp_list_names("sid", "prompts/list")


def test_list_names_gives_up_on_a_cursor_that_never_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        C.requests, "post", const(json_resp({"jsonrpc": "2.0", "id": 4, "result": {"prompts": [], "nextCursor": "x"}}))
    )

    with pytest.raises(RuntimeError, match="did not terminate"):
        _ = C.mcp_list_names("sid", "prompts/list")


def test_mcp_close_deletes_the_session_and_returns_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused close is an answer, not a transport failure — so no raise."""
    sent: list[dict[str, str]] = []

    def fake_delete(url: str, headers: dict[str, str], timeout: int) -> FakeResp:
        assert url == C.ADMIN.url and timeout == 30
        sent.append(headers)
        return FakeResp(404)

    monkeypatch.setattr(C.requests, "delete", fake_delete)

    assert C.mcp_close("sid-1", endpoint=C.ADMIN) == 404
    assert sent[0]["Mcp-Session-Id"] == "sid-1"
    assert sent[0]["sw-access-key"] == C.ADMIN.auth_headers["sw-access-key"]


def test_a_resource_is_read_by_uri_on_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recording_server(monkeypatch)

    _ = C.mcp_read_resource("s", "shopware://tool-result/abc")

    body, headers = sent[0]
    assert (body["method"], body["params"]) == ("resources/read", {"uri": "shopware://tool-result/abc"})
    assert headers["Mcp-Session-Id"] == "s"


def test_a_prompt_is_fetched_by_name_on_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recording_server(monkeypatch)

    _ = C.mcp_get_prompt("s", "McpEvalsFixture-briefing")

    body, headers = sent[0]
    assert (body["method"], body["params"]) == ("prompts/get", {"name": "McpEvalsFixture-briefing"})
    assert headers["Mcp-Session-Id"] == "s"


def test_a_refused_request_carries_the_servers_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped session and a missing route are both a bare 404 without it."""
    body = {"jsonrpc": "2.0", "error": {"code": -32600, "message": "Session not found or has expired."}}
    monkeypatch.setattr(C.requests, "post", const(FakeResp(404, body=body)))

    with pytest.raises(requests.exceptions.HTTPError, match=r"^404 error: Session not found or has expired\.$"):
        _ = C.mcp_call("gone", "shopware-entity-search", {})


def test_a_refused_request_without_json_carries_the_start_of_its_body(monkeypatch: pytest.MonkeyPatch) -> None:
    class Html(FakeResp):
        @override
        def json(self) -> object:
            raise ValueError("not json")

    monkeypatch.setattr(C.requests, "post", const(Html(502, text="<html>\n  Bad   Gateway\n</html>")))

    with pytest.raises(requests.exceptions.HTTPError, match=r"^502 error: <html> Bad Gateway </html>$"):
        _ = C.mcp_call("s", "shopware-entity-search", {})


def test_a_refused_request_with_an_empty_body_keeps_the_plain_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C.requests, "post", const(FakeResp(500, body={})))

    with pytest.raises(requests.exceptions.HTTPError, match=r"^500 error$"):
        _ = C.mcp_call("s", "shopware-entity-search", {})


# --- UCP meta: filled in on the way out, for session and stateless calls alike ---
UCP_STORE = C.store_endpoint(access_key="k", context_token="t", profile_uri="http://localhost:8000/agent.json")


def _sent_arguments(body: JsonObject) -> JsonObject:
    return cast(JsonObject, cast(JsonObject, body["params"])["arguments"])


def test_a_ucp_call_gets_the_endpoints_profile_and_a_key_in_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model sends what it guessed; the server sees the client's profile, the
    same one the UCP-Agent header carries, and a key for the mutation."""
    sent = recording_server(monkeypatch)

    _ = C.mcp_call("s", "create_cart", {"cart": {}, "meta": {"ucp-agent": {"profile": "https://x"}}}, UCP_STORE)

    body, headers = sent[0]
    meta = cast(JsonObject, _sent_arguments(body)["meta"])
    assert meta["ucp-agent"] == {"profile": "http://localhost:8000/agent.json"}
    assert meta["idempotency-key"]
    assert headers["UCP-Agent"] == 'profile="http://localhost:8000/agent.json"'
    assert "Idempotency-Key" not in headers, "one key, in meta, rather than two that could disagree"


def test_an_admin_call_goes_out_as_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recording_server(monkeypatch)

    _ = C.mcp_call("s", "shopware-entity-search", {"entity": "product"})

    assert _sent_arguments(sent[0][0]) == {"entity": "product"}


def test_a_stateless_ucp_call_gets_meta_too(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = recording_server(monkeypatch)

    _ = C.mcp_stateless("tools/call", {"name": "get_cart", "arguments": {"id": "c"}}, UCP_STORE)

    arguments = _sent_arguments(sent[0][0])
    assert arguments["id"] == "c"
    assert cast(JsonObject, arguments["meta"])["ucp-agent"] == {"profile": "http://localhost:8000/agent.json"}
