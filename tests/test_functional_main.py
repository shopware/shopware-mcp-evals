"""The functional runner's CLI entry point.

`main()` is what CI invokes, and it owns four decisions that only surface at the
edges: which credentials each endpoint needs, what to do when the session cannot
open, that a mid-suite transport failure still produces a summary and a report,
and that the exit code follows the checks rather than the absence of a crash.
"""

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
import requests

from eval.result_schema import JsonObject, as_list, as_object
from functional import runner as R
from functional.known_failures import KnownFailure
from functional.reporting import Reporter
from tests.stubs import const, never, raiser


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real credentials, a stub session, and reports written to tmp_path."""
    for name in ("SW_BASE_URL", "SW_ACCESS_KEY", "SW_SECRET_ACCESS_KEY", "SW_SC_ACCESS_KEY"):
        monkeypatch.setattr(R, name, "set")
    monkeypatch.setattr(R, "BASE", tmp_path)
    monkeypatch.setattr(R, "mcp_init", const(("session-1", "")))
    monkeypatch.setattr(R, "run_admin", const(None))
    monkeypatch.setattr(R, "run_store", const(None))
    # CI sets it, and it switches annotations on by default.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["functional.runner", *argv])
    return R.main()


def report_of(tmp_path: Path) -> JsonObject:
    files = list((tmp_path / "results").glob("functional-*.json"))
    assert len(files) == 1, files
    return as_object(cast(object, json.loads(files[0].read_text())))


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
def test_admin_run_requires_the_integration_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "SW_SECRET_ACCESS_KEY", "")

    with pytest.raises(SystemExit, match="SW_SECRET_ACCESS_KEY is required"):
        run(monkeypatch, "--endpoint", "admin")


def test_store_run_requires_the_sales_channel_key_instead(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requiring the admin pair for a store run would block a correctly
    configured one; requiring neither would fail deep inside the suite."""
    monkeypatch.setattr(R, "SW_ACCESS_KEY", "")
    monkeypatch.setattr(R, "SW_SECRET_ACCESS_KEY", "")

    assert run(monkeypatch, "--endpoint", "store") == 0


def test_store_run_without_the_sales_channel_key_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "SW_SC_ACCESS_KEY", "")

    with pytest.raises(SystemExit, match="sales-channel access key"):
        run(monkeypatch, "--endpoint", "store")


def test_a_missing_base_url_stops_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "SW_BASE_URL", "")
    monkeypatch.setattr(R, "mcp_init", never("must not connect"))

    with pytest.raises(SystemExit, match="SW_BASE_URL is required"):
        run(monkeypatch)


# ---------------------------------------------------------------------------
# Session failures
# ---------------------------------------------------------------------------
def test_a_refused_connection_is_reported_and_exits_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "mcp_init", raiser(requests.exceptions.ConnectionError("Connection refused")))

    assert run(monkeypatch) == 1
    assert "Failed to initialize MCP session: Connection refused" in capsys.readouterr().out


def test_an_empty_session_id_is_treated_as_a_credential_problem(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "mcp_init", const(("", "")))

    assert run(monkeypatch) == 1
    assert "Check credentials" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Dispatch and flags
# ---------------------------------------------------------------------------
def test_the_endpoint_flag_chooses_which_suite_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    def note(name: str) -> Callable[..., None]:
        def stub(*_args: object, **_kwargs: object) -> None:
            called.append(name)

        return stub

    monkeypatch.setattr(R, "run_admin", note("admin"))
    monkeypatch.setattr(R, "run_store", note("store"))

    run(monkeypatch, "--endpoint", "admin")
    run(monkeypatch, "--endpoint", "store")

    assert called == ["admin", "store"]


def test_the_skip_flags_reach_the_admin_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: JsonObject = {}

    def capture(_rep: object, _ep: object, args: argparse.Namespace, _session: str) -> None:
        seen.update(vars(args))

    monkeypatch.setattr(R, "run_admin", capture)

    run(monkeypatch, "--skip-media-upload", "--skip-dev-tools", "--deactivated-plugins", "SwagMcpMerchantTools,")

    assert seen["skip_media_upload"] is True and seen["skip_dev_tools"] is True
    assert seen["deactivated_plugins"] == ["SwagMcpMerchantTools"]


def test_the_skip_flags_default_to_off(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: JsonObject = {}

    def capture(_rep: object, _ep: object, args: argparse.Namespace, _session: str) -> None:
        seen.update(vars(args))

    monkeypatch.setattr(R, "run_admin", capture)

    run(monkeypatch)

    assert seen["skip_media_upload"] is False and seen["skip_dev_tools"] is False
    assert seen["deactivated_plugins"] == []


def test_the_app_fixture_is_off_by_default_and_on_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: JsonObject = {}

    def capture(_rep: object, _ep: object, args: argparse.Namespace, _session: str) -> None:
        seen.update(vars(args))

    monkeypatch.setattr(R, "run_admin", capture)

    run(monkeypatch)

    assert (seen["app_fixture"], seen["app_fixture_host"], seen["app_fixture_bind"]) == (
        False,
        "127.0.0.1",
        "127.0.0.1",
    )


def test_the_app_fixture_flags_reach_the_admin_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: JsonObject = {}

    def capture(_rep: object, _ep: object, args: argparse.Namespace, _session: str) -> None:
        seen.update(vars(args))

    monkeypatch.setattr(R, "run_admin", capture)

    run(monkeypatch, "--app-fixture", "--app-fixture-host", "192.168.127.254", "--app-fixture-bind", "0.0.0.0")

    assert (seen["app_fixture"], seen["app_fixture_host"], seen["app_fixture_bind"]) == (
        True,
        "192.168.127.254",
        "0.0.0.0",
    )


# ---------------------------------------------------------------------------
# Aborting cleanly
# ---------------------------------------------------------------------------
def test_a_transport_failure_mid_suite_still_writes_a_summary_and_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The suite has to survive the server dying halfway: without this the run
    crashes and CI reports no results at all rather than results plus a cause."""

    monkeypatch.setattr(R, "run_admin", raiser(requests.exceptions.HTTPError("500 Server Error")))

    code = run(monkeypatch)
    out = capsys.readouterr().out

    assert code == 1
    assert "suite aborted early: 500 Server Error" in out
    assert "Results:" in out, "a summary must still be printed"
    assert any(as_object(c).get("status") == "fail" for c in as_list(report_of(tmp_path)["tools"]))


def test_a_non_transport_exception_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only RequestException is an expected abort. A bug in a check should not be
    reported as a clean run with one failure."""

    monkeypatch.setattr(R, "run_admin", raiser(KeyError("typo in a payload key")))

    with pytest.raises(KeyError):
        run(monkeypatch)


# ---------------------------------------------------------------------------
# Report and exit code
# ---------------------------------------------------------------------------
def test_a_clean_run_exits_zero_and_writes_a_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run(monkeypatch) == 0

    report = report_of(tmp_path)
    assert report["fail"] == 0
    assert report["server"] == "set"


def test_the_exit_code_follows_the_checks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail_one(rep: Reporter, *_args: object, **_kwargs: object) -> None:
        rep.check_fail("a check", "boom")

    monkeypatch.setattr(R, "run_admin", fail_one)

    assert run(monkeypatch) == 1
    assert report_of(tmp_path)["fail"] == 1


def test_the_report_filename_names_the_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run(monkeypatch, "--endpoint", "store")

    assert list((tmp_path / "results").glob("functional-store-*.json"))


def test_the_report_records_the_lane_it_was_told_and_its_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The job summary groups by these, so they are fields, not a filename to parse."""
    run(monkeypatch, "--endpoint", "store", "--lane", "2025-06-18", "--protocol-version", "2025-06-18")

    report = report_of(tmp_path)
    assert (report["lane"], report["endpoint"], report["protocol_version"]) == ("2025-06-18", "store", "2025-06-18")


def test_without_a_lane_the_report_claims_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Not derived from the revision: 6.8 and Redis run at the default revision too."""
    run(monkeypatch, "--protocol-version", "2024-11-05")

    report = report_of(tmp_path)
    assert "lane" not in report and report["endpoint"] == "admin"


def test_an_unknown_lane_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        run(monkeypatch, "--lane", "staging")


# ---------------------------------------------------------------------------
# Annotations and --advisory
# ---------------------------------------------------------------------------
KNOWN = KnownFailure(
    label="a known check",
    error="known error",
    issue="shopware/shopware#1",
    url="https://github.com/shopware/shopware/issues/1",
    waiting_for="a fix",
    why="Filed already.",
)


def fail_known(rep: Reporter, *_args: object, **_kwargs: object) -> None:
    entry = KNOWN
    rep.known = (entry,)
    rep.check_fail(entry.label, f"before {entry.error} after")


def fail_new(rep: Reporter, *_args: object, **_kwargs: object) -> None:
    rep.check_fail("a check", "boom")


def test_a_known_failure_exits_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(R, "run_store", fail_known)

    assert run(monkeypatch, "--endpoint", "store") == 0
    assert report_of(tmp_path)["expected_fail"] == 1


def test_advisory_exits_zero_on_a_new_failure_and_warns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "run_store", fail_new)

    assert run(monkeypatch, "--endpoint", "store", "--advisory", "--annotate") == 0
    out = capsys.readouterr().out
    assert "::warning title=Store functional suite%2C MCP 2025-11-25::1 unexpected failure(s)" in out


def test_annotations_default_on_under_github_actions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "run_admin", fail_new)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    assert run(monkeypatch) == 1
    assert "::error title=Admin functional suite" in capsys.readouterr().out


def test_annotations_default_off_elsewhere_and_can_be_switched_off(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "run_admin", fail_new)
    run(monkeypatch)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    run(monkeypatch, "--no-annotate")

    assert "::" not in capsys.readouterr().out


def test_skips_are_annotated_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def skip_one(rep: Reporter, *_args: object, **_kwargs: object) -> None:
        rep.skip("a skipped check")

    monkeypatch.setattr(R, "run_store", skip_one)
    run(monkeypatch, "--endpoint", "store", "--annotate")
    assert "::notice" not in capsys.readouterr().out

    run(monkeypatch, "--endpoint", "store", "--annotate", "--annotate-skips")
    assert "SKIP a skipped check" in capsys.readouterr().out


def test_a_session_that_will_not_open_is_annotated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "mcp_init", raiser(requests.exceptions.ConnectionError("Connection refused")))

    assert run(monkeypatch, "--annotate") == 1
    assert "::error title=Admin functional suite%2C MCP 2025-11-25::No check ran" in capsys.readouterr().out


def test_an_advisory_suite_whose_session_will_not_open_warns_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(R, "mcp_init", const(("", "")))

    assert run(monkeypatch, "--endpoint", "store", "--advisory", "--annotate") == 0
    out = capsys.readouterr().out
    assert "::warning title=" in out and "Check credentials" in out
