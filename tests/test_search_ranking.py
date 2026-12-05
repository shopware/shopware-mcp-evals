"""functional/search_ranking.py against a fake tool-search.

The fake ranks what the trunk lane ranked on integration/mcp-iteration-5
(c02503201c8), per docs/plans/mcp-iteration-5-gaps.md, with every row passing
except "count products", which is a known failure. Each test moves one tool to
show that the row notices.
"""

from collections.abc import Callable

import pytest

from eval.result_schema import JsonObject, McpResponse
from functional import search_ranking as S
from functional.known_failures import KNOWN_FAILURES, match
from functional.reporting import Reporter
from mcp_client import Endpoint, admin_endpoint
from mcp_result import ToolError, ToolOutcome
from tests.stubs import const

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
CATALOGUE = {S.UPSERT, S.SYNC, S.AGGREGATE, S.TRANSITION, S.SEARCH, "shopware-order-state"}
REPORT = "merchant-bestseller-report"
NONE: frozenset[str] = frozenset()

LANE: dict[str, list[str]] = {
    "update product stock": [S.UPSERT, "merchant-product-create", "shopware-entity-search", S.SYNC],
    "update product description": [S.UPSERT, "merchant-product-create", "shopware-entity-search"],
    "average product price": ["merchant-product-create", "shopware-entity-search", "merchant-revenue-report"],
    "set order to paid": [S.TRANSITION, "shopware-entity-search", REPORT],
    "order paid": [S.TRANSITION, REPORT, "shopware-entity-search"],
    "ship delivery": [S.TRANSITION, "shopware-entity-search", REPORT],
    "cancel the order": [REPORT, "merchant-revenue-report", S.TRANSITION],
    "bulk import": [S.SYNC],
    "count products": [REPORT, "shopware-entity-search", "merchant-product-create", S.AGGREGATE],
}

type Ranking = Callable[[str], list[str]]


def lane(query: str) -> list[str]:
    return LANE[query]


def outcome(names: list[str], deprecated: frozenset[str] = NONE) -> ToolOutcome:
    data = [
        {
            "tool": {"name": n, "description": ("Deprecated, use x. " if n in deprecated else "Does things.")},
            "score": round(6.0 - i, 2),
            "matchedIn": ["description"],
        }
        for i, n in enumerate(names)
    ]
    return ToolOutcome(shape="legacy", envelope={"success": True, "data": data})


def run(
    monkeypatch: pytest.MonkeyPatch,
    ranking: Ranking = lane,
    catalogue: set[str] = CATALOGUE,
    deprecated: frozenset[str] = NONE,
    fail: bool = False,
) -> tuple[dict[str, tuple[str, str]], list[JsonObject]]:
    calls: list[JsonObject] = []

    def call(_session: str, tool: str, args: JsonObject, endpoint: Endpoint = EP) -> McpResponse:
        assert tool == S.SEARCH and endpoint is EP
        calls.append(args)
        return {}

    def read(_resp: McpResponse) -> ToolOutcome:
        if fail:
            return ToolOutcome(shape="legacy", error=ToolError(message="boom", code="internal_error"))
        args = calls[-1]
        cap = args.get("maxResults", 3)
        assert isinstance(cap, int)
        return outcome(ranking(str(args["query"]))[:cap], deprecated)

    monkeypatch.setattr(S, "catalogue", const(catalogue))
    monkeypatch.setattr(S, "mcp_init", const(("s-1", "")))
    monkeypatch.setattr(S, "mcp_call", call)
    monkeypatch.setattr(S, "read_result", read)
    rep = Reporter("x", color=False)
    S.verify_search_ranking(rep, EP)
    results = {r["label"]: (r["status"], str(r.get("error") or r.get("reason") or "")) for r in rep.records}
    return results, calls


def label(query: str) -> str:
    return next(row.label for row in S.ROWS if row.query == query)


def test_the_lane_passes_every_row_but_the_known_one(monkeypatch: pytest.MonkeyPatch) -> None:
    results, calls = run(monkeypatch)

    failed = {lbl for lbl, (status, _) in results.items() if status == "fail"}
    assert failed == {label("count products")}
    _, error = results[label("count products")]
    assert match(label("count products"), error) is not None, "the known failure must match"
    assert "4. shopware-entity-aggregate" in error, "the failure says where the tool went"
    assert results[S.NO_DEPRECATED][0] == "pass"
    assert set(results) == {row.label for row in S.ROWS} | {S.NO_DEPRECATED}
    # The rows search with the server's default; only the failure asks for more.
    assert [c for c in calls if "maxResults" in c] == [{"query": "count products", "maxResults": S.FULL_RANKING}]


def test_the_known_failure_entry_names_the_row() -> None:
    assert any(entry.label == label("count products") for entry in KNOWN_FAILURES)


def moved(query: str, names: list[str]) -> Ranking:
    return lambda q: names if q == query else lane(q)


@pytest.mark.parametrize(
    "query,names,expected",
    [
        ("update product stock", ["merchant-product-create", "shopware-entity-search", S.SYNC, S.UPSERT], "not in"),
        ("average product price", ["shopware-entity-search", S.SYNC], f"{S.SYNC} at 2, expected outside"),
        ("cancel the order", [REPORT, "merchant-revenue-report", "x", S.TRANSITION], "not in the top 3"),
        ("bulk import", [S.UPSERT, S.SYNC], "not in the top 1"),
    ],
)
def test_each_row_notices_its_regression(
    monkeypatch: pytest.MonkeyPatch, query: str, names: list[str], expected: str
) -> None:
    status, error = run(monkeypatch, moved(query, names))[0][label(query)]

    assert status == "fail" and expected in error
    assert match(label(query), error) is None, "only the known row is known"


def test_a_deprecated_tool_in_any_result_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    ranking = moved("order paid", [S.TRANSITION, "shopware-order-state", REPORT])
    results, _ = run(monkeypatch, ranking, deprecated=frozenset({"shopware-order-state"}))

    status, error = results[S.NO_DEPRECATED]
    assert status == "fail" and '"order paid"' in error and "shopware-order-state" in error
    assert results[label("order paid")][0] == "pass"


def test_a_tool_the_server_lacks_is_a_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    results, _ = run(monkeypatch, catalogue={S.UPSERT, S.SEARCH})

    skipped = {lbl for lbl, (status, _) in results.items() if status == "skipped"}
    assert skipped == {row.label for row in S.ROWS if row.tool != S.UPSERT}
    assert results[S.NO_DEPRECATED][0] == "pass"


def test_nothing_searched_skips_the_deprecated_check(monkeypatch: pytest.MonkeyPatch) -> None:
    results, _ = run(monkeypatch, catalogue=set())

    assert results[S.NO_DEPRECATED] == ("skipped", "no query ran")


def test_a_failing_search_fails_each_row(monkeypatch: pytest.MonkeyPatch) -> None:
    results, _ = run(monkeypatch, fail=True)

    assert all(
        status == "fail" and "failed: " in error for lbl, (status, error) in results.items() if lbl != S.NO_DEPRECATED
    )
    assert results[S.NO_DEPRECATED][0] == "skipped"


def test_labels_say_first_or_top_and_negation() -> None:
    assert S.Row("q", "t", top=1).label == 'tool-search "q": ranks t first'
    assert S.Row("q", "t", present=False).label == 'tool-search "q": does not rank t in the top 3'
