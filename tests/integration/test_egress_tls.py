"""Connecting to a pinned IP address must not weaken HTTPS certificate checks."""

import ssl
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import trustme

from chaospay import egress
from chaospay.config import Settings
from chaospay.db import Pool
from chaospay.worker import Claim, Worker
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


async def test_each_host_on_a_shared_address_proves_its_own_certificate(
    tmp_path: Path, pool: Pool, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection opened for one host must not carry a webhook meant for another."""
    authority = trustme.CA()
    pem = tmp_path / "server.pem"
    authority.issue_cert("shop.test").private_key_and_cert_chain_pem.write_to_path(pem)
    bundle = tmp_path / "ca.pem"
    authority.cert_pem.write_to_path(bundle)
    monkeypatch.setattr(ssl, "create_default_context", _trusting(bundle))

    async def loopback(_: egress.Target) -> str:
        return "127.0.0.1"

    monkeypatch.setattr(egress, "resolve", loopback)
    receiver = Receiver()
    allowed = settings.model_copy(
        update={"webhook_allowed_hosts": frozenset({"shop.test", "other.test"})}
    )
    with serve(receiver.app(), ssl_certfile=pem, ssl_keyfile=pem) as url:
        port = url.rsplit(":", 1)[1]
        worker = Worker(pool, allowed)
        try:
            first = await worker._send(_claim(f"https://shop.test:{port}/hook"))
            second = await worker._send(_claim(f"https://other.test:{port}/hook"))
        finally:
            await worker.close()
    assert first.ok, first.error
    assert not second.ok
    assert "CERTIFICATE_VERIFY_FAILED" in str(second.error)
    assert len(receiver.received) == 1


def _trusting(bundle: Path) -> Callable[..., ssl.SSLContext]:
    original = ssl.create_default_context
    return lambda *_, **__: original(cafile=str(bundle))


def _claim(url: str) -> Claim:
    return Claim(
        delivery_id=uuid4(),
        lease_token=uuid4(),
        attempt=1,
        max_attempts=1,
        url=url,
        event_id=uuid4(),
        event_type="payment.created",
        payload="{}",
        secret="s",
    )
