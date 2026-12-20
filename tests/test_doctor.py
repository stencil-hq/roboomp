from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from robomp import config as config_module
from robomp.cli import _resolve_config_paths, main
from robomp.config import Settings, load_settings
from robomp.doctor import DoctorReport, run_doctor
from robomp.github_client import RepoInfo

_BASE_TOML = """
[gateway]
type = "omp-gateway"
url = "https://gw.example"
token_env = "GW_TOKEN"

[[gates]]
name = "lint"
command = ["sh", "-c", "true"]

[repos."octo/widget"]

[repos."octo/off"]
enabled = false
"""


def _fake_omp(tmp_path: Path, *, exit_code: int = 0) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "omp"
    script.write_text(f"#!/bin/sh\necho 'omp 9.9.9'\nexit {exit_code}\n", encoding="utf-8")
    script.chmod(0o755)
    return bin_dir


def _write_config(tmp_path: Path, body: str = _BASE_TOML) -> Path:
    path = tmp_path / "robomp.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, body: str = _BASE_TOML) -> Settings:
    monkeypatch.setenv("ROBOMP_TOOLCHAINS_ROOT", str(tmp_path / "toolchains"))
    return load_settings(_write_config(tmp_path, body))


def _environ(tmp_path: Path, **extra: str) -> dict[str, str]:
    path = f"{_fake_omp(tmp_path)}{os.pathsep}{os.environ.get('PATH', '')}"
    return {"PATH": path, **extra}


def _by_name(report: DoctorReport) -> dict[str, tuple[str, str]]:
    return {check.name: (check.status, check.detail) for check in report.checks}


class _StubGitHub:
    def __init__(self, *, login: str = "robomp-bot", missing: frozenset[str] = frozenset()) -> None:
        self.login = login
        self.missing = missing
        self.repo_calls: list[str] = []

    async def get_authenticated_login(self) -> str:
        return self.login

    async def get_repo(self, repo: str) -> RepoInfo:
        self.repo_calls.append(repo)
        if repo in self.missing:
            raise RuntimeError("404 Not Found")
        return RepoInfo(
            full_name=repo, default_branch="trunk", clone_url=f"https://github.com/{repo}.git", private=False
        )


def _gateway_client(*, token: str = "secret", models_status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/models":
            if request.headers.get("authorization") != f"Bearer {token}":
                return httpx.Response(401)
            return httpx.Response(models_status, json={"data": []})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# offline
# ---------------------------------------------------------------------------


async def test_valid_config_passes_offline(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    report = await run_doctor(cfg, environ=_environ(tmp_path, GW_TOKEN="secret"))
    checks = _by_name(report)
    assert report.ok
    assert all(status == "ok" for status, _ in checks.values()), checks
    assert checks["repo:octo/off"] == ("ok", "disabled")
    assert "omp 9.9.9" in checks["omp"][1]
    assert "toolchains:octo/off" not in checks
    assert report.to_dict()["ok"] is True


async def test_missing_omp_is_an_error(env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ROBOMP_OMP_COMMAND", "omp-not-installed-anywhere")
    cfg = _settings(monkeypatch, tmp_path)
    report = await run_doctor(cfg, environ=_environ(tmp_path, GW_TOKEN="secret"))
    assert not report.ok
    assert _by_name(report)["omp"][0] == "error"


async def test_failing_omp_version_is_an_error(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    bin_dir = _fake_omp(tmp_path, exit_code=3)
    report = await run_doctor(cfg, environ={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "GW_TOKEN": "x"})
    status, detail = _by_name(report)["omp"]
    assert status == "error"
    assert "exited 3" in detail


async def test_missing_gateway_token_is_an_error(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    report = await run_doctor(cfg, environ=_environ(tmp_path))
    assert not report.ok
    status, detail = _by_name(report)["gateway:token"]
    assert status == "error"
    assert "GW_TOKEN" in detail


async def test_undeclared_gate_binary_warns_but_declared_tool_does_not(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = """
[toolchains]
tools = { bun = "1.4.5" }
append_shims = { node = "bun" }

[[gates]]
name = "fmt"
command = ["definitely-not-a-binary-xyz", "--check"]

[[gates]]
name = "test"
command = ["bunx", "vitest"]

[[gates]]
name = "node-check"
command = ["node", "--version"]

[repos."octo/widget"]
"""
    cfg = _settings(monkeypatch, tmp_path, body)
    report = await run_doctor(cfg, environ={"PATH": str(_fake_omp(tmp_path))})
    status, detail = _by_name(report)["toolchains:octo/widget"]
    assert report.ok
    assert status == "warn"
    assert "definitely-not-a-binary-xyz" in detail
    assert "bunx" not in detail
    assert "node" not in detail


# ---------------------------------------------------------------------------
# online
# ---------------------------------------------------------------------------


async def test_online_green_path(env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    github = _StubGitHub(login="Robomp-Bot")
    async with _gateway_client() as client:
        report = await run_doctor(
            cfg, online=True, github=github, http_client=client, environ=_environ(tmp_path, GW_TOKEN="secret")
        )
    checks = _by_name(report)
    assert report.ok, checks
    assert checks["gateway:healthz"][0] == "ok"
    assert checks["gateway:models"][0] == "ok"
    assert checks["forge:auth"][0] == "ok"
    assert checks["forge:octo/widget"] == ("ok", "default branch trunk")
    assert github.repo_calls == ["octo/widget"]  # disabled repos are not probed


async def test_online_auth_mismatch_and_missing_repo(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    github = _StubGitHub(login="someone-else", missing=frozenset({"octo/widget"}))
    async with _gateway_client() as client:
        report = await run_doctor(
            cfg, online=True, github=github, http_client=client, environ=_environ(tmp_path, GW_TOKEN="secret")
        )
    checks = _by_name(report)
    assert checks["forge:auth"][0] == "warn"
    assert "someone-else" in checks["forge:auth"][1]
    assert checks["forge:octo/widget"][0] == "error"
    assert not report.ok


async def test_online_rejected_gateway_token(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = _settings(monkeypatch, tmp_path)
    async with _gateway_client(token="expected") as client:
        report = await run_doctor(
            cfg, online=True, github=_StubGitHub(), http_client=client, environ=_environ(tmp_path, GW_TOKEN="wrong")
        )
    status, detail = _by_name(report)["gateway:models"]
    assert status == "error"
    assert "401" in detail


async def test_online_unreachable_gateway(env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = _settings(monkeypatch, tmp_path)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        report = await run_doctor(
            cfg, online=True, github=_StubGitHub(), http_client=client, environ=_environ(tmp_path, GW_TOKEN="secret")
        )
    checks = _by_name(report)
    assert checks["gateway:healthz"][0] == "error"
    assert "gateway:models" not in checks
    assert not report.ok


@pytest.mark.parametrize(
    ("url", "status", "expected_path", "expected"),
    [
        ("https://llm.example/v1", 200, "/v1/models", "ok"),
        ("https://llm.example", 404, "/v1/models", "warn"),
        ("https://llm.example/v1", 403, "/v1/models", "error"),
    ],
)
async def test_online_openai_compat_models_probe(
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    url: str,
    status: int,
    expected_path: str,
    expected: str,
) -> None:
    body = f'[gateway]\ntype = "openai-compat"\nurl = "{url}"\ntoken_env = "LLM_KEY"\n\n[repos."octo/widget"]\n'
    cfg = _settings(monkeypatch, tmp_path, body)
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("authorization")))
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_doctor(
            cfg, online=True, github=_StubGitHub(), http_client=client, environ=_environ(tmp_path, LLM_KEY="k")
        )
    assert seen == [(expected_path, "Bearer k")]
    assert _by_name(report)["gateway:models"][0] == expected


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_doctor_exit_codes(env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    monkeypatch.setenv("ROBOMP_TOOLCHAINS_ROOT", str(tmp_path / "toolchains"))
    monkeypatch.setenv("PATH", f"{_fake_omp(tmp_path)}{os.pathsep}{os.environ['PATH']}")
    runner = CliRunner()

    monkeypatch.setenv("GW_TOKEN", "secret")
    green = runner.invoke(main, ["--config", str(config_path), "doctor", "--json"])
    assert green.exit_code == 0, green.output
    assert json.loads(green.stdout)["ok"] is True

    monkeypatch.setenv("GW_TOKEN", "")
    broken = runner.invoke(main, ["--config", str(config_path), "doctor"])
    assert broken.exit_code == 2, broken.output
    assert "[error] gateway:token" in broken.stdout


def test_cli_config_path_falls_back_to_container_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    default = _write_config(config_dir)
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", default)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ROBOMP_CONFIG", raising=False)
    assert _resolve_config_paths(()) == (default,)
    monkeypatch.setenv("ROBOMP_CONFIG", "")
    assert _resolve_config_paths(()) == ()


def test_cli_config_paths_discover_manifest_subdirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "config"
    tern = _write_config(_mkdir(root / "tern"), '[repos."stencil-hq/tern"]\n')
    omp = _write_config(_mkdir(root / "omp"), '[repos."can1357/oh-my-pi"]\n')
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", root / "robomp.toml")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ROBOMP_CONFIG", raising=False)
    assert _resolve_config_paths(()) == (omp, tern)
    monkeypatch.setenv("ROBOMP_CONFIG", f"{tern}{os.pathsep}{omp}")
    assert _resolve_config_paths(()) == (tern, omp)
    assert _resolve_config_paths((Path(f"{omp}{os.pathsep}{tern}"),)) == (omp, tern)


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True)
    return path


async def test_doctor_reports_one_line_per_lane(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    omp = _write_config(_mkdir(tmp_path / "omp"), '[runtime]\nmax_concurrency = 3\n[repos."can1357/oh-my-pi"]\n')
    tern = _write_config(_mkdir(tmp_path / "tern"), 'name = "tern-app"\n[repos."stencil-hq/tern"]\n')
    monkeypatch.setenv("ROBOMP_TOOLCHAINS_ROOT", str(tmp_path / "toolchains"))
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "6")
    report = await run_doctor(load_settings(omp, tern), environ=_environ(tmp_path))
    checks = _by_name(report)
    assert checks["lane:omp"] == ("ok", "capacity=3/6 repos=can1357/oh-my-pi")
    assert checks["lane:tern-app"] == ("ok", "capacity=shared repos=stencil-hq/tern")


def test_cli_config_check_reports_each_manifest(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    omp = _write_config(_mkdir(tmp_path / "omp"), '[runtime]\nmax_concurrency = 2\n[repos."can1357/oh-my-pi"]\n')
    tern = _write_config(_mkdir(tmp_path / "tern"), '[repos."stencil-hq/tern"]\n')
    monkeypatch.setenv("ROBOMP_REPO_ALLOWLIST", "")
    runner = CliRunner()
    result = runner.invoke(main, ["--config", str(omp), "--config", str(tern), "config", "check", "--json"])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["manifests"] == [
        {"path": str(omp), "lane": "omp", "capacity": 2, "repos": ["can1357/oh-my-pi"]},
        {"path": str(tern), "lane": "tern", "capacity": None, "repos": ["stencil-hq/tern"]},
    ]
    assert set(summary["repos"]) == {"can1357/oh-my-pi", "stencil-hq/tern"}

    clash = _write_config(_mkdir(tmp_path / "clash"), '[repos."stencil-hq/tern"]\n')
    broken = runner.invoke(main, ["--config", f"{tern}{os.pathsep}{clash}", "config", "check"])
    assert broken.exit_code == 2
    assert "'stencil-hq/tern' is declared in both manifests" in broken.output
