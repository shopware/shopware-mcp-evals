"""functional/writes.py against a fake server shaped like iteration 5 on the trunk lane.

The refusals below are the ones the lane answered on integration/mcp-iteration-5
(b7784a460c5): the codes, and the pointer or the suggestion in the message. The
fake switches each one off to show that the check notices, and drops the two
parameters to show that an older build is a skip, not a failure.
"""

import json
from collections.abc import Callable
from typing import cast

import pytest

from eval.result_schema import JsonObject, McpResponse, as_object
from functional import writes as W
from functional.known_failures import KNOWN_FAILURES, match
from functional.reporting import Reporter
from mcp_client import Endpoint, admin_endpoint
from mcp_result import ToolError, ToolOutcome
from tests.stubs import const

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
ID = {"product": "p1", "tax": "t1"}
CATEGORY_FIELDS: list[JsonObject] = [
    {"name": "type", "allowedValues": ["page", "link", "folder"], "strict": False},
    {"name": "linkType", "allowedValues": ["category", "product"], "strict": False},
]

type Answer = Callable[[str, JsonObject], ToolOutcome]


def ok(text: str, data: object = None) -> ToolOutcome:
    return ToolOutcome(shape="legacy", texts=(text,), data=data, envelope={"success": True, "data": data})


def err(code: str, message: str, suggestion: str | None = None) -> ToolOutcome:
    details: JsonObject = {} if suggestion is None else {"suggestion": suggestion}
    return ToolOutcome(shape="legacy", error=ToolError(message=message, code=code, details=details))


KNOWN_ENTITIES = {"product", "tax", "category", "order"}
ORDERS = ["o1", "o2"]
# What an open order may do next on the lane.
AVAILABLE = [
    {"actionName": "cancel", "toStateName": "cancelled"},
    {"actionName": "process", "toStateName": "in_progress"},
]
# What the lane suggests (c02503201c8); tax_rate is the known failure.
SUGGESTIONS = {
    "manufacturer": "product_manufacturer",
    "products": "product",
    "product_categry": "product_category",
    "tax_rate": "tax_rule",
}


def transitions_of(args: JsonObject) -> list[JsonObject]:
    return cast(list[JsonObject], json.loads(str(args["transitions"])))


def entity_of(tool: str, args: JsonObject) -> str:
    if tool == W.TRANSITION:
        return str(transitions_of(args)[0]["entity"])
    if tool == W.SYNC:
        operations = cast(list[JsonObject], json.loads(str(args["operations"])))
        return str(operations[0]["entity"])
    return str(args["entity"])


def preview_transitions(args: JsonObject) -> ToolOutcome:
    """A dry run checks the first transition of each record and leaves the later ones to the commit."""
    previews: list[JsonObject] = []
    seen: set[str] = set()
    for index, item in enumerate(transitions_of(args)):
        record = str(item["id"])
        if record in seen:
            previews.append({"index": index, "id": record, "action": item["action"], "actionValid": None})
            continue
        seen.add(record)
        valid = item["action"] in [t["actionName"] for t in AVAILABLE]
        previews.append(
            {"index": index, "id": record, "from": "open", "action": item["action"], "actionValid": valid}
            | {"availableTransitions": cast(list[object], AVAILABLE)}
        )
    return ok("{}", {"transitions": cast(list[object], previews)})


def lane_answer(tool: str, args: JsonObject) -> ToolOutcome:
    """What the trunk lane answered, call by call."""
    if tool == W.TRANSITION:
        return preview_transitions(args)
    if (entity := entity_of(tool, args)) not in KNOWN_ENTITIES:
        return err("invalid_arguments", f'Entity "{entity}" not found.', SUGGESTIONS.get(entity))
    if tool == W.SCHEMA:
        fields = [dict(f) for f in CATEGORY_FIELDS]
        if args.get("includeStoredValues"):
            fields[1]["storedValues"] = [""]
        return ok("{}", {"entity": "category", "fields": fields})
    payload = as_object(cast(object, json.loads(str(args["payload"]))))
    mode = args.get("mode")
    if mode == "create" and "id" in payload:
        return err("invalid_arguments", 'Nothing was written, mode "create" does not match the stored data')
    if mode == "update" and payload.get("id") == W.PHANTOM:
        return err("invalid_arguments", 'Nothing was written, mode "update" does not match the stored data')
    if "rate" in payload:
        return err("unknown_field", 'record 0, /rate: Unknown field "rate" on "tax". Did you mean "name"?', "name")
    if "stok" in payload:
        return err("unknown_field", 'record 0, /stok: Unknown field "stok" on "product". Did you mean "stock"?')
    if "manufacturer" in payload:
        return err("read_only_field", "record 0, /manufacturer/createdAt: set by the system")
    if "id" in payload and ("createdAt" in payload or "updatedAt" in payload):
        field = "createdAt" if "createdAt" in payload else "updatedAt"
        return err("read_only_field", f"record 0, /{field}: set by the system")
    return ok('[{"entity":"tax","operation":"insert"}]')


def run(
    monkeypatch: pytest.MonkeyPatch,
    answer: Answer = lane_answer,
    params: dict[str, set[str]] | None = None,
    ids: dict[str, str] = ID,
) -> dict[str, tuple[str, str]]:
    calls: list[tuple[str, JsonObject]] = []

    def call(_session: str, tool: str, args: JsonObject, endpoint: Endpoint = EP) -> McpResponse:
        assert endpoint is EP
        calls.append((tool, args))
        return {}

    def read(_resp: McpResponse) -> ToolOutcome:
        tool, args = calls[-1]
        return answer(tool, args)

    default = {tool: {"entity"} for tool in W.ENTITY_TOOLS} | {
        W.UPSERT: {"entity", "payload", "dryRun", "mode"},
        W.SCHEMA: {"entity", "includeStoredValues"},
        W.TRANSITION: {"transitions", "dryRun"},
    }

    def parameters(_endpoint: Endpoint) -> dict[str, set[str]]:
        return default if params is None else params

    def first_entity_id(_session: str, _endpoint: Endpoint, entity: str) -> str:
        return ids.get(entity, "")

    def entity_ids(_session: str, _endpoint: Endpoint, entity: str, limit: int) -> list[str]:
        return ORDERS[:limit] if entity == "order" and ids else []

    monkeypatch.setattr(W, "parameters", parameters)
    monkeypatch.setattr(W, "mcp_init", const(("s-1", "")))
    monkeypatch.setattr(W.lane, "first_entity_id", first_entity_id)
    monkeypatch.setattr(W.lane, "entity_ids", entity_ids)
    monkeypatch.setattr(W, "mcp_call", call)
    monkeypatch.setattr(W, "read_result", read)
    rep = Reporter("x", color=False)
    W.verify_writes(rep, EP)
    writes = (W.UPSERT, W.SYNC, W.DELETE, W.TRANSITION)
    assert all(args.get("dryRun") is True for tool, args in calls if tool in writes), "a write left dryRun"
    return {r["label"]: (r["status"], str(r.get("error") or r.get("reason") or "")) for r in rep.records}


UNKNOWN_LABELS = {case.label for case in W.UNKNOWN_ENTITIES}
# Fixed upstream, not deployed: both fail as known failures on the lane.
KNOWN = {'unknown entity "tax_rate": every entity tool suggests tax', W.RATE_FIELD}


def test_everything_passes_on_the_lane_but_the_known_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch)

    assert {label for label, (status, _) in results.items() if status != "pass"} == KNOWN
    for label in KNOWN:
        assert match(label, results[label][1]) is not None, label
    assert set(results) == {*W.UPSERT_LABELS, W.STORED_VALUES, *UNKNOWN_LABELS, W.RATE_FIELD, W.SAME_RECORD, W.MIXED}


def test_the_known_failures_name_these_checks() -> None:
    labels = {entry.label for entry in KNOWN_FAILURES}
    assert labels >= KNOWN
    assert labels & UNKNOWN_LABELS == {'unknown entity "tax_rate": every entity tool suggests tax'}


def test_the_upstream_fix_passes_and_is_reported_as_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once deployed, both known failures pass and the reporter flags their entries."""

    def fixed(tool: str, args: JsonObject) -> ToolOutcome:
        if entity_of(tool, args) == "tax_rate":
            return err("invalid_arguments", 'Entity "tax_rate" not found.', "tax")
        if tool == W.UPSERT and "rate" in str(args["payload"]):
            return err("unknown_field", "record 0, /rate", "taxRate")
        return lane_answer(tool, args)

    results = run(monkeypatch, fixed)

    assert {status for status, _ in results.values()} == {"pass"}
    rep = Reporter("x", color=False)
    for label in sorted(KNOWN):
        rep.check_pass(label)
    assert sorted(label for label, _ in rep.recovered) == sorted(KNOWN)
    assert rep.exit_code == 0


def test_every_entity_tool_is_asked_about_every_unknown_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []

    def answer(tool: str, args: JsonObject) -> ToolOutcome:
        if (entity := entity_of(tool, args)) not in KNOWN_ENTITIES:
            asked.append((tool, entity))
        return lane_answer(tool, args)

    run(monkeypatch, answer)

    assert set(asked) == {(tool, case.name) for tool in W.ENTITY_TOOLS for case in W.UNKNOWN_ENTITIES}


def test_a_server_without_iteration_5_is_a_skip_per_check(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, params={W.UPSERT: {"entity", "payload"}, W.SCHEMA: {"entity"}})

    assert {status for status, _ in results.values()} == {"skipped"}
    assert all("shopware/shopware#22035" in reason for _, reason in results.values())


def overriding(label_tool: str, outcome: ToolOutcome, when: Callable[[JsonObject], bool]) -> Answer:
    def answer(tool: str, args: JsonObject) -> ToolOutcome:
        return outcome if tool == label_tool and when(args) else lane_answer(tool, args)

    return answer


@pytest.mark.parametrize(
    "label,answer,expected",
    [
        (
            W.MODE_CREATE,
            overriding(W.UPSERT, ok('[{"operation":"update"}]'), lambda a: a.get("mode") == "create"),
            "accepted, expected invalid_arguments",
        ),
        (
            W.UNKNOWN_FIELD,
            overriding(W.UPSERT, err("unknown_field", "record 0, /stok: Unknown field"), lambda a: "stok" in str(a)),
            "without ['\"stock\"']",
        ),
        (
            W.UPDATED_AT,
            overriding(W.UPSERT, err("invalid_arguments", "nope"), lambda a: "updatedAt" in str(a)),
            "invalid_arguments, expected read_only_field",
        ),
        (
            W.CREATED_ON_CREATE,
            overriding(W.UPSERT, err("read_only_field", "/createdAt"), lambda a: '"id"' not in str(a["payload"])),
            "refused: read_only_field",
        ),
        (
            W.STORED_VALUES,
            overriding(
                W.SCHEMA,
                ok("{}", {"fields": [{"name": "type", "allowedValues": ["page"], "storedValues": ["page"]}]}),
                lambda a: True,
            ),
            "storedValues without includeStoredValues",
        ),
        (
            W.STORED_VALUES,
            overriding(
                W.SCHEMA,
                ok("{}", {"fields": [{"name": "type", "allowedValues": ["page"], "storedValues": ["page"]}]}),
                lambda a: bool(a.get("includeStoredValues")),
            ),
            "storedValues repeat allowedValues",
        ),
        (W.STORED_VALUES, overriding(W.SCHEMA, ok("{}", {"fields": []}), lambda a: True), "no fields"),
        (W.STORED_VALUES, overriding(W.SCHEMA, err("not_found", "gone"), lambda a: True), "failed"),
        (
            'unknown entity "manufacturer": every entity tool suggests product_manufacturer',
            overriding(W.READ, err("invalid_arguments", "nope"), lambda a: a.get("entity") == "manufacturer"),
            "entity-read: no suggestion",
        ),
        (
            'unknown entity "products": every entity tool suggests product',
            overriding(W.SEARCH, ok("[]"), lambda a: a.get("entity") == "products"),
            "entity-search: accepted, expected invalid_arguments",
        ),
        (
            'unknown entity "product_categry": every entity tool suggests product_category',
            overriding(W.DELETE, err("not_found", "gone"), lambda a: a.get("entity") == "product_categry"),
            "entity-delete: not_found, expected invalid_arguments",
        ),
        (
            'unknown entity "product_translaton": no entity tool suggests a translation entity',
            overriding(
                W.AGGREGATE,
                err("invalid_arguments", "x", "product_translation"),
                lambda a: a.get("entity") == "product_translaton",
            ),
            'entity-aggregate: suggests "product_translation"',
        ),
        (
            "unknown entity over 64 characters: no entity tool suggests anything",
            overriding(
                W.SCHEMA, err("invalid_arguments", "x", "product_manufacturer"), lambda a: a.get("entity") == W.TOO_LONG
            ),
            'entity-schema: suggests "product_manufacturer"',
        ),
        (
            W.RATE_FIELD,
            overriding(W.UPSERT, err("invalid_arguments", "x"), lambda a: '"rate"' in str(a.get("payload"))),
            "invalid_arguments, expected unknown_field",
        ),
        (
            W.SAME_RECORD,
            overriding(
                W.TRANSITION,
                ok("{}", {"transitions": [{"actionValid": True}, {"actionValid": False}]}),
                lambda a: len({str(t["id"]) for t in transitions_of(a)}) == 1 and len(transitions_of(a)) == 2,
            ),
            "actionValid [True, False], expected [True, None]",
        ),
        (
            W.MIXED,
            overriding(
                W.TRANSITION,
                err("invalid_arguments", "transitions[1]: Transition is not available"),
                lambda a: len({str(t["id"]) for t in transitions_of(a)}) == 2,
            ),
            "refused: transitions[1]",
        ),
        (
            W.SAME_RECORD,
            overriding(W.TRANSITION, ok("{}", {"transitions": []}), lambda a: len(transitions_of(a)) == 1),
            "no available transition",
        ),
    ],
)
def test_each_check_notices_its_regression(
    monkeypatch: pytest.MonkeyPatch, label: str, answer: Answer, expected: str
) -> None:
    status, error = run(monkeypatch, answer)[label]

    assert status == "fail" and expected in error
    assert match(label, error) is None, "a new cause reads as new"


def test_a_lane_without_records_skips_what_needs_one(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, ids={})

    skipped = {label for label, (status, _) in results.items() if status == "skipped"}
    assert skipped == {
        W.MODE_CREATE,
        W.UNKNOWN_FIELD,
        W.CREATED_ON_UPDATE,
        W.CREATED_NESTED,
        W.UPDATED_AT,
        W.SAME_RECORD,
        W.MIXED,
    }
