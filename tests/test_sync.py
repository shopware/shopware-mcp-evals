"""functional/sync.py against a fake server that answers like the trunk lane.

The answers are the ones the lane gave on 2026-12-22 (iteration 5 build), on
2024-11-05 and 2025-11-25 alike: result rows per entity and operation, notFound
as a map, the refusal codes and where each names the operation. Each regression
switches one of them off to show that its check notices.
"""

import json
from dataclasses import dataclass, field
from typing import cast

import pytest

from eval.result_schema import JsonObject, McpResponse, as_list, as_object
from functional import sync as S
from functional.reporting import Reporter
from mcp_client import Endpoint, admin_endpoint
from mcp_result import ToolError, ToolOutcome
from tests.stubs import const

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
PRODUCT = "p" * 32
CATEGORY = "c" * 32
LANGUAGE = "l" * 32


def ok(data: JsonObject, meta: JsonObject | None = None) -> ToolOutcome:
    return ToolOutcome(shape="legacy", texts=(json.dumps(data),), data=data, meta=meta or {})


def err(code: str, message: str, details: JsonObject | None = None) -> ToolOutcome:
    return ToolOutcome(shape="legacy", error=ToolError(message=message, code=code, details=details or {}))


@dataclass
class Lane:
    rolls_back: bool = True
    reports_translation: bool = True
    resolves_in_batch: bool = True
    refuses_broken: bool = True
    places_violations: bool = True
    names_operation: bool = True
    deletes_by_criteria: bool = True
    keeps_links: bool = True
    reports_not_found: bool = True
    refuses_unknown_action: bool = True
    echoes_options: bool = True
    broken: bool = False
    written: set[str] = field(default_factory=set[str])
    unlinked: bool = False

    def sync(self, args: JsonObject) -> ToolOutcome:
        if self.broken:
            return err("internal_error", "The tool failed unexpectedly.")
        raw = str(args["operations"])
        try:
            operations = cast(list[JsonObject], json.loads(raw))
        except json.JSONDecodeError:
            return err("invalid_arguments", 'Invalid JSON for "operations": Syntax error')
        rows: list[JsonObject] = []
        not_found: JsonObject = {}
        created: set[str] = set()
        offset = 0
        for index, op in enumerate(operations):
            key = str(op.get("key", index))
            entity, action = str(op["entity"]), str(op["action"])
            if action not in ("upsert", "delete") and self.refuses_unknown_action:
                return err("invalid_arguments", f'Missing or invalid "action" argument for operation with key "{key}".')
            payload = [as_object(r) for r in as_list(op.get("payload"))]
            if action == "delete":
                if entity == "product_category":
                    if "criteria" in op and not self.deletes_by_criteria:
                        continue
                    link: JsonObject = {"productId": PRODUCT, "categoryId": CATEGORY}
                    rows.append({"entity": entity, "ids": [link], "operation": "delete"})
                    self.unlinked = not self.keeps_links
                elif self.reports_not_found:
                    not_found[entity] = [r["id"] for r in payload]
                else:
                    return err("not_found", "not found")
                continue
            for number, record in enumerate(payload):
                if "taxRatte" in record:
                    details: JsonObject = {"suggestion": "taxRate"}
                    if self.names_operation:
                        details["operation"] = key
                    message = f'operation "{key}", record {offset + number}, /taxRatte: Unknown field "taxRatte"'
                    return err("unknown_field", message, details)
                if entity == "product" and "id" not in record:
                    violations: list[object] = [
                        {"pointer": p, "operation": key if self.places_violations else None, "recordIndex": 0}
                        for p in S.PRODUCT_REQUIRED
                    ]
                    return err("write_failed", "4 errors while writing", {"violations": violations})
                known = created if self.resolves_in_batch else set[str]()
                if "taxId" in record and record["taxId"] not in known:
                    if self.refuses_broken or not self.resolves_in_batch:
                        message = 'The field "taxId" on "product" references a missing "tax" entity or version.'
                        return err("reference_not_found", message)
                record_id = str(record.get("id", "generated"))
                if entity == "tax":
                    created.add(record_id)
                rows.append(
                    {"entity": entity, "ids": [record_id], "operation": "update" if entity == "product" else "insert"}
                )
                if entity == "product" and "name" in record and self.reports_translation:
                    translation = {"productId": record_id, "languageId": LANGUAGE}
                    rows.append({"entity": "product_translation", "ids": [translation], "operation": "update"})
            offset += len(payload)
        if not self.rolls_back:
            self.written |= created
        meta: JsonObject = {"dryRun": True}
        if self.echoes_options:
            meta |= {
                "indexingBehavior": str(args.get("indexingBehavior") or "default"),
                "skipTriggerFlow": bool(args.get("skipTriggerFlow", False)),
            }
        return ok({"results": cast(list[object], rows), "notFound": not_found or []}, meta)

    def read(self, args: JsonObject) -> ToolOutcome:
        record = str(args["id"])
        if record in self.written:
            return ok({"id": record})
        return err("not_found", f'Entity "{args["entity"]}" with ID "{record}" not found.')

    def search(self, args: JsonObject) -> list[object]:
        if args["entity"] == "product":
            return [{"id": PRODUCT, "categoryIds": [CATEGORY]}]
        return [] if self.unlinked else [{"id": CATEGORY}]


def run(
    monkeypatch: pytest.MonkeyPatch,
    lane: Lane,
    has_sync: bool = True,
    product: str = PRODUCT,
    linked: bool = True,
) -> dict[str, tuple[str, str]]:
    calls: list[tuple[str, JsonObject]] = []

    def call(_session: str, tool: str, args: JsonObject, endpoint: Endpoint = EP) -> McpResponse:
        assert endpoint is EP
        if tool == S.SYNC:
            assert args["dryRun"] is True, "a sync call left dryRun"
        calls.append((tool, args))
        return {}

    def read(_resp: McpResponse) -> ToolOutcome:
        tool, args = calls[-1]
        return lane.read(args) if tool == S.READ else lane.sync(args)

    def rows(_resp: McpResponse, _key: str = "") -> list[object]:
        tool, args = calls[-1]
        assert tool == S.SEARCH
        return lane.search(args) if linked or args["entity"] != "product" else []

    params = {S.SYNC: {"operations"}} if has_sync else {}
    monkeypatch.setattr(S, "parameters", const(params))
    monkeypatch.setattr(S, "mcp_init", const(("s-1", "")))
    monkeypatch.setattr(S.lane, "first_entity_id", const(product))
    monkeypatch.setattr(S.lane, "data_rows", rows)
    monkeypatch.setattr(S, "mcp_call", call)
    monkeypatch.setattr(S, "read_result", read)
    rep = Reporter("x", color=False)
    S.verify_sync(rep, EP)
    return {r["label"]: (r["status"], str(r.get("error") or r.get("reason") or "")) for r in rep.records}


def test_everything_passes_on_the_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(monkeypatch, Lane()) == dict.fromkeys(S.LABELS, ("pass", ""))


def test_a_server_without_sync_skips_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane(), has_sync=False)

    assert {status for status, _ in results.values()} == {"skipped"}
    assert set(results) == set(S.LABELS)
    assert "#22035" in results[S.ROLLBACK][1]


def test_a_lane_without_products_skips_only_the_checks_that_need_one(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane(), product="", linked=False)

    skipped = {label for label, (status, _) in results.items() if status == "skipped"}
    assert skipped == {S.TRANSLATION, S.REFERENCE, S.BROKEN_REFERENCE, S.MAPPING_DELETE}
    assert {results[label][0] for label in set(S.LABELS) - skipped} == {"pass"}


@pytest.mark.parametrize(
    "lane,failed",
    [
        (Lane(rolls_back=False), {S.ROLLBACK, S.REFERENCE, S.BROKEN_REFERENCE}),
        (Lane(reports_translation=False), {S.TRANSLATION}),
        (Lane(resolves_in_batch=False), {S.REFERENCE}),
        (Lane(refuses_broken=False), {S.BROKEN_REFERENCE}),
        (Lane(places_violations=False), {S.REQUIRED}),
        (Lane(names_operation=False), {S.FIELD_ERROR}),
        (Lane(deletes_by_criteria=False), {S.MAPPING_DELETE}),
        (Lane(keeps_links=False), {S.MAPPING_DELETE}),
        (Lane(reports_not_found=False), {S.NOT_FOUND}),
        (Lane(refuses_unknown_action=False), {S.MALFORMED}),
        (Lane(echoes_options=False), {S.OPTIONS}),
    ],
)
def test_each_check_notices_its_regression(monkeypatch: pytest.MonkeyPatch, lane: Lane, failed: set[str]) -> None:
    results = run(monkeypatch, lane)

    assert {label for label, (status, _) in results.items() if status == "fail"} == failed


def test_the_mapping_delete_names_which_way_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    status, error = run(monkeypatch, Lane(deletes_by_criteria=False))[S.MAPPING_DELETE]

    assert status == "fail"
    assert error.startswith("by criteria: no delete of")
    assert "by keys" not in error


def test_not_found_reads_an_empty_list_as_nothing() -> None:
    outcome = ok({"results": [], "notFound": []})

    assert S.not_found(outcome, "tax") == []
    assert S.reported(outcome, "tax", "delete") == []


def test_a_sync_that_fails_every_call_fails_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, Lane(broken=True))

    assert {status for status, _ in results.values()} == {"fail"}
    assert all("internal_error" in error or "unexpectedly" in error for _, error in results.values())
