"""`robomp setup` turns a token and a few answers into a working, wired-up project."""

from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from click.testing import CliRunner

from robomp.cli import main
from robomp.github_client import GitHubClient
from robomp.repo_config import load_file_config
from robomp.setup_wizard import (
    WEBHOOK_EVENTS,
    container_url,
    detect_stacks,
    ensure_webhook,
    parse_repo,
    run_setup,
    webhook_url,
)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class _Repo:
    files: tuple[str, ...]
    push: bool = True
    admin: bool = False
    invitation_id: int | None = None  # pending invite: the repo 404s until accepted


@dataclass
class _FakeGitHub:
    """Just enough GitHub + provider API for the wizard, recording every write."""

    repos: dict[str, _Repo]
    token: str = "ghp-good"
    anthropic_key: str = "sk-good"
    gateway_token: str = "gw-token"
    accepted: list[int] = field(default_factory=list)
    labels: dict[str, set[str]] = field(default_factory=dict)
    hooks: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.anthropic.com":
            ok = request.headers.get("x-api-key") == self.anthropic_key
            return httpx.Response(200 if ok else 401, json={"data": []})
        if request.url.host == "127.0.0.1":
            ok = request.headers.get("authorization") == f"Bearer {self.gateway_token}"
            return httpx.Response(200 if ok else 401, json={"data": []})
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        method, path = request.method, unquote(request.url.path)
        body = json.loads(request.content) if request.content else None
        if path == "/user":
            return httpx.Response(200, json={"login": "acme-bot", "id": 42, "name": "Acme Bot"})
        if path == "/user/repository_invitations":
            invites = [
                {"id": repo.invitation_id, "repository": {"full_name": name}}
                for name, repo in self.repos.items()
                if repo.invitation_id is not None and repo.invitation_id not in self.accepted
            ]
            return httpx.Response(200, json=invites)
        if m := re.fullmatch(r"/user/repository_invitations/(\d+)", path):
            self.accepted.append(int(m[1]))
            return httpx.Response(204)
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)?", path)
        assert m is not None, path
        name, rest = m[1], m[2] or ""
        repo = self.repos.get(name)
        if repo is None or (repo.invitation_id is not None and repo.invitation_id not in self.accepted):
            return httpx.Response(404, json={"message": "Not Found"})
        if rest == "":
            return httpx.Response(
                200,
                json={
                    "full_name": name,
                    "default_branch": "main",
                    "private": True,
                    "permissions": {"push": repo.push, "admin": repo.admin},
                },
            )
        if rest == "/contents/":
            return httpx.Response(200, json=[{"name": file, "type": "file"} for file in repo.files])
        labels = self.labels.setdefault(name, set())
        if method == "GET" and (label := rest.removeprefix("/labels/")) != rest:
            if label in labels:
                return httpx.Response(200, json={"name": label, "color": "000000", "description": ""})
            return httpx.Response(404, json={"message": "Not Found"})
        if method == "POST" and rest == "/labels":
            labels.add(body["name"])
            return httpx.Response(201, json=body)
        hooks = self.hooks.setdefault(name, [])
        if rest == "/hooks" and method == "GET":
            return httpx.Response(200, json=hooks)
        if rest == "/hooks" and method == "POST":
            hooks.append({"id": len(hooks) + 1, **body})
            return httpx.Response(201, json=hooks[-1])
        if (m := re.fullmatch(r"/hooks/(\d+)", rest)) and method == "PATCH":
            hook = next(hook for hook in hooks if hook["id"] == int(m[1]))
            hook.update(body)
            return httpx.Response(200, json=hook)
        raise AssertionError(f"unexpected {method} {path}")


def _read_env(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def _drive(target: Path, fake: _FakeGitHub, answers: list[str], *, docker_bin: str | None = None) -> str:
    runner = CliRunner()
    env = {"GITHUB_TOKEN": None, "ANTHROPIC_API_KEY": None, "OPENAI_API_KEY": None}
    with runner.isolation(input="\n".join(answers) + "\n", env=env) as (stdout, _stderr, _output):
        run_setup(target_dir=target, docker_bin=docker_bin, transport=fake.transport())
    return stdout.getvalue().decode()


def test_docker_setup_wires_repos_secrets_labels_and_webhooks(tmp_path: Path) -> None:
    fake = _FakeGitHub(
        repos={
            "acme/widget": _Repo(files=("Cargo.toml", "Cargo.lock", "README.md"), admin=True),
            "acme/tool": _Repo(files=("pyproject.toml", "uv.lock"), invitation_id=7),
            "acme/locked": _Repo(files=(), push=False),
        }
    )
    target = tmp_path / "bot"

    output = _drive(
        target,
        fake,
        [
            "ghp-bad",  # rejected token -> asked again
            "ghp-good",
            "",  # author name: "Acme Bot"
            "",  # author email: noreply address
            "acme/locked, https://github.com/acme/widget",  # no push on acme/locked -> asked again
            "https://github.com/acme/widget.git acme/tool",
            "",  # acme/widget stack: detected rust-cargo
            "",  # acme/tool stack: detected python-uv
            "@alice, bob",
            "",  # docker
            "",  # gh-proxy: yes
            "",  # prompt fragments: no
            "",  # anthropic
            "sk-good",
            "",  # model: default
            "",  # labels: yes
            "https://bot.acme.dev/",
        ],
    )

    cfg = load_file_config(target / "robomp.toml")
    assert {repo: cfg.repos[repo].profile for repo in cfg.configured_repos()} == {
        "acme/widget": "rust-cargo",
        "acme/tool": "python-uv",
    }
    defaults = cfg.flat_env_defaults()
    assert defaults["bot_login"] == "acme-bot"
    assert defaults["git_author_email"] == "42+acme-bot@users.noreply.github.com"
    assert defaults["github_mode"] == "proxy"
    maintainers = str(defaults["maintainer_logins_raw"])
    assert "alice" in maintainers and "bob" in maintainers and "@" not in maintainers
    assert (target / "docker-compose.yml").is_file()

    env_path = target / ".env"
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    env = _read_env(env_path)
    assert env["GITHUB_TOKEN"] == "ghp-good"
    assert env["ANTHROPIC_API_KEY"] == "sk-good"
    generated = [env[key] for key in ("GITHUB_WEBHOOK_SECRET", "ROBOMP_GH_PROXY_HMAC_KEY")]
    assert all(_HEX64.match(value) for value in generated)
    assert len(set(generated)) == 2
    assert not env.get("ROBOMP_REPLAY_TOKEN")

    assert fake.accepted == [7]
    assert fake.labels["acme/widget"] and fake.labels["acme/tool"]
    # Only the repo the bot administers gets a webhook; the other gets instructions.
    [hook] = fake.hooks["acme/widget"]
    assert hook["config"] == {
        "url": "https://bot.acme.dev/webhook/github",
        "content_type": "json",
        "secret": env["GITHUB_WEBHOOK_SECRET"],
        "insecure_ssl": "0",
    }
    assert tuple(hook["events"]) == WEBHOOK_EVENTS
    assert fake.hooks.get("acme/tool", []) == []
    assert "Add a webhook to acme/tool" in output
    assert not any(secret in output for secret in ("ghp-good", "sk-good", *generated))


def test_local_setup_with_gateway_skips_compose_and_webhooks(tmp_path: Path) -> None:
    fake = _FakeGitHub(repos={"acme/site": _Repo(files=("package.json", "bun.lock"), admin=True)})

    _drive(
        tmp_path,
        fake,
        [
            "ghp-good",
            "Bot",
            "bot@acme.dev",
            "acme/site",
            "",  # stack: detected node-bun
            "",  # no maintainers
            "local",
            "",  # prompt fragments: no
            "gateway",
            "openai-compat",
            "http://127.0.0.1:4000",
            "gw-token",
            "openai/gpt-5.5",
            "n",  # labels: no
            "",  # webhook later
        ],
        docker_bin="/usr/bin/docker",
    )

    cfg = load_file_config(tmp_path / "robomp.toml")
    assert cfg.repos["acme/site"].profile == "node-bun"
    assert cfg.flat_env_defaults()["github_mode"] == "direct"
    assert cfg.gateway is not None
    # Local robomp shares the host's loopback: the gateway URL stays as typed.
    assert (cfg.gateway.type, cfg.gateway.url, cfg.gateway.token_env) == (
        "openai-compat",
        "http://127.0.0.1:4000",
        "ROBOMP_GATEWAY_TOKEN",
    )
    env = _read_env(tmp_path / ".env")
    assert env["ROBOMP_GATEWAY_TOKEN"] == "gw-token"
    assert "ROBOMP_GH_PROXY_HMAC_KEY" not in env
    # No container, so no firewall between agents and the console.
    assert _HEX64.match(env["ROBOMP_REPLAY_TOKEN"])
    assert not (tmp_path / "docker-compose.yml").exists()
    assert fake.labels.get("acme/site", set()) == set()
    assert fake.hooks.get("acme/site", []) == []


async def test_ensure_webhook_reconfigures_instead_of_duplicating() -> None:
    fake = _FakeGitHub(repos={"acme/widget": _Repo(files=(), admin=True)})
    client = GitHubClient(fake.token, transport=fake.transport())
    url = "https://bot.acme.dev/webhook/github"

    first = await ensure_webhook(client, "acme/widget", url=url, secret="one")
    second = await ensure_webhook(client, "acme/widget", url=url, secret="two")

    assert (first, second) == ("created", "updated")
    [hook] = fake.hooks["acme/widget"]
    assert hook["config"]["secret"] == "two"


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"package.json", "bun.lock", "Cargo.toml"}, ("node-bun", "rust-cargo")),
        ({"package.json", "package-lock.json"}, ()),  # npm: the node-bun preset would fail to install
        ({"pyproject.toml"}, ("python-uv",)),
        ({"go.mod", "README.md"}, ("go",)),
    ],
)
def test_detect_stacks(files: set[str], expected: tuple[str, ...]) -> None:
    assert detect_stacks(files) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("acme/widget", "acme/widget"),
        ("https://github.com/acme/widget/", "acme/widget"),
        ("git@github.com:acme/widget.git", "acme/widget"),
        ("acme", None),
        ("acme/widget/issues", None),
        ("acme/..", None),
    ],
)
def test_parse_repo(text: str, expected: str | None) -> None:
    assert parse_repo(text) == expected


@pytest.mark.parametrize(
    ("public", "expected"),
    [
        ("https://bot.acme.dev/", "https://bot.acme.dev/webhook/github"),
        ("https://bot.acme.dev/webhook/github", "https://bot.acme.dev/webhook/github"),
        ("http://10.0.0.5:8080", "http://10.0.0.5:8080/webhook/github"),
    ],
)
def test_webhook_url(public: str, expected: str) -> None:
    assert webhook_url(public) == expected


@pytest.mark.parametrize("public", ["bot.acme.dev", "ftp://bot.acme.dev", "https://"])
def test_webhook_url_rejects_non_http_urls(public: str) -> None:
    with pytest.raises(ValueError):
        webhook_url(public)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:4000/v1", "http://host.docker.internal:4000/v1"),
        ("http://127.0.0.1:4000", "http://host.docker.internal:4000"),
        ("https://gateway.acme.dev", "https://gateway.acme.dev"),
    ],
)
def test_container_url(url: str, expected: str) -> None:
    assert container_url(url) == expected


def test_serve_without_manifest_points_at_setup(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path):
        result = runner.invoke(
            main,
            ["serve"],
            env={"ROBOMP_CONFIG": "", "ROBOMP_REPO_ALLOWLIST": None, "GITHUB_WEBHOOK_SECRET": None},
        )

    assert result.exit_code == 2
    assert "robomp setup" in result.output
