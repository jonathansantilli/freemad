"""The dashboard API must answer its own pages and nobody else's.

A request to `/api/live-runs` or `/api/tasks` can name agents, their commands and the
command allowlist, so reaching the API is running a program as the user. These tests pin
the two checks that keep another web page in the same browser from reaching it: the
Origin check (cross-site writes and WebSocket handshakes) and the Host check (DNS
rebinding). The cross-site cases returned 200 and started a run before the guard existed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from freemad.dashboard.app import DashboardConfig, create_app
from freemad.dashboard.origin_guard import (
    LOOPBACK_HOSTS,
    HostPolicy,
    host_policy_for_bind,
    machine_host_names,
    is_loopback_bind,
    loopback_allowed_hosts,
)

EVIL_ORIGIN = "https://evil.example"
# A config the loader rejects, so a request that gets past the guard never starts a run:
# the route answers 400. The guard answers 403 before the route is reached.
BAD_OVERRIDES: Dict[str, object] = {"deadlines": {"min_agents": 99}}


def _client(
    tmp_path: Path,
    *,
    base_url: str = "http://testserver",
    allowed_hosts: List[str] | None = None,
    allow_ip_hosts: bool = False,
    enable_cors: bool = False,
    cors_origins: List[str] | None = None,
) -> TestClient:
    cfg = DashboardConfig(
        transcripts_dir=str(tmp_path / "transcripts"),
        task_store_path=tmp_path / "tasks.db",
        task_artifacts_dir=tmp_path / "artifacts",
        evolve_store_path=tmp_path / "evolve.db",
        override_path=tmp_path / "override.yaml",
        allowed_hosts=allowed_hosts,
        allow_ip_hosts=allow_ip_hosts,
        enable_cors=enable_cors,
        cors_origins=cors_origins,
    )
    return TestClient(create_app(cfg), base_url=base_url)


def _post_live_run(client: TestClient, headers: Dict[str, str]):
    return client.post(
        "/api/live-runs",
        content=json.dumps({"requirement": "x", "overrides": BAD_OVERRIDES}),
        headers=headers,
    )


def test_baseline_request_reaches_the_route(tmp_path: Path) -> None:
    """Without an Origin header (curl, scripts) the guard stays out of the way."""
    resp = _post_live_run(_client(tmp_path), {"content-type": "application/json"})
    assert resp.status_code == 400
    assert "config error" in resp.json()["detail"]


@pytest.mark.parametrize("content_type", ["text/plain", "application/json"])
def test_cross_site_post_is_refused(tmp_path: Path, content_type: str) -> None:
    """`text/plain` is the form a hostile page can send with no CORS preflight."""
    resp = _post_live_run(
        _client(tmp_path), {"content-type": content_type, "origin": EVIL_ORIGIN}
    )
    assert resp.status_code == 403
    assert resp.json() == {"detail": "cross-origin request refused"}


@pytest.mark.parametrize(
    "origin",
    [
        "null",  # sandboxed iframe, file:// page
        "http://testserver:9999",  # same host, other port: another local app
        "http://testserver.evil.example",  # host as a prefix of a hostile name
        "http://evil.example/testserver",
    ],
)
def test_near_miss_origins_are_refused(tmp_path: Path, origin: str) -> None:
    resp = _post_live_run(_client(tmp_path), {"origin": origin})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/tasks"),
        ("POST", "/api/config/override"),
        ("DELETE", "/api/runs/transcript-20240101-000000.json"),
    ],
)
def test_every_write_route_is_guarded(tmp_path: Path, method: str, path: str) -> None:
    resp = _client(tmp_path).request(method, path, headers={"origin": EVIL_ORIGIN})
    assert resp.status_code == 403


def test_cross_site_post_does_not_touch_the_override_file(tmp_path: Path) -> None:
    client = _client(tmp_path)
    before = (tmp_path / "override.yaml").read_text(encoding="utf-8")
    resp = client.post(
        "/api/config/override",
        content=json.dumps({"yaml": "agents: []\n"}),
        headers={"content-type": "text/plain", "origin": EVIL_ORIGIN},
    )
    assert resp.status_code == 403
    assert (tmp_path / "override.yaml").read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "origin", ["http://testserver", "https://testserver", "HTTP://TestServer/"]
)
def test_same_origin_post_is_allowed(tmp_path: Path, origin: str) -> None:
    """The dashboard's own pages; https covers a TLS-terminating proxy in front."""
    resp = _post_live_run(_client(tmp_path), {"origin": origin})
    assert resp.status_code == 400


def test_same_origin_with_port_is_allowed(tmp_path: Path) -> None:
    client = _client(tmp_path, base_url="http://127.0.0.1:8000")
    assert (
        _post_live_run(client, {"origin": "http://127.0.0.1:8000"}).status_code == 400
    )
    assert (
        _post_live_run(client, {"origin": "http://127.0.0.1:8001"}).status_code == 403
    )


def test_cross_site_get_is_not_blocked(tmp_path: Path) -> None:
    """Reads stay as they were: the browser's same-origin policy already hides them."""
    resp = _client(tmp_path).get("/api/runs", headers={"origin": EVIL_ORIGIN})
    assert resp.status_code == 200


def test_cors_listed_origin_is_allowed(tmp_path: Path) -> None:
    client = _client(tmp_path, enable_cors=True, cors_origins=["https://ui.example"])
    assert _post_live_run(client, {"origin": "https://ui.example"}).status_code == 400
    assert _post_live_run(client, {"origin": EVIL_ORIGIN}).status_code == 403


@pytest.mark.parametrize("cors_origins", [None, ["*"]])
def test_cors_wildcard_keeps_accepting_any_origin(
    tmp_path: Path, cors_origins: List[str] | None
) -> None:
    """An operator who opened CORS to everyone keeps what they configured."""
    client = _client(tmp_path, enable_cors=True, cors_origins=cors_origins)
    assert _post_live_run(client, {"origin": EVIL_ORIGIN}).status_code == 400


def test_cors_origins_are_ignored_while_cors_is_off(tmp_path: Path) -> None:
    client = _client(tmp_path, cors_origins=["https://ui.example"])
    assert _post_live_run(client, {"origin": "https://ui.example"}).status_code == 403


def test_websocket_from_another_site_is_refused(tmp_path: Path) -> None:
    """Refused at the handshake: the connection is never opened."""
    client = _client(tmp_path)
    opened = False
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect(
            "/ws/live-runs/unknown", headers={"origin": EVIL_ORIGIN}
        ):
            opened = True
    assert not opened
    assert excinfo.value.code == 1008


def test_websocket_from_the_dashboard_is_accepted(tmp_path: Path) -> None:
    """Reaches the route, which opens the connection and then closes an unknown run."""
    client = _client(tmp_path)
    opened = False
    with client.websocket_connect(
        "/ws/live-runs/unknown", headers={"origin": "http://testserver"}
    ) as ws:
        opened = True
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert opened


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8000", "localhost:8000", "LOCALHOST:8000", "[::1]:8000", "localhost"],
)
def test_loopback_host_headers_are_accepted(tmp_path: Path, host: str) -> None:
    client = _client(tmp_path, allowed_hosts=sorted(LOOPBACK_HOSTS))
    assert client.get("/api/runs", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "rebind.evil.example:8000",
        "localhost.evil.example",
        "127.0.0.1.evil.example:8000",
        "",
    ],
)
def test_dns_rebinding_host_is_refused_even_for_reads(
    tmp_path: Path, host: str
) -> None:
    """A hostile name pointed at 127.0.0.1 is 'same origin' to the browser; Host tells."""
    client = _client(tmp_path, allowed_hosts=sorted(LOOPBACK_HOSTS))
    resp = client.get("/api/runs", headers={"host": host})
    assert resp.status_code == 403
    assert resp.json() == {"detail": "host not allowed"}


def test_rebinding_post_with_matching_origin_is_refused(tmp_path: Path) -> None:
    """The case the Origin check alone cannot see: Origin and Host agree, both hostile."""
    client = _client(tmp_path, allowed_hosts=sorted(LOOPBACK_HOSTS))
    resp = _post_live_run(
        client,
        {
            "host": "rebind.evil.example:8000",
            "origin": "http://rebind.evil.example:8000",
        },
    )
    assert resp.status_code == 403


def test_host_is_unrestricted_unless_configured(tmp_path: Path) -> None:
    resp = _client(tmp_path).get("/api/runs", headers={"host": "anything.example"})
    assert resp.status_code == 200


@pytest.mark.parametrize(
    ("bind", "expected"),
    [
        ("127.0.0.1", True),
        ("localhost", True),
        ("::1", True),
        ("[::1]", True),
        ("127.0.0.2", True),
        ("0:0:0:0:0:0:0:1", True),
        ("localhost.", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.10", False),
        ("dashboard.internal", False),
    ],
)
def test_is_loopback_bind(bind: str, expected: bool) -> None:
    assert is_loopback_bind(bind) is expected


def test_loopback_allowed_hosts_adds_the_bind_address() -> None:
    assert loopback_allowed_hosts("127.0.0.1") == sorted(LOOPBACK_HOSTS)
    assert loopback_allowed_hosts("127.0.0.2") == sorted(LOOPBACK_HOSTS | {"127.0.0.2"})


def test_other_loopback_bind_accepts_its_own_address_and_refuses_rebinding(
    tmp_path: Path,
) -> None:
    hosts = loopback_allowed_hosts("127.0.0.2")
    own = _client(tmp_path, base_url="http://127.0.0.2:8000", allowed_hosts=hosts)
    assert own.get("/api/runs").status_code != 403
    rebound = _client(
        tmp_path, base_url="http://evil.example:8000", allowed_hosts=hosts
    )
    assert rebound.get("/api/runs").status_code == 403


def _network_client(
    tmp_path: Path, base_url: str, extra: List[str] | None = None
) -> TestClient:
    policy = host_policy_for_bind("0.0.0.0", extra or [])
    assert policy.allowed_hosts is not None
    return _client(
        tmp_path,
        base_url=base_url,
        allowed_hosts=list(policy.allowed_hosts),
        allow_ip_hosts=policy.allow_ip_hosts,
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "http://192.168.1.10:8000",
        "http://10.0.0.5",
        "http://127.0.0.1:8000",
        "http://localhost:8000",
    ],
)
def test_network_bind_answers_to_addresses_and_loopback_names(
    tmp_path: Path, base_url: str
) -> None:
    assert _network_client(tmp_path, base_url).get("/api/runs").status_code == 200


def test_network_bind_answers_to_an_ipv6_address(tmp_path: Path) -> None:
    client = _network_client(tmp_path, "http://192.168.1.10:8000")
    resp = client.get("/api/runs", headers={"Host": "[fe80::1]:8000"})
    assert resp.status_code == 200


def test_network_bind_answers_to_the_machine_name(tmp_path: Path) -> None:
    for name in machine_host_names():
        client = _network_client(tmp_path, f"http://{name}:8000")
        assert client.get("/api/runs").status_code == 200


@pytest.mark.parametrize(
    "base_url",
    [
        "http://evil.example:8000",
        "http://192.168.1.10.evil.example",
        "http://1e100.net",
    ],
)
def test_network_bind_refuses_a_rebound_name(tmp_path: Path, base_url: str) -> None:
    client = _network_client(tmp_path, base_url)
    assert client.get("/api/runs").status_code == 403
    origin = base_url
    resp = _post_live_run(client, {"Origin": origin, "Content-Type": "text/plain"})
    assert resp.status_code == 403


def test_allowed_host_flag_adds_a_name(tmp_path: Path) -> None:
    client = _network_client(
        tmp_path, "http://dash.internal:8000", extra=["dash.internal"]
    )
    assert client.get("/api/runs").status_code == 200
    other = _network_client(tmp_path, "http://other.internal", extra=["dash.internal"])
    assert other.get("/api/runs").status_code == 403


def test_host_policy_for_bind() -> None:
    assert host_policy_for_bind("127.0.0.1") == HostPolicy(
        allowed_hosts=tuple(sorted(LOOPBACK_HOSTS))
    )
    wide = host_policy_for_bind("0.0.0.0")
    assert wide.allow_ip_hosts is True
    assert wide.allowed_hosts is not None
    assert LOOPBACK_HOSTS <= set(wide.allowed_hosts)
    assert "proxy.internal" in (
        host_policy_for_bind("127.0.0.1", ["Proxy.Internal"]).allowed_hosts or ()
    )
    assert host_policy_for_bind("0.0.0.0", ["*"]) == HostPolicy(allowed_hosts=None)
    assert host_policy_for_bind("127.0.0.1", ["*"]) == HostPolicy(allowed_hosts=None)


def test_loopback_bind_does_not_accept_arbitrary_addresses(tmp_path: Path) -> None:
    policy = host_policy_for_bind("127.0.0.1")
    client = _client(
        tmp_path,
        base_url="http://192.168.1.10:8000",
        allowed_hosts=list(policy.allowed_hosts or ()),
        allow_ip_hosts=policy.allow_ip_hosts,
    )
    assert client.get("/api/runs").status_code == 403
