"""Which tools besides the meta-tools the server publishes by default.

From shopware/shopware#23707 on, `shopware-mcp-feedback` is advertised on a
fresh session without belonging to any toolset. The suite owns that list
(`mcp_client.DEFAULT_PUBLISHED_TOOLS`) and expects only the part the server
reaches, because the tool comes and goes with the build and with
`shopware.mcp.feedback_tool_enabled`. Any other tool on the default surface is
a leak, including one registered without a toolset: reading the expectation off
the server used to count such a tool as published and let it pass.
"""

from collections.abc import Sequence

import pytest

from eval.result_schema import JsonObject, Toolset
from functional import runner as R
from functional.reporting import Reporter
from mcp_client import ALL_TOOLSETS, META_TOOLS, Endpoint, admin_endpoint

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
FEEDBACK = "shopware-mcp-feedback"
SEARCH = "shopware-entity-search"
# Registered without a toolset: reachable with `?toolsets=all`, in no toolset.
STRAY = "swag-stray-tool"


def fake_server(monkeypatch: pytest.MonkeyPatch, pinned_tools: Sequence[str], advertised: Sequence[str] = ()) -> None:
    """One toolset holding entity-search; `?toolsets=all` reaches `pinned_tools`,
    and a plain session is advertised `advertised`."""

    def init(endpoint: Endpoint = EP) -> tuple[str, str]:
        return ("pinned" if endpoint.toolsets == (ALL_TOOLSETS,) else "plain", "")

    def toolsets(_session: str, _endpoint: Endpoint) -> list[Toolset]:
        return [Toolset(name="entity", tools=[SEARCH])]

    def tools_list(session: str, endpoint: Endpoint = EP) -> list[JsonObject]:
        if session == "plain":
            return [{"name": name} for name in advertised]
        assert endpoint.toolsets == (ALL_TOOLSETS,)
        return [{"name": name} for name in pinned_tools]

    monkeypatch.setattr(R, "mcp_init", init)
    monkeypatch.setattr(R, "load_toolsets", toolsets)
    monkeypatch.setattr(R, "mcp_tools_list_all", tools_list)


def failures(rep: Reporter) -> list[str]:
    return [f"{r['label']}: {r.get('error', '')}" for r in rep.records if r["status"] == "fail"]


def test_the_feedback_tool_is_published_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_server(monkeypatch, [*META_TOOLS, FEEDBACK, SEARCH])

    assert R._core_default_published(EP) == {FEEDBACK}


def test_a_tool_in_no_toolset_is_not_published_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gap the review found: the server's own view would count STRAY as published."""
    fake_server(monkeypatch, [*META_TOOLS, FEEDBACK, STRAY, SEARCH])

    assert R._core_default_published(EP) == {FEEDBACK}


def test_a_build_without_the_feedback_tool_publishes_only_the_meta_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rebuilt iteration 5, or `feedback_tool_enabled: false`."""
    fake_server(monkeypatch, [*META_TOOLS, SEARCH])

    assert R._core_default_published(EP) == frozenset()


def test_the_default_surface_check_fails_on_a_tool_registered_without_a_toolset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regression itself, end to end through the check run_admin wires up."""
    surface = [*META_TOOLS, FEEDBACK, STRAY]
    fake_server(monkeypatch, [*surface, SEARCH], advertised=surface)
    rep = Reporter("admin", color=False)

    R.verify_default_surface(rep, "plain", EP, also_expected=R._core_default_published(EP))

    assert failures(rep) == [f"default surface: unexpected tools advertised: {STRAY}"]


def test_the_default_surface_check_passes_the_feedback_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    surface = [*META_TOOLS, FEEDBACK]
    fake_server(monkeypatch, [*surface, SEARCH], advertised=surface)
    rep = Reporter("admin", color=False)

    R.verify_default_surface(rep, "plain", EP, also_expected=R._core_default_published(EP))

    assert failures(rep) == []


def test_the_catalogue_reads_the_same_set() -> None:
    """The principal matrix measures every other principal against this."""
    cat = R.Catalogue(
        toolsets={"entity": frozenset({SEARCH})},
        tools={*META_TOOLS, FEEDBACK, STRAY, SEARCH},
        resources=set(),
        prompts=set(),
        searched=set(),
    )

    assert cat.published_by_default == {FEEDBACK}
