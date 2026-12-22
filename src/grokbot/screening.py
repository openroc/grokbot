"""The deterministic screening rules (contract layer).

This module holds the *pure* part of the decision pipeline: it turns a model
proposal (:class:`~grokbot.llm.schema.TradingDecision`) plus a market snapshot
into a screened :class:`~grokbot.strategy.base.Signal`.

It deliberately contains **no I/O and no model calls**.  That is what makes it
a contract:

* the live decision engine and the recorded-decision replay apply *exactly*
  the same rules, so a replay reproduces what the bot actually did;
* the strategy layer can screen a proposal without importing the decision
  runtime (and therefore without dragging the LLM/HTTP stack along).

The module lives in the contract layer of the package: it may only import
lower layers (configuration, models, the model schema, the signal model).
See ``docs/ARCHITECTURE.md`` for the layer map and ``tests/test_layering.py``
for the machine-checked rules.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Mapping

from .config import RiskConfig
from .llm.schema import Action as ModelAction
from .llm.schema import TradingDecision
from .models import MarketSnapshot
from .strategy.base import Action, Signal

# These are module-level on purpose: the live decision engine and the
# recorded-decision replay must apply *exactly* the same deterministic rules,
# otherwise a replay would not reproduce what the bot actually did.


def map_action(action: ModelAction) -> Action:
    """Map a model action onto an internal action."""
    if action is ModelAction.BUY:
        return Action.BUY
    if action is ModelAction.SELL:
        return Action.SELL
    if action is ModelAction.CLOSE:
        return Action.CLOSE
    if action is ModelAction.ADJUST_SL_TP:
        return Action.ADJUST_SL_TP
    return Action.HOLD


def reference_price(action: Action, snapshot: MarketSnapshot) -> Decimal | None:
    """Return the price the order should be sent at."""
    if action is Action.BUY:
        return snapshot.ask or snapshot.price
    if action is Action.SELL:
        return snapshot.bid or snapshot.price
    return snapshot.price or snapshot.bid or snapshot.ask


def stop_on_correct_side(action: Action, price: Decimal, stop_loss: float | None) -> bool:
    """Check that the proposed stop loss protects the position."""
    if stop_loss is None:
        return True
    stop = Decimal(str(stop_loss))
    if action is Action.BUY:
        return stop < price
    if action is Action.SELL:
        return stop > price
    return True


def take_profit_on_correct_side(action: Action, price: Decimal, take_profit: float | None) -> bool:
    """Check that the proposed take profit is reachable in the trade direction.

    A take profit on the wrong side of the entry price is not a profit target
    at all - it would close the position as soon as the market moves against
    the trade, which is a stop loss wearing the wrong label.
    """
    if take_profit is None:
        return True
    target = Decimal(str(take_profit))
    if action is Action.BUY:
        return target > price
    if action is Action.SELL:
        return target < price
    return True


def position_size(snapshot: MarketSnapshot) -> float:
    """Return the signed size of the position carried by ``snapshot``.

    ``0`` means *flat*: there is nothing to protect and nothing to adjust.
    """
    try:
        return float(snapshot.position.get("size", 0.0) or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def adjustment_side_is_correct(
    position_size_: float,
    price: Decimal,
    stop_loss: float | None,
    take_profit: float | None,
) -> str:
    """Check that the proposed levels protect the position.

    Returns an empty string when the levels sit on the correct side of the
    price and the reason otherwise.  The side depends on the direction of the
    position: a long position is protected by a stop loss *below* and a take
    profit *above* the price, a short position the other way round.
    """
    if position_size_ == 0:
        return "there is no open position to adjust"
    long = position_size_ > 0
    if stop_loss is not None:
        stop = Decimal(str(stop_loss))
        if long and stop >= price:
            return f"stop loss {stop_loss} is on the wrong side of price {price}"
        if not long and stop <= price:
            return f"stop loss {stop_loss} is on the wrong side of price {price}"
    if take_profit is not None:
        target = Decimal(str(take_profit))
        if long and target <= price:
            return f"take profit {take_profit} is on the wrong side of price {price}"
        if not long and target >= price:
            return f"take profit {take_profit} is on the wrong side of price {price}"
    return ""


def adjustment_tightens(
    position_size_: float,
    protective: Mapping[str, float],
    stop_loss: float | None,
    take_profit: float | None,
) -> str:
    """Check that the proposal does not loosen the existing protection.

    Returns an empty string when the proposal tightens the protection (or
    when there is nothing to loosen yet) and the reason otherwise.

    A model may only ever *improve* the protection of an open position: the
    stop loss may not be moved away from the price and the take profit may
    not be moved further away.  A proposal that would widen the risk is
    rejected - the model cannot talk the bot into a wider stop.
    """
    long = position_size_ > 0
    current_stop = protective.get("stop_loss")
    if stop_loss is not None and current_stop is not None:
        new_stop = float(stop_loss)
        old_stop = float(current_stop)
        if new_stop == old_stop:
            return f"stop loss is unchanged at {old_stop}"
        if long and new_stop < old_stop:
            return f"stop loss would be loosened ({old_stop} -> {new_stop})"
        if not long and new_stop > old_stop:
            return f"stop loss would be loosened ({old_stop} -> {new_stop})"
    current_target = protective.get("take_profit")
    if take_profit is not None and current_target is not None:
        new_target = float(take_profit)
        old_target = float(current_target)
        if new_target == old_target:
            return f"take profit is unchanged at {old_target}"
        if long and new_target > old_target:
            return f"take profit would be moved away ({old_target} -> {new_target})"
        if not long and new_target < old_target:
            return f"take profit would be moved away ({old_target} -> {new_target})"
    return ""


def size_weight(position_percent: float, risk: RiskConfig) -> float:
    """Map the requested position size onto the order size.

    ``position_percent`` is the **percentage of the bankroll** the model asked
    for (``3`` means 3%); the wire contract is documented in the schema and
    in the system prompt.  This is the single place where that percent
    contract becomes a fraction: a proposal of "10% of the bankroll" asks for
    a notional of ``equity * 0.10``.

    The per-market exposure cap (``risk.max_position_per_market``) is *not*
    folded into this number - it is an independent hard limit that the risk
    manager enforces on the resulting order.
    """
    del risk  # the cap is enforced by the risk manager, not by the weight
    return max(0.0, min(1.0, float(position_percent) / 100.0))


def hold_signal(
    symbol: str, reason: str, decision: TradingDecision | None = None
) -> Signal:
    """Return a HOLD signal carrying the rejection reason."""
    return Signal(
        action=Action.HOLD,
        token_id=symbol,
        reason=reason,
        strategy="grok",
        metadata={
            "rationale": decision.rationale if decision else "",
            "confidence": decision.confidence if decision else 0.0,
            "rejected_reason": reason,
        },
    )


def screen_adjustment(
    decision: TradingDecision, snapshot: MarketSnapshot, risk: RiskConfig
) -> Signal:
    """Screen an ``ADJUST_SL_TP`` proposal.

    An adjustment re-prices the protective levels (stop loss / take profit)
    of an **open** position.  It is never an order: the signal carries the
    new levels and the trading loop applies them to its protective book.

    The rules are deliberately strict:

    * there must be an open position to adjust,
    * the confidence must clear the usual threshold,
    * at least one level must be proposed - ``null`` means *unchanged*, never
      *remove the protection*,
    * the levels must sit on the correct side of the current price,
    * the proposal may only **tighten** the protection.
    """
    symbol = snapshot.symbol
    size = position_size(snapshot)
    if size == 0:
        return hold_signal(symbol, "no open position to adjust", decision)

    if decision.confidence < risk.min_confidence:
        return hold_signal(
            symbol,
            f"confidence {decision.confidence:.2f} below minimum {risk.min_confidence:.2f}",
            decision,
        )

    if decision.stop_loss is None and decision.take_profit is None:
        return hold_signal(symbol, "proposal changes no protective level", decision)

    price = snapshot.price
    if price is None:
        return hold_signal(symbol, "no price for the protective levels", decision)

    reason = adjustment_side_is_correct(size, price, decision.stop_loss, decision.take_profit)
    if reason:
        return hold_signal(symbol, reason, decision)

    reason = adjustment_tightens(
        size, snapshot.protective, decision.stop_loss, decision.take_profit
    )
    if reason:
        return hold_signal(symbol, reason, decision)

    metadata = {
        "rationale": decision.rationale,
        "time_horizon": decision.time_horizon,
        "position_percent": 0.0,
        "stop_loss": decision.stop_loss,
        "take_profit": decision.take_profit,
        "model_action": decision.action.value,
        "decision_id": uuid.uuid4().hex,
        "previous_stop_loss": snapshot.protective.get("stop_loss"),
        "previous_take_profit": snapshot.protective.get("take_profit"),
    }
    return Signal(
        action=Action.ADJUST_SL_TP,
        token_id=symbol,
        price=price,
        confidence=decision.confidence,
        size_weight=0.0,
        reason=decision.rationale or "grok ADJUST_SL_TP",
        strategy="grok",
        metadata=metadata,
    )


def screen_decision(
    decision: TradingDecision, snapshot: MarketSnapshot, risk: RiskConfig
) -> Signal:
    """Apply the deterministic pre-checks to a proposal.

    The same rules are used online and in replay: symbol match, minimum
    confidence, mandatory stop loss, stop-loss side check and the position
    weight conversion.  A proposal that fails any check becomes a HOLD.
    """
    symbol = snapshot.symbol
    if decision.symbol.strip().upper() != symbol.upper():
        reason = f"symbol mismatch: model answered {decision.symbol}, expected {symbol}"
        return hold_signal(symbol, reason)

    action = map_action(decision.action)
    if action is Action.HOLD:
        return hold_signal(symbol, f"model action {decision.action.value}", decision)

    if action is Action.ADJUST_SL_TP:
        # An adjustment is not an order: it only re-prices the protective
        # levels of an open position, so it gets its own screening rules.
        return screen_adjustment(decision, snapshot, risk)

    if decision.confidence < risk.min_confidence:
        return hold_signal(
            symbol,
            f"confidence {decision.confidence:.2f} below minimum {risk.min_confidence:.2f}",
            decision,
        )

    price = reference_price(action, snapshot)
    if price is None:
        return hold_signal(symbol, "no executable price for the proposed action", decision)

    if risk.require_stop_loss and decision.stop_loss is None:
        return hold_signal(symbol, "proposal has no stop loss", decision)

    if not stop_on_correct_side(action, price, decision.stop_loss):
        return hold_signal(
            symbol,
            f"stop loss {decision.stop_loss} is on the wrong side of price {price}",
            decision,
        )

    if not take_profit_on_correct_side(action, price, decision.take_profit):
        return hold_signal(
            symbol,
            f"take profit {decision.take_profit} is on the wrong side of price {price}",
            decision,
        )

    weight = size_weight(decision.position_percent, risk)
    metadata = {
        "rationale": decision.rationale,
        "time_horizon": decision.time_horizon,
        "position_percent": decision.position_percent,
        "stop_loss": decision.stop_loss,
        "take_profit": decision.take_profit,
        "model_action": decision.action.value,
        "decision_id": uuid.uuid4().hex,
    }
    return Signal(
        action=action,
        token_id=symbol,
        price=price,
        confidence=decision.confidence,
        size_weight=weight,
        reason=decision.rationale or f"grok {decision.action.value}",
        strategy="grok",
        metadata=metadata,
    )


__all__ = [
    "adjustment_side_is_correct",
    "adjustment_tightens",
    "hold_signal",
    "map_action",
    "position_size",
    "reference_price",
    "screen_adjustment",
    "screen_decision",
    "size_weight",
    "stop_on_correct_side",
    "take_profit_on_correct_side",
]
