#!/usr/bin/env bash
# Unattended install test (seam (b) of the production-deployment spec). For maintainers; not shipped.
#
# Starts a fresh Ubuntu 24.04 machine as a privileged, systemd-booted container with nothing but systemd in it,
# and a stub OpenAI-compatible Inference endpoint beside it. Then it runs this checkout's deploy/install.sh inside,
# unattended and building from source (the committed HEAD, cloned from a git bundle), the way an Operator would on
# a bare VM, and checks what the Operator would see:
#
#   1. a host below the minimum (1 vCPU by CPU affinity; 3 GB by a memory limit) is refused with a clear message
#      before Docker, the firewall or any setting is touched;
#   2. an install that fails half-way (unreachable embedding endpoint) can simply be run again;
#   3. the install finishes without prompts: Docker and Compose installed, Docker logs capped, unattended
#      security upgrades on, `ragctl status` passes, ufw allows only 22, 80 and 443, the env file is root-only
#      (600), the PDF parser (Docling) models are cached, the platform answers through Caddy;
#   4. re-running it without --force refuses, and with --force keeps every secret and the data and ends healthy.
#
#   deploy/smoke/install-test.sh
#
# Environment:
#   INSTALL_TEST_MEMORY   memory cap of the test machine (default 5g); the installer sizes the stack by it, so
#                         the default installs the 4 GB profile
#   INSTALL_TEST_KEEP=1   leave the machine running afterwards (prints the commands that remove it)
#
# Needs Docker that can run privileged containers (Docker Desktop or a Linux host with cgroup v2), about 5 GB of
# free Docker memory, 30 GB of Docker disk, internet access, and 20-40 minutes (the images are built inside).
#
# Exit status: 0 when every check passes, 1 otherwise.
set -Eeuo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
NAME="rag-install-test-$(date +%s)"
IMAGE=rag-install-test-ubuntu:24.04
WORK=$(mktemp -d "${TMPDIR:-/tmp}/rag-install-test.XXXXXX")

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
    log "Left running (INSTALL_TEST_KEEP=1): docker exec -it $NAME bash"
    echo "  remove with: docker rm -f $NAME $NAME-inference; docker network rm $NAME; docker volume rm $NAME-docker $NAME-containerd"
  else
    log "Removing $NAME"
    docker rm -f "$NAME" "$NAME-inference" >/dev/null 2>&1 || true
    docker network rm "$NAME" >/dev/null 2>&1 || true
    docker volume rm "$NAME-docker" "$NAME-containerd" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Run a command as root on the test machine.
on_vm() { docker exec "$NAME" bash -c "$1"; }

# ── the machine ──────────────────────────────────────────────────────────────────────────────────────────────────
command -v docker >/dev/null || die "docker is required"
git -C "$REPO" diff --quiet HEAD -- deploy backend frontend telemetry ||
  printf '%sNOTE:%s uncommitted changes are not tested: the installer clones the committed HEAD\n' "$B" "$N"
SHA=$(git -C "$REPO" rev-parse HEAD)
git -C "$REPO" bundle create -q "$WORK/src.bundle" HEAD

log "Building the bare Ubuntu 24.04 image (systemd only)"
cat >"$WORK/Dockerfile" <<'EOF'
FROM ubuntu:24.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq systemd systemd-sysv >/dev/null \
 && rm -rf /var/lib/apt/lists/* \
 && systemctl mask getty.target console-getty.service systemd-logind.service systemd-udevd.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
EOF
docker build -q -t "$IMAGE" "$WORK" >/dev/null

docker network create "$NAME" >/dev/null
docker run -d --name "$NAME-inference" --network "$NAME" \
  -v "$REPO/deploy/smoke/inference_stub.py:/stub.py:ro" -e STUB_EMBED_MODELS=stub-embed:384 \
  python:3.12-alpine python /stub.py >/dev/null
# Docker in the machine keeps its images and volumes on real volumes: overlayfs cannot stack on the container's own.
docker run -d --name "$NAME" --hostname rag-vm --privileged --cgroupns=private \
  --memory "${INSTALL_TEST_MEMORY:-5g}" --tmpfs /run --tmpfs /run/lock \
  -v "$NAME-docker:/var/lib/docker" -v "$NAME-containerd:/var/lib/containerd" --network "$NAME" "$IMAGE" >/dev/null
for _ in $(seq 1 60); do
  state=$(docker exec "$NAME" systemctl is-system-running 2>/dev/null || true)
  case $state in running|degraded) break ;; esac
  sleep 1
done
case $state in running|degraded) ;; *) die "systemd did not boot in the test machine (state: ${state:-none})" ;; esac
docker cp "$WORK/src.bundle" "$NAME:/root/src.bundle"
docker cp "$REPO/deploy/install.sh" "$NAME:/root/install.sh"
VM_IP=$(docker inspect -f "{{(index .NetworkSettings.Networks \"$NAME\").IPAddress}}" "$NAME")
STUB_IP=$(docker inspect -f "{{(index .NetworkSettings.Networks \"$NAME\").IPAddress}}" "$NAME-inference")

# The unattended answers, as an Operator would pass them through cloud-init.
INSTALL_ENV="RAG_NONINTERACTIVE=1 RAG_YES=1 RAG_BUILD_FROM_SOURCE=1 RAG_GIT_URL=/root/src.bundle RAG_GIT_REF=$SHA \
RAG_ADDRESS=$VM_IP RAG_IDP=keycloak RAG_CHAT_SOURCE=openai-compatible RAG_CHAT_URL=http://$STUB_IP:8080/v1 \
RAG_CHAT_MODEL=stub-chat RAG_EMBED_SOURCE=same RAG_EMBED_MODEL=stub-embed RAG_TELEMETRY=n RAG_CONNECTOR=n"
vm_install() { on_vm "$INSTALL_ENV $1 bash /root/install.sh ${2:-} </dev/null" >"$WORK/install.log" 2>&1; }
show_log() { tail -n "${1:-25}" "$WORK/install.log" | sed 's/^/        /'; }
env_get() { on_vm "sed -n 's/^$1=//p' /opt/enterprise-rag/.env | tail -n1"; }
vm_psql() { on_vm "docker exec enterprise-rag-postgres-1 psql -U rag_user -d rag_db -tAc \"$1\""; }
check_status() {
  if on_vm 'ragctl status' >"$WORK/status" 2>&1; then pass "$1"; else fail "$1"; sed 's/^/        /' "$WORK/status"; fi
}
check_env_file() {
  local perm; perm=$(on_vm 'stat -c "%U %a" /opt/enterprise-rag/.env' || true)
  [ "$perm" = "root 600" ] && pass "$1" || fail "$1" "$perm"
}

log "Checks (the machine is $VM_IP; the stub Inference endpoint is $STUB_IP:8080)"

# ── 1. below the minimum ─────────────────────────────────────────────────────────────────────────────────────────
on_vm 'taskset -c 0 true' || die "taskset is missing in the test machine"
if vm_install "taskset -c 0"; then
  fail "a 1 vCPU host is refused" "the install succeeded"; show_log
elif grep -q "needs at least 2 vCPU (found 1)" "$WORK/install.log" && ! on_vm 'test -e /opt/enterprise-rag/.env'; then
  pass "a 1 vCPU host is refused before Docker or any setting is touched ($(grep -o 'needs at least 2 vCPU (found 1)' "$WORK/install.log"))"
else
  fail "a 1 vCPU host is refused with a clear message"; show_log
fi

# The RAM check reads the cgroup limit, as on any container or LXC host; ragctl's own check_host, nothing else.
if out=$(docker run --rm --memory 3g -v "$REPO/deploy/ragctl:/ragctl:ro" "$IMAGE" bash -c '. /ragctl; check_host' 2>&1); then
  fail "a 3 GB host is refused" "check_host passed"
elif [[ "$out" == *"needs at least 4 GB RAM (found 3072 MB)"* ]]; then
  pass "a 3 GB host is refused (needs at least 4 GB RAM (found 3072 MB))"
else
  fail "a 3 GB host is refused with a clear message" "$out"
fi

# ── 2. a failed install can be run again ─────────────────────────────────────────────────────────────────────────
if vm_install "RAG_CHAT_URL=http://$STUB_IP:9/v1"; then
  fail "an unreachable endpoint stops the install" "it succeeded"; show_log
elif grep -q "could not reach http://$STUB_IP:9/v1/embeddings" "$WORK/install.log"; then
  pass "an unreachable embedding endpoint stops the install with a clear message"
else
  fail "an unreachable endpoint stops the install with a clear message"; show_log
fi
FIRST_PG_PASSWORD=$(env_get POSTGRES_PASSWORD || true)

# ── 3. the install ───────────────────────────────────────────────────────────────────────────────────────────────
log "Installing (builds the images inside the machine; this takes a while)"
if vm_install ""; then
  pass "the unattended install finishes without prompts after the failed one, with no --force"
else
  fail "the unattended install" "exit $?"; show_log 60
  die "cannot continue without an installation"
fi
grep -qi 'already installed' "$WORK/install.log" && fail "the re-run after a failure was refused"
[ "$(env_get POSTGRES_PASSWORD)" = "$FIRST_PG_PASSWORD" ] && [ -n "$FIRST_PG_PASSWORD" ] &&
  pass "the secrets generated by the failed attempt were kept" || fail "the secrets generated by the failed attempt were kept"

if on_vm 'docker --version && docker compose version' >"$WORK/out" 2>&1; then
  pass "Docker and the Compose plugin were installed ($(tr '\n' ' ' <"$WORK/out" | cut -c1-90))"
else
  fail "Docker and the Compose plugin were installed" "$(cat "$WORK/out")"
fi
log_opts=$(on_vm "python3 -c 'import json; o=json.load(open(\"/etc/docker/daemon.json\"))[\"log-opts\"]; print(o[\"max-size\"], \"x\", o[\"max-file\"])'" || true)
if [ -n "$log_opts" ] && on_vm "docker info -f '{{.LoggingDriver}}' | grep -qx json-file"; then
  pass "Docker log rotation is configured (json-file, $log_opts)"
else
  fail "Docker log rotation is configured"
fi
if on_vm 'dpkg -s unattended-upgrades >/dev/null && grep -q "Unattended-Upgrade \"1\"" /etc/apt/apt.conf.d/20auto-upgrades'; then
  pass "unattended security upgrades are on"
else
  fail "unattended security upgrades are on"
fi

check_status "ragctl status passes: every service healthy, health ok, both model endpoints answer"

on_vm 'ufw status verbose' >"$WORK/ufw" 2>&1 || true
ports=$(awk '/^--/ {t=1; next} t && NF {print $1}' "$WORK/ufw" | sed 's/ (v6)//; s|/.*||' | sort -u | paste -sd, -)
if grep -q '^Status: active' "$WORK/ufw" && grep -q 'deny (incoming)' "$WORK/ufw" && [ "$ports" = "22,443,80" ]; then
  pass "ufw is active, denies incoming by default and allows only 22, 80 and 443"
else
  fail "ufw allows only 22, 80 and 443" "ports: ${ports:-none}"; sed 's/^/        /' "$WORK/ufw"
fi

check_env_file "the env file is owned by root with mode 600"

models=$(on_vm 'docker exec enterprise-rag-api-1 sh -c "ls \$HF_HOME/hub 2>/dev/null || ls /data/hf-cache/hub"' | grep -i docling | paste -sd' ' - || true)
[ -n "$models" ] && pass "the Docling models are cached ($models)" || fail "the Docling models are cached"

code=$(on_vm "curl -sk -o /dev/null -w '%{http_code}' https://$VM_IP/health" || true)
[ "$code" = 200 ] && pass "the platform answers through Caddy (https://$VM_IP/health 200)" || fail "https://$VM_IP/health" "$code"

# ── 4. re-running ────────────────────────────────────────────────────────────────────────────────────────────────
secrets() {
  on_vm 'cd /opt/enterprise-rag && for k in POSTGRES_PASSWORD REDIS_PASSWORD KEYCLOAK_ADMIN_PASSWORD RAG_FIRST_ADMIN_PASSWORD; do
    sed -n "s/^$k=//p" .env; done; cat backup.key'
}
BEFORE=$(secrets)
vm_psql "CREATE TABLE install_test_marker (note text); INSERT INTO install_test_marker VALUES ('kept')" >/dev/null ||
  fail "writing a marker row before the re-run"

if vm_install ""; then
  fail "re-running a finished install without --force is refused" "it ran"
elif grep -q 'already installed in /opt/enterprise-rag' "$WORK/install.log" && grep -q 'install --force' "$WORK/install.log"; then
  pass "re-running a finished install without --force is refused, naming --force"
else
  fail "re-running a finished install without --force is refused clearly"; show_log
fi

log "Re-running the install with --force"
if vm_install "" --force; then pass "the re-run with --force finishes"; else fail "the re-run with --force" "exit $?"; show_log 60; fi
[ "$(secrets)" = "$BEFORE" ] && pass "the re-run kept every secret and the backup key" || fail "the re-run kept every secret"
[ "$(vm_psql 'SELECT note FROM install_test_marker' 2>/dev/null)" = kept ] &&
  pass "the re-run kept the data (a row written before it is still there)" || fail "the re-run kept the data"
check_status "ragctl status passes after the re-run"
check_env_file "the env file is still owned by root with mode 600"

echo
FINISHED=1
if [ "$FAILURES" -eq 0 ]; then log "${G}All checks passed${N}"; else log "${R}$FAILURES check(s) failed${N}"; exit 1; fi
