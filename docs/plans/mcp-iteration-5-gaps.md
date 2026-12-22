# Plan: MCP iteration 5, round 2 — testing gaps and open issues

Status: measured 2026-12-04 against shopware `integration/mcp-iteration-5` @
`c02503201c8` on the local trunk lane. Round 1 (`b7784a460c5`) is in
https://github.com/shopware/shopware-mcp-evals/pull/147.

## Status (2026-12-22)

The measurements below are a record of 2026-12-04 and stay as written. The
plan is mostly done:

- **Done:** G1 (`functional/search_ranking.py`), G2 (`functional/writes.py`;
  `tax_rate` now suggests `tax`, so open issue 1 is fixed upstream), G3, G4 and
  G5 (`functional/principal_scopes.py`), G6 (`functional/app_capabilities.py`),
  G7 (`functional/tool_annotations.py`, `functional/writes.py`), G8
  (`functional/checks.py`), the unattributed-context-prompt refusal
  (`refuse_unattributed_prompts` in `eval/runner.py`), and the snapshot
  refresh. The toollint ceiling for `string_params_unconstrained` settled at
  74, not 72 or 78.
- **Since fixed upstream:** open issues 2 and 5, and most of 3. The scorer
  port is superseded by G1.
- **Still open:** see [`mcp-iteration-5-open.md`](mcp-iteration-5-open.md),
  the one list of what is left.
- `results/i5/` and `results/i5r2/` are local only (`results/` is ignored).
  Keep them for the comparison once iteration 5 is on trunk.

## Where round 2 stands

| layer | round 1 (`b7784a460c5`) | round 2 (`c02503201c8`) |
|---|---|---|
| functional, admin + principals + OAuth | 214/222, 0 failed | 308/313, 0 failed |
| eval, gpt-6-luna | 96% overall, core 44/45, PASS | 97% (102/105), core 44/45, PASS |
| eval, gpt-4o-mini | 87% overall, core 36/45, FAIL | 86% (90/105), core 36/45, FAIL |

The 91 extra functional checks are the OAuth principal matrix running on this
lane, plus `?toolsets=` checks for the extra tools below. Nothing that passed in
round 1 fails.

gpt-4o-mini's core count is unchanged, but the fixtures behind it moved.
Re-runs are 3 more attempts each; the counts below include the full run:

| fixture | model | round 1 | round 2 | reading |
|---|---|---|---|---|
| `entity_upsert_description` | 4o-mini | 0/4 | 4/4 | fixed by handoff item 2 |
| `entity_upsert_stock` | 4o-mini | noise | pass | |
| `negative_carrier_label`, `negative_restore_backup` | luna | fail | pass | the feedback-decline rule |
| `entity_sync_brands_paraphrase` | luna / 4o-mini | fail / fail | pass / 1/4 | item 4 helps luna; 4o-mini takes the suggestion, then writes with upsert, not sync |
| `disambig_aggregate_avg` | 4o-mini | 0/4 | 1/4 | ranking is main's again, but entity-aggregate is not among the results for "average price of product" on either branch (open issue 3) |
| `entity_sync_tax_import` | 4o-mini | fail | 1/4 | open issues 1 and 2 |
| `state_transition_payment` | 4o-mini | fail | 1/4 | searches "find order …" and never asks for a transition; not a ranking problem |
| `disambig_sync_vs_upsert` | 4o-mini / luna | fail / pass | 0/4 / 2/3 | luna: sync ranked first (19.72), the model wrote twice with upsert; noise |
| `log_search` | luna | pass | **0/4** | reads "log entries" as the `log_entry` entity and calls entity-search. Context prompts are byte-identical to round 1; the only instruction change is an example toolset name. Cause not found yet |
| `entity_read_by_id`, `chain_summary_then_state`, `list_extensions_check_active` | 4o-mini | pass | 2/3, 1/3, 1/3 | step cap or no tool call; watch, not filed |

### The upstream handoff (round 1), item by item

Verified on the live lane with `shopware-tool-search` and dry-run calls, not
from commit messages.

| # | item | state | evidence |
|---|---|---|---|
| 1 | sync's "prices or stock of many products" | **fixed** (`9d3ad716c15`) | "update product stock": upsert 5.09 first, sync 4th at 1.77. "average price of a product": product-create, entity-search, revenue-report, main's ranking. "bulk import": sync alone |
| 2 | upsert dropped out of the top 3 | **fixed** (`e930bea95b1`) | upsert first for "update product description" (5.13), "update product stock" (5.09), "set the stock" (5.22) |
| 3 | deprecated order-state outranks state-transition | **fixed** (`bd630fcfc63`) | order-state is in no search result. state-transition first for "set order to paid" (6.64), "order paid", "ship delivery"; only **3rd** for "cancel order" (3.66, behind the bestseller and revenue reports, whose descriptions say "cancelled orders") |
| 4 | unknown entity suggests nothing | **fixed** (`b7d65b2a924`, `8b1ad408bd9`) | sync "manufacturer" → `product_manufacturer` in the message and `details.suggestion`; same for upsert, read, search; mapping typo "product_categry" → `product_category` |
| 5 | generic entity tools unreachable by entity name | **open** | "tax" → product-create, storefront-search; "import tax rates" → product-create only; "count products" → bestseller-report, entity-search, no aggregate |

## Open issues (upstream)

1. **`tax_rate` suggests `tax_rule`.** A merchant's tax rate is the `tax`
   entity (`taxRate` field); `tax_rule` is a country-specific override. The
   typo rule picks the closest name, so the suggestion sends a model to the
   wrong entity for exactly the case behind `entity_sync_tax_import`. Either a
   rule that matches a field name (`taxRate` on `tax`) before the typo rule, or
   no suggestion when the best match is only a typo of a different concept.
2. **`rate` on `tax` suggests `name`.** Dry-run upsert of
   `{"name":"Reduced","rate":7}` answers `Unknown field "rate" on "tax". Did
   you mean "name"?`: a field the same record already sets. `tax_rate`
   correctly gives `taxRate`. gpt-4o-mini hit exactly this on
   `entity_sync_tax_import` and retried the same payload. The field suggester
   lacks the entity suggester's suffix rule (`taxRate` ends in "Rate"), and
   should never suggest a field already present in the record.
3. **Item 5 above.** Unchanged since round 1. The cheapest lever is naming the
   common entities in the generic tools' descriptions (as the upsert fix did
   for product), weighed against the length penalty that caused item 2.
4. **"cancel order" sits at the edge.** state-transition holds slot 3 (3.66)
   behind two reports that score on "cancelled orders"; any further tool that
   says "cancel" pushes it out of the default `maxResults` of 3.
5. **`shopware-entity-sync.indexingBehavior` is a free string.** Its
   description lists the only values (`""`, `"use-queue-indexing"`), so it
   should be an `enum`. It is one of the six new unconstrained string
   parameters that turn toollint red on
   https://github.com/shopware/shopware-mcp-evals/pull/147 (72 → 78). The other
   five are expected to stay free text: the feedback tool's `goal`, `expected`
   and `actual`, and the JSON-encoded `operations` (sync) and `transitions`
   (state-transition).
6. **"brand" gets no suggestion** (`product_manufacturer`). Synonyms are out of
   the suggester's reach by design; recorded, not filed.

## Testing gaps

Ordered by what a regression would cost and how cheap the check is. None needs
an LLM.

### G1 — search ranking as a functional check (new, highest value)

Items 1–3 were all ranking regressions, and the eval found them only through a
model failing 3/3 at real cost. A table of `(query, expected tool, must be in
top N)` run against live `shopware-tool-search` would have named each one on
the first run, for free, on every lane and revision:

- "update product stock" / "update product description" → upsert in top 3
- "average price of a product" → sync **not** in top 3
- "set order to paid", "order paid", "ship delivery", "cancel order" →
  state-transition in top 3
- "bulk import" → sync first
- any query → no tool whose description starts "Deprecated"

Placement: a `functional/search_ranking.py` section; failures as known failures
where upstream issues exist (item 5). Keep the queries apart from the eval
fixtures' prompts so neither is tuned to the other.

### G2 — unknown-entity suggestions

`functional/writes.py`: sync, upsert, delete, read, search, aggregate, schema
answer an unknown entity with `invalid_arguments` and `details.suggestion`:
"manufacturer" → `product_manufacturer`, "products" → `product`, mapping typo
→ mapping, a translation entity never suggested, a name over 64 characters
gets none. `tax_rate` asserting `tax` is a known failure naming issue 1.

### G3 — upsert privileges per mode (shopware/shopware#23716)

`--provision-principals`: a role with `product:create` only passes a dry-run
`mode=create` with a client id and is refused `mode=update` with
`missing_privilege` naming `product:update`; the mirror for update only;
`mode=upsert` keeps the id-existence rule. And `39bd4a409ac`: a caller with
neither privilege gets the same refusal for an existing and a missing id, so
the answer does not leak which ids exist.

### G4 — `missing_privilege` details from the DAL (`84a073c5ff6`)

The ACL check asserts the code only. Assert `details` names the missing
privileges, for a refusal that comes from the DAL rather than the enforcer
(e.g. a nested association write).

### G5 — resource allowlist (B2 from round 1)

Every principal saves `resources: []`. Add one with a concrete URI
(`shopware://entities/product`): `resources/templates/list` keeps that
template and hides the rest, `completion/complete` offers only readable
entities, the capabilities route and `debug:mcp` list the template
(`5d23ccb0264`, `eba1c614b07`). Nothing in the suite calls
`resources/templates/list` or `completion/complete` today.

### G6 — a failing app tool (shopware/shopware#23790)

`functional/app_fixture.py` serves one tool that always succeeds. Add one that
answers 500 and one that answers an empty body: each must be `isError` with
code `app_error`, not a successful result carrying the error page. Behind
`--app-fixture`, which this round did not run (it installs an app, which must
not happen while an eval holds sessions on the lane).

### G7 — state-transition semantics and annotations (`7f8b2aa94c6`)

- `functional/tool_annotations.py` has no row for `shopware-state-transition`
  or `shopware-entity-sync`: add `destructiveHint: true` for both.
- A dry run with two transitions of one record: the second has
  `actionValid: null`, not `false`.
- One transaction: a dry run mixing a valid and an invalid transition applies
  neither (dry run only; the commit half needs `--allow-mutations`).

### G8 — aggregate advertises `histogram` (`d30490ff4e8`)

The aggregate tool's description now names `histogram` (date buckets with an
`interval`), not `date-histogram`; nothing calls it. One call with it.

### G9 — carried over from round 1

- A2: variant inheritance through upsert/read.
- Store/UCP: `SwagAgenticCommerce` is on `sdk-v1`/`sdk-beta-pin` locally;
  switching needs a decision.

## Harness and lane

- **The local lane carries tools CI does not**: the `McpHelloWorld` app
  (installed 2026-12-04), `SwagMcpAdminUsers`, and `swag-example-greeting`.
  They move search: "count products" is won by `McpHelloWorld-product-count`,
  and it takes slot 4 of "average price of a product".
- **`--context-prompts all` sends every prompt the shop serves, whoever ships
  it.** With the extras active, a first gpt-6-luna run got eight context
  prompts instead of CI's four, including `McpHelloWorld-usage-guide`, and
  followed them: on `system_config_read` it searched "ping app connectivity"
  and called `McpHelloWorld-ping`. Four core fixtures failed that way (core
  38/45). That run is kept as `results/i5r2/contaminated-eval-primary.json`
  and not reported. The numbers above come from a run with the app and
  `SwagMcpAdminUsers` deactivated, which sent the same four prompts as round 1;
  `swag-example-greeting` is a bundle and stayed.
  **Harness fix:** the runner should warn, or refuse under CI, when a context
  prompt is `unattributed` by `ownership.owner_of` (both
  `McpHelloWorld-usage-guide` and `swag-admin-usage` are), the same way an unattributed
  tool fails `tests/test_ownership.py`. A local arm then cannot drift from
  CI's without saying so.
- **The scorer port** does not know `DEPRECATED_TOOLS` and still ranks
  order-state. Teach it, or replace it with G1 against the live server.
- **`tool-history/latest.json`** on
  https://github.com/shopware/shopware-mcp-evals/pull/147 predates round 2:
  sync, upsert, state-transition and aggregate descriptions and sync's input
  schema changed. Refresh it from the lane without the local extras.

- **Lint on https://github.com/shopware/shopware-mcp-evals/pull/147 is red**
  (https://github.com/shopware/shopware-mcp-evals/actions/runs/47178968106):
  the i5 snapshot puts `string_params_unconstrained` at 78 against a ceiling of
  72 (see open issue 5). The ratchet says the ceiling may not rise, so either
  it rises to 78 (or 77 once `indexingBehavior` gets an enum) with the reason
  in the commit, or the PR stays red until upstream constrains the parameters.

## Order of work

1. Refresh the snapshot on https://github.com/shopware/shopware-mcp-evals/pull/147
   and settle the toollint ceiling.
2. G1 and G2 (no principals, no app install; cheapest and closest to what
   regressed).
3. G7, G8.
4. G3, G4, G5 in one principals change.
5. G6 with an `--app-fixture` run on a quiet lane.
6. File issue 1 and re-raise item 5 on the i5 branch.
