"""Keep the dashboard API reachable only from the dashboard's own pages.

The API is operator-level by design: a request can name agents, their commands and the
command allowlist, so being able to call it is being able to run a program as the user.
That is fine for the person sitting at the dashboard and wrong for any other web page
open in the same browser. Two checks close that gap without tokens:

- Origin: a state-changing HTTP request, or any WebSocket handshake, that carries an
  `Origin` header must come from the dashboard's own origin (or one the operator
  listed for CORS). Browsers attach `Origin` to every cross-site write and to every
  WebSocket handshake, and a page cannot forge it. Clients that send no `Origin`
  (curl, scripts) are not browsers being steered by a third party and pass through.
- Host: when the server is bound to loopback, the `Host` header must name loopback.
  This is what stops DNS rebinding, where a hostile domain is pointed at 127.0.0.1 so
  that its pages become "same origin" with the dashboard. On a wider bind the header
  must be an IP address, a loopback name, this machine's name, or a name the operator
  listed: rebinding needs a domain name the attacker controls, and none of those is.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    MutableMapping,
    Sequence,
    Tuple,
)
from urllib.parse import urlsplit

from freemad.types import StrEnum

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOOPBACK_HOSTS: FrozenSet[str] = frozenset({"127.0.0.1", "localhost", "::1"})
WEBSOCKET_POLICY_VIOLATION = 1008
ANY_HOST = "*"
MDNS_SUFFIX = ".local"


class ScopeType(StrEnum):
    HTTP = "http"
    WEBSOCKET = "websocket"


class SafeMethod(StrEnum):
    GET = "GET"
    HEAD = "HEAD"
    OPTIONS = "OPTIONS"


class GuardRejection(StrEnum):
    HOST = "host not allowed"
    ORIGIN = "cross-origin request refused"


_SAFE_METHODS: FrozenSet[str] = frozenset(m.value for m in SafeMethod)


def is_loopback_bind(host: str) -> bool:
    """True when a `--host` value binds the server to this machine only.

    Covers the usual names and any loopback address, e.g. `127.0.0.2` or the long
    form of `::1`, so those binds get the Host check too.
    """
    name = _hostname(host).rstrip(".")
    if name in LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def loopback_allowed_hosts(host: str) -> List[str]:
    """Host header names to accept when the server is bound to loopback `host`."""
    return sorted(LOOPBACK_HOSTS | {_hostname(host).rstrip(".")})


def _is_ip_literal(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def machine_host_names() -> FrozenSet[str]:
    """Names this machine is normally reached by: its hostname, short and mDNS forms."""
    name = socket.gethostname().strip().lower().rstrip(".")
    if not name:
        return frozenset()
    short = name.split(".", 1)[0]
    return frozenset({name, short, short + MDNS_SUFFIX})


@dataclass(frozen=True)
class HostPolicy:
    """Which `Host` header values the dashboard answers to.

    `allowed_hosts=None` means no Host check at all.
    """

    allowed_hosts: Tuple[str, ...] | None
    allow_ip_hosts: bool = False


def host_policy_for_bind(host: str, extra_hosts: Sequence[str] = ()) -> HostPolicy:
    """Host policy for a `--host` bind plus the operator's `--allowed-host` values.

    Loopback bind: loopback names only. Wider bind: any IP address, loopback names and
    this machine's own names. `extra_hosts` adds names; `*` among them turns the check off.
    """
    extra = {_hostname(h).rstrip(".") for h in extra_hosts if h.strip()}
    if ANY_HOST in extra:
        return HostPolicy(allowed_hosts=None)
    if is_loopback_bind(host):
        return HostPolicy(
            allowed_hosts=tuple(sorted(set(loopback_allowed_hosts(host)) | extra))
        )
    names = LOOPBACK_HOSTS | machine_host_names() | extra
    return HostPolicy(allowed_hosts=tuple(sorted(names)), allow_ip_hosts=True)


def _hostname(netloc: str) -> str:
    """Host part of a `Host` header or bind address, lowercased, without the port."""
    value = netloc.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    if value.count(":") > 1:  # bare IPv6 literal
        return value
    return value.rsplit(":", 1)[0] if ":" in value else value


def _normalize_origin(origin: str) -> str:
    return origin.strip().lower().rstrip("/")


class OriginGuard:
    """ASGI middleware applying the Host and Origin checks described above."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Iterable[str] | None = None,
        allow_ip_hosts: bool = False,
        allowed_origins: Iterable[str] | None = None,
        allow_any_origin: bool = False,
    ) -> None:
        self.app = app
        self.allowed_hosts: FrozenSet[str] | None = (
            frozenset(_hostname(h) for h in allowed_hosts)
            if allowed_hosts is not None
            else None
        )
        self.allow_ip_hosts = allow_ip_hosts
        self.allowed_origins: FrozenSet[str] = frozenset(
            _normalize_origin(o) for o in (allowed_origins or [])
        )
        self.allow_any_origin = allow_any_origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in (ScopeType.HTTP.value, ScopeType.WEBSOCKET.value):
            await self.app(scope, receive, send)
            return
        rejection = self._check(scope)
        if rejection is None:
            await self.app(scope, receive, send)
            return
        if scope_type == ScopeType.WEBSOCKET.value:
            # Closing before accept makes the server answer the handshake with 403.
            await send({"type": "websocket.close", "code": WEBSOCKET_POLICY_VIOLATION})
            return
        body = ('{"detail":"%s"}' % rejection.value).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _check(self, scope: Scope) -> GuardRejection | None:
        headers: Dict[str, str] = {}
        for raw_name, raw_value in scope.get("headers") or []:
            name = raw_name.decode("latin-1").lower()
            if name in ("host", "origin") and name not in headers:
                headers[name] = raw_value.decode("latin-1")
        host = headers.get("host", "")
        if not self._host_allowed(host):
            return GuardRejection.HOST
        origin = headers.get("origin")
        if origin is None:
            return None
        is_websocket = scope.get("type") == ScopeType.WEBSOCKET.value
        if not is_websocket and str(scope.get("method", "")).upper() in _SAFE_METHODS:
            return None
        if self.allow_any_origin:
            return None
        normalized = _normalize_origin(origin)
        if normalized in self.allowed_origins:
            return None
        # Same origin: the page was served by the host the request is addressed to.
        # Only host:port is compared, so a TLS-terminating proxy does not break it.
        origin_netloc = urlsplit(normalized).netloc
        if origin_netloc and host and origin_netloc == host.strip().lower():
            return None
        return GuardRejection.ORIGIN

    def _host_allowed(self, host: str) -> bool:
        if self.allowed_hosts is None:
            return True
        name = _hostname(host)
        if name in self.allowed_hosts:
            return True
        return self.allow_ip_hosts and _is_ip_literal(name)
