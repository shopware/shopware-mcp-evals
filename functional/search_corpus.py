"""How well `shopware-tool-search` ranks a broad set of merchant queries.

The rows of `functional/search_ranking.py` each guard one regression that
already happened. They cannot say whether a change to the scorer makes it
better or worse overall: every fix so far traded some queries for others.
This corpus measures the trade.

Each query names the tool a merchant means and passes when that tool is in
the server's default results (the top 3). The queries were written as a
merchant would ask, before looking at the tool descriptions, and cover every
tool of the trunk lane. Do not reword a query to make it pass.

`MISSES` lists the queries the scorer misses today. It is a ratchet:
- A query outside `MISSES` that misses its tool fails the run.
- A query in `MISSES` that now finds its tool also fails, so the list shrinks
  in the same change that fixed it.
A change that trades queries has to move them in and out of `MISSES`, so the
trade shows in its diff.

`MISSES` is not a second `functional/known_failures.py`, and the opposite rule
for a fix is on purpose. A known failure is a check failing for a filed bug, so
its pass only asks for the entry to be deleted. A miss here is a ranking result
of the scorer, not a filed bug, and the change that fixes one query may cost
another: failing on the fix is what puts both halves of that trade in one diff.

On integration/mcp-iteration-5 (0590a76d9ec) the lane passes 63 of 64;
trunk's scorer passes 49 of the same queries offline.
"""

from dataclasses import dataclass

from functional.reporting import Reporter
from functional.search_ranking import AGGREGATE, SYNC, TRANSITION, UPSERT, catalogue, describe, search
from mcp_client import Endpoint, mcp_init

SEARCH_ENTITIES = "shopware-entity-search"
TOP = 3
NO_NEW_MISS = "tool-search corpus: no query newly misses its tool"
MISSES_CURRENT = "tool-search corpus: every known miss still misses"


@dataclass(frozen=True)
class Query:
    text: str
    tool: str


CORPUS: tuple[Query, ...] = (
    Query("how many products do we have", AGGREGATE),
    Query("count customers", AGGREGATE),
    Query("average price of a product", AGGREGATE),
    Query("total stock of all products", AGGREGATE),
    Query("how many orders were placed today", AGGREGATE),
    Query("number of active products", AGGREGATE),
    Query("sum of order amounts", AGGREGATE),
    Query("find products with low stock", SEARCH_ENTITIES),
    Query("list all categories", SEARCH_ENTITIES),
    Query("show the latest orders", SEARCH_ENTITIES),
    Query("search customers by last name", SEARCH_ENTITIES),
    Query("find orders of a customer", SEARCH_ENTITIES),
    Query("list manufacturers", SEARCH_ENTITIES),
    Query("get product by id", "shopware-entity-read"),
    Query("read an order by its id", "shopware-entity-read"),
    Query("fetch a product by ID", "shopware-entity-read"),
    Query("update product stock", UPSERT),
    Query("change the price of a product", UPSERT),
    Query("rename a category", UPSERT),
    Query("deactivate a product", UPSERT),
    # Maintenance mode is the sales_channel.maintenance field, not a system_config key.
    Query("enable maintenance mode", UPSERT),
    Query("create a new category", UPSERT),
    Query("add a new customer", UPSERT),
    Query("update product description", UPSERT),
    Query("set product stock to 10", UPSERT),
    Query("delete a product", "shopware-entity-delete"),
    Query("remove a customer", "shopware-entity-delete"),
    Query("remove product from category", "shopware-entity-delete"),
    Query("bulk import", SYNC),
    Query("update prices of many products at once", SYNC),
    Query("import 100 products", SYNC),
    Query("which fields does a product have", "shopware-entity-schema"),
    Query("schema of the order entity", "shopware-entity-schema"),
    Query("set order to paid", TRANSITION),
    Query("cancel the order", TRANSITION),
    Query("mark delivery as shipped", TRANSITION),
    Query("refund an order payment", TRANSITION),
    Query("complete an order", TRANSITION),
    Query("upload a product image", "shopware-media-upload"),
    Query("add a picture to the media library", "shopware-media-upload"),
    Query("read shop configuration", "shopware-system-config-read"),
    Query("what is the shop name setting", "shopware-system-config-read"),
    Query("change a system setting", "shopware-system-config-write"),
    Query("change the theme primary color", "shopware-theme-config"),
    Query("update the shop logo", "shopware-theme-config"),
    Query("report a bug in the mcp server", "shopware-mcp-feedback"),
    Query("send feedback", "shopware-mcp-feedback"),
    Query("which toolsets are there", "shopware-toolsets-list"),
    Query("enable a toolset", "shopware-toolset-enable"),
    Query("best selling products last month", "merchant-bestseller-report"),
    Query("top sellers", "merchant-bestseller-report"),
    Query("revenue last month", "merchant-revenue-report"),
    Query("average order value", "merchant-revenue-report"),
    Query("total sales this year", "merchant-revenue-report"),
    Query("everything about order 10042", "merchant-order-summary"),
    Query("find customer by email", "merchant-customer-lookup"),
    Query("add a new product to the catalog", "merchant-product-create"),
    Query("add item to cart", "merchant-cart-manage"),
    Query("place the order for a cart", "merchant-cart-checkout"),
    Query("which payment methods are available", "merchant-checkout-methods"),
    Query("search the storefront for shoes", "merchant-storefront-search"),
    Query("list installed plugins", "swag-dev-tools-list-extensions"),
    Query("search the logs", "swag-dev-tools-log-search"),
    Query("generate a plugin", "swag-dev-tools-scaffold"),
)

MISSES: frozenset[str] = frozenset(
    {
        "list manufacturers",
    }
)


def verify_search_corpus(rep: Reporter, endpoint: Endpoint) -> None:
    rep.section("Tool search corpus (admin)")
    tools = catalogue(endpoint)
    session, _ = mcp_init(endpoint=endpoint)
    new_misses: list[str] = []
    fixed: list[str] = []
    failures: list[str] = []
    passed = skipped = 0
    for query in CORPUS:
        if query.tool not in tools:
            skipped += 1
            continue
        hits = search(session, endpoint, query.text)
        if isinstance(hits, str):
            failures.append(f'"{query.text}": {hits}')
            continue
        found = query.tool in [h.name for h in hits[:TOP]]
        passed += found
        if not found and query.text not in MISSES:
            new_misses.append(f'"{query.text}" wants {query.tool}, got {describe(hits)}')
        if found and query.text in MISSES:
            fixed.append(f'"{query.text}"')

    ran = len(CORPUS) - skipped
    rep.info(f"  {passed}/{ran} queries find their tool in the top {TOP} ({skipped} skipped, tool not on this server)")
    if not ran:
        rep.check_skip(NO_NEW_MISS, "no corpus tool is on this server")
        rep.check_skip(MISSES_CURRENT, "no corpus tool is on this server")
        return
    if failures or new_misses:
        rep.check_fail(NO_NEW_MISS, "; ".join(failures + new_misses))
    else:
        rep.check_pass(NO_NEW_MISS)
    if fixed:
        rep.check_fail(MISSES_CURRENT, f"now found, remove from MISSES: {', '.join(fixed)}")
    else:
        rep.check_pass(MISSES_CURRENT)
