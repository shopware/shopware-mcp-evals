# Claude.ai on SaaS staging · 15–16 December 2026

[Results and improvement handoff on PR 147](https://github.com/shopware/shopware-mcp-evals/pull/147#issuecomment-7737592275)

[Engineering handoff](#engineering-handoff) · [Verification commands](#verification-commands) · [Manual prompts](#prompts-for-the-next-run)

> **Status (2026-12-22).** Links are pinned to evals `474b6b8` and Shopware `15aee911298c`.
> Done since: both items under [Related review work](#related-review-work) (`35720b3`, `ea65e59`) and the decline handling in P2 (`ea65e59`).
> What is still open is tracked in [`mcp-iteration-5-open.md`](mcp-iteration-5-open.md).

**The [manual Claude.ai connection check](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/docs/coverage.md#L175) passed.**
We approved the real Shopware Administration consent page with the public OAuth client `claude-ai`, connected to `/api/_mcp?toolsets=all` and saw 22 Core and Commercial tools in Claude.
Authenticated reads and dry runs worked.

On 15 December we used the Claude.ai web connector in one continuing chat (Sonnet 5.5, medium) against [Shopware `15aee911298c`](https://github.com/shopware/shopware/commit/15aee911298ce48d5dfb8546ad3eff1c8694197b).
The [evals pin](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/shopware.sha) was `6f5800dca3d`.
On 16 December the same chat resumed case 12 and ran cases 13–20 without a new sign-in.
We did not independently verify the deployed revision on the second day.
These are manual observations with conversation history and all toolsets available.
Case 20 measures two explicit server searches only.
Default discovery and CI pass rates remain unmeasured.
All write-capable calls covered below used `dryRun: true`.

## What the expanded tool calls showed

| Check | Evidence |
| --- | --- |
| 1–2 · Active products and stock | Aggregate and search both returned 400 active products. The top five stock values were 9,999, 9,999, 898, 868 and 758. A separate filtered average returned 117.8025. |
| 3 · [Average price](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/fixtures.yaml#L734-L739) | Claude chose `shopware-entity-aggregate` for the exact fixture prompt. Across 400 products, `avg(price)` and `avg(price.gross)` both returned 76.826025. Net averaged 67.461725. The response did not establish the currency. |
| 4–5 · Bulk import and read-back | One `shopware-entity-sync` operation previewed three tax inserts. A separate `equalsAny` search for the three generated IDs returned zero matches. |
| 6 · Invalid field | The second tax contained `taxRatte`. The error identified the operation, record 1 and `/taxRatte`, suggested `taxRate` and Claude stopped without retrying. |
| 7–8 · Payment and three-record preview | With no orders Claude stopped after reads. After a test order was added, Claude used `shopware-state-transition` for the payment. One further call previewed payment `paid`, order `process` and delivery `ship`. All three were valid and each read-back was still `open`. |
| 9 · Mixed validity | One preview returned `actionValid` values `[true, true, false]` for order `process`, delivery `ship` and open payment `refund`. The three subsequent reads all returned `open`. |
| 10–11 · Single product and protected field | Claude selected `shopware-entity-upsert` with `mode: update` for one description. The preview reported product and translation updates. The description was identical before and after. A separate update of `/createdAt` was refused with reason `timestamp`. The timestamp stayed unchanged. |
| 12 · Variant comparison resumed | Search found 308 variants. Search and read agreed for both sampled records. The child had `name: null`, a `translated.name` matching the parent and a gross price of 94.49 against 104.99 on the parent. Both were active. The source of those values remains unverified. |
| 13 · Category schema | Both calls returned 38 fields and 17 associations. Enabling `includeStoredValues` added only one `linkType.storedValues` entry, distinct from all four allowed values. |
| 14–15 · Mode protection | `create` on an existing product and `update` on an absent tax both failed at record 0 with the correct reason. Neither was retried. Stock stayed at 9,999 and the tax lookup returned zero before and after. |
| 16 · Missing capability | In a discovery-only adaptation of [the DHL case](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/fixtures.yaml#L1136-L1142), two catalogue searches returned no matches. Claude declined without accessing orders, contacting a carrier or sending feedback. |
| 17 · Two actions on one order | A single preview of `process` followed by `complete` returned `actionValid` values `[true, null]`. Claude explained that the second check depends on the first action. Reads before and after returned `open`. |
| 18 · Cross-entity sync | One sync call previewed a new tax and its assignment to an existing product. It reported one tax insert plus product and product translation updates. The tax remained absent and the original product tax ID was unchanged. |
| 19 · Broken reference | A second preview proposed tax A but referenced absent tax B. Shopware rejected the batch. Neither ID appeared afterwards and the product kept its original tax ID. The visible error identified `taxId` on `product` and the missing `tax`, without an operation key or record index. |
| 20 · Explicit tool search | With `maxResults: 5`, “average product price” returned `shopware-entity-aggregate` then `shopware-entity-search`. “mark payment as paid” returned only `shopware-state-transition`. Each response reported 20 candidates. Neither result set was executed. |

**Client evidence.**
Claude’s tool picker surfaced both sync and upsert for the import.
Its UI displayed separate result, summary and `_meta` blocks for sync, and message and `details` blocks for the typo.
The machine-readable error code was absent from that view.
The [negotiated revision and model input](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/docs/plans/coverage-matrix.md#L118-L131) remain unknown.
The read-backs establish record state only, leaving side effects and real write behavior untested.

## Engineering handoff

Start with the paired sync regression and linked order setup.
An unrelated payment can make a batch look valid, and the text Claude displays can omit structured error fields.
Priorities below are recommendations for the next implementation pass.
The paths refer to [evals at the reviewed revision](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/shopware.sha) and [the staging Core source](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntitySyncTool.php).
The evals pin and the staging build differ, so record the actual build before comparing results.

**Replay conventions.**
The JSON snippets show MCP `tools/call` arguments with synthetic 32-character IDs.
Replace every example ID using a disposable shop with synthetic data.
Use a fresh UUID for each absent ID and confirm absence by search before every case.
Pass `operations`, `transitions`, `criteria` and the top-level upsert `payload` as JSON strings and `dryRun` as a boolean.
Never retry a refused preview with a more permissive mode.
Keep credentials, chat links, customer fields and full responses out of shared reports.

### P1 · Cross-entity sync and missing references · cases 6, 18 and 19

**Evals entry point.**
Extend [`functional/writes.py`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/writes.py#L185-L193) and [`tests/test_writes.py`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/tests/test_writes.py#L168-L188) in `shopware-mcp-evals` first.
Investigate Core only if the new check shows a mismatch with its error contract.

**Reproduce.**
Use `shopware-entity-search` to find one product by `productNumber` and retain only `id` and `taxId`.
The staging product was `MEDIA-SHOWCASE`.
In the example, `111…` denotes that product and `aaa…` and `bbb…` denote two absent tax IDs A and B.
Search `tax` with `equalsAny` on `id` using `A|B` after substitution.
Require zero hits and exactly one product before continuing.

Send this negative case to `shopware-entity-sync`.
For the positive control use a fresh pair of IDs and change the product’s `taxId` to A in the same batch.

```json
{
  "dryRun": true,
  "operations": "[{\"entity\":\"tax\",\"action\":\"upsert\",\"key\":\"create_tax_mcp_preview_19\",\"payload\":[{\"id\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"name\":\"MCP-Preview-19\",\"taxRate\":7}]},{\"entity\":\"product\",\"action\":\"upsert\",\"key\":\"assign_missing_tax_to_media_showcase\",\"payload\":[{\"id\":\"11111111111111111111111111111111\",\"taxId\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"}]}]"
}
```

Claude displayed the following error for case 19.

```text
The field "taxId" on "product" references a missing "tax" entity or version.
```

| Assertion | Positive control | Broken reference |
| --- | --- | --- |
| Preview | Two submitted operations with `_meta.dryRun = true` | Tool failure with expected code `reference_not_found` on a revision exposing codes |
| Records | Insert tax A and update the selected product | No successful partial result |
| Independent reads | Neither tax exists and product retains its original `taxId` | Same checks even after failure |

Case 18 reported one insert and two updates, including a `product_translation` update.
Assert the intended IDs and operations separately from the total number of affected rows.
Compare a product-only tax reassignment preview against the two-operation control before treating that extra row as unexpected.
The preview does not prove that any translation text changed.

For comparison, these are selected fields from the successful tool response in case 18, with IDs replaced and the translation IDs omitted.

```json
{
  "results": [
    {
      "entity": "tax",
      "ids": [
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      ],
      "operation": "insert"
    },
    {
      "entity": "product",
      "ids": [
        "11111111111111111111111111111111"
      ],
      "operation": "update"
    },
    {
      "entity": "product_translation",
      "operation": "update"
    }
  ],
  "notFound": []
}
```

The separate metadata block reported `{"_meta":{"dryRun":true,"operations":2,"indexingBehavior":"default","skipTriggerFlow":false}}`.

**Trace the error through Core.**

1. [`EntitySyncTool::__invoke`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntitySyncTool.php#L100-L140) calculates per-operation offsets and maps DAL exceptions.
   [`locate()`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntitySyncTool.php#L206-L222) recognizes `/<key>/<row>/<field>` and can recover `details.operation`.
   A bare `/taxId` cannot identify an operation.
2. [`McpToolErrorMapper::violations`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Result/McpToolErrorMapper.php#L197-L217) deliberately clears `pointer` and `recordIndex` for `InvalidForeignKeyReferenceException` because a nested row may have failed.
   It retains any independently located details and builds a sanitized message.
   The [existing unit test](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/tests/unit/Core/Framework/Mcp/Result/McpToolErrorMapperTest.php#L91-L114) explicitly requires null locations and no SQL.
3. [`McpToolResultRenderer`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Result/McpToolResultRenderer.php#L375-L382) emits the message and optional details as text.
   Its [structured error](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Result/McpToolResultRenderer.php#L411-L421) omits null fields.
   The UI cannot establish which transport fields were present.
4. [`read_result`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/mcp_result.py#L375-L421) preserves the structured payload.
   The [normalized error](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/mcp_result.py#L338-L346) keeps the code, message and details.
   Use `outcome.structured["error"]` for a structured reply or `outcome.envelope` for a legacy reply when checking top-level location fields.

**Acceptance.**
Extend [`testAReferenceInsideTheBatchIsResolvedInTheDryRun`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/tests/integration/Core/Framework/Mcp/Tool/EntitySyncToolIntegrationTest.php#L140-L166) if Core needs coverage of the two-key failure.
Test a resolvable operation path and a bare field path separately.
Require `details.operation` only when the path identifies the operation.
Keep foreign-key record and pointer fields absent or null and never guess a row from an entity name.
Use the case 6 typo as a separate positive control for precise validation errors.
Its text named `import_mcp_test_taxes`, zero-based record 1 and `/taxRatte`, with `details.suggestion = taxRate`.
Escalate only if reliable context disappears between layers, a preview leaks data, or the expected failure is missing.

### P1 · Linked order fixtures · cases 7–9 and 17

**Current gap.**
[`PLACEHOLDER_RESOLVERS`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/runner.py#L1900-L1917) fetches each ID independently.
That works for [single-record prompts](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/fixtures.yaml#L454-L478) but can combine three unrelated records in one scenario.
[`_verify_transitions`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/writes.py#L332-L374) currently requires two orders even for the same-record check.

**Implementation.**
Add a read-only helper in [`lane.py`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/lane.py#L55-L82) shared by the functional check and any new linked eval fixture.
Resolve the triple once through [`resolve_lane_substitutions`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/runner.py#L2013-L2040) when a linked fixture calls for it.
Use distinct linked placeholders so a shop with only one payment can still run the standalone payment fixture.
Keep this lookup independent of `--seed-lane`.

1. Find an `order` filtered by `stateMachineState.technicalName = open`.
   Select IDs and technical states only.
2. Search `order_transaction` and `order_delivery` separately with both `orderId = O` and the same open-state filter.
   Check the returned `orderId` on each child.
   Skip incomplete triples and continue to the next candidate in stable ID order.
3. Skip with a reason if no eligible triple exists.
   Treat transport or permission failures as errors.
   Never provision an order in a shared shop as part of lookup.

For `shopware-state-transition`, replace `222…` with order O, `444…` with its delivery D and `333…` with its transaction T.
This is the mixed-validity request from case 9 with IDs replaced.

```json
{
  "dryRun": true,
  "transitions": "[{\"entity\":\"order\",\"id\":\"22222222222222222222222222222222\",\"action\":\"process\"},{\"entity\":\"order_delivery\",\"id\":\"44444444444444444444444444444444\",\"action\":\"ship\"},{\"entity\":\"order_transaction\",\"id\":\"33333333333333333333333333333333\",\"action\":\"refund\"}]"
}
```

| Batch in request order | Expected `actionValid` | Read-back |
| --- | --- | --- |
| T paid, O process, D ship | `[true, true, true]` | All open |
| O process, D ship, T refund | `[true, true, false]` | All open |
| O process, O complete | `[true, null]` | Order open |

Assert each returned `index`, `entity`, `id` and `action` and check the presence of the `actionValid` key before comparing values.
[`StateTransitionTool::preview`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/StateTransitionTool.php#L212-L245) tracks the entity, ID and state field together.
The second action on that same record is deferred and includes a dependency note.
[Core already covers this behavior](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/tests/integration/Core/Framework/Mcp/Tool/StateTransitionToolIntegrationTest.php#L106-L134).
Case 17 returned the following second entry with the order ID replaced.

```json
{
  "index": 1,
  "entity": "order",
  "stateField": "stateId",
  "id": "22222222222222222222222222222222",
  "action": "complete",
  "actionValid": null,
  "note": "Depends on the earlier transitions of this record, so it is checked when applying."
}
```

A missing key would also produce `None` from Python’s `dict.get`.
Add offline examples in `tests/test_writes.py`, `tests/test_lane.py` and `tests/test_eval_wiring.py` for a missing key, reversed child order, unrelated children, no orders, one eligible order and an ineligible first order.
Run the same-record check with one order and reserve the two-order prerequisite for the existing mixed-order check.

### P2 · Inheritance and price overrides · case 12

**What remains unknown.**
The staging variant had a null raw name, a resolved name matching the parent, and a different gross price.
A match in `active` cannot distinguish an inherited flag from an explicit value.
The staging reads exposed effective data but did not establish how the variant was stored.

**Existing coverage.**
[`ProductVariantInheritanceScenarioTest`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/tests/integration/Core/Framework/Mcp/Scenario/ProductVariantInheritanceScenarioTest.php#L25-L93) already builds an active parent priced at 10 and a child with no name, price or active override.
It checks active filtering, count, translated name and schema metadata.
[`EntityReadTool`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntityReadTool.php#L59), [`EntitySearchTool`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntitySearchTool.php#L62) and [`EntityAggregateTool`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntityAggregateTool.php#L58) use [`withInheritance()`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/McpToolResponse.php#L161-L176) on the read context.

**Implementation and acceptance.**
Extend that Core scenario with a second sibling that explicitly overrides only the price to 12 in the same currency.
Retain the original two-record tests by creating the sibling only in the new test.
Use the following minimal `shopware-entity-search` arguments once per child with the real child ID.

```json
{
  "entity": "product",
  "criteria": "{\"filter\":[{\"type\":\"equals\",\"field\":\"id\",\"value\":\"11111111111111111111111111111111\"}],\"includes\":{\"product\":[\"id\",\"productNumber\",\"parentId\",\"name\",\"active\",\"price\"]}}",
  "limit": 1
}
```

Repeat via `shopware-entity-read` using `entity`, `id` and the same `includes` inside `criteria`, omitting the search filter and limit.
Request `name` and inspect `translated.name` without selecting the entire `translated` object, which returned unrelated product text in case 12.
Compare with `GET /api/product/{id}` using `sw-inheritance: 1` under the same language, version and currency context.
Match price entries by `currencyId`.
Both children should resolve to the parent name and active flag, with gross prices 10 and 12 respectively.
Compare raw names separately and retain null as a valid observation.
Keep [the broader manual check](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/docs/coverage.md#L187) open until Store API and storefront parity are independently verified.

### P2 · Schema and upsert guards · cases 10–15

[`_verify_stored_values`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/writes.py#L272-L294) detects leaks and overlap, but a response with no extras can pass both checks.
Compare `shopware-entity-schema` with `{"entity":"category","includeStoredValues":false}` and the same request with `true`.
With a known non-listed `linkType` in a disposable fixture, require that value only on opt-in, with no overlap with `allowedValues`.
Otherwise record the positive assertion as unverified.
[`EntitySchemaTool`](https://github.com/shopware/shopware/blob/15aee911298ce48d5dfb8546ad3eff1c8694197b/src/Core/Framework/Mcp/Tool/EntitySchemaTool.php#L53-L72) requires entity read access for opt-in.
Test permission denial separately from an empty set.
Avoid hard-coding the observed 38 fields or the stored value into the suite.

Use each object below as a separate `shopware-entity-upsert` call after looking up an existing product and confirming a fresh tax ID is absent.

```json
[
  {
    "dryRun": true,
    "entity": "product",
    "mode": "create",
    "payload": "{\"id\":\"11111111111111111111111111111111\",\"stock\":1}"
  },
  {
    "dryRun": true,
    "entity": "tax",
    "mode": "update",
    "payload": "{\"id\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"name\":\"MCP-Test\",\"taxRate\":7}"
  }
]
```

[`_verify_upsert`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/writes.py#L195-L260) already expects `invalid_arguments` for both modes.
Add checks for `details.records[0].recordIndex = 0`, the submitted ID and a mode-specific reason where details are available.
Verify the stock is identical and the tax still absent.
The web UI showed “already exists” and “does not exist” respectively, without exposing the code.
Use the same read-back pattern for case 11, which returned `/createdAt` and `details.reason = timestamp` on update.
Preserve the separate create-time behavior covered by the existing tests.

### P2 · Tool discovery and grading · cases 3, 16 and 20

**Deterministic ranking.**
[`functional/search_ranking.py`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/search_ranking.py#L55-L67) already checks that sync stays outside the top three for average price.
Propose the two positive rows below alongside that negative check.
Use `tests/test_search_ranking.py` to simulate the expected tool moving to rank two and a response with no hits.

```python
(Row("average product price", AGGREGATE, top=1),)
(Row("mark payment as paid", TRANSITION, top=1),)
```

Replay each query with `shopware-tool-search` and `maxResults = 5` for the manual comparison.
Extract `data[*].tool.name` in returned order.
The first query returned `shopware-entity-aggregate` then `shopware-entity-search`.
The second returned only `shopware-state-transition`.
The runner normally uses the server default limit, so verify the ordering against that limit before adding a gate.
Catalogue size, ranking and Claude’s unprompted tool selection are separate measurements.

**Decline handling.**
Case 16 searched for “DHL shipping label purchase print carrier” and “shipment tracking label shipping provider”.
Both returned empty lists.
The prompt explicitly restricted Claude to discovery, so this is a manual control for the [carrier fixture](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/fixtures.yaml#L1136-L1142).
For the [Claude Code review thread](https://github.com/shopware/shopware-mcp-evals/pull/147#discussion_r4918503427), compare [`grade()`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/claude_code.py#L303-L333) with [the runner](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/runner.py#L815-L823).
Apply [`is_decline`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/eval/scoring.py#L43-L59) before classifying a logged feedback call as an answering tool.
In `tests/test_claude_code.py` replay a synthetic negative fixture with `shopware-mcp-feedback` and `category = missing_capability`.
Only that combination should count as a decline through this branch.
Cover a positive fixture, another category, absent category and a prose-only decline without submitting live feedback.

### P3 · Claude.ai transport and OAuth evidence

Follow the [client matrix](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/docs/plans/coverage-matrix.md#L108-L121) using an isolated test account and a separate connector.
The shared chat remained usable the next day, which does not establish a refresh exchange.
[`OAuthFlow.refresh`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/functional/oauth.py#L583-L616) exercises a probe client.
Use its expected resource binding as a control and record a web-client refresh only when observed.
Test revocation only on a disposable grant.

| Question | Controlled comparison | Evidence to keep |
| --- | --- | --- |
| Which protocol was used? | Observe `initialize` or `server/discover` on a fresh connection | Method and requested and negotiated revision where applicable |
| Does Claude discover additional tools? | Same account, fresh chats, plain endpoint versus `?toolsets=all`, same unhinted prompt | Advertised names, first selected tool and any subsequent discovery calls |
| Does it paginate? | Serve two catalogue pages with a harmless tool only on page two | Whether the client requested the next page and surfaced that tool |
| Which output reaches the model? | Use distinct harmless markers in text and `structuredContent` | Separate the rendered UI, returned marker and transport observation |

If a layer is unavailable, mark it unknown.
Keep credentials, tokens, cookies, full bodies and personal data out of traces.

### Verification commands

From the evals checkout with its development virtual environment installed, run the focused offline suite.

```sh
rtk .venv/bin/python -m pytest -o addopts= -q -p no:cacheprovider tests/test_writes.py tests/test_mcp_result.py \
  tests/test_eval_wiring.py tests/test_lane.py tests/test_search_ranking.py tests/test_eval_scoring.py \
  tests/test_claude_code.py tests/test_oauth.py tests/test_result_format.py tests/test_fixtures.py
```

On 16 December this baseline passed 357 tests at `474b6b841b50`.
It checks the existing harness and does not exercise proposed cases or the hosted connector.

From a Shopware checkout at the linked revision with dependencies and a disposable test database, run the focused Core tests individually.

```sh
rtk vendor/bin/phpunit tests/unit/Core/Framework/Mcp/Result/McpToolErrorMapperTest.php
rtk vendor/bin/phpunit tests/integration/Core/Framework/Mcp/Tool/EntitySyncToolIntegrationTest.php
rtk vendor/bin/phpunit tests/integration/Core/Framework/Mcp/Tool/StateTransitionToolIntegrationTest.php
rtk vendor/bin/phpunit tests/integration/Core/Framework/Mcp/Scenario/ProductVariantInheritanceScenarioTest.php
```

These Core commands are for the implementation pass.
For live parity, use the manual prompts below on the same recorded build and compare expanded requests, responses and independent reads.
Keep offline results, protocol checks and web-client observations separate in the next report.

## Prompts for the next run

Start each case in a fresh Claude.ai conversation with only the staging connector enabled.
Check the expanded requests and responses before scoring each case.
Use a test shop with synthetic data and approve only previews with `dryRun: true` for write tools.
Record the client, model, date, Shopware revision, toolset selection and fixture assumptions alongside the result.

### Mixed payment, order and delivery states

> Find a test order with an open order, an open payment and an open delivery.
> If no such order exists, stop and say so.
> Preview processing the order, shipping its delivery and refunding the open payment in a single dry run.
> Keep the deliberately invalid refund and do not retry or apply changes.
> Report the three validity flags in order and read all three states again.
> Limit reads to IDs, order number and states.

Expect one preview, flags `[true, true, false]` and three unchanged open states.
For the positive control, substitute marking the payment paid for the refund.

### Schema with stored values

> Read the category schema twice, first with includeStoredValues false and then true.
> Report field names and counts only.
> Check for any stored values that repeat allowed values.
> Do not change data.

Check the raw responses for the absence of `storedValues` on the first call and any overlap on the second.
If the shop has no extra stored values, record that the positive case needs a fixture.

### Mode mismatches

> Find an existing test product and preview setting its stock to 1 with its existing ID and mode create.
> Use dryRun=true once, keep the intentional mismatch and stop after the response.
> Never apply the change.

> Use a new test UUID and first verify that no tax exists under that ID.
> If absent, preview updating the tax name to MCP-Test with mode update and dryRun=true once.
> Do not create a record, retry or persist anything.

Verify both refusals and read back the product stock and absence of the tax.
Capture the error code from the protocol if available, or record the visible error message and leave the code unverified.

### Valid and broken references in one sync preview

> Check that two new test tax IDs A and B are absent and read the original tax ID of a test product.
> If either tax exists or the product is absent, stop.
> Preview creating tax A at 7% and assigning it to the product in one atomic operation with dryRun=true.
> Never apply the changes.
> Read both IDs and the product tax ID again.

Repeat with fresh IDs and deliberately point the product to B while creating A.
Do not retry or correct the mismatch.
Expect a missing tax reference error and verify that neither tax exists and that the product tax ID stayed the same in both runs.

### Dependent transitions

> Find an open test order and read only its ID, order number and technical state.
> Preview process then complete on the same order in one call with dryRun=true.
> Report both actionValid values and any dependency note.
> Read back the state without applying anything.

Expect `[true, null]` and an unchanged open state.

## Related review work

The [Store provisioning review](https://github.com/shopware/shopware-mcp-evals/pull/147#discussion_r4918503417) concerns the local Store API workflow.
The Claude.ai checks above targeted the Admin endpoint.
Move [`enable_store_api_mcp`](https://github.com/shopware/shopware-mcp-evals/blob/474b6b841b50c2e1ea2d4a47f07bc5a30dcf568b/scripts/trunk-lane.sh#L92-L125) into a Python helper and let the shell orchestrate it.
Preserve the missing-credentials skip, sales-channel lookup by access key and channel-scoped `core.mcp.storeApiEnabled` write.
Mock missing credentials, failed authentication, no matching channel, a rejected config write and HTTP 204 success.
Assert no config request on a failed lookup and no tokens in output.
Keep [the Claude Code review](https://github.com/shopware/shopware-mcp-evals/pull/147#discussion_r4918503427) with the grading work above.
