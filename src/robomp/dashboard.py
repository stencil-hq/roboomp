"""Console bundle helpers: locate the SPA built into `src/robomp/static/` and render its `index.html`.

The HTML/JS/CSS are produced by the Vite build in `web/`. This module locates
the bundle and substitutes the per-instance config sentinel.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

# Sentinel literally embedded in the built `index.html`; replaced per-request
# with a JSON config blob so the SPA can pick up the replay token, branding,
# forge web URL and release-sentinel flag.
_CONFIG_SENTINEL = "__ROBOMP_CONFIG__"

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_PATH = _STATIC_DIR / "index.html"


class DashboardBundleMissing(RuntimeError):
    """Raised when the built frontend bundle is unavailable.

    The dev workflow is `bun run web:build` (one-shot Bun + Vite build); the
    Docker image bakes the bundle in via the `web-builder` stage. Tests use a
    placeholder `index.html` written into the static dir by `conftest.py`,
    so this never fires in CI.
    """


def static_dir() -> Path:
    """Filesystem path of the built bundle (`assets/` is mounted at `/assets`).

    Creates the directory lazily so a fresh checkout (or a runtime container
    that hasn't shipped the bundle yet) can still construct the app —
    `_load_index_template()` raises `DashboardBundleMissing` separately when
    the `index.html` itself is missing. Without this mkdir,
    `StaticFiles(directory=...)` would raise at app construction time and
    block every other route.
    """
    _STATIC_DIR.mkdir(parents=True, exist_ok=True)
    return _STATIC_DIR


@cache
def _load_index_template() -> str:
    try:
        text = _INDEX_PATH.read_text(encoding="utf-8")
    except FileNotFoundError as exc:  # pragma: no cover — repo ships the stub
        raise DashboardBundleMissing(
            f"frontend bundle missing at {_INDEX_PATH}; run `bun --cwd=web run build`"
        ) from exc
    if _CONFIG_SENTINEL not in text:
        raise DashboardBundleMissing(
            f"frontend bundle at {_INDEX_PATH} is missing the {_CONFIG_SENTINEL} sentinel; "
            "rebuild with `bun --cwd=web run build`"
        )
    return text


def reset_index_cache() -> None:
    """Drop the cached template. Called by tests that swap the static dir."""
    _load_index_template.cache_clear()


def render_index(
    *,
    auth_enabled: bool,
    brand_name: str = "roboomp",
    forge_web_url: str = "https://github.com",
    release_sentinel_enabled: bool = False,
) -> str:
    """Render the console HTML with the per-instance config baked in.

    The config lands inside a `<script type="application/json">` block that the
    page parses at startup. It holds no secret (anything on the host can fetch
    the page): `authEnabled` says whether a replay token is configured, which
    the browser exchanges for a session cookie at `/api/session` (false: the
    console is open); the brand name labels the UI, the forge web URL roots
    issue/PR/release links, and the release-sentinel flag decides whether the
    Releases panel is shown.
    """
    config = {
        "authEnabled": auth_enabled,
        "brandName": brand_name,
        "forgeWebUrl": forge_web_url.rstrip("/"),
        "releaseSentinelEnabled": release_sentinel_enabled,
    }
    # `</` would otherwise let an attacker-controlled value break out of the
    # script element; escape it the standard way.
    payload = json.dumps(config, separators=(",", ":")).replace("</", "<\\/")
    return _load_index_template().replace(_CONFIG_SENTINEL, payload)


__all__ = [
    "DashboardBundleMissing",
    "render_index",
    "reset_index_cache",
    "static_dir",
]
