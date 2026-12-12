#!/usr/bin/env python3
"""The per-tool assertion table for the admin endpoint.

This was 261 lines of straight-line code in the runner: 27 `assert_tool(...)`
calls, 14 `rep.skip(...)` calls, and the same six-argument call signature
repeated at every one. Adding a tool meant adding a paragraph; running a single
tool meant editing the file.

Each entry is now data. `args` is a callable because most payloads need an id
fetched from the live server first (a product to read, a sales channel to price
against) — the callable receives that context rather than the table being
rebuilt per run.

`requires` is an ordered tuple of (context key, reason). The first key that is
missing or empty decides the skip, and its reason goes in the label, so
`merchant-cart-checkout` can report "no storefront sales channel" or "could not
get cart token or customer ID" depending on which prerequisite actually failed.

`fails_without` has the same shape, but a missing key FAILS the check with its
reason instead of skipping it. It is for a prerequisite the suite itself is
responsible for, where a skip would only hide that nobody provided it.

`harness_errors` names error text that, when the call fails with it, says the
environment failed rather than the tool. Such a failure is still a FAIL, but a
check failure, so the tool-health map the eval gate reads does not call the
tool broken.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from eval.result_schema import JsonObject

# The live ids and flags gather_context assembles, keyed by the names `requires`
# refers to. Values are heterogeneous (ids are strings, --skip flags are bools),
# so it is the same string-keyed map every other JSON shape here uses.
type Context = JsonObject

# A phantom UUID that cannot exist — used for dryRun delete assertions.
# 32 hex characters with NO dashes. That is the only form Shopware's DAL accepts:
# the dashed form is rejected with "Value is not a valid UUID", so the delete
# check was asserting the argument validator rather than the tool it names.
#
# Defined here and imported by the runner. It used to be declared in both, with
# different values, and the table's copy — the one that decides the payload — was
# the wrong one.
ZERO_UUID = "0" * 32


@dataclass(frozen=True)
class ToolCheck:
    tool: str
    # Suffix for the pass/fail label, e.g. "(product by ID)". The tool name is
    # prepended, so it never has to be repeated here. A callable when the detail
    # is only known at run time — load-skill names the skill it actually loaded,
    # which is the difference between "it worked" and "it worked on this input".
    detail: str | Callable[[Context], str] = ""
    args: Callable[[Context], JsonObject] = field(default=lambda _ctx: {})
    # A callable reason for the same reason `detail` takes one: a fixed string has
    # to guess the cause, and a guessed cause is worse than none. Both log readers
    # skipped with "no log files on this instance" on a lane holding 40 log files,
    # and on a lane where the dev-tools bundle was not installed at all — one
    # message, two wrong diagnoses, and it sent us looking at the seeding step
    # that was working.
    requires: tuple[tuple[str, str | Callable[[Context], str]], ...] = ()
    fails_without: tuple[tuple[str, str], ...] = ()
    # (substring of the error, why that is the environment's failure).
    harness_errors: tuple[tuple[str, str], ...] = ()
    # Text the response must contain. Without it a check only asserts that the
    # tool answered *something*, which for a reader is satisfied by an empty
    # result — the tool can be pointed at the wrong file, find nothing, and pass.
    # With it, the check proves the tool returned the thing we know is there.
    contains: str = ""
    # The payload names an id that cannot exist (ZERO_UUID), so "not found" is
    # the correct answer and proves the call was well-formed. For the same
    # reason the eval's `accepted` tier passes it. Never set it on a check that
    # sends a real id: there, not-found is a bug.
    not_found_passes: bool = False

    def label(self, ctx: Context) -> str:
        detail = self.detail(ctx) if callable(self.detail) else self.detail
        return f"{self.tool} {detail}".strip()

    def skip_label(self, reason: str) -> str:
        return f"{self.tool} ({reason})"

    def blocked_by(self, ctx: Context) -> str | None:
        """The reason this check cannot run, or None. First missing key wins."""
        for key, reason in self.requires:
            if not ctx.get(key):
                return reason(ctx) if callable(reason) else reason
        return None

    def failed_by(self, ctx: Context) -> str | None:
        """Why this check fails before it runs, or None. First missing key wins."""
        for key, reason in self.fails_without:
            if not ctx.get(key):
                return reason
        return None

    def harness_error(self, error: str) -> str | None:
        """Why a failure with `error` is the environment's, or None if it is the tool's."""
        for marker, reason in self.harness_errors:
            if marker in error:
                return reason
        return None


# The image shopware-media-upload fetches: the file committed at
# functional/assets/, see its README.
#
# Both earlier values were URLs on somebody else's host, and both broke in a way
# that read as a tool bug: assets.shopware.com answered 403, then
# upload.wikimedia.org 404'd once the file was removed and failed the whole static
# job with 47 of 48 checks passing. Neither said anything about the tool.
#
# The default is the committed file itself, as this public repository serves it.
# It is ours, so it does not move unless this repository moves it, and it is a
# public URL — which matters, because an APP_ENV=prod shop validates upload URLs
# and refuses a localhost one. That is why the next step, the shop serving the
# file from its own public/, only works on a dev lane: CI does exactly that
# (setup-lane copies the file, the workflow sets MCP_MEDIA_UPLOAD_URL) so it needs
# no network beyond the lane. Any other lane gets the default and no setup.
MEDIA_UPLOAD_PROBE = "functional/assets/media-upload-probe.png"
MEDIA_UPLOAD_DEFAULT_URL = f"https://raw.githubusercontent.com/shopware/shopware-mcp-evals/main/{MEDIA_UPLOAD_PROBE}"
MEDIA_UPLOAD_URL = os.environ.get("MCP_MEDIA_UPLOAD_URL", MEDIA_UPLOAD_DEFAULT_URL)

# The line the lane writes into the server's log during setup, and the thing the
# log readers are then asked to find. Static on both sides on purpose: a check
# that searches for whatever happens to be in the file cannot tell "the reader
# works" from "the file had something in it".
#
# Distinctive enough that it cannot match anything Shopware itself logs, so a
# hit is proof the reader opened the file we seeded rather than a coincidence.
LOG_PROBE_TEXT = "mcp-evals lane probe 4f21a7"


CORE_CHECKS: tuple[ToolCheck, ...] = (
    ToolCheck("shopware-entity-schema", "(product)", lambda c: {"entity": "product"}),
    ToolCheck("shopware-entity-search", "(product, limit 1)", lambda c: {"entity": "product", "limit": 1}),
    ToolCheck(
        "shopware-entity-read",
        "(product by ID)",
        lambda c: {"entity": "product", "id": c["product_id"]},
        (("product_id", "no product found"),),
    ),
    ToolCheck(
        "shopware-entity-aggregate",
        "(count products)",
        lambda c: {
            "entity": "product",
            "aggregations": json.dumps([{"name": "total", "type": "count", "field": "id"}]),
        },
    ),
    # The description advertises `histogram` with an `interval` since
    # shopware/shopware#23522; the DAL has no `date-histogram` type.
    ToolCheck(
        "shopware-entity-aggregate",
        "(orders per month, histogram)",
        lambda c: {
            "entity": "order",
            "aggregations": json.dumps(
                [{"name": "per_month", "type": "histogram", "field": "orderDate", "interval": "month"}]
            ),
        },
        contains="buckets",
    ),
    ToolCheck(
        "shopware-entity-upsert",
        "(dryRun)",
        lambda c: {
            "entity": "product",
            "payload": json.dumps({"id": c["product_id"], "stock": 1}),
            "dryRun": True,
        },
        (("product_id", "no product found"),),
    ),
    ToolCheck(
        "shopware-entity-delete",
        "(dryRun)",
        lambda c: {"entity": "product", "ids": json.dumps([ZERO_UUID]), "dryRun": True},
        # A phantom id rather than a real product: if dryRun ever broke, a real
        # id would delete a product from whatever shop this suite runs against.
        # Since shopware/shopware#20869 a delete whose ids all miss answers
        # "Nothing was deleted, none of these rows exist" instead of a success
        # with a notFound list, so the not-found answer has to pass.
        not_found_passes=True,
    ),
    ToolCheck("shopware-system-config-read", "", lambda c: {"key": "core.basicInformation"}),
    ToolCheck(
        "shopware-system-config-write",
        "(dryRun)",
        lambda c: {"key": "core.basicInformation.shopName", "value": json.dumps("Test"), "dryRun": True},
    ),
    ToolCheck(
        "shopware-order-state",
        "(dryRun)",
        # At least one action is required — the tool says so, and without it the
        # call never reaches the state machine this check exists to exercise.
        # `process` is a transition every order in any state can be previewed for.
        lambda c: {"orderId": c["order_id"], "orderAction": "process", "dryRun": True},
        (("order_id", "no order found"),),
    ),
    ToolCheck(
        "shopware-state-transition",
        "(dryRun)",
        # Same order and action as order-state above, its deprecated
        # predecessor. A dry run answers with the record's current state and its
        # available transitions, which is what `contains` holds it to.
        lambda c: {
            "transitions": json.dumps({"entity": "order", "id": c["order_id"], "action": "process"}),
            "dryRun": True,
        },
        (("order_id", "no order found"),),
        contains='"availableTransitions"',
    ),
    ToolCheck(
        "shopware-entity-sync",
        "(dryRun, tax insert)",
        # A tax needs nothing but a name and a rate, so this runs on any lane.
        # The dry run reports each record's operation; "insert" proves the
        # payload reached the writer rather than failing validation first.
        lambda c: {
            "operations": json.dumps(
                [{"entity": "tax", "action": "upsert", "payload": [{"name": "mcp-evals probe", "taxRate": 7}]}]
            ),
            "dryRun": True,
        },
        contains='"insert"',
    ),
    ToolCheck(
        "shopware-mcp-feedback",
        "(scrubs an email)",
        # Sends nothing: the report comes back with a link for a human to
        # submit. The tool promises to remove emails, so the probe carries one
        # and the check requires the placeholder in its place.
        lambda c: {
            "category": "other",
            "goal": "mcp-evals probe: reach probe@example.invalid about the report",
        },
        contains="[email]",
    ),
    ToolCheck(
        "shopware-media-upload",
        "",
        # Two things were wrong here, and both read as the tool failing. The URL
        # answers 403, so the fetch could never succeed; and the extension comes
        # from `fileName`, not from the URL, so an extensionless name fails with
        # 'The file extension "" ... is not supported' even for a URL that works.
        # The name has to be unique per run. A fixed one uploads fine once and
        # then fails with 'A file with the name "…" already exists' on every
        # later run against the same instance — green in CI, where the instance
        # is new each time, and broken on the trunk lane anyone tests against.
        lambda c: {
            "url": c["media_upload_url"],
            "fileName": f"mcp-test-{uuid.uuid4().hex[:12]}.png",
        },
        # `media_upload_enabled` is set from --skip-media-upload: this is the only
        # check that writes a real file, and the flag is the only way to skip it.
        (("media_upload_enabled", "--skip-media-upload"),),
        # `media_upload_url` is the URL only if something is actually served
        # there. The image is committed, so an unserved one is this suite's own
        # failure, never missing lane setup: it FAILS, naming the URL rather than
        # the tool, instead of reporting the tool broken over a 404 it could not
        # have avoided — or skipping, which is how nobody noticed the local lane
        # had never run this check.
        fails_without=(
            (
                "media_upload_url",
                f"probe image not reachable at {MEDIA_UPLOAD_URL}, so the tool was not called; "
                "see functional/assets/README.md",
            ),
        ),
        # That probe runs HERE; the download runs in the SHOP. A shop that cannot
        # reach the URL (no egress) or will not fetch it (URL validation, URL
        # upload switched off) fails with one of FileFetcher's messages, and none
        # of them is a finding about the tool.
        harness_errors=tuple(
            (marker, f"the shop could not fetch the probe image at {MEDIA_UPLOAD_URL}, not a tool failure")
            for marker in (
                "Cannot open source stream to read from",
                "is not allowed.",
                "The feature to upload a media via URL is disabled.",
            )
        ),
    ),
    ToolCheck(
        "shopware-theme-config",
        "(get)",
        lambda c: {"salesChannelId": c["sales_channel_id"], "action": "get"},
        (("sales_channel_id", "no storefront sales channel found"),),
    ),
)

MERCHANT_CHECKS: tuple[ToolCheck, ...] = (
    ToolCheck(
        "merchant-customer-lookup",
        "(by email)",
        lambda c: {"email": c["customer_email"]},
        (("customer_email", "no customer found"),),
    ),
    ToolCheck(
        "merchant-order-summary",
        "(by ID)",
        lambda c: {"orderId": c["order_id"]},
        (("order_id", "no order found"),),
    ),
    ToolCheck(
        "merchant-checkout-methods",
        "",
        lambda c: {"salesChannelId": c["sales_channel_id"]},
        (("sales_channel_id", "no storefront sales channel"),),
    ),
    ToolCheck(
        "merchant-storefront-search",
        "(term: shirt)",
        lambda c: {"salesChannelId": c["sales_channel_id"], "term": "shirt"},
        (("sales_channel_id", "no storefront sales channel"),),
    ),
    ToolCheck(
        "merchant-cart-manage",
        "(create)",
        lambda c: {"salesChannelId": c["sales_channel_id"], "action": "create"},
        (("sales_channel_id", "no storefront sales channel"),),
    ),
    ToolCheck(
        "merchant-cart-checkout",
        "(dryRun)",
        lambda c: {
            "salesChannelId": c["sales_channel_id"],
            "token": c["cart_token"],
            "customerId": c["customer_id"],
            "dryRun": True,
        },
        # Order matters: no sales channel is a different finding from a cart that
        # could not be created inside one that exists.
        #
        # `cart_token` is empty only when no storefront-visible product could be
        # added to a cart at all (see create_cart_token), which is missing data
        # about the lane, not evidence about checkout. Saying so is the whole
        # value of the distinction — the alternative is a FAIL reading "Cart is
        # empty" that sends someone to read the checkout tool.
        (
            ("sales_channel_id", "no storefront sales channel"),
            ("cart_token", "no sellable product in this channel, so no cart to check out"),
            ("customer_id", "no customer found"),
        ),
    ),
    ToolCheck(
        "merchant-product-create",
        "(dryRun)",
        lambda c: {
            "name": "MCP Test Product",
            "productNumber": "MCP-TEST-001",
            "grossPrice": 9.99,
            "dryRun": True,
        },
    ),
    ToolCheck(
        "merchant-bestseller-report",
        "",
        lambda c: {"from": "2025-01-01", "to": "2025-12-31", "limit": 5},
    ),
    ToolCheck(
        "merchant-revenue-report",
        "(groupBy month)",
        lambda c: {"from": "2025-01-01", "to": "2025-12-31", "groupBy": "month"},
    ),
)

DEV_CHECKS: tuple[ToolCheck, ...] = (
    # A known line in a known file, so these assert that the reader *found what
    # we put there* rather than that it answered. "The tool returned something"
    # is satisfied by an empty result — a reader pointed at the wrong file finds
    # nothing and passes, which is how both of these looked healthy while
    # failing.
    #
    # The lane writes LOG_PROBE_TEXT during setup; gather_context finds the file
    # containing it. Where no lane seeded one — someone else's shop — the checks
    # fall back to the newest real log and assert only that the call worked,
    # because there is nothing known to look for.
    ToolCheck(
        "swag-dev-tools-log-search",
        lambda c: f"(finds the seeded line in {c['log_file']})" if c.get("log_probe") else "(query: error)",
        lambda c: {"query": LOG_PROBE_TEXT if c.get("log_probe") else "error", "limit": 5, "file": c["log_file"]},
        (("log_file", lambda c: str(c.get("log_file_reason") or "no log file could be resolved")),),
        contains=LOG_PROBE_TEXT,
    ),
    ToolCheck(
        "swag-dev-tools-log-stream",
        "(last 10)",
        lambda c: {"limit": 50, "file": c["log_file"]},
        (("log_file", lambda c: str(c.get("log_file_reason") or "no log file could be resolved")),),
    ),
    ToolCheck("swag-dev-tools-list-extensions", ""),
    ToolCheck("swag-dev-tools-list-skills", ""),
    # scaffold with no args lists the available types — non-destructive.
    ToolCheck("swag-dev-tools-scaffold", "(list types)"),
    # notifications: wait=false so it never opens an SSE stream in tests.
    ToolCheck("swag-dev-tools-notifications", "(poll)", lambda c: {"wait": False, "limit": 5}),
    # load-skill needs a real skill name, pulled from list-skills at run time.
    ToolCheck(
        "swag-dev-tools-load-skill",
        lambda c: f"({c['skill_name']})",
        lambda c: {"name": c["skill_name"]},
        (("skill_name", "no skills found"),),
    ),
)

ALL_CHECKS: tuple[ToolCheck, ...] = CORE_CHECKS + MERCHANT_CHECKS + DEV_CHECKS
