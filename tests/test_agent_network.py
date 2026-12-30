"""Which private addresses the entrypoint's firewall leaves open to agents."""

from __future__ import annotations

from ipaddress import ip_network
from pathlib import Path

import pytest

from robomp.agent_network import allowed_destinations, connected_networks, gateway_urls
from robomp.repo_config import GatewayConfig

# eth0 with the default route, a second network, and a route through a gateway.
ROUTES = """\
Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t01B0A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth0\t00B0A8C0\t00000000\t0001\t0\t0\t0\t00F0FFFF\t0\t0\t0
eth1\t0002D50A\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
eth1\t0000000A\t0102D50A\t0003\t0\t0\t0\t000000FF\t0\t0\t0
"""
DEFAULT, LLM = ip_network("192.168.176.0/20"), ip_network("10.213.2.0/24")


def test_connected_networks_skips_routed_ones() -> None:
    assert connected_networks(ROUTES) == [DEFAULT, LLM]


@pytest.mark.parametrize(
    ("url", "addresses", "expected"),
    [
        # A sibling container: its network, so it may come back with another address.
        ("http://auth-gateway:4000", ["10.213.2.2"], {(LLM, 4000)}),
        # The Docker host or a LAN machine: that address only.
        ("http://host.docker.internal:4000/v1", ["172.17.0.1"], {(ip_network("172.17.0.1/32"), 4000)}),
        ("https://gw.tailnet", ["100.80.16.92"], {(ip_network("100.80.16.92/32"), 443)}),
        ("http://gw.lan", ["fd00::5"], {(ip_network("fd00::5/128"), 80)}),
        # Not up yet: some container on one of our networks.
        ("http://auth-gateway:4000", [], {(DEFAULT, 4000), (LLM, 4000)}),
        ("https://api.anthropic.com", ["160.79.104.10"], set()),
        ("http://127.0.0.1:4000", ["127.0.0.1"], set()),
    ],
)
def test_allowed_destinations(url: str, addresses: list[str], expected: set[object]) -> None:
    assert allowed_destinations([url], [DEFAULT, LLM], lookup=lambda _host: addresses) == expected


def test_gateway_urls_reads_staged_models_and_the_broker(tmp_path: Path) -> None:
    agent = tmp_path / ".omp" / "agent"
    agent.mkdir(parents=True)
    (agent / "models.yml").write_text(
        'providers:\n  anthropic:\n    baseUrl: http://auth-gateway:4000 # llm\n  other:\n    "baseUrl": "https://gw.example/v1"\n',
        encoding="utf-8",
    )
    broker = GatewayConfig(type="omp-broker", url="http://broker:8765")
    assert gateway_urls(tmp_path, broker, relay_port=8082) == {
        "http://auth-gateway:4000",
        "https://gw.example/v1",
        "http://broker:8765",
    }
    assert gateway_urls(None, None, relay_port=8082) == set()


def test_a_relayed_gateway_is_closed_to_agents() -> None:
    broker = GatewayConfig(type="omp-broker", url="http://broker:8765", token_env="BROKER_TOKEN")
    urls = gateway_urls(None, broker, relay_port=8082)
    assert allowed_destinations(urls, [DEFAULT, LLM], lookup=lambda host: [host]) == set()
