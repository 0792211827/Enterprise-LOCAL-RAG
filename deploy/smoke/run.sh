#!/usr/bin/env bash
# Production stack smoke test (seam (a) of the production-deployment spec). For maintainers; not shipped.
#
# Builds the API and UI images from this checkout, starts deploy/compose.yml under a throwaway project name as an
# IP install (RAG_SITE_ADDRESS=127.0.0.1, `tls internal`) with the bundled Keycloak and a stub OpenAI-compatible
# Inference endpoint, checks it through Caddy the way an Operator would see it, runs a `ragctl backup` / `ragctl
# restore` round trip (in place, then onto wiped volumes), swaps the embedding model to one of another dimension
# (`ragctl models set-embeddings`, `check`, `reindex`), then removes its containers and volumes whatever happened.
#
#   deploy/smoke/run.sh
#
# Environment:
#   SMOKE_SKIP_BUILD=1     reuse the local/enterprise-local-rag-{api,frontend}:smoke images from an earlier run
#   SMOKE_ALL_PROFILES=1   also start the Connector and Telemetry profiles and require every service to be healthy
#   SMOKE_KEEP=1           leave the stack running afterwards (prints the command that removes it)
#   SMOKE_HTTP_PORT        host port for Caddy's HTTP listener (default 8080)
#   SMOKE_HTTPS_PORT       host port for Caddy's HTTPS listener (default 8443)
#   SMOKE_TIMEOUT          seconds to wait for the stack to become healthy (default 900)
#
# The browser login runs the frontend's Playwright (frontend/node_modules, plus `npx playwright install chromium`).
#
# Exit status: 0 when every check passes, 1 otherwise.
set -Eeuo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
TAG=smoke
HTTP_PORT=${SMOKE_HTTP_PORT:-8080}
HTTPS_PORT=${SMOKE_HTTPS_PORT:-8443}
TIMEOUT=${SMOKE_TIMEOUT:-900}
PROJECT="rag-smoke-$(date +%s)"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/rag-smoke.XXXXXX")
ADDRESS=127.0.0.1
if [ "$HTTPS_PORT" = 443 ]; then URL="https://$ADDRESS"; else URL="https://$ADDRESS:$HTTPS_PORT"; fi
ISSUER="$URL/idp/realms/rag"
CA="$WORK/caddy-root.crt"
BODY="$WORK/body"

if [ -t 1 ]; then G=$'\e[32m' R=$'\e[31m' B=$'\e[1m' N=$'\e[0m'; else G='' R='' B='' N=''; fi
log()  { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
die()  { printf '%sERROR:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
FAILURES=0
pass() { printf '  %sPASS%s  %s\n' "$G" "$N" "$1"; }
fail() { printf '  %sFAIL%s  %s%s\n' "$R" "$N" "$1" "${2:+: $2}"; FAILURES=$((FAILURES + 1)); }

dc() {
  docker compose --project-directory "$WORK" -p "$PROJECT" --env-file "$WORK/.env" \
    -f "$WORK/compose.yml" -f "$WORK/smoke/compose.smoke.yml" "$@"
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  # bash 3.2 reports 0 here after an unbound-variable abort, so only a run that reached the end counts as a pass.
  [ "$status" -ne 0 ] || [ "${FINISHED:-0}" = 1 ] || status=1
  if [ "$status" -ne 0 ] && [ -f "$WORK/.env" ]; then
    log "Service state and recent logs"
    dc ps -a || true
    dc logs --tail 40 2>/dev/null || true
  fi
  if [ "${SMOKE_KEEP:-0}" = 1 ]; then
    log "Left running (SMOKE_KEEP=1): $URL"
    echo "  remove with: docker compose -p $PROJECT --project-directory $WORK -f $WORK/compose.yml -f $WORK/smoke/compose.smoke.yml --env-file $WORK/.env --profile '*' down -v && rm -rf $WORK"
  else
    log "Tearing down $PROJECT"
    [ -f "$WORK/.env" ] && { dc --profile '*' down -v --remove-orphans >/dev/null 2>&1 || true; }
    rm -rf "$WORK"
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# GET (or curl-option-shaped request) through Caddy; prints the status code, leaves the body in $BODY.
http() {
  local path=$1; shift
  : >"$BODY"
  curl -sS --max-time 30 --cacert "$CA" -o "$BODY" -w '%{http_code}' "$@" "$URL$path" || true
}
# Evaluates a Python expression over the last response body ($BODY), parsed as JSON and bound to `j`.
body_eval() { python3 -c 'import json,sys; j=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))' "$BODY" "$1"; }

wait_healthy() {
  local svc=$1 timeout=$2 t=0 cid state
  while [ "$t" -lt "$timeout" ]; do
    cid=$(dc ps -q "$svc" 2>/dev/null || true)
    if [ -n "$cid" ]; then
      state=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")
      case $state in healthy) return 0 ;; unhealthy) return 1 ;; esac
    fi
    sleep 3; t=$((t + 3))
  done
  return 1
}

# ── preflight ────────────────────────────────────────────────────────────────────────────────────────────────────
for tool in docker curl python3 openssl; do command -v "$tool" >/dev/null || die "$tool is required"; done
docker compose version >/dev/null 2>&1 || die "the docker compose plugin is required"
PLAYWRIGHT="$REPO/frontend/node_modules/.bin/playwright"
[ -x "$PLAYWRIGHT" ] || die "Playwright is required for the browser login: (cd frontend && npm ci && npx playwright install chromium)"

# ── images ───────────────────────────────────────────────────────────────────────────────────────────────────────
if [ "${SMOKE_SKIP_BUILD:-0}" = 1 ]; then
  for img in api frontend; do
    docker image inspect "local/enterprise-local-rag-$img:$TAG" >/dev/null 2>&1 ||
      die "local/enterprise-local-rag-$img:$TAG not found; run once without SMOKE_SKIP_BUILD"
  done
else
  log "Building the API image"
  docker build -q -t "local/enterprise-local-rag-api:$TAG" --build-arg VERSION="$TAG" "$REPO/backend" >/dev/null
  log "Building the UI image"
  docker build -q -t "local/enterprise-local-rag-frontend:$TAG" "$REPO/frontend" >/dev/null
fi

# ── install files and .env, written by ragctl's own functions as `ragctl install` would ────────────────────────
cp "$REPO/deploy/compose.yml" "$REPO/deploy/Caddyfile" "$WORK/"
cp -R "$REPO/deploy/keycloak" "$REPO/deploy/postgres-init" "$REPO/deploy/smoke" "$REPO/telemetry" "$WORK/"
BACKUPS="$WORK/backups"
mkdir -p "$WORK/sources" "$BACKUPS"
echo "$TAG" >"$WORK/VERSION"

# ragctl from this checkout, driving the smoke install the way root drives /opt/enterprise-rag on a VM.
RAGCTL_ENV=(RAG_HOME="$WORK" RAG_BACKUP_DIR="$BACKUPS" RAG_CRON_FILE="$WORK/cron.d-enterprise-rag"
  RAG_ALLOW_NONROOT=1 RAG_NONINTERACTIVE=1)
ragctl() { env "${RAGCTL_ENV[@]}" bash "$REPO/deploy/ragctl" "$@"; }
# Runs ragctl's own functions (sourcing it defines them without running a command) in a subshell.
ragctl_fn() {
  (
    export "${RAGCTL_ENV[@]}"
    # shellcheck disable=SC1091  # ragctl itself; shellchecked on its own
    . "$REPO/deploy/ragctl"
    eval "$1"
  )
}
secret() { openssl rand -hex "${1:-24}"; }
env_get() { sed -n "s/^$1=//p" "$WORK/.env" | tail -n1; }

# The settings `ragctl install` asks for, then its own configure steps for the rest.
{
  echo "COMPOSE_PROJECT_NAME=$PROJECT"
  echo "COMPOSE_FILE=compose.yml:smoke/compose.smoke.yml"
  echo "RAG_SITE_ADDRESS=$ADDRESS"
  echo "RAG_TLS=internal"
  echo "RAG_PUBLIC_URL=$URL"
  echo "RAG_IMAGE_REGISTRY=local"
  echo "INGESTION__CONCURRENCY=1"
  echo "SMOKE_HTTP_PORT=$HTTP_PORT"
  echo "SMOKE_HTTPS_PORT=$HTTPS_PORT"
} >"$WORK/.env"
chmod 600 "$WORK/.env"
RAG_VERSION=$TAG RAG_IDP=keycloak \
  RAG_CHAT_SOURCE=openai-compatible RAG_CHAT_URL=http://inference:8080/v1 RAG_CHAT_MODEL=stub-chat \
  RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=stub-embed RAG_EMBED_DIMENSION=384 \
  ragctl_fn 'configure_core; configure_idp; configure_models' >/dev/null
if [ "${SMOKE_ALL_PROFILES:-0}" = 1 ]; then
  echo "CONNECTOR_MOUNT_DIR=$WORK/sources" >>"$WORK/.env"
  ragctl_fn 'enable_feature telemetry nostart; enable_feature connector nostart' >/dev/null
fi
KC_ADMIN=$(env_get KEYCLOAK_ADMIN_USER) KC_ADMIN_PASSWORD=$(env_get KEYCLOAK_ADMIN_PASSWORD)
FIRST_ADMIN=$(env_get RAG_FIRST_ADMIN_USER) FIRST_ADMIN_PASSWORD=$(env_get RAG_FIRST_ADMIN_PASSWORD)
profiles=$(env_get COMPOSE_PROFILES)

# ── start ────────────────────────────────────────────────────────────────────────────────────────────────────────
log "Starting $PROJECT ($profiles) at $URL"
if ! dc up -d --wait --wait-timeout "$TIMEOUT" --quiet-pull >"$WORK/up.log" 2>&1; then
  tail -20 "$WORK/up.log"
  die "the stack did not become healthy within ${TIMEOUT}s"
fi

# Caddy's internal CA signed the site certificate; trusting it (rather than curl -k) proves the certificate is
# valid for the IP address an Operator browses to.
# A restore onto wiped volumes starts Caddy with a new CA, so this runs again then.
fetch_ca() {
  rm -f "$CA"
  for _ in $(seq 1 20); do
    dc exec -T caddy cat /data/caddy/pki/authorities/local/root.crt >"$CA" 2>/dev/null && [ -s "$CA" ] && return 0
    sleep 2
  done
  return 1
}
fetch_ca || die "Caddy's internal root certificate did not appear"

# ── checks ───────────────────────────────────────────────────────────────────────────────────────────────────────
log "Checks"

if out=$(dc exec -T api python -m src.cli.check_endpoints 2>&1); then
  pass "the Inference endpoint answers chat and embeddings ($(echo "$out" | tr '\n' ' ' | sed 's/  */ /g'))"
else
  fail "the Inference endpoint check" "$out"
fi

read -r code location < <(curl -sS --max-time 15 -o /dev/null -w '%{http_code} %{redirect_url}\n' "http://$ADDRESS:$HTTP_PORT/chat" || echo "000 -")
if [[ "$code" =~ ^30[178]$ ]] && [[ "$location" == https://$ADDRESS* ]]; then
  pass "HTTP redirects to HTTPS ($code -> $location)"
else
  fail "HTTP redirects to HTTPS" "got $code ${location:-}"
fi

code=$(http /)
if [ "$code" = 200 ]; then
  config=$(python3 -c '
import json, re, sys
m = re.search(r"window\.__RAG_CONFIG__=(\{.*?\});", open(sys.argv[1]).read())
print(json.dumps(json.loads(m.group(1))) if m else "")' "$BODY")
  if [ -z "$config" ]; then
    fail "the UI injects its runtime config" "window.__RAG_CONFIG__ not found in the page"
  else
    expected=$(python3 -c 'import json,sys; print(json.dumps({"apiUrl": "", "authMode": "oidc", "oidcIssuer": sys.argv[1], "oidcClientId": "rag-ui"}))' "$ISSUER")
    if python3 -c 'import json,sys; c=json.loads(sys.argv[1]); e=json.loads(sys.argv[2]); sys.exit(any(c.get(k) != v for k, v in e.items()))' "$config" "$expected"; then
      pass "the UI answers 200 with its runtime config (same-origin API, issuer $ISSUER)"
    else
      fail "the UI runtime config" "got $config, expected $expected"
    fi
  fi
else
  fail "the UI answers 200" "got $code"
fi

code=$(http /health)
if [ "$code" = 200 ]; then
  status=$(body_eval 'j["status"]') services=$(body_eval '",".join(sorted(j["services"]))')
  if [[ ",$services," == *,ollama,* ]]; then
    fail "/health does not list Ollama" "services: $services"
  elif [ "$status" != ok ]; then
    fail "/health reports ok" "status $status: $(cat "$BODY")"
  else
    pass "/health answers 200, status ok, without Ollama (services: $services)"
  fi
else
  fail "/health answers 200" "got $code"
fi

code=$(http /api/v1/knowledge-bases)
if [ "$code" = 401 ]; then pass "/api without a token answers 401"; else fail "/api without a token answers 401" "got $code"; fi

code=$(http /idp/realms/rag/.well-known/openid-configuration)
if [ "$code" = 200 ] && [ "$(body_eval 'j["issuer"]')" = "$ISSUER" ] &&
  [[ "$(body_eval 'j["authorization_endpoint"]')" == "$ISSUER/"* ]]; then
  pass "OIDC discovery at /idp shows the public issuer $ISSUER"
else
  fail "OIDC discovery shows the public issuer" "got $code $(head -c 300 "$BODY")"
fi

# Keycloak keeps its users in Postgres; a restart must skip the realm import and keep the first Admin as is.
# Prints a Keycloak admin access token from the master realm, or `token:<HTTP status>` and returns 1.
admin_token() {
  local code
  code=$(http /idp/realms/master/protocol/openid-connect/token \
    --data-urlencode grant_type=password --data-urlencode client_id=admin-cli \
    --data-urlencode "username=$KC_ADMIN" --data-urlencode "password=$KC_ADMIN_PASSWORD")
  [ "$code" = 200 ] || { echo "token:$code"; return 1; }
  body_eval 'j["access_token"]'
}
first_admin_id() {
  local code token
  token=$(admin_token) || { echo "$token"; return; }
  code=$(http "/idp/admin/realms/rag/users?username=$FIRST_ADMIN&exact=true" -H "Authorization: Bearer $token")
  [ "$code" = 200 ] || { echo "users:$code"; return; }
  body_eval 'j[0]["id"] if j else "missing"'
}
before=$(first_admin_id)
if [[ "$before" =~ ^[0-9a-f-]{36}$ ]]; then
  since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  dc restart keycloak >/dev/null 2>&1
  sleep 5
  if ! wait_healthy keycloak 300; then
    fail "Keycloak becomes healthy after a restart"
  else
    if grep -q "Realm 'rag' already exists. Import skipped" < <(dc logs --no-log-prefix --since "$since" keycloak 2>&1); then
      pass "after a Keycloak restart the realm import is skipped"
    else
      fail "after a Keycloak restart the realm import is skipped" "no 'Import skipped' line in the log"
    fi
    after=$(first_admin_id)
    if [ "$after" = "$before" ]; then
      pass "the first Admin ($FIRST_ADMIN) survives the restart unchanged"
    else
      fail "the first Admin survives the restart" "before $before, after $after"
    fi
  fi
else
  fail "the first Admin exists in realm rag" "$before"
fi

# Browser login (deploy/smoke/login.spec.ts): the first Admin through the temporary-password change to the Admin
# surface, and an End user, created here in group rag-users, to chat only.
END_USER=smoke-user END_USER_PASSWORD="$(secret 8)-Rag1"
user_json=$(python3 -c 'import json,sys; print(json.dumps({"username": sys.argv[1], "email": sys.argv[1] + "@rag.local",
  "firstName": "Smoke", "lastName": "User", "enabled": True, "emailVerified": True, "groups": ["rag-users"],
  "credentials": [{"type": "password", "value": sys.argv[2], "temporary": False}]}))' "$END_USER" "$END_USER_PASSWORD")
if ! token=$(admin_token); then
  fail "create an End user in realm rag" "$token"
elif code=$(http /idp/admin/realms/rag/users -X POST -H "Authorization: Bearer $token" \
  -H 'Content-Type: application/json' --data "$user_json") && [ "$code" != 201 ]; then
  fail "create an End user in realm rag" "got $code $(head -c 300 "$BODY")"
elif SMOKE_URL=$URL SMOKE_PW_OUTPUT="$WORK/playwright" \
  SMOKE_ADMIN_USER=$FIRST_ADMIN SMOKE_ADMIN_PASSWORD=$FIRST_ADMIN_PASSWORD SMOKE_ADMIN_NEW_PASSWORD="$(secret 8)-Rag2" \
  SMOKE_USER=$END_USER SMOKE_USER_PASSWORD=$END_USER_PASSWORD NODE_PATH="$REPO/frontend/node_modules" \
  "$PLAYWRIGHT" test --config "$REPO/deploy/smoke/playwright.config.ts" >"$WORK/playwright.log" 2>&1; then
  pass "browser login: the first Admin reaches the Admin surface, an End user lands on chat only, API calls succeed"
else
  fail "browser login" "Playwright output follows"
  sed 's/^/    /' "$WORK/playwright.log"
  # The page as the browser last saw it; the traces go with $WORK at teardown unless SMOKE_KEEP=1.
  find "$WORK/playwright" -name error-context.md -exec sed 's/^/    /' {} \; 2>/dev/null || true
fi

# ── backup and restore round trip (ragctl backup / restore) ──────────────────────────────────────────────────────
# Seeds a Knowledge Base, an ingested Document and an Application through the API, backs up with `ragctl backup`
# as the daily cron runs it, then restores twice: in place over changed data (with OpenSearch refusing wildcard
# deletes), and onto a stack whose volumes were all wiped. Each restore must bring back the same state.
log "Backup and restore round trip"

SEED_USER=smoke-admin SEED_PASSWORD="$(secret 8)-Rag1"
FACT="The smoke-test lighthouse keeper is named Wilhelmina Quartz."
QUERY='{"query": "Who is the smoke-test lighthouse keeper?"}'
KB_ID="" DOC_ID="" APP_ID="" TOKEN=""

WHY=""
why() { WHY=$*; return 1; }

# Keycloak admin API (realm rag) through Caddy: METHOD PATH [JSON]. Prints the status code; the body is in $BODY.
kc_admin() {
  local token
  token=$(admin_token) || { echo "$token"; return; }
  http "/idp/admin/realms/rag$2" -X "$1" -H "Authorization: Bearer $token" -H 'Content-Type: application/json' ${3:+--data "$3"}
}
# A token for $SEED_USER from the direct-grant client smoke-cli (rag-ui allows only the browser flow).
rag_token() {
  local code
  code=$(http /idp/realms/rag/protocol/openid-connect/token --data-urlencode grant_type=password \
    --data-urlencode client_id=smoke-cli --data-urlencode "username=$SEED_USER" --data-urlencode "password=$SEED_PASSWORD")
  [ "$code" = 200 ] || { echo "token:$code $(head -c 200 "$BODY")"; return 1; }
  body_eval 'j["access_token"]'
}
# The RAG API as $SEED_USER: METHOD PATH [curl options]. Prints the status code; the body is in $BODY.
api() { local method=$1 path=$2; shift 2; http "$path" -X "$method" -H "Authorization: Bearer $TOKEN" "$@"; }
api_json() { api "$1" "$2" -H 'Content-Type: application/json' --data "$3"; }

# Creates smoke-cli (rag-ui's mappers, so the same roles and audience) and $SEED_USER in group rag-admins.
seed_identity() {
  local code client user
  code=$(kc_admin GET '/clients?clientId=rag-ui')
  [ "$code" = 200 ] || { why "read client rag-ui: $code"; return; }
  client=$(python3 -c 'import json,sys
c = json.load(open(sys.argv[1]))[0]
c.pop("id", None)
for m in c.get("protocolMappers", []): m.pop("id", None)
c.update(clientId="smoke-cli", name="smoke-cli", directAccessGrantsEnabled=True, standardFlowEnabled=False)
print(json.dumps(c))' "$BODY")
  code=$(kc_admin POST /clients "$client")
  [ "$code" = 201 ] || { why "create client smoke-cli: $code $(head -c 200 "$BODY")"; return; }
  user=$(python3 -c 'import json,sys; print(json.dumps({"username": sys.argv[1], "email": sys.argv[1] + "@rag.local",
    "firstName": "Smoke", "lastName": "Admin", "enabled": True, "emailVerified": True, "groups": ["rag-admins"],
    "credentials": [{"type": "password", "value": sys.argv[2], "temporary": False}]}))' "$SEED_USER" "$SEED_PASSWORD")
  code=$(kc_admin POST /users "$user")
  [ "$code" = 201 ] || { why "create user $SEED_USER: $code $(head -c 200 "$BODY")"; return; }
}

# wait_ingested DOCUMENT_ID: until the Document is COMPLETED (returns 1 with $WHY set if it fails or takes too long).
wait_ingested() {
  local code status t=0
  while :; do
    code=$(api GET "/api/v1/documents/$1")
    status=$(body_eval 'j["status"]' 2>/dev/null || echo "http $code")
    case $status in COMPLETED) return 0 ;; FAILED) why "ingestion failed: $(body_eval 'j["error"]')"; return ;; esac
    [ "$t" -lt 180 ] || { why "ingestion still $status after 180s"; return; }
    sleep 2; t=$((t + 2))
  done
}

seed_data() {
  local code
  TOKEN=$(rag_token) || { why "$TOKEN"; return; }
  code=$(api_json POST /api/v1/knowledge-bases '{"name": "Smoke round trip"}')
  [ "$code" = 201 ] || { why "create Knowledge Base: $code $(head -c 200 "$BODY")"; return; }
  KB_ID=$(body_eval 'j["id"]')
  # Retrieval needs a grant, even for Admins.
  code=$(api_json PUT "/api/v1/knowledge-bases/$KB_ID/grants" '{"grants": [{"principal_type": "group", "principal_value": "rag-admins"}]}')
  [ "$code" = 200 ] || { why "grant rag-admins: $code $(head -c 200 "$BODY")"; return; }
  # HTML rather than text: it is kept as a file in the uploads volume (text lives only in the database).
  printf '<html><head><title>Lighthouse</title></head><body><p>%s</p></body></html>\n' "$FACT" >"$WORK/lighthouse.html"
  code=$(api POST "/api/v1/knowledge-bases/$KB_ID/documents" -F "file=@$WORK/lighthouse.html;type=text/html")
  [ "$code" = 202 ] || { why "upload Document: $code $(head -c 200 "$BODY")"; return; }
  DOC_ID=$(body_eval 'j["id"]')
  wait_ingested "$DOC_ID" || return
  code=$(api_json POST /api/v1/applications "{\"name\": \"Smoke round trip\", \"knowledge_base_ids\": [\"$KB_ID\"],
    \"llm_provider\": \"openai-compatible\", \"llm_model\": \"stub-chat\"}")
  [ "$code" = 201 ] || { why "create Application: $code $(head -c 200 "$BODY")"; return; }
  APP_ID=$(body_eval 'j["id"]')
}

# One line describing what a restore must bring back; compared before and after.
state() {
  local code kb doc app hits files
  TOKEN=$(rag_token) || { echo "$TOKEN"; return 0; }
  code=$(api GET "/api/v1/knowledge-bases/$KB_ID")
  kb=$([ "$code" = 200 ] && body_eval 'j["name"]' || echo "http $code")
  code=$(api GET "/api/v1/documents/$DOC_ID")
  doc=$([ "$code" = 200 ] && body_eval 'j["status"] + " with " + str(j["chunk_count"]) + " chunks"' || echo "http $code")
  code=$(api GET "/api/v1/applications/$APP_ID")
  app=$([ "$code" = 200 ] && body_eval '",".join([j["name"]] + [k["id"] for k in j["knowledge_bases"]])' || echo "http $code")
  code=$(api_json POST "/api/v1/applications/$APP_ID/ask" "$QUERY")
  hits=$([ "$code" = 200 ] && body_eval "sum(1 for s in j['sources'] if s.get('document_id') == '$DOC_ID' and 'Quartz' in s['chunk_text'])" || echo "http $code")
  files=$(dc exec -T api find /tmp/rag-uploads -type f 2>/dev/null | wc -l | tr -d ' ')
  echo "Knowledge Base [$kb], Document [$doc], Application [$app], search hits [$hits], uploaded files [$files]"
}
keycloak_users() {
  local code u out=""
  for u in "$FIRST_ADMIN" "$END_USER" "$SEED_USER"; do
    code=$(kc_admin GET "/users?username=$u&exact=true")
    out+="$u=$([ "$code" = 200 ] && body_eval 'j[0]["id"] if j else "missing"' || echo "http $code") "
  done
  echo "$out"
}

# restore_and_check LABEL: `ragctl restore` the archive, then require the seeded state and Keycloak users back.
restore_and_check() {
  local label=$1 after users
  if ! ragctl restore "$ARCHIVE" --yes >"$WORK/restore.log" 2>&1; then
    fail "ragctl restore ($label)" "$(tail -30 "$WORK/restore.log")"; return 1
  fi
  if ! dc up -d --wait --wait-timeout "$TIMEOUT" >"$WORK/up.log" 2>&1; then
    fail "every service is healthy after the restore ($label)" "$(tail -20 "$WORK/up.log")"; return 1
  fi
  fetch_ca || { fail "Caddy's root certificate after the restore ($label)"; return 1; }
  after=$(state) users=$(keycloak_users)
  if [ "$after" = "$BASELINE" ] && [ "$users" = "$USERS" ]; then
    pass "ragctl restore ($label) brings back the same $after, and Keycloak users $FIRST_ADMIN, $END_USER, $SEED_USER"
  else
    fail "ragctl restore ($label) brings back the same state" "before: $BASELINE | $USERS; after: $after | $users"
    return 1
  fi
}

round_trip() {
  local code line kept old contents expected env_sum left
  if ! seed_identity || ! seed_data; then fail "seed a Knowledge Base, an ingested Document and an Application" "$WHY"; return; fi
  BASELINE=$(state) USERS=$(keycloak_users)
  if [[ ! "$BASELINE" =~ Document\ \[COMPLETED\ with\ [1-9][0-9]*\ chunks\].*search\ hits\ \[[1-9][0-9]*\],\ uploaded\ files\ \[[1-9] ]] ||
    [[ "$USERS" == *missing* ]] || [[ "$USERS" == *http* ]]; then
    fail "the seeded Document answers a search" "$BASELINE | $USERS"; return
  fi
  pass "seeded through the API: $BASELINE"

  # The cron job `ragctl install` writes runs `ragctl backup --keep 7` daily; this runs that same command.
  ragctl_fn install_cron || { fail "ragctl writes the backup cron job"; return; }
  line=$(grep -v '^#' "$WORK/cron.d-enterprise-rag" | grep 'ragctl backup' || true)
  if [[ "$line" =~ ^30\ 2\ \*\ \*\ \*\ root\ /usr/local/bin/ragctl\ backup\ --keep\ 7\ \>\> ]]; then
    pass "ragctl writes a daily backup cron job ($line)"
  else
    fail "ragctl writes a daily backup cron job" "${line:-no backup line in $(cat "$WORK/cron.d-enterprise-rag")}"
  fi
  # Eight earlier daily backups (simulated dates); with today's, keep-7 must delete the two oldest.
  for old in 1 2 3 4 5 6 7 8; do
    echo old >"$BACKUPS/enterprise-rag-2020010$old-023000.tar.gz.enc"
    touch -t "2020010${old}0230" "$BACKUPS/enterprise-rag-2020010$old-023000.tar.gz.enc"
  done
  if ! ragctl backup --keep 7 >"$WORK/backup.log" 2>&1; then fail "ragctl backup" "$(tail -30 "$WORK/backup.log")"; return; fi
  ARCHIVE=$(ls -1t "$BACKUPS"/enterprise-rag-*.tar.gz.enc | head -n1)
  kept=$(find "$BACKUPS" -maxdepth 1 -name 'enterprise-rag-*.tar.gz.enc' | wc -l | tr -d ' ')
  if [ "$kept" = 7 ] && [[ "$(basename "$ARCHIVE")" != enterprise-rag-2020* ]] &&
    [ ! -e "$BACKUPS/enterprise-rag-20200101-023000.tar.gz.enc" ] && [ ! -e "$BACKUPS/enterprise-rag-20200102-023000.tar.gz.enc" ] &&
    [ -e "$BACKUPS/enterprise-rag-20200103-023000.tar.gz.enc" ]; then
    pass "keep 7: today's backup and the six newest earlier ones are kept, the two oldest deleted"
  else
    fail "keep-7 rotation" "$kept left: $(ls -1 "$BACKUPS" | tr '\n' ' ')"
  fi

  expected="VERSION env keycloak.dump opensearch-snapshot.tar rag_db.dump uploads.tar"
  contents=$(openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "file:$WORK/backup.key" -in "$ARCHIVE" |
    tar -tzf - | sed 's|^[^/]*/*||' | grep . | LC_ALL=C sort | paste -sd' ' - || true)
  if gzip -t "$ARCHIVE" 2>/dev/null; then
    fail "the backup is encrypted" "$ARCHIVE is a readable gzip"
  elif [ "$contents" = "$expected" ]; then
    pass "one encrypted archive ($(basename "$ARCHIVE")) holding $contents"
  else
    fail "the backup holds both databases, the search snapshot, uploads, env and VERSION" "got: $contents"
  fi

  # A wrong key fails before anything is touched.
  cp "$WORK/backup.key" "$WORK/backup.key.real"; secret 32 >"$WORK/backup.key"
  env_sum=$(cksum <"$WORK/.env")
  if ragctl restore "$ARCHIVE" --yes >"$WORK/wrong-key.log" 2>&1; then
    fail "restore with the wrong key fails" "it succeeded"
  elif ! grep -q 'cannot decrypt' "$WORK/wrong-key.log"; then
    fail "restore with the wrong key fails clearly" "$(cat "$WORK/wrong-key.log")"
  elif [ "$(cksum <"$WORK/.env")" != "$env_sum" ] || [ "$(state)" != "$BASELINE" ]; then
    fail "restore with the wrong key changes nothing" "the settings or data changed"
  else
    pass "restore with the wrong key fails clearly ($(grep -o 'cannot decrypt.*' "$WORK/wrong-key.log" | head -n1)) and changes nothing"
  fi
  mv "$WORK/backup.key.real" "$WORK/backup.key"

  # In place, the rollback path: the Document is deleted since the backup, and OpenSearch refuses wildcard deletes.
  TOKEN=$(rag_token) || { fail "token for $SEED_USER" "$TOKEN"; return; }
  code=$(api DELETE "/api/v1/documents/$DOC_ID")
  [ "$code" = 204 ] || { fail "delete the Document before the in-place restore" "got $code"; return; }
  dc exec -T opensearch curl -fsS -X PUT -H 'Content-Type: application/json' http://localhost:9200/_cluster/settings \
    -d '{"persistent": {"action.destructive_requires_name": true}}' >/dev/null ||
    { fail "set action.destructive_requires_name"; return; }
  restore_and_check "in place, Document deleted since the backup, action.destructive_requires_name=true" || return

  # Lose everything: every container and volume of the project.
  dc --profile '*' down -v --remove-orphans >/dev/null 2>&1 || true
  left=$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")
  [ -z "$left" ] || { fail "wipe all volumes" "left: $left"; return; }
  restore_and_check "after wiping every volume"
}
round_trip

# ── embedding model swap (ragctl models set-embeddings / check / reindex) ────────────────────────────────────────
# The stub serves stub-embed (384 dimensions, the installed model) and stub-embed-large (768). Switching must leave
# the old vectors alone: health degraded, uploads refused with the fix, keyword search still answering; the reindex
# must bring back hybrid search over the same Documents.
log "Embedding model swap"

# The seeded fact through /api/v1/hybrid-search: "<search_mode> <hits naming Quartz in the seeded Document>".
search_fact() {
  local code
  code=$(api_json POST /api/v1/hybrid-search/ '{"query": "Who is the smoke-test lighthouse keeper Quartz?", "use_hybrid": true}')
  [ "$code" = 200 ] || { echo "http $code $(head -c 200 "$BODY")"; return; }
  body_eval "j['search_mode'] + ' ' + str(sum(1 for h in j['hits'] if h['document_id'] == '$DOC_ID' and 'Quartz' in (h.get('chunk_text') or '')))"
}
# /health as "<status> <embeddings_index status> configured=<..> indexed=<..>".
health_line() {
  local code
  code=$(http /health)
  [ "$code" = 200 ] || { echo "http $code"; return; }
  body_eval '" ".join([j["status"], j["services"]["embeddings_index"]["status"],
    "configured=" + str(j["services"]["embeddings_index"].get("configured")), "indexed=" + str(j["services"]["embeddings_index"].get("indexed"))])'
}
# upload NAME: a small HTML Document into the seeded Knowledge Base; prints the status code.
upload() {
  printf '<html><body><p>%s is a document added during the embedding swap.</p></body></html>\n' "$1" >"$WORK/$1.html"
  api POST "/api/v1/knowledge-bases/$KB_ID/documents" -F "file=@$WORK/$1.html;type=text/html"
}

embedding_swap() {
  local out found health detail code doc
  TOKEN=$(rag_token) || { fail "token for $SEED_USER" "$TOKEN"; return; }
  [ -n "$DOC_ID" ] && found=$(search_fact) && [[ "$found" =~ ^hybrid\ [1-9] ]] ||
    { fail "before the swap, hybrid search finds the seeded Document" "${found:-nothing seeded}"; return; }

  if ! out=$(RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=stub-embed-large ragctl models set-embeddings --yes 2>&1); then
    fail "ragctl models set-embeddings" "$(echo "$out" | tail -20)"; return
  fi
  if [ "$(env_get EMBEDDING__MODEL)" = stub-embed-large ] && [ "$(env_get EMBEDDING__DIMENSION)" = 768 ] &&
    [[ "$out" == *"RE-INDEX IS REQUIRED"*"ragctl models reindex"* ]]; then
    pass "ragctl models set-embeddings switches to stub-embed-large, detects 768 dimensions and warns that a re-index is required"
  else
    fail "ragctl models set-embeddings switches the model and warns" \
      "EMBEDDING__MODEL=$(env_get EMBEDDING__MODEL) EMBEDDING__DIMENSION=$(env_get EMBEDDING__DIMENSION); output: $out"
  fi

  health=$(health_line)
  if [ "$health" = "degraded mismatch configured=stub-embed-large (768) indexed=stub-embed (384)" ]; then
    pass "/health reports degraded with an embeddings-index mismatch ($health)"
  else
    fail "/health reports degraded with an embeddings-index mismatch" "$health"
  fi

  code=$(upload swap-refused)
  detail=$(body_eval 'j.get("detail", "")' 2>/dev/null || true)
  if [ "$code" = 409 ] && [[ "$detail" == *"ragctl models reindex"* ]]; then
    pass "an upload is refused with 409 and the fix ($(echo "$detail" | cut -c1-90)...)"
  else
    fail "an upload is refused with 409 naming ragctl models reindex" "got $code $detail"
  fi

  found=$(search_fact)
  if [[ "$found" =~ ^bm25\ [1-9] ]]; then pass "search still finds the seeded Document by keywords ($found)"
  else fail "search falls back to keywords and still finds the seeded Document" "$found"; fi

  if out=$(ragctl models check 2>&1) &&
    [[ "$out" =~ PASS\ +chat:\ stub-chat\ at\ http://inference:8080/v1\ answered\ \'pong\'\ in\ [0-9]+\ ms ]] &&
    [[ "$out" =~ PASS\ +embeddings:\ stub-embed-large\ at\ http://inference:8080/v1,\ 768\ dimensions,\ [0-9]+\ ms ]]; then
    pass "ragctl models check reports model, latency and dimension: $(echo "$out" | grep PASS | tr '\n' ' ' | sed 's/  */ /g')"
  else
    fail "ragctl models check reports both endpoints" "$out"
  fi

  if ! out=$(ragctl models reindex 2>&1); then fail "ragctl models reindex" "$(echo "$out" | tail -20)"; return; fi
  health=$(health_line)
  if [ "$health" = "ok healthy configured=stub-embed-large (768) indexed=stub-embed-large (768)" ]; then
    pass "after ragctl models reindex, /health is ok again ($health)"
  else
    fail "after ragctl models reindex, /health is ok" "$health"
  fi
  TOKEN=$(rag_token) || { fail "token for $SEED_USER" "$TOKEN"; return; }
  found=$(search_fact)
  if [[ "$found" =~ ^hybrid\ [1-9] ]]; then pass "hybrid (vector) search finds the seeded Document again ($found)"
  else fail "hybrid search works again after the reindex" "$found"; fi
  out=$(state)
  if [ "$out" = "$BASELINE" ]; then pass "every Document was re-embedded and nothing was lost: $out"
  else fail "the reindex keeps every Document" "before: $BASELINE; after: $out"; fi

  code=$(upload swap-accepted)
  if [ "$code" != 202 ]; then fail "uploads are accepted again after the reindex" "got $code $(head -c 200 "$BODY")"; return; fi
  doc=$(body_eval 'j["id"]')
  if wait_ingested "$doc"; then pass "uploads are accepted and ingested again with stub-embed-large"
  else fail "a new upload is ingested after the reindex" "$WHY"; fi
}
embedding_swap

if [ "${SMOKE_ALL_PROFILES:-0}" = 1 ]; then
  # A service without a healthcheck (only the OTel Collector) must at least be running.
  unhealthy=$(dc ps -a --format '{{.Service}}|{{.Health}}|{{.State}}' | awk -F'|' '$2 != "healthy" && !($2 == "" && $3 == "running")')
  if [ -z "$unhealthy" ]; then pass "every service is healthy"; else fail "every service is healthy" "$(echo "$unhealthy" | tr '\n' ';')"; fi
fi

echo
if [ "$FAILURES" -gt 0 ]; then
  printf '%s%d check(s) failed.%s\n' "$R" "$FAILURES" "$N"
  exit 1
fi
printf '%sAll checks passed.%s\n' "$G" "$N"
FINISHED=1
