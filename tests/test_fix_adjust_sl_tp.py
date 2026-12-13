"""The ``ADJUST_SL_TP`` proposal: screening, application and the safety rails.

The model is allowed to propose ``ADJUST_SL_TP`` (the schema and the system
prompt say so), but the internal action enum had no such value: every such
proposal was silently mapped to HOLD and dropped.  These tests pin the fixed
contract:

* the proposal is screened with the *same* deterministic rules the live loop
  and the replay use,
* it may only tighten the protection of an open position,
* ``null`` means *unchanged*, never *remove the protection*,
* it never becomes an order: it never reaches the exchange or the risk
  manager.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from grokbot import app as app_module
from grokbot.decision import (
    map_action,
    screen_adjustment,
    screen_decision,
)
from grokbot.execution.engine import ExecutionEngine
from grokbot.llm.schema import Action as ModelAction
from grokbot.llm.schema import TradingDecision
from grokbot.models import MarketSnapshot, Portfolio, Position
from grokbot.strategy.base import Action, Signal

from .conftest import make_book


def adjustment(**overrides) -> TradingDecision:
    payload = {
        "action": "ADJUST_SL_TP",
        "symbol": "BTCUSDT",
        "confidence": 0.8,
        "position_percent": 0.0,
        "stop_loss": 39.5,
        "take_profit": None,
        "rationale": "tighten the stop",
        "time_horizon": "4h",
    }
    payload.update(overrides)
    return TradingDecision.from_dict(payload)


def long_snapshot(**overrides) -> MarketSnapshot:
    """A snapshot with an open long position at a price of 40.5."""
    snap = MarketSnapshot(symbol="BTCUSDT")
    snap.bid = Decimal("40.0")
    snap.ask = Decimal("41.0")
    snap.price = Decimal("40.5")
    snap.position = {"size": 0.01, "avg_price": 40.0}
    for key, value in overrides.items():
        setattr(snap, key, value)
    return snap


def risk_config():
    from grokbot.config import RiskConfig

    config = RiskConfig()
    config.min_confidence = 0.55
    config.require_stop_loss = True
    return config


# -- the mapping ------------------------------------------------------------


def test_the_model_action_maps_onto_the_internal_action():
    assert map_action(ModelAction.ADJUST_SL_TP) is Action.ADJUST_SL_TP


def test_an_adjustment_is_never_an_order_action():
    """``is_actionable`` is what the execution engine looks at."""
    signal = Signal(action=Action.ADJUST_SL_TP, token_id="BTCUSDT")
    assert signal.is_actionable is False


# -- the screening rules ----------------------------------------------------


def test_a_tighter_stop_is_accepted():
    signal = screen_decision(
        adjustment(stop_loss=39.5), long_snapshot(), risk_config()
    )
    assert signal.action is Action.ADJUST_SL_TP
    assert signal.metadata["stop_loss"] == 39.5
    assert signal.metadata["take_profit"] is None
    assert signal.size_weight == 0.0


def test_an_adjustment_without_a_position_is_rejected():
    snap = long_snapshot()
    snap.position = {}
    signal = screen_decision(adjustment(stop_loss=39.5), snap, risk_config())
    assert signal.action is Action.HOLD
    assert "no open position" in signal.reason


def test_an_adjustment_with_low_confidence_is_rejected():
    signal = screen_decision(
        adjustment(stop_loss=39.5, confidence=0.2), long_snapshot(), risk_config()
    )
    assert signal.action is Action.HOLD
    assert "confidence" in signal.reason


def test_an_adjustment_without_any_level_is_rejected():
    signal = screen_decision(
        adjustment(stop_loss=None, take_profit=None), long_snapshot(), risk_config()
    )
    assert signal.action is Action.HOLD
    assert "changes no protective level" in signal.reason


def test_a_stop_loss_on_the_wrong_side_is_rejected():
    signal = screen_decision(
        adjustment(stop_loss=41.0), long_snapshot(), risk_config()
    )
    assert signal.action is Action.HOLD
    assert "wrong side" in signal.reason


def test_a_take_profit_below_the_price_is_rejected_for_a_long():
    signal = screen_decision(
        adjustment(stop_loss=None, take_profit=39.0), long_snapshot(), risk_config()
    )
    assert signal.action is Action.HOLD
    assert "wrong side" in signal.reason


def test_a_loosened_stop_loss_is_rejected():
    """The model may tighten the stop, never widen it."""
    snap = long_snapshot()
    snap.protective = {"stop_loss": 39.0}
    signal = screen_decision(adjustment(stop_loss=38.0), snap, risk_config())
    assert signal.action is Action.HOLD
    assert "loosened" in signal.reason


def test_a_take_profit_moved_away_is_rejected():
    snap = long_snapshot()
    snap.protective = {"take_profit": 45.0}
    signal = screen_decision(
        adjustment(stop_loss=None, take_profit=48.0), snap, risk_config()
    )
    assert signal.action is Action.HOLD
    assert "moved away" in signal.reason


def test_an_unchanged_level_is_rejected_as_a_no_op():
    snap = long_snapshot()
    snap.protective = {"stop_loss": 39.0}
    signal = screen_decision(adjustment(stop_loss=39.0), snap, risk_config())
    assert signal.action is Action.HOLD
    assert "unchanged" in signal.reason


def test_a_short_position_is_screened_the_other_way_round():
    snap = long_snapshot()
    snap.position = {"size": -0.01, "avg_price": 40.0}
    # A short is protected by a stop *above* the price.
    good = screen_decision(adjustment(stop_loss=41.0), snap, risk_config())
    assert good.action is Action.ADJUST_SL_TP
    bad = screen_decision(adjustment(stop_loss=39.0), snap, risk_config())
    assert bad.action is Action.HOLD
    assert "wrong side" in bad.reason


def test_a_short_position_may_not_lower_its_stop():
    snap = long_snapshot()
    snap.position = {"size": -0.01, "avg_price": 40.0}
    snap.protective = {"stop_loss": 42.0}
    signal = screen_decision(adjustment(stop_loss=43.0), snap, risk_config())
    assert signal.action is Action.HOLD
    assert "loosened" in signal.reason


def test_the_previous_levels_are_carried_into_the_signal():
    snap = long_snapshot()
    snap.protective = {"stop_loss": 39.0, "take_profit": 45.0}
    signal = screen_decision(
        adjustment(stop_loss=39.5, take_profit=44.0), snap, risk_config()
    )
    assert signal.action is Action.ADJUST_SL_TP
    assert signal.metadata["previous_stop_loss"] == 39.0
    assert signal.metadata["previous_take_profit"] == 45.0


def test_the_screening_helper_can_be_called_on_its_own():
    signal = screen_adjustment(adjustment(stop_loss=39.5), long_snapshot(), risk_config())
    assert signal.action is Action.ADJUST_SL_TP


# -- the execution engine ---------------------------------------------------


def test_the_execution_engine_refuses_an_adjustment(settings):
    """The adjustment must never reach the exchange."""
    engine = ExecutionEngine(
        broker=object(),
        risk_manager=object(),
        guards=object(),
        monitor=object(),
        settings=settings,
    )
    signal = Signal(action=Action.ADJUST_SL_TP, token_id="BTCUSDT", price=Decimal("40.5"))
    result = engine.execute(signal, book=make_book("BTCUSDT"))
    assert result.ok is False
    assert result.rule == "not_an_order"
    assert engine.stats["submitted"] == 0


# -- the trading loop --------------------------------------------------------


def _app_with_long_position(settings, tmp_path):
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    app = app_module.TradingApp(settings, broker=object())
    position = Position(token_id="BTCUSDT", size=Decimal("0.01"), avg_price=Decimal("40.0"))
    app.portfolio.positions["BTCUSDT"] = position
    return app


def _adjust_signal(stop_loss=None, take_profit=None) -> Signal:
    return Signal(
        action=Action.ADJUST_SL_TP,
        token_id="BTCUSDT",
        price=Decimal("40.5"),
        strategy="grok",
        metadata={"stop_loss": stop_loss, "take_profit": take_profit},
    )


def test_the_adjustment_is_written_to_the_protective_levels(settings, tmp_path):
    app = _app_with_long_position(settings, tmp_path)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0, "take_profit": 45.0}

    app._apply_protective_adjustment(
        "BTCUSDT", _adjust_signal(stop_loss=39.5), make_book("BTCUSDT", bid="40.0", ask="41.0")
    )

    assert app._protective["BTCUSDT"]["stop_loss"] == 39.5
    # A level the proposal does not mention stays as it is.
    assert app._protective["BTCUSDT"]["take_profit"] == 45.0


def test_a_null_level_never_removes_the_protection(settings, tmp_path):
    app = _app_with_long_position(settings, tmp_path)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0, "take_profit": 45.0}

    app._apply_protective_adjustment(
        "BTCUSDT", _adjust_signal(take_profit=44.0), make_book("BTCUSDT", bid="40.0", ask="41.0")
    )

    assert app._protective["BTCUSDT"]["stop_loss"] == 39.0
    assert app._protective["BTCUSDT"]["take_profit"] == 44.0


def test_an_adjustment_for_a_closed_position_is_ignored(settings, tmp_path):
    app = _app_with_long_position(settings, tmp_path)
    app.portfolio.positions.pop("BTCUSDT")
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}

    app._apply_protective_adjustment(
        "BTCUSDT", _adjust_signal(stop_loss=39.5), make_book("BTCUSDT", bid="40.0", ask="41.0")
    )

    assert app._protective["BTCUSDT"]["stop_loss"] == 39.0


def test_an_adjustment_on_the_wrong_side_is_ignored(settings, tmp_path):
    app = _app_with_long_position(settings, tmp_path)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}

    app._apply_protective_adjustment(
        "BTCUSDT", _adjust_signal(stop_loss=41.5), make_book("BTCUSDT", bid="40.0", ask="41.0")
    )

    assert app._protective["BTCUSDT"]["stop_loss"] == 39.0


def test_the_adjustment_does_not_place_an_order(settings, tmp_path):
    """An adjustment is an internal re-pricing, never a trade."""
    app = _app_with_long_position(settings, tmp_path)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}

    app._apply_protective_adjustment(
        "BTCUSDT", _adjust_signal(stop_loss=39.5), make_book("BTCUSDT", bid="40.0", ask="41.0")
    )

    assert app.engine.stats["submitted"] == 0
    assert list(app.portfolio.positions) == ["BTCUSDT"]


# -- the context the model sees ---------------------------------------------


def test_the_snapshot_carries_the_current_protective_levels():
    """Without the current levels an 'adjustment' has no reference point."""
    portfolio = Portfolio(cash=Decimal("1000"))
    portfolio.positions["BTCUSDT"] = Position(
        token_id="BTCUSDT", size=Decimal("0.01"), avg_price=Decimal("40.0")
    )
    from grokbot.decision import SnapshotBuilder

    snap = SnapshotBuilder().build("BTCUSDT", make_book("BTCUSDT"), portfolio)
    snap.protective = {"stop_loss": 39.0, "take_profit": 45.0}

    context = snap.to_context()
    assert context["protective"] == {"stop_loss": 39.0, "take_profit": 45.0}


@pytest.mark.parametrize("action", ["ADJUST_SL_TP", "HOLD", "BUY"])
def test_every_model_action_still_parses(action):
    """The schema still accepts the whole action vocabulary."""
    decision = TradingDecision.from_dict(
        {
            "action": action,
            "symbol": "BTCUSDT",
            "confidence": 0.7,
            "position_percent": 1.0,
            "stop_loss": None,
            "take_profit": None,
            "rationale": "r",
            "time_horizon": "1h",
        }
    )
    assert decision.action.value == action
