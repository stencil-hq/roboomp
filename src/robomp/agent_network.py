"""The private addresses agents may connect to: their model gateway, unless robomp relays it, and nothing else.

The container entrypoint runs `python -m robomp.agent_network` and accepts each
`<network> <port>` line it prints before rejecting private addresses for the
slot users.
"""

from __future__ import annotations

import re
import socket
import sys
from collections.abc import Callable, Iterable
from ipaddress import IPv4Address, IPv4Network, IPv6Network, ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from robomp.config import get_settings
from robomp.gateway_relay import agent_url
from robomp.provision import resolve_agent_home
from robomp.repo_config import GatewayConfig

_ROUTES = Path("/proc/net/route")
_BASE_URL = re.compile(r"""^[\s-]*["']?baseUrl["']?\s*:\s*["']?([^"'\s#]+)""", re.MULTILINE)


def gateway_urls(agent_home: Path | None, gateway: GatewayConfig | None, *, relay_port: int) -> set[str]:
    """Every model endpoint agents are configured with: `models.yml` providers and the auth broker."""
    urls = set()
    if agent_home is not None:
        models_yml = agent_home / ".omp" / "agent" / "models.yml"
        if models_yml.is_file():
            urls.update(_BASE_URL.findall(models_yml.read_text(encoding="utf-8")))
    if gateway is not None and gateway.type == "omp-broker" and gateway.url is not None:
        # The relay's loopback address when it has a token, which needs no permission.
        urls.add(agent_url(gateway, gateway.url, relay_port))
    return urls


def connected_networks(routes: str) -> list[IPv4Network]:
    """The container's own networks, from the text of `/proc/net/route` (little-endian hex)."""
    networks = []
    for line in routes.splitlines()[1:]:
        _, destination, gateway, _, _, _, _, mask, *_ = line.split()
        if int(gateway, 16) == 0 and int(destination, 16) != 0:
            networks.append(IPv4Network((_address(destination), str(_address(mask)))))
    return networks


def _address(field: str) -> IPv4Address:
    return IPv4Address(int(field, 16).to_bytes(4, "little"))


def resolve(host: str) -> list[str]:
    """Addresses of `host`; none when it has no DNS entry (yet)."""
    try:
        return sorted({str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})
    except socket.gaierror:
        return []


def allowed_destinations(
    urls: Iterable[str], networks: Iterable[IPv4Network], *, lookup: Callable[[str], list[str]] = resolve
) -> set[tuple[IPv4Network | IPv6Network, int]]:
    """Private `(network, port)` pairs that reach `urls`; public endpoints need none.

    A gateway on one of the container's own `networks` is allowed by port on
    that whole network, because a recreated container gets another address. One
    that does not resolve is taken for such a container that is not up yet.
    """
    networks = list(networks)
    allowed: set[tuple[IPv4Network | IPv6Network, int]] = set()
    for url in urls:
        parts = urlsplit(url)
        if not parts.hostname:
            continue
        port = parts.port or (443 if parts.scheme == "https" else 80)
        addresses = [ip_address(address) for address in lookup(parts.hostname)]
        if not addresses:
            allowed.update((network, port) for network in networks)
        for address in addresses:
            if address.is_global or address.is_loopback:
                continue
            own = [network for network in networks if address in network]
            allowed.update((network, port) for network in own or [ip_network(address)])
    return allowed


def main() -> None:
    settings = get_settings()
    urls = gateway_urls(resolve_agent_home(settings), settings.gateway, relay_port=settings.gateway_relay_port)
    networks = connected_networks(_ROUTES.read_text(encoding="ascii"))
    for network, port in allowed_destinations(urls, networks):
        sys.stdout.write(f"{network} {port}\n")


if __name__ == "__main__":
    main()
