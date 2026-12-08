#!/usr/bin/env python3
"""The UCP buyer journey, tested as one flow rather than thirteen tools.

Calling the UCP tools in isolation proves almost nothing. `cart-get` needs an id
that only `cart-create` can produce, `checkout-*` needs a checkout, `order-get`
needs a completed order — so a table of independent calls with invented ids
mostly measures how the server words "not found". That is very likely most of
what the Store suite has been reporting.

Dry-run does not rescue it either, and this is the part worth understanding: the
plugin runs each mutating call inside a transaction it always rolls back, so a
dry-run `cart-create` returns a plausible cart id belonging to a cart that no
longer exists. The next step then fails on a perfectly well-formed request. A
chained journey has to commit.

So it commits, and that is guarded: `--allow-mutations` is off by default and the
journey is skipped with a recorded reason when it is absent. This is the only
place the suite writes real state, and it must be impossible to point at a
developer's own shop by accident.

The flow runs twice, as a guest and as a logged-in customer (see Persona). Both
send byte-identical payloads, so where the two outcomes differ, the difference
is the server's and not the suite's. Both are refused the order read: on SDK v1
only a signed request from the platform that placed the order reads it, and
asserting that refusal is worth more than asserting a read, because it is the
half the specification has a MUST about (see ORDER_READ_REFUSAL).

What each step buys us:

  * every step's assertion is the next step's precondition, so a break is
    *located* rather than merely counted — a failure at `checkout-update` with
    `cart-create` green is a different bug report than both failing;
  * the ids are real, so "not found" becomes a genuine failure rather than the
    expected outcome it is today;
  * the argument shapes are exercised for real. Three of them are not guessable
    from the schema and were found by hand against a live lane — see PAYLOAD
    NOTES below.

PAYLOAD NOTES (measured, not documented anywhere the model can see):
  * line items are `{"item": {"id": …}, "quantity": n}`. A flat `{"id": …}` is
    rejected by the schema.
  * `checkout.update` requires the *whole* `line_items` array again — it is PUT,
    not PATCH. An agent told to "add a shipping address" will send only the
    address and fail every single time.
  * every tool takes its request as one object named after the resource
    (`catalog`, `cart`, `checkout`) next to `meta`, which mcp_client fills in
    (ucp.call_arguments). The id travels as `id` and never inside the object.
  * discount codes are not a tool of their own: `discounts.codes` on an
    update_cart replaces the codes the cart holds. A code the shop does not know
    still answers success, with a `discount_code_invalid` warning, so the step
    asserts the code is among `discounts.applied`.
  * `dryRun` defaults to false since SDK v1, so a call without it commits.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from eval.result_schema import JsonObject, as_list, as_object
from functional.reporting import Reporter
from mcp_client import Endpoint, mcp_call
from mcp_result import ToolError, read_result

# The ids each step contributes and the later steps consume, keyed by the names
# `needs` refers to. Distinct from functional.checks.Context — same shape, but
# this one is built by the journey itself rather than gathered up front.
type Context = JsonObject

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

# The id the journey gives its destination. Any string works; naming it after the
# suite keeps a stray checkout session identifiable in a dev shop.
DESTINATION_ID = "mcp-evals-destination"

DESTINATION_SHAPE = """Exactly one destination shape validates, and it needs an `id` and NO `name`.

The item is a `oneOf`. Branch 0, shipping_destination, is an allOf of
postal_address AND `{properties: {id}, required: [id]}` — so it needs an `id`.
Branch 1, retail_location, requires `id` AND `name`. Measured against the
installed validator (GeneratedSchemaValidator, checkout.update.request,
ucp-php-sdk 0.0.3):

    [<bare postal address>]         -> INVALID   no id, so neither branch matches
    [<address, no first/last name>] -> INVALID   same reason
    [{id, name, address}]           -> INVALID   matches BOTH branches
    [{id, name}]                    -> INVALID   matches BOTH branches
    [{id, ...postal address}]       -> VALID     branch 0 only

Adding `name` is what makes an object ambiguous, so the shape below carries an
`id` and never a `name`. An earlier reading of this called the oneOf
unsatisfiable and omitted `destinations` entirely, on the strength of the first
three rows — the fourth combination was never tried, and the plugin's
"Checkout session is missing fulfillment.shipping_address" looked like
confirmation. It was not: that message named a field which is not a property of
checkout.create, checkout.update or checkout.complete in any UCP version, and
the plugin has since been fixed to read the destination and to say so.
"""

# A promotion code to exercise the discount step. There is no reliable way to
# discover one from the Store API alone, and demo data differs per shop, so this
# is configuration rather than a guess — absent, the step skips with a reason
# instead of failing on a code that was never going to exist.
PROMO_CODE_ENV = "UCP_JOURNEY_PROMO_CODE"

# The id the journey gives its payment instrument. Like the destination's, any
# string works.
INSTRUMENT_ID = "mcp-evals-instrument"

# A step that takes longer than this is reported as slow. Not a failure on its
# own: it is the signal that separates "the server rejected us" from "the server
# went away and thought about it", which is the difference between a config
# problem and a hang.
SLOW_STEP_S = 5.0


@dataclass(frozen=True)
class Refusal:
    """A step whose *refusal* is the pass condition, and the shape it must take.

    `types/message_error.json` requires `code` and `severity` on every error, and
    those two are the whole assertion: they are what an agent branches on. The
    prose is not checked, because a server is free to reword it and a suite that
    pinned the wording would fail on an improvement.
    """

    code: str
    severity: str


@dataclass(frozen=True)
class Persona:
    """Who the journey is shopping as: a guest, or a customer logged in to the
    Store API, whose context token the endpoint sends as `sw-context-token`.

    Both send byte-identical requests, and since agentic-commerce on SDK v1 the
    login reaches neither the checkout nor the order, measured on a lane:

      * a cart and a checkout are each a Shopware cart under a context token the
        plugin generates, and `cart_id` on create_checkout takes only a UCP cart
        id it handed out. The customer's token there, which used to anchor the
        checkout to their session, answers `Cart "<token>" was not found`.
      * an order is served only to the platform that placed it, proven by a
        verified request signature (ShopwareOrderProvider), never by the
        Shopware session. See ORDER_READ_REFUSAL.

    The customer half still runs: it proves a logged-in session breaks nothing,
    and it is where the second order is placed (run_second_order).
    """

    name: str


GUEST = Persona("guest")

# What an order read must be refused with, for both personas, and why a refusal
# is the correct answer rather than a gap:
#
#   the order specification requires one — "the business MUST authenticate
#   requests to order data before returning a response" — and lets platform
#   credentials reach only the orders that platform originated. On SDK v1 the
#   plugin takes a verified RFC 9421 signature from the platform that completed
#   the checkout as that credential. This suite does not sign its requests (setup-lane
#   sets `--signature-policy=off`), so it proves nothing about who it is,
#   and the order must read as absent. The sales-channel key is shared and
#   semi-public: serving the order on its strength would let any key holder read
#   any order by id.
#
# So the suite asserts the refusal, and a *success* here is a finding: it means
# that oracle is open. `not_found` rather than a forbidden-shaped code for the
# same reason — "exists but not yours" and "does not exist" have to be
# indistinguishable. Reading an order back successfully needs the suite to sign
# its requests with a key its platform profile publishes.
ORDER_READ_REFUSAL = Refusal("not_found", "unrecoverable")

ORDER_GET = "get_order"


@dataclass(frozen=True)
class JourneyStep:
    """One hop in the flow.

    `needs` names context keys an earlier step must have produced. A step whose
    preconditions are missing is skipped with the reason naming what did not
    arrive, so one early break does not cascade into a wall of red that hides
    where it started.

    `refusal`, when set, inverts the verdict: the step passes only if the server
    refuses it in that shape.
    """

    tool: str
    detail: str
    args: Callable[[Context], JsonObject]
    capture: Callable[[JsonObject, Context], None] = field(default=lambda payload, ctx: None)
    # Why a successful answer is still a failure, or "". For the step whose
    # answer can be a success that did nothing (an unknown discount code).
    verify: Callable[[JsonObject, Context], str] = field(default=lambda payload, ctx: "")
    needs: tuple[str, ...] = ()
    commits: bool = False
    refusal: Refusal | None = None

    def missing(self, ctx: Context) -> str:
        return next((key for key in self.needs if not ctx.get(key)), "")


@dataclass(frozen=True)
class Outcome:
    """What one step's call produced.

    `error_body` is carried alongside the flattened `error` string because the
    refusal assertion is on `code` and `severity`, and flattening loses them.
    """

    elapsed: float
    error: str
    error_body: JsonObject
    payload: JsonObject


def _line_items(ctx: Context) -> list[JsonObject]:
    return [{"item": {"id": ctx["product_id"]}, "quantity": 1}]


def _line_item_ids(payload: JsonObject) -> list[str]:
    """The ids the server assigned to the checkout's line items.

    `id` is REQUIRED on a checkout response's line items (generated
    checkout.get.response, branch `dev.ucp.shopping.checkout`), so these are
    dependable rather than best-effort — which matters because
    `fulfillment.methods[].line_item_ids` is required and has to name real ones.
    """
    return [id for row in as_list(payload.get("line_items")) if (id := str(as_object(row).get("id", "")))]


def _fulfillment(ctx: Context) -> JsonObject:
    """The shipping destination, in the one place the schema puts it.

    `fulfillment.methods[].destinations[]` — not a top-level
    `fulfillment_address`, which is not a property of checkout.create/update at
    all. See DESTINATION_SHAPE for why the destination carries an `id` and no
    `name`; that is the only combination the oneOf accepts.

    `line_item_ids` is the one required field on a method, so this is built from
    the ids captured off checkout-create rather than invented.
    """
    return {
        "methods": [
            {
                "type": "shipping",
                "line_item_ids": as_list(ctx.get("line_item_ids")),
                "destinations": [{"id": DESTINATION_ID, **ADDRESS}],
                # Redundant with a single destination, but it is what an agent
                # offered several would send, so the plugin's selection path is
                # exercised rather than only its fallback to the first entry.
                "selected_destination_id": DESTINATION_ID,
            }
        ]
    }


def _cart_lines(ctx: Context, quantity: int) -> list[JsonObject]:
    return [{"item": {"id": ctx["product_id"]}, "quantity": quantity}]


def _payment_instrument(payload: JsonObject) -> JsonObject:
    """An instrument for the first payment handler the checkout advertises, or {}.

    complete_checkout places no order without `payment.instruments[]` naming a
    handler the business profile advertises, and which handlers that is depends
    on the sales channel's payment methods (one lane offers invoice, another only
    cash on delivery). The checkout response carries them under
    `ucp.payment_handlers`, so the journey pays the way an agent would: with what
    the checkout it holds says it accepts. The type is the handler's first
    `available_instruments` entry, which the offline handlers all declare.
    """
    for entries in as_object(as_object(payload.get("ucp")).get("payment_handlers")).values():
        handler = as_object(next(iter(as_list(entries)), None))
        if handler_id := str(handler.get("id", "")):
            kind = str(_first(handler, "available_instruments").get("type", "")) or handler_id
            return {"id": INSTRUMENT_ID, "handler_id": handler_id, "type": kind}
    return {}


def _discount_problem(payload: JsonObject, ctx: Context) -> str:
    """Why the code did not apply, or "" when it did.

    A code the shop does not know is not an error: the cart comes back with the
    code under `discounts.codes` and a `discount_code_invalid` warning. Only
    `discounts.applied` says the promotion took effect.
    """
    code = str(ctx.get("promo_code", ""))
    discounts = as_object(payload.get("discounts"))
    if any(str(as_object(row).get("code", "")).lower() == code.lower() for row in as_list(discounts.get("applied"))):
        return ""
    warnings = "; ".join(
        f"{as_object(m).get('code')}: {as_object(m).get('content')}" for m in as_list(payload.get("messages"))
    )
    return f"code {code} is not among discounts.applied" + (f" ({warnings})" if warnings else "")


def _first(payload: JsonObject, key: str) -> JsonObject:
    """The first element of a list-valued payload key, as a map, or {}.

    Stands in for `(payload.get(key) or [{}])[0]`, which cannot be typed: the
    value is `object` until something narrows it.
    """
    rows = as_list(payload.get(key))
    return as_object(rows[0]) if rows else {}


UCP_JOURNEY: tuple[JourneyStep, ...] = (
    JourneyStep(
        tool="search_catalog",
        detail="find a product to buy",
        args=lambda ctx: {"catalog": {"query": ctx.get("query", ""), "pagination": {"limit": 5}}},
        capture=lambda payload, ctx: ctx.update(
            product_id=str(_first(payload, "products").get("id", "")),
            product_title=str(_first(payload, "products").get("title", "")),
        ),
    ),
    JourneyStep(
        tool="lookup_catalog",
        detail="look the product up by id",
        args=lambda ctx: {"catalog": {"ids": [ctx["product_id"]]}},
        needs=("product_id",),
    ),
    JourneyStep(
        tool="get_product",
        detail="load the product with its variants",
        args=lambda ctx: {"catalog": {"id": ctx["product_id"]}},
        needs=("product_id",),
    ),
    JourneyStep(
        tool="create_cart",
        detail="open a cart with that product",
        args=lambda ctx: {"cart": {"line_items": _line_items(ctx)}, "dryRun": False},
        capture=lambda payload, ctx: ctx.update(cart_id=str(payload.get("id", ""))),
        needs=("product_id",),
        commits=True,
    ),
    JourneyStep(
        tool="update_cart",
        detail="change the quantity",
        # The cart id travels as the `id` argument and is not repeated inside
        # `cart`, as the tool's description says.
        args=lambda ctx: {"id": ctx["cart_id"], "cart": {"line_items": _cart_lines(ctx, 2)}, "dryRun": False},
        needs=("cart_id", "product_id"),
        commits=True,
    ),
    JourneyStep(
        tool="get_cart",
        detail="read the cart back",
        args=lambda ctx: {"id": ctx["cart_id"]},
        needs=("cart_id",),
    ),
    JourneyStep(
        tool="update_cart",
        detail="apply a promotion code",
        # line_items again, because update replaces them: without them the code
        # would land on an emptied cart.
        args=lambda ctx: {
            "id": ctx["cart_id"],
            "cart": {"line_items": _cart_lines(ctx, 2), "discounts": {"codes": [ctx["promo_code"]]}},
            "dryRun": False,
        },
        verify=_discount_problem,
        needs=("cart_id", "product_id", "promo_code"),
        commits=True,
    ),
    JourneyStep(
        tool="create_checkout",
        detail="start a checkout",
        # Line items, not the cart: a checkout converted from a cart (`cart_id`
        # with `line_items: []`) is tied to that cart, and a second create from it
        # answers with the completed checkout again, which run_second_order
        # would read as a replayed order.
        args=lambda ctx: {"checkout": {"line_items": _line_items(ctx)}, "dryRun": False},
        # The line-item ids come back here and nowhere else the journey looks, and
        # the next step needs them for fulfillment.methods[].line_item_ids. So do
        # the payment handlers completion has to name.
        capture=lambda payload, ctx: ctx.update(
            checkout_id=str(payload.get("id", "")),
            line_item_ids=_line_item_ids(payload),
            payment_instrument=_payment_instrument(payload),
        ),
        needs=("product_id",),
        commits=True,
    ),
    JourneyStep(
        tool="update_checkout",
        detail="add buyer and address",
        # line_items again: update is PUT, not PATCH. This is the last chance to
        # attach the buyer and the shipping destination: complete_checkout takes
        # only the payment.
        args=lambda ctx: {
            "id": ctx["checkout_id"],
            "checkout": {"line_items": _line_items(ctx), "buyer": BUYER, "fulfillment": _fulfillment(ctx)},
            "dryRun": False,
        },
        # line_item_ids is a precondition, not an optional extra: without it the
        # fulfillment block would be sent with an empty required field, and the
        # journey would fail on our own malformed request rather than on anything
        # the server did. Skipping names the missing piece instead.
        needs=("checkout_id", "product_id", "line_item_ids"),
        commits=True,
    ),
    JourneyStep(
        tool="complete_checkout",
        detail="place the order",
        # No dryRun: completion has none since SDK v1, and always commits.
        args=lambda ctx: {
            "id": ctx["checkout_id"],
            "checkout": {"payment": {"instruments": [ctx["payment_instrument"]]}},
        },
        capture=lambda payload, ctx: ctx.update(order_id=str(as_object(payload.get("order")).get("id", ""))),
        needs=("checkout_id", "payment_instrument"),
        commits=True,
    ),
    JourneyStep(
        tool=ORDER_GET,
        detail="read the placed order back",
        args=lambda ctx: {"id": ctx["order_id"]},
        needs=("order_id",),
        refusal=ORDER_READ_REFUSAL,
    ),
    JourneyStep(
        tool="cancel_cart",
        detail="cancel the cart",
        args=lambda ctx: {"id": ctx["cart_id"], "dryRun": False},
        needs=("cart_id",),
        commits=True,
    ),
)


# The steps a returning buyer repeats. Not the whole journey: the catalogue and the
# cart tools were already proven, and repeating them would only add duplicate records.
SECOND_ORDER_STEPS = (
    "create_checkout",
    "update_checkout",
    "complete_checkout",
)

SECOND_ORDER_CHECK = "a signed-in buyer can place a second order"


def run_second_order(rep: Reporter, session: str, endpoint: Endpoint, ctx: Context) -> None:
    """Order again on the session that just ordered — which is what buyers do.

    One order proves the checkout works once. This proves it is not a one-shot.
    Before SDK v1 it was not: the customer's context token anchored every
    checkout, completion retired it, and the second order was refused with
    `Completed checkout sessions cannot be updated` (agentic-commerce#163). On v1
    every create_checkout mints a checkout under a token of its own, so the
    second order needs nothing the agent does not hold, and a replayed order id
    is the failure left to catch: completion answering from the first order's
    record instead of placing a new one.

    Reported as a check rather than as tool assertions on purpose. A broken
    second order is a fault in the session lifecycle, not in any one tool, so
    failing a tool's health entry would suppress its fixtures and misname it.
    """
    first_order = str(ctx.get("order_id", ""))
    steps = [step for step in UCP_JOURNEY if step.tool in SECOND_ORDER_STEPS]

    for step in steps:
        if missing := step.missing(ctx):
            rep.check_fail(SECOND_ORDER_CHECK, f"precondition missing: {missing}")
            return

        outcome = _call(session, endpoint, step, ctx)
        if outcome.error:
            rep.check_fail(SECOND_ORDER_CHECK, f"{step.tool}: {outcome.error}")
            return

        step.capture(outcome.payload, ctx)

    second_order = str(ctx.get("order_id", ""))
    if not second_order or second_order == first_order:
        # A replayed order id is the same failure wearing a success: completion
        # answered from the first order's record instead of placing a new one.
        rep.check_fail(SECOND_ORDER_CHECK, f"the second checkout returned order {second_order or '<none>'} again")
        return

    rep.check_pass(f"{SECOND_ORDER_CHECK} ({second_order[:8]}… after {first_order[:8]}…)")


def _call(session: str, endpoint: Endpoint, step: JourneyStep, ctx: Context) -> Outcome:
    """Run one step."""
    started = time.monotonic()
    response = mcp_call(session, step.tool, step.args(ctx), endpoint=endpoint)
    elapsed = time.monotonic() - started
    result = read_result(response)
    if result.error:
        return Outcome(elapsed, result.failure, _error_body(result.error), {})
    if result.payload is None:
        return Outcome(elapsed, "response was not readable JSON", {}, {})
    return Outcome(elapsed, "", {}, as_object(result.envelope.get("data")))


def _error_body(error: ToolError) -> JsonObject:
    """The tool's `error` object, for the fields `describe()` flattens away
    (`severity`, and `type` as its own field).

    A business outcome (an unknown order, say) carries its severity on the UCP
    message, not beside the code: the plugin hands over the whole UCP response
    as `details.response`, and the first message is the one the code came from.
    """
    body: JsonObject = {**error.details, "message": error.message}
    if error.code is not None:
        body["code"] = error.code
    if "severity" not in body:
        message = _first(as_object(error.details.get("response")), "messages")
        if severity := message.get("severity"):
            body["severity"] = severity
    return body


def _report_refusal(rep: Reporter, step: JourneyStep, outcome: Outcome, label: str) -> None:
    """Grade a step whose refusal is the pass condition."""
    expected = step.refusal
    if expected is None:  # pragma: no cover - only called when it is set
        return

    if not outcome.error:
        rep.tool_fail(
            step.tool,
            label,
            f"the request succeeded; a {expected.code} refusal is required here, and serving it "
            f"on a shared sales-channel key makes every order readable by id",
        )
        return

    code = str(outcome.error_body.get("code", ""))
    severity = str(outcome.error_body.get("severity", ""))
    if (code, severity) != (expected.code, expected.severity):
        rep.tool_fail(
            step.tool,
            label,
            f"refused as {code or '<no code>'}/{severity or '<no severity>'}, expected "
            f"{expected.code}/{expected.severity}: {outcome.error}",
        )
        return

    rep.tool_pass(step.tool, label, f"refused as required: {code}/{severity} [{outcome.elapsed:.1f}s]")


def run_ucp_journey(
    rep: Reporter,
    session: str,
    endpoint: Endpoint,
    allow_mutations: bool = False,
    query: str = "",
    persona: Persona = GUEST,
) -> Context:
    """Walk the buyer journey. Returns the context gathered along the way.

    Every step commits, so the whole journey is gated on `allow_mutations`. It is
    reported as skipped rather than silently omitted: a suite that quietly does
    less than it claims is worse than one that fails.
    """
    if not allow_mutations:
        for step in UCP_JOURNEY:
            rep.tool_skip(
                step.tool,
                f"{step.tool} ({persona.name}: {step.detail})",
                "journey needs --allow-mutations: it places a real order",
            )
        return {}

    ctx: Context = {"query": query}
    if code := os.environ.get(PROMO_CODE_ENV, ""):
        ctx["promo_code"] = code

    for step in UCP_JOURNEY:
        label = f"{step.tool} ({persona.name}: {step.detail})"
        if missing := step.missing(ctx):
            # Name the precondition, not the symptom. "needs cart_id" points at
            # the step that should have produced it; "not found" does not.
            rep.tool_skip(step.tool, label, f"precondition missing: {missing}")
            continue

        outcome = _call(session, endpoint, step, ctx)
        if step.refusal is not None:
            _report_refusal(rep, step, outcome, label)
            continue

        if outcome.error:
            rep.tool_fail(step.tool, label, f"{outcome.error} [{outcome.elapsed:.1f}s]")
            continue
        if problem := step.verify(outcome.payload, ctx):
            rep.tool_fail(step.tool, label, f"{problem} [{outcome.elapsed:.1f}s]")
            continue

        step.capture(outcome.payload, ctx)
        note = f"{outcome.elapsed:.1f}s"
        if outcome.elapsed > SLOW_STEP_S:
            note += " — slow"
        rep.tool_pass(step.tool, label, note)

    return ctx
