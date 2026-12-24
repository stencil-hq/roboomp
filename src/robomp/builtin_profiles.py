"""Built-in stack profiles, referenced from `robomp.toml` as `"builtin:<stack>"`.

Use one directly (`[repos."o/r"] profile = "builtin:rust-cargo"`) or layer on
top of it (`[profiles.mine] extends = "builtin:node-bun"`). Each preset pins a
toolchain (installed by `robomp.provision`), workspace setup, and the
pre-publish gates for its stack.
"""

from __future__ import annotations

from robomp.repo_config import (
    BootstrapStep,
    GateSpec,
    PolicyOverrides,
    PrivateCacheSpec,
    SharedCacheSpec,
    ToolchainConfig,
    WorkspaceConfig,
)

BUILTIN_PREFIX = "builtin:"

_ALL_STAGES = ("push", "open_pr", "retag")

_PYTHON_UV = PolicyOverrides(
    toolchains=ToolchainConfig(tools={"uv": "latest"}),
    workspace=WorkspaceConfig(
        bootstrap=(
            BootstrapStep(
                name="uv-sync",
                command=("uv", "sync", "--frozen"),
                when_files=("pyproject.toml", "uv.lock"),
                timeout=600,
            ),
        ),
        reclaim_dirs=(".venv",),
        shared_caches=(SharedCacheSpec(name="uv", path="/data/cache/uv", env="UV_CACHE_DIR"),),
        env={"UV_LINK_MODE": "copy"},
    ),
    gates=(
        GateSpec(
            name="format",
            command=("uv", "run", "--frozen", "ruff", "format", "."),
            mutates=True,
            on=_ALL_STAGES,
            when_files=("pyproject.toml",),
            timeout=300,
        ),
        GateSpec(
            name="lint",
            command=("uv", "run", "--frozen", "ruff", "check", "."),
            on=_ALL_STAGES,
            when_files=("pyproject.toml",),
            timeout=300,
        ),
        GateSpec(
            name="test",
            command=("uv", "run", "--frozen", "pytest"),
            on=("open_pr",),
            when_files=("pyproject.toml",),
            timeout=1800,
        ),
    ),
)

_RUST_CARGO = PolicyOverrides(
    toolchains=ToolchainConfig(rustup=True),
    workspace=WorkspaceConfig(
        # Registry and toolchains are shared across agent slots; cargo and
        # rustup lock them. rustup fetches the toolchain into RUSTUP_HOME on
        # first use (honours rust-toolchain.toml). Build output is per slot:
        # build scripts chmod files they rewrite, which only the owner may do.
        shared_caches=(
            SharedCacheSpec(name="cargo", path="/data/cache/cargo", env="CARGO_HOME"),
            SharedCacheSpec(
                name="cargo-target", path="/data/cache/cargo-target", env="CARGO_TARGET_DIR", per_slot=True
            ),
            SharedCacheSpec(name="rustup", path="/data/cache/rustup", env="RUSTUP_HOME"),
        ),
        env={"CARGO_TERM_COLOR": "never"},
    ),
    gates=(
        GateSpec(
            name="fmt",
            command=("cargo", "fmt", "--all"),
            mutates=True,
            on=_ALL_STAGES,
            when_files=("Cargo.toml",),
            timeout=300,
        ),
        GateSpec(
            name="clippy",
            command=("cargo", "clippy", "--all-targets", "--", "-D", "warnings"),
            on=_ALL_STAGES,
            when_files=("Cargo.toml",),
            timeout=1800,
        ),
        GateSpec(
            name="test",
            command=("cargo", "test"),
            on=("open_pr",),
            when_files=("Cargo.toml",),
            timeout=3600,
        ),
    ),
)

_NODE_BUN = PolicyOverrides(
    # `node` resolves to bun only when no real node is on PATH.
    toolchains=ToolchainConfig(tools={"bun": "1.4.5"}, append_shims={"node": "bun"}),
    workspace=WorkspaceConfig(
        bootstrap=(
            BootstrapStep(
                name="bun-install",
                command=("bun", "install", "--frozen-lockfile", "--ignore-scripts"),
                when_files=("package.json",),
                timeout=600,
            ),
        ),
        reclaim_dirs=("node_modules",),
        # Bun may chmod its cache root, so it stays workspace-private.
        private_caches=(PrivateCacheSpec(name="bun", relpath="bun", env="BUN_INSTALL_CACHE_DIR"),),
        # Hardlinks/clonefile across slot users break; copy packages instead.
        home_files={".bunfig.toml": '[install]\nbackend = "copyfile"\n'},
    ),
    gates=(
        GateSpec(
            name="fix",
            command=("bun", "run", "fix"),
            mutates=True,
            on=_ALL_STAGES,
            when_package_json_script="fix",
            timeout=600,
        ),
        GateSpec(
            name="check",
            command=("bun", "run", "check"),
            on=_ALL_STAGES,
            when_package_json_script="check",
            timeout=900,
        ),
        GateSpec(
            name="test",
            command=("bun", "run", "test"),
            on=("open_pr",),
            when_package_json_script="test",
            timeout=1800,
        ),
    ),
)

_GO = PolicyOverrides(
    toolchains=ToolchainConfig(tools={"go": "1.24"}),
    workspace=WorkspaceConfig(
        shared_caches=(
            SharedCacheSpec(name="go-mod", path="/data/cache/go-mod", env="GOMODCACHE"),
            SharedCacheSpec(name="go-build", path="/data/cache/go-build", env="GOCACHE"),
        ),
        # Module dirs default to 0444; slots run as different UIDs sharing GOMODCACHE.
        env={"GOFLAGS": "-modcacherw"},
    ),
    gates=(
        GateSpec(
            name="fmt",
            command=("gofmt", "-w", "."),
            mutates=True,
            on=_ALL_STAGES,
            when_files=("go.mod",),
            timeout=300,
        ),
        GateSpec(
            name="vet",
            command=("go", "vet", "./..."),
            on=_ALL_STAGES,
            when_files=("go.mod",),
            timeout=900,
        ),
        GateSpec(
            name="test",
            command=("go", "test", "./..."),
            on=("open_pr",),
            when_files=("go.mod",),
            timeout=1800,
        ),
    ),
)

BUILTIN_PROFILES: dict[str, PolicyOverrides] = {
    f"{BUILTIN_PREFIX}python-uv": _PYTHON_UV,
    f"{BUILTIN_PREFIX}rust-cargo": _RUST_CARGO,
    f"{BUILTIN_PREFIX}node-bun": _NODE_BUN,
    f"{BUILTIN_PREFIX}go": _GO,
}
