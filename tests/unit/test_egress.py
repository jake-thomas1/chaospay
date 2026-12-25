import pytest

from chaospay import egress
from chaospay.errors import WebhookUrlNotAllowedError

ALLOWED = frozenset({"shop.example", "local.test:9000", "127.0.0.1"})


@pytest.mark.parametrize(
    "url",
    [
        "http://shop.example/hook",
        "https://SHOP.example:8443/hook",
        "http://local.test:9000/",
        "http://127.0.0.1:1234/",
    ],
)
def test_allowed(url: str) -> None:
    egress.check_url(url, ALLOWED)


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.example/",
        "http://shop.example.evil.example/",
        "http://evil.example/?shop.example",
        "http://evil.example#shop.example",
        "http://shop.example@evil.example/",
        "http://user:pass@shop.example/",
        "http://local.test/",
        "http://local.test:9001/",
        "http://shop.example./",
        "http://169.254.169.254/latest/meta-data/",
        "http://2130706433/",
        "http://0x7f.1/",
        "http://[::1]/",
        "file:///etc/passwd",
        "gopher://shop.example/",
        "//shop.example/",
        "",
        "http://",
        "http://shop.example\r\nX: y/",
        "http://shop.example/" + "a" * 3000,
    ],
)
def test_refused(url: str) -> None:
    with pytest.raises(WebhookUrlNotAllowedError):
        egress.check_url(url, ALLOWED)


def test_empty_allowlist_refuses_everything() -> None:
    with pytest.raises(WebhookUrlNotAllowedError):
        egress.check_url("http://shop.example/", frozenset())


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "::ffff:169.254.169.254",
        "64:ff9b::169.254.169.254",  # NAT64
        "2002:a9fe:a9fe::1",  # 6to4
        "100.100.100.200",  # Alibaba Cloud
        "168.63.129.16",  # Azure
        "192.0.0.192",  # Oracle Cloud
        "fe80::1",
        "fd00:ec2::254",
        "0.0.0.0",
    ],
)
async def test_allowlisted_name_resolving_to_metadata_is_blocked(address: str) -> None:
    allowed = frozenset({address})
    host = f"[{address}]" if ":" in address else address
    target = egress.check_url(f"http://{host}/", allowed)
    with pytest.raises(egress.EgressBlockedError):
        await egress.resolve(target)


@pytest.mark.parametrize("port", [0, 65536, 99999])
def test_impossible_ports_are_refused(port: int) -> None:
    allowed = frozenset({"shop.example", "shop.example:80"})
    with pytest.raises(WebhookUrlNotAllowedError, match="port"):
        egress.check_url(f"http://shop.example:{port}/", allowed)
