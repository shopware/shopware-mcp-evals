"""Where `shopware-tool-search` ranks the tool a query means (MCP iteration 5).

Three regressions in iteration 5 were ranking regressions: upsert fell out of
the top 3 for stock and description updates, sync took "average price"
queries, and the deprecated order-state outranked state-transition. The LLM
eval found each only through a model failing 3/3 at real cost. Asking
tool-search directly names the same regression for free, on every lane and
revision.

Each row is a query, a tool and the place it must (or must not) hold. The
search runs with the server's default `maxResults`, so a row asserts what a
model sees. When a row fails, one more search with the cap at 20 says where the
tool actually ranks. On top of the rows, no query may surface a tool whose
description starts with "Deprecated".

The queries are not the eval fixtures' prompts, so neither is tuned to the
other. A tool this server does not have is a skip naming it, not a failure.
"""

from dataclasses import dataclass

from eval.result_schema import JsonObject, as_list, as_object
from functional.reporting import Reporter
from mcp_client import ALL_TOOLSETS, Endpoint, mcp_call, mcp_init, mcp_tools_list_all
from mcp_result import read_result

SEARCH = "shopware-tool-search"
UPSERT = "shopware-entity-upsert"
SYNC = "shopware-entity-sync"
AGGREGATE = "shopware-entity-aggregate"
TRANSITION = "shopware-state-transition"

# What tool-search caps maxResults at; enough to say where a missing tool went.
FULL_RANKING = 20
NO_DEPRECATED = "tool-search returns no deprecated tool"


@dataclass(frozen=True)
class Row:
    """`tool` must be among the first `top` results for `query`, or, with
    `present=False`, must not be."""

    query: str
    tool: str
    top: int = 3
    present: bool = True

    @property
    def label(self) -> str:
        where = "first" if self.top == 1 else f"in the top {self.top}"
        verb = "ranks" if self.present else "does not rank"
        return f'tool-search "{self.query}": {verb} {self.tool} {where}'


ROWS: tuple[Row, ...] = (
    Row("update product stock", UPSERT),
    Row("update product description", UPSERT),
    # Sync answered this before 9d3ad716c15 narrowed its "prices or stock of many products".
    Row("average product price", SYNC, present=False),
    Row("set order to paid", TRANSITION),
    Row("order paid", TRANSITION),
    Row("ship delivery", TRANSITION),
    # At the edge: third behind two reports that say "cancelled orders".
    Row("cancel the order", TRANSITION),
    Row("bulk import", SYNC, top=1),
    # Known failure: generic entity tools are not ranked for entity names.
    Row("count products", AGGREGATE),
)


@dataclass(frozen=True)
class Hit:
    name: str
    score: str
    description: str


def catalogue(endpoint: Endpoint) -> set[str]:
    """Every tool name this server has, read off `?toolsets=all`."""
    pinned = endpoint.with_toolsets(ALL_TOOLSETS)
    session, _ = mcp_init(endpoint=pinned)
    return {str(t.get("name", "")) for t in mcp_tools_list_all(session, endpoint=pinned)}


def search(session: str, endpoint: Endpoint, query: str, max_results: int | None = None) -> list[Hit] | str:
    """The ranked hits for `query`, or why the search failed."""
    args: JsonObject = {"query": query}
    if max_results is not None:
        args["maxResults"] = max_results
    outcome = read_result(mcp_call(session, SEARCH, args, endpoint=endpoint))
    if outcome.failure:
        return f"{SEARCH} failed: {outcome.failure[:200]}"
    hits: list[Hit] = []
    for item in as_list(outcome.envelope.get("data")):
        tool = as_object(as_object(item).get("tool"))
        hits.append(
            Hit(str(tool.get("name", "")), str(as_object(item).get("score", "?")), str(tool.get("description", "")))
        )
    return hits


def describe(hits: list[Hit]) -> str:
    return ", ".join(f"{i}. {h.name} {h.score}" for i, h in enumerate(hits, 1)) or "no results"


def problem(row: Row, hits: list[Hit]) -> str | None:
    """None when `hits` satisfy `row`, else what they show instead."""
    names = [h.name for h in hits[: row.top]]
    if row.present and row.tool not in names:
        return f"{row.tool} not in the top {row.top}"
    if not row.present and row.tool in names:
        return f"{row.tool} at {names.index(row.tool) + 1}, expected outside the top {row.top}"
    return None


def deprecated(hits: list[Hit]) -> list[str]:
    return [h.name for h in hits if h.description.lstrip().lower().startswith("deprecated")]


def verify_search_ranking(rep: Reporter, endpoint: Endpoint) -> None:
    rep.section("Tool search ranking (admin)")
    tools = catalogue(endpoint)
    session, _ = mcp_init(endpoint=endpoint)
    surfaced: dict[str, list[str]] = {}
    searched = 0
    for row in ROWS:
        if row.tool not in tools:
            rep.check_skip(row.label, f"{row.tool} is not in this server's catalogue")
            continue
        hits = search(session, endpoint, row.query)
        if isinstance(hits, str):
            rep.check_fail(row.label, hits)
            continue
        searched += 1
        rep.info(f'  "{row.query}": {describe(hits)}')
        if found := deprecated(hits):
            surfaced[row.query] = found
        if (error := problem(row, hits)) is None:
            rep.check_pass(row.label)
            continue
        full = search(session, endpoint, row.query, FULL_RANKING)
        ranking = full if isinstance(full, str) else describe(full)
        rep.check_fail(row.label, f"{error}; top {FULL_RANKING}: {ranking}")

    if not searched:
        rep.check_skip(NO_DEPRECATED, "no query ran")
    elif surfaced:
        rep.check_fail(NO_DEPRECATED, "; ".join(f'"{q}": {names}' for q, names in surfaced.items()))
    else:
        rep.check_pass(NO_DEPRECATED)
