"""`render_index` config embedding: the JSON blob the SPA reads at startup."""

from __future__ import annotations

import json
import re
from typing import Any

from robomp.dashboard import render_index

_CONFIG_RE = re.compile(r'<script id="robomp-config" type="application/json">(.*?)</script>', re.DOTALL)


def _embedded_config(html: str) -> tuple[str, dict[str, Any]]:
    match = _CONFIG_RE.search(html)
    assert match is not None, "config script block missing from rendered index"
    raw = match.group(1)
    return raw, json.loads(raw)


def test_render_index_defaults() -> None:
    html = render_index(None)
    assert "__ROBOMP_CONFIG__" not in html
    _, config = _embedded_config(html)
    assert config == {
        "replayEnabled": False,
        "replayToken": "",
        "brandName": "roboomp",
        "forgeWebUrl": "https://github.com",
        "releaseSentinelEnabled": False,
    }


def test_render_index_custom_values() -> None:
    html = render_index(
        "tok-123",
        brand_name="Acme Bot",
        forge_web_url="https://git.example.com/",
        release_sentinel_enabled=True,
    )
    _, config = _embedded_config(html)
    assert config == {
        "replayEnabled": True,
        "replayToken": "tok-123",
        "brandName": "Acme Bot",
        "forgeWebUrl": "https://git.example.com",
        "releaseSentinelEnabled": True,
    }


def test_render_index_escapes_script_close() -> None:
    hostile = "</script><script>alert(1)</script>"
    html = render_index(hostile, brand_name=hostile)
    raw, config = _embedded_config(html)
    # The only `</script>` after the blob is the real closing tag; the payload
    # itself carries the escaped `<\/` form and still round-trips via JSON.
    assert "</" not in raw
    assert config["replayToken"] == hostile
    assert config["brandName"] == hostile
