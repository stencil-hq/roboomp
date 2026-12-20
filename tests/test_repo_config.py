from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from robomp.config import Settings
from robomp.repo_config import (
    _GLOBAL_SECTION_FIELDS,
    ArtifactCacheSpec,
    GateSpec,
    RepoProfile,
    load_file_config,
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
max_rounds = 2

[repos."octo/plain"]
"""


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
    assert profile.release.max_rounds == 2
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
