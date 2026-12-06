#!/usr/bin/env bash
# Enterprise Local RAG installer.
#
#   App VM:      curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash
#   Model host:  curl -fsSL https://raw.githubusercontent.com/0792211827/Enterprise-LOCAL-RAG/main/deploy/install.sh | sudo bash -s -- --model-host
#
# Downloads the deployment files of a release into /opt/enterprise-rag, links `ragctl` (or `ragctl-models`)
# into /usr/local/bin, then runs `ragctl install` (or `ragctl-models install`), which asks the remaining questions.
# Arguments after `bash -s --` go to that install, e.g. `--force`, which applies a finished install again (keeping
# its secrets and data). Re-running after a failed install needs no flag.
#
# Environment (all optional):
#   RAG_VERSION=v1.2.3          install this release instead of the latest
#   RAG_BUILD_FROM_SOURCE=1     no release needed: clone the repository and build the images on this VM
#   RAG_GIT_REF=main            branch, tag or commit to build when building from source
#   RAG_GIT_URL=...             repository to clone when building from source (default: the GitHub repository)
#   RAG_HOME=/opt/enterprise-rag
#   RAG_NONINTERACTIVE=1        never prompt; see docs/deployment/production.md for the variables to set
set -Eeuo pipefail

REPO="${RAG_REPO:-0792211827/Enterprise-LOCAL-RAG}"
RAG_HOME="${RAG_HOME:-/opt/enterprise-rag}"
export RAG_HOME RAG_REPO="$REPO"

log() { printf '\033[32m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: curl -fsSL ... | sudo bash"
[ "$(uname -s)" = Linux ] || die "Linux only (Ubuntu 22.04/24.04 LTS recommended)"

mode=app
args=()
for a in "$@"; do
  case $a in
    --model-host) mode=model-host ;;
    *) args+=("$a") ;;
  esac
done

if ! command -v curl >/dev/null || ! command -v tar >/dev/null || ! command -v python3 >/dev/null || ! command -v git >/dev/null; then
  log "Installing curl, tar, git, python3"
  if command -v apt-get >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl tar git python3 ca-certificates >/dev/null
  else
    die "please install curl, tar, git and python3 first"
  fi
fi

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT

if [ "${RAG_BUILD_FROM_SOURCE:-0}" = 1 ]; then
  ref="${RAG_GIT_REF:-main}"
  log "Fetching the source ($ref) into $RAG_HOME/src"
  mkdir -p "$RAG_HOME"
  if [ -d "$RAG_HOME/src/.git" ]; then
    git -C "$RAG_HOME/src" fetch -q --tags origin
    git -C "$RAG_HOME/src" checkout -q "$ref"
    git -C "$RAG_HOME/src" pull -q --ff-only 2>/dev/null || true
  else
    rm -rf "$RAG_HOME/src"
    git clone -q "${RAG_GIT_URL:-https://github.com/$REPO.git}" "$RAG_HOME/src"
    git -C "$RAG_HOME/src" checkout -q "$ref"
  fi
  version="source-$(git -C "$RAG_HOME/src" rev-parse --short HEAD)"
  bundle="$tmp/enterprise-rag-deploy"
  mkdir -p "$bundle"
  cp -R "$RAG_HOME/src/deploy/." "$bundle/"
  cp -R "$RAG_HOME/src/telemetry" "$bundle/"
  export RAG_IMAGE_REGISTRY=local
else
  version="${RAG_VERSION:-}"
  if [ -z "$version" ]; then
    version=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null |
      python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])' 2>/dev/null) ||
      die "no published release found for $REPO. Build from source instead:
  curl -fsSL https://raw.githubusercontent.com/$REPO/main/deploy/install.sh | sudo RAG_BUILD_FROM_SOURCE=1 bash"
  fi
  log "Downloading Enterprise Local RAG $version"
  curl -fsSL "https://github.com/$REPO/releases/download/$version/enterprise-rag-deploy.tar.gz" -o "$tmp/b.tgz" ||
    die "release $version has no enterprise-rag-deploy.tar.gz"
  tar -xzf "$tmp/b.tgz" -C "$tmp"
  bundle="$tmp/enterprise-rag-deploy"
fi
export RAG_VERSION="$version"

if [ "$mode" = model-host ]; then
  mkdir -p "$RAG_HOME/model-host"
  # Replace the files but keep .env: it holds the API key the app VMs use.
  find "$RAG_HOME/model-host" -mindepth 1 -maxdepth 1 ! -name .env -exec rm -rf {} +
  cp -R "$bundle/model-host/." "$RAG_HOME/model-host/"
  chmod 755 "$RAG_HOME/model-host/ragctl-models"
  ln -sf "$RAG_HOME/model-host/ragctl-models" /usr/local/bin/ragctl-models
  log "Installed ragctl-models ($version)"
  exec /usr/local/bin/ragctl-models install "${args[@]}"
fi

# Same layout as ragctl's install_files (used on upgrades).
mkdir -p "$RAG_HOME"
cp "$bundle/compose.yml" "$bundle/Caddyfile" "$RAG_HOME/"
for d in keycloak postgres-init telemetry model-host; do
  rm -rf "${RAG_HOME:?}/$d"
  [ -d "$bundle/$d" ] && cp -R "$bundle/$d" "$RAG_HOME/"
done
install -m 755 "$bundle/ragctl" "$RAG_HOME/ragctl"
ln -sf "$RAG_HOME/ragctl" /usr/local/bin/ragctl
echo "$version" >"$RAG_HOME/VERSION"
log "Installed ragctl ($version) into $RAG_HOME"

# `curl | bash` leaves stdin on the pipe; ragctl reads answers from /dev/tty.
exec /usr/local/bin/ragctl install "${args[@]}"
