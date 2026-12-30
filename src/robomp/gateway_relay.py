"""Loopback relay between agents and the model gateway, so agents never hold the gateway's token.

Whatever an agent process can read, code it runs can read too: a repository's
tests, build scripts and dependencies. So agents get a token of their own from
`agent_access`. It works only here, only for the calls in `_MODEL_CALLS` or
`_BROKER_CALLS`, and only until the run ends. `GatewayRelay` swaps it for the
real one and streams the answer back.

`[gateway]` without a `token_env` has nothing to hide, and agents talk to it directly.

An `omp-broker` gateway exists to hand providers' access tokens to agents. The
relay keeps the broker's own token from them, not those.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import socket
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit

import httpx
import uvicorn
import yaml
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from robomp.repo_config import GatewayConfig

if TYPE_CHECKING:
    from robomp.config import Settings

log = logging.getLogger(__name__)

RUN_TOKEN_PATTERN = r"rrt_[0-9a-f]{64}"
_RUN_TOKEN = re.compile(RUN_TOKEN_PATTERN.encode("ascii"))

# omp adjusts its requests to servers on the local network, which it recognizes
# by address, `127.0.0.1` included but not the rest of 127/8. Only Linux has the
# rest without setup.
_LOCAL_HOST = "127.0.0.1"
_REMOTE_HOST = "127.0.0.2" if sys.platform == "linux" else _LOCAL_HOST

# `METHOD path`, without the `/v1` some gateways and omp put in front. Nothing
# that manages a gateway may be listed: LiteLLM, for one, creates keys that
# outlive the run at `/key/generate`.
_MODEL_CALLS = re.compile(
    r"GET /(healthz|models|pi/models|model/info|model_group/info|v2/model/info)"
    # How omp recognizes a local inference server (vLLM, TabbyAPI, …) and its dialect.
    r"|GET /(|version|live|system/info|cluster/auth|\.well-known/serviceinfo)"
    r"|POST /(chat/completions|completions|responses|messages|messages/count_tokens|pi/stream|systemone"
    r"|embeddings|rerank|images|images/generations|images/edits|audio/speech|audio/transcriptions)"
)
# Reading credentials and reporting their use, not adding or disabling any.
_BROKER_CALLS = re.compile(
    r"GET /(healthz|snapshot|snapshot/stream|usage|usage/history)"
    r"|POST /(usage/observed|usage/stale|credential/[\w.-]+/(refresh|block))"
    r"|DELETE /credential/[\w.-]+/blocks?"
)

_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"host",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)

# Tokens of the runs in progress. Runs start and end in worker threads; adding
# to and discarding from a set are atomic.
_active_tokens: set[str] = set()


@contextmanager
def agent_access(settings: Settings) -> Iterator[dict[str, str]]:
    """Environment through which one agent process reaches the model gateway while the block runs."""
    gateway = settings.gateway
    if gateway is None:
        yield {}
        return
    env: dict[str, str] = {}
    is_broker = gateway.type == "omp-broker"
    if is_broker:
        assert gateway.url is not None
        env["OMP_AUTH_BROKER_URL"] = agent_url(gateway, gateway.url, settings.gateway_relay_port)
    if gateway.token_env is None or settings.gateway_token is None:
        yield env
        return
    token = f"rrt_{secrets.token_hex(32)}"
    env["OMP_AUTH_BROKER_TOKEN" if is_broker else gateway.token_env] = token
    _active_tokens.add(token)
    try:
        yield env
    finally:
        _active_tokens.discard(token)


def _is_local(host: str) -> bool:
    """Whether omp takes `host` for a server on the local network."""
    try:
        address = ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".local")
    return address.is_private or address.is_loopback


def _mount(parts: SplitResult) -> str:
    """Path the relay serves an upstream under; without credentials the URL may hold."""
    return f"/{parts.netloc.rpartition('@')[2]}{parts.path.rstrip('/')}"


def agent_url(gateway: GatewayConfig, url: str, port: int) -> str:
    """The address agents use for the gateway endpoint `url`: the relay's, if there is a token to keep from them.

    It keeps the upstream's host in the path, because omp recognizes vendors by
    finding their host name anywhere in the URL.
    """
    if gateway.token_env is None:
        return url
    parts = urlsplit(url)
    host = _LOCAL_HOST if _is_local(parts.hostname or "") else _REMOTE_HOST
    return f"http://{host}:{port}{_mount(parts)}"


def relay_models_file(gateway: GatewayConfig, port: int) -> tuple[str, tuple[str, ...]]:
    """An operator's `models.yml` with its token-bearing providers behind the relay, and the URLs it relays to.

    Raises `ValueError` when a provider uses the token without a `baseUrl`:
    omp would send the run's token to the vendor's default address.
    """
    assert gateway.models_file is not None
    text = gateway.models_file.read_text(encoding="utf-8")
    if gateway.token_env is None:
        return text, ()
    document = yaml.safe_load(text)
    providers = document.get("providers") if isinstance(document, dict) else None
    upstreams: list[str] = []
    for name, provider in (providers or {}).items():
        headers = provider.get("headers") or {}
        if not any(gateway.token_env in str(value) for value in (provider.get("apiKey"), *headers.values())):
            continue
        if not provider.get("baseUrl"):
            raise ValueError(
                f"{gateway.models_file}: provider {name!r} uses {gateway.token_env} and needs a baseUrl to relay it to"
            )
        for entry in (provider, *(provider.get("models") or ())):
            if entry.get("baseUrl"):
                upstreams.append(entry["baseUrl"])
                entry["baseUrl"] = agent_url(gateway, entry["baseUrl"], port)
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True), tuple(dict.fromkeys(upstreams))


class _Server(uvicorn.Server):
    """Leaves signals to the server it runs next to."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _Relayed(StreamingResponse):
    """The gateway's answer as it arrives. The upstream request ends with the agent's, finished or not."""

    def __init__(self, upstream: httpx.Response) -> None:
        super().__init__(upstream.aiter_raw(), status_code=upstream.status_code)
        self.raw_headers = [
            (name.lower(), value) for name, value in upstream.headers.raw if name.lower() not in _HOP_BY_HOP
        ]
        self._upstream = upstream

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream.aclose()


class GatewayRelay:
    """ASGI app that forwards the model calls of running agents, and the loopback server for it."""

    def __init__(
        self, gateway: GatewayConfig, token: str, *, port: int, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._token = token.encode("utf-8")
        self._port = port
        self._calls = _BROKER_CALLS if gateway.type == "omp-broker" else _MODEL_CALLS
        self._headers = {
            name.lower().encode("latin-1"): value.encode("utf-8") for name, value in gateway.headers.items()
        }
        urls = relay_models_file(gateway, port)[1] if gateway.url is None else (gateway.url,)
        # Longest first: one upstream's path may continue another's.
        self._upstreams = sorted(
            {(_mount(urlsplit(root)), root) for root in (url.rstrip("/").removesuffix("/v1") for url in urls)},
            key=lambda upstream: len(upstream[0]),
            reverse=True,
        )
        # A model may think for minutes between two bytes; omp has its own timeouts.
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(None, connect=30.0),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=32),
        )
        self._server: _Server | None = None
        self._serving: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Listen on loopback; raises `OSError` when the port is taken."""
        sockets = [socket.create_server((host, self._port)) for host in sorted({_LOCAL_HOST, _REMOTE_HOST})]
        config = uvicorn.Config(
            self,
            lifespan="off",
            log_config=None,
            access_log=False,
            server_header=False,
            date_header=False,
            timeout_keep_alive=300,
            timeout_graceful_shutdown=1,
        )
        self._server = _Server(config)
        self._serving = asyncio.create_task(self._server.serve(sockets=sockets), name="gateway-relay")

    async def stop(self) -> None:
        """Stop serving; call it once no agent runs anymore."""
        if self._server is not None and self._serving is not None:
            self._server.should_exit = True
            await self._serving
        await self._client.aclose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            # The gateway's tunnel, which omp tries first; it then sends plain requests.
            await receive()
            await send({"type": "websocket.close"})
            return
        response = await self._answer(Request(scope, receive))
        await response(scope, receive, send)

    async def _answer(self, request: Request) -> Response:
        headers = self._upstream_headers(request.headers.raw)
        if headers is None:
            return _error(401, "no token of a running task")
        url = self._upstream_url(request.method, request.scope["path"])
        if url is None:
            log.warning(
                "gateway relay refused a call",
                extra={"method": request.method, "path": request.scope["path"][:200]},
            )
            return _error(404, "robomp does not relay this call")
        if request.url.query:
            url = f"{url}?{request.url.query}"
        body: Any = request.stream() if request.method == "POST" else None
        try:
            # Not `build_request`, which adds the client's own default headers.
            upstream = await self._client.send(
                httpx.Request(request.method, url, headers=headers, content=body), stream=True
            )
        except httpx.HTTPError as exc:
            log.warning("model gateway unreachable", extra={"err": f"{type(exc).__name__}: {exc}"})
            return _error(502, f"model gateway unreachable: {type(exc).__name__}")
        except ClientDisconnect:
            return Response(status_code=499)
        return _Relayed(upstream)

    def _upstream_headers(self, incoming: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]] | None:
        """The request's headers with the gateway's token for the run's; None unless they hold a valid one."""
        admitted = False
        headers = list(self._headers.items())
        for name, value in incoming:
            tokens = _RUN_TOKEN.findall(value)
            if any(token.decode("ascii") not in _active_tokens for token in tokens):
                return None
            admitted = admitted or bool(tokens)
            if name in _HOP_BY_HOP or name in self._headers:
                continue
            headers.append((name, _RUN_TOKEN.sub(lambda _: self._token, value)))
        return headers if admitted else None

    def _upstream_url(self, method: str, path: str) -> str | None:
        for mount, root in self._upstreams:
            if path.startswith(f"{mount}/"):
                call = path.removeprefix(mount)
                allowed = self._calls.fullmatch(f"{method} {call.removeprefix('/v1')}")
                return f"{root}{call}" if allowed else None
        return None


def _error(status: int, message: str) -> JSONResponse:
    """An error in the shape OpenAI and Anthropic clients both read."""
    return JSONResponse({"error": {"type": "gateway_relay", "message": message}}, status_code=status)


__all__ = ["RUN_TOKEN_PATTERN", "GatewayRelay", "agent_access", "agent_url", "relay_models_file"]
