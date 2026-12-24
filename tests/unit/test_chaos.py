from collections import Counter

import pytest
from pydantic import ValidationError

from chaospay.chaos import SCENARIOS, Fault, Profile, api_fault, roll, webhook_fault


def test_same_seed_same_faults_and_different_seed_different_faults() -> None:
    def faults(seed: int) -> list[Fault | None]:
        profile = SCENARIOS["mayhem"]
        return [
            api_fault(profile, seed, operation="create", order_reference=f"o{n}", attempt=1)
            for n in range(200)
        ]

    assert faults(1) == faults(1)
    assert faults(1) != faults(2)


def test_known_values_never_change() -> None:
    # Pins the algorithm: a change here would silently break everyone's saved seeds.
    assert roll(42, "api", "create", "order-1", 1) == 0.5106019124528776


def test_part_boundaries_matter() -> None:
    assert roll(1, "a", "bc") != roll(1, "ab", "c")


def test_rates_are_respected() -> None:
    profile = SCENARIOS["mayhem"]
    counts = Counter(
        webhook_fault(profile, 7, order_reference=f"o{n}", order_attempt=1, version=1)
        for n in range(20_000)
    )
    for fault in (Fault.DUPLICATE, Fault.LATE, Fault.OUT_OF_ORDER, Fault.LOST):
        assert counts[fault] / 20_000 == pytest.approx(profile.rate(fault), abs=0.015)


def test_operations_eventually_succeed() -> None:
    always = Profile(server_error_before=1.0, max_faulty_attempts=3)
    results = [
        api_fault(always, 0, operation="capture", order_reference="o", attempt=n)
        for n in range(1, 6)
    ]
    assert results == [Fault.ERROR_BEFORE] * 3 + [None] * 2


def test_impossible_rates_are_refused() -> None:
    with pytest.raises(ValidationError, match="more than 1"):
        Profile(duplicate_webhook=0.6, lost_webhook=0.6)
    with pytest.raises(ValidationError):
        Profile(late_webhook=1.5)
