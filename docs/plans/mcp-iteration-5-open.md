# MCP Iteration 5: what is still open

Status: 22 December 2026. This is the one list of everything still open from
Iteration 5. It replaces the open-item sections of
[`mcp-iteration-5-gaps.md`](mcp-iteration-5-gaps.md) and
[`claude-ai-staging-handoff.md`](claude-ai-staging-handoff.md); those two stay
as records of what was measured and when.

Iteration 5 in core: [#22035](https://github.com/shopware/shopware/issues/22035).
Iteration 6: [#22040](https://github.com/shopware/shopware/issues/22040)
(OAuth for web clients, read-only access, a simpler tool catalogue).
Iteration 7: [#22041](https://github.com/shopware/shopware/issues/22041)
(JSON shapes and follow-ups).

## The short answer

Nothing found by the evals has to go into Iteration 5. All of the items that
did need it are fixed and merged to trunk. What is left falls into three groups:

1. **Core Iteration 5 PRs that are still open.** Until they are in trunk, the
   evals PR cannot pin trunk and merge. This is the only thing standing between
   us and "done".
2. **Product findings that can wait.** None of them makes a write unsafe or
   wrong. They make an agent take more steps, or tell it less than it could.
   Most of them fit the work already planned for Iteration 6.
3. **Gaps in the evals suite.** These are tests we want, not behaviour users
   get. Do them in one follow-up PR after
   https://github.com/shopware/shopware-mcp-evals/pull/147.

| # | Item | Group | Recommendation |
|---|---|---|---|
| 1 | Open core PRs for Iteration 5 | blocks closing | land in Iteration 5 |
| 2 | Evals PR: pin, conflicts, re-review | blocks closing | after 1 |
| 3 | Dry-run side effects outside the database | product | settle the scope in Iteration 5 |
| 4 | Tool search does not find sync for "import …" | product | Iteration 6 |
| 5 | "cancel order" ranks second of three | product | watch; covered by a check |
| 6 | Sync errors on a broken reference name no operation | product | Iteration 7 |
| 7 | "brand" gets no entity suggestion | product | not planned |
| 8 | Input tokens up about 50% against the nightly | evals | explain before pinning |
| 9 | Second validator misses | evals | investigate after |
| 10 | Missing evals checks (5 of 6 open) | evals | follow-up PR |
| 11 | Claude.ai transport and OAuth evidence | evals, manual | with Iteration 6 |
| 12 | agentic-commerce `feature/sdk-v1` | evals | when it merges |

## Fixed during Iteration 5

All of these were verified, not taken from commit messages. Code facts come
from trunk on GitHub. Live answers come from the local lane, which runs
`integration/mcp-iteration-5` at `5c0abc729b9` (14 December).

- **Tool search ranks the entity tools by entity name**
  ([#23838](https://github.com/shopware/shopware/pull/23838), merged
  21 December). "average price of a product" now ranks
  `shopware-entity-aggregate` first (score 4.0, live). "mark payment as paid"
  returns only `shopware-state-transition` (10.0). All nine ranking checks in
  `functional/search_ranking.py` pass on the latest PR run.
- **`tax_rate` suggests `tax`**, not `tax_rule`. Live: `entity-search` with
  `tax_rate` answers `suggestion: tax`.
- **`rate` on `tax` suggests `taxRate`**, not `name`. Live, dry-run upsert:
  `Unknown field "rate" on "tax". Did you mean "taxRate"?`. On trunk the
  suggester receives the keys the record already sets
  (`McpWritePayloadValidator::unknownField`, parameter `$taken`).
- **`indexingBehavior` is an enum** on trunk (`EntitySyncTool`,
  `enum: self::SUPPORTED_INDEXING_BEHAVIORS`).
- **Variant reads use inheritance**
  ([#23698](https://github.com/shopware/shopware/pull/23698)). Search, read and
  aggregate now count inherited variant values.
- **Unknown and write-protected fields are refused** on trunk
  (`McpWritePayloadValidator`, shipped with
  [#22037](https://github.com/shopware/shopware/pull/22037)). The issue
  ([#22061](https://github.com/shopware/shopware/issues/22061)) is still open;
  its own PR was closed.
- **Every round 2 testing gap (G1–G8)** is covered on the evals PR branch.
- **The latest evals run against the integration branch**
  (https://github.com/shopware/shopware-mcp-evals/actions/runs/50601484297,
  20 December): primary 99.1% (108 graded), second validator 87.0%, Store 100%
  (48), all gates pass. The functional suite: 355 passed, 0 failed, 1 skipped.

## 1 · Core PRs still open for Iteration 5

| Issue | PR | What it gives a user |
|---|---|---|
| Tool annotations for app and plugin tools [#22045](https://github.com/shopware/shopware/issues/22045) | [#23705](https://github.com/shopware/shopware/pull/23705) | A client can tell whether an extension's tool reads or writes before it calls it, and ask the user to confirm |
| OpenAPI schema per entity as a resource [#22307](https://github.com/shopware/shopware/issues/22307) | [#23708](https://github.com/shopware/shopware/pull/23708) | An agent can read the exact JSON shape of an entity instead of guessing |
| Readable allowlist dialog [#23879](https://github.com/shopware/shopware/issues/23879) | [#24091](https://github.com/shopware/shopware/pull/24091) | A merchant can see what they grant: titles, groups, deprecated tools, privileges per entity |
| Dry-run without side effects outside the database [#22065](https://github.com/shopware/shopware/issues/22065) | [#23693](https://github.com/shopware/shopware/pull/23693) (docs only) | See item 3 |

Housekeeping: [#22061](https://github.com/shopware/shopware/issues/22061) and
[#22064](https://github.com/shopware/shopware/issues/22064) are still open,
although their behaviour is on trunk. The field descriptions came with
[#23692](https://github.com/shopware/shopware/pull/23692). Close them, or
write down what is missing.

The feedback tool ([#22044](https://github.com/shopware/shopware/issues/22044))
already moved to Iteration 6, waiting for the legal review.

## 2 · The evals PR

https://github.com/shopware/shopware-mcp-evals/pull/147 is held on purpose,
until Iteration 5 is in trunk (decided on 20 December in the PR). Then:

- Pin `shopware.sha` to that trunk commit, and refresh
  `tool-history/latest.json` and the toollint budget from a trunk lane.
- Resolve the merge conflicts with `main` (GitHub reports `CONFLICTING`).
- Ask for a re-review. The review requested changes on 19 December; points
  2–4 and the smaller ones are answered in follow-up commits, point 1 is
  the pin above.
- Push the two local commits (the results ignore rule and the plan status
  notes).

## 3 · Dry-run side effects outside the database

[#22065](https://github.com/shopware/shopware/issues/22065) is open, and the
only open PR for it is documentation
([#23693](https://github.com/shopware/shopware/pull/23693)). Iteration 5's own
decision of 23 November says that today webhooks with the admin worker and
messages on non-database transports escape the rollback.

- **For a user:** "dry run" is the promise this iteration is built on. If a
  preview can still send a webhook or queue a message, an agent or a merchant
  can trigger something real while believing nothing happened.
- **Ship with docs only (Iteration 5):** honest and fast. Users learn where
  the preview is not clean, but every client has to read and act on that.
- **Fix it first:** the promise becomes true, at the cost of time and a
  dependency on the webhook rework.
- **Recommendation:** settle it before Iteration 5 is closed: either the fix,
  or the docs plus a clear statement in the release notes. This is the one open
  item with a safety angle. The evals suite does not test it, because it would
  need a webhook receiver on the lane.

## 4 · Tool search does not find sync for "import …"

Measured live with `maxResults: 5`:

| Query | Result |
|---|---|
| "import tax rates" | `merchant-product-create` only |
| "import brands" | nothing |
| "tax", "brand" | `merchant-product-create` only |
| "update the tax rate of a tax" | `merchant-product-create`, then `shopware-entity-upsert` |

[#23838](https://github.com/shopware/shopware/pull/23838) left "import" out of
its verb list on purpose ("change and import fixed none"), and a query that
names only an entity does not list the generic tools, by design. The lane's
build is from 14 December; trunk's final version of the PR may rank
differently.

- **For a user:** a client that relies on search (the stateful, default
  discovery path) asking to import taxes or manufacturers does not find
  `shopware-entity-sync`. A strong model recovers through
  `shopware-toolsets-list`; a weaker one picks the wrong tool or stops. A client
  connected with `?toolsets=all` (such as claude.ai in the staging test) sees
  every tool and is not affected.
- **Waiting (Iteration 6):** Iteration 6 lists all allowed tools by default
  ([#22049](https://github.com/shopware/shopware/issues/22049)) and trims the
  search payload ([#22051](https://github.com/shopware/shopware/issues/22051)).
  Search then matters less, so tuning it now may be work that is thrown away.
- **Fixing it now:** small, but every verb added to the scorer moves other
  rankings, and Iteration 5 is closing.
- **Recommendation:** Iteration 6, as input to
  [#22049](https://github.com/shopware/shopware/issues/22049). Add the queries
  above to `functional/search_ranking.py` first, so the decision is made with
  data.

## 5 · "cancel order" ranks second of three

Live: `merchant-revenue-report` (4.75), `shopware-state-transition` (4.0),
`merchant-bestseller-report` (3.5). The report descriptions mention
"cancelled orders".

- **For a user:** it works today. Any new tool that says "cancel" pushes the
  right tool out of the default three results.
- **Recommendation:** no work. `functional/search_ranking.py` already fails
  when it drops out of the top three.

## 6 · Sync errors on a broken reference name no operation

From the Claude.ai staging test (case 19): a two-operation sync whose product
points at a tax that does not exist is refused with
`The field "taxId" on "product" references a missing "tax" entity or version.`,
with no operation key and no record index. This is deliberate in core:
`McpToolErrorMapper` clears the pointer for foreign-key errors, because a
nested row may be the one that failed. A field error inside a record (case 6)
does name the operation, the record and the field.

- **For a user:** in a two-operation batch the agent can work it out; in an
  import of hundreds of records it has to guess which one was wrong. Nothing is
  written either way.
- **Recommendation:** Iteration 7, next to the JSON shapes. The evals side
  (a check that pins today's contract) is in item 10.

## 7 · "brand" gets no entity suggestion

Live: `manufacturer` suggests `product_manufacturer`, `brand` suggests
nothing. The suggester matches spelling, not synonyms.

- **For a user:** a merchant who says "brand" gets "entity not found" with no
  hint. A model usually recovers through the entity list.
- **Recommendation:** not planned. A synonym list is a maintenance burden for
  one word.

## 8 · Input tokens up about 50% against the nightly

Both evals runs against the integration branch on 20 December warned that
input tokens per fixture are up 47% and 52% against the nightly baseline
(trunk). One also reports tool results up 33%.

- **For a user:** every conversation costs more and fills the context window
  sooner. It may simply be the price of the new tools and the richer schema
  answers, but nobody has checked.
- **Recommendation:** explain it before the pin moves, because the next
  nightly makes the new number the baseline and the warning disappears.
  `eval/cost_drift.py` names the fixtures that moved most.

## 9 · Second validator misses

gpt-4o-mini at 87.0% passes its 85% gate. In the run linked above:

- 7 of its 14 misses are dev-tools fixtures (skills, extensions, log stream)
  where it made no tool call at all.
- `sales_channel_read_maintenance` fails for both models: the primary reads
  the system config instead of the sales channel, and gpt-4o-mini's correct
  `shopware-entity-search` call got `internal_error` from the server. That
  error was not investigated.

- **Recommendation:** after Iteration 5. Look at the `internal_error` first,
  because it is a server error and not a model choice.

## 10 · Missing evals checks

None of these changes what users get; they make sure the behaviour that
shipped stays that way. One follow-up PR after
https://github.com/shopware/shopware-mcp-evals/pull/147.

| Check | Source | Cost |
|---|---|---|
| Sync with a broken reference: refused, nothing partial written; and the two-operation positive control | staging handoff P1 | **done**, `functional/sync.py`, with eight more sync dry-run checks and the batch privilege check in `functional/principal_scopes.py`. It does not pin the absent pointer and record: item 6 may add them |
| One order with its open transaction and delivery, so a multi-transition fixture acts on records that belong together | staging handoff P1 | medium, `lane.py` and `eval/runner.py` |
| `includeStoredValues` must add a value that only exists in stored data, not just "no overlap" | staging handoff P2 | small |
| Ranking rows: "average product price" ranks aggregate first, "mark payment as paid" state-transition first | staging handoff P2 | trivial, measured live above |
| An inherited variant value counts in search, read and aggregate ([#23698](https://github.com/shopware/shopware/pull/23698)); nothing in the suite checks inheritance today | gaps plan G9 / A2 | small |
| The "import …" queries of item 4, as known failures | this document | trivial |

## 11 · Claude.ai transport and OAuth evidence

Which protocol revision claude.ai negotiates, whether it pages through
`tools/list`, whether it refreshes a token, and what part of a result reaches
the model are all still unknown (staging handoff P3).

- **Recommendation:** with Iteration 6, which changes exactly this
  (Client ID Metadata Documents for web clients,
  [#22047](https://github.com/shopware/shopware/issues/22047); per-session
  revoke, [#22048](https://github.com/shopware/shopware/issues/22048)).
  Measuring it now would measure a flow that is about to change.

## 12 · agentic-commerce `feature/sdk-v1`

The Store suite runs against `feature/sdk-v1` of agentic-commerce (270 commits
ahead of its `main`, 42 behind), because it speaks that branch's tool shape.
When the branch merges, the fallback in `.github/actions/setup-lane` goes.
This is outside core's iteration plan and does not block Iteration 5.
