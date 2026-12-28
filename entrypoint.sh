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
MAX_SLOTS="$((${ROBOMP_MAX_CONCURRENCY:-8} + ${ROBOMP_LIGHT_CONCURRENCY:-2}))"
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

# Shared tool caches are writable by ${SLOT_GROUP}-cache so every slot can fill them.
# Keep new files and directories compatible with that model.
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
# No slot user is a member: the orchestrator adds this group to trusted runs only.
/usr/sbin/groupadd -f -g "$((SLOT_UID_BASE - 2))" "${SLOT_GROUP}-cache"
for i in $(seq 1 "$MAX_SLOTS"); do
    slot_user="${SLOT_GROUP}-$i"
    slot_id=$((SLOT_UID_BASE + i - 1))
    /usr/sbin/groupadd -f -g "$slot_id" "$slot_user"
    id -u "$slot_user" >/dev/null 2>&1 \
        || /usr/sbin/useradd -u "$slot_id" -g "$slot_user" -G "$SLOT_GROUP" -M -N -s /usr/sbin/nologin "$slot_user"
    /usr/sbin/usermod -g "$slot_user" -a -G "$SLOT_GROUP" "$slot_user"
    # Runs contributors' code for this slot; in no shared group. The offset is
    # CODE_UID_OFFSET in robomp/config.py.
    code_user="${SLOT_GROUP}-code-$i"
    code_id=$((slot_id + 1000))
    /usr/sbin/groupadd -f -g "$code_id" "$code_user"
    id -u "$code_user" >/dev/null 2>&1 \
        || /usr/sbin/useradd -u "$code_id" -g "$code_user" -M -N -s /usr/sbin/nologin "$code_user"
done

# Git in the clone pools runs as this user, never as root. Its uid is the
# shared group's gid, which no slot has.
id -u "${SLOT_GROUP}-pool" >/dev/null 2>&1 \
    || /usr/sbin/useradd -u "$((SLOT_UID_BASE - 1))" -g "$SLOT_GROUP" -M -N -s /usr/sbin/nologin "${SLOT_GROUP}-pool"

if [ "$is_proxy_role" -eq 1 ]; then
    exec "$@"
fi

mkdir -p "$WORKSPACE_ROOT/_pool" "$LOG_DIR"
# Slots only read the clone pools; every checkout is a repository of its own.
chown -R "${SLOT_GROUP}-pool:$SLOT_GROUP" "$WORKSPACE_ROOT/_pool"
chmod -R u+rwX,g+rX,g-w,o-rwx "$WORKSPACE_ROOT/_pool"
chown "root:$SLOT_GROUP" "$WORKSPACE_ROOT/_pool"
find "$WORKSPACE_ROOT/_pool" -type d -exec chmod g+s {} +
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

# Agents and the repo code they run talk to robomp over stdio only, so neither
# get a connection to its port. `-o lo` is all traffic that stays in this
# container, its own addresses included, and leaves other hosts' ports alone.
#
# Contributors' code may use the internet but no private address: those are the
# Docker host with its model gateway, gh-proxy, the LAN and cloud metadata.
restrict_network() {
    local port first last code_first code_last tables range
    local -a private
    read -r port first last code_first code_last < <(python -c '
from robomp.config import get_settings
cfg = get_settings()
print(cfg.bind_port, cfg.slot_uids[0], cfg.slot_uids[-1], cfg.code_uids[0], cfg.code_uids[-1])') || return 1
    for tables in iptables ip6tables; do
        # Files in /proc have no size, so `-s` cannot tell whether IPv6 is in use.
        if [ "$tables" = ip6tables ] && ! grep -qs . /proc/net/if_inet6; then
            continue
        fi
        if [ "$tables" = iptables ]; then
            # 168.63.129.16 is Azure's host agent, on a public address.
            private=(0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 168.63.129.16/32 169.254.0.0/16 172.16.0.0/12
                192.168.0.0/16 198.18.0.0/15 224.0.0.0/3)
        else
            # 64:ff9b::/96 maps every IPv4 address, private ones included.
            private=(64:ff9b::/96 fc00::/7 fe80::/10 ff00::/8)
        fi
        # The rules are already there after a restart that kept the network namespace.
        "$tables" -w -N ROBOMP_CODE 2>/dev/null || "$tables" -w -F ROBOMP_CODE || return 1
        "$tables" -w -A ROBOMP_CODE -o lo -j RETURN || return 1
        for range in "${private[@]}"; do
            "$tables" -w -A ROBOMP_CODE -d "$range" -j REJECT || return 1
        done
        first_in_output "$tables" -m owner --uid-owner "$code_first-$code_last" -j ROBOMP_CODE || return 1
        for range in "$first-$last" "$code_first-$code_last"; do
            first_in_output "$tables" -o lo -p tcp --dport "$port" -m owner --uid-owner "$range" \
                -j REJECT --reject-with tcp-reset || return 1
        done
    done
}

first_in_output() {
    "$1" -w -C OUTPUT "${@:2}" 2>/dev/null || "$1" -w -I OUTPUT "${@:2}"
}

mkdir -p "$(dirname "$SQLITE_PATH")"
touch "$SQLITE_PATH"
for db_file in "$SQLITE_PATH" "$SQLITE_PATH-wal" "$SQLITE_PATH-shm"; do
    if [ -e "$db_file" ]; then
        chown root:root "$db_file"
        chmod 0600 "$db_file"
    fi
done

if restrict_network; then
    # Only the rules above needed NET_ADMIN; nothing started from here gets it back.
    drop_net_admin=(setpriv --bounding-set=-net_admin --inh-caps=-net_admin --)
    if "${drop_net_admin[@]}" true; then
        exec "${drop_net_admin[@]}" "$@"
    fi
    echo "robomp: WARNING: keeping NET_ADMIN, dropping it needs SETPCAP" >&2
    exec "$@"
fi
echo "robomp: WARNING: agents can connect to the console port, only ROBOMP_REPLAY_TOKEN protects it," \
    "and pull request code can reach the private network; give this container 'cap_add: [NET_ADMIN]'" >&2
exec "$@"
