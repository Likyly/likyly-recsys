"""The only way a connector reaches the network: an address a workspace typed (a CSV's URL, a REST
API, a WooCommerce or Magento store, a Shopify domain) is fetched from inside LIKYLY's own network,
so it must never lead to something only that network can see - the droplet's metadata service
(169.254.169.254), a Docker service (typesense, langfuse, the gateway's admin API, the API's own
metrics), a database, the host's published ports.

Two checks, both needed:
- before each request, and again on every redirect (followed here, never by `requests`): http or
  https only, ports 80 and 443 only, no user:password@ in the address, and a host whose every DNS
  address is public;
- after the connection is open, the address actually connected to must be public too - so a name
  that resolves to a public address for the check and to a private one a moment later (DNS
  rebinding) is still refused.

LIKYLY_ALLOW_PRIVATE_SOURCE_URLS=1 lifts both, for local development against a sandbox store on
localhost (likyly-cms-sandboxes) - never in production.
"""
import ipaddress
import os
import socket
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from .base import ConnectorError

MAX_REDIRECTS = 5
ALLOWED_PORTS = (80, 443)


class UnsafeUrlError(ConnectorError):
    """An address that doesn't lead to a public website. A ConnectorError, so the /test and
    /preview routes and the sync engine show it as a clear message; not a RequestException, so
    network_retry never retries it."""


def private_allowed() -> bool:
    return os.environ.get("LIKYLY_ALLOW_PRIVATE_SOURCE_URLS", "").strip() == "1"


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url(url: str) -> None:
    """Raises UnsafeUrlError unless `url` may be fetched (see the module docstring)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise UnsafeUrlError(f"Only http:// and https:// addresses can be fetched: {url!r}")
    if parts.username or parts.password:
        raise UnsafeUrlError("Put credentials in the source's credentials, not in its address (user:password@)")
    if private_allowed():
        return
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise UnsafeUrlError(f"Invalid port in {url!r}")
    if port not in ALLOWED_PORTS:
        raise UnsafeUrlError(f"Only standard web ports (80, 443) can be fetched, not {port}")
    try:
        infos = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeUrlError(f"{parts.hostname} can't be found: check the address")
    addresses = {info[4][0] for info in infos}
    if not addresses or not all(is_public_address(a) for a in addresses):
        raise UnsafeUrlError(f"{parts.hostname} doesn't lead to a public website")


def _check_peer(sock: socket.socket) -> None:
    if private_allowed():
        return
    try:
        peer = sock.getpeername()[0]
    except OSError:
        return  # not connected: the request fails on its own
    if not is_public_address(peer):
        sock.close()
        raise UnsafeUrlError("This address doesn't lead to a public website")


class _CheckedHTTPConnection(HTTPConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _CheckedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        sock = super()._new_conn()
        _check_peer(sock)
        return sock


class _CheckedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _CheckedHTTPConnection


class _CheckedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _CheckedHTTPSConnection


class _CheckedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _CheckedHTTPPool, "https": _CheckedHTTPSPool}


def _session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no proxy from the environment: the peer checked must be the site itself
    adapter = _CheckedAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def request(method: str, url: str, *, headers: Optional[dict] = None, auth: Any = None, **kwargs) -> requests.Response:
    """Like requests.request, redirects included - each hop checked. Credentials (every header
    but Accept / User-Agent / Accept-Language, and `auth`) are dropped when a redirect leaves the
    original host."""
    headers = dict(headers or {})
    origin = urlsplit(url).hostname
    current, current_method = url, method.upper()
    with _session() as session:
        for _ in range(MAX_REDIRECTS + 1):
            check_url(current)
            response = session.request(current_method, current, headers=headers, auth=auth, allow_redirects=False, **kwargs)
            location = response.headers.get("location") if response.is_redirect else None
            if not location:
                return response
            response.close()
            current = urljoin(current, location)
            kwargs.pop("params", None)  # already in the redirect's address
            if response.status_code in (301, 302, 303) and current_method != "HEAD":
                current_method = "GET"
                kwargs.pop("data", None)
                kwargs.pop("json", None)
            if urlsplit(current).hostname != origin:
                headers = {k: v for k, v in headers.items() if k.lower() in ("accept", "user-agent", "accept-language")}
                auth = None
    raise UnsafeUrlError(f"Too many redirects from {url}")


def get(url: str, *, params: Any = None, **kwargs) -> requests.Response:
    return request("GET", url, params=params, **kwargs)


def post(url: str, **kwargs) -> requests.Response:
    return request("POST", url, **kwargs)
