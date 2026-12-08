"""Optional SSRF guard for webhook channels (``notifications.webhook_block_private_addresses``).

When it's on, webhooks can't reach loopback, private, link-local (cloud metadata such as ``169.254.169.254``),
shared (CGNAT), multicast or other non-global addresses, except hosts and networks listed in
``notifications.webhook_allowed_hosts``. The URL's host is resolved and checked before sending (a clear error, also
shown when the channel is saved), and the address each connection is actually made to is checked again, so a name
that resolves to a public address for the check and to a private one for the request (DNS rebinding) is still blocked.
Through an HTTP(S) proxy (``HTTPS_PROXY``...), only the first check applies: the proxy resolves the name itself.
"""

import ipaddress
import socket
import typing
from collections.abc import Iterable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

if typing.TYPE_CHECKING:
    from core.base.config_models import NotificationSettings

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class BlockedAddressError(Exception):
    """The webhook URL leads to an address this server doesn't allow webhooks to reach."""

    def __init__(self, host: str, address: str) -> None:
        self.host = host
        self.address = address
        if host == address:
            text = "{} is a private or local address".format(address)
        else:
            text = "{} resolves to {}, a private or local address".format(host, address)
        reason = "this server doesn't allow webhooks to reach those (notifications.webhook_block_private_addresses)"
        super().__init__("{}, and {}.".format(text, reason))


def parse_network(entry: str) -> IPNetwork | None:
    """The IP address or CIDR network of an allowlist entry, or None when it's a host name."""
    try:
        return ipaddress.ip_network(entry.strip("[]"), strict=False)
    except ValueError:
        if "/" in entry or entry.replace(".", "").isdigit():
            raise ValueError("Invalid IP address or network: {}".format(entry)) from None
        return None


def normalize_host(host: str) -> str:
    return host.strip().strip("[]").rstrip(".").lower()


def is_public_address(address: IPAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


class WebhookGuard:
    def __init__(self, block_private_addresses: bool, allowed_hosts: Iterable[str] = ()) -> None:
        self.block_private_addresses = block_private_addresses
        self.host_names: set[str] = set()
        self.domain_suffixes: list[str] = []
        self.networks: list[IPNetwork] = []
        for entry in allowed_hosts:
            entry = normalize_host(entry)
            if not entry:
                continue
            network = parse_network(entry)
            if network is not None:
                self.networks.append(network)
            elif entry.startswith("*."):
                self.domain_suffixes.append(entry[1:])
            else:
                self.host_names.add(entry)

    @classmethod
    def from_settings(cls, notification_settings: "NotificationSettings") -> "WebhookGuard":
        return cls(notification_settings.webhook_block_private_addresses, notification_settings.webhook_allowed_hosts)

    @property
    def active(self) -> bool:
        return self.block_private_addresses

    def host_is_allowed(self, host: str) -> bool:
        """The host name or IP address is on the allowlist."""
        host = normalize_host(host)
        if host in self.host_names or any(host.endswith(suffix) for suffix in self.domain_suffixes):
            return True
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        return self.address_is_allowed(address)

    def address_is_allowed(self, address: IPAddress) -> bool:
        if is_public_address(address):
            return True
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return any(address in network for network in self.networks)

    def check_address(self, host: str, address: str) -> None:
        """Raise ``BlockedAddressError`` when ``host`` led to ``address`` and that's not allowed."""
        if not self.active or self.host_is_allowed(host):
            return
        if not self.address_is_allowed(ipaddress.ip_address(address.split("%", 1)[0])):
            raise BlockedAddressError(normalize_host(host), address)

    def check_url(self, url: str) -> None:
        """Resolve the URL's host and raise ``BlockedAddressError`` when any of its addresses isn't allowed.

        Raises ``OSError`` (``socket.gaierror``) when the host can't be resolved.
        """
        if not self.active:
            return
        parts = urlsplit(url)
        host = parts.hostname or ""
        if self.host_is_allowed(host):
            return
        port = parts.port or (443 if parts.scheme == "https" else 80)
        for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            self.check_address(host, str(info[4][0]))

    def session(self) -> requests.Session:
        """A session whose direct connections check the address they connected to."""
        session = requests.Session()
        adapter = GuardedAdapter(self)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session


class GuardedConnectionMixin:
    guard: typing.ClassVar[WebhookGuard]
    host: str

    def _new_conn(self) -> socket.socket:
        sock: socket.socket = super()._new_conn()  # type: ignore[misc]
        try:
            self.guard.check_address(self.host, str(sock.getpeername()[0]))
        except BaseException:
            sock.close()
            raise
        return sock


class GuardedAdapter(HTTPAdapter):
    def __init__(self, guard: WebhookGuard, **kwargs: typing.Any) -> None:
        self.guard = guard
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        attrs = {"guard": self.guard}
        http_connection = type("GuardedHTTPConnection", (GuardedConnectionMixin, HTTPConnection), attrs)
        https_connection = type("GuardedHTTPSConnection", (GuardedConnectionMixin, HTTPSConnection), attrs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": type("GuardedHTTPConnectionPool", (HTTPConnectionPool,), {"ConnectionCls": http_connection}),
            "https": type("GuardedHTTPSConnectionPool", (HTTPSConnectionPool,), {"ConnectionCls": https_connection}),
        }
