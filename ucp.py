#!/usr/bin/env python3
"""Everything specific to the agentic-commerce (UCP) plugin, in one place.

UCP is an optional plugin — `shopware/agentic-commerce`, checked out only when
the Store suite runs — and it may not be here forever. Keeping its specifics
scattered through mcp_client, toolclass and the runner would make removing it an
archaeology exercise, so it lives here instead. To drop UCP entirely: delete
this module and `ucp_signing.py`, the `ucp.*` imports in `toolclass.py` and `mcp_client.py`, the UCP
fixtures in `eval/fixtures_store.yaml`, and the `UCP_TOOLS` entry in
`ownership.py`. Nothing else knows about it.

What is deliberately NOT here: `shopware-store-api-context`. Despite riding the
same endpoint, that tool is Shopware core (see the `shopware-store-api-` prefix
in ownership.py), so it survives the plugin's removal and is classified with the
rest of core.

The two things this module carries are the ones a caller cannot guess:

  * the execution classification, read off the live catalogue rather than
    inferred from names, and
  * the `UCP-Agent` header and the `meta` argument (`call_arguments`), without
    which every runtime tool rejects the call, and the platform profile both
    point at (`python -m ucp --public-dir ...` publishes it into the shop's
    document root).

It also carries the lane lookups the Store eval's `{placeholder}`s resolve
through (`purchasable_product_id`, `seed_lane`), because they are UCP calls.
They take the tool call as a parameter rather than importing `mcp_client`,
which imports this module. `eval/runner.py` wires them in, so dropping UCP also
means deleting its `STORE_*_RESOLVERS` and the `_ucp_*` helpers beside them.
"""

import argparse
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

import env_file
import ucp_signing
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
# safe direction: it gets no `meta` and no execution class, so the
# functional runner refuses to call it rather than calling it blind.
#
# `shopware-store-api-context` is excluded on purpose — see the module docstring.

# Reads. Safe to call for real.
READ_ONLY: frozenset[str] = frozenset(
    {
        "get_cart",
        "get_checkout",
        "get_order",
        "get_product",
        "lookup_catalog",
        "search_catalog",
    }
)

# Mutating, but the plugin declares `dryRun` on each, so they can be executed
# safely. Taken from the live catalogue. Since SDK v1 the binding's default is
# `dryRun: false`, which COMMITS: toolclass.prepare_call forces it on for every
# model-issued call, so the default never reaches the server from the eval.
#
# There is no `apply_discount` any more. UCP 2026-08-25 applies codes as
# `discounts: {"codes": [...]}` on the cart or checkout body, so a discount is an
# update_cart or update_checkout like any other change.
DRY_RUNNABLE: frozenset[str] = frozenset(
    {
        "cancel_cart",
        "cancel_checkout",
        "create_cart",
        "create_checkout",
        "update_cart",
        "update_checkout",
    }
)

# `complete_checkout` places the order and takes payment, and since agentic-commerce
# on SDK v1 it has no dryRun: Shopware's payment and order flows have outbound
# effects a rolled-back transaction cannot recall (the plugin's
# docs/mcp-dry-run.md). So the eval grades it on selection alone and never calls
# it. The buyer journey still completes a checkout, behind --allow-mutations.
UNSAFE: frozenset[str] = frozenset({"complete_checkout"})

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


def platform_profile(version: str, keys: list[JsonObject] | None = None) -> JsonObject:
    """The eval agent's UCP platform profile at protocol `version`.

    Valid against `profile.json#/$defs/platform_schema`: every capability and
    payment handler carries `version`, `spec` and `schema`, and `services` is
    empty, which the platform schema allows. `keys` are the public JWKs the
    server verifies the suite's request signatures against (ucp_signing); the
    member is left out when there are none.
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
    profile: JsonObject = {
        "ucp": {"version": version, "services": {}, "capabilities": capabilities, "payment_handlers": handlers}
    }
    if keys:
        profile["keys"] = list(keys)
    return profile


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


def publish_profile(public_dir: Path, version: str, keys: list[JsonObject] | None = None) -> Path:
    """Write the platform profile into the shop's document root, and return the file."""
    target = public_dir / AGENT_PROFILE_FILE
    target.write_text(json.dumps(platform_profile(version, keys), indent=2) + "\n")
    return target


# The query member that names the signing key on the profile URI.
KEY_QUERY = "kid"


def profile_uri_for(base_url: str, profile_uri: str | None = None) -> str:
    """The profile URI the server is asked to fetch: explicit, `UCP_PROFILE_URI`, or the published file.

    With a signing key, the URI also carries `?kid=<thumbprint>`. The server caches
    a fetched profile by URI (`ucp_platform_profile_cache`, for the ceiling of 600 s
    when, like a static file, it sends no Cache-Control), so a key regenerated
    under an unchanged URI would be verified against the cached old one, and every
    signature would read as invalid until the entry expired. A URI that names the
    key is a cache entry of its own the moment the key changes. The file server
    ignores the query, so the document is the same one.

    The URI is also who the platform is: the order remembers `sha256(URI)` and only
    serves a read signed under that URI. So a new key is a new platform, and orders
    placed under the old one stop reading back; `python -m ucp` reuses the key
    rather than replacing it for that reason.
    """
    base = profile_uri or os.environ.get("UCP_PROFILE_URI") or f"{base_url.rstrip('/')}{AGENT_PROFILE_PATH}"
    key = ucp_signing.load_key()
    if key is None:
        return base
    return f"{base}{'&' if '?' in base else '?'}{KEY_QUERY}={ucp_signing.thumbprint(key)}"


def signed_headers(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> dict[str, str] | None:
    """`headers` with an RFC 9421 signature, or None when this request is not signed.

    Signed: every request that carries a `UCP-Agent` header, when there is a key.
    That is every Store request, not only the order read, because the signature is
    what proves the agent is the platform its profile names. Unsigned without a
    key, which the shop accepts under signaturePolicy `off` or `log`. See
    ucp_signing for what the verifier requires.
    """
    if not any(name.lower() == "ucp-agent" for name in headers):
        return None
    key = ucp_signing.load_key()
    if key is None:
        return None
    return ucp_signing.sign(key, method, url, headers, body)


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


# The argument every UCP tool takes since SDK v1, and its two members. The UCP MCP
# binding (`mcp.openrpc.json`) carries what REST sends as the `UCP-Agent` and
# `Idempotency-Key` headers inside the call, as `meta`.
META_ARGUMENT = "meta"
META_AGENT = "ucp-agent"
META_IDEMPOTENCY_KEY = "idempotency-key"

_PROFILE_MEMBER = re.compile(r'profile="([^"]+)"')


def profile_from_header(header: str | None) -> str:
    """The profile URI out of an `agent_header()` value, or "" when there is none."""
    found = _PROFILE_MEMBER.search(header or "")
    return found.group(1) if found else ""


def call_arguments(tool: str, arguments: JsonObject, agent: str | None) -> JsonObject:
    """`arguments` with the UCP `meta` a client fills in, for a UCP tool; untouched otherwise.

    `meta` is required on every UCP tool, and nothing in it is the model's to
    choose: `ucp-agent.profile` names the agent's platform profile, which only the
    client knows (`agent` is the `UCP-Agent` header the endpoint already sends),
    and the idempotency key identifies one logical operation. A real MCP host
    fills both, so the suite does too, for model-issued and functional calls
    alike (mcp_client.mcp_call is the one place this runs).

    The merge: the client's two members overwrite whatever the caller put there,
    and any other member the caller sent is kept. A model has no way to know the
    profile URL and invents one; obeying it would charge the model for the
    harness's job. The key is overwritten for the reason `uuid4()` is fresh per
    call: the server replays a stored answer for a repeated key and refuses a
    different call under it (`idempotency_conflict`), so a key a model reused
    across fixtures would serve fixture A's answer to fixture B. A dry run spends
    its key too (UcpMcpToolContext), so the commit after one gets its own.

    Only mutating tools get a key. Reads take none, and complete_checkout, the one
    tool whose binding requires it, is in UNSAFE and therefore covered.
    """
    if not is_ucp_tool(tool):
        return arguments
    meta: JsonObject = dict(as_object(arguments.get(META_ARGUMENT)))
    if profile := profile_from_header(agent):
        meta[META_AGENT] = {"profile": profile}
    if tool in DRY_RUNNABLE | UNSAFE:
        meta[META_IDEMPOTENCY_KEY] = str(uuid.uuid4())
    return {**arguments, META_ARGUMENT: meta}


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

# A buyer who is obviously synthetic, so a leftover order in a dev shop is
# identifiable at a glance rather than looking like a real customer.
BUYER = {"email": "mcp-evals@example.invalid", "first_name": "MCP", "last_name": "Evals"}
# UCP postal-address field names, which are schema.org's and not Shopware's.
# Checked against the generated 2026-04-08 schema: the address object accepts
# street_address, extended_address, address_locality, address_region,
# postal_code, address_country, first_name, last_name and phone_number — so the
# `line_one` / `city` / `country` / `name` spelling this used to carry matched
# nothing and was silently dropped.
ADDRESS = {
    "street_address": "Evaluation Street 1",
    "address_locality": "Berlin",
    "postal_code": "10115",
    "address_country": "DE",
    "first_name": "MCP",
    "last_name": "Evals",
}

# The id the journey and the seeded checkout give their destination. Any string works; naming it after the
# suite keeps a stray checkout session identifiable in a dev shop.
DESTINATION_ID = "mcp-evals-destination"


def shipping_fulfillment(line_item_ids: list[object]) -> JsonObject:
    """The shipping destination, in the one place the schema puts it.

    `fulfillment.methods[].destinations[]`, with an `id` and no `name` (see
    functional/journeys.py DESTINATION_SHAPE for the measured table).
    `line_item_ids` is the one required field on a method, so it has to name the
    ids the server assigned on checkout creation.
    """
    return {
        "methods": [
            {
                "type": "shipping",
                "line_item_ids": line_item_ids,
                "destinations": [{"id": DESTINATION_ID, **ADDRESS}],
                # Redundant with a single destination, but it is what an agent
                # offered several would send, so the plugin's selection path is
                # exercised rather than only its fallback to the first entry.
                "selected_destination_id": DESTINATION_ID,
            }
        ]
    }


def _data(body: JsonObject) -> JsonObject:
    """The answer inside a UCP result, or {} for a refusal.

    Every UCP tool wraps its answer as `{"success": true, "data": {...}}` and
    reports a refusal in-band as `success: false` with HTTP 200, so a refusal
    has to be read here rather than left to look like an empty answer.
    """
    if body.get("success") is False:
        return {}
    return as_object(body.get("data"))


def _line_items(*product_ids: str) -> list[object]:
    return [{"item": {"id": product_id}, "quantity": 1} for product_id in product_ids]


def purchasable_product_id(call: ToolCall) -> str:
    """A product a cart on this sales channel accepts, or ""."""
    return next(iter(purchasable_product_ids(call, want=1)), "")


def purchasable_product_ids(call: ToolCall, want: int) -> list[str]:
    """Up to `want` products a cart on this sales channel accepts, in catalogue order.

    Searchable is not enough. The fixtures used to name a product the catalogue
    returns and a cart refuses ("not purchasable in this sales channel"), so
    the model built a correct create_cart and was graded `invalid_arguments`.
    Each candidate is therefore tried with a DRY-RUN create_cart, which writes
    nothing, and the first one it accepts is the answer.
    """
    found = _data(call("search_catalog", {"catalog": {"query": "", "pagination": {"limit": PRODUCT_CANDIDATES}}}))
    accepted: list[str] = []
    for row in as_list(found.get("products")):
        if len(accepted) >= want:
            break
        product_id = str(as_object(row).get("id") or "")
        if product_id and _data(call("create_cart", {"cart": {"line_items": _line_items(product_id)}, "dryRun": True})):
            accepted.append(product_id)
    return accepted


def seed_lane(call: ToolCall) -> dict[str, str]:
    """MUTATES: one real cart and one real checkout, as {cart_id, line_item_id, checkout_id}.

    Invented ids cost the Store suite five fixtures a night. update_cart and
    cancel_cart prompts named a cart that did not exist, so the model read it
    first, as an agent should, got "not found", and was graded for the read.
    And complete_checkout fixtures named a checkout that did not exist, which
    graded the model on an id it could not have used.

    The checkout carries a buyer and a shipping address (`_make_ready`), so it
    is `ready_for_complete` when a complete_checkout fixture reads it.

    One cart with two lines, and `{line_item_id}` names the first, so it is a
    line in the cart `{cart_id}` points at. Two, because removing the only line
    leaves an empty cart, which update_cart refuses ("A cart needs at least one
    line item", as a bare internal error): a correct "take this line out" was
    graded as a failed call. A channel with one purchasable product still gets
    a one-line cart. Every UCP mutation the eval executes is a dry run
    (DRY_RUNNABLE), and complete_checkout is never executed (UNSAFE), so
    fixtures that cancel or complete this cart or checkout leave it in place
    for the ones running beside them.

    An id that could not be created comes back as "" and its fixtures are
    skipped by name.
    """
    product_ids = purchasable_product_ids(call, want=2)
    if not product_ids:
        return {}
    cart = _data(call("create_cart", {"cart": {"line_items": _line_items(*product_ids)}, "dryRun": False}))
    first_line = as_object(next(iter(as_list(cart.get("line_items"))), None))
    checkout_lines = _line_items(product_ids[0])
    checkout = _data(call("create_checkout", {"checkout": {"line_items": checkout_lines}, "dryRun": False}))
    checkout_id = str(checkout.get("id") or "")
    if checkout_id:
        _make_ready(call, checkout_id, checkout_lines, checkout)
    return {
        "cart_id": str(cart.get("id") or ""),
        "line_item_id": str(first_line.get("id") or ""),
        "checkout_id": checkout_id,
    }


READY = "ready_for_complete"


def _make_ready(call: ToolCall, checkout_id: str, lines: list[object], created: JsonObject) -> None:
    """MUTATES: attach the buyer and the shipping address, so the checkout is `ready_for_complete`.

    complete_checkout's description says there is no dry run, to read the
    checkout first and complete it only when it is ready_for_complete. A checkout
    created from line items alone is `incomplete` (the plugin's readiness wants
    `buyer.email` and a destination), so the model read it, saw `incomplete` and
    stopped, as told, and all three complete_checkout fixtures failed a correct
    agent. The checkout stays usable by the other fixtures either way, so a
    refusal here is a warning naming the cause, not a reason to drop the id.

    Update, not create: `fulfillment.methods[].line_item_ids` must name the ids
    the server assigned, which only the create response carries.
    """
    line_item_ids: list[object] = [
        line_id for row in as_list(created.get("line_items")) if (line_id := str(as_object(row).get("id") or ""))
    ]
    checkout = {"line_items": lines, "buyer": BUYER, "fulfillment": shipping_fulfillment(line_item_ids)}
    body = call("update_checkout", {"id": checkout_id, "checkout": checkout, "dryRun": False})
    status = str(_data(body).get("status") or "")
    if status == READY:
        return
    reasons = "; ".join(
        f"{as_object(m).get('path') or as_object(m).get('code')}: {as_object(m).get('content')}"
        for m in as_list(_data(body).get("messages"))
    ) or str(as_object(body.get("error")).get("message") or "the update was refused")
    print(
        f"::warning::the seeded checkout {checkout_id} is {status or 'not updated'}, not {READY} ({reasons}); "
        "the complete_checkout fixtures will read it and stop"
    )


# ---------------------------------------------------------------------------
# Publishing the agent profile
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """Write the eval agent's platform profile into a shop's `public/` directory.

    The version comes from the shop's own `/.well-known/ucp` unless `--version`
    names one, so the profile follows whichever plugin branch the lane runs. The
    signing key is read from `UCP_SIGNING_KEY_FILE` (or `--signing-key`), created
    there if absent and reused otherwise, and its public half is published in
    `keys`. `--unsigned` publishes no key and leaves the key file alone.
    """
    parser = argparse.ArgumentParser(
        prog="python -m ucp", description=main.__doc__.splitlines()[0] if main.__doc__ else None
    )
    parser.add_argument("--public-dir", type=Path, required=True, help="the shop's document root, e.g. shopware/public")
    parser.add_argument("--shop-url", help="where to read the shop's UCP version (default: SW_BASE_URL)")
    parser.add_argument("--version", help="UCP protocol version to publish at, instead of reading the shop's")
    parser.add_argument(
        "--signing-key",
        type=Path,
        help=f"private key file (default: ${ucp_signing.KEY_FILE_ENV} or {ucp_signing.DEFAULT_KEY_FILE.name})",
    )
    parser.add_argument("--unsigned", action="store_true", help="publish no signing key")
    args = parser.parse_args(argv)

    # The runners get `.env` by importing mcp_client; this entry point does not,
    # so without this an SW_BASE_URL or UCP_SIGNING_KEY_FILE kept there is
    # ignored, and the profile could publish another key than the one the
    # runners sign with.
    env_file.load_env()

    version = cast(str | None, args.version)
    if not version:
        shop_url = cast(str | None, args.shop_url) or os.environ.get("SW_BASE_URL", "")
        if not shop_url:
            parser.error("--shop-url or SW_BASE_URL is required to read the shop's UCP version")
        version = shop_protocol_version(shop_url)
    keys: list[JsonObject] = []
    if not cast(bool, args.unsigned):
        key_path = cast(Path | None, args.signing_key) or ucp_signing.key_file()
        key, created = ucp_signing.ensure_key(key_path)
        keys.append(ucp_signing.public_jwk(key))
        print(f"{'Created' if created else 'Reused'} the signing key {key_path} (kid {ucp_signing.thumbprint(key)})")
    target = publish_profile(cast(Path, args.public_dir), version, keys)
    print(f"Wrote the UCP agent profile (version {version}) to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
