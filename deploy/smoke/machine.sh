# shellcheck shell=bash
# Bare Ubuntu 24.04 test machines for the install tests (sourced by install-test.sh and model-host-test.sh).
#
# A machine is a privileged, systemd-booted container with nothing but systemd in it. Docker inside keeps its
# images and volumes on real volumes (overlayfs cannot stack on the container's own), named after the machine.

MACHINE_IMAGE=rag-install-test-ubuntu:24.04

# build_machine_image WORKDIR
build_machine_image() {
  cat >"$1/Dockerfile" <<'EOF'
FROM ubuntu:24.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq systemd systemd-sysv >/dev/null \
 && rm -rf /var/lib/apt/lists/* \
 && systemctl mask getty.target console-getty.service systemd-logind.service systemd-udevd.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
EOF
  docker build -q -t "$MACHINE_IMAGE" "$1" >/dev/null
}

# start_machine NAME NETWORK MEMORY HOSTNAME: boots it and waits for systemd.
start_machine() {
  local name=$1 state=""
  docker run -d --name "$name" --hostname "$4" --privileged --cgroupns=private \
    --memory "$3" --tmpfs /run --tmpfs /run/lock \
    -v "$name-docker:/var/lib/docker" -v "$name-containerd:/var/lib/containerd" --network "$2" "$MACHINE_IMAGE" >/dev/null
  for _ in $(seq 1 60); do
    state=$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)
    case $state in running|degraded) return 0 ;; esac
    sleep 1
  done
  echo "systemd did not boot in $name (state: ${state:-none})" >&2
  return 1
}

# remove_machine NAME: the container and its Docker volumes.
remove_machine() {
  docker rm -f "$1" >/dev/null 2>&1 || true
  docker volume rm "$1-docker" "$1-containerd" >/dev/null 2>&1 || true
}

# machine_ip NAME NETWORK
machine_ip() { docker inspect -f "{{(index .NetworkSettings.Networks \"$2\").IPAddress}}" "$1"; }
