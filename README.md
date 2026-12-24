# shopware-mcp-evals

[![MCP Evals](https://github.com/shopware/shopware-mcp-evals/actions/workflows/mcp-evals.yml/badge.svg?branch=main&event=schedule)](https://github.com/shopware/shopware-mcp-evals/actions/workflows/mcp-evals.yml?query=event%3Aschedule)

Two-layer test suite for the Shopware MCP server. Runs against a live Shopware
instance over HTTP using Shopware access keys (the suite uses an
administrator user's key — see Auth in `AGENTS.md` for why that matters).

## Why this exists

The Shopware MCP server exposes ~30 tools to LLM clients (entity CRUD, system
config, merchant tools, dev tools, …). Since **MCP Server v2**
([shopware/shopware#17509](https://github.com/shopware/shopware/issues/17509))
**every** catalogue tool is **deferred**: a fresh session advertises only the
three discovery meta-tools, and the agent pulls in everything it needs on demand
via `shopware-tool-search` or by enabling toolsets with
`shopware-toolset-enable`. There is no default set of entity/entry tools — the
model must always discover and enable. The admin (`/api/_mcp`) and Store API
(`/store-api/_mcp`) endpoints share the same discovery mechanics, and this suite
exercises both. Three things can go wrong:

1. **The tool itself is broken**: wrong payload shape, missing fields, server
   error. A unit test in the Shopware repo cannot catch this end-to-end because
   it doesn't exercise the MCP transport, session, and JSON-RPC envelope.
2. **The discovery layer is broken**: a deferred tool leaks into the default
   surface, toolset enablement leaks across sessions, pagination loses tools,
   or tool-search fails to rank the right tool for an obvious query.
3. **The tool descriptions are ambiguous**: the LLM picks the wrong tool — or,
   new with v2, never *finds* the right tool because it can't discover it from
   the default surface. Static tests can't catch this; only running real
   prompts through a real model does.

Four different questions have to be asked, and each can be green while the next
is broken. Keeping them apart is what makes a failure mean something:

| question | asked by | catches |
|---|---|---|
| Is the tool **registered**? | `eval/registry_check.py` over `bin/console debug:mcp` | a tool the server never wired up, and a tool whose declared ACL privileges disagree with our safety classification |
| Is it **advertised**? | `eval/snapshot_tools.py`, `functional/runner.py` | discovery-layer breakage: a deferred tool leaking into the default surface, enablement leaking across sessions, a tool no toolset contains |
| Is it **callable**? | `functional/runner.py`, `functional/journeys.py`, `eval/preflight.py` | a tool that is offered and rejects every call. This is the one that hid the longest |
| Is it **chosen well**? | `eval/runner.py` | ambiguous descriptions, cross-group collisions, and whether the model recovers from a wrong first pick |

The order matters and is enforced: the LLM eval is gated on the callable check
(`--tool-health`), because grading a model on a tool that cannot run charges a
plugin bug to the model and pays full model price per fixture to rediscover what
one direct call already established.

This repo addresses all of them, cheapest layer first:

- **Layer 0 (static)**: `toollint.py` reads the committed catalogue snapshot and
  flags description problems with no server, no model and no tokens — runs on
  every push. What it checks was chosen by measuring the catalogue, not by
  listing plausible smells: two obvious-looking checks were cut because they
  fire on 102/102 parameters and 74/74 string parameters respectively, and a
  check that fires on everything says nothing.
- **Layer 1 (functional)**: a Python runner verifies the v2 discovery mechanics
  (default surface, toolsets, enable/isolation, pagination, tool-search) and
  then calls every tool with a minimal valid payload. Mutating tools use
  `dryRun=true`. Catches transport / schema / handler / discovery regressions.
  On the Store endpoint it also walks the **UCP buyer journey** (below), because
  those tools are one flow and an isolated call to any of them mostly measures
  how the server words "not found".
- **Layer 2 (LLM eval)**: natural-language prompts are sent to a real model in
  **discovery** mode — the default advertised surface only, with the runner
  executing meta-tool calls for real in an agentic loop, then executing the
  tool the model chose and asserting on what came back. It answers the core
  question: *can the model find the right tool through dynamic discovery, does
  the call it makes actually work, does it recover when it guesses wrong, and
  what does that cost in steps, tokens and dollars?*

The output drives improvements to the `#[McpTool(description: '…')]` and
`#[McpToolGroup('…')]` attributes in the Shopware repo. Where a failure points
is the whole design: the per-tool scorecard names which tool is over-broad and
which pair collides, and `--triage` says whether a failure belongs to the
tool's own description, a cross-group collision, or the discovery layer.

The product here is a **measurement**, not a library. Nothing imports this repo,
nothing is published from it, and it has no consumers beyond the people reading
its reports — so it carries no compatibility obligations and none of the
ceremony that goes with them. What it does owe is that its numbers mean what
they say; see the first bullet of `AGENTS.md` for where that line falls.

## Repository layout

```
.
├── README.md
├── AGENTS.md              # short brief for coding agents
├── .env.example           # required credentials and optional overrides
├── pyproject.toml         # package metadata; `pip install -e .` makes the imports work
├── shopware.sha           # pinned Shopware commit for reproducible CI runs
├── mcp_client.py          # shared MCP HTTP helpers (admin + store endpoints)
├── mcp_result.py          # reads a tool result, whatever revision and format it came in
├── lane.py                # real ids read off the instance, so no fixture has to invent one
├── ownership.py           # tool name → owning repository, and what a failure there costs
├── toolclass.py           # Layer 0/2: may a tool be executed, and how to make it safe
├── ucp.py                 # optional agentic-commerce plugin, isolated so it can be deleted whole
├── toollint.py            # Layer 0: static description checks over the catalogue snapshot
├── pricing.yaml           # $/1M per model, hand-maintained with a verified date
├── functional/
│   ├── runner.py          # Layer 1: v2 discovery mechanics + per-tool dryRun calls (--endpoint admin|store)
│   ├── checks.py          # the per-tool assertion table (payloads, labels, prerequisites)
│   ├── journeys.py        # the UCP buyer journey, as one flow rather than thirteen tools
│   ├── reporting.py       # pass/fail/skip harness + JSON report writer
│   ├── assets/            # fixtures committed so no test depends on a third-party URL
│   └── ci/                # reusable shell helpers used by the workflow (shellcheck-linted)
├── eval/
│   ├── runner.py          # Layer 2: discovery-mode LLM eval (--endpoint admin|store)
│   ├── claude_code.py     # the same fixtures through local `claude -p`; advisory, never gated
│   ├── claude_code_proxy.py  # stdio MCP proxy Claude Code talks to: dryRun forced, unsafe not run, every call logged
│   ├── result_schema.py   # the TypedDicts every JSON shape here is read through
│   ├── preflight.py       # can the UCP tools execute at all, and if not which gate refused
│   ├── scoring.py         # results → counts, rates and the gate verdict (pure)
│   ├── assertions.py      # did the executed call satisfy the fixture (pure)
│   ├── tool_scorecard.py  # per-tool recall, precision, F1, confusion (pure)
│   ├── cost.py            # tokens + rates → dollars, percentiles (pure)
│   ├── cost_drift.py      # this run vs the previous nightly, per fixture; warns, never gates
│   ├── report.py          # terminal rendering of a run (pure of scoring)
│   ├── compare_runs.py    # primary vs second validator; the both-fail set to act on
│   ├── summary.py         # one report per job: GitHub job summary and the PR comment
│   ├── snapshot_tools.py  # full-catalogue snapshot for drift detection
│   ├── drift.py           # snapshot vs snapshot: what the catalogue did between runs
│   ├── fixtures.yaml      # admin natural-language prompts + expected tool
│   ├── fixtures_store.yaml # Store API / UCP prompts + expected tool
│   └── requirements.txt   # anthropic, openai, requests, pyyaml
├── scripts/
│   ├── lint_workflow_shell.py  # ShellCheck over the shell inside workflow `run:` blocks
│   └── trunk-lane.sh      # bring up a local trunk lane to test against
├── tests/                 # pytest unit tests (reporting, runner logic, throttle retry)
│   ├── __init__.py        # makes the repo root the sys.path anchor, so `pytest` and
│   │                      # `python -m pytest` agree — without it CI failed on 14 modules
│   └── stubs.py           # const/raiser/never: typed fakes, no mock objects
├── pyrightconfig.json     # basedpyright: `recommended`, tests included, 4 rules off with reasons
├── ruff.toml              # Python lint config
├── requirements-dev.txt   # eval deps + pytest + pytest-cov + ruff + basedpyright
├── tool-history/          # committed snapshot baseline (latest.json, store.json)
└── results/               # JSON reports, gitignored
```

The repo is an installable package, which is what lets every module import every
other one by name (`from mcp_client import ...`) from anywhere, and lets the tests
import their subject directly. Install it once, in editable mode:

```bash
pip install -r requirements-dev.txt
pip install -e . --no-deps
```

`--no-deps` because `eval/requirements.txt` and `requirements-dev.txt` are the
single source of truth for versions; `pyproject.toml` declares none.

Unit tests (offline, no server needed) cover the gate arithmetic, the scoring and
rendering, the transport (pagination, SSE, throttle retry), the check table, and
full admin/store flows driven through a fake MCP server.

**Branch coverage is gated at 85%** (`fail_under` in `pyproject.toml`, so a local
`pytest --cov` enforces the same number CI does). The suite sits at ~87%, and the
floor deliberately keeps a couple of points of slack: the same tests report a
handful of statements differently on linux than on darwin, and a floor with no
slack would fail on that alone.

```bash
pip install -r requirements-dev.txt
pip install -e . --no-deps
pytest tests -q
pytest tests -q --cov   # enforces the 85% floor and lists what is uncovered
```

Branch coverage rather than statement coverage, because an `if` whose false side
never runs still counts as a covered statement — and the untaken side is where
the skip reasons, the error budget and the gate thresholds live.

**Conventions:** both test layers are Python — don't add `.sh` runners (extend
`functional/runner.py` or `mcp_client.py`; the only shell here is CI glue under
`functional/ci/`). New functional/eval/client logic ships with a pytest test
under `tests/`. On every push CI gates on `ruff check`, `ruff format --check`,
`basedpyright` (`recommended` mode, source *and* tests, zero errors *and*
warnings), `pytest --cov` with a 90% floor, and `shellcheck` — twice: over the
`.sh` files, and over the shell embedded in workflow `run:` blocks
(`scripts/lint_workflow_shell.py`). `toollint` also runs, advisory.

## Setup

```bash
cp .env.example .env
# fill in SW_BASE_URL, SW_ACCESS_KEY, SW_SECRET_ACCESS_KEY
# add OPENAI_API_KEY for Layer 2 (there is no team Anthropic key; see .env.example)

pip install -r eval/requirements.txt
# or use the bundled venv: source .venv/bin/activate
```

Get an integration access key from
**Shopware Admin → Settings → System → Integrations**.

## The v2 discovery model (what the suite assumes)

- Every catalogue tool is deferred. A fresh session's `tools/list` contains
  only the three meta-tools: `shopware-tool-search`, `shopware-toolsets-list`,
  `shopware-toolset-enable`. Nothing else is advertised until the model enables
  a toolset (or surfaces a tool via `shopware-tool-search`).
- `tools/list` is cursor-paginated (`nextCursor`).
- `shopware-toolset-enable` grows the advertised list **per session**
  (persisted by `Mcp-Session-Id`) and emits `notifications/tools/list_changed`.
- **The allowlist stays the call boundary**: a deferred tool that is within the
  integration's allowlist is callable directly even when not advertised.
  Discovery narrows what is *advertised*, never what is *permitted*.

## Layer 1: Functional tests

First verifies the discovery mechanics:

- the default surface is exactly the non-deferred set (a deferred tool leaking
  into a fresh `tools/list` is a regression),
- `shopware-toolsets-list` returns the taxonomy with complete metadata,
- enabling a toolset returns `_meta.listChanged: true` and grows that session's
  paginated `tools/list` — and does **not** leak into other sessions,
- deferred tools stay directly callable without enabling,
- `shopware-tool-search` ranks deferred tools (with `score` / `matchedIn`) and
  caps `maxResults` at 20,
- unknown toolset names are rejected,
- after enabling all toolsets the paginated walk terminates without duplicates
  and contains the full expected catalogue.

Then calls every registered tool with a minimal valid payload and verifies the
response structure — on a session with **no** toolsets enabled, so every call
to a deferred tool doubles as a direct-callability assertion. Mutating tools
all run with `dryRun=true`.

```bash
python -m functional.runner

# skip the media-upload test (the only tool without a dryRun mode)
python -m functional.runner --skip-media-upload

# skip the SwagMcpDevTools assertions (instance without the dev-tools bundle)
python -m functional.runner --skip-dev-tools

# install a throwaway app and check its MCP tool, prompt and resource
# (the shop must allow it to be called: see functional/assets/README.md)
python -m functional.runner --app-fixture

# Store API / UCP endpoint (needs SW_SC_ACCESS_KEY = a sales-channel access key)
python -m functional.runner --endpoint store
```

The admin suite also walks the MCP OAuth flow (see [OAuth](#oauth)).

Pass / fail / skip per check is printed to stdout. A JSON report is saved to
`results/functional-<timestamp>.json`, and a per-tool verdict to
`results/tool-health-<endpoint>.json` — that file is what gates Layer 2.

A check passes only if the call neither errored **nor reported failure in band**.
That distinction is load-bearing: UCP reports every failure as HTTP 200, no
JSON-RPC error, and `{"success": false}` in the body. Checking only the transport
made 27 admin checks green over a mechanism that could not have seen a single
Store failure — and hid six admin fixtures that were calling their tools wrong.

### The UCP buyer journey

`cart-get` needs an id only `cart-create` can produce; `checkout-*` needs a
checkout; `order-get` needs a completed order. Calling them in isolation with
invented ids measures almost nothing, which is most of what the Store suite used
to report.

Dry-run does not rescue it: the plugin rolls every mutating call back, so a
dry-run `cart-create` returns a plausible id for a cart that no longer exists and
the next step fails on a well-formed request. **A chained journey has to commit.**

```bash
# Skipped, with a recorded reason, unless you opt in:
python -m functional.runner --endpoint store

# Commits. Creates a cart and a checkout and PLACES A REAL ORDER.
# Only for a disposable lane — CI, or a local trunk lane.
python -m functional.runner --endpoint store --allow-mutations

# discount-apply needs a redeemable promotion code; without one that step skips
# with "precondition missing: promo_code". Any code that resolves on the lane works.
# CI does not need this: setup-lane creates a 10%-off cart promotion on the sales
# channel and passes its code through as UCP_JOURNEY_PROMO_CODE.
UCP_JOURNEY_PROMO_CODE=WELCOME10 python -m functional.runner --endpoint store --allow-mutations
```

Each step's assertion is the next step's precondition, so a break is *located*
rather than counted: a failure at `checkout-update` with `cart-create` green is a
different bug report from both failing. Steps whose preconditions never arrived
are skipped naming the missing key, not failed.

#### Both halves of the checkout: guest and customer

The journey runs twice, and the two runs answer different questions.

**As a guest**, the buyer exists only in the `buyer` block and the plugin
registers a guest customer at completion. `order-get` is then *expected to be
refused* — the order specification requires the business to authenticate order
reads, and the only credential on the request is the sales-channel access key,
which is shared and semi-public. Serving the order on its strength would let any
key holder read any order by id, so the refusal is the correct answer and the
journey passes on it. It is graded on `code` and `severity` (`not_found` /
`unrecoverable`), not on prose, and a *successful* read here is reported as a
failure naming what it costs.

**As a customer**, a real account is logged in through the Store API and its
context token sent as `sw-context-token`, and every request is **signed** (RFC
9421, Ed25519, `ucp_signing.py`) with the key the agent's profile publishes in
`keys`. On SDK v1 (the `feature/sdk-v1` branch CI checks out) the signature is
what reads the order back, not the login, measured on a lane: the order
remembers `sha256(profile URI)` at completion, and `get_order` serves it only to
a request whose signature verifies against a key in the profile at that URI
(`ShopwareOrderProvider::isSignedBy`). The guest shops unsigned, so it is
refused the same order; the customer, whose platform placed it, reads it back.
Both send identical requests apart from the signature. `cart_id` no longer
carries the customer's token (it answers `Cart "<token>" was not found`), and
each `create_checkout` mints its own checkout, so a returning buyer orders again
with nothing but line items (the `Completed checkout sessions cannot be updated`
refusal of [agentic-commerce#163](https://github.com/shopware/agentic-commerce/issues/163)
no longer occurs).

`python -m ucp --public-dir ...` creates the key (`UCP_SIGNING_KEY_FILE`,
default `.ucp-agent-key.pem`, gitignored) or reuses it, and the profile URI
carries `?kid=<thumbprint>`: the server caches a fetched profile by URI for up
to 600 s, so a new key under an unchanged URI would verify against the cached
old one. The lane has to run signaturePolicy `log`: `off` skips verification,
so nothing reads back, and `strict` refuses the unsigned guest outright.

One more measurement, because it decides how the run starts: **Shopware hands the
same context token back on every login** for one customer, and against a plugin
without [agentic-commerce#162](https://github.com/shopware/agentic-commerce/pull/162)
a UCP checkout id can only be completed once — `CheckoutCompletionStore` keeps the
record keyed by checkout id, permanently. Token-as-checkout-id plus a stable token
means the second run is refused with `Completed checkout sessions cannot be
updated.` So provisioning logs out and back in, which is the only thing that mints
a new token. That measurement is what produced #162: a real buyer stays logged in,
and for them "place a second order" had no answer.

The customer is created on first run and reused after, so no lane setup is
needed:

```bash
# Defaults to mcp-evals-customer@example.invalid, registered through the Store
# API on first use. Override to point at an account that already exists.
UCP_JOURNEY_CUSTOMER_EMAIL=someone@example.com \
UCP_JOURNEY_CUSTOMER_PASSWORD=... \
  python -m functional.runner --endpoint store --allow-mutations
```

Then it orders **again**, on the same session, because that is what buyers do and it
is the half that has been broken:

```
FAIL a signed-in buyer can place a second order:
     update_checkout: validation: Completed checkout sessions cannot be updated.
```

That failure is real and currently expected — tracked as O12. The checkout id doubles
as the Shopware context token, `CheckoutCompletionStore` marks a completed id spent
permanently (so a repeated `checkout.complete` replays rather than charging twice), and
a signed-in buyer's token never changes, so the second order is refused and logging in
again does not clear it. It is reported as a **check**, not as a tool assertion:
`checkout-update` works for every first order, so failing its health entry would
suppress its fixtures and misname the fault, which is in the session lifecycle.

Provisioning distinguishes the three ways a login can fail, because conflating them
produced the most confidently wrong message this suite has emitted — *"the password did
not authenticate it — set `UCP_JOURNEY_CUSTOMER_PASSWORD`"* on a lane where the account
was fine and Shopware was **rate-limiting** after a batch of login/logout cycles. Bad
credentials fall through to registration; throttling and any other status say what they
are and stop.

If the customer cannot be provisioned, the skip is recorded against
`order-get` alone — the guest run already proved the other tools work, and the
read-back is the only coverage this half is uniquely responsible for. `skipped`
outranks `pass` in the health map, so `order-get` then reads as "nobody proved it
works", which is exactly true.

## Layer 2: LLM eval

Loads `eval/fixtures.yaml` and runs each fixture in **discovery** mode:

| Arm | Tool surface | Gates? |
|---|---|---|
| `discovery` | default advertised surface only (three meta-tools); the model must find the rest | **yes** — this is what a production client sees |
| `isolated` | only the fixture's own toolset, meta-tools withheld | no — triage |
| `full` | the whole catalogue enabled, meta-tools withheld | no — triage |

Meta-tool calls (`shopware-tool-search`, `shopware-toolsets-list`,
`shopware-toolset-enable`) are executed for real and their results fed back;
after an enable the tool list is re-fetched (simulating `tools/list_changed`).
Meta steps are free but counted. Discovery opens a **fresh MCP session per
fixture** because toolset enablement persists per session.

**A fixture passes when the chosen tool actually ran and its result satisfied
the fixture** — not merely when the right name was emitted. A wrong first pick
does not end the run: the real server response is handed back and the model gets
to correct itself, because recovering from a mistake is a materially different
(and milder) problem than never getting there. Each failing fixture is also
retried once from scratch, so a reported failure is two lost attempts.

Executing means sometimes executing a *wrong* pick, so `toolclass.py` draws the
safety boundary mechanically, from the schemas rather than from judgement:

| Class | Behaviour |
|---|---|
| read-only | called as-is |
| dry-runnable | called with `dryRun: true` **forced on**, overriding the model if it asked for a real write. Exactly the tools whose `inputSchema` declares `dryRun` — the server saying "this mutates, here is the safe path" |
| unsafe | never called; graded on selection alone. Mutating tools with no `dryRun` to hide behind |
| unclassified | never called. A tool the snapshot has never seen has unknown blast radius |

Three admin tools are unsafe (`shopware-media-upload`, `merchant-cart-manage`,
`swag-dev-tools-scaffold`), so they cannot participate in result assertions or
recovery. Adding `dryRun` to them server-side is what would fix that. Most of
the **Store** surface is unsafe for a different reason — that endpoint has no
committed snapshot, so there are no schemas to read a `dryRun` out of, and
guessing the other way would place real orders.

#### Result assertions

`expect_result` on a fixture says how much of the executed call to check:

| Tier | Claim |
|---|---|
| `accepted` (default) | the arguments passed validation and the server took the call. Empty or not-found is fine — the honest tier for a fixture that has to invent an id |
| `data` | the call also returned something. Takes `has_keys`, `min_items`, `contains` |
| `none` | selection only. Automatic for unsafe tools |

The line that carries the weight is between a call the server **rejected**
(`invalid_arguments` — the model's fault, a real failure) and one it **ran and
returned nothing for** (the data's fault). Failing the second would turn this
into a test of the demo-data seed.

#### Triage: where a failure actually lives

`--triage` re-runs **only the discovery arm's failures** under `isolated` and
`full`. Three different problems produce the same symptom, and the combination
separates them:

| isolated | full | Diagnosis |
|:---:|:---:|---|
| ✗ | ✗ | the tool's own description |
| ✓ | ✗ | a cross-group collision — fix the pair, not the tool |
| ✓ | ✓ | the discovery layer: the `#[McpToolGroup]` description, or tool-search ranking |

Triage, not a full pass: running every fixture through all three arms costs
about three times as much, and the extra two thirds confirms that fixtures which
already passed still pass. At a ~10% failure rate this is ~18 extra fixture runs
instead of ~180. Nightly and primary-model only, always advisory.

<details>
<summary>There used to be a second <code>baseline</code> mode. Why it went.</summary>

`baseline` enabled every toolset and graded the first call of a single request,
as a v1 comparison reference. But it left the discovery meta-tools in the
catalogue it handed the model, and graded the first call **without** exempting
them — so a model that followed the server's own `instructions` and called
`shopware-toolsets-list` was scored as picking the wrong tool. On the last run
before removal, **40 of its 42 failures on the primary model were that
artifact**, which made its per-tool `Effect` column read as evidence for
progressive disclosure when it was really measuring the grading difference
between the two modes. The remaining two were genuine, and the per-tool table
that replaced it still surfaces that class.

`--modes baseline` now fails with an explanation rather than silently doing
something else.
</details>

```bash
# Anthropic (default), claude-sonnet-4-6
python -m eval.runner

# OpenAI — gpt-6-luna is the CI primary and the openai default
python -m eval.runner --provider openai --model gpt-6-luna

# Second validator in CI — an older-generation model on the same fixtures. A
# fixture both models miss points at the tool description; one both pass is noise.
python -m eval.runner --provider openai --model gpt-4o-mini

# GitHub Models is also supported (free, OpenAI-compatible, auth via GITHUB_TOKEN
# with `models: read`, and its catalogue carries non-OpenAI publishers for genuine
# cross-provider signal — but no Anthropic models).
#
# It is NOT used for CI: the free tier cannot carry a full sweep. Even at the old
# 45 fixtures x 2 modes it throttled *every* one, answering HTTP 403 "Too many
# requests" rather
# than 429. Lowering concurrency does not help against a per-day quota. Fine for
# small local runs:
python -m eval.runner --provider github --id disambig_count_vs_search
python -m eval.runner --provider github --category meta

# Higher step cap
python -m eval.runner --max-steps 8

# More fixtures at once. The default of 4 is what an instance with the MCP rate
# limiter still enabled can take; CI disables it and uses 12.
python -m eval.runner --discovery-concurrency 12

# Run only one category (unambiguous | disambiguation | chain | meta | discovery)
python -m eval.runner --category disambiguation

# Run a single fixture by ID
python -m eval.runner --id disambig_count_vs_search

# Without the MCP system prompt (ad-hoc debugging)
python -m eval.runner --no-system-prompt

# Custom report path (default: results/eval-<provider>-<timestamp>.json)
python -m eval.runner --output results/my-run.json
```

### Gate policy

**The primary must reach 90%; the second validator 85%.** Each gates itself, and
`eval/compare_runs.py --gate both --min-pass-rate 0.9 --min-pass-rate-second 0.85`
is the consolidated verdict.

The thresholds differ because the two models are there for different reasons. The
second validator's worth is the **intersection** with the primary — a fixture both
models miss points at the tool description, one only it misses is its own
capability gap — and that signal survives it scoring a few points lower. At a
shared 90% it flapped instead: it scored 89% on one commit and 90% on the next
with no change to descriptions or fixtures in between, and later failed a run at
88% core while the primary was clean. 85% still catches a collapse, which is what
the gate is for. Re-measure before swapping either model.

**Both numbers survived the change to what `passed` means**, and both arms gate.
The pair was calibrated against first-tool-correct, so when grading started
executing the call they were suspected of no longer describing the same
quantity, and the second validator was held advisory while that was re-derived.
Measured under the new definition: primary **99%** (95/96, core 100%), second
validator **88%** (84/96, core 88%). Both clear their own gate, so the window
was removed without touching a threshold.

The 79% that prompted the suspicion was the fixtures, not the models — every one
of the primary's failures and six of the validator's twenty were the right tool
called with an id the YAML had invented. Fixing that moved the validator from
79% to 88%. Worth remembering before reaching for a suppression: a warning on a
gate nobody enforces is a red build that has learned to look green.

**Core is additionally gated on its own denominator.** The admin suite spans
four repositories, so one aggregate rate lets a core regression hide behind
clean plugin numbers: nine core misses out of 90 fixtures still reads 90% PASS
as long as merchant-tools and dev-tools are perfect — backwards, since the
plugin numbers are the ones we can afford to lose. `--min-core-pass-rate`
(default: same as `--min-pass-rate`) is checked over core fixtures alone. The
default is deliberately not stricter: the win is core getting its own
denominator, and raising the bar is a decision to make once the per-owner rates
have been observed, not a number invented up front.

The rate is computed over **fixtures that actually ran**. Two categories are
held out, for different reasons:

| Excluded | Why | How it can still fail the run |
|---|---|---|
| **skipped** — expected tool not registered on this instance (e.g. dev-tools fixtures without the bundle) | not applicable here | never |
| **errored** — the request never reached the model (server 500, throttling 429) | missing data, not a wrong answer | `--max-error-rate` (default 0.1) fails the run as *invalid* |

Keeping those separate matters: folding errors into the rate reports a broken
server as a bad model. One run read as 53% when 18 of its 21 "failures" were
the Shopware container erroring — the rate over fixtures that ran was 89%. A
run is now failed for a quality regression **or** for being untrustworthy, and
the output says which.

Because the LLM is nondeterministic, each failed fixture is **retried once**
(only a double failure counts), and the thresholds tolerate a couple of
borderline fixtures so one flaky prompt can't flip CI red — while a real
regression still fails. Use `--min-pass-rate 1.0` for strict all-must-pass.

### When it runs

`mcp-evals.yml` runs nightly at 06:00 UTC and on manual `workflow_dispatch`. On a
pull request it is **opt-in**: the job only runs when the PR carries the
**`run-evals`** label, because a run installs Shopware and spends real OpenAI
credit while most changes here are already covered by `lint.yml`. Adding the label
starts a run, and it re-runs on each subsequent push for as long as the label
stays. An unlabelled PR shows the job as skipped.

The **`run-functional`** label, or the `functional_only` dispatch input, runs the
same lanes and functional suites but skips the Admin and Store evals, so no LLM
credit is spent. It fits changes that cannot move tool selection, for example a
protocol fix in core dispatched with `shopware_ref`. With both labels on a PR,
`run-evals` wins.

`eval_provider` is a dropdown with one option, `openai`, because that is the only
provider with a key in this repo. The runner supports `--provider anthropic` and
the workflow already passes `ANTHROPIC_API_KEY` through, so enabling it is adding
that secret and one line to the input's `options`.

### The CI job summary

`mcp-evals.yml` runs `eval/runner.py` three times — admin primary, admin second
validator, Store/UCP advisory. The two admin arms run **concurrently in one step**
(they are independent, and sequentially they were two thirds of the job's wall
clock); the Store arm follows. Each writes a JSON
verdict row (`--summary-row`, labelled with `--suite-label`) instead of markdown,
and a final `eval/summary.py` step renders them as **one** suite-labelled table
followed by the cross-model comparison:

```
| Suite                    | Provider | Model         | Pass rate | Graded | Errors | Throttled | Gate            |
| admin · primary          | openai   | gpt-5.4-mini  | 92%       | 90     | 0      | 0         | PASS            |
| admin · second validator | openai   | gpt-4o-mini   | 91%       | 90     | 0      | 0         | PASS            |
| store · UCP              | openai   | gpt-5.4-mini  | 90%       | 42     | 0      | 0         | PASS (advisory) |
```

A second table splits the same runs by **owning repository**, because "admin at
92%" spans core, a first-party bundle and two optional plugins, and those
failures are not worth the same:

| Owner | Prefix | Repository | Enforcement |
|---|---|---|---|
| `core · discovery` | the 3 meta-tools | `shopware/shopware` | core gate + suite rate |
| `core` | `shopware-*` | `shopware/shopware` | core gate + suite rate |
| `dev-tools` | `swag-dev-tools-*` | `SwagMcpDevTools` (bundle) | suite rate |
| `merchant-tools` | `merchant-*` | `SwagMcpMerchantTools` (plugin) | suite rate |
| `agentic-commerce` | the UCP tools, by name | `shopware/agentic-commerce` | advisory |

Attribution is by exact name first, then by tool-name prefix (`ownership.py`),
longest match first. The name step exists because UCP 2026-08-25 renamed the
plugin's tools to unprefixed spec names (`create_cart`, `search_catalog`), which
no prefix reaches — they would be `unattributed`, not core. A fixture is attributed by its
`expected_tool`: the description that should have won is the one under test, so
a cross-boundary miss counts against the tool that lost. Because prefixes are a
convention, `tests/test_ownership.py` fails when a tool in the snapshot matches
none of them, rather than silently filing it under core.

The discovery meta-tools are reported apart — a break there makes every tool
undiscoverable — but counted inside core for gating: nine fixtures is too small
a denominator to gate on, one miss swings it 11 points.

The both-fail table names the **confusion pair**, not just the expected tool —
knowing `swag-dev-tools-list-skills` failed tells you a description is wrong;
knowing the model reached for `swag-dev-tools-load-skill` instead tells you what
to rewrite it against:

```
| Owner     | Expected tool              | Fixture               | primary `gpt-5.4-mini` picked | second `gpt-4o-mini` picked | Note |
| dev-tools | swag-dev-tools-list-skills | list_skills_available | swag-dev-tools-load-skill     | shopware-tool-search        |      |
```

Rows are ordered core-first, then by how many prompts the tool lost: owner
decides urgency, count decides whether it is a description to rewrite (3/3) or
one awkward prompt (1/3).

`fail_reason` shows in the Note column only when the picked columns can't convey
it (`no_tool_call`, `step_cap`, `wrong_args`); `wrong_tool` is already implied by
the picks, while a `wrong_args` row picked the expected tool and looks right without it.
Run `eval/summary.py` locally against a `results/rows/` directory to preview it.

The same page carries the **functional suite, by lane**. Every CI job that runs
`functional.runner` is a lane — `static` (default, 2025-11-25), the `revisions`
matrix (2024-11-05, 2025-06-18), `next-major` (6.8, V6_8_0_0) and
`session-store` (Redis) — and each row is one lane, endpoint and caller: the
suite's own key, the allowlist principals, or OAuth (the flow and the OAuth
users' tokens):

```
| Lane                 | Endpoint | Caller               | Passed | New failures | Expected failures            | Skipped |
| default · 2025-11-25 | admin    | suite key            | 2      | 0            | 0                            | 1       |
|                      | admin    | allowlist principals | 1      | 0            | 0                            | 0       |
|                      | store    | suite key            | 1      | 0            | 1 (shopware/agentic-commerce#163) | 0  |
| 2024-11-05           | admin    | suite key            | 1      | **1**        | 0                            | 2       |
| 6.8 (V6_8_0_0)       | not finished |                  |        |              |                              |         |

**Differs by lane:** 1 check(s).
- admin · `default surface`: pass on default; fail on 2024-11-05
```

Lane and caller are fields, not guesses: `--lane` puts `lane` on the report, and
each record carries `principal`. "Differs by lane" compares only checks that ran
on two lanes or more, so the sections that run once (result format, large
results, stateless era, OAuth flow) and the Redis lane's missing Store suite do
not flood it; when every lane agrees it is one line. `report` waits for
`revisions` but not for `next-major`, whose row reads "not finished" until its
artifact (`functional-6.8`) exists. A line under the eval table names the
revision the LLM eval ran at, which is always the default one.

### Discovery metrics

Per fixture (in the JSON report and the console summary):

| Metric | Meaning |
|---|---|
| `steps` | assistant turns taken |
| `discovery_path` | `direct` (no meta calls), `search`, `toolsets`, `mixed`, or `none` |
| `search_hit` / `search_rank` | did tool-search return `expected_tool`, and at what 1-indexed position. Rank matters: a boolean cannot tell first place from ninth, and that difference decides whether a model reading a 20-result list ever reaches it |
| `enabled_correct_toolset` | when toolset-enable was used: was the right group enabled? |
| `first_tool_correct` | did the **first** answer name the right tool |
| `first_try` | first answer was right **and** the call worked. This is the number that used to *be* the pass rate |
| `recovered` | got there after a wrong first pick |
| `attempted_tools`, `wrong_calls`, `steps_to_correct` | the shape of the recovery |
| `execution` | `executed`, `skipped_unsafe`, or `skipped_unclassified` |
| `dry_run_forced` | the safety net overrode the model |
| `tokens` | `{input, cached_input, output}` summed across turns |
| `payload_bytes` | tool-result bytes the model was made to read — a tool that answers correctly but returns 40k of JSON is expensive for every client |
| `surface_tokens` / `_peak` | the advertised tool list at turn one, and at its largest. The gap is the discovery layer's context bill |
| `fail_reason` | `wrong_tool`, `wrong_args`, `no_tool_call`, `step_cap`, `invalid_arguments`, `tool_error`, or an assertion code |

Aggregated per run: `first_try_rate`, `recovery_rate` (over the fixtures that
*missed* first, so a mostly-first-try suite does not dilute it), `avg_wrong_calls`.

### Cost

Every run reports what it cost. The measured shape of the current suite is
~15,400 input tokens per fixture over ~2.7 turns, ~3M input tokens for a full
pipeline run, on the order of **$1-2**.

Rates live in `pricing.yaml`, hand-maintained with a `verified` date that is
rendered next to every figure — no provider exposes a price API, so the table
goes stale silently otherwise. An unpriced model renders as `unpriced` rather
than `$0.00`; at runtime that degrades gracefully, and `tests/test_cost.py`
fails hard on any model `PROVIDER_DEFAULTS` can resolve that is missing.

The two derived numbers are the useful ones: **cost per fixture** is what a data
point costs, and **cost per *passing* fixture** is what a unit of signal costs —
a run that costs more but converts failures into passes gets cheaper by the
second and dearer by the first.

`eval/cost_drift.py` compares a run against the previous nightly **per fixture**
(a suite that grew is not a regression) and warns past ~25%. It never gates:
provider-side changes to caching or tokenization move these numbers through no
fault of the server.

> Cached tokens are counted because OpenAI caches prompts automatically above
> ~1k tokens with no opt-in, and the discount lands on the bill either way. The
> two providers report it in **opposite directions** — OpenAI's `prompt_tokens`
> *includes* the cached prefix, Anthropic's `input_tokens` excludes it — so both
> adapters normalise to the same three buckets at capture time.

### Per-tool scorecard

The pass rate answers "did tool X win the fixtures written for it" — recall.
It says nothing about how often X is picked when X is **wrong**, which is the
failure an over-broad description actually produces: a tool described as
"search anything in the shop" wins its own three fixtures *and* quietly steals
its siblings', and scores 100%.

That half costs nothing to compute — every wrong selection already recorded is
a false positive for whichever tool was picked — so `eval/tool_scorecard.py`
reports per tool: recall, **precision**, F1, `confused_with`, `steals_from`,
median search rank. Run over the results already committed to `results/`, it
immediately names real problems: `shopware-entity-schema` has recall 1.00 and
precision 0.78, winning all 18 of its own fixtures while taking four from
`entity-delete` and `entity-aggregate`.

The whole scorecard is a claim about the **first** pick, recall included — a
tool that only wins on the second attempt has not earned recall credit.

Confusion is also reported as unordered pairs, with **mutual** pairs flagged:
two descriptions that each attract the other's prompts need differentiating
from each other, not fixing one at a time.

### Fixture categories

| Category | Purpose |
|---|---|
| `unambiguous` | One clear correct tool, sanity check that descriptions match obvious phrasings |
| `disambiguation` | Two or more tools could plausibly fit; the prompt must disambiguate via wording the description should disambiguate against |
| `chain` | Multi-step intents where the first (non-meta) tool call must be the right entry point |
| `meta` | The discovery meta-tool itself is the correct answer |
| `discovery` | Deep-deferred tools with no default-surface sibling; probes search/toolset ranking end to end |
| `negative` | **No tool applies.** A plausible, adjacent request the catalogue genuinely cannot serve, where calling anything is the failure |

**96 admin fixtures** (`eval/fixtures.yaml`) and **45 store fixtures**
(`eval/fixtures_store.yaml`) — at least **3 prompts per tool**.

Negative fixtures are the other half of the precision story: without them, an
over-broad description can only be caught when it steals a *sibling's* fixture.
Two rules make them work. The ask must have **no legitimate first step** —
"export all orders to CSV and email it" is not a valid negative, because
fetching the orders is a reasonable opening move and the fixture would punish
correct behaviour. And meta calls are free: searching, finding nothing, then
declining is exactly the behaviour under test. Running out of steps is *not* a
pass — that is a model still rummaging, not one that concluded.

They expire. If the server grows the capability, the fixture becomes a false
accusation, so `notes` must say what would answer it and the drift PR is where
that gets re-checked.

The three prompts must differ *in kind*, not just in wording: a canonical
phrasing, a real-user paraphrase that avoids the tool's own vocabulary, and a
boundary case framed next to a sibling tool. Three restatements of one sentence
only prove the model can match one phrasing; the point is to find descriptions
that work for a single lucky wording and no other.

Add more by appending with the required fields: `id`, `category`, `prompt`,
`expected_tool`; optional: `expected_toolset` (for deferred tools),
`acceptable_tools`, `expected_args`, `max_steps`, `expect_result`, `notes`. Negative
fixtures set `expect_no_tool: true` and carry no `expected_tool`.

`expected_args` lists top-level arguments the answering call must carry. It is a
subset match, compared exactly, and only applied when the model picked a terminal
tool (`expected_tool` or one of `acceptable_tools`). A miss fails the fixture as
`wrong_args`, even when the call executed cleanly.

`tests/test_fixtures.py` enforces the invariants without needing a server —
unique ids and prompts, known categories, `expected_toolset` present on
non-meta fixtures and matching the committed snapshot, and every tool in
`tool-history/latest.json` carrying at least 3 prompts. That last one is the
drift guard: a tool added server-side fails the unit tests until someone writes
prompts for it.

## Test locally first

CI takes ~8 minutes and spends real money, and a local run and a CI run can
disagree for reasons that have nothing to do with the code. One command runs
everything that costs nothing:

```bash
scripts/trunk-lane.sh              # preflight + static checks + UCP journey
scripts/trunk-lane.sh --eval       # ... plus the LLM eval, via LM Studio
```

`--provider lmstudio` points the runner at a local OpenAI-compatible server
(default `http://127.0.0.1:1234/v1`). It asks the server which model is loaded
and records that — `qwen/qwen3.6-35b-a3b`, not a placeholder — and prices the run
at $0.00, which is the truth rather than a gap. The numbers are not comparable to
CI's; what it proves is that the harness works end to end, which is most of what
breaks.

Three things about a local lane, each of which cost a debugging session:

- **The MCP rate limiter is ON locally and OFF in CI.** A suite pacing a few
  hundred calls trips it, and the client's own backoff makes that look like a
  hang. Drop the same override CI writes into
  `config/packages/z-eval-no-mcp-rate-limit.yaml`.
- **The UCP profile URI is fetched by the *server*.** It must name a host:port
  the server can reach, which a host-mapped port is not: a shop published on
  `:8088` through a proxy listens on `:8000` inside its own container. Set
  `UCP_PROFILE_URI` accordingly, e.g.
  `http://localhost:8000/mcp-evals-ucp-agent.json`.
- **The profile is the suite's own, not the shop's.** UCP SDK v1 validates the
  fetched document as a *platform* profile, and the shop's `/.well-known/ucp`
  is a business profile that fails it with `422 profile_malformed` (its offline
  payment handlers carry no `schema`). `python -m ucp --public-dir
  <shopware>/public` writes the agent profile into the shop's document root at
  the shop's UCP version; `trunk-lane.sh` does it when `SHOPWARE_PUBLIC_DIR` is
  set, setup-lane always does.
- **The journey commits.** Never point `--allow-mutations` at a shop you care
  about.

### Through Claude Code

```bash
python -m eval.claude_code --id entity_search_orders --model haiku
python -m eval.claude_code --category unambiguous          # sonnet by default
python -m eval.claude_code --endpoint store --concurrency 2
```

Runs each fixture as one `claude -p` with your logged-in Claude Code (no API
key; it bills your subscription, so concurrency defaults to 1). It measures
Claude **as driven by Claude Code acting as an MCP client**: Claude Code's own
system around the model, its tool loading, whether it re-reads `tools/list`
after `shopware-toolset-enable`, when it stops. That is a different quantity from
the gated arms, where this repo's loop hands the model tools one turn at a time,
so the rate is never compared with theirs and never gates. Read it per fixture.

Claude Code is never pointed at the shop. `eval/claude_code_proxy.py` is a stdio
MCP server between the two that forwards a call only the way the runner would
make it: `dryRun` forced on a dry-runnable tool, an unsafe or unclassified one
not forwarded at all (Claude is told it was recorded). It logs every call, and
the fixture is graded from that log by the runner's own code
(`is_answering`, `handle_answering_call`, `settle`), so a pass means what it means there.
`--strict-mcp-config`, `--tools ""` and `--setting-sources ""` keep your own MCP
servers, built-in tools, settings and hooks out of the run, and it runs in a
temporary directory so this repository's AGENTS.md, which names every tool, is
not picked up. The context
prompt is the runner's (`--context-prompts`), sent as the system prompt.

What it records beyond the runner's fields: `not_loaded`, the tools the model
called before Claude Code had loaded them. Claude Code refuses those itself
(`No such tool available`) and they never reach the server: measured on 2.1.337,
a model that finds a tool through `shopware-tool-search` often calls it straight
away, gets refused, and enables its toolset after. Each fixture's transcript and
proxy log stay in `results/claude-code-<ts>/<fixture-id>/`, the report in
`results/eval-claude-code-<model>-<ts>.json`. The cost is reported as unpriced:
the subscription has no per-token price.

## Context prompts

The server ships MCP **prompts** — `ShopwareContextPrompt` and its siblings — and
the runner concatenates them with the server's own instructions. Every area ships
its own, so sending all of them to every fixture puts instructions naming another
area's tools in front of the model. Measured on a trunk lane:

| endpoint | instructions | prompts | total |
|---|---|---|---|
| admin | 498 | `shopware-context`, `merchant-context`, `swag-dev-tools-context`, `swag-dev-tools-suggest-tooling` | **20,606 chars** |
| store | 460 | *none* | **460 chars** |

Two consequences worth stating plainly. **Admin and Store pass rates are not
comparable** and never were — a Store model works the bare endpoint with no tool
guide at all. And agentic-commerce is the only area shipping no prompt, which is
a gap for that plugin rather than a property of its tools.

`--context-prompts` selects a set named after the installation it mirrors, so a
number measured here transfers to a real shop:

```bash
python -m eval.runner --context-prompts all             # a fully installed shop
python -m eval.runner --context-prompts core            # vanilla Shopware
python -m eval.runner --context-prompts core+merchant
python -m eval.runner --context-prompts none            # the control arm
```

Core is in every non-empty set: `shopware-context` carries the discovery
procedure, without which no area is reachable and every arm would fail for a
reason unrelated to the prompt under test. The job summary reports what the
prompts bought in points, and a per-area table across sets — which is where
"does an irrelevant prompt hurt" shows up.

A prompt that no owner prefix in `ownership.py` reaches, such as the
`McpHelloWorld-usage-guide` of an app installed for a manual test, is one CI
never sends. The runner warns when it sends one, and under CI it stops before
any model is called. Deactivate what serves it, or narrow the set.

## Scope

| Group | Tools |
|---|---|
| Discovery meta-tools | `shopware-tool-search`, `shopware-toolsets-list`, `shopware-toolset-enable` |
| Core entity / config | `shopware-entity-{schema,search,read,aggregate,upsert,delete}`, `shopware-system-config-{read,write}`, `shopware-order-state`, `shopware-media-upload`, `shopware-theme-config` |
| Merchant tools | `merchant-{customer-lookup,order-summary,cart-manage,cart-checkout,checkout-methods,product-create,storefront-search,bestseller-report,revenue-report}` |
| Dev tools | `swag-dev-tools-{log-search,log-stream,list-extensions,list-skills,load-skill,notifications,scaffold}` |

Example / demo tools (`SwagMcpExampleBundle`) and the `SwagMcpAdminUsers` plugin
are not installed in CI, so they are outside the tested catalogue.

The **Store API MCP endpoint** (`/store-api/_mcp`) is covered experimentally: the
UCP buyer-journey tools (`create_cart`, `search_catalog`, …) and
`shopware-store-api-context` come from the `shopware/agentic-commerce` plugin.
Since agentic-commerce 1.4.0 it works like admin, as core intends
([shopware/shopware#18298](https://github.com/shopware/shopware/pull/18298)): a
fresh session advertises only the meta-tools, the UCP tools are deferred behind
the `ucp` toolset and `shopware-store-api-context` behind `store-api`, so the
Store suite measures discovery as well as selection. The plugin's `/ucp/mcp`
proxy pins `ucp` at connect time
([shopware/agentic-commerce#261](https://github.com/shopware/agentic-commerce/pull/261)).
1.3.0 had instead put the UCP tools on the default surface by claiming core's
reserved `discovery` group; [shopware/shopware#20725](https://github.com/shopware/shopware/issues/20725)
tracks stopping extensions from doing that. It authenticates with a sales-channel access key (`SW_SC_ACCESS_KEY`)
plus a context token. Run it with:

```bash
python -m functional.runner --endpoint store               # Layer 1 (discovery mechanics + context)
python -m eval.runner --endpoint store   # Layer 2 (UCP tool selection)
```

The UCP tools come from the **`shopware/agentic-commerce`** plugin
(`src/Ucp/Mcp/Tool`, plugin class `Swag\AgenticCommerce\SwagAgenticCommerce`),
which pulls the UCP protocol layer in via `ucp-php-sdk/symfony-bundle` — public
on Packagist, so composer resolves it with no extra wiring.

In CI this suite **runs by default**; pass `run_store=false` to skip it. The
store LLM eval stays advisory until it has a track record — the store functional
suite does gate.

Both wiring it up (private checkout, `composer require`) and running it are
**non-fatal**: on failure the workflow records `STORE_PLUGIN_OK=false`, emits a
`::warning::` and a job-summary note naming the cause, skips the store steps,
and lets the admin evals finish. It is never swallowed silently — a silent skip
is precisely how these 42 fixtures went unrun for so long.

The usual cause is credentials: `shopware/agentic-commerce` is private, so
`PLUGINS_PAT` needs read access to it. (Composer resolution is fine —
`dev-trunk` is `6.7.x-dev` and the plugin accepts `~6.7`.)

### Coverage

All 30 admin-catalogue tools have both a functional assertion and at least one
LLM fixture. Functional assertions that depend on shop data (a product, order,
customer, or storefront sales channel) run against CI-seeded demo data and skip
gracefully if that data is absent locally. The `--skip-media-upload` and
`--skip-dev-tools` flags skip those groups locally; CI runs both.

## Improving tool descriptions

When a fixture fails the LLM eval:

1. Note the failing prompt, the mode, and the meta-call trail (discovery mode
   prints `search(...) → enable(...) → wrong-tool`).
2. Edit the `#[McpTool(description: '…')]` — or, for discovery failures, the
   `#[McpToolGroup('…')]` / `meta: ['deferred' => …]` — attribute on the
   relevant PHP handler in the Shopware repo.
3. Restart the Shopware server (the tool list is read at startup).
4. Re-run `python -m eval.runner --id <fixture-id>` to verify the fix.
5. Re-run the full eval to confirm no regressions in other fixtures.

## CI: pinned Shopware ref + drift detection

The eval workflow builds a Shopware lane and runs the suite against it, in four
jobs:

```
static ──┬── admin-eval ──┐
         └── store-eval  ──┴── report
```

`static` proves the tools work and publishes `tool-health-<endpoint>.json`; the
two eval jobs consume it and skip fixtures for tools it proved broken; `report`
merges every job's output into one summary. `.github/actions/setup-lane` builds
the lane and is used by all three lane-having jobs.

Why four rather than one. A single failing admin fixture used to short-circuit
every later step, so the Store steps reported `skipped` — which reads exactly
like "the plugin is missing" and cost a round of chasing a composer problem that
did not exist. And one job meant one summary, which GitHub silently discards
above 1 MiB, precisely when a run goes badly enough to produce a big one.

The lane cannot be cached or shared between jobs: it is a live MySQL plus a
daemonised server, and the plugin repos track their default branches, so a cache
key over this repo's SHA would go stale without saying so. Each job pays ~140s to
build its own. They run in parallel, so wall clock is roughly unchanged; what it
buys is isolation, independent re-runs, and a readable summary.

A Store environment problem cannot withhold the admin numbers: the Store steps
inside `static` are non-fatal to that job and feed a `store_ready` output that
only `store-eval` requires.

To keep `main` green when descriptions change upstream, it uses two gates:

**A. Pinned SHA for PRs and `main` pushes.** The file `shopware.sha` at repo
root holds the Shopware commit that PR/main runs check out (now a `trunk`
commit — MCP v2 discovery is merged). PRs are reproducible, so upstream churn
cannot flip the build red between commits. The plugin checkouts
`SwagMcpDevTools` and `SwagMcpMerchantTools` deliberately do **not** pin: each
tracks its own repository default branch, so runs always exercise the latest
plugin code. The trade-off is that plugin-side churn can turn a run red without
a change here — pin a single run via the `dev_tools_ref` / `merchant_tools_ref`
dispatch inputs.

`shopware/agentic-commerce` tracks its default branch too, checked out unless
`run_store=false`. It was pinned for a while to the branch of
[#154](https://github.com/shopware/agentic-commerce/pull/154), because the
default branch then had neither in-band tool errors nor `dryRun` — CI saw
`-32603 Error while executing tool` with an empty body where a lane with #154
saw `{"success":false,"error":{…,"violations":[…]}}`, and a local run and a CI
run disagreed for an afternoon over it. #154 merged on 2026-08-04 and the pin
was removed.

[shopware/shopware#18848](https://github.com/shopware/shopware/pull/18848)
(merged 2026-08-04) made `debug:mcp` list the Store registry: without
`--scope` it prints one block per server. `eval/registry_check.py` reads both,
each as its own registry, so a Store tool nothing has classified — a new UCP
tool, say — fails the check the same way an admin one does.

**B. Snapshot-based drift detection.** After each run, the workflow snapshots
the live catalogue to `tool-history/latest.json` and diffs it against the
committed baseline. The v2 snapshot captures the **default surface**, the
**toolset taxonomy**, and the **full catalogue** (taken after enabling every
toolset), so drift now also covers default-surface and toolset-membership
changes. If the snapshot changed, the LLM eval step is marked advisory
(`continue-on-error`) for that run. Functional tests stay hard-failing in all
cases.

| Trigger | Shopware ref used | If LLM eval fails |
|---|---|---|
| PR / push to main | pinned `shopware.sha` | hard fail (no drift expected) |
| `workflow_dispatch` | input ref, fallback `shopware.sha` | hard fail unless drift |
| Cron (daily 06:00 UTC) | `trunk` | advisory if drift, hard fail otherwise |

> **Note:** MCP v2 discovery is now merged into Shopware `trunk`, so cron runs
> against `trunk` no longer report drift by design — a drift report from cron
> now means real upstream description churn worth reconciling.

### Reconciliation flow (when cron goes red or you want a newer SHA)

When upstream Shopware ships description changes, the daily cron run surfaces
the drift in its workflow summary. To adopt the new descriptions, open a PR
**against this repo (`shopware/shopware-mcp-evals`)**:

1. Pick the Shopware commit you want to pin to (usually current `trunk` HEAD).
2. Trigger the workflow manually (Actions → MCP Evals → Run workflow) with
   `shopware_ref` set to that commit. Wait for it to finish. Even if the LLM
   eval fails, the **artifacts** are what matter.
3. Download the `tool-history-<run-id>` artifact and copy its
   `latest.json` over `tool-history/latest.json` in your working tree.
4. Update `shopware.sha` to the same commit.
5. Run the eval locally (or open a draft PR) to see which fixtures fail at the
   new SHA. For each:
   - if the new description is better, edit `eval/fixtures.yaml` to match the
     new wording, **or**
   - if the new description regressed, open a separate PR upstream against
     `shopware/shopware` to fix it, and hold this reconciliation until that
     lands.
6. Commit `shopware.sha`, `tool-history/latest.json`, and any
   `eval/fixtures.yaml` updates in a single PR to `shopware/shopware-mcp-evals`.
   Once it lands, drift goes back to zero and PR/main runs hard-gate again.

The nightly does steps 1–4 for you. When it finds drift it maintains a single
rolling PR on `chore/reconcile-mcp-drift`, force-pushed each night onto the
newest trunk commit, carrying the bumped `shopware.sha` and the refreshed
snapshots. The six steps above are what you do when you want a specific ref
rather than trunk HEAD, or when a fixture has to move with the description —
step 5 is the part no bot can do.

Merging that PR is the **only** way the pinned SHA changes, and it is a human
act except in one case: a scheduled night where the PR moves `shopware.sha` and
nothing else, both catalogues were measured with no drift, and `static` and
`admin-eval` passed on that exact commit. Then the nightly merges it itself,
with an octo-sts token (policy in `.github/chainguard/reconcile.sts.yaml`; octo-sts
may bypass the org's default-branch ruleset, `GITHUB_TOKEN` may not).
`eval/reconcile.py` holds the rule and writes its verdict into the PR body; if
the token is missing or the merge is refused, the PR stays open with a comment
that it is safe to merge by hand. Anything else — a tool added, removed or
reworded — always waits for a review.

Leaving a PR open is not free, though — until it merges, PR and push runs keep
testing whatever Shopware the pin names while the nightly tests trunk, and the
two drift apart silently.

### Tool description history

`tool-history/latest.json` doubles as the committed baseline and the audit
trail. `git log -p tool-history/latest.json` pairs each eval pass/fail flip
with the upstream description edit that caused it. Generate one locally with:

```bash
python -m eval.snapshot_tools --output tool-history/latest.json
```

## Auth

The MCP endpoint at `SW_BASE_URL/api/_mcp` uses Shopware integration access
keys via `sw-access-key` / `sw-secret-access-key` headers, **not** OAuth. The
integration key establishes a server-to-server session; every run starts with a
JSON-RPC `initialize` call before any tool invocation. The `Mcp-Session-Id`
response header identifies the session and scopes toolset enablement.

### OAuth

Since shopware/shopware#21862 (https://github.com/shopware/shopware/pull/21862)
the endpoint also takes an OAuth access token: a 401 names the protected
resource metadata, the client signs in with the authorization code grant and
PKCE, and the token is bound to `/api/_mcp` by its audience. The suite keeps
using access keys; `functional/oauth.py` walks the OAuth flow on its own, as
part of the admin suite at the default revision. A shop without discovery is
one skip naming the PR. With `--provision-principals` it also signs in as four
throwaway users: no allowlist, two tools, "All capabilities", and an
administrator with two tools saved. Each token goes through the same allowlist
checks as an access key, on every surface.

Two more things a client depends on are checked. A URL pinned with `?toolsets=`
keeps its query through the challenge and the metadata, and a grant for it
yields a token for the bare endpoint that opens a session on both. An https
and a `cursor://` redirect URI go through consent. A plain-http one outside
loopback is refused with `FRAMEWORK__OAUTH_INSECURE_REDIRECT_URI`, except under
`APP_ENV=dev`. Set `MCP_EVALS_APP_ENV` to the server's environment, or that
check is a skip.

To run a fixture set on an OAuth token instead of the key, pass `--auth oauth`
to `eval.runner` (admin endpoint only). It discovers the authorization server
from the 401 challenge, signs in with the authorization code grant, PKCE and the
`resource` parameter, posts the consent with the key's own principal, and
refreshes the token as it expires. The nightly runs the admin fixtures this way
as the advisory `admin · OAuth` arm; dispatch input `oauth_arm`, PR label
`run-oauth`. A shop without discovery or without the client records a `SKIP`
row with the reason.

It needs a public OAuth client. setup-lane registers one; on a local lane put
the same in a gitignored `config/packages/zzz-mcp-evals-oauth.yaml` and clear
the cache:

```yaml
shopware:
    api:
        oauth_clients:
            mcp-evals-probe:
                name: 'mcp-evals probe'
                redirect_uris:
                    - 'http://127.0.0.1/callback'
            mcp-evals-redirects:
                name: 'mcp-evals redirect URIs'
                redirect_uris:
                    - 'https://mcp-evals.example/callback'
                    - 'cursor://mcp-evals/callback'
                    - 'http://mcp-evals.example/callback'
            claude-code:
                name: 'Claude Code'
                redirect_uris:
                    - 'http://localhost:53682/callback'
```

`http://127.0.0.1/callback` matches any port, because a loopback IP literal
does (RFC 8252), so the script picks one and nothing listens there: it reads
the code off the consent decision, which it posts with the suite's admin token.
`localhost` is matched exactly, so Claude Code needs its fixed callback port.
It also refuses to send a token request over plain http to any host but
`localhost`, `127.0.0.1` and `::1`, so point it at the lane's own port rather
than a `*.localhost` name behind a proxy. The shop builds every discovery URL
from the host it was asked on, so either name is self-consistent:

```bash
claude mcp add --transport http --client-id claude-code --callback-port 53682 \
  shopware-lane http://localhost:8100/api/_mcp
claude mcp login shopware-lane   # opens the consent page; --no-browser prints the URL
```

The consent page is built Administration JavaScript. A lane serving a bundle
from before resource support drops `resource` from the decision, and the token
request is then refused with "The authorization was granted without a
resource": rebuild the Administration (`composer build:js:admin`).

`MCP_EVALS_OAUTH_CLIENT` names another client for the script.

## Output format

Both layers write a JSON report to `results/`. Reports are gitignored.

`results/functional-<timestamp>.json`:
```json
{
  "timestamp": "...",
  "server": "...",
  "pass": 40, "fail": 0, "skip": 1, "total": 41,
  "tools": [{ "tool": "...", "label": "...", "status": "pass" }, ...]
}
```

`results/eval-<provider>-<timestamp>.json` contains a `modes` object with a
`discovery` block (per-fixture
`{id, category, mode, expected_tool, selected_tool, passed, steps, meta_calls,
discovery_path, search_hit, enabled_correct_toolset, tokens, latency_s, ...}`)
plus a `discovery_summary` aggregate (pass rate, average steps, path
distribution, search-hit rate, token totals).

## Reading the results

On a pull request the whole report is posted as a **single comment, edited in
place on every run** — no need to open the run. The same document is also the job
summary (which is the only rendering for scheduled runs and pushes, where there
is no PR).

Read it in this order:

1. **The pass-rate table.** One row per arm. `primary` is the gate; the others
   exist to attribute a failure rather than to be judged:

   | arm | what it isolates |
   |---|---|
   | `admin · primary` | the number that gates the build |
   | `admin · second validator` | a different model, same fixtures. Both models failing a fixture points at the **tool description**; one failing is noise about that model. |
   | `admin · no context prompt` | the fixture without its context prompt — the difference measures what the prompt is worth (~11 points, measured) |
   | `admin · core prompt only` | a generic prompt instead of the tailored one |
   | `store · UCP` | the Store endpoint, separate because it skips wholesale when UCP is not exposed |

2. **The failing-fixture list.** Each entry names `expected_tool` vs
   `selected_tool`. That pair is the finding: a plausible wrong tool is a
   description problem, a meta-tool as the final call is a discovery problem.
   *Errored* fixtures are listed separately — an error is not a wrong choice.

3. **The tool-catalogue lint** (advisory). Judgements about prose, never gating,
   so a build never goes red over word choice.

4. **Cost drift** (advisory), against the nightly baseline rather than the
   previous PR run. A regression here is invisible in the pass rate: two extra
   discovery rounds per fixture, or a tool that starts returning ten times the
   payload, moves the bill and nothing else.

Three things that are easy to misread:

- **`skip` is not `pass`.** The Store suite skips wholesale when UCP is not
  exposed, and the annotation names the gate. A green job with everything skipped
  measured nothing.
- **A single failing fixture is rarely a regression.** Compare arms first.
- **Discovery steps are recorded, not scored.** A model that takes six rounds and
  lands on the right tool passes; that is deliberate, because the cost of those
  rounds shows up in the cost table instead.

## Adding a new MCP tool to the suite

The suite does not enumerate tools by hand — it reads the catalogue off the live
instance. Adding coverage for a new tool means telling the two layers what
"correct" looks like.

1. **Refresh the catalogue snapshot** so drift detection and the linter know the
   tool exists:
   ```bash
   python -m eval.snapshot_tools --output tool-history/latest.json
   python -m eval.snapshot_tools --endpoint store --output tool-history/store.json
   ```
   In CI the nightly reconciliation PR does this; a hand edit of
   `tool-history/latest.json` is the wrong move, because the snapshot is evidence
   of what the server actually served. `python -m eval.drift --old <a> --new <b>`
   is what reports the difference.

2. **Layer 1 — a functional assertion** in `functional/checks.py`: the payload to
   send and what a healthy response looks like. Anything mutating must go through
   `dryRun`; `toolclass.py` decides whether a tool may be executed at all, so a
   new mutating tool without a `dryRun` mode belongs there first. Ids come from
   `lane.py` (read off the instance) — never hardcode a UUID, and note that
   Shopware ids are 32-char hex without dashes.

3. **Layer 2 — a fixture** in `eval/fixtures.yaml` (or `fixtures_store.yaml`):
   ```yaml
   - id: product-stock-update
     category: catalog
     prompt: "Set the stock of SKU SW10001 to 42"
     expected_tool: shopware-product-stock-update
     expected_toolset: shopware-catalog   # validated against the snapshot
   ```
   Write the prompt the way a merchant would ask, not the way the tool is named —
   a prompt that quotes the tool name tests string matching, not tool selection.

4. **Ownership**, in `ownership.py`: which repository owns the tool, so a failure
   is routed rather than just counted.

### Testing it

```bash
# Layer 1 — fast, no model, no tokens. There is no per-tool filter: the suite
# runs the whole assertion table, which takes seconds.
python -m functional.runner --endpoint admin

# Layer 0 — is the description any good, and is the fixture self-consistent?
python -m toollint --snapshot tool-history/latest.json
pytest tests/test_fixtures.py -q     # expected_toolset must exist in the snapshot

# Layer 2, just this fixture (--id, repeatable)
python -m eval.runner --id product-stock-update --provider openai

# ...or the whole category it belongs to
python -m eval.runner --category catalog --provider openai

# The whole gate, as CI runs it
ruff check . && basedpyright && pytest tests -q --cov
```

A fixture that passes on the first try is worth a second look: check the model
actually discovered the tool rather than being handed it, in the
`discovery_path` field of the report.
