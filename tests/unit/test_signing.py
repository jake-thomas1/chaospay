import pytest

from chaospay.signing import SignatureError, sign, verify

SECRET, BODY, T = "whsec_x", b'{"id":"1"}', 1_700_000_000


def test_round_trip() -> None:
    verify(SECRET, sign(SECRET, T, BODY), BODY, now=T + 299)


@pytest.mark.parametrize(
    ("secret", "body", "now"),
    [
        ("other", BODY, T),
        (SECRET, BODY + b" ", T),
        (SECRET, BODY, T + 301),
        (SECRET, BODY, T - 301),
    ],
)
def test_wrong_secret_changed_body_or_old_timestamp(secret: str, body: bytes, now: int) -> None:
    with pytest.raises(SignatureError):
        verify(secret, sign(SECRET, T, BODY), body, now=now)


def test_timestamp_is_covered_by_the_signature() -> None:
    forged = sign(SECRET, T, BODY).replace(str(T), str(T + 1000))
    with pytest.raises(SignatureError, match="match"):
        verify(SECRET, forged, BODY, now=T + 1000)


@pytest.mark.parametrize(
    "header", ["", "t=,v1=", "t=abc,v1=00", "v1=00", "t=1", "t=²,v1=0", "t=1,v1=é"]
)
def test_malformed_headers(header: str) -> None:
    with pytest.raises(SignatureError):
        verify(SECRET, header, BODY, now=T)
