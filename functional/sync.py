"""What entity-sync does with a batch, beyond reaching the writer (MCP iteration 5).

The check table (functional/checks.py) proves one tax insert reaches the writer,
and functional/writes.py what sync suggests for an unknown entity. This covers
the batch itself, one entity shape at a time rather than one entity name at a
time, because sync hands every operation to the same sync service and a second
flat entity would only test that again. Every call is a dry run:

  rollback        a record the dry run reports as inserted is not found after
  translations    an update of a translated field reports the record and its
                  translation row
  references      a record may reference one created earlier in the same batch;
                  a reference to a missing record refuses the whole batch with
                  `reference_not_found`, naming the field and the entity, and
                  writes neither record. The refusal names no operation and no
                  record: core clears both for foreign-key errors on purpose
                  (docs/plans/mcp-iteration-5-open.md, item 6), so this check
                  does not ask for them, and does not forbid them either
  required        a new product without its required fields is refused with one
                  violation per field, each naming the operation key and record
  field errors    an unknown field in a later operation names that operation and
                  the closest field
  mapping delete  a product_category link is deleted by its two keys and by
                  criteria, and is still there after
  not found       a delete of a missing id is reported under notFound, not refused
  malformed       operations that are not JSON, or name an unknown action, are
                  `invalid_arguments`
  options         indexingBehavior and skipTriggerFlow come back in `_meta`

What a dry run cannot show (all or nothing on commit, dry run equal to the real
run, flows) stays manual in docs/coverage.md: it needs a commit.
"""

import json
import secrets
from collections.abc import Callable

import lane
from eval.result_schema import JsonObject, as_list, as_object
from functional.reporting import Reporter
from functional.writes import PREDATES, SYNC, parameters
from mcp_client import Endpoint, mcp_call, mcp_init
from mcp_result import ToolOutcome, read_result

READ = "shopware-entity-read"
SEARCH = "shopware-entity-search"
PHANTOM = "0" * 31 + "3"

ROLLBACK = "entity-sync dry run stores nothing: a record it reports as inserted is not found after"
TRANSLATION = "entity-sync dry run reports an update of a translated field on the record and its translation"
REFERENCE = "entity-sync dry run resolves a reference to a record created earlier in the batch"
BROKEN_REFERENCE = "entity-sync refuses a batch with a missing reference as reference_not_found and writes nothing"
REQUIRED = "entity-sync names every required field a new product lacks, with operation and record"
FIELD_ERROR = "entity-sync names the operation and the closest field for an unknown field in a later operation"
MAPPING_DELETE = "entity-sync dry run deletes a product_category link by its keys and by criteria, and keeps it"
NOT_FOUND = "entity-sync dry run reports a delete of a missing id under notFound"
MALFORMED = "entity-sync refuses operations that are not JSON or name an unknown action as invalid_arguments"
OPTIONS = "entity-sync dry run echoes indexingBehavior and skipTriggerFlow in _meta"

LABELS = (
    ROLLBACK,
    TRANSLATION,
    REFERENCE,
    BROKEN_REFERENCE,
    REQUIRED,
    FIELD_ERROR,
    MAPPING_DELETE,
    NOT_FOUND,
    MALFORMED,
    OPTIONS,
)

# What a product cannot be created without, on any install.
PRODUCT_REQUIRED = ("/taxId", "/price", "/productNumber", "/stock")

# A parent product with category links of its own. A variant reports its
# parent's categoryIds through inheritance, but its own product_category rows
# are empty, so a delete by its id would find nothing to delete.
LINKED_PRODUCT: JsonObject = {
    "filter": [
        {"type": "equals", "field": "parentId", "value": None},
        {"type": "not", "operator": "and", "queries": [{"type": "equals", "field": "categoryIds", "value": None}]},
    ],
    "includes": {"product": ["id", "categoryIds"]},
}


def results(outcome: ToolOutcome) -> list[JsonObject]:
    return [as_object(r) for r in as_list(as_object(outcome.data).get("results"))]


def reported(outcome: ToolOutcome, entity: str, operation: str) -> list[object]:
    """The ids the dry run says it would `operation` on `entity`."""
    return [
        i
        for r in results(outcome)
        if r.get("entity") == entity and r.get("operation") == operation
        for i in as_list(r.get("ids"))
    ]


def not_found(outcome: ToolOutcome, entity: str) -> list[object]:
    # An empty notFound arrives as a list (PHP's empty array), a filled one as a map.
    return as_list(as_object(as_object(outcome.data).get("notFound")).get(entity))


def verify_sync(rep: Reporter, endpoint: Endpoint) -> None:
    rep.section("entity-sync batches (admin, MCP iteration 5)")
    if SYNC not in parameters(endpoint):
        for label in LABELS:
            rep.check_skip(label, PREDATES.format(tool=SYNC, param="operations"))
        return
    session, _ = mcp_init(endpoint=endpoint)

    def sync(operations: object, **options: object) -> ToolOutcome:
        raw = operations if isinstance(operations, str) else json.dumps(operations)
        args: JsonObject = {"operations": raw, "dryRun": True, **options}
        return read_result(mcp_call(session, SYNC, args, endpoint=endpoint))

    def stored(entity: str, record_id: str) -> str | None:
        """None when `record_id` is absent, else what entity-read answered."""
        outcome = read_result(mcp_call(session, READ, {"entity": entity, "id": record_id}, endpoint=endpoint))
        if outcome.error is not None and outcome.error.code == "not_found":
            return None
        return f"{entity} {record_id} is there after the dry run: {(outcome.failure or outcome.text)[:120]}"

    def expect(label: str, needs: str, problem: Callable[[], str | None]) -> None:
        if not needs:
            rep.check_skip(label, "no product on this lane to write against")
            return
        if (error := problem()) is None:
            rep.check_pass(label)
        else:
            rep.check_fail(label, error)

    product = lane.first_entity_id(session, endpoint, "product")
    new_tax = secrets.token_hex(16)

    def rollback() -> str | None:
        outcome = sync([{"entity": "tax", "action": "upsert", "payload": [{"id": new_tax, "name": "p", "taxRate": 7}]}])
        if outcome.failure:
            return f"refused: {outcome.failure[:200]}"
        if new_tax not in reported(outcome, "tax", "insert"):
            return f"no insert of {new_tax} reported: {outcome.text[:200]}"
        return stored("tax", new_tax)

    expect(ROLLBACK, "new", rollback)

    def translation() -> str | None:
        outcome = sync([{"entity": "product", "action": "upsert", "payload": [{"id": product, "name": "mcp-evals"}]}])
        if outcome.failure:
            return f"refused: {outcome.failure[:200]}"
        if product not in reported(outcome, "product", "update"):
            return f"no update of product {product} reported: {outcome.text[:200]}"
        if not reported(outcome, "product_translation", "update"):
            return f"no product_translation update reported: {outcome.text[:200]}"
        return None

    expect(TRANSLATION, product, translation)

    def with_tax(tax_id: str) -> list[JsonObject]:
        return [
            {"entity": "tax", "action": "upsert", "payload": [{"id": new_tax, "name": "p", "taxRate": 7}]},
            {"entity": "product", "action": "upsert", "payload": [{"id": product, "taxId": tax_id}]},
        ]

    def reference() -> str | None:
        outcome = sync(with_tax(new_tax))
        if outcome.failure:
            return f"refused: {outcome.failure[:200]}"
        if new_tax not in reported(outcome, "tax", "insert") or product not in reported(outcome, "product", "update"):
            return f"expected a tax insert and a product update: {outcome.text[:200]}"
        return stored("tax", new_tax)

    expect(REFERENCE, product, reference)

    def broken_reference() -> str | None:
        outcome = sync(with_tax(PHANTOM))
        if outcome.error is None:
            return f"accepted, expected reference_not_found: {outcome.text[:200]}"
        if outcome.error.code != "reference_not_found":
            return f"{outcome.error.code}, expected reference_not_found: {outcome.error.message[:200]}"
        missing = [f for f in ('"taxId"', '"product"', '"tax"') if f not in outcome.error.message]
        if missing:
            return f"reference_not_found without {missing}: {outcome.error.message[:200]}"
        return stored("tax", new_tax)

    expect(BROKEN_REFERENCE, product, broken_reference)

    def required() -> str | None:
        outcome = sync([{"key": "products", "entity": "product", "action": "upsert", "payload": [{"name": "p"}]}])
        if outcome.error is None:
            return f"accepted a product without required fields: {outcome.text[:200]}"
        violations = [as_object(v) for v in as_list(outcome.error.details.get("violations"))]
        pointers = {str(v.get("pointer")) for v in violations}
        if lacking := [p for p in PRODUCT_REQUIRED if p not in pointers]:
            return f"{outcome.error.code} without a violation for {lacking}: {outcome.error.message[:200]}"
        unplaced = [
            v.get("pointer") for v in violations if v.get("operation") != "products" or v.get("recordIndex") != 0
        ]
        if unplaced:
            return f"violations not placed at operation products, record 0: {unplaced}"
        return None

    expect(REQUIRED, "new", required)

    def field_error() -> str | None:
        outcome = sync(
            [
                {"key": "brands", "entity": "product_manufacturer", "action": "upsert", "payload": [{"name": "a"}]},
                {
                    "key": "taxes",
                    "entity": "tax",
                    "action": "upsert",
                    "payload": [{"name": "t", "taxRate": 1}, {"name": "u", "taxRatte": 2}],
                },
            ]
        )
        if outcome.error is None:
            return f"accepted an unknown field: {outcome.text[:200]}"
        if outcome.error.code != "unknown_field":
            return f"{outcome.error.code}, expected unknown_field: {outcome.error.message[:200]}"
        details = outcome.error.details
        if details.get("operation") != "taxes" or details.get("suggestion") != "taxRate":
            return f"details {json.dumps(details)[:200]}, expected operation taxes and suggestion taxRate"
        if "/taxRatte" not in outcome.error.message:
            return f"no /taxRatte pointer in the message: {outcome.error.message[:200]}"
        return None

    expect(FIELD_ERROR, "new", field_error)
    _mapping_delete(rep, session, endpoint, sync)

    def phantom_delete() -> str | None:
        outcome = sync([{"entity": "tax", "action": "delete", "payload": [{"id": PHANTOM}]}])
        if outcome.failure:
            return f"refused: {outcome.failure[:200]}"
        if PHANTOM not in not_found(outcome, "tax") or reported(outcome, "tax", "delete"):
            return f"expected {PHANTOM} under notFound and no delete: {outcome.text[:200]}"
        return None

    expect(NOT_FOUND, "phantom", phantom_delete)

    def malformed() -> str | None:
        problems: list[str] = []
        for what, outcome, fragment in (
            ("not JSON", sync("[{not json"), '"operations"'),
            (
                "action merge",
                sync([{"entity": "tax", "action": "merge", "payload": [{"name": "p", "taxRate": 1}]}]),
                '"action"',
            ),
        ):
            if outcome.error is None or outcome.error.code != "invalid_arguments":
                problems.append(f"{what}: {(outcome.failure or outcome.text)[:120]}")
            elif fragment not in outcome.error.message:
                problems.append(f"{what}: no {fragment} in {outcome.error.message[:120]}")
        return "; ".join(problems) or None

    expect(MALFORMED, "none", malformed)

    def options() -> str | None:
        outcome = sync(
            [{"entity": "tax", "action": "upsert", "payload": [{"name": "p", "taxRate": 7}]}],
            indexingBehavior="use-queue-indexing",
            skipTriggerFlow=True,
        )
        if outcome.failure:
            return f"refused: {outcome.failure[:200]}"
        meta = outcome.meta
        wanted: JsonObject = {"dryRun": True, "indexingBehavior": "use-queue-indexing", "skipTriggerFlow": True}
        if any(meta.get(k) != v for k, v in wanted.items()):
            return f"_meta {json.dumps(meta)[:200]}, expected {json.dumps(wanted)}"
        return None

    expect(OPTIONS, "none", options)


def linked_pair(session: str, endpoint: Endpoint) -> tuple[str, str]:
    """A parent product and one category it is linked to itself, or two empty strings."""
    args: JsonObject = {"entity": "product", "limit": 1, "criteria": json.dumps(LINKED_PRODUCT)}
    rows = lane.data_rows(mcp_call(session, SEARCH, args, endpoint=endpoint))
    if not rows:
        return "", ""
    row = as_object(rows[0])
    categories = as_list(row.get("categoryIds"))
    return (str(row.get("id", "")), str(categories[0])) if categories else ("", "")


def still_linked(session: str, endpoint: Endpoint, product: str, category: str) -> bool:
    criteria: JsonObject = {
        "filter": [
            {"type": "equals", "field": "id", "value": category},
            {"type": "equals", "field": "products.id", "value": product},
        ],
        "includes": {"category": ["id"]},
    }
    args: JsonObject = {"entity": "category", "limit": 1, "criteria": json.dumps(criteria)}
    return bool(lane.data_rows(mcp_call(session, SEARCH, args, endpoint=endpoint)))


def _mapping_delete(rep: Reporter, session: str, endpoint: Endpoint, sync: Callable[..., ToolOutcome]) -> None:
    product, category = linked_pair(session, endpoint)
    if not product:
        rep.check_skip(MAPPING_DELETE, "no parent product with a category link of its own on this lane")
        return
    link: JsonObject = {"productId": product, "categoryId": category}
    by_keys = sync([{"entity": "product_category", "action": "delete", "payload": [link]}])
    by_criteria = sync(
        [
            {
                "entity": "product_category",
                "action": "delete",
                "criteria": [{"type": "equals", "field": "productId", "value": product}],
            }
        ]
    )
    problems: list[str] = []
    for what, outcome in (("by keys", by_keys), ("by criteria", by_criteria)):
        if outcome.failure:
            problems.append(f"{what}: refused: {outcome.failure[:120]}")
        elif link not in reported(outcome, "product_category", "delete"):
            problems.append(f"{what}: no delete of {json.dumps(link)} reported: {outcome.text[:120]}")
    if not still_linked(session, endpoint, product, category):
        problems.append(f"product {product} is no longer in category {category} after the dry runs")
    if problems:
        rep.check_fail(MAPPING_DELETE, "; ".join(problems))
    else:
        rep.check_pass(MAPPING_DELETE)
