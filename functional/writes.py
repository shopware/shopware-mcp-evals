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
  unknown entity  sync, upsert, delete, read, search, aggregate and schema answer
                  an entity name the server does not know with
                  `invalid_arguments` and the entity meant in
                  `details.suggestion`: a short name, a plural, a mapping typo.
                  Never a translation entity, and nothing for a name longer than
                  any table name
  transitions     a state-transition dry run checks a record's first transition
                  and leaves its later ones to the commit (`actionValid: null`),
                  and tells an available transition from an unavailable one
                  without refusing the preview

A server from before iteration 5 has no `mode` parameter on entity-upsert and no
`includeStoredValues` on entity-schema. The server's own input schema says which,
so an older build is one skip per check naming the issue, not a failure.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass

import lane
from eval.result_schema import JsonObject, as_list, as_object
from functional.reporting import Reporter
from mcp_client import ALL_TOOLSETS, Endpoint, mcp_call, mcp_init, mcp_tools_list_all
from mcp_result import ToolOutcome, read_result

UPSERT = "shopware-entity-upsert"
SCHEMA = "shopware-entity-schema"
SYNC = "shopware-entity-sync"
DELETE = "shopware-entity-delete"
READ = "shopware-entity-read"
SEARCH = "shopware-entity-search"
AGGREGATE = "shopware-entity-aggregate"
TRANSITION = "shopware-state-transition"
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
RATE_FIELD = 'entity-upsert suggests taxRate for field "rate" on tax'
SAME_RECORD = "state-transition dry run leaves a record's later transitions to the commit (actionValid null)"
MIXED = "state-transition dry run tells an available transition from an unavailable one"
UNAVAILABLE = "mcp-evals-no-such-action"

UPSERT_LABELS = (
    MODE_CREATE,
    MODE_UPDATE,
    UNKNOWN_FIELD,
    CREATED_ON_CREATE,
    CREATED_ON_UPDATE,
    CREATED_NESTED,
    UPDATED_AT,
)

# Anything that does not end in this is no translation entity.
TRANSLATION = "_translation"
# MySQL caps a table name at 64 characters, so a longer name is no near miss.
TOO_LONG = "product_manufacturer_" * 4


@dataclass(frozen=True)
class UnknownEntity:
    """An entity name the server does not know, and what it should suggest.

    `expected` is the entity, None for no suggestion at all, or TRANSLATION for
    "anything but a translation entity".
    """

    name: str
    expected: str | None
    label: str


UNKNOWN_ENTITIES: tuple[UnknownEntity, ...] = (
    UnknownEntity(
        "manufacturer",
        "product_manufacturer",
        'unknown entity "manufacturer": every entity tool suggests product_manufacturer',
    ),
    UnknownEntity("products", "product", 'unknown entity "products": every entity tool suggests product'),
    UnknownEntity(
        "product_categry",
        "product_category",
        'unknown entity "product_categry": every entity tool suggests product_category',
    ),
    UnknownEntity(
        "product_translaton",
        TRANSLATION,
        'unknown entity "product_translaton": no entity tool suggests a translation entity',
    ),
    UnknownEntity(TOO_LONG, None, "unknown entity over 64 characters: no entity tool suggests anything"),
    # Known failure: the typo rule picks tax_rule, a country-specific override.
    UnknownEntity("tax_rate", "tax", 'unknown entity "tax_rate": every entity tool suggests tax'),
)


def unknown_entity_args(tool: str, entity: str) -> JsonObject:
    """A call naming `entity`, dry run wherever the tool writes."""
    match tool:
        case "shopware-entity-sync":
            operation = {"entity": entity, "action": "upsert", "payload": [{"name": "mcp-evals probe"}]}
            return {"operations": json.dumps([operation]), "dryRun": True}
        case "shopware-entity-upsert":
            return {"entity": entity, "payload": json.dumps({"name": "mcp-evals probe"}), "dryRun": True}
        case "shopware-entity-delete":
            return {"entity": entity, "ids": json.dumps([PHANTOM]), "dryRun": True}
        case "shopware-entity-read":
            return {"entity": entity, "id": PHANTOM}
        case "shopware-entity-aggregate":
            return {"entity": entity, "aggregations": json.dumps([{"name": "total", "type": "count", "field": "id"}])}
        case "shopware-entity-search":
            return {"entity": entity, "limit": 1}
        case _:
            return {"entity": entity}


ENTITY_TOOLS = (SYNC, UPSERT, DELETE, READ, SEARCH, AGGREGATE, SCHEMA)


def suggested(outcome: ToolOutcome, code: str) -> tuple[str | None, str | None]:
    """The suggestion a refusal with `code` carries, or what came back instead."""
    if outcome.error is None:
        return None, f"accepted, expected {code}: {outcome.text[:120]}"
    if outcome.error.code != code:
        return None, f"{outcome.error.code}, expected {code}: {outcome.error.message[:120]}"
    value = outcome.error.details.get("suggestion")
    return (None if value is None else str(value)), None


def suggestion_problem(suggestion: str | None, expected: str | None) -> str | None:
    said = "no suggestion" if suggestion is None else f'suggests "{suggestion}"'
    if expected == TRANSLATION:
        return said if suggestion is not None and suggestion.endswith(TRANSLATION) else None
    return None if suggestion == expected else said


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
    _verify_unknown_entities(rep, session, endpoint, params)
    _verify_transitions(rep, session, endpoint, TRANSITION in params)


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


def _verify_unknown_entities(rep: Reporter, session: str, endpoint: Endpoint, params: dict[str, set[str]]) -> None:
    if "mode" not in params.get(UPSERT, set()):
        for case in UNKNOWN_ENTITIES:
            rep.check_skip(case.label, PREDATES.format(tool=UPSERT, param="mode"))
        rep.check_skip(RATE_FIELD, PREDATES.format(tool=UPSERT, param="mode"))
        return
    tools = [tool for tool in ENTITY_TOOLS if tool in params]
    for case in UNKNOWN_ENTITIES:
        if not tools:
            rep.check_skip(case.label, "no entity tool on this server")
            continue
        problems: list[str] = []
        for tool in tools:
            outcome = read_result(mcp_call(session, tool, unknown_entity_args(tool, case.name), endpoint=endpoint))
            suggestion, refused = suggested(outcome, "invalid_arguments")
            if problem := refused or suggestion_problem(suggestion, case.expected):
                problems.append(f"{tool.removeprefix('shopware-')}: {problem}")
        if problems:
            rep.check_fail(case.label, "; ".join(problems))
        else:
            rep.check_pass(case.label)

    payload = json.dumps({"name": "Reduced", "rate": 7})
    args: JsonObject = {"entity": "tax", "payload": payload, "dryRun": True}
    suggestion, refused = suggested(read_result(mcp_call(session, UPSERT, args, endpoint=endpoint)), "unknown_field")
    if problem := refused or suggestion_problem(suggestion, "taxRate"):
        rep.check_fail(RATE_FIELD, problem)
    else:
        rep.check_pass(RATE_FIELD)


def _previews(outcome: ToolOutcome) -> list[JsonObject]:
    return [as_object(t) for t in as_list(as_object(outcome.data).get("transitions"))]


def _verify_transitions(rep: Reporter, session: str, endpoint: Endpoint, listed: bool) -> None:
    if not listed:
        for label in (SAME_RECORD, MIXED):
            rep.check_skip(label, f"no {TRANSITION} on this server: shopware/shopware#22035 is not on this build")
        return
    orders = lane.entity_ids(session, endpoint, "order", 2)
    if len(orders) < 2:
        for label in (SAME_RECORD, MIXED):
            rep.check_skip(label, "fewer than two orders on this lane to preview transitions of")
        return
    order, other = orders[0], orders[1]

    def preview(*items: tuple[str, str]) -> ToolOutcome:
        transitions = [{"entity": "order", "id": record, "action": action} for record, action in items]
        args: JsonObject = {"transitions": json.dumps(transitions), "dryRun": True}
        return read_result(mcp_call(session, TRANSITION, args, endpoint=endpoint))

    probe = preview((order, UNAVAILABLE))
    available = [
        str(as_object(t).get("actionName")) for p in _previews(probe) for t in as_list(p.get("availableTransitions"))
    ]
    if probe.failure or not available:
        for label in (SAME_RECORD, MIXED):
            rep.check_fail(label, f"no available transition of order {order}: {probe.failure or probe.text[:200]}")
        return
    action = available[0]

    same = preview((order, action), (order, UNAVAILABLE))
    valid = [p.get("actionValid") for p in _previews(same)]
    if same.failure:
        rep.check_fail(SAME_RECORD, f"refused: {same.failure[:200]}")
    elif valid != [True, None]:
        rep.check_fail(SAME_RECORD, f"actionValid {valid}, expected [True, None]: {same.text[:200]}")
    else:
        rep.check_pass(SAME_RECORD)

    mixed = preview((order, action), (other, UNAVAILABLE))
    valid = [p.get("actionValid") for p in _previews(mixed)]
    if mixed.failure:
        rep.check_fail(MIXED, f"refused: {mixed.failure[:200]}")
    elif valid != [True, False]:
        rep.check_fail(MIXED, f"actionValid {valid}, expected [True, False]: {mixed.text[:200]}")
    else:
        rep.check_pass(MIXED)
