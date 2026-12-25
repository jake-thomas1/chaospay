import random
from uuid import UUID

import pytest

from chaospay.api.schemas import reject_card_numbers


@pytest.mark.parametrize(
    "text",
    ["4242424242424242", "ref-5555-5555-5555-4444", "x 3782 822463 10005", "2223003122003222"],
)
def test_card_numbers_are_refused(text: str) -> None:
    with pytest.raises(ValueError, match="card number"):
        reject_card_numbers(text)


@pytest.mark.parametrize("timestamp", range(1_766_600_000_000, 1_766_600_000_050))
def test_timestamps_are_fine(timestamp: int) -> None:
    assert reject_card_numbers(f"order-{timestamp}") == f"order-{timestamp}"


def test_a_number_failing_the_checksum_is_fine() -> None:
    assert reject_card_numbers("4242424242424241")


def test_random_uuids_are_fine() -> None:
    source = random.Random(1)
    for _ in range(20_000):
        value = UUID(int=source.getrandbits(128), version=4)
        assert reject_card_numbers(f"order-{value.hex}")
        assert reject_card_numbers(str(value))
