"""Connecting to a pinned IP address must not weaken HTTPS certificate checks."""

import ssl
from pathlib import Path

import httpx
import pytest
import trustme

from chaospay import egress
from tests.receiver import Receiver
from tests.servers import serve


@pytest.mark.parametrize(
    ("certificate_for", "accepted"), [("shop.test", True), ("evil.test", False)]
)
async def test_certificate_is_checked_against_the_original_host_name(
    tmp_path: Path, certificate_for: str, accepted: bool
) -> None:
    authority = trustme.CA()
    certificate = authority.issue_cert(certificate_for)
    pem = tmp_path / "server.pem"
    certificate.private_key_and_cert_chain_pem.write_to_path(pem)
    trust = ssl.create_default_context()
    authority.configure_trust(trust)

    receiver = Receiver()
    with serve(receiver.app(), ssl_certfile=pem, ssl_keyfile=pem) as url:
        port = url.rsplit(":", 1)[1]
        target = egress.check_url(f"https://shop.test:{port}/hook", frozenset({"shop.test"}))
        async with httpx.AsyncClient(verify=trust, trust_env=False) as client:
            request = egress.build_request(client, target, "127.0.0.1", b"{}", {})
            if accepted:
                assert (await client.send(request)).status_code == 200
                assert receiver.received[0].headers["host"] == f"shop.test:{port}"
            else:
                with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                    await client.send(request)
                assert receiver.received == []
