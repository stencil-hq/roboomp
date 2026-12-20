#!/usr/bin/env bash
# robomp container entrypoint. No per-boot pip installs — everything is baked
# into the image; we only provision slot users and state dirs.
#
# Used by both the orchestrator (CMD: `python -m robomp serve`) and the
# sibling gh-proxy (compose command: `python -m robomp.proxy serve`). The
# proxy role never runs omp, so it skips agent-home and cache provisioning.
set -euo pipefail

SLOT_GROUP="${ROBOMP_SLOT_GROUP:-omp}"
SLOT_UID_BASE="${ROBOMP_SLOT_UID_BASE:-2001}"
MAX_SLOTS="${ROBOMP_MAX_CONCURRENCY:-8}"
ARTIFACT_CACHE_ROOT="${ROBOMP_ARTIFACT_CACHE_ROOT:-/data/artifact-cache}"
WORKSPACE_ROOT="${ROBOMP_WORKSPACE_ROOT:-/data/workspaces}"
LOG_DIR="${ROBOMP_LOG_DIR:-/data/logs}"
SQLITE_PATH="${ROBOMP_SQLITE_PATH:-/data/robomp.sqlite}"
AGENT_HOME="${ROBOMP_AGENT_HOME_DIR:-/srv/agent-home}"
AGENT_HOME_STAGE=/srv/agent-home-stage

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

# Shared tool caches (cargo registry, uv cache, ...): colon-separated
# ROBOMP_SHARED_CACHE_DIRS plus every `workspace.shared_caches[].path` declared
# anywhere in robomp.toml (top level, profiles, repos).
shared_cache_dirs=()
if [ -n "${ROBOMP_SHARED_CACHE_DIRS:-}" ]; then
    IFS=':' read -r -a shared_cache_dirs <<<"$ROBOMP_SHARED_CACHE_DIRS"
fi
if [ -n "${ROBOMP_CONFIG:-}" ] && [ -f "$ROBOMP_CONFIG" ]; then
    config_cache_dirs="$(python -c '
import os
from pathlib import Path

from robomp.repo_config import load_file_config

cfg = load_file_config(Path(os.environ["ROBOMP_CONFIG"]))
layers = [cfg, *cfg.profiles.values(), *cfg.repos.values()]
paths = dict.fromkeys(cache.path for layer in layers for cache in layer.workspace.shared_caches)
print("\n".join(paths))
')"
    if [ -n "$config_cache_dirs" ]; then
        mapfile -t -O "${#shared_cache_dirs[@]}" shared_cache_dirs <<<"$config_cache_dirs"
    fi
fi
for cache_dir in "${shared_cache_dirs[@]}"; do
    [ -n "$cache_dir" ] || continue
    if [[ "$cache_dir" != /* ]]; then
        echo "robomp: ignoring non-absolute shared cache path: $cache_dir" >&2
        continue
    fi
    mkdir -p "$cache_dir"
    share_with_slots "$cache_dir"
done

# Agent HOME: rebuilt from the read-only stage on every boot so removed host
# files disappear too. Root-owned and world-readable; agent subprocesses run
# with HOME=$AGENT_HOME without being able to modify it.
rm -rf "$AGENT_HOME/.agent" "$AGENT_HOME/.omp/agent"
mkdir -p "$AGENT_HOME/.agent" "$AGENT_HOME/.omp/agent"
if [ -d "$AGENT_HOME_STAGE" ]; then
    cp -a "$AGENT_HOME_STAGE/." "$AGENT_HOME/"
fi
chown -R root:root "$AGENT_HOME" || true
find "$AGENT_HOME" -type d -exec chmod 0755 {} +
find "$AGENT_HOME" -type f -exec chmod 0644 {} +

# omp registers daemon project presence under ~/.omp/run at startup, nesting
# per-project dirs (daemons/<hash>/clients) that any slot user must be able to
# create and enter regardless of which slot first made them: setgid + group
# $SLOT_GROUP keeps the whole tree group-writable (umask 0002 carries into
# slot processes, so new entries stay group-writable too).
mkdir -p "$AGENT_HOME/.omp/run"
chgrp -R "$SLOT_GROUP" "$AGENT_HOME/.omp/run"
chmod -R g+rwX "$AGENT_HOME/.omp/run"
find "$AGENT_HOME/.omp/run" -type d -exec chmod g+s {} +
chmod 2770 "$AGENT_HOME/.omp/run"

mkdir -p "$(dirname "$SQLITE_PATH")"
touch "$SQLITE_PATH"
for db_file in "$SQLITE_PATH" "$SQLITE_PATH-wal" "$SQLITE_PATH-shm"; do
    if [ -e "$db_file" ]; then
        chown root:root "$db_file"
        chmod 0600 "$db_file"
    fi
done

exec "$@"
