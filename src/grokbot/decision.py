"""The decision layer: market state -> Grok proposal -> deterministic signal.

This module is the boundary between the *cognitive* part of the system (the
Grok model, which only proposes) and the *deterministic* part (risk code,
which decides and executes).

The flow is:

1. :class:`~grokbot.marketdata.snapshot.SnapshotBuilder` assembles a
   :class:`~grokbot.models.MarketSnapshot` from the order book, the candles,
   the technical indicators, the news digest and the current position.
2. :class:`DecisionEngine` asks Grok for a proposal under a hard timeout.
   Every failure (timeout, HTTP error, invalid JSON, exhausted token budget)
   degrades into a HOLD proposal - the trading loop is never blocked by the
   model.
3. The proposal is translated into a :class:`~grokbot.strategy.base.Signal`
   and screened by the deterministic pre-checks (confidence, symbol match,
   mandatory stop-loss, position cap).  A proposal that fails a pre-check
   becomes a HOLD as well.

The module keeps its historical public surface (``screen_decision``,
``map_action``, ``SnapshotBuilder``, ...) by re-exporting the pieces that now
live in the contract layer (:mod:`grokbot.screening`) and in the
infrastructure layer (:mod:`grokbot.marketdata.snapshot`).  The re-exports
are deliberate: they keep ``from grokbot.decision import ...`` working for
callers and tests while the layering rules keep the *implementation* edges
pointing downwards.  See ``docs/ARCHITECTURE.md``.
"""
from __future__ import annotations

import time
import uuid
from concurrent.futures import (
    CancelledError,
    ThreadPoolExecutor,
    TimeoutError as FutureTimeout,
)
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .config import GrokConfig, RiskConfig
from .errors import (
    LATE_FAILURE_REASON_PREFIX,
    GrokBotError,
    decision_timeout_reason,
)
from .llm.grok import DecisionRequest, DecisionResult, GrokClient
from .llm.schema import TradingDecision
from .logging_setup import get_logger
from .marketdata.snapshot import SnapshotBuilder
from .models import MarketSnapshot, Portfolio
from .screening import (
    adjustment_side_is_correct,
    adjustment_tightens,
    hold_signal,
    map_action,
    position_size,
    reference_price,
    screen_adjustment,
    screen_decision,
    size_weight,
    stop_on_correct_side,
    take_profit_on_correct_side,
)
from .strategy.base import Action, Signal

logger = get_logger("decision")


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
    "adjustment_side_is_correct",
    "adjustment_tightens",
    "build_grok_client",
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
