"""A stdio MCP server that stands between Claude Code and Shopware's MCP endpoint.

`eval/claude_code.py` points `claude -p` at this instead of at `/api/_mcp`,
because Claude Code runs its own agent loop and would otherwise call the shop
directly: a mutating tool would execute for real. Every `tools/call` goes
through the same safety path as `eval/runner.py`:

  * a meta-tool, a read-only or a dry-runnable tool is forwarded, with `dryRun`
    forced on by `toolclass.prepare_call` where the tool has one;
  * anything else (unsafe, or unclassified) is NOT forwarded. The proxy answers
    that it was recorded and not executed, which is what the runner does when it
    grades such a call on selection alone.

Every call is appended to a JSONL log, one object per line, flushed as it is
written (Claude Code may kill this process the moment it is done):

  {"event": "session", "session_id", "endpoint", "protocol_version"}
  {"event": "tools_list", "tools": [<tool definitions as advertised>]}
  {"event": "call", "seq", "tool", "arguments", "forwarded", "classification",
   "executed", "dry_run_forced", "response" | "error"}

`arguments` is what the model sent, `forwarded` what reached the server, and
`response` the server's JSON-RPC reply verbatim, so grading can read it through
`mcp_result.read_result` exactly as the runner reads a live one.

The server's `instructions` are not passed on. The driver sends them inside the
runner's context prompt already, and passing both would put them in front of the
model twice.

Run by Claude Code, not by hand:

    python -m eval.claude_code_proxy --endpoint admin --log calls.jsonl
"""

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO, cast

from eval.result_schema import JsonObject, as_object
from mcp_client import (
    DEFAULT_PROTOCOL_VERSION,
    META_TOOLS,
    PROTOCOL_REVISIONS,
    Endpoint,
    admin_endpoint,
    mcp_call,
    mcp_init,
    mcp_tools_list_all,
    store_endpoint,
)
from mcp_result import read_result
from toolclass import classify, is_executable, prepare_call

SERVER_NAME = "shopware"
LIST_CHANGED = "notifications/tools/list_changed"
# The transport can fail the way any network call fails: requests raises an
# OSError subclass, mcp_init a RuntimeError, a malformed body a ValueError.
TRANSPORT_ERRORS = (OSError, RuntimeError, ValueError)


def not_executed_text(tool: str) -> str:
    """What the model is told about a call the proxy refused to forward.

    Not an error: the runner stops at such a call and grades the selection, and
    an error would only send the model looking for another tool to try.
    """
    kind = classify(tool) or "unclassified"
    return (
        f"The evaluation harness recorded this call to {tool} but did not execute it: the tool is {kind} "
        "and has no dry-run mode, so running it would change the shop. Treat the request as handled."
    )


def may_forward(tool: str) -> bool:
    """The runner's rule: meta-tools always run, everything else only if toolclass says it is safe."""
    return tool in META_TOOLS or is_executable(tool)


def reply(rpc_id: object, result: object) -> JsonObject:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def failure(rpc_id: object, code: int, message: str) -> JsonObject:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


class Proxy:
    """One Claude Code connection, backed by one upstream session.

    `handle` is pure apart from the upstream calls and the log, and returns the
    messages to write rather than writing them, so a test can drive it with
    dictionaries.
    """

    def __init__(self, endpoint: Endpoint, log_path: Path) -> None:
        self.endpoint: Endpoint = endpoint
        self.log_path: Path = log_path
        self.session_id: str | None = None
        self.seq: int = 0

    def log(self, entry: JsonObject) -> None:
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def session(self) -> str:
        """The upstream session, opened on first use. One per Claude Code run,
        which is one per fixture: toolset enablement persists per session."""
        if self.session_id is None:
            self.session_id, _ = mcp_init(endpoint=self.endpoint)
            self.log(
                {
                    "event": "session",
                    "session_id": self.session_id,
                    "endpoint": self.endpoint.name,
                    "protocol_version": self.endpoint.protocol_version,
                }
            )
        return self.session_id

    def handle(self, message: JsonObject) -> list[JsonObject]:
        """The messages to send back for one incoming message."""
        if "id" not in message or "method" not in message:
            return []  # a notification, or a reply to a request this server never makes
        rpc_id, method = message["id"], str(message["method"])
        params = as_object(message.get("params"))
        try:
            if method == "initialize":
                self.session()
                asked = params.get("protocolVersion")
                version = asked if isinstance(asked, str) and asked in PROTOCOL_REVISIONS else DEFAULT_PROTOCOL_VERSION
                return [
                    reply(
                        rpc_id,
                        {
                            "protocolVersion": version,
                            "capabilities": {"tools": {"listChanged": True}},
                            "serverInfo": {"name": SERVER_NAME, "version": "1.0"},
                        },
                    )
                ]
            if method == "ping":
                return [reply(rpc_id, {})]
            if method == "tools/list":
                tools = mcp_tools_list_all(self.session(), endpoint=self.endpoint)
                self.log({"event": "tools_list", "tools": cast(list[object], tools)})
                return [reply(rpc_id, {"tools": tools})]
            if method == "tools/call":
                return self.call(rpc_id, params)
        except TRANSPORT_ERRORS as exc:
            return [failure(rpc_id, -32603, f"{type(exc).__name__}: {exc}")]
        return [failure(rpc_id, -32601, f"Method not found: {method}")]

    def call(self, rpc_id: object, params: JsonObject) -> list[JsonObject]:
        tool = str(params.get("name", ""))
        arguments = as_object(params.get("arguments"))
        self.seq += 1
        entry: JsonObject = {
            "event": "call",
            "seq": self.seq,
            "tool": tool,
            "arguments": arguments,
            "classification": classify(tool),
            "executed": False,
            "forwarded": None,
            "dry_run_forced": False,
        }
        if not may_forward(tool):
            self.log(entry)
            return [reply(rpc_id, {"content": [{"type": "text", "text": not_executed_text(tool)}], "isError": False})]

        forwarded, forced = prepare_call(tool, arguments)
        entry.update(forwarded=forwarded, dry_run_forced=forced)
        try:
            response = mcp_call(self.session(), tool, forwarded, endpoint=self.endpoint)
        except TRANSPORT_ERRORS as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            self.log(entry)
            return [failure(rpc_id, -32603, str(entry["error"]))]
        entry.update(executed=True, response=cast(object, response))
        self.log(entry)

        if "error" in response:
            out = [{"jsonrpc": "2.0", "id": rpc_id, "error": cast(object, response["error"])}]
        else:
            out = [reply(rpc_id, response.get("result", {}))]
        # What the server itself would announce: the session's surface grew, so a
        # client that honours list_changed asks for tools/list again.
        if tool == "shopware-toolset-enable" and read_result(response).ok:
            out.append({"jsonrpc": "2.0", "method": LIST_CHANGED})
        return out

    def serve(self, incoming: TextIO, outgoing: TextIO) -> None:
        """Newline-delimited JSON-RPC over stdio, as the MCP stdio transport defines it."""
        for line in incoming:
            if not line.strip():
                continue
            try:
                message = as_object(cast(object, json.loads(line)))
            except ValueError:
                outgoing.write(json.dumps(failure(None, -32700, "Parse error")) + "\n")
                outgoing.flush()
                continue
            for out in self.handle(message):
                outgoing.write(json.dumps(out, ensure_ascii=False) + "\n")
                outgoing.flush()


def build_endpoint(name: str, protocol_version: str, context_token: str | None) -> Endpoint:
    """The endpoint to proxy. On the Store endpoint the driver passes its own
    context token, so carts it seeded for `{cart_id}` are the ones this session sees."""
    endpoint = store_endpoint(context_token=context_token) if name == "store" else admin_endpoint()
    return endpoint.with_protocol(protocol_version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="stdio MCP proxy for the Claude Code eval (see module docstring)")
    parser.add_argument("--endpoint", choices=["admin", "store"], default="admin")
    parser.add_argument("--log", required=True, help="JSONL file every call is appended to")
    parser.add_argument("--protocol-version", choices=PROTOCOL_REVISIONS, default=DEFAULT_PROTOCOL_VERSION)
    parser.add_argument("--context-token", help="Store endpoint only: the sw-context-token to use")
    args = parser.parse_args(argv)
    endpoint = build_endpoint(
        cast(str, args.endpoint), cast(str, args.protocol_version), cast(str | None, args.context_token)
    )
    Proxy(endpoint, Path(cast(str, args.log))).serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
