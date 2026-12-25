import pytest
from hypothesis import given
from hypothesis import strategies as st

from chaospay.loadtest import percentile, summarise


@pytest.mark.parametrize(
    ("percent", "expected"), [(50, 50), (95, 95), (99, 99), (100, 100), (0, 1)]
)
def test_percentiles_of_one_to_a_hundred(percent: float, expected: float) -> None:
    assert percentile([float(n) for n in range(1, 101)], percent) == expected


@given(st.lists(st.floats(0, 1e6), min_size=1), st.floats(0, 100))
def test_percentile_is_a_real_sample_that_covers_enough(
    samples: list[float], percent: float
) -> None:
    ordered = sorted(samples)
    value = percentile(ordered, percent)
    assert value in ordered
    assert sum(sample <= value for sample in ordered) >= len(ordered) * percent / 100 - 1e-6


def test_no_samples_is_an_error_not_a_zero() -> None:
    with pytest.raises(ValueError, match="no samples"):
        percentile([], 50)


def test_summary() -> None:
    result = summarise("create", [3.0, 1.0, 2.0], duration_s=2)
    assert (result.requests, result.per_second, result.p50_ms, result.max_ms) == (3, 1.5, 2, 3)
