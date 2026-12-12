"""Regression tests: a protective exit must not be blocked by hygiene guards.

The order-hygiene guards (duplicate suppression, the cap on simultaneous
orders) exist to keep the *entry* flow sane.  Applying them to a reducing
order would leave a position open and unprotected:

* a close that was already cancelled or filled must not be suppressed for the
  rest of the duplicate window,
* a busy order book must not stop the exit.

Both guards keep their full strength for opening orders.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from grokbot.errors import RiskViolation
from grokbot.models import Order, Side
from grokbot.risk.guards import GuardConfig, GuardSet


def _guards(**overrides) -> GuardSet:
    config = GuardConfig(
        tick_size=Decimal("0.01"),
        min_size=Decimal("0.00001"),
        max_size=Decimal("5"),
        max_open_orders=2,
        duplicate_window_s=60.0,
        **overrides,
    )
    return GuardSet(config, clock=lambda: 1_700_000_000.0)


def _order(token_id: str = "BTCUSDT", side: Side = Side.SELL) -> Order:
    return Order(
        token_id=token_id,
        side=side,
        price=Decimal("47660"),
        size=Decimal("0.00020"),
    )


def test_a_reducing_order_ignores_the_open_order_cap():
    guards = _guards()
    for index in range(2):
        order = _order()
        order.client_order_id = f"cid-{index}"
        guards.register_open(order)

    with pytest.raises(RiskViolation) as excinfo:
        guards.check_open_orders()

    assert excinfo.value.rule == "max_open_orders"
    guards.check_open_orders(reducing=True)  # must not raise


def test_a_reducing_order_is_not_a_duplicate_while_the_earlier_one_is_live():
    guards = _guards()
    first = _order()
    guards.new_client_order_id(first)
    guards.mark_sent(first)
    guards.register_open(first)

    second = _order()
    with pytest.raises(RiskViolation) as excinfo:
        guards.check_duplicate(second, reducing=True)

    assert excinfo.value.rule == "duplicate_order"


def test_a_reducing_order_may_be_retried_once_the_earlier_one_is_resolved():
    guards = _guards()
    first = _order()
    guards.new_client_order_id(first)
    guards.mark_sent(first)
    guards.register_open(first)
    # The first exit was cancelled or filled: it is no longer live.
    guards.resolve_open(first.client_order_id)

    second = _order()
    guards.check_duplicate(second, reducing=True)  # must not raise


def test_an_opening_order_stays_blocked_by_the_duplicate_window():
    guards = _guards()
    first = _order(side=Side.BUY)
    guards.new_client_order_id(first)
    guards.mark_sent(first)
    guards.register_open(first)
    guards.resolve_open(first.client_order_id)

    second = _order(side=Side.BUY)
    with pytest.raises(RiskViolation) as excinfo:
        guards.check_duplicate(second)

    assert excinfo.value.rule == "duplicate_order"


def test_the_kill_switch_still_blocks_a_reducing_order():
    guards = _guards()
    guards.engage_kill_switch("test")

    with pytest.raises(RiskViolation) as excinfo:
        guards.validate(_order(), reducing=True)

    assert excinfo.value.rule == "kill_switch"
