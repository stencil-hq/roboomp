from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from robomp import config as config_module
from robomp.config import Settings, load_proxy_settings, load_settings, reset_settings_cache


def _toml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "robomp.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_settings_load_from_env(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.bot_login == "robomp-bot"
    assert cfg.repo_allowlist == frozenset({"octo/widget"})
    assert cfg.allows("octo/widget")
    assert cfg.allows("Octo/Widget")
    assert not cfg.allows("other/widget")


def test_settings_missing_required(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    """Empty out every credential source: validator MUST trip the
    'no GitHub access configured' branch. The `env` fixture keeps the other
    required fields satisfied so we isolate the credential-validator path."""
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("ROBOMP_GH_PROXY_URL", "")
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="no GitHub access configured"):
        Settings()  # type: ignore[call-arg]


def test_orchestrator_mode_loads_proxy_config(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.github_token is None
    assert cfg.gh_proxy_url == "http://gh-proxy.invalid:8081"
    assert cfg.gh_proxy_hmac_key is not None
    assert cfg.gh_proxy_hmac_key.get_secret_value().startswith("test-hmac-key")


def test_rejects_token_and_proxy_together(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_rejects_proxy_url_without_key(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_proxy_mode_loads_pat(proxy_env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.github_token is not None
    assert cfg.github_token.get_secret_value() == "ghp_test_token_value_xxxxxxxxxxxxxxxx"
    assert cfg.gh_proxy_url is None
    assert cfg.gh_proxy_hmac_key is None


def test_allowlist_csv_parsing(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_REPO_ALLOWLIST", "  alpha/one ,beta/two, ,gamma/three ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.repo_allowlist == frozenset({"alpha/one", "beta/two", "gamma/three"})


def test_blank_replay_token_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", "")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is None


def test_whitespace_replay_token_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", "   ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is None


def test_real_replay_token_preserved(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_REPLAY_TOKEN", "abc")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is not None
    assert cfg.replay_token.get_secret_value() == "abc"


def test_blank_bot_login_rejected(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_BOT_LOGIN", "   ")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "raw_login",
    [
        "roboomp",
        " @roboomp ",
        " @ROBOOMP ",
        "roboomp[bot]",
        "@roboomp[bot]",
        " @ROBOOMP[BOT] ",
    ],
)
def test_bot_login_normalizes_mention_case_and_app_suffix(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], raw_login: str
) -> None:
    monkeypatch.setenv("ROBOMP_BOT_LOGIN", raw_login)
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.bot_login == "roboomp"


def test_maintainer_logins_normalize_csv_entries(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_MAINTAINER_LOGINS", " can1357, @ROBOOMP , @Alice[bot] ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.maintainer_logins == frozenset({"can1357", "roboomp", "alice"})


def test_pr_review_skip_bots_normalize_csv_entries(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_PR_REVIEW_SKIP_BOTS", " renovate-bot , @Renovate-Bot ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.pr_review_skip_bots == frozenset({"renovate-bot"})


@pytest.mark.parametrize(
    ("raw_login", "expected"),
    [
        ("roboomp", "roboomp"),
        (" @roboomp ", "roboomp"),
        (" @ROBOOMP ", "roboomp"),
        ("roboomp[bot]", "roboomp"),
        ("@roboomp[bot]", "roboomp"),
        (" @ROBOOMP[BOT] ", "roboomp"),
    ],
)
def test_maintainer_logins_common_entry_forms(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], raw_login: str, expected: str
) -> None:
    monkeypatch.setenv("ROBOMP_MAINTAINER_LOGINS", raw_login)
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.maintainer_logins == frozenset({expected})


def test_model_pool_single(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.model_pool == (cfg.model,)
    assert cfg.pick_model() == cfg.model


def test_model_pool_csv_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv(
        "ROBOMP_MODEL",
        " codex/gpt-5.4 , anthropic/claude-sonnet-4-6 ,, anthropic/claude-opus-4-7 ",
    )
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.model_pool == (
        "codex/gpt-5.4",
        "anthropic/claude-sonnet-4-6",
        "anthropic/claude-opus-4-7",
    )


def test_pick_model_covers_full_pool(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    """With a 3-item pool and 500 picks, each option appears at least once."""
    monkeypatch.setenv("ROBOMP_MODEL", "a,b,c")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    seen = {cfg.pick_model() for _ in range(500)}
    assert seen == {"a", "b", "c"}


def test_release_model_falls_back_to_general_pool(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_MODEL", "a")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.release_model_pool == ("a",)
    assert cfg.pick_release_model() == "a"


def test_release_model_pool_csv_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_MODEL", "fallback")
    monkeypatch.setenv("ROBOMP_RELEASE_MODEL", " release-a, release-b ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.release_model_pool == ("release-a", "release-b")


def test_max_concurrency_default_is_8(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.max_concurrency == 8


def test_task_timeout_hard_grace_env_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_TASK_TIMEOUT_HARD_GRACE_SECONDS", "12.5")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.task_timeout_hard_grace_seconds == 12.5


def test_max_event_history_env_overrides(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_MAX_EVENT_HISTORY", "500000")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.max_event_history == 500_000


def test_max_event_history_below_minimum_rejected(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_MAX_EVENT_HISTORY", "500")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_toml_globals_sit_below_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path) -> None:
    path = _toml(
        tmp_path,
        """
[runtime]
max_concurrency = 3
task_timeout_seconds = 99

[agent]
model = "toml/model"
""",
    )
    monkeypatch.setenv("ROBOMP_TASK_TIMEOUT_SECONDS", "42")
    cfg = load_settings(path)
    assert cfg.max_concurrency == 3
    assert cfg.task_timeout_seconds == 42
    assert cfg.model == env["ROBOMP_MODEL"]
    assert cfg.config_files == (path,)
    assert [(lane.capacity, lane.repos) for lane in cfg.lanes()] == [(None, frozenset())]


def test_load_settings_reads_robomp_config_env(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ROBOMP_CONFIG", str(_toml(tmp_path, "[server]\nbind_port = 9999\n")))
    assert load_settings().bind_port == 9999


def test_toml_values_still_validated(env: dict[str, str], tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        load_settings(_toml(tmp_path, '[github]\nmode = "sideways"\n'))


def test_toml_repos_extend_allowlist(env: dict[str, str], tmp_path: Path) -> None:
    cfg = load_settings(_toml(tmp_path, '[repos."Alpha/One"]\n'))
    assert cfg.repo_allowlist == frozenset({"octo/widget", "alpha/one"})
    assert cfg.allows("ALPHA/one")


def test_for_repo_bridges_env_without_toml(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ROBOMP_RELEASE_SENTINEL_ENABLED", "true")
    monkeypatch.setenv("ROBOMP_RELEASE_MODEL", "r1, r2")
    monkeypatch.setenv("ROBOMP_PR_REVIEW_ENABLED", "false")
    monkeypatch.setenv("ROBOMP_PR_REVIEW_SKIP_BOTS", "@Renovate-Bot")
    monkeypatch.setenv("ROBOMP_PROMPTS_DIR", str(tmp_path / "prompts"))
    cfg = Settings()  # type: ignore[call-arg]
    profile = cfg.for_repo("octo/widget")
    assert profile.release.enabled is True
    assert profile.release.models == ("r1", "r2")
    assert profile.pr_review.enabled is False
    assert profile.pr_review.skip_bots == ("renovate-bot",)
    assert profile.prompts_dirs == (tmp_path / "prompts",)
    assert cfg.any_release_sentinel_enabled()


def test_for_repo_env_sits_between_toml_defaults_and_repo(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    path = _toml(
        tmp_path,
        """
[pr_review]
enabled = false

[release]
max_rounds = 9
commit_prefix = "release: "

[prompts]
dir = "toml-prompts"

[repos."octo/widget".release]
enabled = true
max_rounds = 2
""",
    )
    monkeypatch.setenv("ROBOMP_RELEASE_MAX_ROUNDS", "4")
    monkeypatch.setenv("ROBOMP_PROMPTS_DIR", str(tmp_path / "env-prompts"))
    cfg = load_settings(path)
    widget = cfg.for_repo("octo/widget")
    other = cfg.for_repo("octo/other")
    # Unset env fields keep their defaults out of the way of TOML values.
    assert widget.pr_review.enabled is False
    # Repo table beats env; env beats top-level TOML defaults.
    assert widget.release.max_rounds == 2
    assert other.release.max_rounds == 4
    assert other.release.commit_prefix == "release: "
    assert other.release.enabled is False
    assert widget.prompts_dirs == (tmp_path / "toml-prompts", tmp_path / "env-prompts")
    assert cfg.any_release_sentinel_enabled()


def test_all_artifact_cache_specs_unique_across_layers(env: dict[str, str], tmp_path: Path) -> None:
    path = _toml(
        tmp_path,
        """
[[artifact_caches]]
name = "natives"
key_paths = ["crates"]
output_dir = "native"
required_globs = ["*.node"]

[profiles.web]
[[profiles.web.artifact_caches]]
name = "assets"
key_paths = ["web"]
output_dir = "dist"
required_files = ["index.js"]

[repos."alpha/one"]
profile = "web"

[[repos."beta/two".artifact_caches]]
name = "natives"
key_paths = ["other"]
output_dir = "out"
required_files = ["lib.so"]
max_entries_per_repo = 2

[[repos."beta/two".artifact_caches]]
name = "wasm"
key_paths = ["wasm"]
output_dir = "pkg"
required_globs = ["*.wasm"]
""",
    )
    cfg = load_settings(path)
    specs = cfg.all_artifact_cache_specs()
    assert [spec.name for spec in specs] == ["natives", "assets", "wasm"]
    # First declaration (top-level default) wins for a duplicated name.
    assert specs[0].key_paths == ("crates",)
    assert specs[0].max_entries_per_repo == 8


def test_all_artifact_cache_specs_empty_without_toml(env: dict[str, str]) -> None:
    assert Settings().all_artifact_cache_specs() == ()  # type: ignore[call-arg]


def test_release_sentinel_disabled_everywhere(env: dict[str, str], tmp_path: Path) -> None:
    cfg = load_settings(_toml(tmp_path, '[repos."octo/widget".pr_review]\nenabled = false\n'))
    assert not cfg.any_release_sentinel_enabled()


def test_auto_mode_resolves_proxy(env: dict[str, str]) -> None:
    assert Settings().resolved_github_mode == "proxy"  # type: ignore[call-arg]


def test_auto_mode_resolves_direct(proxy_env: dict[str, str]) -> None:
    assert Settings().resolved_github_mode == "direct"  # type: ignore[call-arg]


def test_explicit_proxy_mode_accepts_proxy_pair(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_GITHUB_MODE", "proxy")
    assert Settings().resolved_github_mode == "proxy"  # type: ignore[call-arg]


def test_explicit_direct_mode_accepts_pat(monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_GITHUB_MODE", "direct")
    assert Settings().resolved_github_mode == "direct"  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"GITHUB_TOKEN": "ghp_x"}, "proxy forbids GITHUB_TOKEN"),
        ({"ROBOMP_GH_PROXY_HMAC_KEY": ""}, "proxy requires"),
        ({"ROBOMP_GH_PROXY_URL": "", "ROBOMP_GH_PROXY_HMAC_KEY": ""}, "proxy requires"),
    ],
)
def test_proxy_mode_rejects(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], overrides: dict[str, str], message: str
) -> None:
    monkeypatch.setenv("ROBOMP_GITHUB_MODE", "proxy")
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError, match=message):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"ROBOMP_GH_PROXY_URL": "http://gh-proxy.invalid:8081"}, "direct forbids"),
        ({"ROBOMP_GH_PROXY_HMAC_KEY": "k"}, "direct forbids"),
        ({"GITHUB_TOKEN": ""}, "direct requires GITHUB_TOKEN"),
    ],
)
def test_direct_mode_rejects(
    monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str], overrides: dict[str, str], message: str
) -> None:
    monkeypatch.setenv("ROBOMP_GITHUB_MODE", "direct")
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError, match=message):
        Settings()  # type: ignore[call-arg]


def test_github_mode_from_toml_enforced(env: dict[str, str], tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="direct forbids"):
        load_settings(_toml(tmp_path, '[github]\nmode = "direct"\n'))


def test_forge_urls_normalized(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_FORGE_PLATFORM", "forgejo")
    monkeypatch.setenv("ROBOMP_FORGE_API_URL", " https://forge.example/api/v1/ ")
    monkeypatch.setenv("ROBOMP_FORGE_WEB_URL", "https://forge.example/")
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.forge_platform == "forgejo"
    assert cfg.forge_api_url == "https://forge.example/api/v1"
    assert cfg.forge_web_url == "https://forge.example"


@pytest.mark.parametrize("field", ["ROBOMP_FORGE_API_URL", "ROBOMP_FORGE_WEB_URL"])
def test_forge_url_requires_http_scheme(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], field: str) -> None:
    monkeypatch.setenv(field, "forge.example")
    with pytest.raises(ValidationError, match="http:// or https://"):
        Settings()  # type: ignore[call-arg]


PER_REPO = """
[bot]
maintainers = ["@Root"]
reviewer_bots = ["global-bot"]

[agent]
model = "global/model"
provider = "global-provider"
thinking = "medium"

[gateway]
type = "omp-gateway"
url = "https://gw.example/"

[paths]
toolchains_root = "tc"

[profiles.fast.agent]
model = "fast/a, fast/b"
thinking = "minimal"

[repos."alpha/one"]
profile = "fast"
maintainers = ["@Alice", "Bob[bot]"]
reviewer_bots = ["@Codex"]

[repos."alpha/one".agent]
provider = "gateway"

[repos."octo/widget"]
enabled = false

[repos."beta/two"]
"""


def test_per_repo_agent_and_login_overrides(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.delenv("ROBOMP_MODEL")
    monkeypatch.delenv("ROBOMP_THINKING")
    monkeypatch.chdir(tmp_path)
    cfg = load_settings(_toml(tmp_path, PER_REPO))
    assert cfg.manifests is not None
    assert cfg.gateway is not None and cfg.gateway.url == "https://gw.example"
    assert cfg.toolchains_root == tmp_path / "tc"

    assert cfg.maintainers_for_repo("Alpha/One") == frozenset({"alice", "bob"})
    assert cfg.maintainers_for_repo("beta/two") == frozenset({"root"})
    assert cfg.reviewer_bots_for_repo("alpha/one") == frozenset({"codex"})
    assert cfg.reviewer_bots_for_repo("beta/two") == frozenset({"global-bot"})

    assert cfg.model_pool_for_repo("alpha/one") == ("fast/a", "fast/b")
    assert cfg.pick_model_for_repo("alpha/one") in {"fast/a", "fast/b"}
    assert cfg.model_pool_for_repo("beta/two") == ("global/model",)
    assert cfg.provider_for_repo("alpha/one") == "gateway"
    assert cfg.provider_for_repo("beta/two") == "global-provider"
    assert cfg.thinking_for_repo("alpha/one") == "minimal"
    assert cfg.thinking_for_repo("beta/two") == "medium"


def test_disabled_repo_dropped_from_allowlist(env: dict[str, str], tmp_path: Path) -> None:
    # ROBOMP_REPO_ALLOWLIST=octo/widget, but the TOML disables it.
    cfg = load_settings(_toml(tmp_path, PER_REPO))
    assert cfg.repo_allowlist == frozenset({"alpha/one", "beta/two"})
    assert not cfg.allows("octo/widget")


def test_load_settings_auto_discovers_default_config(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    path = _toml(tmp_path, "[server]\nbind_port = 9998\n")
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", path)
    monkeypatch.delenv("ROBOMP_CONFIG")
    monkeypatch.chdir(tmp_path)  # no `.env` here to supply ROBOMP_CONFIG
    cfg = load_settings()
    assert cfg.bind_port == 9998
    assert cfg.config_files == (path,)


def test_blank_robomp_config_disables_auto_discovery(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", _toml(tmp_path, "[server]\nbind_port = 9998\n"))
    cfg = load_settings()
    assert cfg.bind_port == 8080
    assert cfg.manifests is None
    assert cfg.lanes() == ()


def test_load_proxy_settings_reads_robomp_toml(
    monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str], tmp_path: Path
) -> None:
    path = _toml(
        tmp_path,
        """
[github]
platform = "forgejo"
api_url = "https://forge.example/api/v1/"
web_url = "https://forge.example/"
repo_allowlist = ["extra/one", "octo/off"]
proxy_bind_port = 9191
mode = "proxy"

[repos."alpha/one"]

[repos."octo/off"]
enabled = false
""",
    )
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "k")
    monkeypatch.setenv("ROBOMP_FORGE_WEB_URL", "https://web.override/")
    monkeypatch.delenv("ROBOMP_REPO_ALLOWLIST")
    monkeypatch.chdir(tmp_path)
    cfg = load_proxy_settings(path)
    assert cfg.forge_platform == "forgejo"
    assert cfg.forge_api_url == "https://forge.example/api/v1"
    assert cfg.forge_web_url == "https://web.override"
    assert cfg.gh_proxy_bind_port == 9191
    assert cfg.repo_allowlist == frozenset({"extra/one", "alpha/one"})
    assert cfg.config_files == (path,)


def test_load_proxy_settings_env_allowlist_overrides_toml(
    monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str], tmp_path: Path
) -> None:
    path = _toml(tmp_path, '[github]\nrepo_allowlist = ["extra/one"]\napi_url = "https://forge.example/api"\n')
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "k")
    monkeypatch.setenv("ROBOMP_FORGE_API_URL", "https://env.example/api")
    cfg = load_proxy_settings(path)
    assert cfg.repo_allowlist == frozenset({"octo/widget"})
    assert cfg.forge_api_url == "https://env.example/api"


def test_load_proxy_settings_reads_forge(monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str]) -> None:
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "k")
    monkeypatch.setenv("ROBOMP_FORGE_PLATFORM", "forgejo")
    monkeypatch.setenv("ROBOMP_FORGE_API_URL", "https://forge.example/api/v1/")
    monkeypatch.setenv("ROBOMP_FORGE_WEB_URL", "https://forge.example/")
    cfg = load_proxy_settings()
    assert cfg.forge_platform == "forgejo"
    assert cfg.forge_api_url == "https://forge.example/api/v1"
    assert cfg.forge_web_url == "https://forge.example"
    assert cfg.for_repo("octo/widget").release.enabled is False


_OMP_MANIFEST = """
[agent]
model = "omp/a, omp/b"
thinking = "xhigh"
omp_command = "omp-shared"

[bot]
maintainers = ["Alice"]
reviewer_bots = "codex"

[runtime]
max_concurrency = 3
task_timeout_seconds = 77

[server]
bind_port = 9100

[repos."can1357/oh-my-pi"]
"""

_TERN_MANIFEST = """
name = "tern"

[agent]
model = "tern/x"
provider = "tern-gw"

[bot]
maintainers = "bob"

[runtime]
max_concurrency = 2

[server]
bind_port = 9100

[github]
repo_allowlist = ["stencil-hq/tern-sdk"]

[repos."stencil-hq/tern"]

[repos."stencil-hq/tern".agent]
thinking = "low"
"""


def _manifests(tmp_path: Path, omp: str = _OMP_MANIFEST, tern: str = _TERN_MANIFEST) -> tuple[Path, Path]:
    paths = []
    for directory, text in (("omp", omp), ("tern-dir", tern)):
        (tmp_path / directory).mkdir(exist_ok=True)
        paths.append(_toml(tmp_path / directory, text))
    return paths[0], paths[1]


def test_two_manifests_scope_agent_logins_and_lanes(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "6")
    monkeypatch.delenv("ROBOMP_REPO_ALLOWLIST")
    cfg = load_settings(*_manifests(tmp_path))

    lanes = {lane.name: lane for lane in cfg.lanes()}
    assert set(lanes) == {"omp", "tern"}
    assert lanes["omp"].capacity == 3 and lanes["omp"].repos == frozenset({"can1357/oh-my-pi"})
    assert lanes["tern"].capacity == 2
    assert lanes["tern"].repos == frozenset({"stencil-hq/tern", "stencil-hq/tern-sdk"})
    assert cfg.lane_for_repo("Stencil-HQ/Tern-SDK") == lanes["tern"]
    assert cfg.lane_for_repo("octo/unowned") is None
    assert cfg.lane_for_repo(None) is None

    # Shared globals feed Settings; scoped ones stay per manifest.
    assert cfg.bind_port == 9100
    assert cfg.omp_command == "omp-shared"
    assert cfg.task_timeout_seconds == 77
    assert cfg.max_concurrency == 6
    assert cfg.model == env["ROBOMP_MODEL"]
    assert cfg.repo_allowlist == frozenset({"can1357/oh-my-pi", "stencil-hq/tern", "stencil-hq/tern-sdk"})

    assert cfg.model_pool_for_repo("can1357/oh-my-pi") == ("omp/a", "omp/b")
    assert cfg.thinking_for_repo("can1357/oh-my-pi") == "xhigh"
    assert cfg.provider_for_repo("can1357/oh-my-pi") is None
    assert cfg.maintainers_for_repo("can1357/oh-my-pi") == frozenset({"alice"})
    assert cfg.reviewer_bots_for_repo("can1357/oh-my-pi") == frozenset({"codex"})

    assert cfg.model_pool_for_repo("stencil-hq/tern") == ("tern/x",)
    assert cfg.provider_for_repo("stencil-hq/tern") == "tern-gw"
    assert cfg.thinking_for_repo("stencil-hq/tern") == "low"  # repo table beats manifest [agent]
    assert cfg.thinking_for_repo("stencil-hq/tern-sdk") == env["ROBOMP_THINKING"]
    assert cfg.maintainers_for_repo("stencil-hq/tern-sdk") == frozenset({"bob"})
    assert cfg.reviewer_bots_for_repo("stencil-hq/tern") == frozenset()


def test_lane_capacities_must_fit_slot_pool(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "4")
    with pytest.raises(ValidationError, match=r"sum to 5, above the slot pool size ROBOMP_MAX_CONCURRENCY=4"):
        load_settings(*_manifests(tmp_path))


def test_single_manifest_max_concurrency_stays_global(env: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "omp").mkdir()
    cfg = load_settings(_toml(tmp_path / "omp", _OMP_MANIFEST))
    assert cfg.max_concurrency == 3
    assert cfg.maintainer_logins == frozenset({"alice"})
    assert cfg.reviewer_bots == frozenset({"codex"})
    (lane,) = cfg.lanes()
    assert (lane.name, lane.capacity) == ("omp", None)


def test_robomp_config_env_lists_manifests(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    omp, tern = _manifests(tmp_path)
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "5")
    monkeypatch.setenv("ROBOMP_CONFIG", f"{tern}{os.pathsep}{omp}")
    cfg = load_settings()
    assert cfg.config_files == (tern, omp)
    assert [lane.name for lane in cfg.lanes()] == ["tern", "omp"]


def test_discovers_manifest_subdirs_of_default_root(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], tmp_path: Path
) -> None:
    omp, tern = _manifests(tmp_path)
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", tmp_path / "robomp.toml")
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "5")
    monkeypatch.delenv("ROBOMP_CONFIG")
    monkeypatch.chdir(tmp_path)  # no `.env` here to supply ROBOMP_CONFIG
    cfg = load_settings()
    assert cfg.config_files == (omp, tern)
    assert {lane.name for lane in cfg.lanes()} == {"omp", "tern"}

    # A top-level manifest takes precedence over the per-directory ones.
    top = _toml(tmp_path, "[server]\nbind_port = 9997\n")
    assert load_settings().config_files == (top,)


def test_load_proxy_settings_unions_manifest_allowlists(
    monkeypatch: pytest.MonkeyPatch, proxy_env: dict[str, str], tmp_path: Path
) -> None:
    forge = '[github]\nplatform = "forgejo"\napi_url = "https://forge.example/api"\nweb_url = "https://forge.example"\n'
    omp, tern = _manifests(
        tmp_path,
        omp=forge + '[repos."can1357/oh-my-pi"]\n[repos."can1357/old"]\nenabled = false\n',
        tern=forge.replace("[github]\n", '[github]\nrepo_allowlist = ["stencil-hq/tern-sdk"]\n')
        + '[repos."stencil-hq/tern"]\n',
    )
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "k")
    monkeypatch.delenv("ROBOMP_REPO_ALLOWLIST")
    cfg = load_proxy_settings(omp, tern)
    assert cfg.repo_allowlist == frozenset({"can1357/oh-my-pi", "stencil-hq/tern", "stencil-hq/tern-sdk"})
    assert cfg.forge_platform == "forgejo"
    assert cfg.forge_api_url == "https://forge.example/api"
    assert cfg.config_files == (omp, tern)
