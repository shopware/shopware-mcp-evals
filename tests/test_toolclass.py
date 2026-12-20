"""Execution safety classification.

The coverage checks are the important ones, same as tests/test_ownership.py: a
tool the server grows must be classified deliberately rather than falling into a
default. The default here is "do not execute", so the failure mode is a silently
weaker eval rather than a deleted entity — but it is still a failure, and it
should surface in a diff.
"""

import json
import uuid
from pathlib import Path
from typing import cast

import pytest

import toolclass as TC
from eval.result_schema import JsonObject, ToolDef, as_list, as_object
from mcp_client import DEFAULT_PUBLISHED_TOOLS

ROOT = Path(__file__).resolve().parents[1]


def snapshot_tools(path: Path) -> list[ToolDef]:
    """The `tools` list out of a committed snapshot."""
    snap = as_object(cast(object, json.loads(path.read_text())))
    return [cast(ToolDef, cast(object, as_object(t))) for t in as_list(snap.get("tools"))]


TOOLS = snapshot_tools(ROOT / "tool-history" / "latest.json")
SNAPSHOT_TOOLS = sorted(t["name"] for t in TOOLS)
SCHEMA_DRY_RUN = sorted(
    t["name"] for t in TOOLS if TC.DRY_RUN_KEY in as_object(as_object(t.get("inputSchema")).get("properties"))
)


# ---------------------------------------------------------------------------
# Coverage against the committed snapshot
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool", SNAPSHOT_TOOLS)
def test_every_advertised_tool_is_classified(tool: str) -> None:
    assert TC.classify(tool) is not None, (
        f"{tool} is in the catalogue but in no class in toolclass.py — "
        "decide whether it is read-only, dry-runnable or unsafe"
    )


def test_the_dry_runnable_set_matches_what_the_schemas_declare() -> None:
    """The server is the authority on which tools have a safe path.

    Drifting from the schemas in either direction is a real bug: a tool listed
    here without a dryRun property would be called with an argument it rejects,
    and one omitted would be executed for real.
    """
    # Admin-scoped: the Store tools are in DRY_RUNNABLE too, and the admin
    # snapshot knows nothing about them. test_store_tools_that_declare_dry_run_
    # are_not_guessed_unsafe covers those once store.json lands.
    admin = sorted(t for t in TC.DRY_RUNNABLE if t not in _store_owned())
    assert admin == SCHEMA_DRY_RUN


def _store_owned() -> frozenset[str]:
    """Tools that live on the Store endpoint, so the admin snapshot cannot see them.

    Was a prefix tuple until UCP 2026-08-25 renamed the plugin's tools to
    unprefixed spec names. shopware-store-api-context is core but Store-only, so
    it belongs here for the same reason and for a different one.
    """
    import ucp

    return ucp.all_classified() | frozenset({"shopware-store-api-context"})


def test_no_tool_is_in_two_classes() -> None:
    assert not (TC.READ_ONLY & TC.DRY_RUNNABLE)
    assert not (TC.READ_ONLY & TC.UNSAFE)
    assert not (TC.DRY_RUNNABLE & TC.UNSAFE)


def test_the_admin_catalogue_is_fully_covered_with_no_stale_entries() -> None:
    """Every admin tool classified, and nothing classified that admin dropped.

    Not equality: the Store tools are classified here too and the admin
    snapshot knows nothing about them. They are asserted separately below.
    """
    classified = TC.all_classified()
    assert not set(SNAPSHOT_TOOLS) - classified, "admin tools with no class"
    # A build may leave the default-published tools out, the snapshot's included.
    stale = {t for t in classified - set(SNAPSHOT_TOOLS) if t not in _store_owned() | DEFAULT_PUBLISHED_TOOLS}
    assert not stale, f"classified but no longer in the admin catalogue: {sorted(stale)}"


def test_every_store_fixture_target_is_classified() -> None:
    """The gap this catches: the Store suite ran entirely on tools no class
    covered, so every one of its fixtures silently degraded to selection-only
    grading — the thing execution was added to stop."""
    import yaml

    loaded = as_object(cast(object, yaml.safe_load((ROOT / "eval" / "fixtures_store.yaml").read_text())))
    targets = {str(t) for raw in as_list(loaded.get("fixtures")) if (t := as_object(raw).get("expected_tool"))}
    unclassified = sorted(t for t in targets if TC.classify(t) is None)

    assert not unclassified, f"Store fixture targets with no class: {unclassified}"


def test_store_mutations_are_dry_runnable_now_that_the_plugin_declares_it() -> None:
    """These were guessed unsafe while there was no Store schema to read. The
    plugin added dryRun to its mutating tools, so they are executable again. A
    model's `dryRun: false`, the binding's default since SDK v1, is overridden."""
    for tool in ("create_cart", "update_cart", "cancel_checkout"):
        assert TC.classify(tool) == "dry_runnable"
        args, forced = TC.prepare_call(tool, {"dryRun": False})
        assert args["dryRun"] is True and forced is True


def test_completing_a_checkout_is_never_executed() -> None:
    """It places the order and takes payment, and on SDK v1 it has no dryRun to
    force: the eval grades it on selection alone."""
    assert TC.classify("complete_checkout") == "unsafe"
    assert TC.is_executable("complete_checkout") is False


def test_unsafe_tools_have_no_dry_run_to_hide_behind() -> None:
    """What makes them unsafe. If one grows a dryRun property it should move to
    DRY_RUNNABLE and start participating in result assertions."""
    assert not (TC.UNSAFE & set(SCHEMA_DRY_RUN))


# ---------------------------------------------------------------------------
# The execution boundary
# ---------------------------------------------------------------------------
def test_read_only_and_dry_runnable_are_executable() -> None:
    assert TC.is_executable("shopware-entity-search") is True
    assert TC.is_executable("shopware-entity-delete") is True


def test_unsafe_and_unknown_tools_are_not_executed() -> None:
    """Unknown defaults to no. A tool the server grew since the last snapshot
    has unknown blast radius, and 'probably fine' is how an eval deletes
    something."""
    assert TC.is_executable("shopware-media-upload") is False
    assert TC.is_executable("some-tool-shipped-yesterday") is False
    assert TC.classify("some-tool-shipped-yesterday") is None


# ---------------------------------------------------------------------------
# prepare_call
# ---------------------------------------------------------------------------
def test_a_mutating_call_gets_dry_run_forced_on() -> None:
    args, forced = TC.prepare_call("shopware-entity-delete", {"entity": "product", "ids": "[]"})

    assert args["dryRun"] is True
    assert forced is True
    assert args["entity"] == "product", "the model's other arguments are untouched"


def test_a_model_asking_for_a_real_delete_is_overridden() -> None:
    """The eval's safety cannot depend on the thing under test agreeing to it."""
    args, forced = TC.prepare_call("shopware-entity-delete", {"dryRun": False})

    assert args["dryRun"] is True
    assert forced is True


def test_a_model_that_already_asked_for_a_dry_run_is_not_recorded_as_overridden() -> None:
    args, forced = TC.prepare_call("shopware-entity-delete", {"dryRun": True})

    assert args["dryRun"] is True
    assert forced is False, "nothing was overridden, so nothing should be reported as overridden"


def test_a_read_only_call_is_passed_through_untouched() -> None:
    args, forced = TC.prepare_call("shopware-entity-search", {"entity": "product"})

    assert args == {"entity": "product"}
    assert forced is False
    assert TC.DRY_RUN_KEY not in args, "adding dryRun to a tool without it would be a schema error"


def test_prepare_call_does_not_mutate_the_callers_arguments() -> None:
    """The original is what gets recorded as `selected_input` — the graded
    artefact must be what the model actually said, not what we rewrote."""
    original: JsonObject = {"entity": "product"}

    TC.prepare_call("shopware-entity-delete", original)

    assert original == {"entity": "product"}


def test_prepare_call_tolerates_no_arguments() -> None:
    assert TC.prepare_call("shopware-entity-search", None) == ({}, False)
    assert TC.prepare_call("shopware-entity-delete", None) == ({"dryRun": True}, True)


def test_an_unclassified_tool_is_not_given_a_dry_run() -> None:
    """It is not executed at all, so silently adding an argument it may not
    accept would only muddy the record."""
    args, forced = TC.prepare_call("unknown-tool", {"a": 1})

    assert args == {"a": 1} and forced is False


# ---------------------------------------------------------------------------
# Store classification, once the Store catalogue has been snapshotted
# ---------------------------------------------------------------------------
# The UCP tools were once classified by hand from their names, because there was
# no Store snapshot to read a `dryRun` property out of, and anything that might
# mutate was called unsafe. The snapshot is committed now, so these checks are
# live: they fail for any Store tool whose schema disagrees with its class —
# including one that grows a dryRun and should move to DRY_RUNNABLE and start
# being executed for real.
#
# The skip below is what keeps a checkout that has never run the Store suite
# from failing on a file it was never going to have.
STORE_SNAPSHOT = ROOT / "tool-history" / "store.json"
store_snapshot_required = pytest.mark.skipif(
    not STORE_SNAPSHOT.exists(),
    reason="tool-history/store.json not committed yet — the nightly reconciliation PR adds it",
)


@store_snapshot_required
def test_every_store_tool_is_classified() -> None:
    tools = [t["name"] for t in snapshot_tools(STORE_SNAPSHOT)]
    unclassified = sorted(t for t in tools if TC.classify(t) is None)

    assert not unclassified, f"Store tools with no class: {unclassified}"


@store_snapshot_required
def test_store_tools_that_declare_dry_run_are_not_guessed_unsafe() -> None:
    """A Store tool with a dryRun can be executed safely, so leaving it unsafe
    costs real signal — result assertions and recovery both switch off for it."""
    declares = {
        t["name"]
        for t in snapshot_tools(STORE_SNAPSHOT)
        if TC.DRY_RUN_KEY in as_object(as_object(t.get("inputSchema")).get("properties"))
    }
    misfiled = sorted(declares & TC.UNSAFE)

    assert not misfiled, f"these declare dryRun and should move to DRY_RUNNABLE: {misfiled}"


# ---------------------------------------------------------------------------
# The agentic-commerce plugin is isolated in ucp.py
# ---------------------------------------------------------------------------
def test_ucp_tools_are_classified_in_their_own_module() -> None:
    """The plugin is optional and may go away. Its specifics live in one file so
    removing it is deleting that file, not picking entries out of three sets."""
    import ucp

    assert ucp.all_classified(), "ucp.py must own the plugin's classification"
    assert ucp.all_classified() <= TC.all_classified(), "and toolclass must merge it in"
    # Not a prefix check any more: UCP 2026-08-25 renamed these to the spec's
    # canonical names (create_cart, search_catalog, ...), which carry no vendor
    # namespace. What is still assertable is that toolclass itself declares none
    # of them — the test below — and that ucp.py's set is exactly what the Store
    # catalogue advertises, which test_store_tools_are_exactly_what_ucp_owns does
    # once the snapshot is committed.


def test_toolclass_carries_no_ucp_entries_of_its_own() -> None:
    """The regression this split prevents: a UCP tool added straight into
    toolclass would survive deleting ucp.py and quietly keep being executed.

    Checked against toolclass's OWN literals rather than the merged sets. The
    merged ones contain ucp.py's entries by construction, so asking whether they
    overlap answers yes and proves nothing — which is exactly what this test
    degenerated into when the `shopware-ucp-` prefix it used to filter on stopped
    existing.
    """
    import ucp

    owned = ucp.all_classified()
    for name, own in (
        ("CORE_READ_ONLY", TC.CORE_READ_ONLY),
        ("CORE_DRY_RUNNABLE", TC.CORE_DRY_RUNNABLE),
        ("CORE_UNSAFE", TC.CORE_UNSAFE),
    ):
        strays = own & owned
        assert not strays, f"{name} declares UCP tools that belong in ucp.py: {sorted(strays)}"


def test_store_api_context_is_core_and_stays_behind() -> None:
    """It rides the Store endpoint but is Shopware core, so dropping the plugin
    must not take it with them."""
    import ucp

    assert "shopware-store-api-context" not in ucp.all_classified()
    assert TC.classify("shopware-store-api-context") == "read_only"


def test_the_agent_header_is_a_bare_profile_member(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK v1 parses UCP-Agent as an RFC 8941 dictionary and refused the old
    `shopware-mcp-evals profile="..."` with 400 invalid_profile_url; SDK 0.0.x
    reads /profile="([^"]+)"/. Exactly one quoted `profile` member satisfies both."""
    import ucp

    monkeypatch.delenv("UCP_PROFILE_URI", raising=False)

    assert ucp.agent_header("http://shop.example.com/") == 'profile="http://shop.example.com/mcp-evals-ucp-agent.json"'


def test_the_default_profile_is_the_published_agent_profile_not_the_shops(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shop's /.well-known/ucp is a business profile, and SDK v1 rejects it as
    the agent's with 422 profile_malformed."""
    import ucp

    monkeypatch.delenv("UCP_PROFILE_URI", raising=False)

    assert ".well-known" not in ucp.profile_uri_for("http://shop.test")
    monkeypatch.setenv("UCP_PROFILE_URI", "http://localhost:8000/x.json")
    assert ucp.profile_uri_for("http://shop.test") == "http://localhost:8000/x.json"


def test_an_explicit_profile_uri_wins() -> None:
    import ucp

    assert 'profile="https://agent.example/p"' in ucp.agent_header("http://shop.test", "https://agent.example/p")


AGENT = 'profile="http://localhost:8000/mcp-evals-ucp-agent.json"'


def _meta(tool: str, arguments: JsonObject | None = None, agent: str | None = AGENT) -> JsonObject:
    import ucp

    return as_object(ucp.call_arguments(tool, arguments or {}, agent).get("meta"))


def test_every_ucp_call_carries_the_agent_profile_in_meta() -> None:
    """`meta` is required on every UCP tool since SDK v1, and its profile is the
    one the UCP-Agent header names: the client's, which the model cannot know."""
    import ucp

    for tool in sorted(ucp.all_classified()):
        assert _meta(tool)["ucp-agent"] == {"profile": "http://localhost:8000/mcp-evals-ucp-agent.json"}, tool


def test_mutating_ucp_calls_carry_an_idempotency_key() -> None:
    """Without it every dry run fails on "Idempotency key is required for
    mutating UCP requests" before the tool does any work, which reads as a
    tool-quality failure in the results and is not one. complete_checkout is the
    tool whose binding requires it."""
    import ucp

    for tool in sorted(ucp.DRY_RUNNABLE | ucp.UNSAFE):
        assert uuid.UUID(str(_meta(tool)["idempotency-key"])), tool
    assert "complete_checkout" in ucp.UNSAFE


def test_reads_get_no_idempotency_key_and_non_ucp_tools_no_meta() -> None:
    """The key identifies a mutation. Sending one on a read is noise, and adding
    `meta` to an admin tool would leak plugin specifics onto the other endpoint."""
    import ucp

    for tool in sorted(ucp.READ_ONLY):
        assert "idempotency-key" not in _meta(tool), tool
    for tool in ("shopware-entity-search", "shopware-store-api-context"):
        arguments: JsonObject = {"entity": "product"}
        assert ucp.call_arguments(tool, arguments, AGENT) is arguments, tool


def test_each_call_gets_a_fresh_key() -> None:
    """The server replays a completed response for a repeated key, so a shared
    one would serve the previous fixture's answer to the next."""
    keys = {str(_meta("create_cart")["idempotency-key"]) for _ in range(20)}
    assert len(keys) == 20


def test_the_client_owns_profile_and_key_and_keeps_the_rest_of_a_models_meta() -> None:
    """A model fills the required `meta` with what it has, which is a guess. The
    profile and key are overwritten; anything else it sent is passed through."""
    model_meta: JsonObject = {
        "ucp-agent": {"profile": "https://agent.example/invented.json"},
        "idempotency-key": "reused-key",
        "note": "kept",
    }

    meta = _meta("update_cart", {"id": "c", "meta": model_meta})

    assert meta["ucp-agent"] == {"profile": "http://localhost:8000/mcp-evals-ucp-agent.json"}
    assert meta["idempotency-key"] != "reused-key"
    assert meta["note"] == "kept"
    assert model_meta["idempotency-key"] == "reused-key", "the caller's arguments are not mutated"


def test_the_other_arguments_are_left_alone() -> None:
    import ucp

    arguments: JsonObject = {"id": "c", "cart": {"line_items": []}, "dryRun": True}

    prepared = ucp.call_arguments("update_cart", arguments, AGENT)

    assert {k: v for k, v in prepared.items() if k != "meta"} == arguments


def test_without_an_agent_header_no_profile_is_invented() -> None:
    """An endpoint without a UCP-Agent header is not the Store endpoint. The server
    then refuses the call for the missing profile, which names the problem."""
    assert "ucp-agent" not in _meta("get_cart", agent=None)
    assert "ucp-agent" not in _meta("get_cart", agent="garbage")


def test_the_profile_read_back_is_the_one_the_header_carries() -> None:
    import ucp

    assert ucp.profile_from_header(ucp.agent_header("http://shop.test", "https://agent.example/p")) == (
        "https://agent.example/p"
    )
