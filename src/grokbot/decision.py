"""The decision layer: market state -> Grok proposal -> deterministic signal.

This module is the boundary between the *cognitive* part of the system (the
Grok model, which only proposes) and the *deterministic* part (risk code,
which decides and executes).

The flow is:

1. :class:`SnapshotBuilder` assembles a :class:`~grokbot.models.MarketSnapshot`
   from the order book, the candles, the technical indicators, the news digest
   and the current position.
2. :class:`DecisionEngine` asks Grok for a proposal under a hard timeout.
   Every failure (timeout, HTTP error, invalid JSON, exhausted token budget)
   degrades into a HOLD proposal - the trading loop is never blocked by the
   model.
3. The proposal is translated into a :class:`~grokbot.strategy.base.Signal`
   and screened by the deterministic pre-checks (confidence, symbol match,
   mandatory stop-loss, position cap).  A proposal that fails a pre-check
   becomes a HOLD as well.
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import (
    CancelledError,
    ThreadPoolExecutor,
    TimeoutError as FutureTimeout,
)
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

from .config import GrokConfig, RiskConfig
from .errors import (
    LATE_FAILURE_REASON_PREFIX,
    GrokBotError,
    decision_timeout_reason,
)
from .features.indicators import compute_indicators
from .llm.grok import DecisionRequest, DecisionResult, GrokClient
from .llm.schema import Action as ModelAction
from .llm.schema import TradingDecision
from .logging_setup import get_logger
from .models import MarketSnapshot, OrderBook, Portfolio
from .strategy.base import Action, Signal

logger = get_logger("decision")


# -- shared screening helpers ------------------------------------------------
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



@dataclass
class DecisionOutcome:
    """Everything that happened during one decision cycle."""

    symbol: str
    decision: TradingDecision | None = None
    signal: Signal | None = None
    degraded: bool = False
    error: str = ""
    latency_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    decision_id: str = ""
    rejected_reason: str = ""
    #: The messages that were sent to the model (system + user).
    prompt_messages: list[dict[str, Any]] = field(default_factory=list)
    #: The whole conversation with the model, including the tool rounds.
    conversation: list[dict[str, Any]] = field(default_factory=list)
    #: The raw text of the model's answer (before it was parsed).
    assistant_content: str = ""

    @property
    def actionable(self) -> bool:
        """True when a signal was produced and may be executed."""
        return self.signal is not None and self.signal.is_actionable


class SnapshotBuilder:
    """Builds a :class:`MarketSnapshot` for one symbol.

    The builder is deliberately tolerant: a missing indicator set, an empty
    news digest or an absent position produce an empty section instead of an
    error, because a partial snapshot is still worth reasoning about.
    """

    def __init__(
        self,
        *,
        candles_provider: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        news_provider: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        sentiment_provider: Callable[[str], Mapping[str, Any]] | None = None,
        candle_limit: int = 100,
    ) -> None:
        self.candles_provider = candles_provider
        self.news_provider = news_provider
        self.sentiment_provider = sentiment_provider
        self.candle_limit = candle_limit

    def build(
        self,
        symbol: str,
        book: OrderBook | None = None,
        portfolio: Portfolio | None = None,
    ) -> MarketSnapshot:
        """Assemble the snapshot of ``symbol``."""
        snapshot = MarketSnapshot(symbol=symbol)
        if book is not None:
            snapshot.timestamp = book.timestamp
            snapshot.bid = book.best_bid
            snapshot.ask = book.best_ask
            snapshot.price = book.mid or book.best_bid or book.best_ask

        candles = self._candles(symbol)
        snapshot.candles = list(candles[-20:])
        snapshot.indicators = compute_indicators(candles) if candles else {}

        if self.news_provider is not None:
            try:
                snapshot.news = [dict(item) for item in self.news_provider(symbol)]
            except Exception as exc:  # noqa: BLE001 - news must never break the cycle
                logger.warning("news lookup failed for %s: %s", symbol, exc)
        if self.sentiment_provider is not None:
            try:
                snapshot.sentiment = dict(self.sentiment_provider(symbol))
            except Exception as exc:  # noqa: BLE001 - sentiment must never break the cycle
                logger.warning("sentiment lookup failed for %s: %s", symbol, exc)

        if portfolio is not None:
            position = portfolio.positions.get(symbol)
            if position is not None:
                snapshot.position = {
                    "size": float(position.size),
                    "avg_price": float(position.avg_price),
                    "last_mark": float(position.last_mark) if position.last_mark else None,
                    "unrealized_pnl": float(position.unrealized_pnl),
                }
        return snapshot

    def _candles(self, symbol: str) -> list[Mapping[str, Any]]:
        """Fetch the candles of ``symbol`` (empty list on failure)."""
        if self.candles_provider is None:
            return []
        try:
            candles = list(self.candles_provider(symbol))
        except Exception as exc:  # noqa: BLE001 - a failed fetch is not fatal
            logger.warning("candle lookup failed for %s: %s", symbol, exc)
            return []
        return candles[-self.candle_limit :]


class DecisionEngine:
    """Turns market state into a screened, executable :class:`Signal`."""

    def __init__(
        self,
        client: GrokClient,
        risk: RiskConfig,
        *,
        timeout_s: float | None = None,
        news_provider: Callable[[str], Sequence[Mapping[str, Any]]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_handlers: (
            Callable[[str], Mapping[str, Callable[[dict[str, Any]], Any]]]
            | Mapping[str, Callable[[dict[str, Any]], Any]]
            | None
        ) = None,
        usage_sink: Callable[[str, int, int, str], None] | None = None,
    ) -> None:
        self.client = client
        self.risk = risk
        if timeout_s is not None:
            self.timeout_s = timeout_s
        else:
            # The decision timeout covers the *whole* call (including the HTTP
            # retries), so it is a separate setting from the per-request
            # timeout of the HTTP layer.
            self.timeout_s = (
                getattr(client.config, "decision_timeout_s", 0) or client.config.timeout_s
            )
        self.news_provider = news_provider
        self.tools = tools
        #: Read-only tool handlers offered to the model.  Either a mapping or
        #: a factory that builds one per symbol (the handlers need to know
        #: which symbol the model is currently thinking about).
        self.tool_handlers = tool_handlers
        #: Called with ``(decision_id, prompt_tokens, completion_tokens, error)``
        #: when a model call that outlived the decision timeout finally
        #: finishes.  It keeps the token accounting honest: the abandoned call
        #: still spends tokens.
        self.usage_sink = usage_sink

    # -- public API --------------------------------------------------------
    def decide(
        self,
        symbol: str,
        snapshot: MarketSnapshot,
        portfolio: Portfolio | None = None,
    ) -> DecisionOutcome:
        """Ask the model for a proposal and screen it.

        Never raises: every failure is reported as a degraded outcome.
        """
        started = time.monotonic()
        # The id is created before the call: a call that outlives the decision
        # timeout has to be reported under the same id.
        decision_id = uuid.uuid4().hex
        news = [dict(item) for item in (snapshot.news or [])]
        handlers = self._resolve_handlers(symbol)
        request = DecisionRequest(
            symbol=symbol,
            context=self._context(snapshot, portfolio),
            news=news,
            tools=self.tools,
            handlers=handlers or None,
        )
        result = self._call(request, decision_id)
        outcome = DecisionOutcome(
            symbol=symbol,
            decision=result.decision,
            degraded=result.degraded,
            error=result.error,
            latency_s=result.latency_s or (time.monotonic() - started),
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            decision_id=decision_id,
            prompt_messages=list(result.prompt_messages),
            conversation=list(result.conversation),
            assistant_content=result.assistant_content,
        )
        if result.decision is None:
            outcome.signal = self._hold(symbol, f"decision unavailable: {result.error or 'degraded'}")
            return outcome
        outcome.signal = self.screen(result.decision, snapshot)
        if outcome.signal.action is Action.HOLD:
            outcome.rejected_reason = str(outcome.signal.metadata.get("rejected_reason", ""))
            if outcome.rejected_reason:
                logger.info("proposal for %s rejected: %s", symbol, outcome.rejected_reason)
        return outcome

    def screen(self, decision: TradingDecision, snapshot: MarketSnapshot) -> Signal:
        """Apply the deterministic pre-checks to a proposal."""
        return screen_decision(decision, snapshot, self.risk)

    # -- internals ---------------------------------------------------------
    def _resolve_handlers(
        self, symbol: str
    ) -> Mapping[str, Callable[[dict[str, Any]], Any]]:
        """Return the read-only tool handlers for ``symbol``."""
        if self.tool_handlers is None:
            return {}
        if callable(self.tool_handlers):
            try:
                return self.tool_handlers(symbol)
            except Exception as exc:  # noqa: BLE001 - a broken handler set is not fatal
                logger.warning("could not build the tool handlers for %s: %s", symbol, exc)
                return {}
        return self.tool_handlers

    def _call(self, request: DecisionRequest, decision_id: str = "") -> DecisionResult:
        """Call the model with a hard timeout."""
        if self.timeout_s <= 0:
            return self.client.decide(request)
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="grok")
        try:
            future = executor.submit(self.client.decide, request)
            try:
                return future.result(timeout=self.timeout_s)
            except FutureTimeout:
                future.cancel()
                logger.warning("grok decision timed out after %.1fs", self.timeout_s)
                # The call keeps running in the background: it may still spend
                # tokens and it may still fail with a more precise reason.
                self._watch_late_result(decision_id, future)
                return DecisionResult(
                    decision=None,
                    raw={},
                    error=decision_timeout_reason(self.timeout_s),
                    degraded=True,
                )
        finally:
            executor.shutdown(wait=False)

    def _watch_late_result(self, decision_id: str, future: Any) -> None:
        """Report the result of a model call that outlived the timeout."""
        if self.usage_sink is None or not decision_id:
            return
        try:
            future.add_done_callback(lambda fut: self._report_late_result(decision_id, fut))
        except Exception as exc:  # noqa: BLE001 - reporting must never break the loop
            logger.warning("could not watch the late model result: %s", exc)

    def _report_late_result(self, decision_id: str, future: Any) -> None:
        """Hand the late result of an abandoned call to the usage sink."""
        sink = self.usage_sink
        if sink is None:
            return
        try:
            result = future.result()
        except CancelledError:
            return
        except Exception as exc:  # noqa: BLE001 - reporting must never break the loop
            sink(decision_id, 0, 0, f"{LATE_FAILURE_REASON_PREFIX}{exc}")
            return
        sink(
            decision_id,
            int(getattr(result, "prompt_tokens", 0) or 0),
            int(getattr(result, "completion_tokens", 0) or 0),
            str(getattr(result, "error", "") or ""),
        )

    def _context(
        self, snapshot: MarketSnapshot, portfolio: Portfolio | None
    ) -> dict[str, Any]:
        """Build the prompt context of a snapshot."""
        context = snapshot.to_context()
        if snapshot.bid is not None and snapshot.ask is not None and snapshot.ask > 0:
            context["spread_pct"] = float((snapshot.ask - snapshot.bid) / snapshot.ask)
        if portfolio is not None:
            context["portfolio"] = {
                "equity": float(portfolio.equity),
                "cash": float(portfolio.cash),
                "exposure": float(portfolio.market_value),
                "positions": {
                    token_id: {
                        "size": float(position.size),
                        "avg_price": float(position.avg_price),
                    }
                    for token_id, position in portfolio.positions.items()
                },
            }
        return context

    _map_action = staticmethod(map_action)
    _reference_price = staticmethod(reference_price)
    _stop_on_correct_side = staticmethod(stop_on_correct_side)
    _take_profit_on_correct_side = staticmethod(take_profit_on_correct_side)

    def _size_weight(self, position_percent: float) -> float:
        """Map the requested position size onto the risk budget."""
        return size_weight(position_percent, self.risk)

    def _hold(
        self, symbol: str, reason: str, decision: TradingDecision | None = None
    ) -> Signal:
        """Return a HOLD signal carrying the rejection reason."""
        return hold_signal(symbol, reason, decision)


def build_grok_client(config: GrokConfig, session: Any | None = None) -> GrokClient:
    """Create a :class:`GrokClient` from the configuration."""
    return GrokClient(config, session)


__all__ = [
    "DecisionEngine",
    "DecisionOutcome",
    "SnapshotBuilder",
    "build_grok_client",
    "hold_signal",
    "map_action",
    "reference_price",
    "screen_decision",
    "size_weight",
    "stop_on_correct_side",
    "take_profit_on_correct_side",
]
