#!/usr/bin/env bash
# robomp container entrypoint. No per-boot pip installs — everything is baked
# into the image; we provision slot users and state dirs here, then hand the
# config-driven work (shared caches, `[toolchains]`, agent HOME, `[gateway]`)
# to `python -m robomp provision`.
#
# Used by both the orchestrator (CMD: `python -m robomp serve`) and the
# sibling gh-proxy (compose command: `python -m robomp.proxy serve`). The
# proxy role never runs omp, so it skips state-dir and agent provisioning.
set -euo pipefail

# `robomp setup` / `robomp init` only write a project into a bind mount: skip
# slot users and provisioning so they also run as the invoking host user
# (`docker run --user "$(id -u):$(id -g)" ...`) and leave host-owned files.
case "${1:-} ${2:-} ${3:-} ${4:-}" in
    "robomp setup "* | "robomp init "* | "python -m robomp setup"* | "python -m robomp init"*)
        exec "$@"
        ;;
esac

SLOT_GROUP="${ROBOMP_SLOT_GROUP:-omp}"
SLOT_UID_BASE="${ROBOMP_SLOT_UID_BASE:-2001}"
MAX_SLOTS="$((${ROBOMP_MAX_CONCURRENCY:-8} + ${ROBOMP_TRIAGE_CONCURRENCY:-2}))"
ARTIFACT_CACHE_ROOT="${ROBOMP_ARTIFACT_CACHE_ROOT:-/data/artifact-cache}"
WORKSPACE_ROOT="${ROBOMP_WORKSPACE_ROOT:-/data/workspaces}"
LOG_DIR="${ROBOMP_LOG_DIR:-/data/logs}"
SQLITE_PATH="${ROBOMP_SQLITE_PATH:-/data/robomp.sqlite}"

# The `./config:/config:ro` bundle: pick up its robomp.toml unless the
# operator chose a config explicitly (an explicitly empty ROBOMP_CONFIG
# disables discovery).
if [ -z "${ROBOMP_CONFIG+x}" ] && [ -f /config/robomp.toml ]; then
    export ROBOMP_CONFIG=/config/robomp.toml
fi

# Shared git metadata under $WORKSPACE_ROOT/_pool is intentionally group
# writable by $SLOT_GROUP so interrupted work can resume on a different slot
# user. Keep new files and directories compatible with that model.
umask 0002

# Detect the proxy role by inspecting the command. Compose passes `command:`
# as $@ here (after tini --), so $1=python, $2=-m, $3=robomp.proxy is the
# canonical shape; we also accept a single concatenated arg for safety.
is_proxy_role=0
if [ "${1:-}" = "python" ] && [ "${2:-}" = "-m" ] && [[ "${3:-}" == robomp.proxy* ]]; then
    is_proxy_role=1
elif [[ "${1:-}" == *"robomp.proxy"* ]]; then
    is_proxy_role=1
fi

# Shared slot group (GID = SLOT_UID_BASE - 1, i.e. 2000 by default) plus one
# user + private group per slot: ${SLOT_GROUP}-1..N with UIDs/GIDs
# SLOT_UID_BASE..SLOT_UID_BASE+N-1.
/usr/sbin/groupadd -f -g "$((SLOT_UID_BASE - 1))" "$SLOT_GROUP"
for i in $(seq 1 "$MAX_SLOTS"); do
    slot_user="${SLOT_GROUP}-$i"
    slot_id=$((SLOT_UID_BASE + i - 1))
    /usr/sbin/groupadd -f -g "$slot_id" "$slot_user"
    id -u "$slot_user" >/dev/null 2>&1 \
        || /usr/sbin/useradd -u "$slot_id" -g "$slot_user" -G "$SLOT_GROUP" -M -N -s /usr/sbin/nologin "$slot_user"
    /usr/sbin/usermod -g "$slot_user" -a -G "$SLOT_GROUP" "$slot_user"
done

if [ "$is_proxy_role" -eq 1 ]; then
    exec "$@"
fi

# Re-own a tree as root:$SLOT_GROUP with setgid group-writable dirs so every
# slot user can share it regardless of which slot created an entry.
share_with_slots() {
    chown -R "root:$SLOT_GROUP" "$@"
    find "$@" -type d -exec chmod 2770 {} +
    find "$@" -type f -perm /111 -exec chmod 0770 {} +
    find "$@" -type f ! -perm /111 -exec chmod 0660 {} +
}

mkdir -p "$WORKSPACE_ROOT/_pool" "$LOG_DIR"
share_with_slots "$WORKSPACE_ROOT/_pool"
chmod 0700 "$LOG_DIR"

# Artifact cache: orchestrator-only store of verified build outputs; slots
# never touch it directly.
mkdir -p "$ARTIFACT_CACHE_ROOT"
chown root:root "$ARTIFACT_CACHE_ROOT"
chmod 0700 "$ARTIFACT_CACHE_ROOT"

# Config-driven provisioning: shared tool caches, `[toolchains]` (mise +
# rustup + shims under $ROBOMP_TOOLCHAINS_ROOT), the root-owned agent HOME
# (/srv/agent-home-stage, /config/agent, `home_files`, `[gateway]` →
# models.yml) and the slot-writable $ROBOMP_AGENT_HOME_DIR/.omp/run.
python -m robomp provision

mkdir -p "$(dirname "$SQLITE_PATH")"
touch "$SQLITE_PATH"
for db_file in "$SQLITE_PATH" "$SQLITE_PATH-wal" "$SQLITE_PATH-shm"; do
    if [ -e "$db_file" ]; then
        chown root:root "$db_file"
        chmod 0600 "$db_file"
    fi
done

exec "$@"
