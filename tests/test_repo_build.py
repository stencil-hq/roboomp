from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from robomp.artifact_cache import ArtifactCache
from robomp.cli import _warm_repo
from robomp.config import load_settings
from robomp.db import Database
from robomp.github_client import GitHubClient
from robomp.sandbox import LocalGitTransport, SandboxManager
from robomp.tasks import _prepare_workspace

_REPO = "octo/widget"
_BUILD_PATH = f"/repos/{_REPO}/contents/.omp/robo"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


async def test_cache_warm_uses_default_branch_recipes_and_invalidates_changed_recipe(
    tmp_path: Path, env: dict[str, str], db: Database
) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "--initial-branch=main")
    (upstream / "source").write_text("same source tree\n", encoding="utf-8")
    repo_config = upstream / ".omp" / "robo"
    repo_config.mkdir(parents=True)
    (repo_config / "build.toml").write_text('[recipes.build]\ncommand = ["not-the-forge"]\n', encoding="utf-8")
    _git(upstream, "add", ".")
    _git(upstream, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "seed")

    config = tmp_path / "robomp.toml"
    config.write_text(
        """
[[repos."octo/widget".workspace.bootstrap]]
name = "setup"
recipe = "setup"
best_effort = false

[[repos."octo/widget".artifact_caches]]
name = "compiled"
from_repo = true
""",
        encoding="utf-8",
    )
    settings = load_settings(config)
    transport = LocalGitTransport(token=None)
    cache = ArtifactCache(tmp_path / "cache")
    sandbox = SandboxManager(tmp_path / "workspaces", transport=transport, artifact_cache=cache)
    output = "first"

    def forge(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/repos/{_REPO}":
            return httpx.Response(200, json={"full_name": _REPO, "default_branch": "main", "clone_url": str(upstream)})
        if path == _BUILD_PATH:
            assert not request.url.query
            return httpx.Response(200, json=[{"type": "file", "name": "build.toml", "sha": "b" * 40}])
        assert path == f"/repos/{_REPO}/git/blobs/{'b' * 40}"
        setup = "from pathlib import Path; Path('setup').write_text('bootstrapped: ')"
        build = (
            "from pathlib import Path; Path('dist').mkdir(exist_ok=True); "
            f"Path('dist/value').write_text(Path('setup').read_text() + {output!r})"
        )
        text = f"""
[recipes.setup]
command = {json.dumps([sys.executable, "-c", setup])}
when_files = ["source"]

[recipes.build]
command = {json.dumps([sys.executable, "-c", build])}

[artifact_caches.compiled]
recipe = "build"
key_paths = ["source"]
output_dir = "dist"
required_files = ["value"]
"""
        return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(text.encode()).decode()})

    github = GitHubClient("test-token", transport=httpx.MockTransport(forge))

    async def warm() -> dict:
        (result,) = await _warm_repo(
            settings, repo=_REPO, github=github, transport=transport, sandbox=sandbox, cache=cache, db=db
        )
        return result

    first = await warm()
    output = "second"
    second = await warm()
    assert first["status"] == second["status"] == "built"
    assert first["key"] != second["key"]
    assert (cache.entry_dir("compiled", _REPO, first["key"]) / "value").read_text() == "bootstrapped: first"
    assert (cache.entry_dir("compiled", _REPO, second["key"]) / "value").read_text() == "bootstrapped: second"
    assert (await warm())["status"] == "hit"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (None, "not found on the default branch"),
        ('[recipes.other]\ncommand = ["just", "test"]\n', "missing recipe 'test'"),
        ('[recipes.test]\ncommand = ["just", "test"]\nmutates = true\n', "Extra inputs are not permitted"),
        ('[recipes.test]\ncommand = ["just", "test"]\nwhen_files = ["../escape"]\n', "checkout-relative path"),
    ],
)
async def test_build_config_errors_stop_before_checkout(
    tmp_path: Path, env: dict[str, str], text: str | None, message: str
) -> None:
    config = tmp_path / "robomp.toml"
    config.write_text('[[repos."octo/widget".gates]]\nname = "test"\nrecipe = "test"\n', encoding="utf-8")

    def forge(request: httpx.Request) -> httpx.Response:
        if request.url.path == _BUILD_PATH:
            if text is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=[{"type": "file", "name": "build.toml", "sha": "a" * 40}])
        assert text is not None
        return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(text.encode()).decode()})

    def checkout(**kwargs: object) -> None:
        pytest.fail("must validate repository policy before checking out the repo")

    with pytest.raises(ValueError, match=message):
        await _prepare_workspace(
            checkout,
            settings=load_settings(config),
            github=GitHubClient("test-token", transport=httpx.MockTransport(forge)),
            repo=_REPO,
        )
