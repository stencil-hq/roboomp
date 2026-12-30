from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from robomp import provision
from robomp.config import Settings, load_settings
from robomp.provision import provision_all, render_models_yml, toolchain_path_entries
from robomp.repo_config import GatewayConfig, ToolchainConfig

# ---------------------------------------------------------------------------
# render_models_yml
# ---------------------------------------------------------------------------


_PORT = 8082
# omp treats 127.0.0.1 as a server on the LAN, which a public gateway is not.
_REMOTE_RELAY = "http://127.0.0.2:8082" if sys.platform == "linux" else "http://127.0.0.1:8082"


def test_omp_gateway_explicit_providers_are_pi_native() -> None:
    gateway = GatewayConfig(
        type="omp-gateway",
        url="https://gw.example",
        token_env="GW_TOKEN",
        providers=("openai-codex", "anthropic"),
        headers={"X-Team": "infra"},
    )
    rendered = render_models_yml(gateway, relay_port=_PORT, configured_models=("google/gemini-3",))
    assert rendered is not None
    # The relay adds the headers.
    provider = {"transport": "pi-native", "baseUrl": f"{_REMOTE_RELAY}/gw.example", "apiKey": "GW_TOKEN"}
    assert yaml.safe_load(rendered) == {"providers": {"openai-codex": provider, "anthropic": provider}}


def test_omp_gateway_derives_providers_from_configured_models() -> None:
    gateway = GatewayConfig(type="omp-gateway", url="https://gw.example")
    rendered = render_models_yml(
        gateway,
        relay_port=_PORT,
        configured_models=("anthropic/claude-opus-4-5", "openai-codex/gpt-5.2", "anthropic/claude-sonnet-4-5", "bare"),
    )
    assert rendered is not None
    parsed = yaml.safe_load(rendered)
    assert list(parsed["providers"]) == ["anthropic", "openai-codex"]
    assert parsed["providers"]["anthropic"] == {"transport": "pi-native", "baseUrl": "https://gw.example"}


def test_omp_gateway_defaults_providers_without_models() -> None:
    rendered = render_models_yml(GatewayConfig(type="omp-gateway", url="https://gw.example"), relay_port=_PORT)
    assert rendered is not None
    assert list(yaml.safe_load(rendered)["providers"]) == ["openai-codex", "anthropic"]


def test_openai_compat_renders_discovery_models_and_quotes_odd_scalars() -> None:
    gateway = GatewayConfig(
        type="openai-compat",
        url="https://gw.example/v1",
        provider="corp",
        models=("gpt-x", "no", "1.5"),
        headers={"X-Odd": 'a: b\nline "two" #c'},
    )
    rendered = render_models_yml(gateway, relay_port=_PORT)
    assert rendered is not None
    assert yaml.safe_load(rendered) == {
        "providers": {
            "corp": {
                "baseUrl": "https://gw.example/v1",
                "api": "openai-completions",
                "headers": {"X-Odd": 'a: b\nline "two" #c'},
                "discovery": {"type": "openai-models-list"},
                "models": [{"id": "gpt-x"}, {"id": "no"}, {"id": "1.5"}],
            }
        }
    }


def test_anthropic_compat_minimal() -> None:
    gateway = GatewayConfig(type="anthropic-compat", url="https://claude.example", discovery="none")
    rendered = render_models_yml(gateway, relay_port=_PORT)
    assert rendered is not None
    assert yaml.safe_load(rendered) == {
        "providers": {"gateway": {"baseUrl": "https://claude.example", "api": "anthropic-messages"}}
    }


def test_omp_broker_renders_nothing() -> None:
    assert render_models_yml(GatewayConfig(type="omp-broker", url="https://broker.example"), relay_port=_PORT) is None


def test_models_file_is_passed_through(tmp_path: Path) -> None:
    models_file = tmp_path / "models.yml"
    models_file.write_text("providers:\n  local:\n    baseUrl: http://127.0.0.1:1234\n", encoding="utf-8")
    rendered = render_models_yml(GatewayConfig(type="models-file", models_file=models_file), relay_port=_PORT)
    assert rendered == models_file.read_text(encoding="utf-8")
    assert yaml.safe_load(rendered) == {"providers": {"local": {"baseUrl": "http://127.0.0.1:1234"}}}


def test_models_file_relays_only_providers_that_use_the_token(tmp_path: Path) -> None:
    models_file = tmp_path / "models.yml"
    models_file.write_text(
        """
providers:
  mine:
    baseUrl: https://gw.example/v1
    apiKey: GW_TOKEN
    models:
      - id: a
      - id: b
        baseUrl: http://10.0.0.5:4000/v1
  other:
    baseUrl: https://other.example/v1
    apiKey: OTHER_KEY
""",
        encoding="utf-8",
    )
    gateway = GatewayConfig(type="models-file", models_file=models_file, token_env="GW_TOKEN")
    rendered = render_models_yml(gateway, relay_port=_PORT)
    assert rendered is not None
    providers = yaml.safe_load(rendered)["providers"]
    assert providers["mine"]["baseUrl"] == f"{_REMOTE_RELAY}/gw.example/v1"
    assert providers["mine"]["models"][1]["baseUrl"] == "http://127.0.0.1:8082/10.0.0.5:4000/v1"
    assert providers["other"] == {"baseUrl": "https://other.example/v1", "apiKey": "OTHER_KEY"}


def test_models_file_provider_with_the_token_needs_a_base_url(tmp_path: Path) -> None:
    models_file = tmp_path / "models.yml"
    models_file.write_text("providers:\n  anthropic:\n    apiKey: GW_TOKEN\n", encoding="utf-8")
    gateway = GatewayConfig(type="models-file", models_file=models_file, token_env="GW_TOKEN")
    with pytest.raises(ValueError, match="anthropic.*needs a baseUrl"):
        render_models_yml(gateway, relay_port=_PORT)


# ---------------------------------------------------------------------------
# toolchain_path_entries
# ---------------------------------------------------------------------------


def test_toolchain_path_entries_order_and_existence(tmp_path: Path) -> None:
    root = tmp_path / "toolchains"
    node_bin = tmp_path / "node" / "bin"
    node_bin.mkdir(parents=True)
    root.mkdir()
    (root / "resolved.json").write_text(
        json.dumps({"node@22": [str(node_bin), str(tmp_path / "missing")], "go@1.23": [str(tmp_path)]}),
        encoding="utf-8",
    )
    (root / "rustup-bin" / "bin").mkdir(parents=True)
    toolchains = ToolchainConfig(
        tools={"node": "22"},
        rustup=True,
        prepend_shims={"nodejs": "node"},
        append_shims={"python": "python3"},
    )
    key = provision._shim_key(toolchains)
    (root / "shims" / key / "prepend").mkdir(parents=True)
    (root / "shims" / key / "append").mkdir(parents=True)

    prepend, append = toolchain_path_entries(toolchains, root)
    assert prepend == [root / "shims" / key / "prepend", node_bin, root / "rustup-bin" / "bin"]
    assert append == [root / "shims" / key / "append"]

    shutil.rmtree(root / "shims")
    assert toolchain_path_entries(toolchains, root) == ([node_bin, root / "rustup-bin" / "bin"], [])
    assert toolchain_path_entries(ToolchainConfig(), root) == ([], [])


# ---------------------------------------------------------------------------
# provision_all
# ---------------------------------------------------------------------------


def _write_config(tmp_path: Path, shared_cache: Path) -> Path:
    config_dir = tmp_path / "config"
    (config_dir / "agent" / ".omp" / "agent").mkdir(parents=True)
    (config_dir / "agent" / ".omp" / "agent" / "config.yml").write_text("theme: dark\n", encoding="utf-8")
    path = config_dir / "robomp.toml"
    path.write_text(
        f"""
[gateway]
type = "omp-gateway"
url = "https://gw.example"
token_env = "GW_TOKEN"

[toolchains]
tools = {{ node = "22" }}
rustup = true
prepend_shims = {{ nodejs = "node" }}
append_shims = {{ sh-shim = "sh" }}

[workspace]
home_files = {{ ".bunfig.toml" = "[install]\\ncache = false\\n" }}

[[workspace.shared_caches]]
name = "cargo"
path = "{shared_cache}"
env = "CARGO_HOME"
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def provision_env(env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    monkeypatch.setenv("ROBOMP_TOOLCHAINS_ROOT", str(tmp_path / "toolchains"))
    monkeypatch.setenv("ROBOMP_AGENT_HOME_DIR", str(tmp_path / "home"))
    monkeypatch.setenv("ROBOMP_SHARED_CACHE_DIRS", f"{tmp_path / 'uv-cache'}:relative/ignored")
    stage = tmp_path / "stage"
    (stage / ".agent").mkdir(parents=True)
    (stage / ".agent" / "AGENTS.md").write_text("# rules\n", encoding="utf-8")
    monkeypatch.setattr(provision, "AGENT_HOME_STAGE", stage)
    monkeypatch.setattr(provision, "_is_root", lambda: False)
    return load_settings(_write_config(tmp_path, tmp_path / "cargo-cache"))


def test_per_slot_cache_gets_a_private_directory_per_slot(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target, registry = tmp_path / "target", tmp_path / "registry"
    config = tmp_path / "robomp.toml"
    config.write_text(
        "[workspace]\nshared_caches = [\n"
        f'  {{ name = "target", path = "{target}", env = "CARGO_TARGET_DIR", per_slot = true }},\n'
        f'  {{ name = "cargo", path = "{registry}", env = "CARGO_HOME" }},\n]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ROBOMP_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("ROBOMP_SLOT_UID_BASE", "3001")
    settings = load_settings(config)
    owners: dict[str, tuple[int, int]] = {}
    group_shared: list[tuple[Path, str]] = []
    monkeypatch.setattr(provision, "_is_root", lambda: True)
    monkeypatch.setattr(provision.grp, "getgrnam", {"omp-cache": SimpleNamespace(gr_gid=3000)}.__getitem__)
    monkeypatch.setattr(
        provision, "_share_with_slots", lambda path, group, *, readable: group_shared.append((path, group))
    )
    monkeypatch.setattr(provision.os, "chown", lambda path, uid, gid: owners.update({str(path): (uid, gid)}))

    provision._provision_shared_caches(settings, settings.manifests, {}, dry_run=False)

    assert group_shared == [(registry, "omp-cache")]
    assert owners == {
        str(target): (0, 3000),
        **{str(target / f"slot-{uid}"): (uid, uid) for uid in settings.slot_uids},
    }
    # Slots reach their own directory but cannot add, rename or read another's.
    assert target.stat().st_mode & 0o777 == 0o750
    assert (target / "slot-3001").stat().st_mode & 0o777 == 0o700


def test_provision_all_end_to_end(provision_env: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "toolchains"
    node_bin = root / "mise" / "data" / "installs" / "node" / "22" / "bin"
    mise_calls: list[list[str]] = []

    def fake_run_mise(args: Sequence[str], *, env: Mapping[str, str], cwd: Path) -> str:
        mise_calls.append(list(args))
        assert env["MISE_DATA_DIR"] == str(root / "mise" / "data")
        assert env["MISE_TRUSTED_CONFIG_PATHS"] == ""
        assert env["MISE_YES"] == "1"
        if args[0] == "install":
            node_bin.mkdir(parents=True)
            (node_bin / "node").write_text("#!/bin/sh\n", encoding="utf-8")
            (node_bin / "node").chmod(0o755)
            return ""
        return f"{node_bin}\n"

    def fake_install_rustup(cargo_home: Path, *, environ: Mapping[str, str]) -> None:
        (cargo_home / "bin").mkdir(parents=True)
        (cargo_home / "bin" / "rustup").write_text("", encoding="utf-8")

    monkeypatch.setattr(provision, "_run_mise", fake_run_mise)
    monkeypatch.setattr(provision, "_install_rustup", fake_install_rustup)
    home = tmp_path / "home"
    (home / ".omp" / "agent").mkdir(parents=True)
    (home / ".omp" / "agent" / "stale.yml").write_text("old\n", encoding="utf-8")

    report = provision_all(provision_env)

    assert mise_calls == [["install", "node@22"], ["bin-paths", "node@22"]]
    assert json.loads((root / "resolved.json").read_text(encoding="utf-8")) == {"node@22": [str(node_bin)]}
    assert report.installed_tools == {"node@22": str(node_bin)}
    assert report.rustup_installed is True

    toolchains = ToolchainConfig(
        tools={"node": "22"}, rustup=True, prepend_shims={"nodejs": "node"}, append_shims={"sh-shim": "sh"}
    )
    key = provision._shim_key(toolchains)
    prepend_shim = root / "shims" / key / "prepend" / "nodejs"
    append_shim = root / "shims" / key / "append" / "sh-shim"
    assert os.readlink(prepend_shim) == str(node_bin / "node")
    assert os.readlink(append_shim) == shutil.which("sh")
    assert set(report.shims) == {str(prepend_shim), str(append_shim)}
    assert toolchain_path_entries(toolchains, root) == (
        [prepend_shim.parent, node_bin, root / "rustup-bin" / "bin"],
        [append_shim.parent],
    )

    assert report.shared_caches == (str(tmp_path / "uv-cache"), str(tmp_path / "cargo-cache"))
    assert (tmp_path / "uv-cache").is_dir()
    assert (tmp_path / "cargo-cache").is_dir()

    assert (home / ".agent" / "AGENTS.md").read_text(encoding="utf-8") == "# rules\n"
    assert (home / ".omp" / "agent" / "config.yml").read_text(encoding="utf-8") == "theme: dark\n"
    assert not (home / ".omp" / "agent" / "stale.yml").exists()
    assert (home / ".bunfig.toml").read_text(encoding="utf-8") == "[install]\ncache = false\n"
    assert (home / ".omp" / "run").is_dir()
    models_yml = home / ".omp" / "agent" / "models.yml"
    assert report.models_yml_path == str(models_yml)
    assert report.gateway_mode == "omp-gateway"
    assert yaml.safe_load(models_yml.read_text(encoding="utf-8")) == {
        "providers": {
            "anthropic": {
                "transport": "pi-native",
                "baseUrl": f"{_REMOTE_RELAY}/gw.example",
                "apiKey": "GW_TOKEN",
            }
        }
    }
    assert {".agent/AGENTS.md", ".omp/agent/config.yml", ".bunfig.toml", ".omp/agent/models.yml"} <= set(
        report.staged_files
    )
    assert report.to_dict()["shims"] == list(report.shims)


def test_provision_all_dry_run_touches_nothing(
    provision_env: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("dry run must not run installers")

    monkeypatch.setattr(provision, "_run_mise", forbidden)
    monkeypatch.setattr(provision, "_install_rustup", forbidden)

    report = provision_all(provision_env, dry_run=True)

    assert not (tmp_path / "toolchains").exists()
    assert not (tmp_path / "home").exists()
    assert not (tmp_path / "uv-cache").exists()
    assert not (tmp_path / "cargo-cache").exists()
    assert report.installed_tools == {"node@22": ""}
    assert report.rustup_installed is True
    assert report.models_yml_path == str(tmp_path / "home" / ".omp" / "agent" / "models.yml")
    assert ".bunfig.toml" in report.staged_files


def test_provision_all_skip_toolchains(
    provision_env: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("skip_toolchains must not run installers")

    monkeypatch.setattr(provision, "_run_mise", forbidden)
    monkeypatch.setattr(provision, "_install_rustup", forbidden)

    report = provision_all(provision_env, skip_toolchains=True)

    assert report.installed_tools == {}
    assert report.shims == ()
    assert not (tmp_path / "toolchains").exists()
    assert (tmp_path / "home" / ".bunfig.toml").is_file()


def test_provision_all_merges_every_manifest(
    provision_env: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifests = []
    for lane, model in (("omp", "anthropic/claude-x"), ("tern", "openai-codex/gpt-y")):
        config_dir = tmp_path / "manifests" / lane
        (config_dir / "agent" / ".omp" / "agent").mkdir(parents=True)
        (config_dir / "agent" / ".omp" / "agent" / f"{lane}.yml").write_text(f"{lane}\n", encoding="utf-8")
        path = config_dir / "robomp.toml"
        path.write_text(
            '[gateway]\ntype = "omp-gateway"\nurl = "https://gw.example"\ntoken_env = "GW_TOKEN"\n'
            f'[agent]\nmodel = "{model}"\n'
            f'[workspace]\nhome_files = {{ ".{lane}rc" = "{lane}" }}\n'
            f'[[workspace.shared_caches]]\nname = "{lane}"\npath = "{tmp_path / "caches" / lane}"\nenv = "X_{lane.upper()}"\n',
            encoding="utf-8",
        )
        manifests.append(path)

    report = provision_all(load_settings(*manifests), skip_toolchains=True)

    home = tmp_path / "home"
    assert (home / ".omp" / "agent" / "omp.yml").read_text(encoding="utf-8") == "omp\n"
    assert (home / ".omp" / "agent" / "tern.yml").read_text(encoding="utf-8") == "tern\n"
    assert (home / ".omprc").read_text(encoding="utf-8") == "omp"
    assert (home / ".ternrc").read_text(encoding="utf-8") == "tern"
    assert {str(tmp_path / "caches" / "omp"), str(tmp_path / "caches" / "tern")} <= set(report.shared_caches)
    providers = yaml.safe_load((home / ".omp" / "agent" / "models.yml").read_text(encoding="utf-8"))["providers"]
    assert {"anthropic", "openai-codex"} <= set(providers)
