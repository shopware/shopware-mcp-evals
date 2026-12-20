#!/usr/bin/env python3
"""
Shared MCP HTTP helpers for the Shopware MCP servers.

Two endpoints, same discovery machinery:
  - ADMIN (/api/_mcp)      auth: integration access key + secret
  - STORE (/store-api/_mcp) auth: sales-channel access key + context token

Used by eval/run.py, eval/snapshot_tools.py, and functional/run.py. Speaks
JSON-RPC 2.0 over HTTP
POST, tracking the Mcp-Session-Id header. Every function takes an optional
`endpoint` (default ADMIN) so existing admin call sites are unchanged.

MCP Server v2 notes:
  - tools/list returns only the advertised surface (meta-tools + toolsets
    enabled for this session) and is cursor-paginated.
  - shopware-toolset-enable grows the advertised surface per session.
  - Deferred tools stay callable directly; the allowlist is the call boundary.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import quote

import requests

import env_file
import ucp
from eval.result_schema import JsonObject, McpResponse, PromptInventory, ToolDef, Toolset
from mcp_result import read_result
from ownership import owner_of

# The MCP endpoint throttles bursts (HTTP 429). Retry a bounded number of times,
# honoring the server's advertised wait, so a functional run pacing ~100 calls
# does not fail on transient throttling.
THROTTLE_MAX_RETRIES = 5
THROTTLE_MAX_WAIT_S = 20.0

BASE = Path(__file__).resolve().parent

# Connect-time toolset selection (shopware/shopware#20509). The query parameter
# name and the "all" keyword mirror McpRequestedToolsetResolver::QUERY_PARAMETER
# and McpToolsetRegistry::ALL_TOOLSETS; upstream spells the wildcard out rather
# than using "*" so it survives clients that escape wildcards.
QUERY_PARAMETER = "toolsets"
ALL_TOOLSETS = "all"

# The handshake-era protocol revisions mcp/sdk 0.8 serves
# (`Mcp\Schema\Enum\ProtocolVersion`), oldest first. They are ISO dates, so
# string comparison orders them. The stateless 2026-07-28 revision is not here on
# purpose: it has no initialize and no session, so an `Endpoint` cannot open a
# session on it. Its requests go through `mcp_stateless` instead.
PROTOCOL_REVISIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

# What every session asks for unless told otherwise: the newest handshake
# revision, the one a current client negotiates. From 2025-06-18 the server adds
# `structuredContent` and `resource_link` blocks (`McpToolResultRenderer`) next to
# the same text. The gates were first measured on 2024-11-05; a paired run on
# trunk 7a96f6086ec (2026-10-20) read 99% on both, core 100% on both, which is
# what moved the default (docs/plans/protocol-eras.md, Phase 6).
DEFAULT_PROTOCOL_VERSION = "2025-11-25"

# The Streamable HTTP transport of 2025-06-18 requires `MCP-Protocol-Version` on
# every request after initialize; a server that gets none must assume 2025-03-26.
PROTOCOL_HEADER = "MCP-Protocol-Version"
PROTOCOL_HEADER_SINCE = "2025-06-18"

# Meta-tools of the v2 discovery layer. Always advertised on both endpoints.
META_TOOLS = {
    "shopware-tool-search",
    "shopware-toolsets-list",
    "shopware-toolset-enable",
}

# The default advertised surface. Every non-meta tool is deferred, so a fresh
# session sees only the meta-tools — the model must discover and enable
# everything else. Same on the admin and Store API endpoints.
DEFAULT_SURFACE = set(META_TOOLS)

# Tools a build may publish next to the meta-tools while belonging to no toolset.
# Owned by the suite rather than read off the server, so a tool registered
# without a toolset still fails the default-surface checks. Optional on purpose:
# `shopware-mcp-feedback` arrived with shopware/shopware#23707, the rebuilt
# integration/mcp-iteration-5 leaves it out, and
# `shopware.mcp.feedback_tool_enabled: false` removes it, so the checks expect
# only the part of this set the server actually reaches.
DEFAULT_PUBLISHED_TOOLS: frozenset[str] = frozenset({"shopware-mcp-feedback"})


def load_env() -> None:
    env_file.load_env(BASE)


load_env()

SW_BASE_URL = os.environ.get("SW_BASE_URL", "http://localhost:8000").rstrip("/")
SW_ACCESS_KEY = os.environ.get("SW_ACCESS_KEY", "")
SW_SECRET_ACCESS_KEY = os.environ.get("SW_SECRET_ACCESS_KEY", "")
# Sales-channel access key for the Store API endpoint (sw-access-key there is a
# sales-channel key, not an integration key).
SW_SC_ACCESS_KEY = os.environ.get("SW_SC_ACCESS_KEY", "")


class BearerSource(Protocol):
    """Where an endpoint authenticated over OAuth gets its Authorization header.

    Asked on every request rather than once, because an access token expires
    during a run and the source refreshes it (`eval/oauth_login.BearerToken`).
    """

    def headers(self) -> dict[str, str]: ...


class Endpoint:
    """An MCP HTTP endpoint: its URL plus the base auth headers to send.

    `base_url` is a parameter rather than a read of the module-level
    SW_BASE_URL so an endpoint can be built for a server this process was not
    configured for — a test against a local fake, or two instances in one run.
    It defaults to the configured value, which is what every real caller wants.

    `toolsets` pins toolsets at CONNECT time (shopware/shopware#20509):
    `/api/_mcp?toolsets=order,media`, or `ALL_TOOLSETS` for the whole catalogue.
    It belongs on the URL rather than on a call because that is the only place
    it can work — a client reads `tools/list` once per connection and never
    again, so `shopware-toolset-enable` always arrives too late for it. Both
    endpoints honour it: `McpRequestedToolsetResolver` is injected into the
    admin and the store_api list-request handlers alike.

    Visibility only. The per-principal allowlist and per-tool ACL still apply,
    so a pinned toolset cannot widen what a caller may reach.

    `protocol_version` is the revision `mcp_init` asks for. It lives here rather
    than on the call for the same reason as `toolsets`: it is fixed for the
    lifetime of a connection, and a clone with another one must keep the
    credentials (see `with_toolsets`).

    `bearer` replaces the access key with an OAuth token (`with_bearer`). The
    clones keep it, so every session of a run uses the same token and refreshes
    it in one place.

    `signs` lets the UCP hook sign this endpoint's requests (ucp.signed_headers,
    which signs only requests carrying `UCP-Agent`). `unsigned()` turns it off for
    an agent that deliberately does not prove who it is; the clones keep it.
    """

    def __init__(
        self,
        name: str,
        path: str,
        auth_headers: dict[str, str],
        base_url: str | None = None,
        toolsets: str | Sequence[str] | None = None,
        protocol_version: str = DEFAULT_PROTOCOL_VERSION,
    ):
        if protocol_version not in PROTOCOL_REVISIONS:
            raise ValueError(f"unknown protocol revision {protocol_version!r}; known: {', '.join(PROTOCOL_REVISIONS)}")
        self.protocol_version: str = protocol_version
        self.name: str = name
        self.path: str = path
        self.base_url: str = (base_url or SW_BASE_URL).rstrip("/")
        # A bare string is one name, not a sequence of one-character names.
        # `str` satisfies `Sequence[str]`, so `toolsets=ALL_TOOLSETS` — the most
        # natural way to ask for the whole catalogue — type-checks and then
        # tuple()s into ('a', 'l', 'l'). The URL comes out as `?toolsets=a,l,l`,
        # every name is unknown, unknown names are ignored by design, and the
        # caller silently gets the bare default surface it was trying to widen.
        self.toolsets: tuple[str, ...] = (toolsets,) if isinstance(toolsets, str) else tuple(toolsets or ())
        # quote() rather than manual interpolation: a toolset name is server
        # data, and one containing a `&` would otherwise forge a second
        # parameter. The server splits on a literal comma, so the separator
        # stays unencoded and only the names are quoted.
        query = (
            f"?{QUERY_PARAMETER}=" + ",".join(quote(name, safe="") for name in self.toolsets) if self.toolsets else ""
        )
        self.url: str = f"{self.base_url}{path}{query}"
        self.auth_headers: dict[str, str] = {"Content-Type": "application/json", **auth_headers}
        self.bearer: BearerSource | None = None
        self.signs: bool = True

    def with_toolsets(self, *names: str) -> "Endpoint":
        """The same endpoint and credentials, with these toolsets pinned on the URL.

        Carries the headers over verbatim rather than rebuilding them, which
        matters on the Store endpoint: `store_endpoint()` mints a fresh
        `sw-context-token` per call, so rebuilding would hand back an endpoint
        pointing at a different cart.
        """
        clone = Endpoint(self.name, self.path, {}, self.base_url, names, self.protocol_version)
        clone.auth_headers = dict(self.auth_headers)
        clone.bearer = self.bearer
        clone.signs = self.signs
        return clone

    def with_protocol(self, version: str) -> "Endpoint":
        """The same endpoint, credentials and pinned toolsets, negotiating `version`."""
        clone = Endpoint(self.name, self.path, {}, self.base_url, self.toolsets, version)
        clone.auth_headers = dict(self.auth_headers)
        clone.bearer = self.bearer
        clone.signs = self.signs
        return clone

    def with_context_token(self, token: str) -> "Endpoint":
        """The same endpoint, sending `token` as `sw-context-token`.

        For a Store session that must run as a known shopper, a logged-in
        customer's token in particular. Every other header stays as it was.
        """
        clone = self.with_protocol(self.protocol_version)
        clone.auth_headers["sw-context-token"] = token
        return clone

    def unsigned(self) -> "Endpoint":
        """The same endpoint, sending no request signature."""
        clone = self.with_protocol(self.protocol_version)
        clone.signs = False
        return clone

    def with_bearer(self, bearer: BearerSource) -> "Endpoint":
        """The same endpoint, authenticated with an OAuth token instead of an access key.

        The key headers are dropped rather than sent alongside: a request that
        carries both would leave open which of the two the server accepted.
        """
        clone = self.with_protocol(self.protocol_version)
        clone.auth_headers = {
            k: v for k, v in self.auth_headers.items() if k not in ("sw-access-key", "sw-secret-access-key")
        }
        clone.bearer = bearer
        return clone

    def request_headers(self) -> dict[str, str]:
        """The auth headers for one request, with a current token when there is one."""
        if self.bearer is None:
            return dict(self.auth_headers)
        return {**self.auth_headers, **self.bearer.headers()}

    def session_headers(self, session_id: str) -> dict[str, str]:
        """What every request after initialize carries besides the auth headers."""
        headers = {"Mcp-Session-Id": session_id}
        if self.protocol_version >= PROTOCOL_HEADER_SINCE:
            headers[PROTOCOL_HEADER] = self.protocol_version
        return headers


def admin_endpoint(
    access_key: str | None = None,
    secret_access_key: str | None = None,
    base_url: str | None = None,
    toolsets: str | Sequence[str] | None = None,
) -> Endpoint:
    """Build an admin endpoint, defaulting to the process configuration."""
    return Endpoint(
        "admin",
        "/api/_mcp",
        {
            "sw-access-key": access_key if access_key is not None else SW_ACCESS_KEY,
            "sw-secret-access-key": secret_access_key if secret_access_key is not None else SW_SECRET_ACCESS_KEY,
        },
        base_url,
        toolsets,
    )


def store_endpoint(
    access_key: str | None = None,
    context_token: str | None = None,
    base_url: str | None = None,
    profile_uri: str | None = None,
    toolsets: str | Sequence[str] | None = None,
) -> Endpoint:
    """Build a Store API endpoint, defaulting to the process configuration.

    The context token is generated per endpoint rather than per request so
    cart/checkout state persists across calls — the server would otherwise issue
    a fresh one each time. Pass one explicitly to resume a known cart, or to keep
    a test deterministic.
    """
    return Endpoint(
        "store",
        "/store-api/_mcp",
        {
            "sw-access-key": access_key if access_key is not None else SW_SC_ACCESS_KEY,
            "sw-context-token": context_token or secrets.token_hex(16),
            # UCP-specific, and deliberately the only UCP reference in this
            # module — see ucp.py for why it is isolated.
            "UCP-Agent": ucp.agent_header(base_url or SW_BASE_URL, profile_uri),
        },
        base_url,
        toolsets,
    )


# The process-wide defaults every entry point uses. Built here rather than lazily
# because the Store token must be stable for the lifetime of the run: two
# `store_endpoint()` calls produce two carts, and a runner that rebuilt its
# endpoint mid-run would silently lose the one it had been filling.
ADMIN = admin_endpoint()
STORE = store_endpoint()

# Backwards-compatible admin aliases (referenced by older call sites).
MCP_URL = ADMIN.url
AUTH_HEADERS = ADMIN.auth_headers


def _as_object(value: object) -> JsonObject:
    """A decoded JSON value as a string-keyed map, or {} if it was not one.

    `isinstance(x, dict)` on an `object` narrows to `dict[Unknown, Unknown]`, so
    narrowing alone left every subsequent `.get` unknown. This states the key and
    value types once, at the single point where the shape is checked.
    """
    return cast(JsonObject, value) if isinstance(value, dict) else {}


class HttpReply(Protocol):
    """The four things this module reads off an HTTP response.

    Narrower than requests.Response on purpose: the reply-parsing helpers below
    are pure, and the tests drive them with a hand-built stand-in rather than
    faking a whole requests object. This is the contract that stand-in has to
    meet, stated once.
    """

    # Read-only properties, not attributes: requests.Response exposes all three
    # as properties, and a Protocol declaring them writable would exclude it.
    @property
    def status_code(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    def json(self) -> object: ...


def _json_body(resp: HttpReply) -> object:
    """The decoded body, as `object`.

    `requests` types `.json()` as `Any`, and an Any spreads: every reader that
    touched it inherited it, which is how a module whose whole job is digging
    through untrusted JSON ended up with no type information at all. Casting to
    `object` once, here, means the digging has to narrow explicitly — and the
    isinstance checks this module already had stop being decorative.
    """
    return resp.json()


def _throttle_wait(resp: HttpReply) -> float:
    """Seconds to wait before retrying a 429, from Retry-After or the server's
    'throttled for N seconds' hint, capped so a run can never stall for long."""
    retry_after = resp.headers.get("Retry-After", "")
    if retry_after.isdigit():
        return min(float(retry_after), THROTTLE_MAX_WAIT_S)
    try:
        error = _as_object(_as_object(_json_body(resp)).get("error"))
        message = error.get("message", "")
        match = re.search(r"(\d+)\s*second", str(message))
        if match:
            return min(float(match.group(1)), THROTTLE_MAX_WAIT_S)
    except (ValueError, TypeError):
        pass
    return 5.0


def _post(
    endpoint: Endpoint, headers: dict[str, str], body: Mapping[str, object], timeout: float, stream: bool = False
) -> requests.Response:
    """POST one JSON-RPC body, signed by the UCP hook when it signs this request.

    A signed request goes out as the exact bytes its Content-Digest covers, so it
    is serialised here rather than by requests. Everything else keeps `json=`,
    which is what the test fakes read, and `stream` is passed only when asked
    for, so a fake needs to know about it only where a stream is read.

    The ignores are about requests' stub, not about this body. `JsonType` there is
    a closed recursive union that does not admit a dict whose values are typed
    `object`, which every decoded-JSON map here is.
    """
    data = json.dumps(body).encode()
    signed = endpoint.signs and ucp.signed_headers("POST", endpoint.url, headers, data)
    if signed and stream:
        return requests.post(endpoint.url, headers=signed, data=data, timeout=timeout, stream=True)
    if signed:
        return requests.post(endpoint.url, headers=signed, data=data, timeout=timeout)
    if stream:
        return requests.post(endpoint.url, headers=headers, json=body, timeout=timeout, stream=True)  # pyright: ignore[reportArgumentType]
    return requests.post(endpoint.url, headers=headers, json=body, timeout=timeout)  # pyright: ignore[reportArgumentType]


def _rpc(
    method: str,
    params: JsonObject,
    session_id: str | None = None,
    rpc_id: int = 1,
    endpoint: Endpoint = ADMIN,
) -> requests.Response:
    headers = endpoint.request_headers()
    # Streamable HTTP requires the client to accept both reply shapes; the server
    # answers application/json for a lone response and text/event-stream when it
    # also has to push a notification (e.g. tools/list_changed after an enable).
    headers["Accept"] = "application/json, text/event-stream"
    if session_id is not None:
        headers.update(endpoint.session_headers(session_id))
    body = {"jsonrpc": "2.0", "method": method, "params": params, "id": rpc_id}
    resp: requests.Response | None = None
    for attempt in range(THROTTLE_MAX_RETRIES + 1):
        resp = _post(endpoint, headers, body, timeout=30)
        if resp.status_code == 429 and attempt < THROTTLE_MAX_RETRIES:
            time.sleep(_throttle_wait(resp))
            continue
        break
    # range(THROTTLE_MAX_RETRIES + 1) is never empty, so the loop always assigns
    # resp at least once; the assert states that invariant for the type checker.
    assert resp is not None
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        # requests' message is the status and the URL. The server's reason is in
        # the body, and it is the part that says what happened: a session the
        # server no longer knows reads exactly like a missing route without it.
        detail = _error_detail(resp)
        if not detail:
            raise
        raise requests.HTTPError(f"{exc}: {detail}", response=resp) from exc
    return resp


def _error_detail(resp: HttpReply) -> str:
    """The JSON-RPC error message of a refused request, else the start of its
    body. Empty when there is nothing to add."""
    try:
        message = _as_object(_as_object(_json_body(resp)).get("error")).get("message")
    except ValueError:
        message = None
    if isinstance(message, str) and message:
        return message
    return " ".join(resp.text.split())[:200]


def _parse_sse(text: str) -> list[McpResponse]:
    """Parse an SSE body into its JSON-RPC messages (the `data:` payloads)."""
    messages: list[McpResponse] = []
    data: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data.append(line[len("data:") :].lstrip())
        elif not line and data:  # a blank line terminates an event
            try:
                messages.append(cast(McpResponse, json.loads("\n".join(data))))
            except ValueError:
                pass
            data = []
    if data:  # trailing event with no terminating blank line
        try:
            messages.append(cast(McpResponse, json.loads("\n".join(data))))
        except ValueError:
            pass
    return messages


def _pick(messages: list[McpResponse], rpc_id: int) -> McpResponse:
    """Return the JSON-RPC response whose id matches rpc_id; server-initiated
    notifications (which carry no id) are ignored. {} if none match."""
    for msg in messages:
        if msg.get("id") == rpc_id:
            return msg
    return {}


def _response(resp: HttpReply, rpc_id: int) -> McpResponse:
    """Extract the JSON-RPC response from an MCP reply, handling both Content-Types
    the Streamable HTTP transport allows: a single JSON object (application/json)
    or an SSE stream (text/event-stream) carrying the response plus any server
    notifications such as tools/list_changed. A top-level JSON array is tolerated
    defensively (a spec-removed batch shape)."""
    if "text/event-stream" in resp.headers.get("Content-Type", ""):
        return _pick(_parse_sse(resp.text), rpc_id)
    payload = _json_body(resp)
    if isinstance(payload, list):
        return _pick(cast(list[McpResponse], payload), rpc_id)
    return cast(McpResponse, cast(object, _as_object(payload)))


def _rpc_json(
    method: str,
    params: JsonObject,
    session_id: str | None = None,
    rpc_id: int = 1,
    endpoint: Endpoint = ADMIN,
) -> McpResponse:
    """_rpc plus response extraction (single JSON object or SSE stream)."""
    return _response(_rpc(method, params, session_id, rpc_id, endpoint), rpc_id)


def mcp_init(endpoint: Endpoint = ADMIN) -> tuple[str, str]:
    """Initialize MCP session. Returns (session_id, server_instructions).

    Raises when the server negotiates a revision other than the one asked for. A
    silent downgrade would make every per-revision check measure the wrong
    revision while reporting the right one.
    """
    resp = _rpc(
        "initialize",
        {
            # A handshake-era revision on purpose (PROTOCOL_REVISIONS). Everything
            # here is scoped by Mcp-Session-Id — toolset enablement persists per
            # session, and discovery-mode eval opens a fresh one per fixture.
            # A server serving the stateless 2026-07-28 revision as well
            # (`shopware.mcp.protocol_era: auto`) still answers a handshake
            # revision with a session. One that served only the stateless
            # revision would show up here first, as the error below.
            "protocolVersion": endpoint.protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "mcp-eval", "version": "2.0"},
        },
        endpoint=endpoint,
    )
    session_id = resp.headers.get("Mcp-Session-Id", "")
    if not session_id:
        raise RuntimeError(
            "No Mcp-Session-Id in response headers. The server answered initialize without a session; "
            "if it now serves only the stateless 2026-07-28 revision, per-session toolset enablement "
            "no longer works and this suite has to change with it."
        )
    result = _as_object(_response(resp, 1).get("result"))
    # A reply without protocolVersion is refused like a mismatch: the spec
    # requires it, and without it nothing confirms the revision this session's
    # checks are filed under.
    negotiated = result.get("protocolVersion")
    if negotiated != endpoint.protocol_version:
        said = f"it negotiated {negotiated}" if negotiated is not None else "its reply named no protocolVersion"
        raise RuntimeError(
            f"Asked the {endpoint.name} endpoint for protocol {endpoint.protocol_version}, "
            f"{said}. Every check of this session would report a revision nobody confirmed."
        )
    instructions = result.get("instructions", "")
    return session_id, instructions if isinstance(instructions, str) else ""


def mcp_close(session_id: str, endpoint: Endpoint = ADMIN) -> int:
    """End a session with `DELETE`, as the Streamable HTTP transport defines it.
    Returns the HTTP status rather than raising: what a refused close looks like
    is the caller's question, not a transport failure."""
    headers = {**endpoint.request_headers(), **endpoint.session_headers(session_id)}
    signed = endpoint.signs and ucp.signed_headers("DELETE", endpoint.url, headers, None)
    return requests.delete(endpoint.url, headers=signed or headers, timeout=30).status_code


STATELESS_REVISION = "2026-07-28"

# The 2026-07-28 wire format (SEP-2575, SEP-2243), as mcp/sdk 0.9 enforces it:
# every request carries its revision and the client's capabilities in
# `params._meta`, and repeats its method, and its subject where it has one, in
# headers an intermediary can route on without reading the body.
META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
METHOD_HEADER = "Mcp-Method"
NAME_HEADER = "Mcp-Name"

# The member of `params` each method names its subject with (`McpHeader::nameFor`).
_SUBJECT = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


def header_value(value: str) -> str:
    """`value` as a header can carry it: unchanged when it is printable ASCII
    without surrounding whitespace, else wrapped as `=?base64?...?=`."""
    wrapped = value.startswith("=?base64?") and value.endswith("?=")
    if value == value.strip() and not wrapped and re.fullmatch(r"[\x20-\x7e]*", value):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


def stateless_request(method: str, params: JsonObject, rpc_id: int = 1) -> tuple[dict[str, str], JsonObject]:
    """The headers and body of one request on the stateless revision.

    No session header and no `initialize` before it: the request alone says
    who is asking, in which revision and with which capabilities. An empty
    capabilities object is a client that declares none, which the spec allows.
    """
    headers = {
        "Accept": "application/json, text/event-stream",
        PROTOCOL_HEADER: STATELESS_REVISION,
        METHOD_HEADER: method,
    }
    subject = params.get(_SUBJECT.get(method, ""))
    if isinstance(subject, str):
        headers[NAME_HEADER] = header_value(subject)
    meta: JsonObject = {
        META_PROTOCOL_VERSION: STATELESS_REVISION,
        META_CLIENT_CAPABILITIES: {},
        META_CLIENT_INFO: {"name": "mcp-eval", "version": "2.0"},
    }
    body: JsonObject = {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": {**params, "_meta": meta}}
    return headers, body


class StatelessReply:
    """What one stateless request got back: the status, the JSON-RPC message
    and the session id, if the server minted one it should not have."""

    def __init__(self, status: int, message: McpResponse, session_id: str | None) -> None:
        self.status: int = status
        self.message: McpResponse = message
        self.session_id: str | None = session_id

    @property
    def result(self) -> JsonObject:
        return _as_object(self.message.get("result"))

    @property
    def error(self) -> JsonObject:
        return _as_object(self.message.get("error"))


def mcp_stateless(method: str, params: JsonObject | None = None, endpoint: Endpoint = ADMIN) -> StatelessReply:
    """One request on the stateless revision. Never raises on an HTTP error:
    refusals are what several checks read, so the status is part of the reply."""
    params = params or {}
    if method == "tools/call":
        params = {
            **params,
            "arguments": _with_ucp_meta(str(params.get("name", "")), _as_object(params.get("arguments")), endpoint),
        }
    headers, body = stateless_request(method, params)
    headers = {**endpoint.request_headers(), **headers}
    resp: requests.Response | None = None
    for attempt in range(THROTTLE_MAX_RETRIES + 1):
        resp = _post(endpoint, headers, body, timeout=60)
        if resp.status_code == 429 and attempt < THROTTLE_MAX_RETRIES:
            time.sleep(_throttle_wait(resp))
            continue
        break
    assert resp is not None
    try:
        message = _response(resp, 1)
    except ValueError:
        message = cast(McpResponse, cast(object, {"error": {"message": " ".join(resp.text.split())[:200]}}))
    return StatelessReply(resp.status_code, message, resp.headers.get("Mcp-Session-Id"))


def mcp_discover(endpoint: Endpoint = ADMIN) -> tuple[int, object]:
    """`server/discover` the stateless way. Returns the HTTP status and the
    decoded body rather than raising, because a server that does not serve the
    revision refuses it, and the refusal is what the caller reads."""
    reply = mcp_stateless("server/discover", {}, endpoint)
    return reply.status, reply.message


def mcp_stateless_tools(endpoint: Endpoint = ADMIN) -> list[str]:
    """Every tool name a stateless `tools/list` advertises, following nextCursor."""
    names: list[str] = []
    cursor: object = None
    for _ in range(50):  # runaway guard
        reply = mcp_stateless("tools/list", {} if cursor is None else {"cursor": cursor}, endpoint)
        if reply.error:
            raise RuntimeError(f"stateless tools/list failed (HTTP {reply.status}): {reply.error.get('message')}")
        for tool in cast(list[object], reply.result.get("tools") or []):
            names.append(str(_as_object(tool).get("name", "")))
        cursor = reply.result.get("nextCursor")
        if not cursor:
            return names
    raise RuntimeError("stateless tools/list pagination did not terminate within 50 pages")


class ListenFrame:
    """One message of a `subscriptions/listen` stream and when it arrived,
    in seconds after the request was sent."""

    def __init__(self, at: float, message: JsonObject) -> None:
        self.at: float = at
        self.message: JsonObject = message

    @property
    def method(self) -> str:
        return str(self.message.get("method", ""))


ACKNOWLEDGED = "notifications/subscriptions/acknowledged"


def mcp_listen(
    endpoint: Endpoint,
    notifications: JsonObject,
    *,
    on_ack: Callable[[], None] | None = None,
    until: Callable[[ListenFrame], bool] | None = None,
    timeout_s: float = 40.0,
) -> list[ListenFrame]:
    """Open a `subscriptions/listen` stream and collect what it carries.

    `on_ack` runs once the acknowledgement has arrived, which is the moment a
    change can first be observed: the stream's cursor starts there. Reading
    stops when `until` accepts a frame, when the server closes the stream, or
    after `timeout_s`.
    """
    headers, body = stateless_request("subscriptions/listen", {"notifications": notifications}, rpc_id=1)
    headers = {**endpoint.request_headers(), **headers}
    frames: list[ListenFrame] = []
    started = time.monotonic()
    with _post(endpoint, headers, body, timeout=timeout_s, stream=True) as resp:
        if "text/event-stream" not in resp.headers.get("Content-Type", ""):
            message = _as_object(_json_body(resp)) if resp.text else {}
            return [ListenFrame(time.monotonic() - started, {"status": resp.status_code, **message})]
        acked = False
        # chunk_size=1: the default 512 holds a short frame back until more data
        # or the close arrives when the stream is not chunked, so the ack would
        # come after the stream it opens has already ended.
        for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
            if time.monotonic() - started > timeout_s:
                break
            if not isinstance(line, str) or not line.startswith("data:"):
                continue
            try:
                message = _as_object(cast(object, json.loads(line[5:])))
            except ValueError:
                continue
            if not message:  # a keep-alive tick, which the server writes to notice a dropped peer
                continue
            frame = ListenFrame(time.monotonic() - started, message)
            frames.append(frame)
            if frame.method == ACKNOWLEDGED and not acked:
                acked = True
                if on_ack is not None:
                    on_ack()
            if until is not None and until(frame):
                break
    return frames


def mcp_call(session_id: str, tool: str, arguments: JsonObject, endpoint: Endpoint = ADMIN) -> McpResponse:
    """Call a tool. Returns the full JSON-RPC response dict."""
    return _rpc_json(
        "tools/call",
        {"name": tool, "arguments": _with_ucp_meta(tool, arguments, endpoint)},
        session_id,
        rpc_id=99,
        endpoint=endpoint,
    )


def _with_ucp_meta(tool: str, arguments: JsonObject, endpoint: Endpoint) -> JsonObject:
    """The arguments with the UCP `meta` a client fills in. UCP-specific, and the
    only other UCP reference in this module — see ucp.call_arguments. Returns
    `arguments` untouched for every non-UCP tool, so the admin path is too."""
    return ucp.call_arguments(tool, arguments, endpoint.auth_headers.get("UCP-Agent"))


def mcp_request(session_id: str, method: str, params: JsonObject, endpoint: Endpoint = ADMIN) -> McpResponse:
    """Any other JSON-RPC request on a session, such as resources/templates/list or
    completion/complete. Returns the full response dict, error replies included."""
    return _rpc_json(method, params, session_id, rpc_id=9, endpoint=endpoint)


def mcp_read_resource(session_id: str, uri: str, endpoint: Endpoint = ADMIN) -> McpResponse:
    """resources/read for one URI. Returns the full JSON-RPC response dict."""
    return _rpc_json("resources/read", {"uri": uri}, session_id, rpc_id=5, endpoint=endpoint)


def mcp_get_prompt(session_id: str, name: str, endpoint: Endpoint = ADMIN) -> McpResponse:
    """prompts/get for one prompt. Returns the full JSON-RPC response dict, error
    replies included, so a caller can tell a refusal from an empty prompt."""
    return _rpc_json("prompts/get", {"name": name}, session_id, rpc_id=6, endpoint=endpoint)


def mcp_tools_list_all(session_id: str, endpoint: Endpoint = ADMIN) -> list[ToolDef]:
    """Fetch the full advertised tools/list for this session, following
    nextCursor pagination. Raises on duplicate tool names across pages
    (that would be a server-side pagination bug)."""
    tools: list[ToolDef] = []
    seen: set[str] = set()
    cursor = None
    for _ in range(50):  # runaway guard
        params: JsonObject = {} if cursor is None else {"cursor": cursor}
        result = _rpc_json("tools/list", params, session_id, rpc_id=2, endpoint=endpoint).get("result", {})
        for t in result.get("tools", []):
            name = t.get("name", "")
            if name in seen:
                raise RuntimeError(f"Duplicate tool '{name}' across tools/list pages")
            seen.add(name)
            tools.append(t)
        cursor = result.get("nextCursor")
        if not cursor:
            return tools
    raise RuntimeError("tools/list pagination did not terminate within 50 pages")


# What resources/list and prompts/list return, and the field that names an entry
# — the same field the allowlist stores for that type.
_LISTS = {"resources/list": ("resources", "uri"), "prompts/list": ("prompts", "name")}


def mcp_list_names(session_id: str, method: str, endpoint: Endpoint = ADMIN) -> list[str]:
    """Every name resources/list or prompts/list returns, following nextCursor."""
    key, field = _LISTS[method]
    names: list[str] = []
    cursor = None
    for _ in range(50):  # runaway guard
        params: JsonObject = {} if cursor is None else {"cursor": cursor}
        resp = _rpc_json(method, params, session_id, rpc_id=4, endpoint=endpoint)
        # Raised rather than read as an empty list: for a principal that should
        # be blocked, "nothing" is the passing answer, so a server error must not
        # be able to produce it.
        if "error" in resp:
            raise RuntimeError(f"{method} failed: {resp['error'].get('message', 'unknown error')}")
        result = _as_object(resp.get("result"))
        entries = result.get(key)
        for entry in cast(list[object], entries) if isinstance(entries, list) else []:
            names.append(str(_as_object(entry).get(field, "")))
        cursor = result.get("nextCursor")
        if not cursor:
            return names
    raise RuntimeError(f"{method} pagination did not terminate within 50 pages")


def mcp_toolsets_list(session_id: str, endpoint: Endpoint = ADMIN) -> list[Toolset]:
    """Call shopware-toolsets-list and return the parsed toolsets array:
    [{name, title, description, tools, enabled}, ...]"""
    outcome = read_result(mcp_call(session_id, "shopware-toolsets-list", {}, endpoint=endpoint))
    if outcome.error:
        raise RuntimeError(f"shopware-toolsets-list failed: {outcome.failure}")
    toolsets = _as_object(outcome.envelope.get("data")).get("toolsets")
    return cast(list[Toolset], toolsets) if isinstance(toolsets, list) else []


def enable_toolset(session_id: str, toolset: str, endpoint: Endpoint = ADMIN) -> McpResponse:
    """Enable one toolset for this session. Returns the tools/call response."""
    return mcp_call(session_id, "shopware-toolset-enable", {"toolset": toolset}, endpoint=endpoint)


def enable_all_toolsets(session_id: str, endpoint: Endpoint = ADMIN) -> list[str]:
    """Enable every not-yet-enabled toolset for this session.
    Returns the names of all toolsets enabled afterwards."""
    enabled: list[str] = []
    for toolset in mcp_toolsets_list(session_id, endpoint=endpoint):
        if not toolset.get("enabled"):
            outcome = read_result(enable_toolset(session_id, toolset["name"], endpoint=endpoint))
            if outcome.error:
                raise RuntimeError(f"Failed to enable toolset '{toolset['name']}': {outcome.failure}")
        enabled.append(toolset["name"])
    return enabled


def mcp_fetch_system_prompt(session_id: str, server_instructions: str, endpoint: Endpoint = ADMIN) -> str:
    """Fetch all MCP context prompts and combine with server instructions.

    Prompts are optional in MCP, and an endpoint that does not serve them is not
    a broken endpoint. A 404 here used to abort the whole suite before a single
    fixture ran — the run reported a crash, not a result, over a feature the
    Store endpoint answers with an empty list anyway. Degrade to the server
    instructions instead, and say so, so a genuinely missing prompt set is
    visible without being fatal.
    """
    return mcp_fetch_context_prompts(session_id, server_instructions, endpoint=endpoint)[0]


def mcp_fetch_context_prompts(
    session_id: str, server_instructions: str, endpoint: Endpoint = ADMIN, owners: frozenset[str] | None = None
) -> tuple[str, PromptInventory]:
    """The context prompt, plus an inventory of what went into it.

    The inventory is the point. The two endpoints are not comparable and nothing
    said so: admin serves four prompts totalling ~20k characters — a guide naming
    every tool and its parameters — while store serves none at all and gets ~460
    characters of server instructions. A pass rate from each was being read side
    by side as if they were the same measurement.

    Returns (prompt_text, {"names": [...], "chars": {name: n}, "total_chars": n,
    "sha256": "..."}). The digest is there so two runs can be told apart when the
    prompt *content* changes — a boolean cannot.
    """
    inventory: PromptInventory = {
        "names": [],
        "chars": {},
        "total_chars": 0,
        "instructions_chars": len(server_instructions or ""),
        # What the server offered, as distinct from what we took. Without this a
        # narrowed run is indistinguishable from an endpoint that ships nothing —
        # and the store endpoint really does ship nothing.
        "available": [],
        "excluded": [],
    }
    try:
        result = _rpc_json("prompts/list", {}, session_id, rpc_id=3, endpoint=endpoint).get("result", {})
    except requests.HTTPError as exc:
        print(f"WARNING: {endpoint.name} endpoint does not serve prompts/list ({exc}); using server instructions only")
        text = server_instructions.strip()
        inventory["total_chars"] = len(text)
        inventory["sha256"] = hashlib.sha256(text.encode()).hexdigest()[:12]
        return text, inventory
    prompt_names = [p["name"] for p in result.get("prompts") or []]

    parts: list[str] = []
    if server_instructions:
        parts.append(server_instructions.strip())

    inventory["available"] = list(prompt_names)
    for name in prompt_names:
        # Attribution by the same prefix rule that maps tools to owners, so a
        # prompt and the tools it describes can never end up in different areas.
        if owners is not None and owner_of(name) not in owners:
            inventory.setdefault("excluded", []).append(name)
            continue
        result = _rpc_json("prompts/get", {"name": name}, session_id, rpc_id=4, endpoint=endpoint).get("result", {})
        messages = result.get("messages") or []
        collected = 0
        for msg in messages:
            content = msg.get("content", {})
            text = content.get("text", "") if isinstance(content, dict) else str(content)
            text = text or ""
            if text.strip():
                parts.append(text.strip())
                collected += len(text.strip())
        inventory["names"].append(name)
        inventory["chars"][name] = collected

    prompt = "\n\n---\n\n".join(parts)
    inventory["total_chars"] = len(prompt)
    inventory["sha256"] = hashlib.sha256(prompt.encode()).hexdigest()[:12]
    return prompt, inventory


def endpoint_by_name(name: str) -> Endpoint:
    return {"admin": ADMIN, "store": STORE}[name]
