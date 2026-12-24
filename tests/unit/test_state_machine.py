import pytest
from hypothesis import given
from hypothesis import strategies as st

from chaospay.errors import InvalidTransitionError, RefundTooLargeError
from chaospay.state_machine import Action, Status, after_refund, check_action

LEGAL = {
    (Status.CREATED, Action.AUTHORISE),
    (Status.AUTHORISED, Action.CAPTURE),
    (Status.CAPTURED, Action.REFUND),
    (Status.PARTIALLY_REFUNDED, Action.REFUND),
}


@pytest.mark.parametrize("status", list(Status))
@pytest.mark.parametrize("action", list(Action))
def test_every_status_and_action_pair(status: Status, action: Action) -> None:
    if (status, action) in LEGAL:
        check_action(status, action)
    else:
        with pytest.raises(InvalidTransitionError):
            check_action(status, action)


@given(captured=st.integers(1, 10**11), cuts=st.lists(st.integers(1, 10**10), max_size=20))
def test_refunds_never_exceed_capture(captured: int, cuts: list[int]) -> None:
    status, refunded = Status.CAPTURED, 0
    for amount in cuts:
        if status is Status.REFUNDED:
            with pytest.raises(InvalidTransitionError):
                after_refund(status, captured=captured, refunded=refunded, amount=amount)
            break
        try:
            status = after_refund(status, captured=captured, refunded=refunded, amount=amount)
        except RefundTooLargeError:
            assert amount > captured - refunded
            continue
        refunded += amount
        assert refunded <= captured
        assert (status is Status.REFUNDED) == (refunded == captured)


@pytest.mark.parametrize("amount", [0, -1])
def test_refund_must_be_positive(amount: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        after_refund(Status.CAPTURED, captured=10, refunded=0, amount=amount)
