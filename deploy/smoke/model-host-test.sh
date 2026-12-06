#!/usr/bin/env bash
# Model host install test (ticket 07; seam (b) of the production-deployment spec). For maintainers; not shipped.
#
# Starts two bare Ubuntu 24.04 machines (privileged, systemd-booted containers with nothing but systemd in them) on
# one private network, a Model host without a GPU and an app VM, plus an outsider container on the same network.
# Then it does what an Operator would, unattended, with this checkout's committed HEAD (cloned from a git bundle):
#
#   1. `install.sh --model-host` on the Model host finishes on the CPU (no NVIDIA steps, no prompt, no RAG_YES)
#      and pulls a small chat model and a small embedding model;
#   2. the gateway answers 401 without the key (or with a wrong one), 404 outside /v1 (Ollama's own API included),
#      and proxies chat and embeddings with the key;
#   3. ufw allows the gateway port only from the app VM: the outsider cannot connect, and Ollama's own port is
#      reachable from neither;
#   4. `ragctl-models` lists, pulls and removes models and shows the key; re-running the install keeps the key;
#   5. `install.sh` on the app VM, choosing "My own Model host" with what the Model host printed, finishes;
#      `ragctl models check` passes against the Model host; and an Application answers a question about an
#      ingested Document end to end (ask_e2e.py, through Caddy, with the Model host's chat and embedding models).
#
#   deploy/smoke/model-host-test.sh
#
# Environment:
#   MODELHOST_TEST_APP=0           stop after step 4 (skips the app VM, which builds the images: about 30 minutes)
#   MODELHOST_TEST_CHAT_MODEL      chat model the Model host pulls (default qwen2.5:0.5b, about 400 MB)
#   MODELHOST_TEST_EMBED_MODEL     embedding model (default all-minilm, about 50 MB, 384 dimensions)
#   MODELHOST_TEST_MEMORY          memory cap of the Model host (default 3g)
#   INSTALL_TEST_MEMORY            memory cap of the app VM (default 5g)
#   INSTALL_TEST_KEEP=1            leave the machines running afterwards (prints the commands that remove them)
#
# Needs Docker that can run privileged containers (Docker Desktop or a Linux host with cgroup v2), python3, about
# 7 GB of free Docker memory with the app VM, 30 GB of Docker disk, internet access, and 30-50 minutes. The Model
# host machine is privileged, so it sees the host's PCI devices: run it where there is no NVIDIA GPU (Docker Desktop
# hides it), or the installer takes the GPU path.
#
# Exit status: 0 when every check passes, 1 otherwise.
set -Eeuo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
NAME="rag-modelhost-test-$(date +%s)"
MH="$NAME-mh" APP="$NAME-app" OUTSIDER="$NAME-outsider"
CHAT=${MODELHOST_TEST_CHAT_MODEL:-qwen2.5:0.5b}
EMBED=${MODELHOST_TEST_EMBED_MODEL:-all-minilm}
EXTRA=snowflake-arctic-embed:22m
PORT=11435
WORK=$(mktemp -d "${TMPDIR:-/tmp}/rag-modelhost-test.XXXXXX")
# shellcheck source=machine.sh
. "$REPO/deploy/smoke/machine.sh"

if [ -t 1 ]; then G=$'\e[32m' R=$'\e[31m' B=$'\e[1m' N=$'\e[0m'; else G='' R='' B='' N=''; fi
log()  { printf '%s==>%s %s\n' "$B" "$N" "$*"; }
die()  { printf '%sERROR:%s %s\n' "$R" "$N" "$*" >&2; exit 1; }
FAILURES=0
pass() { printf '  %sPASS%s  %s\n' "$G" "$N" "$1"; }
fail() { printf '  %sFAIL%s  %s%s\n' "$R" "$N" "$1" "${2:+: $2}"; FAILURES=$((FAILURES + 1)); }

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  [ "$status" -ne 0 ] || [ "${FINISHED:-0}" = 1 ] || status=1
  if [ "${INSTALL_TEST_KEEP:-0}" = 1 ]; then
    log "Left running (INSTALL_TEST_KEEP=1): docker exec -it $MH bash / docker exec -it $APP bash"
    echo "  remove with: docker rm -f $MH $APP $OUTSIDER; docker network rm $NAME;" \
      "docker volume rm $MH-docker $MH-containerd $APP-docker $APP-containerd"
  else
    log "Removing $NAME"
    remove_machine "$MH"; remove_machine "$APP"
    docker rm -f "$OUTSIDER" >/dev/null 2>&1 || true
    docker network rm "$NAME" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

on_mh()  { docker exec "$MH" bash -c "$1"; }
on_app() { docker exec "$APP" bash -c "$1"; }
show() { tail -n "${2:-25}" "$1" | sed 's/^/        /'; }
mh_env() { on_mh "sed -n 's/^$1=//p' /opt/enterprise-rag/model-host/.env | tail -n1"; }
# can_connect CONTAINER IP PORT: "open" or the error, with a 5 s timeout (a firewall DROP times out).
can_connect() {
  docker exec "$1" python3 -c 'import socket,sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), 5).close(); print("open")
except OSError as exc:
    print(type(exc).__name__)' "$2" "$3"
}

# ── the machines ─────────────────────────────────────────────────────────────────────────────────────────────────
command -v docker >/dev/null || die "docker is required"
command -v python3 >/dev/null || die "python3 is required"
git -C "$REPO" diff --quiet HEAD -- deploy backend frontend telemetry ||
  printf '%sNOTE:%s uncommitted changes are not tested: the installers clone the committed HEAD\n' "$B" "$N"
SHA=$(git -C "$REPO" rev-parse HEAD)
git -C "$REPO" bundle create -q "$WORK/src.bundle" HEAD

log "Building the bare Ubuntu 24.04 image (systemd only)"
build_machine_image "$WORK"
docker network create "$NAME" >/dev/null
start_machine "$MH" "$NAME" "${MODELHOST_TEST_MEMORY:-3g}" rag-models || die "the Model host did not boot"
start_machine "$APP" "$NAME" "${INSTALL_TEST_MEMORY:-5g}" rag-vm || die "the app VM did not boot"
docker run -d --name "$OUTSIDER" --network "$NAME" python:3.12-alpine sleep infinity >/dev/null
for m in "$MH" "$APP"; do
  docker cp "$WORK/src.bundle" "$m:/root/src.bundle"
  docker cp "$REPO/deploy/install.sh" "$m:/root/install.sh"
done
docker cp "$REPO/deploy/smoke/ask_e2e.py" "$APP:/root/ask_e2e.py"
MH_IP=$(machine_ip "$MH" "$NAME")
APP_IP=$(machine_ip "$APP" "$NAME")
OUTSIDER_IP=$(machine_ip "$OUTSIDER" "$NAME")
SOURCE_ENV="RAG_BUILD_FROM_SOURCE=1 RAG_GIT_URL=/root/src.bundle RAG_GIT_REF=$SHA"

log "Checks (Model host $MH_IP, app VM $APP_IP, outsider $OUTSIDER_IP)"

# ── 1. the Model host install, on the CPU ────────────────────────────────────────────────────────────────────────
# As an Operator would pass it through cloud-init. No RAG_YES: no GPU is not a question in unattended mode.
MH_ENV="RAG_NONINTERACTIVE=1 $SOURCE_ENV RAG_APP_IPS=$APP_IP RAG_MODELHOST_CHAT_MODEL=$CHAT RAG_MODELHOST_EMBED_MODEL=$EMBED"
mh_install() { on_mh "$MH_ENV bash /root/install.sh --model-host </dev/null" >"$WORK/$1" 2>&1; }

log "Installing the Model host (downloads Ollama, $CHAT and $EMBED)"
if mh_install mh-install.log; then
  pass "install.sh --model-host finishes unattended without a GPU"
else
  fail "install.sh --model-host" "exit $?"; show "$WORK/mh-install.log" 60
  die "cannot continue without a Model host"
fi
if grep -q 'No NVIDIA GPU found' "$WORK/mh-install.log" && [ "$(mh_env MODEL_GPU)" = 0 ] &&
  ! grep -qiE 'nvidia (driver|container toolkit)|ERROR' "$WORK/mh-install.log" && ! on_mh 'command -v nvidia-ctk' >/dev/null; then
  pass "it fell back to the CPU with a warning and took no NVIDIA step"
else
  fail "the CPU fallback without NVIDIA steps"; show "$WORK/mh-install.log" 40
fi
on_mh 'ragctl-models list' >"$WORK/list" 2>&1 || true
if grep -q "^$CHAT" "$WORK/list" && grep -q "^$EMBED" "$WORK/list"; then
  pass "it pulled $CHAT and $EMBED"
else
  fail "it pulled $CHAT and $EMBED"; show "$WORK/list"
fi
ENDPOINT=$(sed -n 's/.*Endpoint: *\(http[^ ]*\).*/\1/p' "$WORK/mh-install.log" | sed 's/\x1b\[[0-9;]*m//g' | tail -n1)
KEY=$(mh_env MODEL_API_KEY)
[ "$ENDPOINT" = "http://$MH_IP:$PORT/v1" ] && pass "it prints the endpoint for the app VM ($ENDPOINT)" ||
  fail "it prints the endpoint http://$MH_IP:$PORT/v1" "${ENDPOINT:-none}"
ENDPOINT="http://$MH_IP:$PORT/v1"

# ── 2. the gateway, from the app VM ──────────────────────────────────────────────────────────────────────────────
on_app 'command -v curl >/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates python3 >/dev/null)'
# gw PATH [curl options]: the status code, the body in /tmp/body on the app VM.
gw() { local path=$1; shift; on_app "curl -s --max-time 300 -o /tmp/body -w '%{http_code}' $* '$ENDPOINT${path#/v1}'" || true; }
gw_url() { on_app "curl -s --max-time 30 -o /dev/null -w '%{http_code}' ${2:-} 'http://$MH_IP:$PORT$1'" || true; }
AUTH="-H 'Authorization: Bearer $KEY'"
gw_body() { on_app "python3 -c 'import json; j=json.load(open(\"/tmp/body\")); print($1)'"; }

codes="$(gw_url /v1/models) $(gw_url /v1/models "-H 'Authorization: Bearer wrong'") $(gw_url /v1/chat/completions "-X POST")"
[ "$codes" = "401 401 401" ] && pass "without the key (or with a wrong one) the gateway answers 401" ||
  fail "401 without the key" "got $codes for /v1/models, wrong key, POST chat"
codes="$(gw_url /api/tags "$AUTH") $(gw_url / "$AUTH") $(gw_url /api/pull "$AUTH -X POST")"
[ "$codes" = "404 404 404" ] && pass "outside /v1 the gateway answers 404, even with the key (Ollama's own API is hidden)" ||
  fail "404 outside /v1" "got $codes for /api/tags, /, POST /api/pull"
code=$(gw /v1/chat/completions "$AUTH -H 'Content-Type: application/json' -d '{\"model\":\"$CHAT\",\"messages\":[{\"role\":\"user\",\"content\":\"Reply with: pong\"}],\"max_tokens\":8}'")
reply=$([ "$code" = 200 ] && gw_body 'j["choices"][0]["message"]["content"].strip()[:40]' || true)
[ -n "$reply" ] && pass "with the key it proxies chat ($CHAT replied: $reply)" || fail "chat through the gateway" "http $code"
code=$(gw /v1/embeddings "$AUTH -H 'Content-Type: application/json' -d '{\"model\":\"$EMBED\",\"input\":[\"probe\"]}'")
dim=$([ "$code" = 200 ] && gw_body 'len(j["data"][0]["embedding"])' || true)
[ "${dim:-0}" -gt 0 ] && pass "with the key it proxies embeddings ($EMBED: $dim dimensions)" || fail "embeddings through the gateway" "http $code"

# ── 3. the firewall ──────────────────────────────────────────────────────────────────────────────────────────────
on_mh 'ufw status' >"$WORK/ufw" 2>&1 || true
rules=$(grep -E "^$PORT(/tcp)? " "$WORK/ufw" | awk '{print $NF}' | sort -u | paste -sd, - || true)
if grep -q '^Status: active' "$WORK/ufw" && [ "$rules" = "$APP_IP" ]; then
  pass "ufw is active and allows port $PORT only from the app VM ($APP_IP)"
else
  fail "ufw allows port $PORT only from $APP_IP" "rules from: ${rules:-none}"; show "$WORK/ufw"
fi
from_app=$(can_connect "$APP" "$MH_IP" "$PORT") from_outsider=$(can_connect "$OUTSIDER" "$MH_IP" "$PORT")
[ "$from_app" = open ] && [ "$from_outsider" != open ] &&
  pass "the app VM connects to port $PORT; another machine on the network cannot ($from_outsider)" ||
  fail "only the app VM connects to port $PORT" "app VM: $from_app, outsider: $from_outsider"
ollama_app=$(can_connect "$APP" "$MH_IP" 11434) ollama_outsider=$(can_connect "$OUTSIDER" "$MH_IP" 11434)
[ "$ollama_app" != open ] && [ "$ollama_outsider" != open ] &&
  pass "Ollama's own port 11434 is reachable from neither" || fail "Ollama is not exposed" "app VM: $ollama_app, outsider: $ollama_outsider"

# ── 4. ragctl-models ─────────────────────────────────────────────────────────────────────────────────────────────
shown=$(on_mh 'ragctl-models key' 2>&1 || true)
[[ "$shown" =~ ^[0-9a-f]{48}$ ]] && [ "$shown" = "$KEY" ] && pass "ragctl-models key shows the key" ||
  fail "ragctl-models key shows the key" "$shown"
models() { on_mh 'ragctl-models list' 2>&1 || true; }
if on_mh "ragctl-models pull $EXTRA" >"$WORK/pull.log" 2>&1 && grep -q "^$EXTRA" <<<"$(models)"; then
  pass "ragctl-models pull adds $EXTRA to ragctl-models list"
else
  fail "ragctl-models pull $EXTRA"; show "$WORK/pull.log"
fi
if on_mh "ragctl-models rm $EXTRA" >"$WORK/rm.log" 2>&1 && ! grep -q "^$EXTRA" <<<"$(models)" &&
  grep -q "^$CHAT" <<<"$(models)"; then
  pass "ragctl-models rm removes it and keeps the others"
else
  fail "ragctl-models rm $EXTRA"; show "$WORK/rm.log"
fi

log "Re-running install.sh --model-host"
if mh_install mh-rerun.log && grep -q 'embeddings .*: ok' "$WORK/mh-rerun.log" && [ "$(mh_env MODEL_API_KEY)" = "$KEY" ]; then
  pass "re-running the install keeps the key and passes its own chat and embeddings test"
else
  fail "re-running the install keeps the key" "key $([ "$(mh_env MODEL_API_KEY)" = "$KEY" ] && echo kept || echo changed)"
  show "$WORK/mh-rerun.log" 40
fi

# ── 5. an app VM on the Model host ───────────────────────────────────────────────────────────────────────────────
if [ "${MODELHOST_TEST_APP:-1}" = 1 ]; then
  # Both machines share one Docker host here: unload the models (Ollama loads them again on the first request) so
  # the app VM's stack has the memory while it starts.
  on_mh "docker exec rag-models-ollama-1 ollama stop $CHAT; docker exec rag-models-ollama-1 ollama stop $EMBED" >/dev/null 2>&1 || true
  log "Installing the app VM on the Model host (builds the images inside the machine; this takes a while)"
  APP_ENV="RAG_NONINTERACTIVE=1 RAG_YES=1 $SOURCE_ENV RAG_ADDRESS=$APP_IP RAG_IDP=keycloak RAG_TELEMETRY=n RAG_CONNECTOR=n \
RAG_CHAT_SOURCE=modelhost RAG_CHAT_URL=$ENDPOINT RAG_CHAT_API_KEY=$KEY RAG_CHAT_MODEL=$CHAT \
RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=$EMBED"
  if on_app "$APP_ENV bash /root/install.sh </dev/null" >"$WORK/app-install.log" 2>&1; then
    pass "the app VM installs with \"My own Model host\" (unattended: RAG_CHAT_SOURCE=modelhost)"
    if on_app 'ragctl models check' >"$WORK/check" 2>&1 && [ "$(grep -c "$MH_IP:$PORT" "$WORK/check")" -ge 2 ]; then
      pass "ragctl models check passes against the Model host ($(grep -c "$MH_IP:$PORT" "$WORK/check") endpoints)"
    else
      fail "ragctl models check against the Model host"; show "$WORK/check"
    fi
    if on_app "python3 /root/ask_e2e.py https://$APP_IP /opt/enterprise-rag/.env $CHAT" >"$WORK/ask" 2>&1 &&
      answer=$(python3 -c 'import json,sys; j=json.loads(open(sys.argv[1]).read().strip().splitlines()[-1])
assert j["answer"].strip() and j["hits"] > 0, j; print(" ".join(j["answer"].split())[:120])' "$WORK/ask" 2>&1); then
      pass "an Application answers a question about an ingested Document end to end: $answer"
    else
      fail "an Application answers a question end to end" "${answer:-}"; show "$WORK/ask"
    fi
  else
    fail "the app VM install with the Model host" "exit $?"; show "$WORK/app-install.log" 60
  fi
fi

echo
FINISHED=1
if [ "$FAILURES" -eq 0 ]; then log "${G}All checks passed${N}"; else log "${R}$FAILURES check(s) failed${N}"; exit 1; fi
