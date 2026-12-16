"""The Store eval's lane lookups: real ids off the UCP tools, offline.

Each test hands `ucp` a fake ToolCall that answers the way the plugin does —
`{"success": true, "data": {...}}`, and a refusal in-band as `success: false` —
so what is under test is how the answers are read, not the server.
"""

from collections.abc import Callable, Iterator
from typing import cast

import pytest

import ucp
from eval import runner as E
from eval.result_schema import Fixture, JsonObject, McpResponse, as_list, as_object
from mcp_client import Endpoint, store_endpoint
from tests.stubs import const, reads_text

UNPURCHASABLE = "p-not-in-channel"
EMPTY_RESPONSE: McpResponse = {}


def ok(data: JsonObject) -> JsonObject:
    return {"success": True, "data": data}


REFUSED: JsonObject = {"success": False, "error": {"code": "validation", "message": "could not be added"}}


def checkout_after_update(body: JsonObject) -> JsonObject:
    """The plugin's readiness rule (ShopwareCheckoutMapper::readiness): a buyer
    email and a shipping destination, or `incomplete` naming what is missing."""
    missing: list[JsonObject] = []
    if not as_object(body.get("buyer")).get("email"):
        missing.append({"type": "error", "code": "field_required", "path": "$.buyer.email", "content": "email"})
    methods = as_list(as_object(body.get("fulfillment")).get("methods"))
    if not any(as_list(as_object(m).get("destinations")) for m in methods):
        missing.append(
            {
                "type": "error",
                "code": "field_required",
                "path": "$.fulfillment.methods[0].destinations",
                "content": "address",
            }
        )
    return {"id": "co-1", "status": "incomplete" if missing else "ready_for_complete", "messages": missing}


class FakeUcp:
    """Answers like the plugin and records every call it was given."""

    def __init__(self, products: list[str]) -> None:
        self.products: list[str] = products
        self.calls: list[tuple[str, JsonObject]] = []

    def __call__(self, tool: str, arguments: JsonObject) -> JsonObject:
        self.calls.append((tool, arguments))
        if tool == "search_catalog":
            assert "query" in as_object(arguments.get("catalog")), "SDK v1 takes the search as `catalog`"
            return ok({"products": [{"id": p} for p in self.products]})
        # The body is named after the resource since SDK v1; `payload` is gone.
        body = as_object(arguments.get("cart" if tool == "create_cart" else "checkout"))
        products = [str(as_object(as_object(line).get("item")).get("id")) for line in as_list(body.get("line_items"))]
        if UNPURCHASABLE in products:
            return REFUSED
        if tool == "create_cart":
            return ok({"id": "cart-1", "line_items": [{"id": f"li_{product}"} for product in products]})
        if tool == "create_checkout":
            return ok({"id": "co-1", "status": "incomplete", "line_items": [{"id": f"li_{p}"} for p in products]})
        if tool == "update_checkout":
            return ok(checkout_after_update(body))
        raise AssertionError(f"unexpected tool {tool}")

    def committed(self) -> list[str]:
        return [tool for tool, args in self.calls if args.get("dryRun") is False]


def test_the_first_product_a_cart_accepts_is_chosen_not_the_first_one_found() -> None:
    """The bug this closes: the fixtures named a searchable product a cart
    refused, and a correct create_cart was graded invalid_arguments."""
    fake = FakeUcp([UNPURCHASABLE, "p-ok"])

    assert ucp.purchasable_product_id(fake) == "p-ok"
    assert fake.committed() == [], "finding the product must not write to the shop"


def test_no_purchasable_product_resolves_to_nothing() -> None:
    assert ucp.purchasable_product_id(FakeUcp([UNPURCHASABLE])) == ""
    assert ucp.purchasable_product_id(FakeUcp([])) == ""


def test_a_refused_search_resolves_to_nothing() -> None:
    assert ucp.purchasable_product_id(const(REFUSED)) == ""


def test_the_seeded_cart_has_two_lines_so_removing_one_leaves_a_cart() -> None:
    """update_cart refuses an empty cart, so with one line a correct "take this
    line out" could only fail."""
    fake = FakeUcp([UNPURCHASABLE, "p-a", "p-b", "p-c"])

    assert ucp.seed_lane(fake) == {"cart_id": "cart-1", "line_item_id": "li_p-a", "checkout_id": "co-1"}
    cart = [args for tool, args in fake.calls if tool == "create_cart" and args.get("dryRun") is False]
    assert len(as_list(as_object(cart[0].get("cart")).get("line_items"))) == 2
    probes = [tool for tool, args in fake.calls if args.get("dryRun") is True]
    assert probes == ["create_cart"] * 3, "probing stops once two products are accepted"


def test_seeding_creates_one_cart_and_one_checkout_and_names_the_carts_own_line() -> None:
    fake = FakeUcp(["p-ok"])

    assert ucp.seed_lane(fake) == {"cart_id": "cart-1", "line_item_id": "li_p-ok", "checkout_id": "co-1"}
    assert fake.committed() == ["create_cart", "create_checkout", "update_checkout"]


def test_the_seeded_checkout_is_made_ready_for_complete(capsys: pytest.CaptureFixture[str]) -> None:
    """complete_checkout tells the model to complete only a ready_for_complete
    checkout. A bare one is `incomplete`, so a correct agent read it and stopped,
    and all three complete_checkout fixtures failed."""
    fake = FakeUcp(["p-ok"])

    ucp.seed_lane(fake)

    update = next(args for tool, args in fake.calls if tool == "update_checkout")
    assert update["id"] == "co-1"
    checkout = as_object(update.get("checkout"))
    assert as_object(checkout.get("buyer")).get("email") == ucp.BUYER["email"]
    method = as_object(as_list(as_object(checkout.get("fulfillment")).get("methods"))[0])
    assert method.get("line_item_ids") == ["li_p-ok"], "must name the ids the create response assigned"
    assert as_object(as_list(method.get("destinations"))[0]).get("id") == ucp.DESTINATION_ID
    assert "::warning::" not in capsys.readouterr().out


def test_a_checkout_left_incomplete_keeps_its_id_and_warns_what_is_missing(capsys: pytest.CaptureFixture[str]) -> None:
    def no_address(tool: str, arguments: JsonObject) -> JsonObject:
        if tool == "update_checkout":
            return ok(checkout_after_update({"buyer": ucp.BUYER}))
        return FakeUcp(["p-ok"])(tool, arguments)

    assert ucp.seed_lane(no_address)["checkout_id"] == "co-1"
    out = capsys.readouterr().out
    assert "::warning::the seeded checkout co-1 is incomplete" in out
    assert "$.fulfillment.methods[0].destinations" in out


def test_a_refused_update_warns_with_the_refusal(capsys: pytest.CaptureFixture[str]) -> None:
    def refuse_update(tool: str, arguments: JsonObject) -> JsonObject:
        return REFUSED if tool == "update_checkout" else FakeUcp(["p-ok"])(tool, arguments)

    assert ucp.seed_lane(refuse_update)["checkout_id"] == "co-1"
    assert "is not updated, not ready_for_complete (could not be added)" in capsys.readouterr().out


def test_seeding_without_a_purchasable_product_creates_nothing() -> None:
    fake = FakeUcp([UNPURCHASABLE])

    assert ucp.seed_lane(fake) == {}
    assert fake.committed() == []


def test_a_refused_creation_leaves_its_ids_empty_so_their_fixtures_skip() -> None:
    def refuse_checkout(tool: str, arguments: JsonObject) -> JsonObject:
        return REFUSED if tool == "create_checkout" else FakeUcp(["p-ok"])(tool, arguments)

    assert ucp.seed_lane(refuse_checkout) == {"cart_id": "cart-1", "line_item_id": "li_p-ok", "checkout_id": ""}


# ---------------------------------------------------------------------------
# runner wiring
# ---------------------------------------------------------------------------
STORE: Endpoint = store_endpoint(access_key="k", context_token="t")


def fx(fid: str, prompt: str) -> Fixture:
    base: JsonObject = {"id": fid, "prompt": prompt}
    return cast(Fixture, cast(object, base))


def replies(*texts: str) -> Callable[[McpResponse], str]:
    """The text of each successive reply: the next of `texts`."""
    it: Iterator[str] = iter(texts)

    def stub(_resp: McpResponse) -> str:
        return next(it)

    return stub


def test_the_store_endpoint_resolves_through_ucp_not_the_admin_tools() -> None:
    """The admin resolvers call entity-search, which the Store endpoint does not
    have, so on store they would fail and skip every fixture that used them."""
    assert E._resolvers_for(STORE) == (E.STORE_PLACEHOLDER_RESOLVERS, E.STORE_SEEDING_RESOLVERS)
    assert E._resolvers_for(E.ADMIN) == (E.PLACEHOLDER_RESOLVERS, E.SEEDING_RESOLVERS)


def test_store_placeholders_are_known_so_an_unresolved_one_skips_its_fixture() -> None:
    assert {"product_id", "cart_id", "line_item_id", "checkout_id"} <= E.KNOWN_PLACEHOLDERS


def test_store_seeding_waits_for_seed_lane(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(E.STORE_PLACEHOLDER_RESOLVERS, "product_id", const("p-ok"))
    fixtures = [fx("a", "cart {cart_id}"), fx("b", "product {product_id}")]

    subs = E.resolve_lane_substitutions(fixtures, endpoint=STORE, seed_lane=False)

    assert subs == {"product_id": "p-ok"}
    assert "Lane seeding off (--seed-lane): cart_id" in capsys.readouterr().out


def test_the_runner_reads_the_ucp_answer_off_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    sessions: list[Endpoint] = []

    def init(endpoint: Endpoint | None = None) -> tuple[str, str]:
        assert endpoint is not None
        sessions.append(endpoint)
        return "sid", ""

    monkeypatch.setattr(E, "mcp_init", init)
    monkeypatch.setattr(E, "mcp_call", const(EMPTY_RESPONSE))
    monkeypatch.setattr(
        E,
        "read_result",
        reads_text(
            replies(
                '{"success": true, "data": {"products": [{"id": "p-ok"}]}}', '{"success": true, "data": {"id": "c"}}'
            )
        ),
    )

    assert E._ucp_product_id(STORE) == "p-ok"
    assert sessions == [STORE]


def test_an_unreadable_ucp_answer_reads_as_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(E, "mcp_init", const(("sid", "")))
    monkeypatch.setattr(E, "mcp_call", const(EMPTY_RESPONSE))
    monkeypatch.setattr(E, "read_result", reads_text(const("not json")))

    assert E._ucp_product_id(STORE) is None
