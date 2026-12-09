#!/usr/bin/env python3
"""Run the LLM eval's fixtures through the local Claude Code CLI.

Local and advisory. It measures Claude as driven by Claude Code acting as an MCP
client — its own system of loading tools, honouring `tools/list_changed`, and
deciding when to stop — not a model behind this repo's agent loop. So its rates
are not comparable with the gated `eval.runner` arms and must never gate
anything; read them per fixture.

Why it is not a `PROVIDERS` entry: `claude -p` runs its own agent loop and calls
MCP servers itself, so the runner can neither hand it one turn at a time nor
execute its calls. Two things follow, and this module is built around both:

  * Safety. Claude Code is pointed at `eval/claude_code_proxy.py`, never at the
    shop, and that proxy forwards a call only the way the runner would make it
    (dryRun forced, unsafe tools not executed). `--strict-mcp-config` keeps the
    user's own MCP servers out, `--tools ""` the built-in tools.
  * Grading. The verdict comes from the proxy's log of what Claude Code really
    called, replayed into the runner's own `DiscoveryState` through the
    runner's own `_handle_answering_call` and `settle`, so a pass means here
    what it means there.

It needs a logged-in `claude` on PATH and no API key: it bills the user's Claude
subscription, one `claude -p` process per fixture.

Usage:
    python -m eval.claude_code --id unambig_product_search
    python -m eval.claude_code --category unambiguous --model haiku
    python -m eval.claude_code --endpoint store --concurrency 2
"""

import argparse
import json
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from eval.claude_code_proxy import SERVER_NAME
from eval.report import BOLD, RESET, print_discovery_block, print_single_mode, render_line
from eval.result_schema import (
    Fixture,
    FixtureResult,
    JsonObject,
    McpResponse,
    MetaCall,
    TokenCounts,
    ToolDef,
    as_list,
    as_object,
)
from eval.runner import (
    ConfigError,
    DiscoveryState,
    ToolCall,
    _handle_answering_call,
    _surface_tokens,
    apply_substitutions,
    build_report,
    error_result,
    fetch_system_prompt,
    fixtures_path_for,
    load_fixtures,
    probe_catalogue,
    resolve_lane_substitutions,
    run_fixtures_concurrently,
    settle,
    skipped_result,
    structured_bytes,
)
from mcp_client import (
    BASE,
    DEFAULT_PROTOCOL_VERSION,
    META_TOOLS,
    PROTOCOL_REVISIONS,
    SW_ACCESS_KEY,
    SW_BASE_URL,
    SW_SC_ACCESS_KEY,
    SW_SECRET_ACCESS_KEY,
    Endpoint,
    endpoint_by_name,
)
from mcp_result import read_result
from ownership import PROMPT_SETS

PROVIDER = "claude-code"
DEFAULT_MODEL = "sonnet"
# How Claude Code names a tool of an MCP server: `mcp__<server>__<tool>`.
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
# Run outside the repository: Claude Code reads CLAUDE.md and AGENTS.md upwards
# from its working directory, and this repo's AGENTS.md describes every tool.
WORKDIR = Path(tempfile.gettempdir()) / "shopware-mcp-evals-claude-code"


class ClaudeCodeError(RuntimeError):
    """Claude Code produced no gradable run: it did not start, the proxy did not
    connect, a call was refused by its permission layer, or the upstream call
    failed. Recorded as an errored fixture, which is missing data, not a wrong answer."""


# What Claude Code answers, as the tool result, for a call to a tool it has not
# loaded. Measured on 2.1.337: the model read a tool out of tool-search results
# and called it before enabling its toolset; the call never left the client.
NOT_LOADED = "No such tool available"


@dataclass(frozen=True)
class ToolUse:
    """One tool call in the transcript, on the proxy's server."""

    id: str
    name: str  # without the `mcp__shopware__` prefix
    input: JsonObject
    turn: int


@dataclass
class Transcript:
    """What one `claude -p --output-format stream-json` run said about itself."""

    turns: int = 0
    tool_uses: list[ToolUse] = field(default_factory=list)
    # Ids of tool uses Claude Code refused itself because the tool was not loaded.
    not_loaded: set[str] = field(default_factory=set)
    # Tools that are not on the proxy. `--tools ""` should leave none.
    foreign_tools: list[str] = field(default_factory=list)
    # Our server's status in the init event: "connected", "failed", … or None if absent.
    mcp_status: str | None = None
    result: JsonObject = field(default_factory=dict)

    @property
    def reached(self) -> list[ToolUse]:
        """The calls that went to the proxy."""
        return [u for u in self.tool_uses if u.id not in self.not_loaded]

    @property
    def rejected(self) -> list[str]:
        """Tools the model called before Claude Code had loaded them, in order."""
        return [u.name for u in self.tool_uses if u.id in self.not_loaded]

    @property
    def subtype(self) -> str:
        return str(self.result.get("subtype", ""))

    @property
    def final_text(self) -> str:
        text = self.result.get("result")
        return text if isinstance(text, str) else ""

    @property
    def tokens(self) -> TokenCounts:
        """Summed over every model the run used (`modelUsage`), falling back to
        the main conversation's `usage` when that is absent."""
        totals = TokenCounts(input=0, cached_input=0, output=0, cache_write=0)
        per_model = [as_object(v) for v in as_object(self.result.get("modelUsage")).values()]
        keys = ("inputTokens", "cacheReadInputTokens", "outputTokens", "cacheCreationInputTokens")
        if not per_model:
            per_model = [as_object(self.result.get("usage"))]
            keys = ("input_tokens", "cache_read_input_tokens", "output_tokens", "cache_creation_input_tokens")
        for usage in per_model:
            values = [usage.get(k) for k in keys]
            n = [v if isinstance(v, int) else 0 for v in values]
            totals["input"] += n[0]
            totals["cached_input"] = totals.get("cached_input", 0) + n[1]
            totals["output"] += n[2]
            totals["cache_write"] = totals.get("cache_write", 0) + n[3]
        return totals


def _text_of(block: JsonObject) -> str:
    """A tool_result's content as text: a string, or a list of text blocks."""
    content = block.get("content")
    if isinstance(content, str):
        return content
    return " ".join(str(as_object(b).get("text", "")) for b in as_list(content))


def parse_stream(lines: Iterable[str]) -> Transcript:
    """Read a stream-json transcript. Lines that are not JSON are skipped: the
    stream is the CLI's, and a stray line must not cost the fixture."""
    out = Transcript()
    message_ids: list[str] = []
    for line in lines:
        try:
            event = as_object(cast(object, json.loads(line)))
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            for server in as_list(event.get("mcp_servers")):
                if as_object(server).get("name") == SERVER_NAME:
                    out.mcp_status = str(as_object(server).get("status", ""))
        elif kind == "assistant":
            message = as_object(event.get("message"))
            # Claude Code emits one event per content block, so a turn is a
            # message id, not an event.
            message_id = str(message.get("id", f"event-{len(message_ids)}"))
            if message_id not in message_ids:
                message_ids.append(message_id)
            turn = message_ids.index(message_id) + 1
            for block in (as_object(b) for b in as_list(message.get("content"))):
                if block.get("type") != "tool_use":
                    continue
                name = str(block.get("name", ""))
                if name.startswith(TOOL_PREFIX):
                    use_id, args = str(block.get("id", "")), as_object(block.get("input"))
                    out.tool_uses.append(ToolUse(id=use_id, name=name[len(TOOL_PREFIX) :], input=args, turn=turn))
                else:
                    out.foreign_tools.append(name)
        elif kind == "user":
            for block in (as_object(b) for b in as_list(as_object(event.get("message")).get("content"))):
                if block.get("type") == "tool_result" and block.get("is_error") and NOT_LOADED in _text_of(block):
                    out.not_loaded.add(str(block.get("tool_use_id", "")))
        elif kind == "result":
            out.result = event
    out.turns = len(message_ids)
    return out


def served_model(run_dir: Path, results: list[FixtureResult]) -> str | None:
    """The model Claude Code reported in its init event, from the first fixture that ran."""
    for r in results:
        stream = run_dir / r["id"] / "stream.jsonl"
        if not stream.exists():
            continue
        for line in stream.read_text().splitlines():
            try:
                event = as_object(cast(object, json.loads(line)))
            except ValueError:
                continue
            if event.get("type") == "system" and event.get("subtype") == "init" and event.get("model"):
                return str(event["model"])
    return None


def read_log(path: Path) -> list[JsonObject]:
    """The proxy's log, or [] when Claude Code never called it."""
    if not path.exists():
        return []
    return [as_object(cast(object, json.loads(line))) for line in path.read_text().splitlines() if line.strip()]


def turns_for(calls: list[JsonObject], reached: list[ToolUse]) -> list[int]:
    """The assistant turn each logged call was made in.

    Matched in order against the tool uses that reached the proxy: the first
    pending one with the same name and arguments, else the first with the same
    name. A call the transcript does not show (it should not happen) inherits the
    turn before it, so steps never run backwards.
    """
    pending = list(reached)
    turns: list[int] = []
    last = 1
    for call in calls:
        name, args = str(call.get("tool", "")), as_object(call.get("arguments"))
        match = next((u for u in pending if u.name == name and u.input == args), None)
        match = match or next((u for u in pending if u.name == name), None)
        if match is not None:
            pending.remove(match)
            last = max(last, match.turn)
        turns.append(last)
    return turns


def grade(fixture: Fixture, entries: list[JsonObject], transcript: Transcript, endpoint: Endpoint) -> FixtureResult:
    """The verdict on one Claude Code run, by the runner's rules.

    Replays the proxy's calls into a DiscoveryState: answering calls through the
    runner's `_handle_answering_call` (fed the reply the proxy already got, so
    nothing is called twice), meta-tools recorded the way the runner records
    them. Calls after the one that settled the fixture are ignored, as the
    runner would never have made them.
    """
    if transcript.mcp_status != "connected":
        raise ClaudeCodeError(f"the proxy did not connect (status {transcript.mcp_status or 'absent'})")
    denials = as_list(transcript.result.get("permission_denials"))
    if denials:
        raise ClaudeCodeError(f"Claude Code's permission layer refused {len(denials)} call(s): {denials[:2]}")
    if transcript.result.get("is_error") and transcript.subtype != "error_max_turns":
        detail = transcript.final_text or transcript.result.get("api_error_status") or transcript.subtype
        raise ClaudeCodeError(f"Claude Code ended in error ({transcript.subtype}): {detail}")

    expected_tool = fixture.get("expected_tool")
    acceptable = set(fixture.get("acceptable_tools", []))
    terminal_tools = ({expected_tool} | acceptable) if expected_tool else acceptable

    st = DiscoveryState(arm="discovery")
    surfaces = [
        _surface_tokens(cast(list[JsonObject], as_list(e.get("tools"))))
        for e in entries
        if e.get("event") == "tools_list"
    ]
    if surfaces:
        st.surface_tokens, st.surface_tokens_peak = surfaces[0], max(surfaces)
    st.tokens = transcript.tokens
    catalog: dict[str, ToolDef] = {}

    calls = [e for e in entries if e.get("event") == "call"]
    for entry, turn in zip(calls, turns_for(calls, transcript.reached), strict=True):
        if st.stop:
            break
        st.steps = max(st.steps, turn)
        if "error" in entry:
            raise ClaudeCodeError(f"the proxy's call to {entry.get('tool')} failed: {entry['error']}")
        call = ToolCall(
            id=str(entry.get("seq", "")), name=str(entry.get("tool", "")), input=as_object(entry.get("arguments"))
        )
        response = cast(McpResponse, cast(object, as_object(entry.get("response"))))

        if call["name"] in terminal_tools or call["name"] not in META_TOOLS:

            def logged(_tool: str, _args: JsonObject, response: McpResponse = response) -> McpResponse:
                return response

            _handle_answering_call(st, call, fixture, terminal_tools, "", endpoint, [], call_tool=logged)
            continue

        outcome = read_result(response)
        text = outcome.text or (f"Error: {outcome.failure}" if outcome.error else "")
        st.payload_bytes += len(text.encode("utf-8"))
        st.structured_bytes += structured_bytes(outcome)
        st.meta_calls.append(MetaCall(tool=call["name"], input=call["input"], result_preview=text[:300]))
        if call["name"] == "shopware-tool-search":
            st.record_search(outcome.envelope, expected_tool, catalog)
        if call["name"] == "shopware-toolset-enable" and outcome.ok:
            st.enabled_toolsets.append(str(call["input"].get("toolset", "")))

    if not st.stop:
        st.steps = max(st.steps, transcript.turns)
    if not st.attempted_tools:
        st.fail_reason = "step_cap" if transcript.subtype == "error_max_turns" else "no_tool_call"
    latency = round(float(cast(float, transcript.result.get("duration_ms") or 0)) / 1000, 2)
    result = settle(st, fixture, latency)
    # Not graded — they never reached the server — but the client behaviour this
    # suite exists to show: the model picked a tool Claude Code had not loaded.
    result["not_loaded"] = transcript.rejected
    return result


def mcp_config(log_path: Path, endpoint: Endpoint) -> JsonObject:
    """The `--mcp-config` for one fixture: the proxy, and nothing else.

    No credentials in it: Claude Code starts the proxy with its own environment,
    which this process loaded from `.env`. PYTHONPATH pins the proxy to this
    checkout rather than whatever `pip install -e .` points at.
    """
    args = [
        "-m",
        "eval.claude_code_proxy",
        "--endpoint",
        endpoint.name,
        "--log",
        str(log_path),
        "--protocol-version",
        endpoint.protocol_version,
    ]
    if endpoint.name == "store":
        # The driver's own token, so the carts it seeded are the ones the proxy sees.
        args += ["--context-token", endpoint.auth_headers.get("sw-context-token", "")]
    return {
        "mcpServers": {
            SERVER_NAME: {"type": "stdio", "command": sys.executable, "args": args, "env": {"PYTHONPATH": str(BASE)}}
        }
    }


def claude_command(
    prompt: str,
    *,
    model: str,
    config_path: Path,
    system_prompt_path: Path | None,
    max_turns: int,
    claude_bin: str = "claude",
) -> list[str]:
    """The `claude -p` invocation for one fixture.

    `--setting-sources ""` keeps the user's settings, hooks and plugins out;
    `--allowedTools mcp__shopware` lets every proxy tool run without a prompt,
    which is safe because the proxy is what decides what reaches the shop.
    """
    cmd = [
        claude_bin,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--mcp-config",
        str(config_path),
        "--strict-mcp-config",
        "--tools",
        "",
        "--allowedTools",
        f"mcp__{SERVER_NAME}",
        "--setting-sources",
        "",
        "--max-turns",
        str(max_turns),
        "--no-session-persistence",
    ]
    if system_prompt_path is not None:
        cmd += ["--system-prompt-file", str(system_prompt_path)]
    return cmd


@dataclass(frozen=True)
class RunContext:
    model: str
    endpoint: Endpoint
    system_prompt_path: Path | None
    run_dir: Path
    default_max_steps: int
    available_tools: set[str]
    timeout_s: float
    claude_bin: str


def skip_reason(fixture: Fixture, available_tools: set[str]) -> str:
    """Why the runner would not grade this fixture, or ''."""
    expected = fixture.get("expected_tool")
    if expected and expected not in available_tools:
        return "expected tool not registered on this instance"
    if unresolved := fixture.get("unresolved_placeholder"):
        return f"lane could not resolve {{{unresolved}}}"
    return ""


def run_fixture(fixture: Fixture, ctx: RunContext) -> FixtureResult:
    """One fixture through Claude Code: run it, keep its transcript and log, grade it."""
    if reason := skip_reason(fixture, ctx.available_tools):
        result = skipped_result(fixture, "discovery", reason)
        result["_line"] = render_line(result)
        return result
    workdir = ctx.run_dir / fixture["id"]
    workdir.mkdir(parents=True, exist_ok=True)
    log_path = workdir / "proxy.jsonl"
    log_path.unlink(missing_ok=True)
    config_path = workdir / "mcp.json"
    config_path.write_text(json.dumps(mcp_config(log_path, ctx.endpoint), indent=2))
    cmd = claude_command(
        fixture["prompt"],
        model=ctx.model,
        config_path=config_path,
        system_prompt_path=ctx.system_prompt_path,
        max_turns=int(fixture.get("max_steps", ctx.default_max_steps)),
        claude_bin=ctx.claude_bin,
    )
    WORKDIR.mkdir(parents=True, exist_ok=True)
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=WORKDIR,
            capture_output=True,
            text=True,
            timeout=ctx.timeout_s,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        (workdir / "stream.jsonl").write_text(proc.stdout)
        transcript = parse_stream(proc.stdout.splitlines())
        if not transcript.result:
            raise ClaudeCodeError(f"claude exited {proc.returncode} without a result: {proc.stderr.strip()[-300:]}")
        result = grade(fixture, read_log(log_path), transcript, ctx.endpoint)
        if not result.get("latency_s"):
            result["latency_s"] = round(time.time() - started, 2)
        result["attempts"] = 1
    except (ClaudeCodeError, subprocess.TimeoutExpired, OSError) as exc:
        result = error_result(fixture, "discovery", exc)
    result["_line"] = render_line(result)
    return result


def calls_of(run_dir: Path, fixture_id: str) -> str:
    """The tools Claude Code called, in order, with `!` on one that was not executed."""
    calls = [e for e in read_log(run_dir / fixture_id / "proxy.jsonl") if e.get("event") == "call"]
    return " > ".join(f"{e.get('tool')}{'' if e.get('executed') else '!'}" for e in calls) or "-"


def print_table(results: list[FixtureResult], run_dir: Path) -> None:
    """Per fixture, because that is how this suite is meant to be read."""
    print(f"\n{BOLD}── Claude Code, per fixture ──{RESET}\n")
    for r in results:
        if r.get("skipped"):
            verdict = "SKIP"
        elif r.get("error"):
            verdict = "ERROR"
        else:
            verdict = "PASS" if r["passed"] else "FAIL"
        reason = r.get("skip_reason") or r.get("error") or r.get("fail_reason") or ""
        print(f"  {verdict:<5} {r['id']}")
        print(f"        expected {r.get('expected_tool') or '(no tool)'}; turns {r.get('steps', 0)}; {reason}")
        print(f"        called   {calls_of(run_dir, r['id'])}")
        if not_loaded := r.get("not_loaded"):
            print(f"        refused by Claude Code, not loaded yet: {', '.join(not_loaded)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the eval fixtures through the local Claude Code CLI (advisory)")
    parser.add_argument(
        "--model", default=DEFAULT_MODEL, help=f"Claude Code model alias or name (default {DEFAULT_MODEL})"
    )
    parser.add_argument("--endpoint", choices=["admin", "store"], default="admin")
    parser.add_argument("--fixtures", help="Fixtures file (default: the runner's for --endpoint)")
    parser.add_argument("--category", help="Run only fixtures of this category")
    parser.add_argument("--id", help="Run only this fixture ID")
    parser.add_argument(
        "--max-steps", type=int, default=6, help="--max-turns per fixture (fixture max_steps overrides)"
    )
    parser.add_argument("--context-prompts", choices=sorted(PROMPT_SETS), default="all")
    parser.add_argument("--protocol-version", choices=PROTOCOL_REVISIONS, default=DEFAULT_PROTOCOL_VERSION)
    parser.add_argument(
        "--seed-lane", action="store_true", help="Let placeholder resolvers WRITE (open a cart); throwaway lanes only"
    )
    parser.add_argument(
        "--concurrency", type=int, default=1, help="Parallel claude processes (default 1: slow, and it bills your plan)"
    )
    parser.add_argument("--timeout", type=float, default=600.0, help="Seconds one claude run may take")
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--output", help="Report path (default results/eval-claude-code-<model>-<ts>.json)")
    return parser


def missing_credentials(endpoint_name: str) -> list[str]:
    required = [("SW_BASE_URL", SW_BASE_URL)]
    if endpoint_name == "store":
        required.append(("SW_SC_ACCESS_KEY", SW_SC_ACCESS_KEY))
    else:
        required += [("SW_ACCESS_KEY", SW_ACCESS_KEY), ("SW_SECRET_ACCESS_KEY", SW_SECRET_ACCESS_KEY)]
    return [name for name, value in required if not value]


def run(args: argparse.Namespace) -> int:
    endpoint_name = cast(str, args.endpoint)
    if missing := missing_credentials(endpoint_name):
        print(f"ERROR: {', '.join(missing)} is not set.", file=sys.stderr)
        return 1
    model = cast(str, args.model)
    max_steps = cast(int, args.max_steps)
    endpoint = endpoint_by_name(endpoint_name).with_protocol(cast(str, args.protocol_version))
    fixtures = load_fixtures(
        fixtures_path_for(endpoint_name, cast(str | None, args.fixtures)),
        cast(str | None, args.category),
        cast(str | None, args.id),
    )
    # Microseconds: several runs started in the same second (one per fixture, in
    # parallel) otherwise shared a run dir and overwrote each other's report.
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    run_dir = BASE / "results" / f"claude-code-{ts}"
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"{BOLD}Shopware MCP eval through Claude Code (advisory, not comparable with the gated arms){RESET}")
    print(f"Server:   {SW_BASE_URL}  ({endpoint.name} endpoint, MCP {endpoint.protocol_version})")
    print(f"Model:    {model}")
    print(f"Fixtures: {len(fixtures)}")
    print(f"Run dir:  {run_dir}")

    system_prompt, inventory = fetch_system_prompt(endpoint, prompt_set=cast(str, args.context_prompts))
    system_prompt_path: Path | None = None
    if system_prompt:
        system_prompt_path = run_dir / "system-prompt.txt"
        system_prompt_path.write_text(system_prompt)
    available = probe_catalogue(endpoint)
    apply_substitutions(fixtures, resolve_lane_substitutions(fixtures, endpoint, seed_lane=cast(bool, args.seed_lane)))

    ctx = RunContext(
        model=model,
        endpoint=endpoint,
        system_prompt_path=system_prompt_path,
        run_dir=run_dir,
        default_max_steps=max_steps,
        available_tools=available,
        timeout_s=cast(float, args.timeout),
        claude_bin=cast(str, args.claude_bin),
    )
    concurrency = cast(int, args.concurrency)
    results = run_fixtures_concurrently(fixtures, lambda f: run_fixture(f, ctx), concurrency)
    for r in results:
        if concurrency <= 1:  # the pool prints progress itself only when it runs several
            print(f"  {r.get('_line', '')}")
        r.pop("_line", None)
    # The alias asked for (`sonnet`) is not what answered; the transcript says what did.
    model = served_model(run_dir, results) or model

    print_single_mode(results, "discovery")
    print_discovery_block(results)
    print_table(results, run_dir)

    report = build_report(
        PROVIDER,
        model,
        fixtures,
        results,
        system_prompt is not None,
        max_steps,
        None,
        inventory,
        endpoint.protocol_version,
    )
    output = Path(cast(str | None, args.output) or BASE / "results" / f"eval-{PROVIDER}-{model}-{ts}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2))
    print(f"\nReport saved: {output}")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(build_parser().parse_args(argv))
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except Exception:  # noqa: BLE001 — a crash is reported, not swallowed into a verdict
        traceback.print_exc()
        return 3


if __name__ == "__main__":
    sys.exit(main())
