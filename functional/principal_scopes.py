"""What one privilege or one resource changes for a principal (MCP iteration 5).

The allowlist matrix (runner.verify_allowlist_matrix) varies which tools a
principal may call. This varies what its role and its resource allowlist let a
call do, with throwaway principals that differ in exactly one of them. Every
write is a dry run, so nothing is written.

  per mode        entity-upsert needs `create` for mode=create and `update` for
                  mode=update, whatever the record (shopware/shopware#23716): a
                  role with one of them may preview its mode and is refused the
                  other with `missing_privilege` naming it
  per id          mode=upsert needs `create` for a new id and `update` for a
                  stored one
  no id oracle    a caller with neither gets the same refusal, naming both, for
                  a stored and a missing id, so it cannot learn which ids exist
                  (39bd4a409ac)
  sync batch      entity-sync previews a batch the role may write, and refuses
                  the whole batch, naming the missing privilege, when one of its
                  operations needs another entity's create or the delete the
                  role does not hold
  DAL details     a refusal the DAL raises, for a nested record of another
                  entity, names the privilege in `details.privileges`, like one
                  the tool executor raises (84a073c5ff6)
  resources       an allowlist holding one concrete URI of the OpenAPI entity
                  template keeps the template in resources/templates/list,
                  completes only that entity, and reads only that one; an empty
                  resource list hides the template (eba1c614b07). The capabilities
                  route the Administration saves an allowlist from lists the
                  template, so it can be granted at all

`debug:mcp` lists the templates of one integration's allowlist too
(5d23ccb0264); it is a console command and not reachable from here.
"""

import json
import secrets
from collections.abc import Callable

import lane
from eval.result_schema import JsonObject, as_list, as_object
from functional.principals import (
    SCOPED_RESOURCE,
    WRITE_ENTITY,
    AdminApi,
    Principal,
    ProvisioningFailed,
    Scoped,
    scoped_principals,
)
from functional.reporting import Reporter
from mcp_client import (
    ALL_TOOLSETS,
    Endpoint,
    admin_endpoint,
    mcp_call,
    mcp_init,
    mcp_read_resource,
    mcp_request,
    mcp_tools_list_all,
)
from mcp_result import ToolOutcome, read_result

UPSERT = "shopware-entity-upsert"
SYNC = "shopware-entity-sync"
TEMPLATE = "shopware://openapi/admin/entity/{entity}"
SCOPED_ENTITY = SCOPED_RESOURCE.rsplit("/", 1)[1]
OTHER_RESOURCE = "shopware://openapi/admin/entity/category"
# A prefix of readable entities (category, category_tag) the allowlist does not grant.
OTHER_PREFIX = "cat"
CREATE = f"{WRITE_ENTITY}:create"
UPDATE = f"{WRITE_ENTITY}:update"

CREATE_ONLY_CREATES = f"write privileges: {CREATE} alone may preview mode=create of a new record (admin)"
CREATE_ONLY_NO_UPDATE = f"write privileges: {CREATE} alone is refused mode=update, naming {UPDATE} (admin)"
UPDATE_ONLY_UPDATES = f"write privileges: {UPDATE} alone may preview mode=update of a stored record (admin)"
UPDATE_ONLY_NO_CREATE = f"write privileges: {UPDATE} alone is refused mode=create, naming {CREATE} (admin)"
UPSERT_BY_ID = f"write privileges: mode=upsert needs {CREATE} for a new id and {UPDATE} for a stored one (admin)"
NO_ID_ORACLE = "write privileges: without create and update, a stored and a missing id get the same refusal (admin)"
DAL_DETAILS = "write privileges: a refusal from the DAL names the privilege in details.privileges (admin)"
SYNC_BATCH = "write privileges: entity-sync refuses a whole batch, naming what one operation lacks (admin)"
WRITE_LABELS = (
    CREATE_ONLY_CREATES,
    CREATE_ONLY_NO_UPDATE,
    UPDATE_ONLY_UPDATES,
    UPDATE_ONLY_NO_CREATE,
    UPSERT_BY_ID,
    NO_ID_ORACLE,
    DAL_DETAILS,
    SYNC_BATCH,
)

TEMPLATE_KEPT = "resource allowlist: a concrete URI keeps its template in resources/templates/list (admin)"
TEMPLATE_HIDDEN = "resource allowlist: no resource hides the entity template (admin)"
COMPLETION = "resource allowlist: completion offers only the allowlisted entity (admin)"
READ = "resource allowlist: resources/read serves the allowlisted entity and refuses another (admin)"
CAPABILITIES = "resource allowlist: the capabilities route lists the entity template (admin)"
RESOURCE_LABELS = (TEMPLATE_KEPT, TEMPLATE_HIDDEN, COMPLETION, READ, CAPABILITIES)

LABELS = WRITE_LABELS + RESOURCE_LABELS

NEEDS_PROVISIONING = "needs --provision-principals: it creates roles and integrations that differ in one privilege"
PREDATES_MODE = (
    "this server's entity-upsert has no 'mode' parameter: "
    "shopware/shopware#22035 (MCP iteration 5) is not on this build"
)


def verify_principal_scopes(rep: Reporter, endpoint: Endpoint, provision: bool) -> None:
    rep.section("Write privileges and resource allowlist (admin)")
    if not provision:
        for label in LABELS:
            rep.check_skip(label, NEEDS_PROVISIONING)
        return
    try:
        api = AdminApi(
            endpoint.base_url, endpoint.auth_headers["sw-access-key"], endpoint.auth_headers["sw-secret-access-key"]
        )
        with scoped_principals(api) as scoped:
            check_writes(rep, endpoint, scoped)
            check_resources(rep, endpoint, api, scoped)
    except ProvisioningFailed as exc:
        rep.check_fail(CREATE_ONLY_CREATES, f"could not provision the principals: {exc}")


def as_endpoint(principal: Principal, endpoint: Endpoint) -> Endpoint:
    return admin_endpoint(principal.access_key, principal.secret_key, base_url=endpoint.base_url).with_protocol(
        endpoint.protocol_version
    )


def refused_naming(outcome: ToolOutcome, privileges: list[str]) -> str | None:
    """None when `outcome` is `missing_privilege` naming exactly `privileges` in its details."""
    if outcome.error is None:
        return f"accepted, expected missing_privilege: {outcome.text[:200]}"
    if outcome.error.code != "missing_privilege":
        return f"{outcome.error.code}, expected missing_privilege: {outcome.error.message[:200]}"
    named = [str(p) for p in as_list(outcome.error.details.get("privileges"))]
    if named != privileges:
        return f"details.privileges {named}, expected {privileges}: {outcome.error.message[:200]}"
    return None


def accepted(outcome: ToolOutcome, operation: str) -> str | None:
    """None when a dry run went through and reports `operation`."""
    if outcome.error is not None:
        return f"refused: {outcome.error.code}: {outcome.error.message[:200]}"
    if f'"{operation}"' not in outcome.text:
        return f"no {operation} reported: {outcome.text[:200]}"
    return None


def _upsert_has_mode(session: str, endpoint: Endpoint) -> bool:
    for tool in mcp_tools_list_all(session, endpoint=endpoint.with_toolsets(ALL_TOOLSETS)):
        if tool.get("name") == UPSERT:
            return "mode" in as_object(as_object(tool.get("inputSchema")).get("properties"))
    return False


def check_writes(rep: Reporter, endpoint: Endpoint, scoped: Scoped) -> None:
    suite_session, _ = mcp_init(endpoint=endpoint)
    if not _upsert_has_mode(suite_session, endpoint):
        for label in WRITE_LABELS:
            rep.check_skip(label, PREDATES_MODE)
        return
    stored = lane.first_entity_id(suite_session, endpoint, WRITE_ENTITY)
    if not stored:
        for label in WRITE_LABELS:
            rep.check_skip(label, f"no {WRITE_ENTITY} on this lane to write against")
        return
    new, missing = secrets.token_hex(16), secrets.token_hex(16)

    def upserter(principal: Principal) -> Callable[..., ToolOutcome]:
        ep = as_endpoint(principal, endpoint).with_toolsets(ALL_TOOLSETS)
        session, _ = mcp_init(endpoint=ep)

        def upsert(payload: JsonObject, mode: str = "") -> ToolOutcome:
            args: JsonObject = {"entity": WRITE_ENTITY, "payload": json.dumps(payload), "dryRun": True}
            if mode:
                args["mode"] = mode
            return read_result(mcp_call(session, UPSERT, args, endpoint=ep))

        return upsert

    def record(record_id: str) -> JsonObject:
        return {"id": record_id, "name": "mcp-evals probe", "taxRate": 3}

    def report(label: str, *problems: str | None) -> None:
        found = [p for p in problems if p]
        if found:
            rep.check_fail(label, "; ".join(found))
        else:
            rep.check_pass(label)

    create_only, update_only = upserter(scoped.create_only), upserter(scoped.update_only)
    report(CREATE_ONLY_CREATES, accepted(create_only(record(new), "create"), "insert"))
    report(CREATE_ONLY_NO_UPDATE, refused_naming(create_only({"id": stored, "name": "x"}, "update"), [UPDATE]))
    report(UPDATE_ONLY_UPDATES, accepted(update_only({"id": stored, "name": "x"}, "update"), "update"))
    report(UPDATE_ONLY_NO_CREATE, refused_naming(update_only(record(new), "create"), [CREATE]))
    report(
        UPSERT_BY_ID,
        _labelled("create, new id", accepted(create_only(record(new)), "insert")),
        _labelled("create, stored id", refused_naming(create_only({"id": stored, "name": "x"}), [UPDATE])),
        _labelled("update, stored id", accepted(update_only({"id": stored, "name": "x"}), "update")),
        _labelled("update, new id", refused_naming(update_only(record(new)), [CREATE])),
    )

    neither = upserter(scoped.neither)
    on_stored, on_missing = neither({"id": stored, "name": "x"}), neither(record(missing))
    same = None
    if on_stored.error and on_missing.error and on_stored.error.message != on_missing.error.message:
        same = f"stored id: {on_stored.error.message[:120]}; missing id: {on_missing.error.message[:120]}"
    report(
        NO_ID_ORACLE,
        _labelled("stored id", refused_naming(on_stored, [CREATE, UPDATE])),
        _labelled("missing id", refused_naming(on_missing, [CREATE, UPDATE])),
        same,
    )

    # The role holds every privilege the executor checks for tax, so the refusal
    # for the nested tax_rule can only come from the DAL.
    nested = {
        "id": stored,
        "rules": [{"taxRuleTypeId": secrets.token_hex(16), "countryId": secrets.token_hex(16), "taxRate": 5}],
    }
    report(DAL_DETAILS, refused_naming(upserter(scoped.both)(nested), [f"{WRITE_ENTITY}_rule:create"]))
    report(SYNC_BATCH, *check_sync_batch(endpoint, scoped.create_only, new))


def check_sync_batch(endpoint: Endpoint, create_only: Principal, new: str) -> list[str | None]:
    """A role with tax:create alone: its own insert passes, a batch that also
    needs product_manufacturer:create or tax:delete is refused as a whole."""
    ep = as_endpoint(create_only, endpoint).with_toolsets(ALL_TOOLSETS)
    session, _ = mcp_init(endpoint=ep)

    def sync(*extra: JsonObject) -> ToolOutcome:
        own: JsonObject = {
            "entity": WRITE_ENTITY,
            "action": "upsert",
            "payload": [{"id": new, "name": "mcp-evals probe", "taxRate": 3}],
        }
        args: JsonObject = {"operations": json.dumps([own, *extra]), "dryRun": True}
        return read_result(mcp_call(session, SYNC, args, endpoint=ep))

    brand: JsonObject = {"entity": "product_manufacturer", "action": "upsert", "payload": [{"name": "mcp-evals"}]}
    delete: JsonObject = {"entity": WRITE_ENTITY, "action": "delete", "payload": [{"id": secrets.token_hex(16)}]}
    return [
        _labelled("own insert", accepted(sync(), "insert")),
        _labelled("with a brand", refused_naming(sync(brand), ["product_manufacturer:create"])),
        _labelled("with a delete", refused_naming(sync(delete), [f"{WRITE_ENTITY}:delete"])),
    ]


def _labelled(what: str, problem: str | None) -> str | None:
    return f"{what}: {problem}" if problem else None


def templates(session: str, endpoint: Endpoint) -> list[str]:
    resp = mcp_request(session, "resources/templates/list", {}, endpoint=endpoint)
    if "error" in resp:
        raise RuntimeError(f"resources/templates/list failed: {as_object(resp.get('error')).get('message')}")
    result = as_object(resp.get("result"))
    return [str(as_object(t).get("uriTemplate", "")) for t in as_list(result.get("resourceTemplates"))]


def completions(session: str, endpoint: Endpoint, value: str) -> list[str]:
    params: JsonObject = {
        "ref": {"type": "ref/resource", "uri": TEMPLATE},
        "argument": {"name": "entity", "value": value},
    }
    resp = mcp_request(session, "completion/complete", params, endpoint=endpoint)
    if "error" in resp:
        raise RuntimeError(f"completion/complete failed: {as_object(resp.get('error')).get('message')}")
    return [str(v) for v in as_list(as_object(as_object(resp.get("result")).get("completion")).get("values"))]


def check_resources(rep: Reporter, endpoint: Endpoint, api: AdminApi, scoped: Scoped) -> None:
    caps = api.call("GET", "/api/_action/mcp/capabilities")
    uris = [str(as_object(r).get("uri", "")) for r in as_list(caps.get("resources"))]
    if TEMPLATE in uris:
        rep.check_pass(CAPABILITIES)
    else:
        rep.check_fail(CAPABILITIES, f"{TEMPLATE} not among {len(uris)} resources")

    one = as_endpoint(scoped.one_resource, endpoint)
    none = as_endpoint(scoped.no_resource, endpoint)
    one_session, _ = mcp_init(endpoint=one)
    none_session, _ = mcp_init(endpoint=none)
    try:
        kept, hidden = templates(one_session, one), templates(none_session, none)
        offered, other = completions(one_session, one, ""), completions(one_session, one, OTHER_PREFIX)
    except RuntimeError as exc:
        for label in (TEMPLATE_KEPT, TEMPLATE_HIDDEN, COMPLETION):
            rep.check_fail(label, str(exc))
    else:
        if TEMPLATE in kept:
            rep.check_pass(TEMPLATE_KEPT)
        else:
            rep.check_fail(TEMPLATE_KEPT, f"{TEMPLATE} missing from {kept}")
        if TEMPLATE in hidden:
            rep.check_fail(TEMPLATE_HIDDEN, f"{TEMPLATE} listed for an allowlist without resources: {hidden}")
        else:
            rep.check_pass(TEMPLATE_HIDDEN)
        if offered == [SCOPED_ENTITY] and other == []:
            rep.check_pass(COMPLETION)
        else:
            rep.check_fail(
                COMPLETION,
                f"offered {offered[:5]} for '' and {other[:5]} for {OTHER_PREFIX!r}, "
                f"expected [{SCOPED_ENTITY!r}] and []",
            )

    served = mcp_read_resource(one_session, SCOPED_RESOURCE, endpoint=one)
    refused = mcp_read_resource(one_session, OTHER_RESOURCE, endpoint=one)
    if "result" not in served:
        rep.check_fail(READ, f"{SCOPED_RESOURCE}: {as_object(served.get('error')).get('message')}")
    elif "error" not in refused:
        rep.check_fail(READ, f"{OTHER_RESOURCE} was served")
    else:
        rep.check_pass(READ)
