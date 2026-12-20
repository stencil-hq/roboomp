"""Unit tests for `robomp.artifact_cache`.

The module's filesystem operations (independent copies, atomic rename, flock) are
exercised against `tmp_path`; nothing here requires a running orchestrator.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

import robomp.artifact_cache as artifact_cache
from robomp.artifact_cache import ArtifactCache, compute_key
from robomp.repo_config import ArtifactCacheSpec

REPO = "octo/widget"

KEY_PATHS = ("crates", "Cargo.lock", "Cargo.toml", "rust-toolchain.toml", "packages/natives")
OUTPUT_DIR = "packages/natives/native"
COMPANIONS = ("index.d.ts", "index.js", "embedded-addon.js")


def _spec(name: str = "natives", **overrides: object) -> ArtifactCacheSpec:
    fields: dict[str, object] = {
        "name": name,
        "key_paths": KEY_PATHS,
        "output_dir": OUTPUT_DIR,
        "required_globs": ("lib.*.node",),
        "required_files": COMPANIONS,
    }
    fields.update(overrides)
    return ArtifactCacheSpec.model_validate(fields)


SPEC = _spec()


# ---- repo + workspace fixtures ----


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )


def _seed_repo(root: Path, *, with_all_inputs: bool = True) -> Path:
    """Stand up a minimal repo with the cache-key inputs present.

    When `with_all_inputs=False`, only `Cargo.lock` exists — used to exercise
    the missing-path code path in `compute_key`.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(["init", "--initial-branch=main", str(root)], cwd=root.parent)
    (root / "Cargo.lock").write_text("# lock v1\n")
    if with_all_inputs:
        (root / "Cargo.toml").write_text("[workspace]\nmembers = ['crates/*']\n")
        (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.85.0"\n')
        crates = root / "crates" / "core"
        crates.mkdir(parents=True)
        (crates / "Cargo.toml").write_text('[package]\nname = "core"\n')
        (crates / "src.rs").write_text("// source\n")
        natives = root / "packages" / "natives"
        natives.mkdir(parents=True)
        (natives / "package.json").write_text('{"name":"natives"}\n')
        scripts = natives / "scripts"
        scripts.mkdir()
        (scripts / "build.ts").write_text("// build script\n")
        native_dir = natives / "native"
        native_dir.mkdir()
        (native_dir / "index.d.ts").write_text("// initial typings\n")
    _git(["-C", str(root), "add", "."], cwd=root.parent)
    _git(["-C", str(root), "commit", "-m", "init"], cwd=root.parent)
    return root


def _populate_built_artifacts(repo_dir: Path, *, body: bytes = b"\x7fELF...native") -> Path:
    """Fill the output dir with a complete built-artifact set."""
    native_dir = repo_dir / OUTPUT_DIR
    native_dir.mkdir(parents=True, exist_ok=True)
    (native_dir / "lib.linux-arm64.node").write_bytes(body)
    (native_dir / "index.d.ts").write_text("export const X: number;\n")
    (native_dir / "index.js").write_text("export const X = 1;\n")
    (native_dir / "embedded-addon.js").write_text("export const embeddedAddon = null;\n")
    return native_dir


def _cache(tmp_path: Path) -> ArtifactCache:
    return ArtifactCache(tmp_path / "artifact-cache")


def _entry_names(cache: ArtifactCache, spec_name: str, repo: str) -> set[str]:
    root = cache.repo_root(spec_name, repo)
    return {p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")}


# ---- compute_key ----


def test_compute_key_deterministic_across_clones(tmp_path: Path) -> None:
    a = _seed_repo(tmp_path / "a")
    b_root = tmp_path / "b"
    subprocess.run(["git", "clone", str(a), str(b_root)], check=True, capture_output=True, text=True)
    assert compute_key(a, SPEC, target="linux-arm64") == compute_key(b_root, SPEC, target="linux-arm64")


def test_compute_key_changes_when_each_input_changes(tmp_path: Path) -> None:
    base = _seed_repo(tmp_path / "base")
    base_key = compute_key(base, SPEC, target="linux-arm64")

    # Touching a file under each key path must shift the key.
    mutations: dict[str, tuple[str, str]] = {
        "crates": ("crates/core/src.rs", "// new comment\n"),
        "Cargo.lock": ("Cargo.lock", "# lock v2\n"),
        "Cargo.toml": ("Cargo.toml", "[workspace]\nmembers = ['crates/*', 'extra']\n"),
        "rust-toolchain.toml": ("rust-toolchain.toml", '[toolchain]\nchannel = "1.86.0"\n'),
        "packages/natives": ("packages/natives/scripts/build.ts", "// edited\n"),
    }
    for label, (rel, body) in mutations.items():
        clone = tmp_path / f"clone-{label.replace('/', '-')}"
        subprocess.run(["git", "clone", str(base), str(clone)], check=True, capture_output=True, text=True)
        target = clone / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
        _git(["-C", str(clone), "add", "."], cwd=clone.parent)
        _git(["-C", str(clone), "commit", "-m", f"mutate {label}"], cwd=clone.parent)
        assert compute_key(clone, SPEC, target="linux-arm64") != base_key, f"key did not change after mutating {label}"


def test_compute_key_ignores_paths_outside_key_paths(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path / "repo")
    before = compute_key(repo, SPEC, target="linux-arm64")
    (repo / "README.md").write_text("docs\n")
    _git(["-C", str(repo), "add", "."], cwd=repo.parent)
    _git(["-C", str(repo), "commit", "-m", "docs"], cwd=repo.parent)
    assert compute_key(repo, SPEC, target="linux-arm64") == before


def test_compute_key_target_triple_changes_key(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path / "repo")
    assert compute_key(repo, SPEC, target="linux-arm64") != compute_key(repo, SPEC, target="linux-x64")


def test_compute_key_without_target_triple_is_target_independent(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path / "repo")
    spec = _spec(include_target_triple=False)
    portable = compute_key(repo, spec, target="linux-arm64")
    assert portable == compute_key(repo, spec, target="linux-x64")
    assert portable == compute_key(repo, spec)
    assert portable != compute_key(repo, SPEC, target="linux-arm64")


def test_compute_key_depends_on_key_paths(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path / "repo")
    narrow = _spec(key_paths=("Cargo.lock",))
    assert compute_key(repo, narrow, target="linux-arm64") != compute_key(repo, SPEC, target="linux-arm64")


def test_compute_key_handles_missing_inputs(tmp_path: Path) -> None:
    """Missing key paths fold to a fixed null hash → key still deterministic."""
    repo = _seed_repo(tmp_path / "repo", with_all_inputs=False)
    key_before = compute_key(repo, SPEC, target="linux-arm64")
    crates = repo / "crates" / "core"
    crates.mkdir(parents=True)
    (crates / "lib.rs").write_text("// new\n")
    _git(["-C", str(repo), "add", "."], cwd=repo.parent)
    _git(["-C", str(repo), "commit", "-m", "add crates"], cwd=repo.parent)
    assert compute_key(repo, SPEC, target="linux-arm64") != key_before


def test_compute_key_raises_on_non_repo(tmp_path: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        compute_key(tmp_path, SPEC, target="linux-arm64")


# ---- required-file matching ----


def test_match_required_files_needs_every_glob_and_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    spec = _spec(required_globs=("*.node", "*.wasm"), required_files=("index.js",))
    (out / "a.node").write_bytes(b"a")
    (out / "b.node").write_bytes(b"b")
    (out / "index.js").write_text("x")
    assert artifact_cache._match_required_files(out, spec) is None  # no *.wasm yet
    (out / "c.wasm").write_bytes(b"c")
    (out / "unrelated.txt").write_text("ignored")
    assert artifact_cache._match_required_files(out, spec) == ["a.node", "b.node", "c.wasm", "index.js"]


def test_match_required_files_ignores_non_regular_entries(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "dir.node").mkdir()
    real = tmp_path / "real.node"
    real.write_bytes(b"x")
    (out / "link.node").symlink_to(real)
    spec = _spec(required_globs=("*.node",), required_files=())
    assert artifact_cache._match_required_files(out, spec) is None


@pytest.mark.parametrize("name", ["../escape.js", "sub/index.js", "..", "."])
def test_match_required_files_rejects_path_like_names(tmp_path: Path, name: str) -> None:
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    (out / "sub" / "index.js").write_text("x")
    (tmp_path / "escape.js").write_text("x")
    spec = _spec(required_globs=(), required_files=(name,))
    assert artifact_cache._match_required_files(out, spec) is None


# ---- populate / capture ----


def test_populate_workspace_miss_is_noop(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    repo_dir = _seed_repo(tmp_path / "ws" / "repo")
    native_dir = repo_dir / OUTPUT_DIR
    before = sorted(p.name for p in native_dir.iterdir())
    assert cache.populate_workspace(SPEC, REPO, "deadbeef" * 8, native_dir) is None
    assert sorted(p.name for p in native_dir.iterdir()) == before


def test_capture_then_populate_copies_artifacts(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    src_repo = _seed_repo(tmp_path / "src" / "repo")
    native_dir = _populate_built_artifacts(src_repo)
    (native_dir / "scratch.log").write_text("not an output")
    key = compute_key(src_repo, SPEC, target="linux-arm64")
    stored = cache.capture(SPEC, REPO, key, native_dir, source_workspace="src__001")
    assert stored == cache.entry_dir("natives", REPO, key)
    manifest = json.loads((stored / "manifest.json").read_text())
    assert manifest["key"] == key
    assert manifest["cache"] == "natives"
    assert manifest["source_workspace"] == "src__001"
    assert manifest["files"] == sorted(("lib.linux-arm64.node", *COMPANIONS))
    assert not (stored / "scratch.log").exists()

    dst_native = tmp_path / "dst" / "repo" / OUTPUT_DIR
    dst_native.mkdir(parents=True)
    hit = cache.populate_workspace(SPEC, REPO, key, dst_native)
    assert hit is not None
    assert hit.cache_dir == stored
    assert {p.name for p in hit.files} == {"lib.linux-arm64.node", *COMPANIONS}
    assert not (dst_native / "manifest.json").exists()
    cached_node = stored / "lib.linux-arm64.node"
    workspace_node = dst_native / "lib.linux-arm64.node"
    workspace_node.write_bytes(b"changed")
    assert cached_node.read_bytes() == b"\x7fELF...native"
    # Files are COPIED (independent inodes): in-place rewrites in the
    # workspace MUST NOT mutate the cached copy.
    for name in COMPANIONS:
        cached_companion = stored / name
        ws_companion = dst_native / name
        assert cached_companion.stat().st_ino != ws_companion.stat().st_ino, name
        original = cached_companion.read_text()
        ws_companion.write_text("rewritten\n")
        assert cached_companion.read_text() == original, name


@pytest.mark.parametrize("name", ["index.js", "lib.linux-arm64.node"])
def test_capture_rejects_symlink_sources(tmp_path: Path, name: str) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    secret = tmp_path / "secret"
    secret.write_text("private marker")
    (native / name).unlink()
    (native / name).symlink_to(secret)
    assert cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid()) is None
    assert cache.lookup(SPEC, REPO, "key") is None
    assert not cache.entry_dir("natives", REPO, "key").exists()


def test_capture_rejects_source_replaced_during_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    secret = tmp_path / "secret"
    secret.write_text("private marker")
    copy_file = artifact_cache._copy_file

    def replace_then_copy(src_dir: int, dst_dir: int, name: str, **kwargs: object) -> None:
        if name == "index.js":
            (native / name).unlink()
            (native / name).symlink_to(secret)
        copy_file(src_dir, dst_dir, name, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(artifact_cache, "_copy_file", replace_then_copy)
    with pytest.raises(OSError):
        cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid())
    assert cache.lookup(SPEC, REPO, "key") is None
    assert [p.name for p in cache.repo_root("natives", REPO).iterdir() if p.is_dir()] == []


def test_capture_rejects_foreign_owned_file(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    with pytest.raises(PermissionError):
        cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid() + 1)
    assert cache.lookup(SPEC, REPO, "key") is None


def test_capture_rejects_oversized_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"), body=b"x" * 64)
    monkeypatch.setattr(artifact_cache, "_MAX_ARTIFACT_SIZE", 32)
    with pytest.raises(OSError):
        cache.capture(SPEC, REPO, "key", native)
    assert cache.lookup(SPEC, REPO, "key") is None


def test_capture_skips_when_artifacts_incomplete(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native_dir = _seed_repo(tmp_path / "ws" / "repo") / OUTPUT_DIR
    # Only the .node — missing companions → capture refuses.
    (native_dir / "lib.linux-arm64.node").write_bytes(b"x")
    assert cache.capture(SPEC, REPO, "k", native_dir) is None
    assert not cache.entry_dir("natives", REPO, "k").exists()


def test_capture_missing_source_dir_is_noop(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    assert cache.capture(SPEC, REPO, "k", tmp_path / "absent") is None


def test_capture_is_idempotent_under_lock(tmp_path: Path) -> None:
    """Two concurrent captures of the same key end with one final entry."""
    cache = _cache(tmp_path)
    src_repo = _seed_repo(tmp_path / "src" / "repo")
    native_dir = _populate_built_artifacts(src_repo)
    key = compute_key(src_repo, SPEC, target="linux-arm64")

    results: list[Path | None] = []
    barrier = threading.Barrier(2)

    def run() -> None:
        barrier.wait()
        results.append(cache.capture(SPEC, REPO, key, native_dir))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2
    assert all(isinstance(r, Path) for r in results)
    assert _entry_names(cache, "natives", REPO) == {key}


def test_populate_replaces_existing_file_atomically(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    src_repo = _seed_repo(tmp_path / "src" / "repo")
    native_dir = _populate_built_artifacts(src_repo, body=b"\x7fELF.A")
    key = compute_key(src_repo, SPEC, target="linux-arm64")
    cache.capture(SPEC, REPO, key, native_dir)

    dst_native = tmp_path / "dst" / OUTPUT_DIR
    dst_native.mkdir(parents=True)
    target = dst_native / "lib.linux-arm64.node"
    target.write_bytes(b"old-stub")
    assert cache.populate_workspace(SPEC, REPO, key, dst_native) is not None
    assert target.read_bytes() == b"\x7fELF.A"


def test_populate_rejects_symlinked_destination(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid())
    victim = tmp_path / "victim"
    victim.mkdir()
    link = tmp_path / "link"
    link.symlink_to(victim, target_is_directory=True)
    with pytest.raises(OSError):
        cache.populate_workspace(SPEC, REPO, "key", link)
    assert list(victim.iterdir()) == []


def test_populate_rejects_symlinked_cache_artifact(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    entry = cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid())
    assert entry is not None
    secret = tmp_path / "secret"
    secret.write_text("private marker")
    (entry / "index.js").unlink()
    (entry / "index.js").symlink_to(secret)
    dest = tmp_path / "workspace" / "native"
    assert cache.populate_workspace(SPEC, REPO, "key", dest) is None
    assert not (dest / "index.js").exists()


def test_populate_rejects_cache_artifact_swapped_during_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    entry = cache.capture(SPEC, REPO, "key", native, expected_uid=os.geteuid())
    assert entry is not None
    secret = tmp_path / "secret"
    secret.write_text("private marker")
    copy_file = artifact_cache._copy_file

    def swap_then_copy(src_dir: int, dst_dir: int, name: str, **kwargs: object) -> None:
        if name == "index.js":
            (entry / name).unlink()
            (entry / name).symlink_to(secret)
        copy_file(src_dir, dst_dir, name, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(artifact_cache, "_copy_file", swap_then_copy)
    dest = tmp_path / "workspace" / "native"
    with pytest.raises(OSError):
        cache.populate_workspace(SPEC, REPO, "key", dest)
    assert not (dest / "index.js").exists()


def test_image_seed_serves_matching_source_key_across_repositories(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    repo = _seed_repo(tmp_path / "repo")
    native = _populate_built_artifacts(repo)
    proc = subprocess.run(
        ["git", "cat-file", "--batch-check"],
        input="".join(f"HEAD:{p}\n" for p in SPEC.key_paths),
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    (native / "trees.txt").write_text(proc.stdout)
    key = compute_key(repo, SPEC)
    assert cache.import_image_seed(SPEC, native) == key
    assert cache.entry_dir("natives", "_image-seed", key).is_dir()
    dest = tmp_path / "consumer" / "native"
    assert cache.populate_workspace(SPEC, "another/repo", key, dest) is not None
    assert (dest / "index.js").read_text() == "export const X = 1;\n"
    assert cache.populate_workspace(SPEC, REPO, "different-key", tmp_path / "miss") is None
    # The seed lives in its spec's namespace only.
    assert cache.lookup(_spec("other"), "another/repo", key) is None


def test_image_seed_rejects_mismatched_trees(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    (native / "trees.txt").write_text("0123 tree 1\n")  # one line, five key paths
    assert cache.import_image_seed(SPEC, native) is None
    assert not cache.repo_root("natives", "_image-seed").exists()


def test_image_seed_missing_trees_is_none(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    assert cache.import_image_seed(SPEC, native) is None


# ---- multi-spec isolation ----


def test_specs_are_isolated_under_same_repo_and_key(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec_a = _spec("spec-a", required_globs=("*.node",), required_files=())
    spec_b = _spec("spec-b", required_globs=(), required_files=("bundle.js",))
    out_a = tmp_path / "out-a"
    out_a.mkdir()
    (out_a / "a.node").write_bytes(b"A")
    out_b = tmp_path / "out-b"
    out_b.mkdir()
    (out_b / "bundle.js").write_text("B")

    entry_a = cache.capture(spec_a, REPO, "same-key", out_a)
    assert entry_a == tmp_path / "artifact-cache" / "spec-a" / "octo__widget" / "same-key"
    assert cache.lookup(spec_b, REPO, "same-key") is None
    entry_b = cache.capture(spec_b, REPO, "same-key", out_b)
    assert entry_b is not None
    assert entry_b != entry_a

    dest_a = tmp_path / "dest-a"
    dest_b = tmp_path / "dest-b"
    hit_a = cache.populate_workspace(spec_a, REPO, "same-key", dest_a)
    hit_b = cache.populate_workspace(spec_b, REPO, "same-key", dest_b)
    assert hit_a is not None
    assert hit_b is not None
    assert sorted(p.name for p in dest_a.iterdir()) == ["a.node"]
    assert sorted(p.name for p in dest_b.iterdir()) == ["bundle.js"]


def test_lookup_rejects_entry_missing_newly_required_output(tmp_path: Path) -> None:
    """Widening a spec's required outputs invalidates entries captured before."""
    cache = _cache(tmp_path)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    assert cache.capture(SPEC, REPO, "key", native) is not None
    widened = _spec(required_files=(*COMPANIONS, "extra.js"))
    assert cache.lookup(widened, REPO, "key") is None
    assert cache.populate_workspace(widened, REPO, "key", tmp_path / "dest") is None


# ---- gc ----


def _stamp_entry(cache: ArtifactCache, spec: ArtifactCacheSpec, repo: str, key: str, captured_at: float) -> Path:
    entry = cache.entry_dir(spec.name, repo, key)
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "lib.linux-arm64.node").write_bytes(b"x" * 1024)
    for name in COMPANIONS:
        (entry / name).write_text("")
    (entry / "manifest.json").write_text(json.dumps({"key": key, "captured_at": captured_at}))
    return entry


def test_gc_evicts_oldest_beyond_entry_cap(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=2, max_bytes=0)
    now = time.time()
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, REPO, "k2", now - 200)
    _stamp_entry(cache, spec, REPO, "k3", now - 100)
    assert cache.gc([spec]) == 1
    assert _entry_names(cache, spec.name, REPO) == {"k2", "k3"}


def test_gc_entry_cap_is_per_repo(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=1, max_bytes=0)
    now = time.time()
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, "octo/other", "k2", now - 200)
    assert cache.gc([spec]) == 0
    assert _entry_names(cache, spec.name, REPO) == {"k1"}
    assert _entry_names(cache, spec.name, "octo/other") == {"k2"}


def test_gc_byte_cap_spans_repos(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=8, max_bytes=2500)
    now = time.time()
    # Each entry weighs ~1.1 KiB; 3 entries across two repos exceed the cap.
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, "octo/other", "k2", now - 200)
    _stamp_entry(cache, spec, REPO, "k3", now - 100)
    assert cache.gc([spec]) == 1
    assert _entry_names(cache, spec.name, REPO) == {"k3"}
    assert _entry_names(cache, spec.name, "octo/other") == {"k2"}


def test_gc_byte_cap_keeps_newest_entry(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_bytes=10)
    now = time.time()
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, REPO, "k2", now - 100)
    cache.gc([spec])
    assert _entry_names(cache, spec.name, REPO) == {"k2"}


def test_gc_applies_each_specs_own_limits(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    tight = _spec("tight", max_entries_per_repo=1, max_bytes=0)
    loose = _spec("loose", max_entries_per_repo=8, max_bytes=0)
    now = time.time()
    for spec in (tight, loose):
        _stamp_entry(cache, spec, REPO, "k1", now - 300)
        _stamp_entry(cache, spec, REPO, "k2", now - 200)
        _stamp_entry(cache, spec, REPO, "k3", now - 100)
    assert cache.gc([tight, loose]) == 2
    assert _entry_names(cache, "tight", REPO) == {"k3"}
    assert _entry_names(cache, "loose", REPO) == {"k1", "k2", "k3"}


def test_gc_ignores_unlisted_specs(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=1, max_bytes=0)
    now = time.time()
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, REPO, "k2", now - 100)
    assert cache.gc() == 0
    assert _entry_names(cache, spec.name, REPO) == {"k1", "k2"}


def test_gc_never_evicts_image_seed(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=1, max_bytes=10)
    now = time.time()
    _stamp_entry(cache, spec, "_image-seed", "s1", now - 900)
    _stamp_entry(cache, spec, "_image-seed", "s2", now - 800)
    _stamp_entry(cache, spec, REPO, "k1", now - 300)
    _stamp_entry(cache, spec, REPO, "k2", now - 100)
    cache.gc([spec])
    assert _entry_names(cache, spec.name, "_image-seed") == {"s1", "s2"}
    assert _entry_names(cache, spec.name, REPO) == {"k2"}


def test_capture_enforces_entry_cap(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=1, max_bytes=0)
    _stamp_entry(cache, spec, REPO, "old", time.time() - 300)
    native = _populate_built_artifacts(_seed_repo(tmp_path / "repo"))
    assert cache.capture(spec, REPO, "new", native) is not None
    assert _entry_names(cache, spec.name, REPO) == {"new"}


def test_gc_preserves_populated_workspace(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    spec = _spec(max_entries_per_repo=1, max_bytes=0)
    now = time.time()
    entry = _stamp_entry(cache, spec, REPO, "k1", now - 500)
    _stamp_entry(cache, spec, REPO, "k2", now - 100)
    workspace = tmp_path / "ws"
    assert cache.populate_workspace(spec, REPO, "k1", workspace) is not None
    cache.gc([spec])
    assert not entry.exists()
    assert (workspace / "lib.linux-arm64.node").read_bytes() == b"x" * 1024


def test_gc_clears_stale_staging_dirs(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    repo_root = cache.repo_root(SPEC.name, REPO)
    repo_root.mkdir(parents=True)
    stale = repo_root / ".aabb.tmp.99999"
    stale.mkdir()
    (stale / "leaked").write_text("from a crashed capture")
    cache.gc([SPEC])
    assert not stale.exists()


def test_gc_drops_entry_with_missing_manifest(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    incomplete = cache.entry_dir(SPEC.name, REPO, "bogus")
    incomplete.mkdir(parents=True)
    (incomplete / "lib.linux-arm64.node").write_bytes(b"x")
    cache.gc([SPEC])
    assert not incomplete.exists()


def test_lookup_rejects_incomplete_entry(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    entry = cache.entry_dir(SPEC.name, REPO, "partial")
    entry.mkdir(parents=True)
    (entry / "manifest.json").write_text("{}")
    assert cache.lookup(SPEC, REPO, "partial") is None
