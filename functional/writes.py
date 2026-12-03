"""What the Admin API write tools refuse, and how they say so (MCP iteration 5).

Iteration 5 (shopware/shopware#22035) made entity-upsert strict about what it
writes. A dry run is enough for every check here, so nothing is written:

  mode            mode="create" on a stored record and mode="update" on a missing
                  one are refused instead of silently doing the other
  unknown field   a field the entity does not have fails with `unknown_field`
                  and names the closest field
  system fields   createdAt may be set when a record is created, never on an
                  update and never on a nested record; updatedAt never. Each
                  fails with `read_only_field` and the pointer to the field
  storedValues    entity-schema's includeStoredValues adds storedValues only on
                  request, and only values the field's allowedValues do not name

A server from before iteration 5 has no `mode` parameter on entity-upsert and no
`includeStoredValues` on entity-schema. The server's own input schema says which,
so an older build is one skip per check naming the issue, not a failure.
"""

import json
from collections.abc import Callable

import lane
from eval.result_schema import JsonObject, as_list, as_object
from functional.reporting import Reporter
from mcp_client import ALL_TOOLSETS, Endpoint, mcp_call, mcp_init, mcp_tools_list_all
from mcp_result import ToolOutcome, read_result

UPSERT = "shopware-entity-upsert"
SCHEMA = "shopware-entity-schema"
SYSTEM_TIME = "2020-01-01T00:00:00+00:00"
PHANTOM = "0" * 31 + "2"
PREDATES = (
    "this server's {tool} has no {param!r} parameter: shopware/shopware#22035 (MCP iteration 5) is not on this build"
)

MODE_CREATE = "entity-upsert mode=create refuses a stored record"
MODE_UPDATE = "entity-upsert mode=update refuses a missing record"
UNKNOWN_FIELD = "entity-upsert names the closest field for an unknown one"
CREATED_ON_CREATE = "entity-upsert accepts createdAt on a new record"
CREATED_ON_UPDATE = "entity-upsert refuses createdAt on an update"
CREATED_NESTED = "entity-upsert refuses createdAt on a nested record"
UPDATED_AT = "entity-upsert refuses updatedAt"
STORED_VALUES = "entity-schema adds storedValues only on request, and only unlisted ones"

UPSERT_LABELS = (
    MODE_CREATE,
    MODE_UPDATE,
    UNKNOWN_FIELD,
    CREATED_ON_CREATE,
    CREATED_ON_UPDATE,
    CREATED_NESTED,
    UPDATED_AT,
)

# Categories carry two non-strict allowedValues fields (type, linkType) on any
# install, so the shape check always has something to look at.
STORED_VALUES_ENTITY = "category"


def parameters(endpoint: Endpoint) -> dict[str, set[str]]:
    """Every tool's input parameter names, read off `?toolsets=all`."""
    pinned = endpoint.with_toolsets(ALL_TOOLSETS)
    session, _ = mcp_init(endpoint=pinned)
    tools = mcp_tools_list_all(session, endpoint=pinned)
    return {str(t.get("name", "")): set(as_object(as_object(t.get("inputSchema")).get("properties"))) for t in tools}


def refusal(outcome: ToolOutcome, code: str, *fragments: str) -> str | None:
    """None when `outcome` is the refusal expected, else what it was instead."""
    if outcome.error is None:
        return f"accepted, expected {code}: {outcome.text[:200]}"
    if outcome.error.code != code:
        return f"{outcome.error.code}, expected {code}: {outcome.error.message[:200]}"
    missing = [f for f in fragments if f not in outcome.error.message]
    if missing:
        return f"{code} without {missing}: {outcome.error.message[:200]}"
    return None


def verify_writes(rep: Reporter, endpoint: Endpoint) -> None:
    rep.section("Strict writes (admin, MCP iteration 5)")
    params = parameters(endpoint)
    session, _ = mcp_init(endpoint=endpoint)
    _verify_upsert(rep, session, endpoint, params.get(UPSERT, set()))
    _verify_stored_values(rep, session, endpoint, params.get(SCHEMA, set()))


def _verify_upsert(rep: Reporter, session: str, endpoint: Endpoint, upsert_params: set[str]) -> None:
    if "mode" not in upsert_params:
        for label in UPSERT_LABELS:
            rep.check_skip(label, PREDATES.format(tool=UPSERT, param="mode"))
        return
    product = lane.first_entity_id(session, endpoint, "product")
    tax = lane.first_entity_id(session, endpoint, "tax")

    def upsert(entity: str, payload: JsonObject, mode: str = "") -> ToolOutcome:
        args: JsonObject = {"entity": entity, "payload": json.dumps(payload), "dryRun": True}
        if mode:
            args["mode"] = mode
        return read_result(mcp_call(session, UPSERT, args, endpoint=endpoint))

    def expect(label: str, needs: str, problem: Callable[[], str | None]) -> None:
        if not needs:
            rep.check_skip(label, "no record on this lane to write against")
            return
        if (error := problem()) is None:
            rep.check_pass(label)
        else:
            rep.check_fail(label, error)

    expect(
        MODE_CREATE,
        product,
        lambda: refusal(upsert("product", {"id": product, "stock": 1}, "create"), "invalid_arguments", '"create"'),
    )
    expect(
        MODE_UPDATE,
        "phantom",
        lambda: refusal(upsert("tax", {"id": PHANTOM, "name": "x"}, "update"), "invalid_arguments", '"update"'),
    )
    expect(
        UNKNOWN_FIELD,
        product,
        lambda: refusal(upsert("product", {"id": product, "stok": 1}), "unknown_field", "/stok", '"stock"'),
    )

    def created_on_create() -> str | None:
        outcome = upsert("tax", {"name": "mcp-evals probe", "taxRate": 3, "createdAt": SYSTEM_TIME})
        if outcome.error is not None:
            return f"refused: {outcome.error.code}: {outcome.error.message[:200]}"
        return None if '"insert"' in outcome.text else f"no insert reported: {outcome.text[:200]}"

    expect(CREATED_ON_CREATE, "new", created_on_create)
    expect(
        CREATED_ON_UPDATE,
        tax,
        lambda: refusal(upsert("tax", {"id": tax, "createdAt": SYSTEM_TIME}), "read_only_field", "/createdAt"),
    )
    expect(
        CREATED_NESTED,
        product,
        lambda: refusal(
            upsert("product", {"id": product, "manufacturer": {"name": "mcp-evals probe", "createdAt": SYSTEM_TIME}}),
            "read_only_field",
            "/manufacturer/createdAt",
        ),
    )
    expect(
        UPDATED_AT,
        tax,
        lambda: refusal(upsert("tax", {"id": tax, "updatedAt": SYSTEM_TIME}), "read_only_field", "/updatedAt"),
    )


def _fields(outcome: ToolOutcome) -> list[JsonObject]:
    return [as_object(f) for f in as_list(as_object(outcome.envelope.get("data")).get("fields"))]


def _listed_and_stored(field: JsonObject) -> list[str]:
    """Values a field reports as stored although its allowedValues name them."""
    stored = set(map(str, as_list(field.get("storedValues"))))
    return sorted(stored & set(map(str, as_list(field.get("allowedValues")))))


def _verify_stored_values(rep: Reporter, session: str, endpoint: Endpoint, schema_params: set[str]) -> None:
    if "includeStoredValues" not in schema_params:
        rep.check_skip(STORED_VALUES, PREDATES.format(tool=SCHEMA, param="includeStoredValues"))
        return

    def schema(include: bool) -> ToolOutcome:
        args: JsonObject = {"entity": STORED_VALUES_ENTITY, "includeStoredValues": include}
        return read_result(mcp_call(session, SCHEMA, args, endpoint=endpoint))

    plain, full = schema(False), schema(True)
    if failed := plain.failure or full.failure:
        rep.check_fail(STORED_VALUES, f"entity-schema {STORED_VALUES_ENTITY} failed: {failed}")
        return
    leaked = [str(f.get("name")) for f in _fields(plain) if "storedValues" in f]
    listed = [f"{f.get('name')}: {both}" for f in _fields(full) if (both := _listed_and_stored(f))]
    if not _fields(full):
        rep.check_fail(STORED_VALUES, f"no fields in the {STORED_VALUES_ENTITY} schema")
    elif leaked:
        rep.check_fail(STORED_VALUES, f"storedValues without includeStoredValues on {leaked}")
    elif listed:
        rep.check_fail(STORED_VALUES, f"storedValues repeat allowedValues: {listed}")
    else:
        rep.check_pass(STORED_VALUES)
