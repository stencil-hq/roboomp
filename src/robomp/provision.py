"""Boot-time provisioning driven by `robomp.toml`.

Runs as root before `robomp serve` (container entrypoint) and prepares
everything agent processes later rely on:

1. **Shared tool caches**: `ROBOMP_SHARED_CACHE_DIRS` plus every
   `workspace.shared_caches[].path`, owned `root:<slot_group>-cache` setgid
   `2770`; runs on a contributor's PR lack that group and can only read the
   ones with a `pr_check` (`2775`). `per_slot` caches instead get one private
   directory per slot UID, behind the same group.
2. **Toolchains** (`[toolchains]` / profile / repo tables): `mise` installs
   each `tool@version` into an isolated tree under `toolchains_root`, the
   resolved bin dirs land in `<toolchains_root>/resolved.json`; `rustup = true`
   installs a bare rustup launcher into `<toolchains_root>/rustup-bin`; shims
   are symlink dirs under `<toolchains_root>/shims/<key>/{prepend,append}`.
   `toolchain_path_entries` turns a `ToolchainConfig` back into PATH entries
   for the sandbox.
3. **Agent HOME**: `.agent` / `.omp/agent` rebuilt from
   `/srv/agent-home-stage`, then each manifest's `<config_dir>/agent` (same
   home-relative layout), then `workspace.home_files`, then `[gateway]` →
   `models.yml`.

Only stdlib + `robomp.repo_config` are imported at runtime so the sandbox and
worker can import the PATH/env helpers without cycles.
"""

from __future__ import annotations

import grp
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from robomp.git_ops import is_secret_env_key
from robomp.repo_config import GatewayConfig, ToolchainConfig

if TYPE_CHECKING:
    from robomp.config import Settings
    from robomp.repo_config import ManifestSet, SharedCacheSpec

log = logging.getLogger(__name__)

DEFAULT_AGENT_HOME = Path("/srv/agent-home")
AGENT_HOME_STAGE = Path("/srv/agent-home-stage")

RESOLVED_FILE = "resolved.json"
_RUSTUP_DIR = "rustup-bin"
_SHIMS_DIR = "shims"
_DEFAULT_GATEWAY_PROVIDERS = ("openai-codex", "anthropic")
_COMPAT_APIS = {"openai-compat": "openai-completions", "anthropic-compat": "anthropic-messages"}


@dataclass(frozen=True, slots=True)
class ProvisionReport:
    shared_caches: tuple[str, ...] = ()
    installed_tools: dict[str, str] = field(default_factory=dict)
    rustup_installed: bool = False
    shims: tuple[str, ...] = ()
    gateway_mode: str | None = None
    models_yml_path: str | None = None
    staged_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("shared_caches", "shims", "staged_files"):
            data[key] = list(data[key])
        return data


# ---------------------------------------------------------------------------
# models.yml rendering
# ---------------------------------------------------------------------------

_PLAIN_SCALAR = re.compile(r"[A-Za-z][A-Za-z0-9_.@+/-]*")
# YAML 1.1 resolves these plain scalars to bool/null; always quote them.
_RESERVED_PLAIN = frozenset({"y", "n", "yes", "no", "on", "off", "true", "false", "null"})


def _yaml_scalar(value: str) -> str:
    """Deterministic YAML scalar: plain when unambiguous, else double-quoted."""
    if _PLAIN_SCALAR.fullmatch(value) and value.lower() not in _RESERVED_PLAIN:
        return value
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        elif code in (0x2028, 0x2029, 0xFEFF) or 0xD800 <= code <= 0xDFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _emit_provider(lines: list[str], provider: str, fields: Sequence[tuple[str, str]], gateway: GatewayConfig) -> None:
    lines.append(f"  {_yaml_scalar(provider)}:")
    lines.extend(f"    {key}: {_yaml_scalar(value)}" for key, value in fields)
    if gateway.token_env:
        lines.append(f"    apiKey: {_yaml_scalar(gateway.token_env)}")
    if gateway.headers:
        lines.append("    headers:")
        lines.extend(
            f"      {_yaml_scalar(name)}: {_yaml_scalar(value)}" for name, value in sorted(gateway.headers.items())
        )


def _require_url(gateway: GatewayConfig) -> str:
    if not gateway.url:
        raise ValueError(f"gateway type {gateway.type!r} requires `url`")
    return gateway.url


def render_models_yml(gateway: GatewayConfig, *, configured_models: Iterable[str] = ()) -> str | None:
    """Render omp's `models.yml` for `gateway`; `None` when the gateway needs none."""
    if gateway.type == "omp-broker":
        return None
    if gateway.type == "models-file":
        if gateway.models_file is None:
            raise ValueError("gateway type 'models-file' requires `models_file`")
        return gateway.models_file.read_text(encoding="utf-8")

    url = _require_url(gateway)
    lines = ["providers:"]
    if gateway.type == "omp-gateway":
        providers = gateway.providers or tuple(
            dict.fromkeys(model.split("/", 1)[0] for model in configured_models if "/" in model)
        )
        for provider in providers or _DEFAULT_GATEWAY_PROVIDERS:
            _emit_provider(lines, provider, (("transport", "pi-native"), ("baseUrl", url)), gateway)
    else:
        provider = gateway.provider or "gateway"
        _emit_provider(lines, provider, (("baseUrl", url), ("api", _COMPAT_APIS[gateway.type])), gateway)
        if gateway.discovery != "none":
            lines.append("    discovery:")
            lines.append(f"      type: {_yaml_scalar(gateway.discovery)}")
        if gateway.models:
            lines.append("    models:")
            lines.extend(f"      - id: {_yaml_scalar(model)}" for model in gateway.models)
    return "\n".join(lines) + "\n"


def gateway_env(gateway: GatewayConfig | None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Env vars agent processes need to reach `gateway` (token forwarded by name)."""
    if gateway is None:
        return {}
    env = os.environ if environ is None else environ
    token = env.get(gateway.token_env, "") if gateway.token_env else ""
    if gateway.type == "omp-broker":
        out = {"OMP_AUTH_BROKER_URL": _require_url(gateway)}
        if token:
            out["OMP_AUTH_BROKER_TOKEN"] = token
        return out
    if token and gateway.token_env:
        return {gateway.token_env: token}
    return {}


# ---------------------------------------------------------------------------
# Toolchain PATH resolution
# ---------------------------------------------------------------------------


def _tool_spec(tool: str, version: str) -> str:
    return f"{tool}@{version}"


def _shim_key(toolchains: ToolchainConfig) -> str:
    canonical = json.dumps(
        {"append": dict(toolchains.append_shims), "prepend": dict(toolchains.prepend_shims)},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _shim_dir(toolchains_root: Path, toolchains: ToolchainConfig, kind: str) -> Path:
    return toolchains_root / _SHIMS_DIR / _shim_key(toolchains) / kind


def _rustup_bin_dir(toolchains_root: Path) -> Path:
    return toolchains_root / _RUSTUP_DIR / "bin"


def _load_resolved(toolchains_root: Path) -> dict[str, list[str]]:
    try:
        raw = (toolchains_root / RESOLVED_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{toolchains_root / RESOLVED_FILE}: expected a JSON object")
    return {str(spec): [str(entry) for entry in dirs] for spec, dirs in data.items()}


def _tool_bin_dirs(
    toolchains: ToolchainConfig, resolved: Mapping[str, Sequence[str]], toolchains_root: Path
) -> list[Path]:
    dirs = [
        Path(entry)
        for tool, version in toolchains.tools.items()
        for entry in resolved.get(_tool_spec(tool, version), ())
    ]
    if toolchains.rustup:
        dirs.append(_rustup_bin_dir(toolchains_root))
    return dirs


def _existing_unique(paths: Iterable[Path]) -> list[Path]:
    return [path for path in dict.fromkeys(paths) if path.is_dir()]


def toolchain_path_entries(toolchains: ToolchainConfig, toolchains_root: Path) -> tuple[list[Path], list[Path]]:
    """`(prepend_dirs, append_dirs)` to wrap around `PATH` for `toolchains`.

    Prepend order: prepend shims, then tool bin dirs (`resolved.json`), then
    the rustup launcher dir. Only existing directories are returned.
    """
    resolved = _load_resolved(toolchains_root) if toolchains.tools else {}
    prepend: list[Path] = []
    append: list[Path] = []
    if toolchains.prepend_shims:
        prepend.append(_shim_dir(toolchains_root, toolchains, "prepend"))
    prepend.extend(_tool_bin_dirs(toolchains, resolved, toolchains_root))
    if toolchains.append_shims:
        append.append(_shim_dir(toolchains_root, toolchains, "append"))
    return _existing_unique(prepend), _existing_unique(append)


# ---------------------------------------------------------------------------
# Injectable side-effect helpers (mocked in tests)
# ---------------------------------------------------------------------------


def _is_root() -> bool:
    return os.geteuid() == 0


def _run_mise(args: Sequence[str], *, env: Mapping[str, str], cwd: Path) -> str:
    """Run `mise <args>` and return stdout; raises `RuntimeError` on failure."""
    mise = shutil.which("mise", path=env.get("PATH"))
    if mise is None:
        raise RuntimeError("`mise` not found on PATH; it is required to install `[toolchains].tools`")
    proc = subprocess.run([mise, *args], env=dict(env), cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"`mise {' '.join(args)}` failed (exit {proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def _install_rustup(cargo_home: Path, *, environ: Mapping[str, str]) -> None:
    """Install a bare rustup launcher (no toolchain) into `cargo_home/bin`.

    `RUSTUP_HOME` is a throwaway temp dir: toolchains are installed later by
    the agent's own rustup home, not baked into the launcher tree.
    """
    rustup_home = Path(tempfile.mkdtemp(prefix="robomp-rustup-"))
    try:
        env = {
            **environ,
            "CARGO_HOME": str(cargo_home),
            "RUSTUP_HOME": str(rustup_home),
            "RUSTUP_INIT_SKIP_PATH_CHECK": "yes",
        }
        args = ["-y", "--default-toolchain", "none", "--profile", "minimal", "--no-modify-path"]
        rustup_init = shutil.which("rustup-init", path=env.get("PATH"))
        if rustup_init is not None:
            cmd = [rustup_init, *args]
        elif shutil.which("curl", path=env.get("PATH")) is not None:
            script = 'curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- "$@"'
            cmd = ["sh", "-c", script, "rustup-init", *args]
        else:
            raise RuntimeError("installing rustup requires `rustup-init` or `curl` on PATH")
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if proc.returncode != 0 or not (cargo_home / "bin" / "rustup").exists():
            raise RuntimeError(f"rustup install failed (exit {proc.returncode}): {proc.stderr.strip()}")
    finally:
        shutil.rmtree(rustup_home, ignore_errors=True)


def _share_with_slots(path: Path, group: str, *, readable: bool = False) -> None:
    """Re-own `path` as `root:<group>`: setgid `2770` dirs, `0770` exec / `0660` files.

    `readable` lets everyone else read it. What slots add later is, too: they
    run with umask `002`.
    """
    gid = grp.getgrnam(group).gr_gid
    dir_mode, exec_mode, file_mode = (0o2775, 0o775, 0o664) if readable else (0o2770, 0o770, 0o660)
    for root, dirs, files in os.walk(path):
        os.chown(root, 0, gid)
        os.chmod(root, dir_mode)
        for name in (*dirs, *files):
            entry = os.path.join(root, name)
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode):
                os.lchown(entry, 0, gid)
            elif stat.S_ISREG(st.st_mode):
                os.chown(entry, 0, gid)
                os.chmod(entry, exec_mode if st.st_mode & 0o111 else file_mode)


def _provision_slot_dirs(cache: SharedCacheSpec, slot_uids: Iterable[int], group: str) -> None:
    """Create each slot's private `0700` directory under a root only `group` can traverse."""
    os.chown(cache.path, 0, grp.getgrnam(group).gr_gid)
    os.chmod(cache.path, 0o750)
    for slot_uid in slot_uids:
        _provision_slot_dir(cache, slot_uid)


def _provision_slot_dir(cache: SharedCacheSpec, slot_uid: int) -> None:
    slot_dir = cache.slot_path(slot_uid)
    os.makedirs(slot_dir, exist_ok=True)
    os.chown(slot_dir, slot_uid, slot_uid)
    os.chmod(slot_dir, 0o700)


def trim_slot_caches(caches: Iterable[SharedCacheSpec], slot_uid: int) -> None:
    """Empty the directories of an idle slot that outgrew their cache's `max_gb`."""
    for cache in caches:
        slot_dir = cache.slot_path(slot_uid)
        if cache.max_gb is None or not os.path.isdir(slot_dir):
            continue
        # `du` counts a hard-linked file once; Cargo links most of its output twice.
        used = subprocess.run(["du", "-sk", slot_dir], capture_output=True, text=True, check=False).stdout.split()
        used_gb = int(used[0]) / 1024**2 if used else 0.0
        if used_gb <= cache.max_gb:
            continue
        shutil.rmtree(slot_dir)
        _provision_slot_dir(cache, slot_uid)
        log.info(
            "emptied an oversized slot cache",
            extra={"cache": cache.name, "slot_uid": slot_uid, "gb": round(used_gb, 1), "max_gb": cache.max_gb},
        )


def _own_by_root(agent_home: Path) -> None:
    """`root:root`, `0755` dirs / `0644` files, skipping `agent_home` itself and slot-writable `.omp/run`."""
    run_dir = agent_home / ".omp" / "run"
    for root, dirs, files in os.walk(agent_home):
        root_path = Path(root)
        dirs[:] = [d for d in dirs if root_path / d != run_dir]
        if root_path != agent_home:
            os.chown(root, 0, 0)
            os.chmod(root, 0o755)
        for name in (*dirs, *files):
            entry = root_path / name
            st = entry.lstat()
            if stat.S_ISLNK(st.st_mode):
                os.lchown(entry, 0, 0)
            elif stat.S_ISREG(st.st_mode):
                os.chown(entry, 0, 0)
                os.chmod(entry, 0o644)


# ---------------------------------------------------------------------------
# Provisioning steps
# ---------------------------------------------------------------------------


def _provision_shared_caches(
    settings: Settings, manifests: ManifestSet | None, environ: Mapping[str, str], *, dry_run: bool
) -> tuple[str, ...]:
    raw = [entry for entry in environ.get("ROBOMP_SHARED_CACHE_DIRS", "").split(":") if entry]
    declared = {spec.path: spec for spec in manifests.all_shared_caches()} if manifests is not None else {}
    raw.extend(declared)
    caches: list[str] = []
    for entry in dict.fromkeys(raw):
        if not os.path.isabs(entry):
            log.warning("ignoring non-absolute shared cache path: %s", entry)
            continue
        caches.append(entry)
        if dry_run:
            continue
        path = Path(entry)
        path.mkdir(parents=True, exist_ok=True)
        if not _is_root():
            continue
        spec = declared.get(entry)
        group = f"{settings.slot_group}-cache"
        if spec is not None and spec.per_slot:
            _provision_slot_dirs(spec, settings.slot_uids, group)
        else:
            _share_with_slots(path, group, readable=spec is not None and spec.pr_check is not None)
    return tuple(caches)


def _mise_env(toolchains_root: Path, environ: Mapping[str, str]) -> dict[str, str]:
    mise_root = toolchains_root / "mise"
    return {
        **environ,
        "MISE_DATA_DIR": str(mise_root / "data"),
        "MISE_CACHE_DIR": str(mise_root / "cache"),
        "MISE_CONFIG_DIR": str(mise_root / "config"),
        "MISE_STATE_DIR": str(mise_root / "state"),
        "MISE_TRUSTED_CONFIG_PATHS": "",
        "MISE_YES": "1",
    }


def _write_resolved(toolchains_root: Path, resolved: Mapping[str, Sequence[str]]) -> None:
    target = toolchains_root / RESOLVED_FILE
    tmp = target.with_suffix(".json.tmp")
    payload = json.dumps({spec: list(dirs) for spec, dirs in resolved.items()}, indent=2, sort_keys=True)
    tmp.write_text(payload + "\n", encoding="utf-8")
    tmp.replace(target)


def _resolve_shim_target(target: str, bin_dirs: Sequence[Path], environ: Mapping[str, str]) -> Path:
    if os.path.isabs(target):
        candidate = Path(target)
        if os.access(candidate, os.X_OK) and candidate.is_file():
            return candidate
    else:
        for bin_dir in bin_dirs:
            candidate = bin_dir / target
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        found = shutil.which(target, path=environ.get("PATH"))
        if found is not None:
            return Path(found)
    raise RuntimeError(f"shim target {target!r} not found in toolchain bin dirs or PATH")


def _check_shim_name(name: str) -> None:
    if not name or "/" in name or name in {".", ".."}:
        raise ValueError(f"invalid shim name {name!r}: must be a bare file name")


def _provision_toolchains(
    configs: Sequence[ToolchainConfig], toolchains_root: Path, environ: Mapping[str, str], *, dry_run: bool
) -> tuple[dict[str, str], bool, tuple[str, ...]]:
    specs = dict.fromkeys(_tool_spec(tool, version) for cfg in configs for tool, version in cfg.tools.items())
    if dry_run:
        resolved = _load_resolved(toolchains_root)
    else:
        toolchains_root.mkdir(parents=True, exist_ok=True)
        mise_env = _mise_env(toolchains_root, environ)
        resolved = {}
        for spec in specs:
            _run_mise(["install", spec], env=mise_env, cwd=toolchains_root)
            output = _run_mise(["bin-paths", spec], env=mise_env, cwd=toolchains_root)
            resolved[spec] = [line.strip() for line in output.splitlines() if line.strip()]
        if specs or (toolchains_root / RESOLVED_FILE).exists():
            _write_resolved(toolchains_root, resolved)
    installed = {spec: os.pathsep.join(resolved.get(spec, ())) for spec in specs}

    rustup_installed = False
    if any(cfg.rustup for cfg in configs) and not (_rustup_bin_dir(toolchains_root) / "rustup").exists():
        if not dry_run:
            _install_rustup(toolchains_root / _RUSTUP_DIR, environ=environ)
        rustup_installed = True

    shims_root = toolchains_root / _SHIMS_DIR
    if not dry_run and shims_root.exists():
        shutil.rmtree(shims_root)
    shims: list[str] = []
    seen_keys: set[str] = set()
    for cfg in configs:
        if not (cfg.prepend_shims or cfg.append_shims):
            continue
        key = _shim_key(cfg)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        bin_dirs = _tool_bin_dirs(cfg, resolved, toolchains_root)
        for kind, mapping in (("prepend", cfg.prepend_shims), ("append", cfg.append_shims)):
            if not mapping:
                continue
            shim_dir = _shim_dir(toolchains_root, cfg, kind)
            if not dry_run:
                shim_dir.mkdir(parents=True, exist_ok=True)
            for name, target in sorted(mapping.items()):
                _check_shim_name(name)
                shim = shim_dir / name
                if not dry_run:
                    shim.symlink_to(_resolve_shim_target(target, bin_dirs, environ))
                shims.append(str(shim))
    return installed, rustup_installed, tuple(shims)


def _copy_tree(src: Path, dst: Path, *, dry_run: bool) -> list[str]:
    """Overlay `src/.` onto `dst` (symlinks preserved); returns copied relpaths."""
    copied: list[str] = []
    for root, dirs, files in os.walk(src):
        root_path = Path(root)
        rel_root = root_path.relative_to(src)
        if not dry_run:
            (dst / rel_root).mkdir(parents=True, exist_ok=True)
        for name in (*dirs, *files):
            source = root_path / name
            if name in dirs and not source.is_symlink():
                continue
            rel = rel_root / name
            copied.append(rel.as_posix())
            if dry_run:
                continue
            dest = dst / rel
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            elif dest.is_dir():
                shutil.rmtree(dest)
            if source.is_symlink():
                dest.symlink_to(os.readlink(source))
            else:
                shutil.copy2(source, dest)
    return copied


def _home_file_path(agent_home: Path, relpath: str) -> Path:
    rel = PurePosixPath(relpath)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"home_files entry {relpath!r} must be a relative path inside $AGENT_HOME")
    dest = agent_home / rel
    if not dest.resolve().is_relative_to(agent_home.resolve()):
        raise ValueError(f"home_files entry {relpath!r} resolves outside $AGENT_HOME")
    return dest


def _configured_models(settings: Settings, manifests: ManifestSet | None) -> tuple[str, ...]:
    models = list(manifests.all_configured_models()) if manifests is not None else []
    models.extend(settings.model_pool)
    models.extend(settings.release_model_pool)
    return tuple(dict.fromkeys(models))


def _provision_agent_home(
    settings: Settings, manifests: ManifestSet | None, agent_home: Path, *, dry_run: bool
) -> tuple[str | None, tuple[str, ...]]:
    if not dry_run:
        for rel in (".agent", ".omp/agent"):
            shutil.rmtree(agent_home / rel, ignore_errors=True)
            (agent_home / rel).mkdir(parents=True, exist_ok=True)

    staged: list[str] = []
    sources = [AGENT_HOME_STAGE]
    if manifests is not None:
        sources.extend(config_dir / "agent" for config_dir in manifests.config_dirs)
    for source in sources:
        if source.is_dir():
            staged.extend(_copy_tree(source, agent_home, dry_run=dry_run))

    if manifests is not None:
        for relpath, content in sorted(manifests.all_home_files().items()):
            dest = _home_file_path(agent_home, relpath)
            staged.append(PurePosixPath(relpath).as_posix())
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

    models_yml_path: str | None = None
    gateway = settings.gateway
    if gateway is not None:
        rendered = render_models_yml(gateway, configured_models=_configured_models(settings, manifests))
        if rendered is not None:
            models_yml = agent_home / ".omp" / "agent" / "models.yml"
            models_yml_path = str(models_yml)
            staged.append(".omp/agent/models.yml")
            if not dry_run:
                models_yml.write_text(rendered, encoding="utf-8")

    if not dry_run:
        run_dir = agent_home / ".omp" / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        if _is_root():
            _own_by_root(agent_home)
            _share_with_slots(run_dir, settings.slot_group)
            # It can hold credentials (`home_files`, gateway headers), which are
            # the agents' to read but not contributors' code (`robomp.code_user`).
            os.chown(agent_home, 0, grp.getgrnam(settings.slot_group).gr_gid)
            agent_home.chmod(0o750)
    return models_yml_path, tuple(dict.fromkeys(staged))


def resolve_agent_home(settings: Settings) -> Path | None:
    """The agents' HOME: `agent_home_dir`, else the image's if this is the container; `None` elsewhere."""
    if settings.agent_home_dir is not None:
        return settings.agent_home_dir
    return DEFAULT_AGENT_HOME if DEFAULT_AGENT_HOME.is_dir() else None


def provision_all(
    settings: Settings,
    *,
    skip_toolchains: bool = False,
    dry_run: bool = False,
    environ: Mapping[str, str] | None = None,
) -> ProvisionReport:
    """Provision shared caches, toolchains and the agent HOME for `settings`.

    `dry_run` reports what would be provisioned without touching disk or
    running installers.
    """
    inherited = os.environ if environ is None else environ
    env = {key: value for key, value in inherited.items() if not is_secret_env_key(key)}
    manifests = settings.manifests
    gateway = settings.gateway

    shared_caches = _provision_shared_caches(settings, manifests, env, dry_run=dry_run)

    installed: dict[str, str] = {}
    rustup_installed = False
    shims: tuple[str, ...] = ()
    if not skip_toolchains and manifests is not None:
        installed, rustup_installed, shims = _provision_toolchains(
            manifests.all_toolchain_configs(), settings.toolchains_root, env, dry_run=dry_run
        )

    models_yml_path: str | None = None
    staged: tuple[str, ...] = ()
    agent_home = resolve_agent_home(settings)
    if agent_home is not None:
        models_yml_path, staged = _provision_agent_home(settings, manifests, agent_home, dry_run=dry_run)

    return ProvisionReport(
        shared_caches=shared_caches,
        installed_tools=installed,
        rustup_installed=rustup_installed,
        shims=shims,
        gateway_mode=gateway.type if gateway is not None else None,
        models_yml_path=models_yml_path,
        staged_files=staged,
    )
