from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from robomp.builtin_profiles import BUILTIN_PROFILES
from robomp.config import Settings
from robomp.repo_config import (
    _GLOBAL_SECTION_FIELDS,
    ArtifactCacheSpec,
    FileConfig,
    GateSpec,
    GatewayConfig,
    ManifestSet,
    RepoProfile,
    ToolchainConfig,
    WorkspaceConfig,
    load_file_config,
    load_manifests,
)


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "robomp.toml"
    path.write_text(text, encoding="utf-8")
    return path


LAYERED = """
[prompts]
dir = "prompts/global"

[workspace]
reclaim_dirs = ["node_modules", "target"]
env = { CI = "1", LANG = "C" }

[[workspace.bootstrap]]
name = "install"
command = ["bun", "install"]

[[gates]]
name = "lint"
command = ["bun", "run", "lint"]

[triage]
area_labels = ["area:core"]
platform_labels = ["os:linux"]

[triage.custom_dimensions.team]
prefix = "team:"
description = "owning team"

[profiles.rust]
prompts_dir = "prompts/rust"

[profiles.rust.workspace]
env = { LANG = "en_US.UTF-8", RUSTFLAGS = "-D warnings" }

[[profiles.rust.gates]]
name = "clippy"
command = ["cargo", "clippy"]
on = ["push"]

[[profiles.rust.gates]]
name = "test"
command = ["cargo", "test"]

[profiles.rust.triage]
area_labels = ["area:compiler"]

[profiles.rust.triage.custom_dimensions.crate]
prefix = "crate:"

[repos."Octo/Widget"]
profile = "rust"

[repos."Octo/Widget".prompts]
dir = "prompts/widget"

[repos."Octo/Widget".triage]
priority_labels = ["p0", "p1"]

[repos."Octo/Widget".release]
enabled = true
tag_prefix = "widget-"

[repos."octo/plain"]
"""


@pytest.mark.parametrize("key", ["max_rounds", "task_timeout_seconds", "models"])
def test_unknown_release_key_is_named_in_the_error(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValidationError, match=rf"repos\.octo/widget\.release\.{key}\n +Extra inputs are not permitted"):
        load_file_config(_write(tmp_path, f'[repos."octo/widget".release]\n{key} = 1\n'))


def test_unknown_gate_stage_is_refused_with_the_known_ones(tmp_path: Path) -> None:
    text = '[[repos."octo/widget".gates]]\nname = "t"\ncommand = ["true"]\non = ["publish"]\n'
    with pytest.raises(ValidationError, match="should be 'push' or 'open_pr'"):
        load_file_config(_write(tmp_path, text))


def test_profile_inheritance_merges_layers(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, LAYERED))
    profile = cfg.resolve_repo("OCTO/widget")

    # prompts dirs stack repo -> profile -> global, anchored at the config dir.
    assert profile.prompts_dirs == (
        tmp_path / "prompts" / "widget",
        tmp_path / "prompts" / "rust",
        tmp_path / "prompts" / "global",
    )
    # workspace deep-merges dicts; untouched lists inherit.
    assert profile.workspace.env == {"CI": "1", "LANG": "en_US.UTF-8", "RUSTFLAGS": "-D warnings"}
    assert profile.workspace.reclaim_dirs == ("node_modules", "target")
    assert [step.name for step in profile.workspace.bootstrap] == ["install"]
    # gates set by the profile replace the global list wholesale.
    assert [gate.name for gate in profile.gates] == ["clippy", "test"]
    assert [gate.name for gate in profile.gates_for_stage("open_pr")] == ["test"]
    # triage: label lists replace, custom dimensions deep-merge, other keys inherit.
    assert profile.triage.area_labels == ("area:compiler",)
    assert profile.triage.platform_labels == ("os:linux",)
    assert profile.triage.priority_labels == ("p0", "p1")
    assert set(profile.triage.custom_dimensions) == {"team", "crate"}
    assert profile.effective_pr_review_areas() == ("area:compiler",)
    assert set(profile.effective_pr_review_custom_dimensions()) == {"team", "crate"}
    assert profile.release.enabled is True
    assert profile.release.tag_prefix == "widget-"
    assert profile.release.commit_prefix == "chore: bump version to "


def test_repo_without_profile_and_unknown_repo_get_top_level_defaults(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, LAYERED))
    for repo in ("octo/plain", "someone/else"):
        profile = cfg.resolve_repo(repo)
        assert profile.prompts_dirs == (tmp_path / "prompts" / "global",)
        assert [gate.name for gate in profile.gates] == ["lint"]
        assert profile.workspace.env == {"CI": "1", "LANG": "C"}
        assert profile.release.enabled is False
    assert cfg.configured_repos() == frozenset({"octo/widget", "octo/plain"})


def test_empty_list_in_repo_clears_inherited_gates(tmp_path: Path) -> None:
    cfg = load_file_config(
        _write(
            tmp_path,
            """
[[gates]]
name = "lint"
command = ["make", "lint"]

[repos."octo/widget"]
gates = []
""",
        )
    )
    assert cfg.resolve_repo("octo/widget").gates == ()


def test_unknown_profile_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown profile 'missing'"):
        load_file_config(_write(tmp_path, '[repos."octo/widget"]\nprofile = "missing"\n'))


@pytest.mark.parametrize(
    "text",
    [
        "[triage]\nprimary_typez = ['bug']\n",
        "[bot]\nlogn = 'robomp'\n",
        '[repos."octo/widget"]\nrelease_sentinel = true\n',
        "[profiles.x.release]\nenabeld = true\n",
        "[unknown_table]\nx = 1\n",
    ],
)
def test_unknown_keys_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(ValidationError):
        load_file_config(_write(tmp_path, text))


def test_repo_keys_case_collision_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="more than once"):
        load_file_config(_write(tmp_path, '[repos."Octo/Widget"]\n[repos."octo/widget"]\n'))


def test_prompts_dir_and_prompts_dir_table_conflict(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="not both"):
        load_file_config(_write(tmp_path, 'prompts_dir = "a"\n[prompts]\ndir = "b"\n'))


def test_prompt_fragments_merge_and_load_files(tmp_path: Path) -> None:
    (tmp_path / "frags").mkdir()
    (tmp_path / "frags" / "style.md").write_text("repo style", encoding="utf-8")
    cfg = load_file_config(
        _write(
            tmp_path,
            """
[prompts.fragments]
style = "global style"
footer = "global footer"

[profiles.p.prompts.fragments]
footer = "profile footer"

[repos."octo/widget"]
profile = "p"

[repos."octo/widget".prompts.fragment_files]
style = "frags/style.md"
""",
        )
    )
    assert cfg.resolve_repo("octo/widget").prompt_fragments == {"style": "repo style", "footer": "profile footer"}


def test_missing_fragment_file_raises_on_resolve(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, '[prompts.fragment_files]\nnotes = "nope.md"\n'))
    with pytest.raises(ValueError, match="'notes'.*does not exist"):
        cfg.resolve_repo("octo/widget")


def test_relative_paths_anchor_at_config_dir(tmp_path: Path) -> None:
    cfg = load_file_config(
        _write(
            tmp_path,
            """
[paths]
workspace_root = "data/ws"
log_dir = "/abs/logs"

[[artifact_caches]]
name = "natives"
key_paths = ["crates"]
output_dir = "packages/natives/native"
required_globs = ["*.node"]
seed_dir = "seed"
""",
        )
    )
    defaults = cfg.flat_env_defaults()
    assert defaults["workspace_root"] == str(tmp_path / "data" / "ws")
    assert defaults["log_dir"] == "/abs/logs"
    assert cfg.resolve_repo("octo/widget").artifact_caches[0].seed_dir == tmp_path / "seed"


def test_flat_env_defaults_maps_sections_and_appends_repos(tmp_path: Path) -> None:
    cfg = load_file_config(
        _write(
            tmp_path,
            """
[bot]
login = "robomp"

[github]
mode = "direct"
api_url = "https://forge.example/api/v1"
repo_allowlist = ["extra/one"]

[rate_limit]
default = 7

[repos."Octo/Widget"]
""",
        )
    )
    assert cfg.flat_env_defaults() == {
        "bot_login": "robomp",
        "github_mode": "direct",
        "forge_api_url": "https://forge.example/api/v1",
        "repo_allowlist_raw": "extra/one,octo/widget",
        "rate_limit_default": 7,
    }


def test_global_section_targets_are_settings_fields() -> None:
    targets = {name for mapping in _GLOBAL_SECTION_FIELDS.values() for name in mapping.values()}
    assert targets <= Settings.model_fields.keys()


@pytest.mark.parametrize("output_dir", ["/abs/out", "../escape", "a/../../b", "."])
def test_artifact_cache_output_dir_must_stay_inside_checkout(output_dir: str) -> None:
    with pytest.raises(ValidationError):
        ArtifactCacheSpec(name="x", key_paths=("src",), output_dir=output_dir, required_files=("f",))


def test_artifact_cache_requires_outputs() -> None:
    with pytest.raises(ValidationError, match="required_globs"):
        ArtifactCacheSpec(name="x", key_paths=("src",), output_dir="out")


def test_duplicate_gate_names_rejected() -> None:
    gate = GateSpec(name="lint", command=("make",))
    with pytest.raises(ValidationError, match="duplicate gate"):
        RepoProfile(gates=(gate, gate))


def test_blank_label_disables_it(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, '[triage]\ntriaged_label = ""\n'))
    assert cfg.resolve_repo("octo/widget").triage.triaged_label is None


BUILTINS = """
[repos."octo/py"]
profile = "builtin:python-uv"

[repos."octo/rs"]
profile = "builtin:rust-cargo"

[repos."octo/js"]
profile = "builtin:node-bun"

[repos."octo/go"]
profile = "builtin:go"
"""


def test_builtin_profiles_resolve(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, BUILTINS))

    py = cfg.resolve_repo("octo/py")
    assert py.toolchains.tools == {"uv": "latest"}
    assert py.workspace.env == {"UV_LINK_MODE": "copy"}
    assert [(spec.env, spec.path) for spec in py.workspace.shared_caches] == [("UV_CACHE_DIR", "/data/cache/uv")]
    assert [step.command for step in py.workspace.bootstrap] == [("uv", "sync", "--frozen")]
    assert [gate.name for gate in py.gates_for_stage("push")] == ["format", "lint"]
    assert [gate.name for gate in py.gates_for_stage("open_pr")] == ["format", "lint", "test"]
    assert py.gates[0].mutates

    rs = cfg.resolve_repo("octo/rs")
    assert rs.toolchains.rustup is True
    assert {spec.env for spec in rs.workspace.shared_caches} == {"CARGO_HOME", "CARGO_TARGET_DIR", "RUSTUP_HOME"}
    assert rs.workspace.env == {"CARGO_TERM_COLOR": "never"}
    assert [gate.name for gate in rs.gates_for_stage("open_pr")] == ["fmt", "clippy", "test"]

    js = cfg.resolve_repo("octo/js")
    assert js.toolchains.tools == {"bun": "1.4.5"}
    assert js.toolchains.append_shims == {"node": "bun"}
    assert js.workspace.home_files == {".bunfig.toml": '[install]\nbackend = "copyfile"\n'}
    assert [cache.env for cache in js.workspace.private_caches] == ["BUN_INSTALL_CACHE_DIR"]
    assert js.workspace.bootstrap[0].command == ("bun", "install", "--frozen-lockfile", "--ignore-scripts")
    assert [(gate.name, gate.when_package_json_script) for gate in js.gates] == [
        ("fix", "fix"),
        ("check", "check"),
        ("test", "test"),
    ]
    assert js.gates[0].mutates
    assert js.gates[2].on == ("open_pr",)

    go = cfg.resolve_repo("octo/go")
    assert go.toolchains.tools == {"go": "1.24"}
    assert {spec.env for spec in go.workspace.shared_caches} == {"GOMODCACHE", "GOCACHE"}

    assert len(cfg.all_toolchain_configs()) == 4
    assert {spec.path for spec in cfg.all_shared_caches()} == {
        "/data/cache/uv",
        "/data/cache/cargo",
        "/data/cache/cargo-target",
        "/data/cache/rustup",
        "/data/cache/go-mod",
        "/data/cache/go-build",
    }
    assert cfg.all_home_files() == {".bunfig.toml": '[install]\nbackend = "copyfile"\n'}


def test_every_builtin_profile_is_listed() -> None:
    assert set(BUILTIN_PROFILES) == {"builtin:python-uv", "builtin:rust-cargo", "builtin:node-bun", "builtin:go"}


EXTENDS = """
[workspace]
env = { CI = "1" }

[profiles.web]
extends = "builtin:node-bun"

[profiles.web.toolchains]
tools = { bun = "1.5.0", node = "22" }
prepend_shims = { npx = "bunx" }

[profiles.web.workspace]
env = { NODE_ENV = "test" }
home_files = { "config/extra.toml" = "x = 1\\n" }

[profiles.web.agent]
model = "anthropic/a, openai/b"
thinking = "low"

[profiles.web-strict]
extends = "web"
reviewer_bots = ["@Codex-Bot"]

[[profiles.web-strict.gates]]
name = "lint"
command = ["bun", "run", "lint"]

[repos."octo/site"]
profile = "web-strict"
maintainers = ["@Alice"]

[repos."octo/site".agent]
provider = "gateway"

[repos."octo/site".toolchains]
append_shims = { node = "node22" }
"""


def test_extends_chain_merges_base_first(tmp_path: Path) -> None:
    cfg = load_file_config(_write(tmp_path, EXTENDS))
    site = cfg.resolve_repo("octo/site")
    assert site.toolchains.tools == {"bun": "1.5.0", "node": "22"}
    assert site.toolchains.prepend_shims == {"npx": "bunx"}
    assert site.toolchains.append_shims == {"node": "node22"}
    assert site.workspace.env == {"CI": "1", "NODE_ENV": "test"}
    assert site.workspace.reclaim_dirs == ("node_modules",)
    assert set(site.workspace.home_files) == {".bunfig.toml", "config/extra.toml"}
    assert [gate.name for gate in site.gates] == ["lint"]
    assert site.agent.model == "anthropic/a, openai/b"
    assert site.agent.thinking == "low"
    assert site.agent.provider == "gateway"
    assert site.maintainers == ("@Alice",)
    assert site.reviewer_bots == ("@Codex-Bot",)
    # Unreferenced repos keep the plain top-level defaults.
    other = cfg.resolve_repo("octo/other")
    assert other.toolchains.is_empty
    assert other.agent.model is None
    assert other.maintainers is None
    assert cfg.all_configured_models() == ("anthropic/a", "openai/b")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[profiles.a]\nextends = "b"\n[profiles.b]\nextends = "a"\n', "profile cycle"),
        ('[profiles.a]\nextends = "a"\n', "profile cycle"),
        ('[profiles.a]\nextends = "nope"\n', "profile 'a' extends unknown profile 'nope'"),
        ('[profiles.a]\nextends = "builtin:cobol"\n', "unknown profile 'builtin:cobol'"),
        ('[repos."octo/widget"]\nprofile = "builtin:cobol"\n', "unknown profile 'builtin:cobol'"),
        ('[profiles."builtin:mine"]\n', "reserved"),
        ("maintainers = ['alice']\n", r"under \[bot\]"),
    ],
)
def test_invalid_profile_references_rejected(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        load_file_config(_write(tmp_path, text))


def test_disabled_repo_excluded_from_allowlist_and_aggregates(tmp_path: Path) -> None:
    cfg = load_file_config(
        _write(
            tmp_path,
            """
[agent]
model = "global/a,global/b"

[github]
repo_allowlist = ["octo/off", "extra/one"]

[intake]
models = ["intake/x"]

[repos."octo/on".agent]
model = "repo/on"

[repos."octo/off"]
enabled = false
profile = "builtin:rust-cargo"

[repos."octo/off".agent]
model = "repo/off"
""",
        )
    )
    assert cfg.configured_repos() == frozenset({"octo/on"})
    assert cfg.all_declared_repos() == frozenset({"octo/on", "octo/off"})
    assert cfg.flat_env_defaults()["repo_allowlist_raw"] == "extra/one,octo/on"
    assert cfg.resolve_repo("octo/off").enabled is False
    assert cfg.resolve_repo("octo/on").enabled is True
    assert cfg.all_toolchain_configs() == ()
    assert cfg.all_shared_caches() == ()
    assert cfg.all_configured_models() == ("global/a", "global/b", "intake/x", "repo/on")


def test_config_dir_tracks_loaded_file(tmp_path: Path) -> None:
    assert load_file_config(_write(tmp_path, "")).config_dir == tmp_path
    assert FileConfig().config_dir is None


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (
            'type = "omp-gateway"\nurl = "https://gw.example/"\ntoken_env = "GW_TOKEN"\nproviders = ["anthropic"]\n',
            {"url": "https://gw.example", "token_env": "GW_TOKEN", "providers": ("anthropic",)},
        ),
        (
            'type = "openai-compat"\nurl = "http://llm:4000/v1/"\nprovider = "corp"\nmodels = ["m1"]\n'
            'discovery = "litellm"\nheaders = { X-Team = "bots" }\n',
            {"url": "http://llm:4000/v1", "provider": "corp", "models": ("m1",), "discovery": "litellm"},
        ),
        ('type = "anthropic-compat"\nurl = "https://claude.proxy"\n', {"url": "https://claude.proxy"}),
        ('type = "omp-broker"\nurl = "https://broker.example"\n', {"url": "https://broker.example"}),
        ('type = "models-file"\nmodels_file = "models.yml"\n', {"url": None}),
    ],
)
def test_gateway_types_accepted(tmp_path: Path, table: str, expected: dict[str, object]) -> None:
    cfg = load_file_config(_write(tmp_path, f"[gateway]\n{table}"))
    assert cfg.gateway is not None
    for key, value in expected.items():
        assert getattr(cfg.gateway, key) == value
    if cfg.gateway.type == "models-file":
        assert cfg.gateway.models_file == tmp_path / "models.yml"


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"type": "openai-compat"}, "requires url"),
        ({"type": "omp-gateway", "url": ""}, "requires url"),
        ({"type": "models-file"}, "requires models_file"),
        ({"type": "models-file", "models_file": "m.yml", "url": "https://x"}, "does not take url"),
        ({"type": "omp-gateway", "url": "https://x", "models_file": "m.yml"}, "does not take models_file"),
        ({"type": "omp-broker", "url": "ftp://x"}, "http:// or https://"),
        ({"type": "omp-broker", "url": "https://"}, "http:// or https://"),
        ({"type": "omp-gateway", "url": "https://x", "token_env": "lower_case"}, "token_env"),
        ({"type": "omp-gateway", "url": "https://x", "headers": {"Bad: Name": "v"}}, "header name"),
        ({"type": "bogus", "url": "https://x"}, "type"),
    ],
)
def test_gateway_invalid_combinations_rejected(data: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        GatewayConfig.model_validate(data)


@pytest.mark.parametrize(
    "data",
    [
        {"tools": {"": "1"}},
        {"tools": {"bun": ""}},
        {"tools": {"bun": "1 2"}},
        {"prepend_shims": {"../evil": "bun"}},
        {"prepend_shims": {"a/b": "bun"}},
        {"append_shims": {"a\\b": "bun"}},
        {"append_shims": {"": "bun"}},
        {"append_shims": {".hidden": "bun"}},
        {"append_shims": {"node": "a..b"}},
        {"append_shims": {"node": "/usr/bin/bun"}},
        {"prepend_shims": {"node": "bun"}, "append_shims": {"node": "bun"}},
    ],
)
def test_toolchain_config_rejects_invalid_entries(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ToolchainConfig.model_validate(data)


def test_toolchain_config_accepts_mise_tool_specs() -> None:
    config = ToolchainConfig(tools={"npm:prettier": "3", "go": "1.24"}, prepend_shims={"python3.12": "python"})
    assert not config.is_empty
    assert ToolchainConfig().is_empty


@pytest.mark.parametrize("relpath", ["/etc/passwd", "../escape", "a/../../b", "a\\b", "", " ", "."])
def test_home_files_must_stay_inside_agent_home(relpath: str) -> None:
    with pytest.raises(ValidationError, match="home_files"):
        WorkspaceConfig(home_files={relpath: "x"})


def test_home_files_accepts_nested_relative_paths() -> None:
    assert WorkspaceConfig(home_files={".config/omp/x.yml": "a"}).home_files == {".config/omp/x.yml": "a"}


def test_artifact_cache_build_on_miss_requires_command() -> None:
    with pytest.raises(ValidationError, match="build_on_miss requires build_command"):
        ArtifactCacheSpec(name="x", key_paths=("src",), output_dir="out", required_files=("f",), build_on_miss=True)
    spec = ArtifactCacheSpec(
        name="x",
        key_paths=("src",),
        output_dir="out",
        required_files=("f",),
        build_command=("make", "natives"),
        build_on_miss=True,
    )
    assert spec.build_timeout == 1800.0


def _manifest(tmp_path: Path, directory: str, text: str) -> FileConfig:
    (tmp_path / directory).mkdir(exist_ok=True)
    return load_file_config(_write(tmp_path / directory, text))


def test_lane_name_from_name_key_or_directory(tmp_path: Path) -> None:
    assert _manifest(tmp_path, "omp", "").lane_name == "omp"
    assert _manifest(tmp_path, "x", 'name = "tern"\n').lane_name == "tern"
    assert FileConfig().lane_name == "default"


@pytest.mark.parametrize(
    ("option", "first", "second"),
    [
        ("per_slot", ", per_slot = true", ""),
        ("max_gb", ", per_slot = true, max_gb = 40", ", per_slot = true"),
        # A closed declaration must not lose to one that opens the directory to pull requests.
        ("pr_check", "", ', pr_check = "true"'),
    ],
)
def test_shared_cache_path_cannot_be_provisioned_two_ways(tmp_path: Path, option: str, first: str, second: str) -> None:
    cache = '[workspace]\nshared_caches = [{{ name = "{}", env = "CARGO_TARGET_DIR", path = "/c/target"{} }}]\n'
    omp = _manifest(tmp_path, "omp", cache.format("a", first) + '[repos."can1357/oh-my-pi"]\n')
    tern = _manifest(tmp_path, "tern", cache.format("b", second) + '[repos."stencil-hq/tern"]\n')
    manifests = load_manifests([omp.source_path, tern.source_path])  # type: ignore[list-item]

    with pytest.raises(ValueError, match=f"'/c/target' is declared with different {option} settings"):
        manifests.all_shared_caches()


def test_manifest_set_aggregates_and_routes_repos(tmp_path: Path) -> None:
    omp = _manifest(
        tmp_path,
        "omp",
        '[agent]\nmodel = "omp/m"\n[workspace]\nshared_caches = [{ name = "uv", env = "UV_CACHE_DIR", path = "/c/uv" }]\n'
        '[repos."can1357/oh-my-pi"]\nprofile = "builtin:rust-cargo"\n',
    )
    tern = _manifest(
        tmp_path,
        "tern",
        '[agent]\nmodel = "tern/m"\n[workspace.home_files]\n".npmrc" = "x"\n[repos."stencil-hq/tern"]\n',
    )
    manifests = load_manifests([omp.source_path, tern.source_path])  # type: ignore[list-item]
    assert manifests.config_dirs == (tmp_path / "omp", tmp_path / "tern")
    assert manifests.configured_repos() == frozenset({"can1357/oh-my-pi", "stencil-hq/tern"})
    assert manifests.owner("Stencil-HQ/Tern") is manifests.manifests[1]
    assert manifests.owner("octo/unknown") is None
    assert manifests.all_configured_models() == ("omp/m", "tern/m")
    assert manifests.all_home_files() == {".npmrc": "x"}
    assert "/c/uv" in {spec.path for spec in manifests.all_shared_caches()}
    assert len(manifests.all_toolchain_configs()) == 1  # rust toolchains from the omp repo only
    assert manifests.resolve_repo("can1357/oh-my-pi").agent.model == "omp/m"
    assert manifests.resolve_repo("stencil-hq/tern").agent.model == "tern/m"
    assert manifests.resolve_repo("octo/unknown").agent.model == "omp/m"  # first manifest's defaults
    # `[agent]` / `[bot]` stay global (not scoped into profiles) with a single manifest.
    assert ManifestSet([omp]).resolve_repo("can1357/oh-my-pi").agent.model is None


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        ('[repos."octo/a"]\n', '[repos."Octo/A"]\n', r"repo 'octo/a' is declared in both manifests"),
        ('[repos."octo/a"]\n', '[github]\nrepo_allowlist = ["octo/a"]\n', r"repo 'octo/a' is declared in both"),
        ("[server]\nbind_port = 1\n", "[server]\nbind_port = 2\n", r"different values for \[server\]\.bind_port"),
        ('[agent]\nomp_command = "a"\n', '[agent]\nomp_command = "b"\n', r"\[agent\]\.omp_command"),
        (
            '[gateway]\ntype = "omp-gateway"\nurl = "https://a"\n',
            '[gateway]\ntype = "omp-gateway"\nurl = "https://b"\n',
            r"configure different \[gateway\]",
        ),
        (
            '[workspace.home_files]\n".npmrc" = "a"\n',
            '[workspace.home_files]\n".npmrc" = "b"\n',
            r"different content for workspace\.home_files '\.npmrc'",
        ),
        ("[runtime]\nmax_concurrency = 0\n", "", r"max_concurrency must be >= 1"),
    ],
)
def test_manifest_set_rejects_conflicts(tmp_path: Path, first: str, second: str, message: str) -> None:
    paths = [_write(_mkdir(tmp_path / "one"), first), _write(_mkdir(tmp_path / "two"), second)]
    with pytest.raises(ValueError, match=message) as excinfo:
        load_manifests(paths)
    assert "'one'" in str(excinfo.value) and str(paths[0]) in str(excinfo.value)


def test_manifest_set_rejects_duplicate_lane_names(tmp_path: Path) -> None:
    paths = [_write(_mkdir(tmp_path / "one"), 'name = "lane"\n'), _write(_mkdir(tmp_path / "two"), 'name = "lane"\n')]
    with pytest.raises(ValueError, match=r"share lane name 'lane'"):
        load_manifests(paths)


def test_manifest_set_allows_matching_shared_globals(tmp_path: Path) -> None:
    shared = '[server]\nbind_port = 9\n[gateway]\ntype = "omp-gateway"\nurl = "https://gw"\n'
    manifests = load_manifests(
        [
            _write(_mkdir(tmp_path / "one"), shared + '[runtime]\nmax_concurrency = 1\n[agent]\nmodel = "a"\n'),
            _write(_mkdir(tmp_path / "two"), shared + '[runtime]\nmax_concurrency = 2\n[agent]\nmodel = "b"\n'),
        ]
    )
    assert manifests.flat_env_defaults()["bind_port"] == 9
    assert "model" not in manifests.flat_env_defaults()
    assert "max_concurrency" not in manifests.flat_env_defaults()
    assert manifests.gateway is not None and manifests.gateway.url == "https://gw"
    assert [(lane.name, lane.capacity) for lane in manifests.lanes()] == [("one", 1), ("two", 2)]


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True)
    return path
