#!/usr/bin/env python3
"""Everything specific to the agentic-commerce (UCP) plugin, in one place.

UCP is an optional plugin — `shopware/agentic-commerce`, checked out only when
the Store suite runs — and it may not be here forever. Keeping its specifics
scattered through mcp_client, toolclass and the runner would make removing it an
archaeology exercise, so it lives here instead. To drop UCP entirely: delete
this module, the `ucp.*` imports in `toolclass.py` and `mcp_client.py`, the UCP
fixtures in `eval/fixtures_store.yaml`, and the `UCP_TOOLS` entry in
`ownership.py`. Nothing else knows about it.

What is deliberately NOT here: `shopware-store-api-context`. Despite riding the
same endpoint, that tool is Shopware core (see the `shopware-store-api-` prefix
in ownership.py), so it survives the plugin's removal and is classified with the
rest of core.

The two things this module carries are the ones a caller cannot guess:

  * the execution classification, read off the live catalogue rather than
    inferred from names, and
  * the `UCP-Agent` header, without which every runtime tool rejects the call,
    and the platform profile it points at (`python -m ucp --public-dir ...`
    publishes it into the shop's document root).

It also carries the lane lookups the Store eval's `{placeholder}`s resolve
through (`purchasable_product_id`, `seed_lane`), because they are UCP calls.
They take the tool call as a parameter rather than importing `mcp_client`,
which imports this module. `eval/runner.py` wires them in, so dropping UCP also
means deleting its `STORE_*_RESOLVERS` and the `_ucp_*` helpers beside them.
"""

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import cast

from eval.result_schema import JsonObject, as_list, as_object

# There is no prefix to match on any more. agentic-commerce 1.3.0 (UCP
# 2026-08-25) renamed every tool to the spec's canonical verb_noun names:
#
#   shopware-ucp-cart-create     ->  create_cart
#   shopware-ucp-catalog-search  ->  search_catalog
#   shopware-ucp-checkout-get    ->  get_checkout
#
# A UCP client discovers these by name, so they are the plugin's interop
# surface rather than Shopware's namespace, and nothing marks them as
# Shopware's. Membership is therefore the explicit set below — `all_classified()`
# — and a new tool that is not listed is simply not treated as UCP, which is the
# safe direction: it gets no Idempotency-Key and no execution class, so the
# functional runner refuses to call it rather than calling it blind.
#
# `shopware-store-api-context` is excluded on purpose — see the module docstring.

# Reads. Safe to call for real.
READ_ONLY: frozenset[str] = frozenset(
    {
        "get_cart",
        "get_checkout",
        "get_order",
        "lookup_catalog",
        "search_catalog",
    }
)

# Mutating, but the plugin declares `dryRun` on each, so they can be executed
# safely. These were guessed UNSAFE while the Store endpoint had no snapshot to
# read schemas from; the list below is taken from the live catalogue.
#
# `complete_checkout` is the one that can take money, and it is only callable at
# all because the server offers the safe path.
DRY_RUNNABLE: frozenset[str] = frozenset(
    {
        "apply_discount",
        "cancel_cart",
        "cancel_checkout",
        "complete_checkout",
        "create_cart",
        "create_checkout",
        "update_cart",
        "update_checkout",
    }
)

# Nothing currently. Kept so a new mutating tool without a dryRun has an obvious
# home rather than being forced into one of the two above.
UNSAFE: frozenset[str] = frozenset()

# Every UCP runtime tool rejects a request without this header. The SDK reads
# the profile URI out of it, fetches that document mid-request and validates it
# as a PLATFORM profile, so it has to be a real agent profile served by a host
# the instance allows — see UrlSafetyValidator in ucp-php-sdk.
#
# It used to be the shop's own `/.well-known/ucp`, as a stand-in. SDK v1
# (UCP 2026-08-25) ended that: it validates the fetched document against
# `profile.json#/$defs/platform_schema`, whose payment handlers require `spec`
# AND `schema`, while the business schema the shop publishes requires neither —
# and agentic-commerce deliberately omits `schema` on its offline handlers. So
# the shop's profile is a valid business profile and an invalid platform one,
# and every Store call answered 422 `profile_malformed`. The suite now publishes
# its own platform profile (`platform_profile`, `python -m ucp`) into the shop's
# `public/`, beside the media-upload probe, and points the header at that.
#
# Two gates sit behind the fetch, and both are lane config:
#
#   agentAllowlist  falls back to the sales-channel domains when unset, so it
#                   passes by default. `ucp:config:set --agent-allowlist=<host>`
#                   fixes it when an instance has set one.
#   plain http      allowed only for localhost/127.0.0.1/::1 and `.localhost`
#                   subdomains, AND only with profile-fetching development mode
#                   on. CI meets both (APP_URL is http://localhost:8000, and
#                   setup-lane sets the flag).
#
# Set UCP_PROFILE_URI when the shop is published somewhere the SERVER cannot
# reach. A shop published at `<shop>.localhost:8088` through a host proxy
# listens on :8000 inside its own container, so the published URI is
# connection-refused there. Point it at the port the container itself serves:
#
#   UCP_PROFILE_URI=http://localhost:8000/mcp-evals-ucp-agent.json
#
# CI needs none of this: APP_URL is http://localhost:8000, which is both the
# published URL and the one the server can reach.
AGENT_PROFILE_PATH = "/mcp-evals-ucp-agent.json"
AGENT_PROFILE_FILE = AGENT_PROFILE_PATH.lstrip("/")

# Every shopping capability the Store suite exercises, as (name, spec document,
# extends). The SDK negotiates on name, version and `extends`, so an agent that
# leaves one out gets `capabilities_incompatible` on that operation. Mirrors
# specShoppingCapabilities() in agentic-commerce's acceptance tests
# (tests/acceptance/fixtures/UcpAgentProfileHost.ts), proven against SDK v1.
SHOPPING_CAPABILITIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("dev.ucp.shopping.catalog.search", "catalog", ()),
    ("dev.ucp.shopping.catalog.lookup", "catalog", ()),
    ("dev.ucp.shopping.cart", "cart", ()),
    ("dev.ucp.shopping.checkout", "checkout", ()),
    ("dev.ucp.shopping.discount", "discount", ("dev.ucp.shopping.cart", "dev.ucp.shopping.checkout")),
    ("dev.ucp.shopping.fulfillment", "fulfillment", ("dev.ucp.shopping.checkout",)),
    ("dev.ucp.shopping.order", "order", ()),
)

# The handlers agentic-commerce advertises for Shopware's offline payment
# methods. The journey pays with one of them, so an agent without them has
# nothing to complete a checkout with.
OFFLINE_PAYMENT_HANDLERS: tuple[str, ...] = (
    "com.shopware.invoice",
    "com.shopware.prepayment",
    "com.shopware.cash_on_delivery",
)


def platform_profile(version: str) -> JsonObject:
    """The eval agent's UCP platform profile at protocol `version`.

    Valid against `profile.json#/$defs/platform_schema`: every capability and
    payment handler carries `version`, `spec` and `schema`. No `keys`, because
    no lane verifies signatures (`--signature-policy=off`), and `services` is
    empty, which the platform schema allows.
    """
    capabilities: JsonObject = {}
    for name, document, extends in SHOPPING_CAPABILITIES:
        entry: JsonObject = {
            "version": version,
            "spec": f"https://ucp.dev/specification/{document}/",
            "schema": f"https://ucp.dev/{version}/schemas/shopping/{document}.json",
        }
        if extends:
            entry["extends"] = list(extends)
        capabilities[name] = [entry]
    handlers: JsonObject = {
        handler: [
            {
                "id": handler,
                "version": version,
                "spec": f"https://developer.shopware.com/ucp/payment-handlers/{handler}",
                "schema": f"https://developer.shopware.com/ucp/schemas/payment-handlers/{handler}.json",
            }
        ]
        for handler in OFFLINE_PAYMENT_HANDLERS
    }
    return {"ucp": {"version": version, "services": {}, "capabilities": capabilities, "payment_handlers": handlers}}


def platform_profile_gaps(document: object) -> list[str]:
    """Where `document` falls short of a platform profile, by path. Empty when it does not.

    Not a schema validator: it checks the members the business schema leaves
    optional and the platform schema requires, which is how the shop's own
    `/.well-known/ucp` fails when it is sent as the agent's profile.
    """
    ucp_block = as_object(as_object(document).get("ucp"))
    if not ucp_block:
        return ["$.ucp is missing"]
    gaps: list[str] = []
    for section in ("capabilities", "payment_handlers"):
        for name, entries in as_object(ucp_block.get(section)).items():
            for index, entry in enumerate(as_list(entries)):
                missing = [key for key in ("version", "spec", "schema") if key not in as_object(entry)]
                if missing:
                    gaps.append(f"$.ucp.{section}.{name}.{index} lacks {', '.join(missing)}")
    return gaps


def shop_protocol_version(base_url: str) -> str:
    """The UCP version the shop publishes in its own `/.well-known/ucp`.

    The agent profile is written at the shop's version rather than a pinned one,
    so a lane on another plugin branch negotiates without an edit here.
    """
    import requests

    response = requests.get(f"{base_url.rstrip('/')}/.well-known/ucp", timeout=15)
    response.raise_for_status()
    version = as_object(as_object(cast(object, response.json())).get("ucp")).get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"{base_url}/.well-known/ucp names no ucp.version")
    return version


def publish_profile(public_dir: Path, version: str) -> Path:
    """Write the platform profile into the shop's document root, and return the file."""
    target = public_dir / AGENT_PROFILE_FILE
    target.write_text(json.dumps(platform_profile(version), indent=2) + "\n")
    return target


def profile_uri_for(base_url: str, profile_uri: str | None = None) -> str:
    """The profile URI the server is asked to fetch: explicit, `UCP_PROFILE_URI`, or the published file."""
    return profile_uri or os.environ.get("UCP_PROFILE_URI") or f"{base_url.rstrip('/')}{AGENT_PROFILE_PATH}"


def is_ucp_tool(name: str) -> bool:
    """Membership by name, because the catalogue no longer carries a prefix.

    Unknown names are not UCP. See the comment above READ_ONLY for why that is
    the safe default rather than a gap.
    """
    return name in all_classified()


def agent_header(base_url: str, profile_uri: str | None = None) -> str:
    """The UCP-Agent header value for a shop at `base_url`.

    The default derives the profile URI from `base_url`, which is THIS machine's
    address for the shop — and the SERVER is what fetches it, mid-request, over its
    own network. Those are the same host in CI, where the runner and the shop share
    `localhost:8000`, and different on any containerised or proxied lane: a shop
    published at `trunk.localhost:8088` reaches itself at `localhost:8000` and
    cannot resolve the published name at all.

    So the default is right where it is usually used and structurally wrong
    elsewhere, silently. `UCP_PROFILE_URI` is the override, and the failure now
    names itself — see the "could not be fetched" entry in eval/preflight.py's
    DIAGNOSES, which cost an afternoon to write.

    The value is an RFC 8941 dictionary with the one `profile` member. It used
    to lead with a bare `shopware-mcp-evals` token, which SDK 0.0.x's
    /profile="([^"]+)"/ tolerated and SDK v1's dictionary parser refuses with
    400 `invalid_profile_url`. The bare member satisfies both.
    """
    return f'profile="{profile_uri_for(base_url, profile_uri)}"'


def call_headers(tool: str) -> dict[str, str]:
    """Per-call headers for a UCP tool, empty for anything else.

    Mutating UCP operations are rejected outright when `idempotencyRequired` is
    on — which it is by default — so without this every dry run fails with
    "Idempotency key is required for mutating UCP requests" before the tool does
    any work. That reads like a tool-quality problem in the results and is not.

    A fresh key per call is deliberate. The key identifies one logical operation,
    and the server replays a completed response for a repeated one; reusing a key
    across fixtures would serve fixture A's answer to fixture B. Dry runs are
    also careful not to consume the key (see previewMutation in the plugin), so
    the two never collide.
    """
    if not is_ucp_tool(tool) or tool not in DRY_RUNNABLE | UNSAFE:
        return {}
    return {"Idempotency-Key": str(uuid.uuid4())}


def all_classified() -> frozenset[str]:
    return READ_ONLY | DRY_RUNNABLE | UNSAFE


# ---------------------------------------------------------------------------
# Lane lookups for the Store eval's placeholders
# ---------------------------------------------------------------------------
# Calls one UCP tool and returns the parsed result body, or {} when there is
# none to parse. Supplied by the caller: see the module docstring.
type ToolCall = Callable[[str, JsonObject], JsonObject]

# How many catalogue hits to try before giving up on finding one a cart takes.
PRODUCT_CANDIDATES = 10


def _data(body: JsonObject) -> JsonObject:
    """The answer inside a UCP result, or {} for a refusal.

    Every UCP tool wraps its answer as `{"success": true, "data": {...}}` and
    reports a refusal in-band as `success: false` with HTTP 200, so a refusal
    has to be read here rather than left to look like an empty answer.
    """
    if body.get("success") is False:
        return {}
    return as_object(body.get("data"))


def _line_items(product_id: str) -> list[object]:
    return [{"item": {"id": product_id}, "quantity": 1}]


def purchasable_product_id(call: ToolCall) -> str:
    """A product a cart on this sales channel accepts, or "".

    Searchable is not enough. The fixtures used to name a product the catalogue
    returns and a cart refuses ("not purchasable in this sales channel"), so
    the model built a correct create_cart and was graded `invalid_arguments`.
    Each candidate is therefore tried with a DRY-RUN create_cart, which writes
    nothing, and the first one it accepts is the answer.
    """
    found = _data(call("search_catalog", {"query": "", "limit": PRODUCT_CANDIDATES}))
    for row in as_list(found.get("products")):
        product_id = str(as_object(row).get("id") or "")
        if product_id and _data(
            call("create_cart", {"payload": {"line_items": _line_items(product_id)}, "dryRun": True})
        ):
            return product_id
    return ""


def seed_lane(call: ToolCall) -> dict[str, str]:
    """MUTATES: one real cart and one real checkout, as {cart_id, line_item_id, checkout_id}.

    Invented ids cost the Store suite five fixtures a night. update_cart and
    cancel_cart prompts named a cart that did not exist, so the model read it
    first, as an agent should, got "not found", and was graded for the read.
    And a dry-run complete_checkout on an invented checkout id answers
    "incomplete" rather than "not found", so those fixtures passed without the
    call proving anything.

    One cart, and its line item, so `{line_item_id}` names a line in the cart
    `{cart_id}` points at. Every UCP mutation the eval executes is a dry run
    (DRY_RUNNABLE), so fixtures that cancel this cart or checkout leave it in
    place for the ones running beside them.

    An id that could not be created comes back as "" and its fixtures are
    skipped by name.
    """
    product_id = purchasable_product_id(call)
    if not product_id:
        return {}
    lines = _line_items(product_id)
    cart = _data(call("create_cart", {"payload": {"line_items": lines}, "dryRun": False}))
    first_line = as_object(next(iter(as_list(cart.get("line_items"))), None))
    checkout = _data(call("create_checkout", {"payload": {"line_items": lines}, "dryRun": False}))
    return {
        "cart_id": str(cart.get("id") or ""),
        "line_item_id": str(first_line.get("id") or ""),
        "checkout_id": str(checkout.get("id") or ""),
    }


# ---------------------------------------------------------------------------
# Publishing the agent profile
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """Write the eval agent's platform profile into a shop's `public/` directory.

    The version comes from the shop's own `/.well-known/ucp` unless `--version`
    names one, so the profile follows whichever plugin branch the lane runs.
    """
    parser = argparse.ArgumentParser(
        prog="python -m ucp", description=main.__doc__.splitlines()[0] if main.__doc__ else None
    )
    parser.add_argument("--public-dir", type=Path, required=True, help="the shop's document root, e.g. shopware/public")
    parser.add_argument("--shop-url", help="where to read the shop's UCP version (default: SW_BASE_URL)")
    parser.add_argument("--version", help="UCP protocol version to publish at, instead of reading the shop's")
    args = parser.parse_args(argv)

    version = cast(str | None, args.version)
    if not version:
        shop_url = cast(str | None, args.shop_url) or os.environ.get("SW_BASE_URL", "")
        if not shop_url:
            parser.error("--shop-url or SW_BASE_URL is required to read the shop's UCP version")
        version = shop_protocol_version(shop_url)
    target = publish_profile(cast(Path, args.public_dir), version)
    print(f"Wrote the UCP agent profile (version {version}) to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
