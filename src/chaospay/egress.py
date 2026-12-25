"""Outbound request rules that stop webhooks being used for SSRF.

A webhook goes out only if its host is on the operator's allowlist. The name is
resolved once, every address is checked, and the connection is made to that exact
address, so a DNS answer that changes in between cannot redirect the request.
"""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass

import httpx

from chaospay.errors import WebhookUrlNotAllowedError

_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_URL_LENGTH = 2000
# Cloud metadata services that do not live on a link-local address.
_METADATA = frozenset(
    ipaddress.ip_address(address)
    for address in (
        "fd00:ec2::254",  # AWS over IPv6
        "100.100.100.200",  # Alibaba Cloud
        "168.63.129.16",  # Azure
        "192.0.0.192",  # Oracle Cloud
    )
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class EgressBlockedError(Exception):
    """The destination is not allowed. Retrying will not help."""


@dataclass(frozen=True)
class Target:
    url: httpx.URL
    host: str
    port: int


def check_url(url: str, allowed_hosts: frozenset[str]) -> Target:
    """Validate a webhook URL against the allowlist without touching the network.

    An allowlist entry of ``host`` permits any port; ``host:port`` permits only that port.
    """
    if len(url) > _MAX_URL_LENGTH:
        raise WebhookUrlNotAllowedError("the webhook URL is too long")
    try:
        # httpx parses here and also sends the request, so the two cannot disagree.
        parsed = httpx.URL(url)
    except httpx.InvalidURL as error:
        raise WebhookUrlNotAllowedError("the webhook URL is not valid") from error
    if parsed.scheme not in _DEFAULT_PORTS:
        raise WebhookUrlNotAllowedError("webhook URLs must use http or https")
    if parsed.userinfo:
        raise WebhookUrlNotAllowedError("webhook URLs must not contain credentials")
    host = parsed.host.lower()
    port = _DEFAULT_PORTS[parsed.scheme] if parsed.port is None else parsed.port
    if not 1 <= port <= 65535:
        raise WebhookUrlNotAllowedError("the webhook URL's port must be between 1 and 65535")
    if not host or not ({host, f"{host}:{port}"} & allowed_hosts):
        raise WebhookUrlNotAllowedError(
            "this host is not in CHAOSPAY_WEBHOOK_ALLOWED_HOSTS", host=host, port=port
        )
    return Target(parsed, host, port)


def _is_forbidden(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        ip = _embedded_ipv4(ip) or ip
    # Private and loopback addresses are fine: an allowlisted local shop is the normal
    # case. Cloud metadata services never are, and most of them are link-local.
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip in _METADATA


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address that traffic to ``ip`` ends up at, if it is a translated one."""
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.ipv4_mapped or ip.sixtofour


async def resolve(target: Target) -> str:
    """Return one safe address for ``target``, or raise ``EgressBlockedError``."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(target.host, target.port, type=socket.SOCK_STREAM)
    addresses = [str(info[4][0]) for info in infos]
    if any(_is_forbidden(address) for address in addresses):
        raise EgressBlockedError(f"{target.host} resolves to a forbidden address")
    if not addresses:
        raise OSError(f"{target.host} has no addresses")
    # Prefer IPv4: container networks often publish IPv6 names without a route.
    return min(addresses, key=lambda address: ":" in address)


def build_request(
    client: httpx.AsyncClient, target: Target, address: str, body: bytes, headers: dict[str, str]
) -> httpx.Request:
    """Build a POST to ``address`` that still presents the original host name."""
    return client.build_request(
        "POST",
        target.url.copy_with(host=address),
        content=body,
        headers={**headers, "Host": target.url.netloc.decode("ascii")},
        extensions={"sni_hostname": target.host},
    )
