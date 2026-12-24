from hypothesis import given
from hypothesis import strategies as st

from chaospay.worker import backoff_s


@given(attempt=st.integers(1, 10_000), jitter=st.floats(0, 1, exclude_max=True))
def test_stays_between_half_and_all_of_the_ceiling(attempt: int, jitter: float) -> None:
    ceiling = min(300.0, 2.0 ** min(attempt - 1, 60))
    assert ceiling / 2 <= backoff_s(attempt, base=1, cap=300, jitter=jitter) <= ceiling
