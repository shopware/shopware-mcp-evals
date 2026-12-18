"""functional/search_corpus.py against a fake tool-search.

The fake finds every corpus tool except for the queries in MISSES, as the trunk
lane did on integration/mcp-iteration-5 (91ef841d1cd).
"""

from collections.abc import Callable

import pytest

from functional import search_corpus as C
from functional.reporting import Reporter
from functional.search_ranking import Hit
from mcp_client import Endpoint, admin_endpoint
from tests.stubs import const

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
ALL_TOOLS = {q.tool for q in C.CORPUS}
OTHER = "acme-other-tool"

type Ranking = Callable[[str], list[str] | str]


def lane(text: str) -> list[str]:
    wanted = next(q.tool for q in C.CORPUS if q.text == text)
    return [OTHER] if text in C.MISSES else [OTHER, wanted]


def run(
    monkeypatch: pytest.MonkeyPatch, ranking: Ranking = lane, tools: set[str] = ALL_TOOLS
) -> dict[str, tuple[str, str]]:
    def search(_session: str, _endpoint: Endpoint, query: str, max_results: int | None = None) -> list[Hit] | str:
        assert max_results is None, "the corpus searches with the server's default"
        names = ranking(query)
        return names if isinstance(names, str) else [Hit(n, "1.0", "Does things.") for n in names]

    monkeypatch.setattr(C, "catalogue", const(tools))
    monkeypatch.setattr(C, "mcp_init", const(("s-1", "")))
    monkeypatch.setattr(C, "search", search)
    rep = Reporter("x", color=False)
    C.verify_search_corpus(rep, EP)
    return {r["label"]: (r["status"], str(r.get("error") or r.get("reason") or "")) for r in rep.records}


def test_the_lane_passes_both_checks(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    results = run(monkeypatch)

    assert results == {C.NO_NEW_MISS: ("pass", ""), C.MISSES_CURRENT: ("pass", "")}
    found = len(C.CORPUS) - len(C.MISSES)
    assert f"{found}/{len(C.CORPUS)} queries find their tool in the top 3 (0 skipped" in capsys.readouterr().out


def test_a_new_miss_fails_and_says_what_ranked_instead(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, lambda q: [OTHER] if q == "count customers" else lane(q))

    status, error = results[C.NO_NEW_MISS]
    assert status == "fail" and '"count customers" wants shopware-entity-aggregate' in error and OTHER in error


def test_a_fixed_miss_must_leave_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = min(C.MISSES)
    tool = next(q.tool for q in C.CORPUS if q.text == fixed)
    results = run(monkeypatch, lambda q: [tool] if q == fixed else lane(q))

    assert results[C.NO_NEW_MISS] == ("pass", "")
    status, error = results[C.MISSES_CURRENT]
    assert status == "fail" and f'"{fixed}"' in error


def test_a_failed_search_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, lambda q: "shopware-tool-search failed: boom" if q == "bulk import" else lane(q))

    status, error = results[C.NO_NEW_MISS]
    assert status == "fail" and '"bulk import": shopware-tool-search failed: boom' in error


def test_a_tool_the_server_lacks_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    present = ALL_TOOLS - {"merchant-revenue-report"}
    results = run(monkeypatch, tools=present)

    assert results[C.NO_NEW_MISS] == ("pass", "")
    assert results[C.MISSES_CURRENT] == ("pass", "")


def test_no_corpus_tool_on_the_server_skips_both_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    results = run(monkeypatch, tools=set())

    assert {status for status, _ in results.values()} == {"skipped"}


def test_every_known_miss_is_a_corpus_query() -> None:
    texts = [q.text for q in C.CORPUS]

    assert len(texts) == len(set(texts))
    assert C.MISSES <= set(texts)
