"""What the redactor recognizes, and which settings feed it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from robomp.config import load_settings, reset_settings_cache
from robomp.redaction import Redactor


@pytest.mark.parametrize("ensure_ascii", [True, False])
@pytest.mark.parametrize("depth", [0, 1, 2, 3])
def test_a_secret_is_found_however_often_it_was_json_encoded(depth: int, ensure_ascii: bool) -> None:
    secret = 'https://x.test/a"b\\c&é🔑/end'
    text = f"before {secret} after"
    for _ in range(depth):
        text = json.dumps(text, ensure_ascii=ensure_ascii)
    clean = Redactor({"ROBOMP_INTAKE_URL": secret}).text(text)
    for _ in range(depth):
        clean = json.loads(clean)
    assert clean == "before <redacted:ROBOMP_INTAKE_URL> after"


def test_slashes_escaped_by_other_encoders_are_matched() -> None:
    redactor = Redactor({"ROBOMP_INTAKE_URL": "https://x.test/v1&k"})
    assert redactor.text(r'"https:\/\/x.test\/v1\u0026k"') == '"<redacted:ROBOMP_INTAKE_URL>"'


def test_short_values_are_left_alone() -> None:
    redactor = Redactor({"GITHUB_WEBHOOK_SECRET": "seven77", "ROBOMP_REPLAY_TOKEN": "eight888"})
    assert redactor.text("seven77 eight888") == "seven77 <redacted:ROBOMP_REPLAY_TOKEN>"


def test_a_secret_that_contains_another_goes_as_a_whole() -> None:
    redactor = Redactor({"ROBOMP_REPLAY_TOKEN": "abcdefgh", "ROBOMP_INTAKE_TOKEN": "abcdefgh-ijkl"})
    assert redactor.text("abcdefgh-ijkl abcdefgh") == "<redacted:ROBOMP_INTAKE_TOKEN> <redacted:ROBOMP_REPLAY_TOKEN>"


@pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"])
def test_forge_tokens_robomp_does_not_hold_are_recognized(prefix: str) -> None:
    token = prefix + "A1b2C3d4E5" * 4
    # In JSON text an escape can come right before the token.
    assert Redactor().text(rf"x\n{token}\n") == r"x\n<redacted:forge token>\n"
    assert Redactor().text(f"{prefix}short") == f"{prefix}short"


def test_forge_tokens_that_carry_a_jwt_are_hidden_whole() -> None:
    token = "ghs_12345_eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9.c2ln-bmF0_dXJl"
    assert Redactor().text(f"token {token}, done") == "token <redacted:forge token>, done"


def test_run_tokens_are_recognized() -> None:
    token = "rrt_" + "0123456789abcdef" * 4
    assert Redactor().text(f"Bearer {token}.") == "Bearer <redacted:run token>."


def test_every_secret_setting_is_redacted_under_its_own_name(
    env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "robomp.toml"
    manifest.write_text(
        '[gateway]\ntype = "openai-compat"\nurl = "http://gateway.test:4000"\ntoken_env = "MY_GATEWAY_TOKEN"\n'
        '[repos."octo/widget".intake]\nurl_env = "WIDGET_URL"\ntoken_env = "WIDGET_TOKEN"\n',
        encoding="utf-8",
    )
    secrets = {
        "GITHUB_WEBHOOK_SECRET": "webhook-secret-value",
        "ROBOMP_REPLAY_TOKEN": "replay-token-value",
        "ROBOMP_GH_PROXY_HMAC_KEY": "proxy-hmac-key-value",
        "MY_GATEWAY_TOKEN": "gateway-token-value",
        "WIDGET_URL": "https://intake.test/v1/widget",
        "WIDGET_TOKEN": "intake-token-value",
        "ROBOMP_INTAKE_PUSH_TOKEN": "push-token-value-0123456789abcdef",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    redactor = Redactor(load_settings(manifest).secret_values())
    for name, value in secrets.items():
        assert redactor.text(f"<{value}>") == f"<<redacted:{name}>>"


def test_the_forge_token_is_redacted_in_direct_mode(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROBOMP_GH_PROXY_URL", "")
    monkeypatch.setenv("ROBOMP_GH_PROXY_HMAC_KEY", "")
    monkeypatch.setenv("GITHUB_TOKEN", "a-forgejo-token")
    reset_settings_cache()
    assert Redactor(load_settings().secret_values()).text("a-forgejo-token") == "<redacted:GITHUB_TOKEN>"
