#!/usr/bin/env python3
"""Prove one tool actually executes before spending an LLM budget on the suite.

This exists because of a specific failure that went unnoticed for the entire
life of the Store suite: every UCP runtime tool rejected every call, and the
suite still reported a pass rate. Selection-only grading cannot tell "the model
picked the right tool" from "the model picked the right tool and the server
refused it", so 42 fixtures graded green while nothing underneath them ran.

Execution (Phase 3) turned those into failures rather than silence, but a failure
that shows up as 42 red fixtures is still the wrong shape: it costs a full LLM
pass to learn something one call would have told us, and it reads as a
tool-quality result when it is an environment problem.

So: call one read-only tool directly, no model involved, and fail loudly with a
diagnosis. Runs in about a second and costs nothing.
"""

import argparse
import json
import sys
import time
from typing import cast

import requests

import mcp_client as mc
import toolclass
import ucp_signing
from eval.result_schema import JsonObject, McpResponse, as_list, as_object
from mcp_result import read_result
from ucp import AGENT_PROFILE_PATH, agent_header, platform_profile_gaps, profile_uri_for

# A read-only tool per endpoint whose success proves the whole chain works:
# session, toolset enable, argument validation, and — on store — the UCP-Agent
# header, its profile fetch, and both allowlists.
#
# The store query is a placeholder: run() replaces it with a product name
# discovered from the Store API (see discover_store_query), so the probe searches
# something the shop actually has rather than an invented word.
PROBES: dict[str, tuple[str, JsonObject]] = {
    "store": ("search_catalog", {"catalog": {"query": "test"}}),
    "admin": ("shopware-entity-search", {"entity": "product", "limit": 1}),
}

# The store path does not stop at search. Once search returns a product it takes
# that product's id and looks it up, because lookup fails differently: search
# tolerates a query that matches nothing (empty is a valid answer), while lookup
# needs a real id and is exactly what the pinned agentic-commerce branch was
# fixing. The id comes from search's own result, not the Store API, because UCP
# may namespace product ids differently — this mirrors functional/journeys.py.
STORE_LOOKUP_TOOL = "lookup_catalog"

# The Store API product-listing route, called with the sales-channel access key
# the store endpoint already uses.
STORE_PRODUCT_ROUTE = "/store-api/product"

# Error text -> what is actually wrong and where to fix it. Every one of these
# cost at least one debugging round to identify the first time.
DIAGNOSES = (
    (
        # ucp-php-sdk#108 gave this failure a typed exception, so it now arrives as
        # a real UCP error naming the URI instead of a bare `internal`. Matching it
        # here is what turns "No known diagnosis" into the one thing worth knowing:
        # the SERVER has to reach that URI, and it does not share this machine's
        # network. Measured on a proxied lane — the runner fetched the profile fine
        # while the server got "Failed to connect to trunk.localhost port 8088".
        "could not be fetched",
        "The SERVER could not fetch the profile URI. It does that mid-request over "
        "its own network, so a containerised or proxied instance does not share this "
        "machine's view: inside a container the shop is usually its own "
        "http://localhost:<internal-port>, not the published host:port. Point "
        "UCP_PROFILE_URI at a URL the server can reach — and note the SDK's "
        "development-mode check accepts only bare localhost/127.0.0.1/::1, so a "
        "`<shop>.localhost` host is rejected before any fetch is attempted "
        "(ucp-php-sdk#108 documents that half as unfixed).",
    ),
    (
        # SDK v1 validates the fetched profile as a PLATFORM profile. The shop's
        # own /.well-known/ucp is a business profile, whose payment handlers may
        # omit `schema`, so sending it as the agent's answers 422 with this text.
        "violates the ucp profile schema",
        "The server fetched the profile URI and it is not a valid UCP platform profile. "
        "The shop's own /.well-known/ucp is a BUSINESS profile and fails here (its payment "
        "handlers lack `schema`). Publish the suite's agent profile with "
        "`python -m ucp --public-dir <shopware>/public` and point UCP_PROFILE_URI at "
        f"<a URL the server reaches>{AGENT_PROFILE_PATH}.",
    ),
    (
        # SDK v1 parses UCP-Agent as an RFC 8941 dictionary.
        "carries no profile=",
        "The UCP-Agent header is not an RFC 8941 dictionary with a `profile` member. It must be "
        '`profile="<url>"`, with no bare token in front — see ucp.agent_header.',
    ),
    (
        "ucp-agent header",
        "The client sent no UCP-Agent header. See ucp.agent_header — mcp_client "
        "should be building one for every store endpoint.",
    ),
    (
        "plain http is only allowed",
        "The profile URI is http and its host is not exactly localhost/127.0.0.1/::1. "
        "Either point APP_URL at localhost, or set "
        "SWAG_AGENTIC_COMMERCE_UCP_PROFILE_FETCHING_DEVELOPMENT_MODE=1 and use a host "
        "the SDK's isLocalHost() accepts — it does not accept `.localhost` subdomains.",
    ),
    (
        "platform profile host",
        "The profile URI's host is not in platformAllowlist, which falls back to the "
        "host of the incoming request. Either serve the profile on the same host the "
        "suite calls, or set it explicitly: "
        "bin/console ucp:config:set --sales-channel=<id> --platform-allowlist=<host>",
    ),
    (
        "agent",
        "The profile host is not in agentAllowlist. Set it with: "
        "bin/console ucp:config:set --sales-channel=<id> --agent-allowlist=<host>",
    ),
    (
        "missing signature headers",
        "signaturePolicy is 'strict' — its default — so every UCP call must carry RFC 9421 "
        "HTTP message signatures, and this one went out unsigned: there is no signing key "
        "(publish the profile with `python -m ucp --public-dir ...`, which creates one), or "
        "it is the journey's deliberately unsigned guest. The suite expects 'log' on a "
        "throwaway instance: bin/console ucp:config:set --sales-channel=<id> --signature-policy=log",
    ),
    (
        "idempotency key is required",
        'A mutating call went out without meta["idempotency-key"]. See ucp.call_arguments.',
    ),
    (
        "internal",
        # This advice described the world before agentic-commerce#160 and SDK 0.0.4,
        # and both halves of it were falsified by them. Kept as a correction rather
        # than a rewrite, because the OLD text is what a reader will find quoted in
        # older notes:
        #
        #   was: "the MCP error body has no code and no severity"
        #   now: it carries both, from UcpErrorDescriptor (SDK 0.0.4), the same
        #        mapping the REST ExceptionListener reads. So the two transports no
        #        longer describe one exception differently.
        #
        #   was: "nothing is logged for the MCP path ... takes no logger"
        #   now: UcpMcpToolContext takes a LoggerInterface and logs EVERY throwable
        #        as 'UCP MCP tool call failed.' with the throwable attached, before
        #        flattening the response.
        #
        # `internal` is therefore both rarer and more informative than it was: a
        # Shopware 4xx now passes its own message through, so a bare `internal` means
        # a genuinely unexpected throwable rather than "any failure at all".
        "`internal` now means a genuinely unmodelled exception: since "
        "agentic-commerce#160 the MCP body carries `code` and `severity` from the "
        "SDK's UcpErrorDescriptor, and a Shopware 4xx passes its message through, so "
        "the domain failures that used to land here name themselves. The generic "
        "message is deliberate (do not leak internals to an unauthenticated client), "
        "but the throwable IS logged now — 'UCP MCP tool call failed.' with the "
        "exception attached.\n"
        "  Causes seen so far, most common first:\n"
        "  1. The lane is running APP_ENV=test. The plugin then wires "
        "StaticAgentProfileFetcher, a PHPUnit double that throws "
        "'No profile configured' unless a test called setProfile(). No configuration "
        "can fix this — use dev or prod.\n"
        "  2. The server cannot fetch the profile URI from where it runs — a published "
        "host:port is not necessarily reachable from inside a container.\n"
        "  To see the real exception: check var/log (dev writes dev-<date>.log; under "
        "`symfony server:start` also look in $HOME/.config/symfony-cli/log).\n"
        "  BUT absence from var/log does not mean it was not logged: core's "
        "ErrorCodeLogLevelHandler downgrades a long list of error codes to `notice` "
        "via shopware.logger.error_code_log_levels, which in prod falls below the "
        "file handler's threshold. CHECKOUT__ORDER_CUSTOMER_NOT_LOGGED_IN is one.",
    ),
)


def diagnose(error: str | None) -> str:
    """Map a failure to its cause. Pure, so the table is testable without a server.

    `None` reaches here from callers that have no failure to report."""
    lowered = (error or "").lower()
    for marker, advice in DIAGNOSES:
        if marker in lowered:
            return advice
    return "No known diagnosis. Check the server log for the underlying exception."


def _first_product_name(body: object) -> str:
    """Pull the first product name out of a Store API listing response.

    The store-api serializes an EntitySearchResult's `elements` as a list, but a
    dict-of-values is tolerated rather than assuming one shape.

    `translated.name` before `name`: a variant inherits its name, so its own
    `name` is null and only the translated one is set. On a shop whose first
    listed product is a variant, reading `name` alone found nothing and the
    probe fell back to a query that matched nothing, so lookup never ran.
    """
    raw = as_object(body).get("elements")
    # as_object first, then values(): isinstance on an `object` narrows to
    # dict[Unknown, Unknown], which poisons everything downstream.
    keyed = as_object(raw)
    elements = list(keyed.values()) if keyed else as_list(raw)
    for item in elements:
        product = as_object(item)
        name = str(as_object(product.get("translated")).get("name") or product.get("name") or "").strip()
        if name:
            return name
    return ""


def _product_id_from_search(envelope: JsonObject) -> str:
    """The first product id in a catalog-search result, or empty.

    Catalog-search wraps its payload as `{"data": {"products": [...]}}` and each
    product carries a UCP-native `id` — the value catalog-lookup's `ids` accepts.
    A malformed or empty result degrades to "" so the caller skips the lookup
    probe rather than sending a lookup nothing can resolve.
    """
    products = as_list(as_object(envelope.get("data")).get("products"))
    if not products:
        return ""
    return str(as_object(products[0]).get("id") or "").strip()


def discover_store_query(default: str) -> tuple[str, str]:
    """A real product name to probe catalog-search with, or the default.

    Searching a made-up term is a legitimate empty result, not a failure — but a
    probe that searches a word the shop may not have proves less than one
    grounded in a product it does, and a zero-match code path is a candidate for
    the uninformative `internal` this suite keeps hitting. The store endpoint already
    authenticates with a sales-channel key, so use it to ask the Store API for
    one product name and probe with that.

    Returns (query, note). Every failure degrades to `default` with a note saying
    why, so this can only make the probe better, never block it.
    """
    if not mc.SW_SC_ACCESS_KEY:
        return default, f"no SW_SC_ACCESS_KEY, so probing with the default query {default!r}"
    url = f"{mc.SW_BASE_URL}{STORE_PRODUCT_ROUTE}"
    try:
        resp = requests.post(
            url,
            headers={"Content-Type": "application/json", "sw-access-key": mc.SW_SC_ACCESS_KEY},
            json={"limit": 1, "includes": {"product": ["name", "translated"]}},
            timeout=10,
        )
        resp.raise_for_status()
        body = cast(object, resp.json())
    except (requests.RequestException, ValueError) as exc:
        return default, f"Store API product listing failed ({type(exc).__name__}), probing with {default!r}"

    name = _first_product_name(body)
    if not name:
        return default, f"Store API returned no product, probing with {default!r}"
    return name, f"grounded in a real product: {name!r}"


def _execute(
    session_id: str, tool: str, args: JsonObject, endpoint: mc.Endpoint
) -> tuple[str, str, float, McpResponse]:
    """Run one probe. Returns (error, result_text, elapsed, raw_response).

    Timed, because duration separates two failures that look identical from the
    client: a request the server rejected outright, and one where the server
    blocked trying to fetch something. UCP fetches the profile URI mid-request,
    so if the shop's own URL is served by a worker pool with nothing spare, it
    waits on itself. Sub-second means rejected; multi-second means blocked.
    """
    prepared, _ = toolclass.prepare_call(tool, args)
    started = time.monotonic()
    response = mc.mcp_call(session_id, tool, prepared, endpoint)
    elapsed = time.monotonic() - started
    # `failure` covers the in-band `{"success": false}` too, which arrives as
    # HTTP 200 with no transport error: checking the transport alone would pass
    # every rejected call.
    outcome = read_result(response)
    return outcome.failure, outcome.text, elapsed, response


def _report_failure(
    endpoint_name: str, label: str, error: str, elapsed: float, text: str, response: McpResponse
) -> None:
    print(f"FAILED — {label} did not execute after {elapsed:.2f}s.\n  error: {error}\n  cause: {diagnose(error)}")

    # "Error while executing tool" is the MCP layer's generic wrapper, which it
    # uses whenever an exception escapes the tool rather than being returned
    # in-band. It carries none of the underlying message, so the diagnosis table
    # has nothing to match on and the run is a dead end. Two CI runs were spent
    # that way. Dump everything the response actually carries, so the next
    # occurrence is diagnosed from the log rather than from a local re-creation
    # that may not reproduce it.
    print("\n  --- raw response, for the cases the table cannot name ---")
    print(f"  result text: {(text or '(empty)')[:1000]}")
    print(f"  jsonrpc error: {json.dumps(response.get('error'), indent=2)[:1000]}")
    print(f"  full result: {json.dumps(response.get('result'), indent=2)[:1000]}")

    if endpoint_name == "store":
        print(profile_report(error))


def run(endpoint_name: str) -> int:
    endpoint = mc.endpoint_by_name(endpoint_name)
    session_id, _ = mc.mcp_init(endpoint)
    mc.enable_all_toolsets(session_id, endpoint)

    if endpoint_name != "store":
        tool, args = PROBES[endpoint_name]
        print(f"Preflight: {tool} on the {endpoint_name} endpoint ({endpoint.url})", flush=True)
        error, text, elapsed, response = _execute(session_id, tool, args, endpoint)
        if not error:
            print(f"OK — {tool} executed and returned a result ({len(text)} bytes) in {elapsed:.2f}s.")
            return 0
        _report_failure(endpoint_name, tool, error, elapsed, text, response)
        return 1

    search_tool, search_args = PROBES["store"]
    print(f"Preflight: {search_tool} on the store endpoint ({endpoint.url})", flush=True)
    print(f"  UCP-Agent: {agent_header(mc.SW_BASE_URL)}", flush=True)
    key = ucp_signing.load_key()
    signing = f"signed, keyid {ucp_signing.thumbprint(key)}" if key else f"UNSIGNED, no key at {ucp_signing.key_file()}"
    print(f"  Requests: {signing}", flush=True)
    catalog = as_object(search_args.get("catalog"))
    query, note = discover_store_query(str(catalog.get("query", "test")))
    print(f"  probe query: {query!r} — {note}", flush=True)

    failures = 0

    # 1) Search, grounded in a real product name, and keep the id it returns.
    error, text, elapsed, response = _execute(
        session_id, search_tool, {**search_args, "catalog": {**catalog, "query": query}}, endpoint
    )
    product_id = ""
    if error:
        failures += 1
        _report_failure("store", f"{search_tool} (query {query!r})", error, elapsed, text, response)
    else:
        product_id = _product_id_from_search(read_result(response).envelope)
        found = f"; first product id {product_id}." if product_id else " (no product in the result to look up)."
        print(f"OK — {search_tool} executed and returned a result ({len(text)} bytes) in {elapsed:.2f}s{found}")

    # 2) Look that product up by its real id — the tool search cannot stand in for.
    if product_id:
        lookup: JsonObject = {"catalog": {"ids": [product_id]}}
        error, text, elapsed, response = _execute(session_id, STORE_LOOKUP_TOOL, lookup, endpoint)
        if error:
            failures += 1
            _report_failure("store", f"{STORE_LOOKUP_TOOL} (ids {product_id})", error, elapsed, text, response)
        else:
            print(f"OK — {STORE_LOOKUP_TOOL} executed and returned a result ({len(text)} bytes) in {elapsed:.2f}s.")

    return 1 if failures else 0


VALID_PROFILE = "valid UCP platform profile"


def probe_profile(uri: str) -> tuple[int | None, str]:
    """Fetch the UCP profile URI and say whether it is one.

    Returns (status, verdict). A status alone is not enough: a Shopware error
    page is served as 200 with HTML, and 404 and "valid" are both plausible.
    """
    try:
        response = requests.get(uri, timeout=10)
    except requests.RequestException as exc:
        return None, f"unreachable ({type(exc).__name__})"
    if response.status_code != 200:
        return response.status_code, "not a profile — the server answered, but not with one"
    try:
        body = cast(object, response.json())
    except ValueError:
        return 200, "200 but not JSON — almost certainly an error page"
    if "ucp" not in as_object(body):
        return 200, "200 and JSON, but no `ucp` key — not a UCP profile"
    gaps = platform_profile_gaps(body)
    if gaps:
        return 200, f"a UCP profile, but not a platform one ({'; '.join(gaps[:3])})"
    return 200, VALID_PROFILE


def profile_report(error: str) -> str:
    """Resolve the one cause the error text can never name.

    `internal` means an exception escaped the tool. Since agentic-commerce#160 the
    response does carry `code` and `severity` and the throwable IS logged, so this
    is no longer the information-free signal it was — but `internal_error` still
    names a class rather than a cause, and the profile fetch is the one cause the
    error text can never point at. Measured against a live lane: a valid profile
    answers in ~0.16s, a 404 fails in ~0.19s with exactly this error, and CI failed
    in 0.14s.

    The server fetches this URI itself, mid-request, which is why the URI has to
    be one the SERVER can reach and why a published host:port is not automatically
    it. This function probes it from HERE, which is a different question — see the
    note it prints when the two can disagree.
    """
    uri = profile_uri_for(mc.SW_BASE_URL)
    status, verdict = probe_profile(uri)
    lines = ["\n  --- the UCP profile the server has to fetch ---", f"  {uri} -> {status or 'no response'}: {verdict}"]
    if status is None:
        # Measured: UCP_PROFILE_URI=http://localhost:8000/... is right for a
        # containerised lane and unreachable from the host running this. Calling
        # that "the cause" sent the reader to fix a URI that worked.
        lines.append(
            "  Unreachable FROM HERE, which does not settle whether the server reaches it: "
            "inside a container the shop is usually its own http://localhost:<internal-port>. "
            "Check from the server, e.g. `curl` inside the web container."
        )
    elif verdict != VALID_PROFILE:
        lines.append(
            "  This is the cause. The server fetches that URI while handling the call, and a "
            "failure there escapes as a bare `internal`. Point UCP_PROFILE_URI at a URL the "
            "SERVER can reach that serves a real profile."
        )
    elif "internal" in error.lower():
        # This used to read "the profile is fine, so `internal` is something else",
        # which sent a real investigation down the wrong path for an afternoon. The
        # probe above ran from the machine running the eval; the fetch that matters
        # runs inside the server. Reproduced on a proxied local lane, where the
        # runner got a valid 200 and the server got, from its own network:
        #
        #   TransportException: Failed to connect to trunk.localhost port 8088
        #   for "http://trunk.localhost:8088/.well-known/ucp"
        #
        # The SDK throws a plain \RuntimeException/TransportException there rather
        # than a UcpException, so the plugin's failure() flattens it to `internal`
        # (HttpAgentProfileFetcher::fetch, UcpMcpToolContext).
        lines.append(
            f"  Reachable FROM HERE — which is not the question. The server fetches {uri} "
            "over its own network, and a containerised or proxied instance does not share "
            "this one. That fetch failing is one known cause of `internal`."
        )
        lines.append(
            # This used to advise going over REST "because that path is not swallowed".
            # It is: REST answers the same call with a bare 'Internal server error.',
            # measured. REST is still worth running — it gives an HTTP status, so a 422
            # or 424 separates a validation or profile fault from a true 500 — but it
            # will not hand over the exception, and reading the log is what does.
            "  Next: run the same operation over REST for an HTTP status, which MCP does not "
            f"give you: POST {mc.SW_BASE_URL}/ucp/v1/catalog/search with the same "
            "sw-access-key and UCP-Agent headers. Its body is flattened the same way, so for "
            "the exception itself read var/log/<env>-<date>.log — and under "
            "`symfony server:start` also $HOME/.config/symfony-cli/log."
        )
        lines.append(
            "  Then point UCP_PROFILE_URI at a URL the SERVER can reach (inside a container "
            "that is usually its own http://localhost:<internal-port>), and expect the next "
            "error to be a real one — an allowlist or signature verdict rather than `internal`."
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--endpoint", choices=sorted(PROBES), default="store")
    return run(cast(str, parser.parse_args().endpoint))


if __name__ == "__main__":
    sys.exit(main())
