#!/usr/bin/env bash
# Production stack smoke test (seam (a) of the production-deployment spec). For maintainers; not shipped.
#
# Builds the API and UI images from this checkout, starts deploy/compose.yml under a throwaway project name as an
# IP install (RAG_SITE_ADDRESS=127.0.0.1, `tls internal`) with the bundled Keycloak and a stub OpenAI-compatible
# Inference endpoint, checks it through Caddy the way an Operator would see it, then removes its containers and
# volumes whatever happened.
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

# ── install files and .env, as `ragctl install` lays them out ────────────────────────────────────────────────────
cp "$REPO/deploy/compose.yml" "$REPO/deploy/Caddyfile" "$WORK/"
cp -R "$REPO/deploy/keycloak" "$REPO/deploy/postgres-init" "$REPO/deploy/smoke" "$REPO/telemetry" "$WORK/"
mkdir -p "$WORK/sources"
echo "$TAG" >"$WORK/VERSION"

secret() { openssl rand -hex "${1:-24}"; }
KC_ADMIN=kcadmin KC_ADMIN_PASSWORD=$(secret 16)
FIRST_ADMIN="admin" FIRST_ADMIN_PASSWORD="$(secret 8)-Rag1"
profiles=keycloak
[ "${SMOKE_ALL_PROFILES:-0}" = 1 ] && profiles=keycloak,connector,telemetry
cat >"$WORK/.env" <<EOF
RAG_SITE_ADDRESS=$ADDRESS
RAG_TLS=internal
RAG_PUBLIC_URL=$URL
RAG_VERSION=$TAG
RAG_IMAGE_REGISTRY=local
POSTGRES_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
ENVIRONMENT=production
DEBUG=false
INGESTION__CONCURRENCY=1
COMPOSE_PROFILES=$profiles
SMOKE_HTTP_PORT=$HTTP_PORT
SMOKE_HTTPS_PORT=$HTTPS_PORT
RAG_IDP=keycloak
KEYCLOAK_ADMIN_USER=$KC_ADMIN
KEYCLOAK_ADMIN_PASSWORD=$KC_ADMIN_PASSWORD
RAG_FIRST_ADMIN_USER=$FIRST_ADMIN
RAG_FIRST_ADMIN_PASSWORD=$FIRST_ADMIN_PASSWORD
RAG_FIRST_ADMIN_EMAIL=admin@rag.local
AUTH__MODE=jwt
AUTH__ISSUER=$ISSUER
AUTH__JWKS_URL=http://keycloak:8080/idp/realms/rag/protocol/openid-connect/certs
AUTH__AUDIENCE=rag-api
AUTH__ROLES_CLAIM=roles
AUTH__GROUPS_CLAIM=groups
AUTH__ADMIN_ROLES=rag-admin
AUTH__QUERY_ROLES=rag-user
AUTH__AUDITOR_ROLES=rag-auditor
API_KEYS__ENFORCE=true
RAG_PUBLIC_AUTH_MODE=oidc
RAG_PUBLIC_OIDC_ISSUER=$ISSUER
RAG_PUBLIC_OIDC_CLIENT_ID=rag-ui
LLM__PROVIDER=openai-compatible
LLM__ENDPOINT=http://inference:8080/v1
LLM__API_KEY=
LLM__MODEL=stub-chat
EMBEDDING__PROVIDER=openai-compatible
EMBEDDING__ENDPOINT=http://inference:8080/v1
EMBEDDING__API_KEY=
EMBEDDING__MODEL=stub-embed
EMBEDDING__DIMENSION=384
LLM__ALLOWED_ENDPOINT_HOSTS=inference
EOF
if [ "${SMOKE_ALL_PROFILES:-0}" = 1 ]; then
  cat >>"$WORK/.env" <<EOF
OTEL__ENABLED=true
GRAFANA_ADMIN_PASSWORD=$(secret 12)
CONNECTOR_MOUNT_DIR=$WORK/sources
EOF
fi

# ── start ────────────────────────────────────────────────────────────────────────────────────────────────────────
log "Starting $PROJECT ($profiles) at $URL"
if ! dc up -d --wait --wait-timeout "$TIMEOUT" --quiet-pull >"$WORK/up.log" 2>&1; then
  tail -20 "$WORK/up.log"
  die "the stack did not become healthy within ${TIMEOUT}s"
fi

# Caddy's internal CA signed the site certificate; trusting it (rather than curl -k) proves the certificate is
# valid for the IP address an Operator browses to.
for _ in $(seq 1 20); do
  dc exec -T caddy cat /data/caddy/pki/authorities/local/root.crt >"$CA" 2>/dev/null && [ -s "$CA" ] && break
  sleep 2
done
[ -s "$CA" ] || die "Caddy's internal root certificate did not appear"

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
