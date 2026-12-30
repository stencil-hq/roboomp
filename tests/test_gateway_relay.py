"""Agents reach the model gateway through the relay, with a token that is worth nothing elsewhere."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
import pytest
from pydantic import SecretStr

from robomp.config import Settings, load_settings
from robomp.gateway_relay import GatewayRelay, agent_access
from robomp.git_ops import drop_secret_env
from robomp.host_tools import ToolBindings, _repo_command_env
from robomp.repo_config import GatewayConfig, RepoProfile

_SECRET = "the-gateway-token"
_GATEWAY = GatewayConfig(
    type="openai-compat", url="https://gw.example/api/v1", token_env="GW_TOKEN", headers={"X-Team": "infra"}
)
_BROKER = GatewayConfig(type="omp-broker", url="https://broker.example", token_env="BROKER_TOKEN")


def _settings(gateway: GatewayConfig | None, *, token: str | None = _SECRET, port: int = 8082) -> Settings:
    held = SecretStr(token) if token is not None else None
    return cast(Settings, SimpleNamespace(gateway=gateway, gateway_token=held, gateway_relay_port=port))


class _Gateway:
    """Records what the relay sends on."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        # An unread stream, as from a real transport.
        self._answer = answer or (lambda _request: httpx.Response(200, stream=httpx.ByteStream(b'{"ok": true}')))

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.requests.append(request)
        return self._answer(request)


def _client(upstream: _Gateway, gateway: GatewayConfig = _GATEWAY) -> httpx.AsyncClient:
    relay = GatewayRelay(gateway, _SECRET, port=8082, transport=httpx.MockTransport(upstream))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=relay), base_url="http://127.0.0.1:8082")


async def test_swaps_the_run_token_for_the_gateways() -> None:
    upstream = _Gateway()
    with agent_access(_settings(_GATEWAY)) as env:
        token = env["GW_TOKEN"]
        assert _SECRET not in str(env)
        async with _client(upstream) as client:
            response = await client.post(
                "/gw.example/api/v1/chat/completions?beta=1",
                headers={"Authorization": f"Bearer {token}", "x-api-key": token, "X-Team": "forged", "X-Other": "kept"},
                content=b'{"model": "m"}',
            )
    assert response.json() == {"ok": True}
    (request,) = upstream.requests
    assert str(request.url) == "https://gw.example/api/v1/chat/completions?beta=1"
    assert request.headers["authorization"] == f"Bearer {_SECRET}"
    assert request.headers["x-api-key"] == _SECRET
    assert request.headers["x-team"] == "infra"
    assert request.headers["x-other"] == "kept"
    assert request.headers["host"] == "gw.example"
    assert request.content == b'{"model": "m"}'


async def test_refuses_calls_without_the_token_of_a_running_task() -> None:
    upstream = _Gateway()
    with agent_access(_settings(_GATEWAY)) as env:
        ended = env["GW_TOKEN"]
    async with _client(upstream) as client:
        for headers in (
            {},
            {"Authorization": "Bearer GW_TOKEN"},
            {"Authorization": f"Bearer {ended}"},
            {"Authorization": f"Bearer rrt_{'0' * 64}"},
        ):
            assert (await client.get("/gw.example/api/v1/models", headers=headers)).status_code == 401
    assert upstream.requests == []


async def test_one_run_ending_leaves_the_others_their_access() -> None:
    upstream = _Gateway()
    settings = _settings(_GATEWAY)
    async with _client(upstream) as client:
        with agent_access(settings) as first:
            with agent_access(settings) as second:
                assert first["GW_TOKEN"] != second["GW_TOKEN"]
            headers = {"Authorization": f"Bearer {first['GW_TOKEN']}"}
            assert (await client.get("/gw.example/api/v1/models", headers=headers)).status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "reached"),
    [
        ("GET", "/gw.example/api/v1/models", "/api/v1/models"),
        # omp drops the `/v1` for LiteLLM's model list.
        ("GET", "/gw.example/api/model/info", "/api/model/info"),
        ("GET", "/gw.example/api/v2/model/info", "/api/v2/model/info"),
        ("POST", "/gw.example/api/v1/messages", "/api/v1/messages"),
        ("GET", "/gw.example/api/version", "/api/version"),
        ("POST", "/gw.example/api/version", None),
        ("POST", "/gw.example/api/key/generate", None),
        ("GET", "/gw.example/api/v1/key/info", None),
        ("GET", "/gw.example/api/v1/chat/completions", None),
        ("DELETE", "/gw.example/api/v1/models", None),
        ("POST", "/gw.example/api/v1/messages/../../key/generate", None),
        ("POST", "/gw.example/api/v1/messages%2F..%2F..%2Fkey%2Fgenerate", None),
        ("GET", "/gw.example.evil/api/v1/models", None),
        ("GET", "/other.example/api/v1/models", None),
        ("GET", "/gw.example/v1/models", None),
        ("GET", "/", None),
    ],
)
async def test_relays_model_calls_only(method: str, path: str, reached: str | None) -> None:
    upstream = _Gateway()
    with agent_access(_settings(_GATEWAY)) as env:
        async with _client(upstream) as client:
            response = await client.request(method, path, headers={"Authorization": f"Bearer {env['GW_TOKEN']}"})
    assert response.status_code == (404 if reached is None else 200)
    assert [request.url.path for request in upstream.requests] == ([] if reached is None else [reached])


@pytest.mark.parametrize(
    ("method", "call", "status"),
    [
        ("GET", "/v1/snapshot", 200),
        ("POST", "/v1/credential/42/refresh", 200),
        ("DELETE", "/v1/credential/42/blocks", 200),
        ("POST", "/v1/credential", 404),
        ("POST", "/v1/credential/42/disable", 404),
        ("GET", "/v1/credentials/disabled", 404),
        ("POST", "/v1/messages", 404),
    ],
)
async def test_broker_lends_credentials_but_takes_none(method: str, call: str, status: int) -> None:
    upstream = _Gateway()
    with agent_access(_settings(_BROKER)) as env:
        path = httpx.URL(env["OMP_AUTH_BROKER_URL"]).path + call
        headers = {"Authorization": f"Bearer {env['OMP_AUTH_BROKER_TOKEN']}"}
        async with _client(upstream, _BROKER) as client:
            assert (await client.request(method, path, headers=headers)).status_code == status
    assert "BROKER_TOKEN" not in env


async def test_reports_an_unreachable_gateway() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {_SECRET}", request=request)

    with agent_access(_settings(_GATEWAY)) as env:
        async with _client(_Gateway(refuse)) as client:
            response = await client.get(
                "/gw.example/api/v1/models", headers={"Authorization": f"Bearer {env['GW_TOKEN']}"}
            )
    assert response.status_code == 502
    assert _SECRET not in response.text


def test_a_gateway_without_a_token_is_used_directly() -> None:
    with agent_access(_settings(GatewayConfig(type="omp-broker", url="https://broker.example"), token=None)) as env:
        assert env == {"OMP_AUTH_BROKER_URL": "https://broker.example"}
    with agent_access(_settings(GatewayConfig(type="omp-gateway", url="https://gw.example"), token=None)) as env:
        assert env == {}
    with agent_access(_settings(None, token=None)) as env:
        assert env == {}


async def test_streams_answers_as_they_arrive_and_hangs_up_with_the_agent() -> None:
    """Over real sockets: the first event gets through while the second is not there yet."""
    hung_up = asyncio.Event()

    class _Events(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data: one\n\n"
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            hung_up.set()

    upstream = _Gateway(
        lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Events())
    )
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    relay = GatewayRelay(_GATEWAY, _SECRET, port=port, transport=httpx.MockTransport(upstream))
    await relay.start()
    try:
        with agent_access(_settings(_GATEWAY, port=port)) as env:
            async with (
                httpx.AsyncClient(timeout=5) as client,
                client.stream(
                    "POST",
                    f"http://127.0.0.1:{port}/gw.example/api/v1/chat/completions",
                    headers={"Authorization": f"Bearer {env['GW_TOKEN']}"},
                    json={"stream": True},
                ) as response,
            ):
                assert response.headers["content-type"] == "text/event-stream"
                assert await anext(response.aiter_raw()) == b"data: one\n\n"
                assert not hung_up.is_set()
            await asyncio.wait_for(hung_up.wait(), 5)
    finally:
        await asyncio.wait_for(relay.stop(), 5)


async def test_refuses_the_tunnel_so_that_omp_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    upstream = _Gateway()
    relay = GatewayRelay(_GATEWAY, _SECRET, port=port, transport=httpx.MockTransport(upstream))
    await relay.start()
    try:
        with agent_access(_settings(_GATEWAY, port=port)) as env:
            headers = {
                "Authorization": f"Bearer {env['GW_TOKEN']}",
                "Connection": "Upgrade",
                "Upgrade": "websocket",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            }
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(f"http://127.0.0.1:{port}/gw.example/api/v1/tunnel", headers=headers)
    finally:
        await asyncio.wait_for(relay.stop(), 5)
    assert response.status_code == 403
    assert upstream.requests == []
    # Every model call of every agent may try it.
    assert [record for record in caplog.records if record.levelname != "INFO"] == []


def test_repo_commands_get_no_model_credentials(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GW_TOKEN", _SECRET)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "provider-key")
    monkeypatch.setenv("UNRELATED", "kept")
    config = tmp_path / "robomp.toml"
    config.write_text(
        '[gateway]\ntype = "omp-gateway"\nurl = "https://gw.example"\ntoken_env = "GW_TOKEN"\n', encoding="utf-8"
    )
    settings = load_settings(config)
    root = tmp_path / "ws"
    (root / "repo").mkdir(parents=True)
    bindings = cast(
        ToolBindings,
        SimpleNamespace(
            code_lease=None,
            settings=settings,
            workspace=SimpleNamespace(root=root, repo_dir=root / "repo"),
            slot_uid=None,
            repo_profile=RepoProfile(),
            author_name="bot",
            author_email="bot@example.com",
        ),
    )
    commands = _repo_command_env(bindings)
    assert not {_SECRET, "provider-key"} & set(commands.values())
    assert commands["UNRELATED"] == "kept"

    # `serve` clears its own environment too, and the relay still has the token.
    drop_secret_env()
    assert settings.gateway_token is not None and settings.gateway_token.get_secret_value() == _SECRET
