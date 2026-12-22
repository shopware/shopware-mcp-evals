"""functional/principal_scopes.py against a fake server that decides like the trunk lane.

The decisions are the ones the lane answered on integration/mcp-iteration-5
(0ff56f9413d) with real principals: which privilege each mode and id needs, what
the DAL refuses, and what a resource allowlist keeps. Each regression switches
one of them off to show that its check notices.
"""

import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast

import pytest

from eval.result_schema import JsonObject, McpResponse, as_object
from functional import principal_scopes as S
from functional.principals import Principal, ProvisioningFailed, Scoped
from functional.reporting import Reporter
from mcp_client import Endpoint, admin_endpoint
from mcp_result import ToolError, ToolOutcome
from tests.stubs import const

ADMIN: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
STORED = "stored-id"
PRIVILEGES = {
    "create": {S.CREATE},
    "update": {S.UPDATE},
    "neither": {"tax:read"},
    "both": {"tax:read", S.CREATE, S.UPDATE},
}


def held(kind: str) -> Principal:
    return Principal(kind, f"SWIA{kind}", "secret", "all", acl=True)


SCOPED = Scoped(
    create_only=held("create"),
    update_only=held("update"),
    neither=held("neither"),
    both=held("both"),
    one_resource=Principal("one", "SWIAone", "secret", "all"),
    no_resource=Principal("none", "SWIAnone", "secret", "all"),
)
ENTITIES = ["category", "category_tag", "product", "product_category"]


@dataclass
class Lane:
    has_mode: bool = True
    enforces: bool = True
    hides_ids: bool = True
    dal_details: bool = True
    filters_templates: bool = True
    filters_completion: bool = True
    sync_enforces: bool = True

    def needed(self, held: set[str], mode: str, record_id: str) -> list[str]:
        if mode == "create":
            return [S.CREATE]
        if mode == "update":
            return [S.UPDATE]
        if not {S.CREATE, S.UPDATE} & held and self.hides_ids:
            return [S.CREATE, S.UPDATE]
        return [S.UPDATE if record_id == STORED else S.CREATE]

    def upsert(self, kind: str, args: JsonObject) -> ToolOutcome:
        held = PRIVILEGES[kind]
        payload = as_object(cast(object, json.loads(str(args["payload"]))))
        record_id, mode = str(payload.get("id", "")), str(args.get("mode", ""))
        missing = [p for p in self.needed(held, mode, record_id) if p not in held]
        if missing and self.enforces:
            message = f"Missing privilege: {', '.join(missing)}"
            return ToolOutcome(shape="legacy", error=ToolError(message, "missing_privilege", {"privileges": missing}))
        if mode == "create" and record_id == STORED:
            return ToolOutcome(shape="legacy", error=ToolError('mode "create" does not match', "invalid_arguments"))
        if "rules" in payload:
            details: JsonObject = {"privileges": ["tax_rule:create"]} if self.dal_details else {}
            error = ToolError("Missing privilege: tax_rule:create", "missing_privilege", details)
            return ToolOutcome(shape="legacy", error=error)
        operation = "update" if record_id == STORED else "insert"
        return ToolOutcome(shape="legacy", texts=(f'[{{"entity":"tax","operation":"{operation}"}}]',))

    def sync(self, kind: str, args: JsonObject) -> ToolOutcome:
        """The privilege every operation of the batch needs, checked before any is run."""
        held = PRIVILEGES[kind]
        needed: list[str] = []
        for op in cast(list[JsonObject], json.loads(str(args["operations"]))):
            needed.append(f"{op['entity']}:{'delete' if op['action'] == 'delete' else 'create'}")
        missing = [p for p in needed if p not in held]
        if missing and self.sync_enforces:
            message = f"Missing privilege: {', '.join(missing)}"
            return ToolOutcome(shape="legacy", error=ToolError(message, "missing_privilege", {"privileges": missing}))
        return ToolOutcome(shape="legacy", texts=('{"results":[{"entity":"tax","operation":"insert"}]}',))

    def request(self, method: str, params: JsonObject, session: str) -> McpResponse:
        allowed = session == "SWIAone" or not self.filters_templates
        if method == "resources/templates/list":
            uris = ["shopware://tool-result/{id}"] + ([S.TEMPLATE] if allowed else [])
            return cast(
                McpResponse, cast(object, {"result": {"resourceTemplates": [{"uriTemplate": u} for u in uris]}})
            )
        value = str(as_object(params.get("argument")).get("value"))
        readable = ENTITIES if not self.filters_completion else (["product"] if session == "SWIAone" else [])
        values = [e for e in readable if e.startswith(value)]
        return cast(McpResponse, cast(object, {"result": {"completion": {"values": values}}}))

    def read(self, session: str, uri: str) -> McpResponse:
        if session == "SWIAone" and uri == S.SCOPED_RESOURCE:
            return cast(McpResponse, cast(object, {"result": {"contents": []}}))
        return {"error": {"code": -32001, "message": "not enabled in your MCP allowlist"}}


class FakeApi:
    def call(self, method: str, path: str, _body: JsonObject | None = None) -> JsonObject:
        assert (method, path) == ("GET", "/api/_action/mcp/capabilities")
        return {"resources": [{"uri": "shopware://entities"}, {"uri": S.TEMPLATE}]}


def run(monkeypatch: pytest.MonkeyPatch, lane: Lane, provision: bool = True) -> dict[str, tuple[str, str]]:
    calls: list[tuple[str, str, JsonObject]] = []

    def init(endpoint: Endpoint = ADMIN) -> tuple[str, str]:
        return endpoint.auth_headers["sw-access-key"], ""

    def own(session: str, endpoint: Endpoint) -> None:
        # Every request goes out with the credentials of the session it uses.
        assert session == endpoint.auth_headers["sw-access-key"]

    def tools(session: str, endpoint: Endpoint = ADMIN) -> list[JsonObject]:
        own(session, endpoint)
        properties: JsonObject = {"mode": {}} if lane.has_mode else {}
        return [{"name": S.UPSERT, "inputSchema": {"properties": properties}}]

    def call(session: str, tool: str, args: JsonObject, endpoint: Endpoint = ADMIN) -> McpResponse:
        own(session, endpoint)
        assert tool in (S.UPSERT, S.SYNC) and args["dryRun"] is True
        calls.append((session, tool, args))
        return {}

    def read(_resp: McpResponse) -> ToolOutcome:
        session, tool, args = calls[-1]
        kind = session.removeprefix("SWIA")
        return lane.sync(kind, args) if tool == S.SYNC else lane.upsert(kind, args)

    @contextmanager
    def scoped(_api: object) -> Generator[Scoped]:
        yield SCOPED

    monkeypatch.setattr(S, "AdminApi", const(FakeApi()))
    monkeypatch.setattr(S, "scoped_principals", scoped)
    monkeypatch.setattr(S, "mcp_init", init)
    monkeypatch.setattr(S, "mcp_tools_list_all", tools)
    monkeypatch.setattr(S, "mcp_call", call)
    monkeypatch.setattr(S, "read_result", read)
    monkeypatch.setattr(S.lane, "first_entity_id", const(STORED))

    def request(session: str, method: str, params: JsonObject, endpoint: Endpoint = ADMIN) -> McpResponse:
        own(session, endpoint)
        return lane.request(method, params, session)

    def read_resource(session: str, uri: str, endpoint: Endpoint = ADMIN) -> McpResponse:
        own(session, endpoint)
        return lane.read(session, uri)

    monkeypatch.setattr(S, "mcp_request", request)
    monkeypatch.setattr(S, "mcp_read_resource", read_resource)
    rep = Reporter("x", color=False)
    S.verify_principal_scopes(rep, ADMIN, provision)
    return {r["label"]: (r["status"], str(r.get("error") or r.get("reason") or "")) for r in rep.records}


def test_everything_passes_on_the_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane())

    assert results == dict.fromkeys(S.LABELS, ("pass", ""))


def test_without_provisioning_every_check_is_a_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane(), provision=False)

    assert results == dict.fromkeys(S.LABELS, ("skipped", S.NEEDS_PROVISIONING))


def test_a_server_without_iteration_5_skips_the_write_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane(has_mode=False))

    assert {label: results[label] for label in S.WRITE_LABELS} == dict.fromkeys(
        S.WRITE_LABELS, ("skipped", S.PREDATES_MODE)
    )
    assert {results[label][0] for label in S.RESOURCE_LABELS} == {"pass"}


def test_a_provisioning_failure_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def failing(_api: object) -> Generator[Scoped]:
        if _api is not None:
            raise ProvisioningFailed("POST /api/acl-role answered HTTP 403")
        yield SCOPED

    monkeypatch.setattr(S, "AdminApi", const(FakeApi()))
    monkeypatch.setattr(S, "scoped_principals", failing)
    rep = Reporter("x", color=False)
    S.verify_principal_scopes(rep, ADMIN, provision=True)

    assert [(r["label"], r["status"]) for r in rep.records] == [(S.CREATE_ONLY_CREATES, "fail")]


@pytest.mark.parametrize(
    "lane,failed",
    [
        (
            Lane(enforces=False),
            {S.CREATE_ONLY_NO_UPDATE, S.UPDATE_ONLY_NO_CREATE, S.UPSERT_BY_ID, S.NO_ID_ORACLE},
        ),
        (Lane(hides_ids=False), {S.NO_ID_ORACLE}),
        (Lane(dal_details=False), {S.DAL_DETAILS}),
        (Lane(sync_enforces=False), {S.SYNC_BATCH}),
        (Lane(filters_templates=False), {S.TEMPLATE_HIDDEN}),
        (Lane(filters_completion=False), {S.COMPLETION}),
    ],
)
def test_each_check_notices_its_regression(monkeypatch: pytest.MonkeyPatch, lane: Lane, failed: set[str]) -> None:
    results = run(monkeypatch, lane)

    assert {label for label, (status, _) in results.items() if status == "fail"} == failed


def test_the_id_oracle_names_both_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    status, error = run(monkeypatch, Lane(hides_ids=False))[S.NO_ID_ORACLE]

    assert status == "fail"
    assert "stored id: details.privileges ['tax:update']" in error
    assert "missing id: details.privileges ['tax:create']" in error


def test_the_sync_batch_names_each_refusal_it_missed(monkeypatch: pytest.MonkeyPatch) -> None:
    status, error = run(monkeypatch, Lane(sync_enforces=False))[S.SYNC_BATCH]

    assert status == "fail"
    assert "with a brand: accepted, expected missing_privilege" in error
    assert "with a delete: accepted, expected missing_privilege" in error
    assert "own insert" not in error
