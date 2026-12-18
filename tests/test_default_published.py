"""Which tools besides the meta-tools the server publishes by default.

From shopware/shopware#23707 on, `shopware-mcp-feedback` is advertised on a
fresh session without belonging to any toolset. The functional suite reads that
set off the server instead of listing it, because it changes with the build and
with `shopware.mcp.feedback_tool_enabled`. What must still fail is a deferred
tool leaking onto the default surface, so a tool in a toolset never counts.
"""

from collections.abc import Sequence

import pytest

from eval.result_schema import JsonObject, Toolset
from functional import runner as R
from mcp_client import ALL_TOOLSETS, META_TOOLS, Endpoint, admin_endpoint

EP: Endpoint = admin_endpoint("SWUAadmin", "secret", base_url="http://shop.example")
FEEDBACK = "shopware-mcp-feedback"
SEARCH = "shopware-entity-search"


def fake_server(monkeypatch: pytest.MonkeyPatch, pinned_tools: Sequence[str]) -> None:
    """One toolset holding entity-search; `?toolsets=all` reaches `pinned_tools`."""

    def init(endpoint: Endpoint = EP) -> tuple[str, str]:
        return ("pinned" if endpoint.toolsets == (ALL_TOOLSETS,) else "plain", "")

    def toolsets(_session: str, _endpoint: Endpoint) -> list[Toolset]:
        return [Toolset(name="entity", tools=[SEARCH])]

    def tools_list(session: str, endpoint: Endpoint = EP) -> list[JsonObject]:
        assert session == "pinned" and endpoint.toolsets == (ALL_TOOLSETS,)
        return [{"name": name} for name in pinned_tools]

    monkeypatch.setattr(R, "mcp_init", init)
    monkeypatch.setattr(R, "load_toolsets", toolsets)
    monkeypatch.setattr(R, "mcp_tools_list_all", tools_list)


def test_a_tool_in_no_toolset_is_published_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_server(monkeypatch, [*META_TOOLS, FEEDBACK, SEARCH])

    assert R._core_default_published(EP) == {FEEDBACK}


def test_a_build_without_the_feedback_tool_publishes_only_the_meta_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pinned trunk, or `feedback_tool_enabled: false`."""
    fake_server(monkeypatch, [*META_TOOLS, SEARCH])

    assert R._core_default_published(EP) == frozenset()


def test_the_catalogue_reads_the_same_set() -> None:
    """The principal matrix measures every other principal against this."""
    cat = R.Catalogue(
        toolsets={"entity": frozenset({SEARCH})},
        tools={*META_TOOLS, FEEDBACK, SEARCH},
        resources=set(),
        prompts=set(),
        searched=set(),
    )

    assert cat.published_by_default == {FEEDBACK}
