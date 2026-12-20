"""Shared content-addressed cache of build artifacts, declared per repo.

Each `ArtifactCacheSpec` names a set of build outputs (`required_globs` /
`required_files` inside `output_dir`) that are a pure function of the git
tree hashes of `key_paths` and the recipe and output definition (plus the
host target triple unless disabled).
Entries live at `root / spec.name / <repo slug> / <key>`.

Artifacts are copied or reflinked into independent workspace inodes. Capture
accepts slot-produced artifacts, so tasks sharing a key also share their trust
domain. The cache directory must be inaccessible to slots.
"""

from __future__ import annotations

import errno
import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import platform
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from robomp.repo_config import ArtifactCacheSpec

log = logging.getLogger(__name__)

_MANIFEST_FILENAME = "manifest.json"
_LOCKFILE_NAME = ".lock"
_IMAGE_SEED_REPO = "_image-seed"
_SEED_TREES_FILENAME = "trees.txt"

_NULL_TREE_HASH = "0" * 40  # placeholder for paths missing from HEAD
_MAX_ARTIFACT_SIZE = 512 * 1024 * 1024


def _normalize_platform() -> str:
    """Node-style ``process.platform`` name."""
    s = sys.platform
    if s.startswith("linux"):
        return "linux"
    if s == "darwin":
        return "darwin"
    if s in ("win32", "cygwin"):
        return "win32"
    return s


def _normalize_arch() -> str:
    """Node-style ``process.arch`` name."""
    m = platform.machine().lower()
    if m in ("x86_64", "amd64"):
        return "x64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    return m


def target_triple() -> str:
    """``<platform>-<arch>`` of the host, folded into keys of target-specific caches."""
    return f"{_normalize_platform()}-{_normalize_arch()}"


def _git_safe_directory_env(repo_dir: Path) -> dict[str, str]:
    """Env overlay that whitelists ``repo_dir`` for git's safe.directory check.

    The orchestrator runs as root but workspaces are owned by the slot UID.
    Without this whitelist, every git invocation from the orchestrator on a
    slot-owned repo aborts with "fatal: detected dubious ownership". Mirrors
    ``robomp.sandbox._safe_directory_env`` but kept local to avoid a circular
    import (sandbox imports this module).
    """
    env = os.environ.copy()
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    env[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
    env[f"GIT_CONFIG_VALUE_{count}"] = str(repo_dir)
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env


def compute_key(repo_dir: Path, spec: ArtifactCacheSpec, *, target: str | None = None) -> str:
    """Hash the cache definition and git tree hashes of ``spec.key_paths``.

    Uses ``git cat-file --batch-check`` for one subprocess invocation. Missing
    paths fold in as a fixed null hash so the key remains deterministic
    across repos that don't ship every input. The target triple (``target``
    or the host's) is folded in iff ``spec.include_target_triple``.

    Raises ``subprocess.CalledProcessError`` if ``git`` itself fails (e.g.
    not a repo) — callers SHOULD treat that as "no cache" and proceed.
    """
    stdin = "".join(f"HEAD:{p}\n" for p in spec.key_paths)
    proc = subprocess.run(
        ["git", "cat-file", "--batch-check"],
        input=stdin,
        cwd=str(repo_dir),
        text=True,
        capture_output=True,
        check=True,
        env=_git_safe_directory_env(repo_dir),
        timeout=120.0,
    )
    return _key_from_lines(proc.stdout.splitlines(), spec, target)


def _key_from_lines(lines: Sequence[str], spec: ArtifactCacheSpec, target: str | None) -> str:
    """Hash ``git cat-file --batch-check`` output for ``spec.key_paths`` into a key."""
    if len(lines) != len(spec.key_paths):
        raise RuntimeError(f"git cat-file returned {len(lines)} lines, expected {len(spec.key_paths)}: {lines!r}")
    h = hashlib.sha256()
    for path, line in zip(spec.key_paths, lines, strict=True):
        stripped = line.strip()
        if stripped.endswith("missing"):
            tree_hash = _NULL_TREE_HASH
        else:
            # "<hash> <type> <size>" — take the first token as the tree/blob hash.
            tree_hash = stripped.split(None, 1)[0]
        h.update(f"{path}\t{tree_hash}\n".encode())
    if spec.include_target_triple:
        tgt = target if target is not None else target_triple()
        h.update(f"TARGET\t{tgt}\n".encode())
    definition = (spec.build_command, spec.output_dir, spec.required_globs, spec.required_files)
    h.update(json.dumps(definition, separators=(",", ":")).encode())
    return h.hexdigest()


def _repo_slug(repo: str) -> str:
    """Same convention as ``SandboxManager.pool_path``."""
    return repo.replace("/", "__")


def _is_plain_name(name: str) -> bool:
    """A single path component: no separators, NUL, ``.`` or ``..``."""
    return bool(name) and name not in (".", "..") and not any(sep in name for sep in ("/", "\\", "\0"))


@contextmanager
def _directory(path: Path, *, create: bool = False, owner: tuple[int, int] | None = None) -> Generator[int]:
    """Pin every directory component without following symbolic links."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.absolute().parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                if owner is not None:
                    os.fchown(child, *owner)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _match_in_dir_fd(dir_fd: int, spec: ArtifactCacheSpec) -> list[str] | None:
    """Regular files in ``dir_fd`` satisfying ``spec``'s required outputs, or ``None``.

    Every glob in ``spec.required_globs`` must match at least one regular file
    and every name in ``spec.required_files`` must be a regular file.
    Symlinks and other non-regular entries never count. The cache manifest
    name is reserved and never matches.
    """
    names = {name for name in os.listdir(dir_fd) if name != _MANIFEST_FILENAME}
    regular: dict[str, bool] = {}

    def is_regular(name: str) -> bool:
        cached = regular.get(name)
        if cached is None:
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                cached = False
            else:
                cached = stat.S_ISREG(info.st_mode)
            regular[name] = cached
        return cached

    matched: set[str] = set()
    for pattern in spec.required_globs:
        hits = [name for name in names if fnmatch.fnmatchcase(name, pattern) and is_regular(name)]
        if not hits:
            return None
        matched.update(hits)
    for name in spec.required_files:
        if not _is_plain_name(name) or name not in names or not is_regular(name):
            return None
        matched.add(name)
    return sorted(matched)


def _match_required_files(directory: Path, spec: ArtifactCacheSpec) -> list[str] | None:
    """Sorted unique filenames in ``directory`` satisfying ``spec``, or ``None`` if incomplete."""
    with _directory(directory) as fd:
        return _match_in_dir_fd(fd, spec)


def _copy_file(
    src_dir: int, dst_dir: int, name: str, *, expected_uid: int | None = None, owner: tuple[int, int] | None = None
) -> None:
    """Copy an opened regular file, reflinking when the filesystem supports it."""
    if not _is_plain_name(name):
        raise PermissionError(f"unsafe cache file name: {name!r}")
    src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_dir)
    tmp = f".{name}.{secrets.token_hex(12)}.tmp"
    try:
        info = os.fstat(src)
        if not stat.S_ISREG(info.st_mode) or (expected_uid is not None and info.st_uid != expected_uid):
            raise PermissionError(f"unsafe cache source: {name}")
        if info.st_size > _MAX_ARTIFACT_SIZE:
            raise OSError(errno.EFBIG, "cached artifact too large", name)
        dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dst_dir)
        try:
            cloned = False
            clone = getattr(fcntl, "FICLONE", None)
            if clone is not None:
                try:
                    fcntl.ioctl(dst, clone, src)
                    cloned = True
                except OSError as exc:
                    if exc.errno not in (errno.EOPNOTSUPP, errno.EXDEV, errno.EINVAL, errno.ENOTTY, errno.ENOSYS):
                        raise
            if not cloned:
                with os.fdopen(os.dup(src), "rb") as source, os.fdopen(os.dup(dst), "wb") as dest:
                    remaining = _MAX_ARTIFACT_SIZE + 1
                    while remaining:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        dest.write(chunk)
                        remaining -= len(chunk)
            if os.fstat(dst).st_size > _MAX_ARTIFACT_SIZE:
                raise OSError(errno.EFBIG, "cached artifact too large", name)
            os.fchmod(dst, stat.S_IMODE(info.st_mode))
            if owner is not None:
                os.fchown(dst, *owner)
            os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(tmp, name, src_dir_fd=dst_dir, dst_dir_fd=dst_dir)
        finally:
            os.close(dst)
            try:
                os.unlink(tmp, dir_fd=dst_dir)
            except FileNotFoundError:
                pass
    finally:
        os.close(src)


@contextmanager
def _flock(path: Path) -> Generator[IO[bytes]]:
    """Exclusive ``fcntl.flock`` on ``path`` (created if missing).

    ``flock`` is advisory but every caller goes through ``ArtifactCache``, so
    cooperative locking is sufficient. POSIX-only — Windows is not a target.
    Callers MUST NOT hold two repo locks at once (no lock ordering exists).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "ab+")  # noqa: SIM115 — managed by the context manager
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield fh
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


@dataclass(slots=True, frozen=True)
class CacheHit:
    """Files copied/linked into the workspace by ``populate_workspace``."""

    cache_dir: Path
    files: tuple[Path, ...]


class ArtifactCache:
    """Content-addressed build-output cache, namespaced by spec name and repo."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ---- layout helpers ----
    def spec_root(self, spec_name: str) -> Path:
        return self.root / spec_name

    def repo_root(self, spec_name: str, repo: str) -> Path:
        return self.spec_root(spec_name) / _repo_slug(repo)

    def entry_dir(self, spec_name: str, repo: str, key: str) -> Path:
        return self.repo_root(spec_name, repo) / key

    def lockfile(self, spec_name: str, repo: str) -> Path:
        return self.repo_root(spec_name, repo) / _LOCKFILE_NAME

    # ---- query ----
    def lookup(self, spec: ArtifactCacheSpec, repo: str, key: str) -> Path | None:
        """Return the trusted image seed or the repo's entry for ``key`` when complete."""
        if repo != _IMAGE_SEED_REPO:
            seed = self.lookup(spec, _IMAGE_SEED_REPO, key)
            if seed is not None:
                return seed
        entry = self.entry_dir(spec.name, repo, key)
        if not (entry / _MANIFEST_FILENAME).is_file():
            return None
        try:
            matched = _match_required_files(entry, spec)
        except OSError:
            return None
        return entry if matched is not None else None

    def import_image_seed(self, spec: ArtifactCacheSpec, seed_dir: Path, *, target: str | None = None) -> str | None:
        """Import image-built artifacts from ``seed_dir`` under their source-tree key.

        ``seed_dir / trees.txt`` holds ``git cat-file --batch-check`` output for
        ``spec.key_paths`` (one line per path, in order). Returns the key on
        success (including when the seed was already imported).
        """
        try:
            lines = (seed_dir / _SEED_TREES_FILENAME).read_text(encoding="utf-8").splitlines()
            key = _key_from_lines(lines, spec, target)
            stored = self.capture(
                spec, _IMAGE_SEED_REPO, key, seed_dir, source_workspace="image-seed", expected_uid=os.geteuid()
            )
        except (OSError, ValueError, RuntimeError):
            log.exception("artifact_cache image seed import failed", extra={"cache": spec.name})
            return None
        if stored is None:
            log.warning("artifact_cache image seed incomplete", extra={"cache": spec.name, "seed_dir": str(seed_dir)})
            return None
        return key

    # ---- populate (workspace ← cache) ----
    def populate_workspace(
        self,
        spec: ArtifactCacheSpec,
        repo: str,
        key: str,
        dest_dir: Path,
        *,
        owner: tuple[int, int] | None = None,
    ) -> CacheHit | None:
        """Copy cached artifacts into independent inodes under ``dest_dir``."""
        entry = self.lookup(spec, repo, key)
        if entry is None:
            return None
        copied: list[Path] = []
        with _directory(entry) as source:
            names = _match_in_dir_fd(source, spec)
            if names is None:
                return None
            with _directory(dest_dir, create=True, owner=owner) as dest:
                if owner is not None:
                    os.fchown(dest, *owner)
                for name in names:
                    _copy_file(source, dest, name, owner=owner)
                    copied.append(dest_dir / name)
        return CacheHit(cache_dir=entry, files=tuple(copied))

    # ---- capture (cache ← workspace) ----
    def capture(
        self,
        spec: ArtifactCacheSpec,
        repo: str,
        key: str,
        src_dir: Path,
        *,
        source_workspace: str = "",
        expected_uid: int | None = None,
    ) -> Path | None:
        """Atomically capture ``spec``'s required outputs from ``src_dir`` under ``key``.

        Returns the cache entry on store or when the key is already cached
        (idempotent under flock), ``None`` if ``src_dir`` lacks the required
        outputs. Every captured file MUST be a regular file owned by
        ``expected_uid`` (default: the current euid).
        """
        if expected_uid is None:
            expected_uid = os.geteuid()
        repo_root = self.repo_root(spec.name, repo)
        try:
            with _directory(src_dir) as source:
                names = _match_in_dir_fd(source, spec)
                if names is None:
                    return None
                repo_root.mkdir(parents=True, exist_ok=True)
                with _flock(self.lockfile(spec.name, repo)):
                    existing = self.lookup(spec, repo, key)
                    if existing is not None:
                        return existing
                    final = self.entry_dir(spec.name, repo, key)
                    staging = repo_root / f".{key}.tmp.{os.getpid()}"
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)
                    staging.mkdir(parents=True)
                    try:
                        with _directory(staging) as dest:
                            for name in names:
                                _copy_file(source, dest, name, expected_uid=expected_uid)
                        manifest = {
                            "cache": spec.name,
                            "key": key,
                            "target": target_triple() if spec.include_target_triple else None,
                            "captured_at": time.time(),
                            "source_workspace": source_workspace,
                            "files": names,
                        }
                        (staging / _MANIFEST_FILENAME).write_text(
                            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
                        )
                        if final.exists():
                            # Incomplete leftover (no manifest / missing outputs).
                            shutil.rmtree(final, ignore_errors=True)
                        os.replace(staging, final)
                    except Exception:
                        shutil.rmtree(staging, ignore_errors=True)
                        raise
                    _gc_repo_locked(repo_root, spec.max_entries_per_repo)
        except FileNotFoundError:
            return None
        if spec.max_bytes > 0:
            # Runs after the repo lock is released: eviction takes victims' locks one at a time.
            self._enforce_byte_budget(spec)
        return final

    # ---- gc ----
    def gc(self, specs: Iterable[ArtifactCacheSpec] = ()) -> int:
        """Evict entries beyond each spec's per-repo count and total byte caps.

        Image-seed entries are never evicted here. Returns the count of
        evicted entries across all ``specs``.
        """
        total = 0
        for spec in specs:
            spec_root = self.spec_root(spec.name)
            if not spec_root.is_dir():
                continue
            for repo_root in _repo_dirs(spec_root):
                try:
                    with _flock(repo_root / _LOCKFILE_NAME):
                        total += _gc_repo_locked(repo_root, spec.max_entries_per_repo)
                except OSError as exc:
                    log.warning(
                        "artifact_cache gc skip", extra={"cache": spec.name, "repo": repo_root.name, "err": str(exc)}
                    )
            if spec.max_bytes > 0:
                total += self._enforce_byte_budget(spec)
        return total

    def _enforce_byte_budget(self, spec: ArtifactCacheSpec) -> int:
        """Evict oldest entries across all repos of ``spec`` until under ``spec.max_bytes``.

        The newest entry always survives. Caller MUST NOT hold any repo lock.
        """
        spec_root = self.spec_root(spec.name)
        if not spec_root.is_dir():
            return 0
        entries: list[tuple[float, int, Path, Path]] = []
        for repo_root in _repo_dirs(spec_root):
            for captured_at, size, entry in _scan_entries(repo_root, prune=False):
                entries.append((captured_at, size, repo_root, entry))
        entries.sort(key=lambda row: row[0])  # oldest first
        total = sum(row[1] for row in entries)
        evicted = 0
        while total > spec.max_bytes and len(entries) > 1:
            _, size, repo_root, victim = entries.pop(0)
            try:
                with _flock(repo_root / _LOCKFILE_NAME):
                    shutil.rmtree(victim, ignore_errors=True)
            except OSError as exc:
                log.warning("artifact_cache gc skip", extra={"cache": spec.name, "entry": str(victim), "err": str(exc)})
                continue
            total -= size
            evicted += 1
        return evicted


def _repo_dirs(spec_root: Path) -> list[Path]:
    """Per-repo directories under ``spec_root``, excluding the image seed."""
    return sorted(
        child
        for child in spec_root.iterdir()
        if child.name != _IMAGE_SEED_REPO and not child.name.startswith(".") and _is_real_dir(child)
    )


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except OSError:
        return False


def _scan_entries(repo_root: Path, *, prune: bool) -> list[tuple[float, int, Path]]:
    """``(captured_at, size, entry)`` for complete entries under ``repo_root``.

    With ``prune`` (caller holds the repo lock), stale staging dirs from a
    crashed capture and entries lacking a manifest are removed.
    """
    entries: list[tuple[float, int, Path]] = []
    if not repo_root.is_dir():
        return entries
    for child in repo_root.iterdir():
        if not _is_real_dir(child):
            continue
        if child.name.startswith("."):
            if prune:
                shutil.rmtree(child, ignore_errors=True)
            continue
        manifest_path = child / _MANIFEST_FILENAME
        if not manifest_path.is_file():
            if prune:
                shutil.rmtree(child, ignore_errors=True)
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            captured_at = float(manifest.get("captured_at", 0.0))
        except (OSError, ValueError, AttributeError):
            try:
                captured_at = manifest_path.stat().st_mtime
            except OSError:
                continue
        entries.append((captured_at, _dir_size(child), child))
    return entries


def _gc_repo_locked(repo_root: Path, max_entries: int) -> int:
    """Drop the oldest entries beyond ``max_entries``. Caller MUST hold the repo flock."""
    entries = _scan_entries(repo_root, prune=True)
    entries.sort(key=lambda row: row[0])  # oldest first
    evicted = 0
    while len(entries) > max(1, max_entries):
        _, _, victim = entries.pop(0)
        shutil.rmtree(victim, ignore_errors=True)
        evicted += 1
    return evicted


def _dir_size(path: Path) -> int:
    """Sum of file sizes under ``path``. Symlinks counted as their lstat
    size (not the target). Errors swallowed — GC is best-effort."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


__all__ = [
    "ArtifactCache",
    "CacheHit",
    "compute_key",
    "target_triple",
]
