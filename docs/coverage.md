# What the suite covers

One row per test case: what it proves, which axes it varies, how it runs, and
why each combination it leaves out is left out. The plan behind this document
is https://github.com/shopware/shopware-mcp-evals/pull/104.

This page covers the functional layer and what is checked by hand. The LLM eval
runs on the admin and Store endpoints at 2025-11-25, as the administrator user
key, on the default lane, and is described in `AGENTS.md`.

## How to read a row

The **how** column starts with one of three words.

- **auto** names the CI jobs in backticks and at least one fragment of the
  check's label in double quotes. Most labels are built at run time, so a
  fragment is the literal part the source contains.
- **manual** says what a person does, and where the steps are.
- **none** means nothing covers it. The last column says why, or what it would
  take.

`tests/test_coverage_doc.py` fails when an `auto` row names a job the workflow
does not have, or a label fragment that no longer appears in `functional/`. It
also fails when a named job does not run the module that holds the label, on an
endpoint the row lists, with `--provision-principals` when the row's principal
is one the suite creates. Rename a check, or drop it from a job, and this page
has to follow.

## The axes

| axis | values |
|---|---|
| principal | administrator user key (`SWUA…`), integration (`SWIA…`), non-admin user key, OAuth user token |
| revision | 2024-11-05, 2025-06-18, 2025-11-25 |
| era | handshake, stateless 2026-07-28 |
| result format | 6.7 envelope, 6.8 spec format |
| endpoint, session store | admin or Store; file or Redis |

The jobs that run the functional suite, and where they sit on those axes:

| job | runs | can fail the run | revision | result format | session store | principals | Store suite |
|---|---|---|---|---|---|---|---|
| `static` | nightly, `workflow_dispatch`, a PR with `run-evals` or `run-functional` | yes, through the admin suite | 2025-11-25 | 6.7 | file | admin key, plus the allowlist matrix on keys and OAuth tokens | yes, advisory |
| `revisions` | every run of `static`, after it | yes, through the admin suite | 2024-11-05 and 2025-06-18, one job each | 6.7 | file | admin key, plus the allowlist matrix on keys | yes, advisory |
| `next-major` | nightly, the `next_major` input, or a PR with `run-next-major`. It needs `static` to run, so the label works only together with `run-evals` or `run-functional` | no: the job is `continue-on-error`, and both suites run with `--advisory` | 2025-11-25 | 6.8 (`V6_8_0_0`) | file | admin key, plus the allowlist matrix on keys and OAuth tokens | yes, advisory |
| `session-store` | every run of `static`, after it | yes, through both of its steps | 2025-11-25 | 6.7 | Redis | admin key, and the OAuth flow as the administrator | no |

Every "format: both" below rests on `next-major` for its 6.8 half. So a 6.8
regression fails no run: it shows up as a warning on the nightly, or on a PR
that asks for the job.

Unless a row says otherwise, the principal is the administrator user key.

## Discovery

| test case | axes | how | why not |
|---|---|---|---|
| A fresh session advertises the meta-tools and no deferred tool. | endpoint: admin, Store. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "no deferred tools leak into the default surface", "advertised by default" | Store on Redis: `session-store` runs the admin suite only. |
| `?toolsets=` pins one toolset, several, or all before the first `tools/list`, ignores an unknown name, and leaves a plain connect alone. | endpoint: admin, Store. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "advertises exactly that toolset", "advertises the union", "ignores the unknown name", "a plain connect is unaffected by the feature" | Store on Redis: as above. |
| toolsets-list reports the pinned toolsets as enabled. | endpoint: admin, Store. revision: all three. | auto: `static`, `revisions`, `next-major`, `session-store`. "toolsets-list reports pinned toolsets as enabled" | Recorded as a skip naming https://github.com/shopware/shopware/pull/21772 while `shopware.sha` predates it. |
| toolsets-list returns well-formed toolsets that cover the deferred tools. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "every toolset has name/title/description/tools and enabled=false", "toolsets cover" | Store: only checks that toolsets-list returns a toolset and that one defers a tool. Title, description, the `tools` shape and `enabled=false` are not validated there, so this is a gap. |
| toolsets-list on Store returns a toolset that defers a tool. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "toolsets defer" | Redis: `session-store` runs the admin suite only. |
| toolset-enable grows `tools/list` and answers `listChanged`. | endpoint: admin, Store. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "succeeds with _meta.listChanged=true", "advertised after enabling" | Store on Redis: `session-store` runs the admin suite only. |
| The default tools stay advertised after an enable. | endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`, `session-store`. "default tools still advertised after enable" | Store: not checked. The Store run turns the check off and no reason is recorded, so this is a gap. |
| Enablement does not leak into another session. | endpoint: admin, Store. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "toolset enablement does not leak across sessions" | Store on Redis: `session-store` runs the admin suite only. |
| tool-search finds a deferred tool and caps its results at 20. | endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`, `session-store`. "tool-search finds deferred shopware-media-upload", "tool-search caps maxResults at 20" | Store: its tools are few, so it checks ranking instead, in the next row. |
| tool-search ranks a UCP cart tool in its first five results for a cart query. | endpoint: Store. revision: all three. | auto: `static`, `revisions`, `next-major`. "ranks a UCP cart tool for a cart query" | |
| Enabling every toolset in one session reaches the whole catalogue. | endpoint: admin. revision: all three. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "activated all", "all tools reachable" | Store: the journey enables every toolset and then calls the tools, which proves more. |
| Every advertised tool has an object-typed `inputSchema`, before an enable, after one, and in tool-search results. | endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`, `session-store`. "expose an object-typed inputSchema.properties", "tool schema conformance" | Store: not run, and no reason is recorded, so this is a gap. |
| `shopware-store-api-context` is deferred but directly callable, and returns a channel and a token. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "shopware-store-api-context (deferred, callable, returns channel+token)" | |
| Every core tool declares the read-only, destructive, idempotent and open-world hints core pins, in `tools/list` with every toolset enabled. | endpoint: admin, Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "declares its hints in tools/list" | A server older than https://github.com/shopware/shopware/pull/22058 records one skip naming it. Store on Redis: `session-store` runs the admin suite only. |
| tool-search returns the hints of the deferred `shopware-entity-delete` inside its tool definition. | endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`, `session-store`. "tool-search returns the hints of" | Store: its tool-search finds no deferred core tool with hints to compare. |

## Tool calls

| test case | axes | how | why not |
|---|---|---|---|
| Every admin tool in the check table answers a minimal call, dry-run where it mutates, and the result is asserted. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "(product, limit 1)", "(product by ID)" | Other principals: the allowlist matrix calls one probe tool per principal, not the table. |
| An app's MCP tool, prompt and resource reach the client with the app's own content, and an app tool whose app answers HTTP 500 or an empty body is a tool error with code `app_error`, never a result carrying the error page (https://github.com/shopware/shopware/pull/23790). | endpoint: admin. revision: 2025-11-25. format: 6.7. | auto: `static`. "an app MCP tool answers with the app's result", "whose app answers HTTP 500 is an app_error", "whose app answers an empty body is an app_error" | Other jobs: it installs an app, which changes the catalogue every later check reads, so one run per workflow is enough. |
| entity-upsert refuses a `mode` that does not match the stored data, an unknown field (naming the closest one), and `createdAt` on an update or a nested record and `updatedAt` anywhere, and accepts `createdAt` on a new record. entity-schema adds `storedValues` only on request, never repeating `allowedValues`. All dry runs. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "mode=create refuses a stored record", "names the closest field for an unknown one", "refuses createdAt on a nested record", "adds storedValues only on request" | A server without iteration 5 (https://github.com/shopware/shopware/issues/22035) records one skip per check, read off the tools' input schemas. The allowlist's resource-template entries are not checked yet; variant inheritance on reads is checked by hand, below. |
| entity-sync, -upsert, -delete, -read, -search, -aggregate and -schema answer an unknown entity with `invalid_arguments` and the entity meant in `details.suggestion`: "manufacturer" -> `product_manufacturer`, "products" -> `product`, "product_categry" -> `product_category`; never a translation entity, nothing for a name over 64 characters, and "tax_rate" -> `tax` (a known failure). entity-upsert suggests `taxRate` for field "rate" on tax (a known failure). All dry runs. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "every entity tool suggests product_manufacturer", "no entity tool suggests a translation entity" | A server without iteration 5 (https://github.com/shopware/shopware/issues/22035) records one skip per check. Synonyms such as "brand" are out of the suggester's reach by design. |
| A state-transition dry run checks only the first transition of a record and leaves its later ones to the commit (`actionValid: null`), and for two orders tells an available transition (`true`) from an unavailable one (`false`) without refusing the preview. All dry runs. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "state-transition dry run" | A server without iteration 5 (https://github.com/shopware/shopware/issues/22035) or with fewer than two orders records one skip per check. That a commit with an unavailable transition changes nothing needs `--allow-mutations` and is not checked. |
| shopware-tool-search ranks the tool a query means: upsert in the top 3 for stock and description updates, state-transition in the top 3 for paying, shipping and cancelling, sync first for "bulk import" and not in the top 3 for an average price, aggregate in the top 3 for "count products", and no tool whose description starts with "Deprecated" in any result. Searched with the server's default `maxResults`. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "tool-search returns no deprecated tool" | A tool the server does not have is a skip naming it. The store endpoint's ranking is the UCP cart row in the discovery mechanics. |
| shopware-tool-search finds the tool a merchant means for a corpus of 63 queries that covers every tool of the trunk lane, in its default results. The queries it misses today are listed, and the list is a ratchet: a new miss fails, and a listed miss that is now found fails until it leaves the list. | endpoint: admin. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "tool-search corpus: no query newly misses its tool", "tool-search corpus: every known miss still misses" | Measures the net effect of a scorer change; the rows above guard single regressions. A tool the server does not have skips its query. |

## Who calls: the allowlist matrix

The principals are created for the run and deleted after it, behind
`--provision-principals`. Each is checked on `tools/list`, `?toolsets=all`,
toolsets-list, toolset-enable, tool-search, `resources/list`, `prompts/list` and
a direct call.

| test case | axes | how | why not |
|---|---|---|---|
| The administrator user key is unrestricted and reaches the whole catalogue. | principal: admin user key. revision: all three. format: both. store: both. | auto: `static`, `revisions`, `next-major`, `session-store`. "all tools reachable" | |
| An integration with no allowlist sees the meta-tools only, and every call is refused. | principal: integration, flagged admin. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "integration-unset", "is listed no toolsets", "reaches only the meta-tools with ?toolsets=all" | Redis: the allowlist does not depend on where sessions live. |
| An integration with "All capabilities" reaches exactly what the administrator reaches. | principal: integration, flagged admin. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "integration-all", "is listed every toolset", "is shown every tool-search hit" | Redis: as above. |
| An integration allowlisted two tools from one toolset reaches exactly those two, not their siblings, and a tool from another toolset is refused. | principal: integration, flagged admin. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "integration-one-tool", "reaches exactly ", "is shown only reachable tools by tool-search" | Redis: as above. |
| A non-admin user with no allowlist sees the meta-tools only, and every call is refused. | principal: non-admin user key. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "user-unset" | Redis: as above. |
| A non-admin user allowlisted two tools reaches exactly those, and its ACL role still refuses one on `product` with `missing_privilege`. | principal: non-admin user key. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "user-one-tool", "on product with missing_privilege" | Redis: as above. |
| A non-admin user with "All capabilities" reaches what the administrator reaches, and its role still applies. | principal: non-admin user key. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "user-all", "on product with missing_privilege" | Redis: as above. A tool added after the selection was saved is not checked: the lane's catalogue does not change during a run. |
| An administrator user with a saved allowlist, two tools or an empty list, is still unrestricted. | principal: admin user key. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "admin-one-tool", "admin-empty", "is listed every toolset" | Redis: as above. |
| An integration not flagged admin is held to its role: allowlisted tools only, and `missing_privilege` on `product`. | principal: integration, not flagged admin. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "integration-acl-one-tool", "on product with missing_privilege" | Redis: as above. |
| Another principal's request on an admin session gets the 404 of an unknown session, its `DELETE` is refused, and the owner's session still answers. | principal: a second integration. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "another principal's request is refused like an unknown session", "another principal's DELETE is refused", "the owner's session survives the foreign DELETE" | A server older than https://github.com/shopware/shopware/pull/21860 records one skip naming it. Store: its sessions are not bound. `session-store` runs without `--provision-principals` and records skips. |
| A new access token of the same integration keeps its session. | principal: a second integration, by OAuth `client_credentials`. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "a new access token of the same integration keeps the session" | A session opened before the update is refused once, which core's integration tests cover. |
| entity-upsert needs `tax:create` for mode=create and `tax:update` for mode=update: a role with one may preview its mode and is refused the other with `missing_privilege` naming it in `details.privileges`. With mode=upsert, `create` decides a new id and `update` a stored one. All dry runs. | principal: integration, not flagged admin. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "alone may preview mode=create", "alone is refused mode=update", "alone may preview mode=update", "alone is refused mode=create", "mode=upsert needs" | A server without iteration 5 (https://github.com/shopware/shopware/issues/22035) records one skip per check. `session-store` runs without `--provision-principals` and records skips. |
| A role with neither `tax:create` nor `tax:update` gets the same refusal, naming both, for a stored and a missing id, so it cannot learn which ids exist. | principal: integration, not flagged admin. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "a stored and a missing id get the same refusal" | mode=create and mode=update name only their own privilege, by design: the mode alone decides them. |
| A refusal the DAL raises, for a nested `tax_rule` of a tax the role may write, names `tax_rule:create` in `details.privileges`. | principal: integration, not flagged admin. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "a refusal from the DAL names the privilege" | |
| An allowlist holding one concrete URI of the OpenAPI entity template keeps the template in `resources/templates/list`, completes only that entity, and reads only that one; an allowlist with no resources hides the template. The capabilities route lists the template, so the Administration can grant it. | principal: integration, flagged admin. endpoint: admin. revision: all three. | auto: `static`, `revisions`, `next-major`. "a concrete URI keeps its template", "no resource hides the entity template", "completion offers only the allowlisted entity", "resources/read serves the allowlisted entity", "the capabilities route lists the entity template" | `debug:mcp` filters the templates by an integration's allowlist too; it is a console command, which the suite cannot run. |

## Who calls: OAuth

`functional/oauth.py` walks the flow with no browser and posts the consent
decision itself. It runs once per job, at 2025-11-25, so `revisions` records a
skip for it.

| test case | axes | how | why not |
|---|---|---|---|
| A 401 names the protected resource metadata, both metadata documents are served, and PKCE S256 is advertised without dynamic client registration. | principal: OAuth admin token. store: both. format: both. | auto: `static`, `session-store`, `next-major`. "challenge names resource_metadata and no error code", "authorization server metadata at the RFC 8414 URL", "S256 PKCE advertised", "no registration_endpoint" | Older revisions: discovery is HTTP and does not depend on the revision a session negotiates. |
| The authorization code grant with PKCE yields a token bound to the MCP endpoint, which opens a session, lists and calls tools, and refreshes. | principal: OAuth admin token. store: both. format: both. | auto: `static`, `session-store`, `next-major`. "code, PKCE and resource exchanged for a token", "token audience is the client and the MCP endpoint", "bearer token opens an MCP session", "refreshed token still bound to the MCP endpoint" | Older revisions: as above. |
| An MCP-bound token is refused on the rest of the Admin API, the system health check and the full Administration snippets. | principal: OAuth admin token. | auto: `static`, `session-store`, `next-major`. "MCP-bound token refused on ", "MCP-bound token gets only the anonymous admin snippets" | |
| A foreign resource, a wrong verifier, a consent without the resource and a denied consent are refused for the reason under test. | principal: OAuth admin token. | auto: `static`, `session-store`, `next-major`. "foreign resource answered with invalid_target", "wrong PKCE verifier refused", "consent without the resource", "denied consent redirects with access_denied and iss" | |
| `?toolsets=` survives discovery: the challenge and the metadata keep the query, and a grant for the pinned URL yields a token for the bare endpoint that opens a session on both. | principal: OAuth admin token. | auto: `static`, `session-store`, `next-major`. "the challenge's resource metadata URL keeps the query", "the metadata resource keeps the query", "a grant for the pinned URL yields a token for the bare endpoint", "that token opens a session on the " | |
| An https and a `cursor://` redirect URI go through consent and get a code. | client: any https client, Cursor. | auto: `static`, `session-store`, `next-major`. "redirect URI goes through consent and gets a code" | |
| A plain-http redirect URI outside loopback is accepted under `APP_ENV=dev`. | client: a misconfigured one. | auto: `static`, `session-store`, `next-major`. "is accepted under APP_ENV=dev" | |
| A plain-http redirect URI outside loopback is refused with `FRAMEWORK__OAUTH_INSECURE_REDIRECT_URI` under any other environment. | client: a misconfigured one. | manual: run the functional suite against a lane with `APP_ENV=prod` and `MCP_EVALS_APP_ENV=prod`, as the trunk lane does. | Every CI lane runs `APP_ENV=dev`. The check exists, and it passed on the trunk lane on 2026-10-23. |
| Users signing in with a password get their own MCP-bound token, and each token goes through the whole allowlist matrix: no allowlist, two tools, "All capabilities", and an administrator with two tools. | principal: OAuth user token. | auto: `static`, `next-major`. "signs in to the Administration", "consents and gets an MCP-bound token", "oauth-user-unset", "oauth-user-one-tool", "oauth-user-all", "oauth-admin-one-tool" | Redis: `session-store` does not provision principals. An OAuth integration does not exist: integrations use `client_credentials`, which is the access-key row above. |

## Across revisions

These checks open their own session on each revision, whatever the run
negotiated, so only the 2025-11-25 run carries them. The `revisions` jobs record
a skip saying so: "result format, large results, stateless era".

| test case | axes | how | why not |
|---|---|---|---|
| A result has the right shape on each revision: `structuredContent` exactly from 2025-06-18 and agreeing with the text, `isError`, the error code and the `generatedAt` stamp. | endpoint: admin, Store. revision: all three, in one run. format: both. | auto: `static`, `next-major`, `session-store`. "result format", "unknown entity", "missing record" | A server older than https://github.com/shopware/shopware/pull/20948 records one skip naming it. |
| A result above 100 KB is stored behind a signed pointer, in the shape each revision expects. | endpoint: admin. revision: 2024-11-05 and 2025-06-18, in one run. format: both. store: both. | auto: `static`, `next-major`, `session-store`. "stored behind a signed pointer" | 2025-11-25: the pointer's shape changes at 2025-06-18 and nowhere else, so one revision on each side is enough. Store: no Store tool can be made to offload, and "large results (store)" records that. |
| The pointer reads back for the same principal on a new session, and a later expiry under the same signature is refused. | endpoint: admin. revision: the run's own. store: both. | auto: `static`, `next-major`, `session-store`. "the same principal reads it on a new session", "a later expiry under the same signature is refused" | The one-hour expiry is time-bound and covered by core's unit tests: "expires after an hour" is a recorded skip. |
| Another principal is refused the pointer. | principal: a second integration. endpoint: admin. | auto: `static`, `next-major`. "another principal is refused" | `session-store` runs without `--provision-principals` and records a skip. |
| The stateless 2026-07-28 revision is refused, and the refusal lists the handshake revisions. | era: stateless. endpoint: admin, Store. | auto: `static`, `next-major`, `session-store`. "handshake revisions offered", "stateless " | A skip until https://github.com/shopware/shopware/issues/19969. An answer fails until the stateless scenarios exist. |
| On the stateless revision, `server/discover` and `tools/list` may be cached for 60 s, a tool result not at all, and every hint is private. | era: stateless. endpoint: admin, Store. | auto: `static`, `next-major`, `session-store`. "server/discover may be cached for 60 s", "tools/list may be cached for 60 s", "a tool result is not cached" | A server older than https://github.com/shopware/shopware/pull/22033, or one that refuses the revision, records a skip. Store on Redis: `session-store` runs the admin suite only. |
| On the stateless revision, `shopware://entities` may be cached for an hour and `shopware://currencies` for five minutes, and the handshake `resources/read` carries no hint. | era: stateless and handshake. endpoint: admin. | auto: `static`, `next-major`, `session-store`. "may be cached for", "resources/read carries no cache hint" | The other five reference resources share these two TTLs and are covered by core's unit tests. Store: it serves no reference resources. |
| The stateless Store `server/discover` does not advertise `tools.listChanged`, because the Store endpoint has no list changes to deliver. | era: stateless. endpoint: Store. | auto: `static`, `next-major`. "does not advertise tools.listChanged" | A Store that still advertises it is a skip naming https://github.com/shopware/shopware/pull/22032 while `shopware.sha` predates it. |

## Session store

Run by `python -m functional.sessions` on the Redis lane, against both endpoints
when the lane has a sales-channel key.

| test case | axes | how | why not |
|---|---|---|---|
| `initialize` writes the session to Redis, and the key expires with the session's TTL. | endpoint: admin, Store. store: Redis. | auto: `session-store`. "session written to Redis", "session key expires with the session TTL" | File store: nothing to measure. |
| A session is refused on the other endpoint. | endpoint: admin, Store. store: Redis. | auto: `session-store`. "session refused on " | Without a sales-channel key there is no Store session to compare, and it records a skip. |
| `DELETE` removes the session from Redis. | endpoint: admin, Store. store: Redis. | auto: `session-store`. "DELETE removes the session from Redis" | |
| The server refuses a session once its Redis key is gone, with 404 and `Session not found or has expired.` | endpoint: admin, Store. store: Redis. | auto: `session-store`. "session refused once its Redis key is gone" | |

## UCP buyer journey

The journey commits: it creates a cart and a checkout and places a real order.
It runs behind `--allow-mutations`, which CI passes because the lane dies with
the job. The Store suite is advisory in every job.

| test case | axes | how | why not |
|---|---|---|---|
| A guest finds a product, loads it with its variants, fills and edits a cart, applies a promotion code, checks out and places an order, and cancels a cart. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "find a product to buy", "load the product with its variants", "apply a promotion code", "place the order", "cancel the cart" | Redis: `session-store` runs no Store suite. |
| An order read is refused, for a guest and a signed-in customer alike: on SDK v1 only a verified signature from the platform that placed the order reads it, and the sales-channel key is shared. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "read the placed order back" | Redis: as above. A successful read-back needs the suite to sign its requests (RFC 9421), which it does not. |
| A signed-in customer runs the same journey, with the same requests. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "find a product to buy" | Redis: as above. |
| A signed-in customer can place a second order. | endpoint: Store. revision: all three. format: both. | auto: `static`, `revisions`, `next-major`. "a signed-in buyer can place a second order" | Redis: as above. |

## By hand, or not at all

| test case | axes | how | why not |
|---|---|---|---|
| claude.ai connects through the real consent page, with `?toolsets=` on the URL. | client: claude.ai. principal: OAuth user. | manual: add the lane as a custom connector, approve on the consent page, and list the tools. | A browser and a claude.ai account; no CI runner has either. |
| Claude Code connects through the real consent page. | client: Claude Code. principal: OAuth user. | manual: add the lane on `localhost:8100` with `claude mcp add`, approve, and list the tools. | A browser. The flow itself is automated with a probe client in https://github.com/shopware/shopware-mcp-evals/pull/103. |
| The Administration's "All capabilities" switch saves a snapshot, so a tool added later is not granted and the switch reads as off. | principal: integration. | manual: save "All", add a tool, and reopen the dialog. | The switch is Administration UI. The suite builds the same snapshot through `/api/_action/mcp/capabilities`. |
| Which protocol revision each real client negotiates, and what it passes to the model. | client: Claude Code, MCP Inspector, claude.ai, Cursor. revision, era. | manual: put a logging proxy in front of the lane and read each client's first requests. Claude Code and MCP Inspector were measured on 2026-10-22, and the results are in the plan. | claude.ai and Cursor are still open. They need a person, and the answer decides which client combinations need automation. |
| A ChatGPT connector. | client: ChatGPT. | none | Nobody has connected one yet. |
| Only MCP-bound tokens are accepted on subrequests the MCP endpoint marks. | principal: OAuth user. | none | It matters for app script tools only, and the lane has none. |
| The MCP rate limit counts per principal across tokens, and per IP for a request without one. | principal: any. endpoint: admin, Store. | none | setup-lane turns both MCP rate limiters off, so the suite can run hundreds of calls. https://github.com/shopware/shopware/pull/21861 is covered by core's tests. |
| An app install, update or removal, or a CLI change, reaches a stateless `subscriptions/listen` stream as `tools/list_changed`. | era: stateless. endpoint: admin. | none | The lane installs no app, and changing one mid-run would change the catalogue every later check reads. The allowlist edit proves the same bus from https://github.com/shopware/shopware/pull/22032. |
| A real entity-upsert reports `insert` and `update` per record, and a `mode` mismatch writes no record of the batch. | endpoint: admin. | manual: upsert a stored and a new tax in one call, then a `mode=create` batch with a stored id and a `mode=update` batch with a missing id, and read every record back through the Admin API. | The suite commits only with `--allow-mutations`, which CI passes to the Store journey alone. The dry runs are the entity-upsert row under "Tool calls". |
| A real entity-sync batch over two entities commits all or nothing, its error names the operation and the record, and its dry run reports the same operations as the real run. | endpoint: admin. | manual: sync a manufacturer upsert, five taxes of which one lacks `name`, and a tax delete; check that nothing is stored and the error names `taxes` and the record. Then run a valid payload as a dry run and for real and compare the `results`. `recordIndex` counts across the operations of a call, not inside one. | As above: it commits. |
| entity-sync writes stock and price of 200 products in one call, and the Admin API and the Store API return the new values. | endpoint: admin. | manual: create 200 products with one sync call, change their stock and price with a second, and compare both APIs. | A load case that writes hundreds of products. Without a messenger worker, 150 of the 200 keep a stale listing index, the same as with a plain `/api/_action/sync`. |
| entity-upsert refuses an unknown or read-only field inside an association with its nested pointer, for example `/prices/0/foo`. | endpoint: admin. | manual: upsert a product with `prices[0].foo`, then with `prices[0].createdAt`, as a dry run and for real. | Not automated yet: the auto row checks a nested `createdAt`, not a nested unknown field. Keys inside a JSON field, such as `prices[0].price[0].grosss`, are not validated, so a typo there is accepted. |
| entity-read and entity-search return a variant with the parent's name, price and active flag, the same as the Admin API with `sw-inheritance: 1`, the Store API and the Storefront. | endpoint: admin. | manual: create a parent and a variant with only `parentId`, `productNumber` and `stock`, read the variant through both tools, and compare. The Administration's variant page was not compared. | It needs a parent and a variant written for the run. |
| `includes` on a translated field returns only the requested fields in `translated`, in another language too. | endpoint: admin. | manual: search a product with `includes: {"product": ["id", "name"]}`, then the same in a session with `sw-language-id` set to German. | It needs a German translation written for the run. |
| entity-schema marks a field `inheritable` exactly where `/api/_info/entity-schema.json` flags it `inherited`. | endpoint: admin. | manual: compare both for product, order, customer, category and tax. Product matched on 79 of 79 fields, the others have none on either side. | Not automated yet. It only reads, so it could run in `static`. |
| The OpenAPI entity resource and entity-schema agree on allowed values and read-only fields. | endpoint: admin. | manual: compare `shopware://openapi/admin/entity/category` with entity-schema `category`. Known differences: OpenAPI requires `id` and `name` where entity-schema requires `name` on create, and only entity-schema has the `translations` association. | Not automated yet. It only reads. |
| A role with `product:create` alone commits `mode=create`, and is refused `mode=update` and `mode=upsert` on a stored id with `missing_privilege`. | principal: non-admin user key. endpoint: admin. | manual: give a user that role and an allowlist with the entity tools, then call each mode as a dry run and for real. | The write-privilege rows check the same split on `tax` as dry runs; a commit needs `--allow-mutations`. |
| entity-sync refuses the whole batch when the role may not write one of its entities, and names the missing privileges. | principal: non-admin user key. endpoint: admin. | manual: with `product:create` alone, sync a product upsert and a tax upsert (refused with `tax:create, tax:update`), then a product create and delete (refused with `product:delete`). | Not automated yet. A dry run is enough, so it could join the write-privilege rows. |
| The OpenAPI entity template completes and reads only the entities the caller's role may read. | principal: non-admin user key. endpoint: admin. | manual: as a user who may read order, product and tax, call `completion/complete` on `{entity}` and `resources/read` for `order` and `customer`. It offered 10 entities against 177 for the administrator, and refused `customer` with `-32002`. | Not automated yet. The allowlist rows check the template per allowlist, not per ACL role. |
| A real state-transition call moves order, transaction and delivery in one call, writes one history row each, and the Administration's order page shows the new states and their history. | endpoint: admin. | manual: dry run, then the real call with `order_transaction paid`, `order process` and `order_delivery ship` on a guest order; read back through the Admin API and `state_machine_history`, then open the order in the Administration. | It commits, and the order page is Administration UI. |
| state-transition checks every transition first and applies nothing if one is invalid; a transition that fails while applying keeps the ones applied before it, reports each as `applied`, `failed` or `notAttempted`, and only applied transitions send mails, flows and webhooks. | endpoint: admin. | manual: a batch whose third transition is invalid from the start, then `order process`, `transaction paid`, `transaction authorize`; compare mailpit, `log_entry`, `webhook_event_log` and a webhook receiver before and after with the stored states. | It commits and needs a mail catcher and a webhook receiver. The dry-run half is the state-transition row under "Tool calls". |
| A real state-transition call fires its flows, mails and webhooks, and the dry runs of state-transition, order-state, entity-upsert and entity-sync fire none and store nothing. | endpoint: admin. | manual: measure mailpit, `log_entry`, `webhook_event_log`, `messenger_messages`, `state_machine_history` and a webhook receiver around each call. | As above. |
| A role without `order:update` and `order_transaction:update` may preview transitions on state-transition and order-state, and the real calls are refused naming the missing privilege. | principal: non-admin user key. endpoint: admin. | manual: give a user read rights on order, transaction and delivery only, then call both tools as a dry run and for real, and read the states back. | Not automated yet. The refusal needs a real call, which the suite only makes with `--allow-mutations`. |
| The deprecated order-state skips an action the record's state does not offer, applies the others, and still answers `isError: false`. | endpoint: admin. | manual: call it with a `transactionAction` the transaction cannot take, for example `ship` on an open one. | By design, and the tool is deprecated. |
| The allowlist dialog of an integration and the allowlist card of a user list the iteration 5 tools with their descriptions and privileges, and warn about a missing static privilege. | principal: integration, non-admin user. | manual: open both in the Administration and read the tool list without saving. The readability findings are https://github.com/shopware/shopware/issues/23879. | Administration UI. The suite reads the same data from `/api/_action/mcp/capabilities`. |

The state-transition, order-state and allowlist dialog rows from iteration 5 passed on 2026-12-07 on the trunk lane, on the integration branch at https://github.com/shopware/shopware/commit/33ea69c3219, after the tools started to apply transitions one by one.
The other manual rows from iteration 5 passed on 2026-12-04, on https://github.com/shopware/shopware/commit/c02503201c8.
Both runs called the tools as raw JSON-RPC, not through an MCP client; the order page and the allowlist dialog were checked in the Administration.
