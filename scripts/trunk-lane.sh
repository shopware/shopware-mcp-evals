#!/usr/bin/env bash
#
# Run the whole suite against a local trunk lane, before anything reaches CI.
#
# CI takes ~8 minutes and costs real money, and this session established the hard
# way that a local run and a CI run can disagree for reasons that have nothing to
# do with the code. Everything below is a lesson from that:
#
#   * the MCP rate limiter is ON by default locally and OFF in CI, so a suite
#     that paces a few hundred calls trips it and the client's own backoff makes
#     that look like a hang;
#   * the UCP profile URI is fetched BY THE SERVER, so it has to name a port the
#     server can reach — a shop published on :8088 through a host proxy listens
#     on :8000 inside its own container;
#   * the UCP journey commits, so it must never point at a shop anyone cares
#     about.
#
# Usage:
#   scripts/trunk-lane.sh                      # static checks + journey only, free
#   scripts/trunk-lane.sh --eval               # ... plus the LLM eval via LM Studio
#   scripts/trunk-lane.sh --eval --id catalog_search
#
# Configure with a .env or the environment:
#   SW_BASE_URL           the shop, e.g. http://trunk.localhost:8088
#   SW_SC_ACCESS_KEY      sales-channel access key for that shop
#   SW_ACCESS_KEY/SECRET  integration credentials, for the admin suite. They also
#                         switch the Store API MCP endpoint on for the sales
#                         channel of SW_SC_ACCESS_KEY (see below)
#   UCP_PROFILE_URI       a profile URL the SERVER can fetch (see above), e.g.
#                         http://localhost:8000/mcp-evals-ucp-agent.json
#   SHOPWARE_PUBLIC_DIR   the shop's public/ as seen from here (a bind mount or
#                         a synced checkout); the eval agent's UCP profile is
#                         published there. Without it, publish it yourself:
#                         python -m ucp --public-dir <shopware>/public
#                         Publishing also creates the agent's signing key, or
#                         reuses it, and publishes its public half.
#   UCP_SIGNING_KEY_FILE  the agent's private key (default .ucp-agent-key.pem in
#                         the repo, gitignored). Store requests are signed with
#                         it, and UCP_PROFILE_URI gains ?kid=<thumbprint>. The
#                         signed customer reads its order back only under the
#                         lane's signaturePolicy `log` or `strict`, and the
#                         unsigned guest shops only under `off` or `log`.
#   UCP_JOURNEY_PROMO_CODE  a promotion code, or the discount step skips
#   UCP_JOURNEY_CUSTOMER_EMAIL/_PASSWORD  the account the customer half of the
#                         journey shops as; registered on first use if absent
#   MCP_EVALS_REDIS_URL   the Redis pool the lane's MCP sessions use, if it is on
#                         the Redis store; the session-store checks skip without
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

PYTHON="${PYTHON:-.venv/bin/python}"
RUN_EVAL=false
EXTRA=()
for arg in "$@"; do
  case "$arg" in
    --eval) RUN_EVAL=true ;;
    *) EXTRA+=("$arg") ;;
  esac
done

# shellcheck disable=SC1091
[ -f .env ] && set -a && . ./.env && set +a

: "${SW_BASE_URL:?set SW_BASE_URL to the trunk lane, e.g. http://trunk.localhost:8088}"

echo "=== lane: ${SW_BASE_URL}"
# The agent's platform profile. Not the shop's /.well-known/ucp: UCP SDK v1
# validates the fetched profile as a platform profile, and the shop's business
# profile fails that with 422 profile_malformed.
if [ -n "${SHOPWARE_PUBLIC_DIR:-}" ]; then
  "${PYTHON}" -m ucp --public-dir "${SHOPWARE_PUBLIC_DIR}" --shop-url "${SW_BASE_URL}"
else
  echo "WARNING: SHOPWARE_PUBLIC_DIR is unset, so the UCP agent profile was not (re)published."
fi
if [ -n "${UCP_PROFILE_URI:-}" ]; then
  echo "=== UCP profile (fetched by the server): ${UCP_PROFILE_URI}"
else
  echo "WARNING: UCP_PROFILE_URI is unset, so the server will fetch ${SW_BASE_URL}/mcp-evals-ucp-agent.json."
  echo "         If the shop is published on a host-mapped port, the server cannot reach that and"
  echo "         every UCP tool fails. Set it to a port the server serves itself on."
fi

# The Store API MCP endpoint is off by default and switched on per sales channel
# with the system config core.mcp.storeApiEnabled. Without it every call on
# /store-api/_mcp answers 404 MCP__STORE_API_DISABLED, and the store arm of the
# suite would fail on a lane that has the switch (shopware/shopware#24093).
#
# Best effort and harmless: a Shopware without the config key stores a row
# nothing reads, and without integration credentials the step only says so. A
# failure is a warning here; the store preflight below names the real cause.
enable_store_api_mcp() {
  if [ -z "${SW_ACCESS_KEY:-}" ] || [ -z "${SW_SECRET_ACCESS_KEY:-}" ] || [ -z "${SW_SC_ACCESS_KEY:-}" ]; then
    echo "NOTE: SW_ACCESS_KEY, SW_SECRET_ACCESS_KEY or SW_SC_ACCESS_KEY is unset, so core.mcp.storeApiEnabled was not written."
    echo "      If the lane has the Store API MCP switch, enable it for the sales channel yourself."
    return 0
  fi
  local token sc_id status
  token=$(curl -fsS --max-time 20 -X POST "${SW_BASE_URL}/api/oauth/token" \
    -H 'Content-Type: application/json' \
    -d "{\"grant_type\":\"client_credentials\",\"client_id\":\"${SW_ACCESS_KEY}\",\"client_secret\":\"${SW_SECRET_ACCESS_KEY}\"}" \
    | "${PYTHON}" -c 'import sys,json;print(json.load(sys.stdin)["access_token"])') || token=""
  if [ -z "${token}" ]; then
    echo "WARNING: could not get an admin token, so core.mcp.storeApiEnabled was not written."
    return 0
  fi
  sc_id=$(curl -fsS --max-time 20 -X POST "${SW_BASE_URL}/api/search/sales-channel" \
    -H "Authorization: Bearer ${token}" -H 'Content-Type: application/json' \
    -d "{\"limit\":1,\"filter\":[{\"type\":\"equals\",\"field\":\"accessKey\",\"value\":\"${SW_SC_ACCESS_KEY}\"}]}" \
    | "${PYTHON}" -c 'import sys,json;d=json.load(sys.stdin).get("data",[]);print(d[0]["id"] if d else "")') || sc_id=""
  if [ -z "${sc_id}" ]; then
    echo "WARNING: no sales channel has the access key SW_SC_ACCESS_KEY, so core.mcp.storeApiEnabled was not written."
    return 0
  fi
  status=$(curl -sS --max-time 20 -o /dev/null -w '%{http_code}' -X POST \
    "${SW_BASE_URL}/api/_action/system-config?salesChannelId=${sc_id}&silent=false" \
    -H "Authorization: Bearer ${token}" -H 'Content-Type: application/json' \
    -d '{"core.mcp.storeApiEnabled":true}') || status="000"
  if [ "${status}" = "204" ]; then
    echo "=== Store API MCP endpoint switched on for sales channel ${sc_id}"
  else
    echo "WARNING: writing core.mcp.storeApiEnabled answered HTTP ${status}; the store arm fails with 404 MCP__STORE_API_DISABLED if the lane has the switch."
  fi
}
enable_store_api_mcp

# Preflight first: one direct call, no model, ~1s. It fails with a named cause,
# which is worth far more than the same failure discovered 45 fixtures later.
echo
echo "=== preflight (store)"
"${PYTHON}" -m eval.preflight --endpoint store

echo
echo "=== static checks + UCP buyer journey"
echo "NOTE: --allow-mutations places a REAL ORDER on ${SW_BASE_URL}."
"${PYTHON}" -m functional.runner --endpoint store --allow-mutations

echo
echo "=== static checks (admin)"
"${PYTHON}" -m functional.runner --endpoint admin --provision-principals || true

# Skips with its reason unless the lane is on the Redis session store and
# MCP_EVALS_REDIS_URL names the pool, reachable from here. Configuring the lane
# is not this script's job — setup-lane shows the recipe.
echo
echo "=== session store"
"${PYTHON}" -m functional.sessions || true

if [ "${RUN_EVAL}" != "true" ]; then
  echo
  echo "Done. Re-run with --eval to also run the LLM eval against LM Studio."
  exit 0
fi

# LM Studio serialises requests, so concurrency buys nothing and only risks
# timeouts. The point of this arm is to prove the harness works end to end, not
# to produce a number comparable with CI's.
echo
echo "=== LLM eval via LM Studio (${LMSTUDIO_BASE_URL:-http://127.0.0.1:1234/v1})"
"${PYTHON}" -m eval.runner --endpoint store --provider lmstudio \
  --discovery-concurrency 1 \
  --tool-health "results/tool-health-store.json" \
  --advisory "${EXTRA[@]}"
