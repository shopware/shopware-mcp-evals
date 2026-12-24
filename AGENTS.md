# shopware-mcp-evals

Test suite for the Shopware MCP server (**MCP Server v2**: dynamic tool
discovery), run against a live instance. Two layers: **functional** (Python,
no LLM, all mutating tools dryRun-safe) and **LLM eval** (Python, prompts →
tool selection accuracy).

See `README.md` for the full picture and motivation; this file is the short
brief for coding agents.

## How a run flows

The CI pipeline. `setup-lane` is the composite action every job shares, which is
why a mistake in it takes down suites that have nothing to do with each other.

```mermaid
flowchart TD
    A[setup-lane<br/>install Shopware · plugins · demo data<br/>UCP exposure · signing key · promotion] --> B[Static checks]
    A --> C[Admin eval]
    A --> D{Store preflight}

    B --> B1[ruff · basedpyright · pytest]
    B --> B2[functional: admin + store<br/>at 2025-11-25]
    A --> G[Protocol 2024-11-05 · 2025-06-18<br/>functional at that revision]
    B --> B3[tool catalogue snapshot + drift]

    D -->|UCP answers| E[Store eval]
    D -->|UCP refuses| E2[Store suite skipped<br/>annotation names the gate]

    C --> F[Report]
    E --> F
    B --> F
    F --> F1[eval.compare_runs<br/>primary vs second validator]
    F --> F2[eval.summary<br/>job summary + PR comment]
    F --> F3[eval.cost_drift vs nightly baseline]
```

One fixture, from prompt to verdict. The scoring rule is the part worth
remembering: **the tool the model called is compared against `expected_tool`, and
the discovery trail is recorded but not scored.**

```mermaid
sequenceDiagram
    participant R as eval.runner
    participant M as Model
    participant S as MCP server
    R->>M: prompt + context + only the discovery tools
    M->>S: shopware-tool-search / toolsets-list
    S-->>M: candidate tools (v2: catalogue is not preloaded)
    M->>S: shopware-toolset-enable
    M->>S: the tool it settled on
    S-->>M: result (dryRun for anything mutating)
    M-->>R: tool calls + final text
    R->>R: score: called tool == expected_tool?
    R->>R: record tokens, cost, wall-clock, discovery rounds
```

## Conventions

- **Nothing consumes this repo, so there is almost no compatibility surface.**
  It is a test harness: no package is published, nothing imports it, there is no
  release and no downstream. Renaming a function, restructuring a module or
  redefining what `passed` means costs one thing — updating the callers in here.
  So don't spend effort on `BREAKING CHANGE:` trailers, `feat!:` titles,
  deprecation windows, aliases kept "for compatibility", or shims around our own
  code. Delete and move on.
  The one real exception is the **on-disk report schema**: `eval/compare_runs.py`
  and `eval/cost_drift.py` read reports from *earlier* runs (a cached nightly
  baseline, the files in `results/`), so a renamed or dropped result key breaks
  the comparison against history rather than a caller you can grep for. That is
  what `SCHEMA_VERSION` and the `.get()`-with-default reads in `eval/scoring.py`
  are for — add fields, tolerate their absence, and don't rename in place.
  None of this excuses the two things that do matter: a red build, and a
  threshold that has stopped measuring what it claims. When `passed` changed from
  "named the expected tool" to "the call ran and satisfied the fixture", the
  0.90/0.85 gates kept their numbers and silently stopped describing the same
  quantity. That is a real problem, and it is not a compatibility one — fix the
  gate, skip the ceremony.
- **No shell scripts for test logic.** Both layers are Python; the functional
  runner (`functional/runner.py`) reuses `mcp_client.py`. Don't add `.sh` runners —
  extend the Python runner or add a helper module. The shell that belongs here is
  CI glue under `functional/ci/*.sh` and the local-first entry point
  `scripts/trunk-lane.sh`, which sequences existing Python commands rather than
  implementing anything. Both trees are shellcheck-linted.
- **Add unit tests for new logic.** New functional / eval / client behavior gets
  a pytest test under `tests/` — offline, faking the MCP server (see the existing
  tests). CI gates on `ruff check` + `ruff format --check` + **`basedpyright`** +
  `pytest --cov` (floor 90%) + `shellcheck` on every push, so keep them green.
  `basedpyright` runs in `recommended` mode over source **and** tests, at zero
  errors and zero warnings — a bare `dict` in a new signature will fail it.
- **Three prompts per tool, differing in kind.** Every tool needs at least three
  fixtures: a canonical phrasing, a paraphrase avoiding the tool's own
  vocabulary, and a boundary case set against a sibling tool. Restating one
  sentence three ways proves nothing — the goal is to catch a description that
  only works for one lucky wording. `tests/test_fixtures.py` enforces the count
  (plus id/prompt uniqueness and toolset correctness) against
  `tool-history/latest.json`, so a new server-side tool fails the unit tests
  until it has prompts.
- **Two workflows, and the heavy one is five jobs plus a matrix.** `lint.yml` is the fast gate
  (ruff, ruff format, basedpyright, pytest+cov, then ShellCheck **twice** — once
  over `functional/**/*.sh` + `scripts/**/*.sh`, once over the shell inside
  workflow `run:` blocks via `scripts/lint_workflow_shell.py`; `toollint` also
  runs there — its prose findings advisory, its two parameter counts ratcheted
  against `tool-history/lint-budget.json`). `mcp-evals.yml` runs
  `static` → (`admin-eval`, `store-eval`, `session-store`, `revisions`) → `report`, each
  building its own lane via `.github/actions/setup-lane` on the commit `static`
  resolved (`session-store`: see [Session store](#session-store)). It installs
  Shopware at the pinned `shopware.sha` and checks the plugin repos out at their **default branch**, so
  plugin churn can turn a run red without a change here — except
  `agentic-commerce`, which is checked out at `feature/sdk-v1` (with
  ucp-php-sdk `1.0.0-beta12`) until that branch merges, because the Store suite
  speaks its tool shape and no longer main's. Both fallbacks sit in setup-lane
  and go when it merges; `agentic_commerce_ref` / `ucp_sdk_ref` override them.
  The lane cannot be shared between jobs: it is a live MySQL plus a daemonised
  server. Each job pays ~140s for its own, in parallel. What that buys is a
  failure you can locate — one job failing no longer skips the rest, which used
  to make an admin fixture failure look like "the plugin is missing".
  The Store/UCP part runs by default; skip it with `run_store=false`.
  A sixth, advisory job, `next-major`, builds its lane with `feature_flags:
  V6_8_0_0` and runs the functional suite at 2025-11-25: nightly, the
  `next_major` dispatch input or the `run-next-major` label. A plugin that does
  not boot under the flag is deactivated, named in a warning, and its tools go
  missing from that lane. It is not a dependency of `report`.
  Two more, `revisions`, are a matrix: `Protocol 2024-11-05` and `Protocol
  2025-06-18` run the whole functional suite, admin and store, at that revision,
  so a red check names the revision that broke. `static` is the 2025-11-25 run
  and the only one that keeps the checks comparing revisions with each other;
  the matrix jobs record a skip for them. 2025-03-26 is left out because the
  server renders it like 2024-11-05. The LLM eval stays on 2025-11-25.
- **Never let a job write state you care about.** `--allow-mutations` places a
  real order. CI sets it because the instance dies with the job; a developer's
  shop does not. If you add anything that commits, gate it the same way and
  record the skip rather than omitting it silently.
- **Say whether a failure is known.** A functional failure that is already
  filed goes in `functional/known_failures.py`: check label, error fragment,
  issue, what it waits for. The runner then posts it as a notice naming the
  issue, leaves it out of the exit code, and posts a warning when the check
  passes again so the entry gets deleted. Anything else is an error, or a
  warning under `--advisory`, saying it is new. An advisory step uses
  `--advisory`, never `continue-on-error`: an allowed-to-fail step still posts
  GitHub's bare "Process completed with exit code 1" on a green job, and that
  names neither the step nor the check. Annotations are on by default under
  GitHub Actions. Only the static lane posts setup-lane's happy-path notices
  (`announce: 'true'`), because seven identical copies buried the rest.
- **The eval workflow is opt-in on PRs.** It runs nightly and on
  `workflow_dispatch` unconditionally, but on a pull request only when the PR
  carries the **`run-evals`** label — it costs a Shopware install and real OpenAI
  credit, and most changes here are covered by `lint.yml`. Add the label to start
  a run; it then re-runs on each push while the label stays. Unlabelled PRs show
  the job as skipped rather than not appearing at all.
- **Functional only, without the LLM.** The **`run-functional`** label on a PR, or
  the `functional_only` dispatch input, builds the lanes and runs the functional
  suites but skips the Admin and Store evals. Use it for changes that cannot move
  tool selection, such as a protocol fix in core tested via `shopware_ref`.
  `run-evals` wins when a PR carries both labels.
- **`openai` is the only working provider.** The repo has `OPENAI_API_KEY` and
  `PLUGINS_PAT`, no `ANTHROPIC_API_KEY`, so `eval_provider` is a one-option
  dropdown. The runner itself supports `--provider anthropic` and the workflow
  already passes the secret through — enabling it is adding the secret plus one
  line to the input's `options`.
- **One job summary, rendered once.** Each `eval/runner.py` invocation writes a
  JSON verdict row (`--summary-row`, `--suite-label`, `--advisory`) and the
  final `eval/summary.py` step renders every row, plus the cross-model
  comparison, into `GITHUB_STEP_SUMMARY`. Don't append markdown to the step
  summary from the runners: three processes appending cannot form one table,
  which is how the summary ended up as three one-row tables repeating each
  other's numbers, with an unlabelled Store row at the bottom.
  `compare_runs.py` still prints its full report (including the per-model rate
  table) to stdout for local use — only the CI render is centralized, and it
  drops the rates because `summary.py` already shows them per suite.
  The functional suite is in the same page, one row per **lane** (default,
  2024-11-05, 2025-06-18, 6.8, Redis), endpoint and **caller** (the suite's own
  key, the allowlist principals, OAuth), with new and expected failures apart,
  then one "Differs by lane" line, or the checks whose result changes between
  lanes. It reads fields, not labels: `--lane` on `functional.runner` and
  `functional.sessions` puts `lane` (and `endpoint`) on the report, and the
  Reporter stamps `principal` on each record — a section running as another
  caller wraps itself in `rep.as_principal(...)`; `verify_principal` picks
  `oauth` or `allowlist` from the credential. Each lane uploads its reports as
  `functional-<lane>`, and `report` reads those (`--functional`), never the
  merged `results/`, where the eval jobs re-upload static's. `report` waits for
  `revisions`, not for `next-major`, whose row reads "not finished" when its
  report is not there yet. A line under the eval rates names the revision the
  LLM eval ran at, from its reports' `protocol_version`.
- **Attribute failures to a repository.** `ownership.py` maps a tool name to
  the codebase that owns it (core / dev-tools / merchant-tools /
  agentic-commerce) by longest-matching prefix, and core is gated on its own
  denominator so a core regression cannot be averaged away by clean plugin
  numbers. Add new prefixes there, not inline: `tests/test_ownership.py` fails
  when a tool in `tool-history/latest.json` matches none of them, which is the
  point — an unattributed tool would silently be filed under core.
- **Pin the tooling, range the runtime.** `eval/requirements.txt` keeps ranges
  (with major caps) so CI tests against current SDKs; `requirements-dev.txt`
  pins `ruff` exactly and bounds `pytest`. A linter release adds rules and
  turns CI red with no code change, which is not a failure worth having.

## v2 invariants (read before touching the runners)

- A fresh session advertises only **non-deferred** tools. Deferred tools hide
  until their toolset is enabled — but stay directly callable if allowlisted.
  The allowlist is the call boundary; advertising is not.
- `tools/list` is cursor-paginated — always walk `nextCursor` (see
  `mcp_tools_list_all`), never assume one page.
- The three meta-tools (`META_TOOLS` in `mcp_client.py`):
  `shopware-tool-search`, `shopware-toolsets-list`, `shopware-toolset-enable`.
- `shopware-toolset-enable` persists per `Mcp-Session-Id`. Discovery-mode eval
  therefore opens a **fresh session per fixture** so enablement can't leak.
- **`?toolsets=` pins toolsets before the first `tools/list`** — `/api/_mcp?toolsets=order,media`,
  or `?toolsets=all` (spelled out, not `*`). shopware/shopware#20509, and the only
  mechanism that works for a client like claude.ai, which reads `tools/list` once
  per connection and never again — `toolset-enable` always arrives too late for
  it. Both endpoints honour it. Unknown names are ignored rather than fatal, and
  it is **visibility only**: the allowlist and per-tool ACL still apply.
  `Endpoint.with_toolsets()` builds a pinned clone that keeps the credentials,
  which matters on store where rebuilding would mint a different cart token.
  `shopware-toolsets-list` must report the pinned toolsets as `enabled`, or a
  model enables tools it already has. Before shopware/shopware#21772 it listed
  them disabled; the functional check records that exact symptom as a skip
  naming the PR (`PINNED_REPORTED_DISABLED`) until `shopware.sha` carries the
  fix, then the tolerance goes.
- **A tool can fail while the transport succeeds.** UCP reports every failure as
  HTTP 200 without a JSON-RPC error. The result carries `{"success": false}` in
  its text, or `isError: true` with plain text from shopware/shopware#20948 on.
  Anything
  asserting on a tool call must read it through `mcp_result.read_result` and its
  `failure`, or it is blind to the entire Store failure mode — which is exactly
  what happened to 27 admin checks for months.
- **Never parse the first text block yourself.** A result arrives in one of three
  shapes: the legacy `{"success", "data", "_meta"}` text, the `v6.8.0.0` format
  (plain data first, metadata in blocks of its own), or plain text — plus
  `structuredContent` and `resource_link` blocks from protocol 2025-06-18 on
  (shopware/shopware#20948, #20951). `read_result` knows all of them, and
  `ToolOutcome.envelope` is the legacy-shaped view the fixtures' `data.…` paths
  are written against. Since shopware/shopware#21844 the revision picks the
  format: legacy before 2025-06-18, spec from it on, with the model's metadata
  in `structuredContent._meta`. `format_for` and `format_verdict` in
  `mcp_result` are the era helpers; the verdict tells a server since the PR
  from an older one that sends one format on every revision, which keeps its
  older rules (the pinned `shopware.sha` is one).
- **The protocol revision is an endpoint property.** Sessions ask for
  `DEFAULT_PROTOCOL_VERSION` (2025-11-25 since a paired run read 99% on both it
  and 2024-11-05, where the gates were first measured);
  `Endpoint.with_protocol()` and `--protocol-version` on both runners pick
  another, and `mcp_init` fails if the server negotiates anything else. See
  `docs/plans/protocol-eras.md` for the matrix this is building towards.

## UCP: seven gates before a tool runs

All defaults, none visible in any tool description, and each fails the whole
Store suite. In order of when they fire:

| gate | symptom | fix |
|---|---|---|
| **`APP_ENV`** | any UCP call → `internal: The tool call failed unexpectedly.` and REST 500 `Internal server error.` | **must not be `test`.** `TestAgentProfileFetcherCompilerPass` swaps the real HTTP profile fetcher for `StaticAgentProfileFetcher`, which throws `LogicException: No profile configured` unless a PHPUnit test called `setProfile()` on it. No configuration can fix this. |
| **exposure** | profile serves `{"services":{},"capabilities":{}}` | `active: true` + `mcp` in `enabledTransports`. **Not settable from the console** — see below |
| `signaturePolicy` | `Missing signature headers` | defaults to `strict`; `ucp:config:set --signature-policy=log` on a throwaway lane. The suite signs every Store request (`ucp_signing.py`), but `log` is the one policy both halves pass under: `off` skips verification, so the signed customer's order read is refused, and `strict` refuses the unsigned guest's whole journey |
| `agentAllowlist` | `Agent profile host is not allowed` | falls back to the sales-channel domains; `--agent-allowlist=<host>` |
| `platformAllowlist` | `Platform profile host is not allowed` | falls back to the **host of the incoming request**; `--platform-allowlist=<host>` |
| plain http | `Plain http is only allowed when profile fetching development mode is enabled` | set `ucp_sdk.discovery.development_mode: true` in `config/packages/` (SDK v1; the pre-v1 root key `profile_fetching_development_mode` is now an unrecognized option that breaks the container). The `SWAG_AGENTIC_COMMERCE_UCP_PROFILE_FETCHING_DEVELOPMENT_MODE` env var works only if it reaches the process serving the request — the daemonized server, the CLI and the runner are three different environments, so `.env.local` is not enough. `isLocalHost()` accepts `localhost`, `127.0.0.1`, `::1` and `.localhost` subdomains. |
| platform profile | `422 profile_malformed`: `The platform profile violates the UCP profile schema.` | SDK v1 validates the fetched profile against `platform_schema`, which requires `spec` **and** `schema` on every payment handler. The shop's `/.well-known/ucp` is a business profile and omits `schema`, so it cannot stand in for the agent's. `python -m ucp --public-dir <shopware>/public` publishes the suite's own as `/mcp-evals-ucp-agent.json` (setup-lane does), and `UCP-Agent` must be a bare `profile="<url>"` — a leading token is `400 invalid_profile_url` on SDK v1. |

### Exposure lives in the plugin's own table, not `system_config`

`UcpConfigService::getConfig($salesChannelId)` reads `$this->repository->find()`
and returns immediately when it finds a row. `system_config` is only a *legacy
fallback*, used when the table has no row and then migrated into it.

So on a fresh install — which always has a row — `system:config:set
SwagAgenticCommerce.config.active true` writes a row **nothing reads**, and
`system:config:get` reads it straight back, so the write looks like it worked.
This cost seven CI runs. A long-lived local instance behaves differently because
it *predates* the table: its legacy rows hit the fallback and were migrated in.

`ucp:config:set` writes through the service (correct store) but has **no option**
for `active`, `enabledTransports` or `enabledCapabilities`. The only console-free
path is the route the Administration uses:

```bash
curl -X PUT "$APP_URL/api/_admin/ucp/sales-channels/$SC_ID/config" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"active":true,
       "enabledTransports":["rest","a2a","embedded","mcp"],
       "enabledCapabilities":["catalog","cart","discount","checkout","order"]}'
```

`saveConfig` merges partial payloads, so this can set the Exposure subset and
leave signature policy and allowlists to `ucp:config:set`.

**Verify with `ucp:config:show`** (reads through the service) and by fetching
`/.well-known/ucp`. Never with `system:config:get` — it can report values the
application never sees. `debug:config ucp_sdk` is unusable with the plugin
installed: it dies with *"Adding definition to a compiled container is not
allowed"*.

### Diagnosing a UCP failure in CI

Hard-won and cheap to forget:

- **A single ANSI-coloured line anywhere in a job makes the whole log
  unretrievable through the REST API** (`the response contains terminal escape
  sequences`), and a *passing* job's log is not retrievable at all. Put facts in
  `::warning::`/`::notice::` annotations, and pass `--no-ansi` to every console
  command. Six runs were spent on diagnostics that could not be read.
- **The application log is not under `shopware/var/log` when the server runs under
  `symfony server:start`** — check `$HOME/.config/symfony-cli/log` too, and note
  that only `dev` reliably writes `var/log/dev.log`.
- **Both transports flatten every error.** MCP answers `internal` and REST
  answers `Internal server error.` with no `code` and no `severity`, so the
  message is the only signal. When it is anonymous, the fastest route is to patch
  `ExceptionListener`'s fallback branch to append `$throwable::class` and
  `getMessage()`; that is what identified `APP_ENV=test`.

Two more things that look like tool bugs and are not:

- **UCP resolves its config from the domain the request arrives at**, not from
  the `sw-access-key`. Measured: one key, one configured channel, answering OK
  through a registered domain and `Missing signature headers` through an
  unregistered one, because the unregistered host silently reads defaults.
- **The profile URI is fetched by the server, mid-request.** It must name a
  host:port *the server* can reach — a host-mapped port is not one. A failure
  there escapes as a bare `internal` with nothing logged: measured, a valid
  profile answers in ~0.16s and a 404 fails in ~0.19s with exactly that error.
  `eval/preflight.py` probes the URI and says which it is.

## Setup

```bash
cp .env.example .env   # fill in credentials
pip install -r eval/requirements.txt
pip install -e . --no-deps   # makes `from mcp_client import ...` resolve anywhere
# or use the included venv: source .venv/bin/activate
```

## Running tests

```bash
# Layer 0 — static: description checks over the committed catalogue snapshot.
# No server, no model, no tokens. Advisory: always exits 0.
python -m toollint

# Everything free, against a local trunk lane, before spending CI.
scripts/trunk-lane.sh
scripts/trunk-lane.sh --eval

# Registry: does the server's declared ACL agree with toolclass? Both servers —
# without --scope, debug:mcp prints an Admin API and a Store API block
# (shopware/shopware#18848), and registry_check checks each on its own.
bin/console debug:mcp --tools --no-ansi > /tmp/m.txt
python -m eval.registry_check --from-file /tmp/m.txt

# Can ONE tool actually run? ~1s, no model. Fails with a named cause, and on a
# store failure fetches the UCP profile URI to say whether it is one.
python -m eval.preflight --endpoint store

# Layer 1 — functional: v2 discovery mechanics + per-tool dryRun-safe calls
python -m functional.runner
python -m functional.runner --skip-media-upload
python -m functional.runner --skip-dev-tools
python -m functional.runner --provision-principals  # CREATES integrations, users, a role (deleted after)
python -m functional.runner --app-fixture  # INSTALLS a throwaway app (removed after); see functional/assets/README.md

# Layer 2 — LLM eval. Discovery mode only: default surface + agentic meta-tool
# loop. There was a `baseline` mode (full catalogue, single shot); it was removed
# because it graded the first call without exempting the discovery meta-tools it
# had put in the catalogue, so 40 of its 42 failures were the model correctly
# calling shopware-toolsets-list. `--modes baseline` now errors with that reason.
.venv/bin/python3 -m eval.runner                          # Anthropic, the default provider. There is NO team
                                                          # Anthropic key: use --provider openai, the CI
                                                          # workflow, or eval.claude_code below.
.venv/bin/python3 -m eval.runner --provider openai        # OpenAI
.venv/bin/python3 -m eval.runner --provider github        # GitHub Models (free, needs GITHUB_TOKEN)
.venv/bin/python3 -m eval.runner --max-steps 8
.venv/bin/python3 -m eval.runner --discovery-concurrency 12  # 4 by default; CI disables the MCP rate limiter and uses 12
.venv/bin/python3 -m eval.runner --category disambiguation
.venv/bin/python3 -m eval.runner --id disambig_count_vs_search
.venv/bin/python3 -m eval.runner --no-system-prompt       # ad-hoc, skip system prompt
.venv/bin/python3 -m eval.runner --output results/x.json  # custom report path
.venv/bin/python3 -m eval.runner --arm preloaded          # the whole catalogue pinned at
                                                          # connect time (?toolsets=all),
                                                          # meta-tools kept. Graded like
                                                          # discovery; compare the two for
                                                          # what preloading buys. In CI:
                                                          # the `preloaded_arm` dispatch
                                                          # input or the `run-preloaded`
                                                          # PR label. Advisory, opt-in.
.venv/bin/python3 -m eval.runner --auth oauth             # sign in over OAuth (#21862) instead of
                                                          # sending the key; see Auth. In CI:
                                                          # nightly, `oauth_arm` or `run-oauth`.
.venv/bin/python3 -m eval.runner --triage                 # re-run ONLY the failures under
                                                          # the isolated + full arms.
                                                          # In CI: nightly, the `run-triage`
                                                          # PR label, or the `triage`
                                                          # workflow_dispatch input.

# Cost of a run vs the previous one, per fixture. Warns, never gates.
.venv/bin/python3 -m eval.cost_drift --current results/eval-primary.json \
                                     --previous baseline/eval-primary.json

# Snapshot the full catalogue for drift detection
.venv/bin/python3 eval/snapshot_tools.py --output tool-history/latest.json

# Store API / UCP endpoint (needs SW_SC_ACCESS_KEY = a sales-channel access key)
python -m functional.runner --endpoint store

# The UCP buyer journey. COMMITS: creates a cart and a checkout and PLACES A REAL
# ORDER. Disposable lanes only. Without the flag every step is skipped with that
# reason, and a test asserts no call escapes the guard.
python -m functional.runner --endpoint store --allow-mutations

# The customer half of the journey registers mcp-evals-customer@example.invalid on
# first run and logs it in after. Override with UCP_JOURNEY_CUSTOMER_EMAIL /
# UCP_JOURNEY_CUSTOMER_PASSWORD to use an account that already exists.

# Gate the eval on what the static layer proved. A fixture whose expected tool
# failed is skipped WITH THAT REASON rather than graded, so a plugin bug is not
# charged to the model. An absent file grades everything.
.venv/bin/python3 -m eval.runner --endpoint store \
    --tool-health results/tool-health-store.json

# Which context prompts to send, named after the install each mirrors.
.venv/bin/python3 -m eval.runner --context-prompts core     # vanilla Shopware
.venv/bin/python3 -m eval.runner --context-prompts none     # the control arm

# A local model. Reads /v1/models to record which one actually answered.
.venv/bin/python3 -m eval.runner --provider lmstudio --discovery-concurrency 1

# A second vendor next to OpenAI (Google's OpenAI-compatible endpoint, GEMINI_API_KEY).
# Advisory and local: its rate is not comparable with the gated arms, its
# per-fixture differences from them are the point.
.venv/bin/python3 -m eval.runner --provider gemini --category unambiguous

# Through your logged-in Claude Code CLI (no API key; bills your subscription).
# Measures Claude Code as an MCP client, its own tool loading included, so it is
# local and advisory: never gated, never compared with the arms above. Claude
# Code talks to eval/claude_code_proxy.py, which forwards a call only the way the
# runner would (dryRun forced, unsafe tools not executed) and logs it; grading
# replays that log through the runner's own is_answering, handle_answering_call
# and settle.
# Per-fixture transcripts and logs: results/claude-code-<ts>/<fixture-id>/.
.venv/bin/python3 -m eval.claude_code --id entity_search_orders --model haiku

# Unit tests (offline, no server) — reporting, runner logic, throttle retry
.venv/bin/python3 -m pytest tests -q
.venv/bin/python3 -m pytest tests -q --cov   # enforces the 90% branch-coverage floor
```

> **Measured under the new definition of `passed`** (tool executed, result
> asserted, recovery allowed): primary **99%** (95/96, core 100%), second
> validator **88%** (84/96, core 88%). Both clear 0.90/0.85, so neither
> threshold moved.
>
> Getting there took one detour worth knowing about. Earlier runs read 95% and
> **79%**, and the spread was not the models: all five of the primary's failures
> and six of the validator's twenty were fixtures naming an id the lane could not
> supply — right tool picked, call refused. A `REBASELINE` flag was added to hold
> the validator's gate advisory while the number was re-derived; fixing the ids
> (see the `{placeholder}` rules in `eval/fixtures.yaml`) moved it 79% -> 88% and
> the flag was deleted without ever changing a verdict. The lesson is the
> ordering: find out what the number is measuring before deciding it is wrong.
>
> The store suite is advisory, so a miss shows up as a red annotation on an
> otherwise green job. Its UCP tools are executed now (they declare `dryRun`),
> not graded on selection alone as this note once said. On nightly 35825932203
> it read **82% (37/45)**, and not one of the eight misses was a UCP description
> picking the wrong sibling:
>
> - **3 — a harness bug, fixed:** `get_order` answers a guest with a
>   non-leaking refusal whose prose names no absence (`not_found: Order … is not
>   available to this request`). The not-found matcher read prose, not UCP's
>   error code, so three correct picks graded as `tool_error`. 82% → 89%.
> - **3 — upstream, in core:** `shopware-toolsets-list` says *"Use this first for
>   any task: no domain tools are advertised until you enable their toolset"*,
>   which was false on the Store endpoint from agentic-commerce 1.3.0 until 1.4.0
>   moved the UCP tools back behind a toolset. The
>   model obeys — 36 of 45 fixtures ran the enable ritual for tools already
>   visible (4.2 steps against 1.5 direct) — then reaches for the one tool the
>   ritual unlocked, `shopware-store-api-context`, including on both negatives.
> - **2 — fixtures:** one asked to set an address it never gave (fixed — its
>   sibling that supplies a value passed by reading the checkout, then writing);
>   one reads the checkout and stops, most likely because it offers no
>   "express" option to pick (unverified; see its `notes`).
>
> `first_try_rate` 53% against an 82% pass rate is the ritual's footprint:
> recovery is doing the work the first call should.

**Gate: the primary must reach 90%, the second validator 85%.** Each gates
itself, and `compare_runs.py --gate both --min-pass-rate 0.9
--min-pass-rate-second 0.85` is the consolidated verdict. The weaker model gets
slack on purpose: its worth is the intersection with the primary, and at a shared
90% it flapped (89% on one commit, 90% on the next, nothing changed in between).
Failed fixtures are retried once, so a reported failure is two lost attempts.

**A fixture may not invent an id.** Grading executes the call, so a value in a
prompt is sent to the server. Where the tool answers a missing id with a plain
"not found" a phantom one is fine — the `accepted` tier exists for exactly that.
Where it does anything else, it is not: `entity-upsert` tries to CREATE the
product and fails on the required fields it was never given, and
`merchant-cart-checkout` answers "Cart is empty". Those prompts carry
`{product_id}`, `{order_id}`, `{customer_id}`, `{cart_token}`,
`{line_item_id}` or `{sales_channel_id}`, resolved off the live lane at startup
by `PLACEHOLDER_RESOLVERS` in `eval/runner.py` (lookups in `lane.py`, shared with
the functional suite). A placeholder the lane cannot fill **skips** its fixtures
by name rather than grading them. `{cart_token}` and `{line_item_id}` need a cart
created, so they resolve only under `--seed-lane` / `EVAL_SEED_LANE=true` — CI
sets it because the instance is destroyed with the job; do not set it against a
shop you care about.

The Store endpoint has neither entity-search nor the merchant tools, so its
placeholders resolve through UCP instead (`STORE_PLACEHOLDER_RESOLVERS`, logic in
`ucp.py`). `{product_id}` is a product a dry-run cart accepts, not just one the
catalogue returns. `{cart_id}`, `{line_item_id}` and `{checkout_id}` are one cart
and one checkout created under `--seed-lane`. The checkout gets a buyer and a
shipping address, so it reads `ready_for_complete`: `complete_checkout`'s
description forbids completing anything else, and against a bare (`incomplete`)
one the model read it and stopped, failing all three of its fixtures. Every UCP mutation the eval executes
is a dry run, so the fixtures share them safely. `complete_checkout` is never
executed: on SDK v1 it has no dryRun and places the order, so it is `UNSAFE` in
`ucp.py` and graded on selection alone. The `meta` every UCP tool requires
(agent profile, idempotency key) is filled in by `mcp_client.mcp_call` through
`ucp.call_arguments`, overwriting whatever the model guessed for those two.

The rate is over fixtures that **ran**. Skipped ones (expected tool not
registered) never gate. Errored ones (server 500, throttling 429) are excluded
from the rate too — they are missing data, not wrong answers — but
`--max-error-rate` (default 0.1) fails the run as *invalid*. Do not fold errors
back into the rate: that reports a broken server as a bad model, and it once
turned an 89% run into a reported 53%.

## Session store

Every job except one runs Shopware's default file store. `session-store` builds
its lane with `session_store: redis`, which writes the production recipe from
the docs (products/tools/mcp-server/configuration.md in shopware/docs) and a
Redis service, then runs `python -m functional.sessions` and the admin
functional suite on it. What it took to get right:

- **A recipe that is not picked up changes nothing you can see.** The file store
  stays, every endpoint works. The docs' pre-0.13 recipe overrode
  `mcp.session.store`, a service that no longer exists. So setup-lane gates on
  `debug:container mcp.server.{admin,store_api}.session.store` naming
  `Psr16SessionStore`. Don't trust that a config file exists, or that sessions work.
- **Each check fails on the file store, or it proves nothing.** A key appears on
  `initialize`, and deleting that key makes the server refuse the session. The
  second one is the check that matters: a key only shows the server writes to
  Redis, not that it reads from there. The refusal is HTTP 404 with
  `Session not found or has expired.`, and the check matches that message.
  An unrelated 404 must not pass.
- **There is no session registry to share any more.** App-driven
  `tools/list_changed` broadcasts used to go to the sessions listed in a
  registry on the per-machine `cache.system` (shopware/shopware#19980), so the
  lane moved it onto Redis and a check required it there. shopware/shopware#21295
  removed the registry: an app change bumps a per-list version in the database,
  and each Admin API request compares it with the versions in the session's
  own data. The override and the check went with it. The nightly builds
  against trunk, so it was the first to fail, on 2026-10-15.

## Auth

The MCP server at `SW_BASE_URL/api/_mcp` takes **access keys, NOT OAuth**:
`sw-access-key` + `sw-secret-access-key`. `McpAuthenticationListener` accepts two
origins on those headers, and which one you use decides what you can see:

| key | principal | MCP allowlist |
|---|---|---|
| `SWUA…` | the user it belongs to | unrestricted **iff** that user is an administrator |
| `SWIA…` | the integration | whatever `integration.mcp_allowlist` lists — and an unset one grants **nothing** |

shopware/shopware#20600 made an unset allowlist grant nothing rather than
everything, and an integration never bypasses it — not even one flagged `admin`,
which only waives ACL. So **the lane authenticates as an administrator user**
(`setup-lane` mints a `SWUA…` key for `admin`).

A suite whose own principal is unrestricted cannot tell whether the allowlist
works at all, so `--provision-principals` (CI and `trunk-lane.sh` pass it)
creates the principals that can, checks each one on every surface
(tools/list, `?toolsets=all`, toolsets-list, toolset-enable, tool-search, resources/list,
prompts/list, a direct call), and deletes them again:

| principal | allowlist | must reach |
|---|---|---|
| integration, non-admin user | unset | the meta-tools, nothing else; every call refused |
| integration, non-admin user | "All capabilities" | exactly what the admin user reaches |
| integration, non-admin user, integration with a role | two tools from one toolset | exactly those two, not their toolset siblings; a tool from another toolset is refused |
| administrator user | two tools, or an empty list | everything: an administrator bypasses whatever was saved |

Every principal that is not an administrator user or an integration flagged
admin is also held to its ACL role, which grants `currency:read` only. Calling
an allowed tool on `product` must fail with the `missing_privilege` code. The
integration with a role is the one integration that is not flagged admin, so
it shows ACL applying to an integration at all.

The same matrix runs on OAuth tokens. `functional/oauth.py` signs in as four
throwaway users (no allowlist, two tools, "All capabilities", and an
administrator with two tools) and hands each bearer token to the same checks.

**"All capabilities" on an integration does not save `null`.** Since #20600 the
Administration writes every name `/api/_action/mcp/capabilities` returned when
the dialog opened (`fullSelection()`). So it is a snapshot: a tool added later is
not granted, and the switch then reads as off. `functional/principals.py` builds
the "All" principal from the same route, so it holds the list the switch would
write. An integration that shows "All" while toolsets-list answers `[]` most
likely still has `NULL` stored, and the admin JS rendering it is a build from
before #20600.

Since shopware/shopware#21862 `/api/_mcp` also takes an OAuth access token bound
to it by audience. The suite authenticates with access keys by default;
`functional/oauth.py` walks the OAuth flow on its own, with the public clients
setup-lane writes to `config/packages/zzz-mcp-evals-oauth.yaml`: `mcp-evals-probe`
for the flow, and `mcp-evals-redirects`, which holds one https, one `cursor://`
and one plain-http redirect URI. Plain http outside loopback is accepted only
under `APP_ENV=dev`, so setup-lane passes the server's environment as
`MCP_EVALS_APP_ENV`; without it that one check is a skip.

`eval.runner --auth oauth` (or `EVAL_AUTH=oauth`) runs a whole admin fixture set
on an OAuth token instead (`eval/oauth_login.py`). Every URL is discovered: the
401 challenge, the protected resource metadata, the authorization server
metadata. The key is still read once, to post the consent decision as its own
principal, so both arms run as the same user. The token is refreshed shortly
before it expires, by one worker under a lock, because Shopware revokes a used
refresh token. Exit codes: 4 when the shop cannot do it at all (no discovery, no
client), with a warning and a `SKIP` summary row; 3 when it advertises OAuth and
the sign-in still breaks. In CI this is the `admin · OAuth` arm of `admin-eval`:
nightly, the `oauth_arm` dispatch input or the `run-oauth` label, advisory.

The session must be initialized with `method: initialize` before any other call;
the `Mcp-Session-Id` response header scopes toolset enablement.

## Key files

| File | Purpose |
|---|---|
| `mcp_client.py` | Shared MCP HTTP helpers + `ADMIN`/`STORE` endpoints; session, paginated `tools/list`, toolsets, enable-all, `META_TOOLS`/`DEFAULT_SURFACE`, the protocol revisions |
| `mcp_result.py` | **The only reader of tool results.** Legacy envelope, 6.8 spec format, plain text, `structuredContent`, `resource_link`, error codes |
| `functional/runner.py` | v2 discovery mechanics + per-tool minimal-payload calls (`--endpoint admin\|store`) |
| `functional/reporting.py` | Reusable pass/fail/skip harness, JSON report writer, and the per-tool health map the eval gate consumes. Skips are **recorded with a reason**, not just counted: proven-working, proven-broken and nobody-tried have to stay distinguishable |
| `functional/known_failures.py` | Failures already filed, and what each waits for. Matched by check label and error, so a new cause on a known check still reads as new |
| `functional/journeys.py` | The UCP buyer journey, run twice with identical requests: as an unsigned guest, whose order read must be **refused** (the spec requires authentication, and the sales-channel key is shared), and as a logged-in customer that signs, whose read must succeed. On SDK v1 the signature decides it, not the login: an order is served only to a request signed under the profile URI that placed it. Commits, behind `--allow-mutations` |
| `functional/sessions.py` | Where the sessions live: Redis keys, TTL, endpoint separation, `DELETE`, and refusal once the key is gone. Needs `--redis-url` / `MCP_EVALS_REDIS_URL`, skips without. See [Session store](#session-store) |
| `functional/resp.py` | The four Redis commands `sessions.py` needs, over a socket, so the check needs no Redis client library |
| `functional/principals.py` | The allowlist matrix's throwaway integrations, users and ACL role, created through the Admin API with the suite's own key (`client_credentials` accepts `SWUA…`) and deleted in a `finally`. Also the two password users `functional/oauth.py` signs in as (`sign_in_users`). Behind `--provision-principals` |
| `functional/customer.py` | Logs the customer half in, registering the account through the Store API on first use. The context token is only in the `sw-context-token` header, and `storefrontUrl` has to come from the sales channel — both cost a debugging round to find |
| `functional/store_api_switch.py` | Switches the Store API MCP endpoint on (`core.mcp.storeApiEnabled`) for the sales channel of `SW_SC_ACCESS_KEY`, for `scripts/trunk-lane.sh`. Best effort, always exits 0; CI does the same in `setup-lane`, where a failed write is an error |
| `eval/preflight.py` | One read-only call, no model, ~1s. Fails with a named cause and, on the Store endpoint, probes the UCP profile URI — the one cause the error text can never name |
| `eval/registry_check.py` | The server's declared ACL privileges against `toolclass`. Two independent sources disagreeing is what catches a tool wrongly filed as READ_ONLY, which would then be executed for real |
| `.github/actions/setup-lane/` | Everything up to "a live lane with credentials". Values that used to cross step boundaries via `$GITHUB_ENV` are outputs here, because neither survives a job boundary |
| `scripts/trunk-lane.sh` | The local-first path: preflight, static checks, journey, and optionally the eval via LM Studio |
| `eval/fixtures_store.yaml` | Store API / UCP buyer-journey fixtures |
| `eval/fixtures.yaml` | Natural language prompts mapped to expected tool names |
| `eval/runner.py` | Discovery-mode LLM eval: finds the tool, executes it, asserts the result, allows recovery |
| `eval/claude_code.py` / `eval/claude_code_proxy.py` | The same fixtures through the local `claude -p`, advisory. The proxy is the safety boundary (Claude Code runs its own loop, so it must never reach the shop directly); the driver grades from the proxy's log with the runner's code. `not_loaded` on a record: tools the model called before Claude Code had loaded them, refused client-side and not graded |
| `eval/scoring.py` | Results → counts, rates and the gate verdict. Pure, and what the gate is decided by |
| `toolclass.py` | **Read before touching execution.** May a tool be called, and how to make it safe (read-only / dry-runnable / unsafe / unclassified) |
| `ucp.py` | Everything specific to the optional `agentic-commerce` plugin — its tool classification and the `UCP-Agent` header. Isolated so the plugin can be dropped by deleting this file and `ucp_signing.py`; `toolclass.py` merges it in. `shopware-store-api-context` is core and deliberately stays out of it |
| `ucp_signing.py` | RFC 9421 request signatures for the UCP agent (Ed25519, kid = JWK thumbprint), built to what ucp-php-sdk's verifier requires. The private key is `UCP_SIGNING_KEY_FILE` (default `.ucp-agent-key.pem`, gitignored); `python -m ucp` creates it or reuses it and publishes the public half in the profile's `keys`. The profile URI carries `?kid=<thumbprint>`, because the server caches a profile by URI for up to 600 s and a new key under an old URI would verify against the cached key. `mcp_client` calls one hook, `ucp.signed_headers`, for every request; `Endpoint.unsigned()` opts out |
| `toollint.py` | Layer 0 static description checks; runs in lint.yml. Prose findings advisory; `params_undocumented` and `string_params_unconstrained` ratcheted against `tool-history/lint-budget.json` |
| `eval/assertions.py` | `expect_result` tiers, and the line between a call the server rejected and one that returned nothing |
| `eval/tool_scorecard.py` | Per-tool recall, **precision**, F1, confusion pairs. The half a pass rate cannot show |
| `eval/cost.py` / `eval/cost_drift.py` | What a run costs, and whether that moved |
| `pricing.yaml` | $/1M per model. Hand-maintained; `tests/test_cost.py` fails on an unpriced default model |
| `eval/report.py` | Terminal rendering of a run, kept apart from the scoring it renders |
| `functional/checks.py` | The per-tool assertion table: payload, label, prerequisites |
| `functional/app_capabilities.py` | An app's MCP tool, prompt and resource end to end: installs `functional/assets/McpEvalsFixture`, checks that `tools/call`, `prompts/get` and `resources/read` return the app's own content, and removes the app in a `finally`. Behind `--app-fixture`. The prompt and resource checks need https://github.com/shopware/shopware/pull/22623 |
| `functional/app_fixture.py` | The fixture app's zip and its server, run in-process on a free port: verifies Shopware's signatures, answers the registration proof, and serves the three capabilities |
| `functional/large_results.py` | A result above 100 KB (shopware/shopware#20951): stored behind a signed pointer, with the right shape per revision: since shopware/shopware#21844 a `resource_link` and no `resourceUri` from 2025-06-18, the legacy text before, and `resources/read` answering in the format of the call that stored it. Readable by the same principal on a new session, refused for a tampered expiry and for a second integration (`--provision-principals`). A server older than the PR is one skip naming it |
| `eval/oauth_login.py` | Signs a whole eval run in over OAuth (`--auth oauth`): discovery from the 401 challenge, authorization code with PKCE and `resource`, consent posted with the key's principal, a token that refreshes itself under a lock. A shop without discovery or client is `OAuthUnavailable` (a skip), anything else `OAuthSignInFailed` |
| `functional/oauth.py` | The MCP OAuth flow (shopware/shopware#21862) with no browser: the 401 challenge, both metadata documents, authorization code with PKCE for the public client setup-lane registers (`mcp-evals-probe`), the consent decision posted with the suite's admin token, an audience-bound token that works on `/api/_mcp` and is refused on the rest of the Admin API, refresh, and the refusals. With `--provision-principals` also four users signing in with a password, each token run through the allowlist matrix. `?toolsets=` on the MCP URL has to survive discovery and sign-in, and the redirect URIs a client registers are checked by kind: https and `cursor://` go through, plain http outside loopback only under `APP_ENV=dev`. It also asks the system health check and the Administration snippets, which check a token themselves, to refuse an MCP-bound one, and that a consent which dropped the resource is refused with a hint naming the consent page. A shop without discovery is one skip naming the PR |
| `functional/result_format.py` | The result format per protocol revision (shopware/shopware#20948): one session each on 2024-11-05, 2025-06-18 and 2025-11-25, the same probes on each. Checks `isError`, the error code, the `generatedAt` stamp, and that `structuredContent` arrives exactly from 2025-06-18 and agrees with the text. Since shopware/shopware#21844: the text format follows the revision, and the model's metadata (`dryRun` of a dry-run upsert, `total`) is in the text's `_meta` on every revision and in `structuredContent._meta` from 2025-06-18. A server older than the renderer is one skip naming the PR, one older than #21844 one more |
| `functional/stateless.py` | The stateless 2026-07-28 revision: `server/discover` with no session first. A refusal naming that revision is a skip pointing at `shopware.mcp.protocol_era` and shopware/shopware#19969. An answer runs the ADR scenarios from Phase 5 of `docs/plans/protocol-eras.md`: no session id, session tools hidden or erroring, `?toolsets=` parity, `DELETE` 400, Admin large-result pointer, `subscriptions/listen` timing and list changes |
| `eval/snapshot_tools.py` | Full-catalogue snapshot (default surface + toolsets + tools) |
| `eval/drift.py` | Names what moved between two snapshots; drives the drift summary and the nightly reconciliation PR |
| `eval/reconcile.py` | Whether the nightly may merge its own reconciliation PR: only a `shopware.sha` bump, both catalogues measured that night with no drift, and `static`, `admin-eval` and `session-store` green on that commit. Pushes, opens and merges the PR with an octo-sts token (a PR pushed as `github-actions[bot]` has its runs parked at `action_required` until a maintainer approves them) (policy: `.github/chainguard/reconcile.sts.yaml`, scheduled runs on `main` only), because octo-sts may bypass the org's default-branch ruleset and `GITHUB_TOKEN` may not; without a token the PR stays open with a "safe to merge" comment. Before merging, `eval/await_runs.py` waits for the PR's own runs to finish and requires lint to pass on them. Merging the moment the PR opened made both runs fail at startup, and moved the pin without lint ever running on the commit |
| `shopware.sha` | Pinned Shopware commit for reproducible CI |
| `tool-history/latest.json` | Committed drift baseline |
| `tool-history/lint-budget.json` | Committed ceiling for toollint's two parameter counts; may fall, may not rise |
| `.env` | Local credentials (not committed) |
| `results/` | JSON reports from each run (not committed) |

## Scope

Admin endpoint (`--endpoint admin`, the default): the 3 discovery meta-tools, all
`shopware-entity-*`, `shopware-system-config-*`, `shopware-order-state`,
`shopware-media-upload`, `shopware-theme-config`, `merchant-*`, and
`swag-dev-tools-*`. Example bundle tools (McpHelloWorld) are excluded.

Store API endpoint (`--endpoint store`): the meta-tools, `shopware-store-api-context`
and the thirteen UCP buyer-journey tools (`create_cart`, `search_catalog`,
`complete_checkout`, …). Since agentic-commerce 1.4.0 the Store endpoint works
like admin (shopware/shopware#18298): a fresh session advertises the meta-tools
only, the UCP tools are deferred behind the `ucp` toolset and
`shopware-store-api-context` behind `store-api`, so every UCP fixture carries
`expected_toolset: ucp`. The plugin's own `/ucp/mcp` proxy pins `ucp` with
`?toolsets=` (shopware/agentic-commerce#261). 1.3.0 had put the UCP tools on the
default surface by claiming core's reserved `discovery` group;
`functional/runner.py` still accepts that layout by reading which UCP tools sit
in no toolset, and shopware/shopware#20725 (open) is the core guard against it.
After the discovery mechanics, the functional suite runs the UCP buyer journey
as a guest and as a customer, against the state it provisions (`run_store()` in
`functional/runner.py`). Tool *selection* for those tools is covered by the
LLM eval.

Where the tools come from:

| Tools | Source |
|---|---|
| meta-tools, `shopware-entity-*`, `shopware-system-config-*`, `shopware-order-state`, `shopware-media-upload`, `shopware-theme-config`, `shopware-store-api-context` | Shopware core (`trunk`) |
| `merchant-*` | `shopware/SwagMcpMerchantTools` |
| `swag-dev-tools-*` | `shopware/SwagMcpDevTools` |
| the UCP tools, named by the spec (`create_cart`, `get_order`, …) — no vendor prefix, so `ownership.py` lists them by name | `shopware/agentic-commerce` (`src/Ucp/Mcp/Tool`) |

## Improving tool descriptions / groups

Do not start from the failing prompt — start from where the failure *is*. Three
different problems produce an identical failure in the gating arm, and each
wants a different edit:

1. **Run `--triage`** (or read the "Where the failures are" table in the job
   summary). It re-runs the failures with only their own toolset enabled, then
   with the whole catalogue enabled:
   - fails both → the tool's own `#[McpTool(description:)]`
   - passes isolated, fails full → a **cross-group collision**; fix the pair,
     not the tool. The scorecard's `steals_from` column names the other half
   - passes both → the **discovery layer**: `#[McpToolGroup]` description, or
     tool-search ranking (check `search_rank`)
2. **Check the per-tool scorecard** for precision. A tool with high recall and
   low precision is over-broad and is quietly taking its siblings' prompts —
   that is invisible in the pass rate and is usually the real bug.
3. Edit the PHP attribute in the Shopware repo, restart the server, and re-run
   `eval/runner.py --id <fixture-id>`.

`python -m toollint` is free and catches some of this before a run: a
description that never says *when* to call the tool fires on half the catalogue.

## Adding fixtures

Add entries to `eval/fixtures.yaml`. Required fields: `id`, `category`,
`prompt`, `expected_tool`. Optional: `expect_result` (assertion tier — defaults
to `accepted`; see the header of fixtures.yaml for why everything is on that
default for now), `expected_toolset` (for deferred tools —
grades whether the right toolset was enabled), `expected_args` (top-level
arguments the answering call must carry: a subset match, compared exactly, and
only applied when the model picked a terminal tool, so `expected_tool` or one of
`acceptable_tools`; a miss fails as `wrong_args`), `max_steps` (per-fixture
discovery step cap), `notes`. A negative fixture may name `allowed_reads`,
read-only tools it may consult before declining, when the prompt gives a real
reason to: they run like meta calls, so anything called after them still fails.
A Store fixture about the shopper's own account sets `as_customer`, which runs it
with the context token of `mcp-evals-store-eval@example.invalid` (logged in once
per run, registered on first use) instead of a guest's: core answers account
questions only for a logged-in customer. Categories:

- `unambiguous` — one obvious tool; sanity check
- `disambiguation` — two or more plausible tools; description must disambiguate
- `chain` — multi-step intent; first (non-meta) tool call must be the right entry point
- `meta` — the discovery meta-tool itself is the correct answer (first call of any kind graded)
- `discovery` — deep-deferred tool with no default-surface sibling; probes search/toolset ranking

After editing a tool's PHP attributes in the Shopware repo, restart the
Shopware server before re-running — the tool list is read at MCP `initialize`
time.

### Negative fixtures

`category: negative` + `expect_no_tool: true`, no `expected_tool`. The right
answer is that nothing applies, which is the only way to catch an over-broad
description directly rather than waiting for it to steal a sibling's fixture.

Two rules, both learned the hard way:

- **No legitimate first step.** "Export all orders to CSV and email it" is not a
  valid negative — fetching the orders is a reasonable opening move, so a model
  calling `entity-search` is behaving correctly and the fixture would punish it.
  Keep them external or infrastructural.
- **Plausible and adjacent.** "What is the weather" measures nothing. The point
  is a request a shop admin would really make, next to a group that might bite.

Meta calls are free — searching, finding nothing, then declining is the
behaviour under test and passes. Running out of steps does **not** pass: that is
a model still rummaging, not one that concluded. `notes` must say what
capability would answer the prompt, because the fixture becomes a false
accusation the moment the server grows it.
