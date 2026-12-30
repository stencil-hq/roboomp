"""`robomp doctor`: preflight checks for a deployment.

Offline checks validate the config, per-repo prompt layering, the `omp`
CLI, the `[gateway]` wiring and whether every gate / bootstrap / artifact
build executable is reachable. `online=True` additionally probes the model
gateway over HTTP and the forge (bot identity, repo access).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from robomp import persona
from robomp.agent_launch import UNTRUSTED_PROJECT_FLAG, require_untrusted_project_support
from robomp.config import Settings
from robomp.github_backend import GitHubBackend
from robomp.provision import toolchain_path_entries
from robomp.repo_build import resolve_repo_build
from robomp.repo_config import GatewayConfig, RepoProfile, ToolchainConfig

CheckStatus = Literal["ok", "warn", "error"]

_OMP_VERSION_TIMEOUT = 5.0
_HTTP_TIMEOUT = 10.0
_RUSTUP_BINARIES = frozenset({"cargo", "rustc", "rustup"})
# Extra binaries a mise tool installs beside the one named after it.
_TOOL_BINARIES: dict[str, frozenset[str]] = {
    "node": frozenset({"node", "npm", "npx", "corepack"}),
    "nodejs": frozenset({"node", "npm", "npx", "corepack"}),
    "python": frozenset({"python", "python3", "pip", "pip3"}),
    "rust": _RUSTUP_BINARIES | {"rustfmt", "cargo-clippy"},
    "go": frozenset({"go", "gofmt"}),
    "golang": frozenset({"go", "gofmt"}),
    "bun": frozenset({"bun", "bunx"}),
    "uv": frozenset({"uv", "uvx"}),
    "java": frozenset({"java", "javac"}),
    "ruby": frozenset({"ruby", "gem", "bundle"}),
}


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True, slots=True)
class DoctorReport:
    checks: tuple[CheckResult, ...]

    @property
    def ok(self) -> bool:
        return not any(check.status == "error" for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "checks": [asdict(check) for check in self.checks]}


async def run_doctor(
    settings: Settings,
    *,
    online: bool = False,
    github: GitHubBackend | None = None,
    http_client: httpx.AsyncClient | None = None,
    environ: Mapping[str, str] | None = None,
) -> DoctorReport:
    """Run every offline check, plus gateway / forge probes when `online`."""
    env = os.environ if environ is None else environ
    gateway_token = _gateway_token(settings, environ)
    checks: list[CheckResult] = []

    profiles = _check_repos(settings, checks)
    checks.extend(_check_lanes(settings))
    omp = await asyncio.to_thread(_check_omp, settings.omp_command, env)
    checks.append(omp)
    if omp.status == "ok" and any(profile.pr_review.enabled for profile in profiles.values()):
        checks.append(await asyncio.to_thread(_check_untrusted_project, settings.omp_command, env))
    checks.extend(_check_gateway_config(settings.gateway, gateway_token))
    for repo, profile in profiles.items():
        checks.append(_check_commands(repo, profile, settings.toolchains_root, env))

    if online:
        gateway = settings.gateway
        if gateway is not None and gateway.url is not None:
            if http_client is not None:
                checks.extend(await probe_gateway(http_client, gateway, gateway.url, gateway_token))
            else:
                async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
                    checks.extend(await probe_gateway(client, gateway, gateway.url, gateway_token))
        checks.extend(await _check_forge(settings, github))

    return DoctorReport(checks=tuple(checks))


# ---------------------------------------------------------------------------
# offline
# ---------------------------------------------------------------------------


def _check_repos(settings: Settings, checks: list[CheckResult]) -> dict[str, RepoProfile]:
    """Append one `repo:<name>` check per declared repo; return the enabled, resolvable profiles."""
    declared: set[str] = set(settings.repo_allowlist)
    if settings.manifests is not None:
        declared |= settings.manifests.all_declared_repos()
    if not declared:
        checks.append(CheckResult("repos", "warn", "no repos configured (set [repos.*] or ROBOMP_REPO_ALLOWLIST)"))
    enabled: dict[str, RepoProfile] = {}
    for repo in sorted(declared):
        name = f"repo:{repo}"
        try:
            profile = settings.for_repo(repo)
        except Exception as exc:
            checks.append(CheckResult(name, "error", f"profile does not resolve: {exc}"))
            continue
        if not profile.enabled:
            checks.append(CheckResult(name, "ok", "disabled"))
            continue
        enabled[repo] = profile
        problems = [f"prompts_dir {path} does not exist" for path in profile.prompts_dirs if not path.is_dir()]
        if not problems:
            problems = persona.validate_prompts(profile)
        if problems:
            checks.append(CheckResult(name, "error", "; ".join(problems)))
        else:
            checks.append(CheckResult(name, "ok", f"prompts ok ({len(profile.prompts_dirs)} override dir(s))"))
    return enabled


def _check_lanes(settings: Settings) -> list[CheckResult]:
    """One `lane:<name>` check per manifest lane: its concurrency cap and repos."""
    results: list[CheckResult] = []
    for lane in settings.lanes():
        capacity = f"{lane.capacity}/{settings.max_concurrency}" if lane.capacity is not None else "shared"
        if lane.repos:
            results.append(
                CheckResult(f"lane:{lane.name}", "ok", f"capacity={capacity} repos={', '.join(sorted(lane.repos))}")
            )
        else:
            results.append(CheckResult(f"lane:{lane.name}", "warn", f"capacity={capacity} serves no enabled repos"))
    return results


def _check_omp(command: str, env: Mapping[str, str]) -> CheckResult:
    exe = shutil.which(command, path=env.get("PATH"))
    if exe is None:
        return CheckResult("omp", "error", f"{command!r} not found on PATH")
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=_OMP_VERSION_TIMEOUT,
            check=False,
            env=dict(env),
        )
    except subprocess.TimeoutExpired:
        return CheckResult("omp", "error", f"{exe} --version timed out after {_OMP_VERSION_TIMEOUT:g}s")
    except OSError as exc:
        return CheckResult("omp", "error", f"{exe} --version failed: {exc}")
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout).strip()
        return CheckResult("omp", "error", f"{exe} --version exited {proc.returncode}: {output[:200]}")
    version = next((line.strip() for line in proc.stdout.splitlines() if line.strip()), "unknown version")
    return CheckResult("omp", "ok", f"{exe} ({version})")


def _check_untrusted_project(command: str, env: Mapping[str, str]) -> CheckResult:
    """PR reviews refuse to start on an omp that would obey the contributor's checkout."""
    try:
        require_untrusted_project_support(command, path=env.get("PATH"))
    except RuntimeError as exc:
        return CheckResult("omp:untrusted-project", "error", str(exc))
    return CheckResult("omp:untrusted-project", "ok", f"supports {UNTRUSTED_PROJECT_FLAG}")


def _gateway_token(settings: Settings, environ: Mapping[str, str] | None) -> str:
    """The gateway's token: from `environ` if given, else what `settings` hold, as `serve` clears it from its env."""
    if environ is not None:
        name = settings.gateway.token_env if settings.gateway is not None else None
        return environ.get(name, "").strip() if name is not None else ""
    return settings.gateway_token.get_secret_value() if settings.gateway_token is not None else ""


def _check_gateway_config(gateway: GatewayConfig | None, token: str) -> list[CheckResult]:
    if gateway is None:
        return [CheckResult("gateway", "ok", "not configured (omp uses its own provider config)")]
    checks: list[CheckResult] = []
    if gateway.token_env is not None and not token:
        checks.append(CheckResult("gateway:token", "error", f"token_env {gateway.token_env} is not set"))
    if gateway.models_file is not None and not gateway.models_file.is_file():
        checks.append(CheckResult("gateway:models_file", "error", f"models_file {gateway.models_file} does not exist"))
    if not checks:
        target = gateway.url if gateway.url is not None else str(gateway.models_file)
        checks.append(CheckResult("gateway", "ok", f"{gateway.type} {target}"))
    return checks


def _declared_binaries(toolchains: ToolchainConfig) -> set[str]:
    """Executable names `[toolchains]` will provide once provisioned."""
    names: set[str] = set(toolchains.prepend_shims) | set(toolchains.append_shims)
    if toolchains.rustup:
        names |= _RUSTUP_BINARIES
    for tool in toolchains.tools:
        # mise backends: `npm:prettier`, `cargo:ripgrep`, `ubi:owner/repo`, `aqua:owner/repo@x`.
        bare = tool.rsplit(":", 1)[-1].rsplit("/", 1)[-1].split("@", 1)[0]
        names.add(bare)
        names |= _TOOL_BINARIES.get(bare, frozenset())
    return names


def _check_commands(repo: str, profile: RepoProfile, toolchains_root: Path, env: Mapping[str, str]) -> CheckResult:
    name = f"toolchains:{repo}"
    try:
        prepend, append = toolchain_path_entries(profile.toolchains, toolchains_root)
    except (OSError, ValueError) as exc:
        return CheckResult(name, "error", f"cannot read provisioned toolchains: {exc}")
    search_path = os.pathsep.join(
        piece for piece in (*map(str, prepend), env.get("PATH", ""), *map(str, append)) if piece
    )
    declared = _declared_binaries(profile.toolchains)
    commands: list[tuple[str, tuple[str, ...]]] = [
        *((f"bootstrap {step.name!r}", step.command) for step in profile.workspace.bootstrap),
        *((f"gate {gate.name!r}", gate.command) for gate in profile.gates),
        *(
            (f"artifact cache {spec.name!r}", spec.build_command)
            for spec in profile.artifact_caches
            if spec.build_command
        ),
    ]
    missing: list[str] = []
    for label, command in commands:
        if not command:
            continue  # The forge probe validates repository-backed recipes.
        exe = command[0]
        if "/" in exe:
            # Absolute paths are checked; repo-relative scripts only exist in the checkout.
            if os.path.isabs(exe) and not os.access(exe, os.X_OK):
                missing.append(f"{label}: {exe}")
            continue
        if shutil.which(exe, path=search_path) is None and exe not in declared:
            missing.append(f"{label}: {exe}")
    if missing:
        return CheckResult(name, "warn", "not on PATH and not declared in [toolchains]: " + ", ".join(missing))
    return CheckResult(name, "ok", f"{len(commands)} command(s) resolvable")


# ---------------------------------------------------------------------------
# online
# ---------------------------------------------------------------------------


def _gateway_headers(gateway: GatewayConfig, token: str) -> dict[str, str]:
    headers = dict(gateway.headers)
    if token:
        headers["Authorization"] = f"Bearer {token}"
        if gateway.type == "anthropic-compat":
            headers["x-api-key"] = token
    if gateway.type == "anthropic-compat":
        headers.setdefault("anthropic-version", "2023-06-01")
    return headers


async def _probe(
    client: httpx.AsyncClient,
    name: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    warn_on_404: bool = False,
) -> CheckResult:
    try:
        response = await client.get(url, headers=dict(headers or {}), timeout=_HTTP_TIMEOUT)
    except httpx.HTTPError as exc:
        return CheckResult(name, "error", f"GET {url} failed: {exc.__class__.__name__}: {exc}")
    status = response.status_code
    if 200 <= status < 300:
        return CheckResult(name, "ok", f"GET {url} -> {status}")
    if status in (401, 403):
        return CheckResult(name, "error", f"GET {url} -> {status} (token rejected; check token_env)")
    if status == 404 and warn_on_404:
        return CheckResult(name, "warn", f"GET {url} -> 404 (gateway does not list models)")
    return CheckResult(name, "error", f"GET {url} -> {status}")


async def probe_gateway(client: httpx.AsyncClient, gateway: GatewayConfig, url: str, token: str) -> list[CheckResult]:
    """Reachability (+ `token`, unless empty) probes for the gateway at `url`.

    Shared by `doctor --online` and `robomp setup`, which checks a gateway before writing it.
    """
    headers = _gateway_headers(gateway, token)
    if gateway.type == "omp-broker":
        return [await _probe(client, "gateway:healthz", f"{url}/v1/healthz", headers=gateway.headers)]
    if gateway.type == "omp-gateway":
        checks = [await _probe(client, "gateway:healthz", f"{url}/healthz", headers=gateway.headers)]
        if checks[0].status == "ok":
            checks.append(await _probe(client, "gateway:models", f"{url}/v1/models", headers=headers))
        return checks
    models_url = f"{url}/models" if url.endswith("/v1") else f"{url}/v1/models"
    return [await _probe(client, "gateway:models", models_url, headers=headers, warn_on_404=True)]


def _same_login(actual: str, expected: str) -> bool:
    def norm(login: str) -> str:
        login = login.strip().lstrip("@").casefold()
        return login.removesuffix("[bot]")

    return norm(actual) == norm(expected)


async def _check_forge(settings: Settings, github: GitHubBackend | None) -> list[CheckResult]:
    if github is None:
        from robomp.server import _build_github_and_transport

        try:
            github = _build_github_and_transport(settings)[0]
        except (SystemExit, Exception) as exc:
            return [CheckResult("forge", "error", f"cannot build forge client: {exc}")]
    checks: list[CheckResult] = []
    try:
        login = await github.get_authenticated_login()
    except Exception as exc:
        checks.append(CheckResult("forge:auth", "error", f"authenticated user lookup failed: {exc}"))
    else:
        if _same_login(login, settings.bot_login):
            checks.append(CheckResult("forge:auth", "ok", f"authenticated as {login}"))
        else:
            checks.append(
                CheckResult(
                    "forge:auth", "warn", f"authenticated as {login!r}, but bot_login is {settings.bot_login!r}"
                )
            )
    for repo in sorted(settings.repo_allowlist):
        try:
            profile = settings.for_repo(repo)
            if not profile.enabled:
                continue
            info = await github.get_repo(repo)
        except Exception as exc:
            checks.append(CheckResult(f"forge:{repo}", "error", f"repo lookup failed: {exc}"))
            continue
        checks.append(CheckResult(f"forge:{repo}", "ok", f"default branch {info.default_branch}"))
        if profile.uses_repo_build:
            try:
                await resolve_repo_build(github, repo, profile)
            except Exception as exc:
                checks.append(CheckResult(f"build:{repo}", "error", str(exc)))
            else:
                checks.append(CheckResult(f"build:{repo}", "ok", "default-branch recipes resolve"))
    return checks


__all__ = ["CheckResult", "DoctorReport", "probe_gateway", "run_doctor"]
