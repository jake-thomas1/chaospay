from uuid import uuid4

import pytest

from chaospay.reconcile import Charge, Problem, ShopOrder, compare


def order(
    paid: int = 100, refunded: int = 0, amount: int = 100, currency: str = "EUR"
) -> ShopOrder:
    return ShopOrder("o-1", amount, currency, paid, refunded)


def charge(captured: int = 100, refunded: int = 0, currency: str = "EUR") -> Charge:
    return Charge(uuid4(), "o-1", currency, captured, refunded)


@pytest.mark.parametrize(
    ("orders", "charges"),
    [
        ([order()], [charge()]),
        ([order(paid=0)], []),
        ([order(refunded=30)], [charge(refunded=30)]),
        ([order(refunded=100)], [charge(refunded=100)]),
        # A double charge that the shop noticed and refunded.
        ([order()], [charge(refunded=100), charge()]),
        ([order(refunded=100)], [charge(refunded=100), charge(refunded=100)]),
        ([], []),
    ],
)
def test_agreement(orders: list[ShopOrder], charges: list[Charge]) -> None:
    assert compare(orders, charges) == []


@pytest.mark.parametrize(
    ("orders", "charges", "problem"),
    [
        ([order()], [charge(), charge()], Problem.DOUBLE_CHARGE),
        ([order()], [charge(), charge(refunded=40)], Problem.DOUBLE_CHARGE),
        ([order(paid=0)], [charge(), charge()], Problem.DOUBLE_CHARGE),
        ([order()], [], Problem.MISSING_PAYMENT),
        ([order(paid=0)], [charge()], Problem.UNRECORDED_PAYMENT),
        ([], [charge()], Problem.UNRECORDED_PAYMENT),
        ([order(paid=200)], [charge()], Problem.WRONG_AMOUNT),
        ([order(amount=90, paid=100)], [charge()], Problem.WRONG_AMOUNT),
        ([order()], [charge(refunded=30)], Problem.WRONG_AMOUNT),
        ([order(refunded=30)], [charge(refunded=60)], Problem.WRONG_AMOUNT),
        ([order()], [charge(refunded=100)], Problem.WRONG_AMOUNT),
        ([order(currency="USD")], [charge()], Problem.WRONG_CURRENCY),
    ],
)
def test_disagreement(orders: list[ShopOrder], charges: list[Charge], problem: Problem) -> None:
    [finding] = compare(orders, charges)
    assert finding.problem is problem
