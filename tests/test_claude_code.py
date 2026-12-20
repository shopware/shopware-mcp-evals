"""The Claude Code eval: the stdio proxy that keeps it safe, and the grading of
what it called.

Offline throughout. The proxy's upstream (`mcp_init`, `mcp_tools_list_all`,
`mcp_call`) is faked at module level, and `claude` itself is replaced by a fake
`subprocess.run` that plays a stream-json transcript and writes the proxy log
a real run would have written.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import cast

import pytest

import mcp_client
from eval import claude_code as C
from eval import claude_code_proxy as P
from eval.result_schema import (
    Fixture,
    FixtureResult,
    JsonObject,
    McpResponse,
    PromptInventory,
    ToolDef,
    as_list,
    as_object,
)
from tests.stubs import const, never, raiser

SEARCH = "shopware-tool-search"
ENABLE = "shopware-toolset-enable"
READ = "shopware-entity-read"  # read-only
WRITE = "shopware-system-config-write"  # dry-runnable
UNSAFE = "shopware-media-upload"  # no dryRun
UNCLASSIFIED = "McpHelloWorld-ping"


def text_reply(text: str, is_error: bool = False) -> McpResponse:
    return {"jsonrpc": "2.0", "id": 99, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}


def fixture(expected: str | None = READ, **over: object) -> Fixture:
    base: JsonObject = {"id": "f1", "prompt": "Read product 1.", "category": "unambiguous", **over}
    if expected:
        base["expected_tool"] = expected
    return cast(Fixture, cast(object, base))


# ---------------------------------------------------------------------------
# The proxy
# ---------------------------------------------------------------------------


class Upstream:
    """The Shopware side of the proxy: records every call that reached it."""

    def __init__(self, replies: dict[str, McpResponse] | None = None) -> None:
        self.calls: list[tuple[str, JsonObject]] = []
        self.replies: dict[str, McpResponse] = replies or {}
        self.inits: int = 0

    def init(self, endpoint: object = None) -> tuple[str, str]:
        del endpoint
        self.inits += 1
        return "sid", "server instructions"

    def tools(self, _session: str, endpoint: object = None) -> list[ToolDef]:
        del endpoint
        return [ToolDef(name=SEARCH, description="search", inputSchema={})]

    def call(self, _session: str, tool: str, arguments: JsonObject, endpoint: object = None) -> McpResponse:
        del endpoint
        self.calls.append((tool, arguments))
        return self.replies.get(tool, text_reply('{"data": []}'))


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    fake = Upstream()
    monkeypatch.setattr(P, "mcp_init", fake.init)
    monkeypatch.setattr(P, "mcp_tools_list_all", fake.tools)
    monkeypatch.setattr(P, "mcp_call", fake.call)
    return fake


@pytest.fixture
def proxy(tmp_path: Path) -> P.Proxy:
    return P.Proxy(mcp_client.ADMIN, tmp_path / "calls.jsonl")


def call_message(tool: str, arguments: JsonObject, rpc_id: int = 7) -> JsonObject:
    return {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


def logged(proxy: P.Proxy, event: str = "call") -> list[JsonObject]:
    return [e for e in C.read_log(proxy.log_path) if e.get("event") == event]


def test_initialize_opens_one_upstream_session_and_offers_tools_that_change(proxy: P.Proxy, upstream: Upstream) -> None:
    [out] = proxy.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    result = as_object(out["result"])
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": True}}
    # The driver's context prompt carries the instructions already.
    assert "instructions" not in result
    proxy.handle({"id": 2, "method": "tools/list"})
    assert upstream.inits == 1
    assert logged(proxy, "session")[0]["session_id"] == "sid"


def test_initialize_answers_an_unknown_revision_with_the_default(proxy: P.Proxy, upstream: Upstream) -> None:
    del upstream
    [out] = proxy.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
    assert as_object(out["result"])["protocolVersion"] == mcp_client.DEFAULT_PROTOCOL_VERSION


def test_tools_list_is_the_upstream_surface_and_is_logged(proxy: P.Proxy, upstream: Upstream) -> None:
    del upstream
    [out] = proxy.handle({"id": 3, "method": "tools/list", "params": {}})
    assert [as_object(t)["name"] for t in as_list(as_object(out["result"])["tools"])] == [SEARCH]
    assert len(logged(proxy, "tools_list")) == 1


def test_a_dry_runnable_tool_is_forwarded_with_dry_run_forced_on(proxy: P.Proxy, upstream: Upstream) -> None:
    """The model asked for a real write. The server must only ever see a dry run."""
    sent: JsonObject = {"key": "core.basicInformation.shopName", "value": "X", "dryRun": False}
    proxy.handle(call_message(WRITE, sent))
    assert upstream.calls == [(WRITE, {**sent, "dryRun": True})]
    [entry] = logged(proxy)
    assert entry["arguments"] == sent
    assert entry["forwarded"] == {**sent, "dryRun": True}
    assert entry["executed"] is True and entry["dry_run_forced"] is True
    assert entry["classification"] == "dry_runnable"


@pytest.mark.parametrize("tool", [UNSAFE, UNCLASSIFIED])
def test_a_tool_without_a_safe_way_to_call_it_never_reaches_the_shop(
    proxy: P.Proxy, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    monkeypatch.setattr(P, "mcp_init", never("an unsafe call must not even open a session"))
    monkeypatch.setattr(P, "mcp_call", never(f"{tool} must not be executed"))
    [out] = proxy.handle(call_message(tool, {"url": "https://example.invalid/x.png"}))
    result = as_object(out["result"])
    assert result["isError"] is False
    assert "did not execute" in str(as_list(result["content"])[0])
    [entry] = logged(proxy)
    assert entry["executed"] is False and entry["forwarded"] is None and "response" not in entry


def test_a_read_only_tool_is_forwarded_as_sent(proxy: P.Proxy, upstream: Upstream) -> None:
    [out] = proxy.handle(call_message(READ, {"entity": "product", "id": "1"}))
    assert upstream.calls == [(READ, {"entity": "product", "id": "1"})]
    assert as_object(out["result"])["content"] == [{"type": "text", "text": '{"data": []}'}]
    assert logged(proxy)[0]["response"] == text_reply('{"data": []}')


def test_a_successful_enable_announces_the_changed_tool_list(proxy: P.Proxy, upstream: Upstream) -> None:
    out = proxy.handle(call_message(ENABLE, {"toolset": "entity"}))
    assert upstream.calls == [(ENABLE, {"toolset": "entity"})]
    assert [m.get("method") for m in out] == [None, P.LIST_CHANGED]


def test_a_failed_enable_announces_nothing(proxy: P.Proxy, upstream: Upstream) -> None:
    upstream.replies[ENABLE] = text_reply("Unknown toolset", is_error=True)
    out = proxy.handle(call_message(ENABLE, {"toolset": "nope"}))
    assert len(out) == 1
    assert as_object(out[0]["result"])["isError"] is True


def test_an_upstream_json_rpc_error_is_passed_on_as_one(proxy: P.Proxy, upstream: Upstream) -> None:
    upstream.replies[READ] = {"jsonrpc": "2.0", "id": 99, "error": {"code": -32602, "message": "bad entity"}}
    [out] = proxy.handle(call_message(READ, {}))
    assert out["error"] == {"code": -32602, "message": "bad entity"}


def test_a_transport_failure_is_an_error_reply_and_a_logged_error(
    proxy: P.Proxy, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    del upstream
    monkeypatch.setattr(P, "mcp_call", raiser(OSError("connection refused")))
    [out] = proxy.handle(call_message(READ, {}))
    assert as_object(out["error"])["code"] == -32603
    assert "connection refused" in str(logged(proxy)[0]["error"])


def test_a_failed_session_is_an_error_reply(proxy: P.Proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(P, "mcp_init", raiser(RuntimeError("no session id")))
    [out] = proxy.handle({"id": 1, "method": "tools/list"})
    assert "no session id" in str(as_object(out["error"])["message"])


def test_notifications_get_no_reply_and_unknown_methods_are_refused(proxy: P.Proxy) -> None:
    assert proxy.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) == []
    assert proxy.handle({"jsonrpc": "2.0", "id": 4, "result": {}}) == []
    assert proxy.handle({"id": 5, "method": "ping"}) == [P.reply(5, {})]
    [out] = proxy.handle({"id": 6, "method": "resources/list"})
    assert as_object(out["error"])["code"] == -32601


def test_serve_speaks_newline_delimited_json_rpc(proxy: P.Proxy, upstream: Upstream) -> None:
    del upstream
    incoming = io.StringIO('{"id": 1, "method": "ping"}\n\nnot json\n{"method": "notifications/initialized"}\n')
    outgoing = io.StringIO()
    proxy.serve(incoming, outgoing)
    lines = [as_object(cast(object, json.loads(line))) for line in outgoing.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert as_object(lines[1]["error"])["code"] == -32700
    assert len(lines) == 2


def test_the_store_proxy_uses_the_drivers_context_token() -> None:
    endpoint = P.build_endpoint("store", "2025-06-18", "tok-123")
    assert endpoint.name == "store"
    assert endpoint.auth_headers["sw-context-token"] == "tok-123"
    assert endpoint.protocol_version == "2025-06-18"
    assert P.build_endpoint("admin", "2024-11-05", None).name == "admin"


def test_main_serves_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO('{"id": 1, "method": "ping"}\n'))
    outgoing = io.StringIO()
    monkeypatch.setattr("sys.stdout", outgoing)
    assert P.main(["--log", str(tmp_path / "l.jsonl")]) == 0
    assert '"result": {}' in outgoing.getvalue()


# ---------------------------------------------------------------------------
# Reading a Claude Code transcript
# ---------------------------------------------------------------------------


def init_event(status: str = "connected") -> JsonObject:
    return {
        "type": "system",
        "subtype": "init",
        "model": "claude-haiku-5-5",
        "mcp_servers": [{"name": P.SERVER_NAME, "status": status}],
    }


def assistant(message_id: str, *blocks: JsonObject) -> JsonObject:
    return {"type": "assistant", "message": {"id": message_id, "content": list(blocks)}}


def use(use_id: str, tool: str, args: JsonObject | None = None) -> JsonObject:
    return {"type": "tool_use", "id": use_id, "name": f"{C.TOOL_PREFIX}{tool}", "input": args or {}}


def not_loaded(use_id: str, tool: str) -> JsonObject:
    text = f"<tool_use_error>Error: No such tool available: {C.TOOL_PREFIX}{tool}</tool_use_error>"
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": use_id, "is_error": True, "content": text}]},
    }


def result_event(subtype: str = "success", **over: object) -> JsonObject:
    return {
        "type": "result",
        "subtype": subtype,
        "is_error": subtype != "success",
        "duration_ms": 1500,
        "result": "done",
        "permission_denials": [],
        "modelUsage": {"claude-haiku-5-5": {"inputTokens": 10, "cacheReadInputTokens": 100, "outputTokens": 5}},
        **over,
    }


def stream(*events: JsonObject) -> list[str]:
    return [json.dumps(e) for e in events]


def test_a_turn_is_a_message_not_an_event() -> None:
    """Claude Code emits one event per content block; two calls in one message are one turn."""
    t = C.parse_stream(
        [
            "not json",
            *stream(
                init_event(),
                assistant("m1", use("a", SEARCH, {"query": "x"})),
                assistant("m1", use("b", SEARCH, {"query": "y"})),
                assistant("m2", {"type": "text", "text": "hm"}, use("c", READ), {"type": "tool_use", "name": "Bash"}),
                not_loaded("c", READ),
                result_event(),
            ),
        ]
    )
    assert t.turns == 2
    assert [(u.name, u.turn) for u in t.tool_uses] == [(SEARCH, 1), (SEARCH, 1), (READ, 2)]
    assert t.rejected == [READ]
    assert [u.id for u in t.reached] == ["a", "b"]
    assert t.foreign_tools == ["Bash"]
    assert t.mcp_status == "connected"
    assert t.final_text == "done"


def test_tokens_are_summed_over_every_model_the_run_used() -> None:
    t = C.Transcript(
        result={
            "modelUsage": {
                "a": {"inputTokens": 1, "cacheReadInputTokens": 2, "outputTokens": 3, "cacheCreationInputTokens": 4},
                "b": {"inputTokens": 10, "outputTokens": 30},
            }
        }
    )
    assert t.tokens == {"input": 11, "cached_input": 2, "output": 33, "cache_write": 4}


def test_tokens_fall_back_to_the_conversation_usage() -> None:
    t = C.Transcript(result={"usage": {"input_tokens": 7, "output_tokens": 2, "cache_read_input_tokens": 9}})
    assert t.tokens == {"input": 7, "cached_input": 9, "output": 2, "cache_write": 0}


def test_a_tool_result_given_as_blocks_is_read_as_text() -> None:
    block: JsonObject = {"content": [{"type": "text", "text": "No such tool available"}]}
    assert C.NOT_LOADED in C._text_of(block)


def test_logged_calls_are_matched_to_turns_by_name_and_arguments() -> None:
    reached = [
        C.ToolUse(id="1", name=READ, input={"id": "a"}, turn=2),
        C.ToolUse(id="2", name=READ, input={"id": "b"}, turn=3),
        C.ToolUse(id="3", name=SEARCH, input={}, turn=4),
    ]
    calls: list[JsonObject] = [
        {"tool": READ, "arguments": {"id": "b"}},
        {"tool": READ, "arguments": {"id": "zzz"}},  # same name, other args: the remaining one
        {"tool": "never-in-the-transcript", "arguments": {}},  # inherits the turn before it
    ]
    assert C.turns_for(calls, reached) == [3, 3, 3]


# ---------------------------------------------------------------------------
# Grading
# ---------------------------------------------------------------------------


def call_entry(
    seq: int, tool: str, args: JsonObject, response: McpResponse | None, executed: bool = True
) -> JsonObject:
    entry: JsonObject = {"event": "call", "seq": seq, "tool": tool, "arguments": args, "executed": executed}
    if response is not None:
        entry["response"] = cast(object, response)
    return entry


def view(result: FixtureResult) -> JsonObject:
    """A record as a plain map, so a test can assert on its optional keys."""
    return as_object(cast(object, result))


def search_reply(*names: str) -> McpResponse:
    payload = {"data": [{"tool": {"name": n, "description": "d"}, "score": 1.0} for n in names]}
    return text_reply(json.dumps({**payload, "_meta": {"totalCandidates": 9}}))


def transcript(*uses: tuple[str, JsonObject, int], subtype: str = "success", **result: object) -> C.Transcript:
    tool_uses = [C.ToolUse(id=str(i), name=n, input=a, turn=turn) for i, (n, a, turn) in enumerate(uses)]
    turns = max((turn for *_, turn in uses), default=1) + (0 if subtype == "error_max_turns" else 1)
    return C.Transcript(
        turns=turns, tool_uses=tool_uses, mcp_status="connected", result=result_event(subtype, **result)
    )


def test_the_expected_tool_reached_through_discovery_passes() -> None:
    entries: list[JsonObject] = [
        {"event": "tools_list", "tools": [{"name": SEARCH, "description": "d"}]},
        call_entry(1, SEARCH, {"query": "product"}, search_reply("other", READ)),
        call_entry(2, ENABLE, {"toolset": "entity"}, text_reply('{"toolset": {"name": "entity"}}')),
        {"event": "tools_list", "tools": [{"name": SEARCH, "description": "d" * 400}, {"name": READ}]},
        call_entry(3, READ, {"entity": "product", "id": "1"}, text_reply('{"data": {"id": "1"}}')),
        # After the answer: the runner would never have made it, so it does not count.
        call_entry(4, UNCLASSIFIED, {}, None, executed=False),
    ]
    t = transcript((SEARCH, {"query": "product"}, 1), (ENABLE, {"toolset": "entity"}, 2), (READ, {}, 3))
    r = view(C.grade(fixture(expected_toolset="entity"), entries, t, mcp_client.ADMIN))
    assert r["passed"] is True
    assert r["selected_tool"] == READ and r["first_try"] is True
    assert r["steps"] == 3
    assert r["search_rank"] == 2 and r["search_candidates"] == 9
    assert r["enabled_toolsets"] == ["entity"] and r["enabled_correct_toolset"] is True
    assert r["discovery_path"] == "mixed"
    assert [as_object(m)["tool"] for m in as_list(r["meta_calls"])] == [SEARCH, ENABLE]
    assert cast(int, r["surface_tokens"]) < cast(int, r["surface_tokens_peak"])
    assert as_object(r["tokens"])["cached_input"] == 100
    assert r["latency_s"] == 1.5
    assert r["not_loaded"] == []


def test_an_unsafe_tool_is_graded_on_selection_as_the_runner_grades_it() -> None:
    entries = [call_entry(1, UNSAFE, {"url": "x"}, None, executed=False)]
    r = view(C.grade(fixture(UNSAFE), entries, transcript((UNSAFE, {"url": "x"}, 1)), mcp_client.ADMIN))
    assert r["passed"] is True
    assert r["execution"] == "skipped_unsafe"
    assert as_object(as_list(r["attempted_tools"])[0]).get("executed") is False


def test_a_wrong_tool_fails_and_a_refused_right_one_keeps_its_reason() -> None:
    entries = [
        call_entry(1, "shopware-entity-search", {"entity": "product"}, text_reply('{"data": []}')),
        call_entry(2, READ, {"entity": "product"}, text_reply("Entity product not writable", is_error=True)),
    ]
    t = transcript(("shopware-entity-search", {"entity": "product"}, 1), (READ, {"entity": "product"}, 2))
    r = view(C.grade(fixture(), entries, t, mcp_client.ADMIN))
    assert r["passed"] is False
    assert r["first_tool_correct"] is False
    assert r["fail_reason"] not in (None, "wrong_tool", "no_tool_call")
    assert r["wrong_calls"] == 1


def test_a_negative_fixture_passes_by_answering_in_prose() -> None:
    entries = [call_entry(1, SEARCH, {"query": "weather"}, search_reply())]
    r = C.grade(fixture(None, expect_no_tool=True), entries, transcript((SEARCH, {}, 1)), mcp_client.ADMIN)
    assert r["passed"] is True and r.get("fail_reason") is None


FEEDBACK = "shopware-mcp-feedback"
CONTEXT = "shopware-store-api-context"


def test_a_feedback_report_that_nothing_fits_is_the_decline_as_in_the_runner() -> None:
    """eval.runner.is_answering: the runner passed this and grade() used to fail it."""
    report: JsonObject = {"category": "missing_capability", "goal": "the weather"}
    entries = [call_entry(1, FEEDBACK, report, text_reply('{"report": "r"}'))]
    r = view(C.grade(fixture(None, expect_no_tool=True), entries, transcript((FEEDBACK, report, 1)), mcp_client.ADMIN))
    assert r["passed"] is True and r.get("fail_reason") is None
    assert r.get("selected_tool") is None
    assert [as_object(m)["tool"] for m in as_list(r["meta_calls"])] == [FEEDBACK]


def test_a_feedback_report_of_another_kind_still_answers_a_negative_fixture() -> None:
    report: JsonObject = {"category": "error", "summary": "it broke"}
    entries = [call_entry(1, FEEDBACK, report, text_reply('{"report": "r"}'))]
    r = view(C.grade(fixture(None, expect_no_tool=True), entries, transcript((FEEDBACK, report, 1)), mcp_client.ADMIN))
    assert r["passed"] is False
    assert r["selected_tool"] == FEEDBACK


def test_an_allowed_read_before_declining_passes_as_in_the_runner() -> None:
    entries = [call_entry(1, CONTEXT, {}, text_reply('{"customer": null}'))]
    negative = fixture(None, expect_no_tool=True, allowed_reads=[CONTEXT])
    r = view(C.grade(negative, entries, transcript((CONTEXT, {}, 1)), mcp_client.STORE))
    assert r["passed"] is True and r.get("fail_reason") is None
    assert [as_object(m)["tool"] for m in as_list(r["meta_calls"])] == [CONTEXT]


def test_acting_after_an_allowed_read_still_fails() -> None:
    entries = [
        call_entry(1, CONTEXT, {}, text_reply('{"customer": null}')),
        call_entry(2, READ, {"entity": "product"}, text_reply('{"data": {}}')),
    ]
    negative = fixture(None, expect_no_tool=True, allowed_reads=[CONTEXT])
    r = view(C.grade(negative, entries, transcript((CONTEXT, {}, 1), (READ, {}, 2)), mcp_client.STORE))
    assert r["passed"] is False
    assert r["selected_tool"] == READ


def test_running_out_of_turns_without_an_answer_is_the_step_cap() -> None:
    entries = [call_entry(1, SEARCH, {}, search_reply())]
    t = transcript((SEARCH, {}, 1), subtype="error_max_turns")
    r = C.grade(fixture(None, expect_no_tool=True), entries, t, mcp_client.ADMIN)
    assert r["passed"] is False and r.get("fail_reason") == "step_cap"


def test_no_call_at_all_is_no_tool_call_and_unloaded_attempts_are_recorded() -> None:
    t = transcript()
    t.tool_uses = [C.ToolUse(id="x", name=READ, input={}, turn=1)]
    t.not_loaded = {"x"}
    r = C.grade(fixture(), [], t, mcp_client.ADMIN)
    assert r["passed"] is False and r.get("fail_reason") == "no_tool_call"
    assert r.get("not_loaded") == [READ]


@pytest.mark.parametrize(
    "t, message",
    [
        (C.Transcript(mcp_status="failed", result=result_event()), "did not connect"),
        (
            C.Transcript(mcp_status="connected", result=result_event(permission_denials=[{"tool_name": "x"}])),
            "permission layer",
        ),
        (C.Transcript(mcp_status="connected", result=result_event("error_during_execution")), "ended in error"),
    ],
)
def test_a_run_that_cannot_be_graded_is_an_error_not_a_failure(t: C.Transcript, message: str) -> None:
    with pytest.raises(C.ClaudeCodeError, match=message):
        C.grade(fixture(), [], t, mcp_client.ADMIN)


def test_a_failed_upstream_call_is_an_error_not_a_failure() -> None:
    entries: list[JsonObject] = [{"event": "call", "seq": 1, "tool": READ, "arguments": {}, "error": "OSError: down"}]
    with pytest.raises(C.ClaudeCodeError, match="down"):
        C.grade(fixture(), entries, transcript((READ, {}, 1)), mcp_client.ADMIN)


# ---------------------------------------------------------------------------
# The claude invocation
# ---------------------------------------------------------------------------


def test_the_command_allows_only_the_proxy_and_no_built_in_tools(tmp_path: Path) -> None:
    cmd = C.claude_command(
        "Do it.", model="haiku", config_path=tmp_path / "m.json", system_prompt_path=tmp_path / "s.txt", max_turns=4
    )
    assert cmd[:3] == ["claude", "-p", "Do it."]

    def value(flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    assert value("--tools") == ""
    assert value("--allowedTools") == f"mcp__{P.SERVER_NAME}"
    assert value("--mcp-config") == str(tmp_path / "m.json")
    assert "--strict-mcp-config" in cmd
    assert value("--setting-sources") == ""
    assert value("--max-turns") == "4"
    assert value("--output-format") == "stream-json" and "--verbose" in cmd
    assert value("--system-prompt-file") == str(tmp_path / "s.txt")
    bare = C.claude_command("x", model="m", config_path=tmp_path, system_prompt_path=None, max_turns=1)
    assert "--system-prompt-file" not in bare


def test_the_mcp_config_names_the_proxy_and_carries_no_credentials(tmp_path: Path) -> None:
    config = C.mcp_config(tmp_path / "log.jsonl", mcp_client.ADMIN)
    text = json.dumps(config)
    server = as_object(as_object(config["mcpServers"])[P.SERVER_NAME])
    args = [str(a) for a in as_list(server["args"])]
    assert args[:2] == ["-m", "eval.claude_code_proxy"]
    assert args[args.index("--log") + 1] == str(tmp_path / "log.jsonl")
    assert "--context-token" not in args
    assert as_object(server["env"]) == {"PYTHONPATH": str(mcp_client.BASE)}
    for secret in ("sw-secret-access-key", "sw-access-key"):
        assert secret not in text


def test_the_store_mcp_config_hands_over_the_drivers_cart_token(tmp_path: Path) -> None:
    store = mcp_client.store_endpoint(context_token="cart-tok")
    server = as_object(as_object(C.mcp_config(tmp_path / "l", store)["mcpServers"])[P.SERVER_NAME])
    args = [str(a) for a in as_list(server["args"])]
    assert args[args.index("--context-token") + 1] == "cart-tok"


# ---------------------------------------------------------------------------
# One fixture end to end, with `claude` faked
# ---------------------------------------------------------------------------


class FakeClaude:
    """Stands in for `subprocess.run(["claude", ...])`: writes the proxy log the
    proxy would have written and prints the transcript."""

    def __init__(self, events: list[JsonObject], entries: list[JsonObject], returncode: int = 0) -> None:
        self.events: list[JsonObject] = events
        self.entries: list[JsonObject] = entries
        self.returncode: int = returncode
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        config = as_object(cast(object, json.loads(Path(cmd[cmd.index("--mcp-config") + 1]).read_text())))
        args = [str(a) for a in as_list(as_object(as_object(config["mcpServers"])[P.SERVER_NAME])["args"])]
        log = Path(args[args.index("--log") + 1])
        log.write_text("".join(json.dumps(e) + "\n" for e in self.entries))
        out = "\n".join(stream(*self.events))
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=out, stderr="boom")


def context(tmp_path: Path, available: set[str] | None = None) -> C.RunContext:
    return C.RunContext(
        model="haiku",
        endpoint=mcp_client.ADMIN,
        system_prompt_path=None,
        run_dir=tmp_path / "run",
        default_max_steps=6,
        available_tools=available if available is not None else {READ},
        timeout_s=5,
        claude_bin="claude",
    )


def passing_claude() -> FakeClaude:
    return FakeClaude(
        [init_event(), assistant("m1", use("a", READ, {"id": "1"})), result_event()],
        [call_entry(1, READ, {"id": "1"}, text_reply('{"data": {"id": "1"}}'))],
    )


def test_a_fixture_runs_through_claude_and_is_graded_from_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = passing_claude()
    monkeypatch.setattr(C.subprocess, "run", fake)
    r = C.run_fixture(fixture(max_steps=3), context(tmp_path))
    assert r["passed"] is True and r.get("attempts") == 1
    assert fake.commands[0][fake.commands[0].index("--max-turns") + 1] == "3"
    assert (tmp_path / "run" / "f1" / "stream.jsonl").exists()
    assert C.calls_of(tmp_path / "run", "f1") == READ


def test_a_missing_tool_or_id_skips_the_fixture_without_running_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(C.subprocess, "run", never("a skipped fixture must not cost a claude run"))
    assert C.run_fixture(fixture("not-here"), context(tmp_path)).get("skipped") is True
    held = C.run_fixture(fixture(unresolved_placeholder="product_id"), context(tmp_path))
    assert held.get("skip_reason") == "lane could not resolve {product_id}"


def test_claude_without_a_result_is_an_errored_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C.subprocess, "run", FakeClaude([init_event()], [], returncode=1))
    r = C.run_fixture(fixture(), context(tmp_path))
    assert "without a result" in r.get("error", "") and "boom" in r.get("error", "")


def test_a_claude_that_hangs_is_an_errored_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C.subprocess, "run", raiser(subprocess.TimeoutExpired("claude", 5)))
    assert C.run_fixture(fixture(), context(tmp_path)).get("error")


def test_the_table_and_the_served_model_read_the_run_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(C.subprocess, "run", passing_claude())
    ran = C.run_fixture(fixture(), context(tmp_path))
    ran["not_loaded"] = [READ]
    skipped: FixtureResult = {**C.skipped_result(fixture("gone"), "discovery"), "id": "f2"}
    errored = C.error_result(fixture(), "discovery", RuntimeError("x"))
    errored["id"] = "f3"
    C.print_table([ran, skipped, errored], tmp_path / "run")
    out = capsys.readouterr().out
    assert "PASS  f1" in out and "SKIP  f2" in out and "ERROR f3" in out
    assert "not loaded yet: shopware-entity-read" in out
    assert C.served_model(tmp_path / "run", [skipped, ran]) == "claude-haiku-5-5"
    assert C.served_model(tmp_path / "run", [skipped]) is None


def test_served_model_skips_lines_that_are_not_json(tmp_path: Path) -> None:
    (tmp_path / "f1").mkdir()
    (tmp_path / "f1" / "stream.jsonl").write_text("garbage\n" + json.dumps(init_event()) + "\n")
    assert C.served_model(tmp_path, [C.error_result(fixture(), "discovery", RuntimeError())]) == "claude-haiku-5-5"


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------


def test_a_run_writes_a_report_in_the_runners_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(C, "BASE", tmp_path)
    monkeypatch.setattr(C, "SW_ACCESS_KEY", "k")
    monkeypatch.setattr(C, "SW_SECRET_ACCESS_KEY", "s")
    monkeypatch.setattr(
        C, "fetch_system_prompt", const(("the prompt", PromptInventory(names=[], chars={}, total_chars=10)))
    )
    monkeypatch.setattr(C, "probe_catalogue", const({READ}))
    monkeypatch.setattr(C, "resolve_lane_substitutions", const(dict[str, str]()))
    monkeypatch.setattr(C, "load_fixtures", const([fixture()]))
    monkeypatch.setattr(C.subprocess, "run", passing_claude())
    output = tmp_path / "report.json"
    assert C.main(["--model", "haiku", "--output", str(output)]) == 0
    report = as_object(cast(object, json.loads(output.read_text())))
    assert report["provider"] == "claude-code"
    assert report["model"] == "claude-haiku-5-5"
    block = as_object(as_object(report["modes"])["discovery"])
    assert block["passed"] == 1
    assert "_line" not in as_object(as_list(block["results"])[0])
    assert list((tmp_path / "results").glob("claude-code-*/system-prompt.txt"))
    assert "PASS  f1" in capsys.readouterr().out


def test_missing_credentials_stop_the_run_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(C, "SW_SC_ACCESS_KEY", "")
    assert C.main(["--endpoint", "store"]) == 1
    assert "SW_SC_ACCESS_KEY" in capsys.readouterr().err


def test_a_filter_matching_nothing_is_a_usage_error_and_a_crash_is_exit_3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(C, "SW_ACCESS_KEY", "k")
    monkeypatch.setattr(C, "SW_SECRET_ACCESS_KEY", "s")
    assert C.main(["--id", "no-such-fixture"]) == 1
    monkeypatch.setattr(C, "load_fixtures", raiser(KeyError("boom")))
    assert C.main([]) == 3
