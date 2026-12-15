"""A protective exit must be visible in the audit log.

A stop loss, a take profit and the portfolio level stop close a position
*without* a model decision.  Until now these exits only went through the
execution engine, so nothing was written to the ``orders`` table: the audit
could not answer "who closed this position", the dashboard could not draw the
exit point and the position it reconstructs from the order log kept a lot that
had been closed long ago.

These tests pin the fixed contract:

* every protective exit writes an order row with ``strategy``
  (``protective`` / ``risk_stop``), a ``reason`` and an empty
  ``decision_id`` (there is no model decision behind it),
* the model path records its own strategy (``grok``),
* a blocked exit is recorded as well (with the rule that stopped it),
* an old database is migrated without losing a row.
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest

from grokbot import app as app_module
from grokbot.audit import AuditStore, OrderRecord
from grokbot.execution.engine import ExecutionResult
from grokbot.marketdata.collector import MarketDataCollector
from grokbot.models import Position
from grokbot.web.state import markers_from_orders, positions_from_orders

from .conftest import make_book


def _app_with_long_position(settings, tmp_path, book=None):
    """An app in paper mode with one open long position."""
    settings.mode = "paper"
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    app = app_module.TradingApp(settings)
    app.portfolio.positions["BTCUSDT"] = Position(
        token_id="BTCUSDT", size=Decimal("0.01"), avg_price=Decimal("40.0")
    )
    if book is not None:
        # The paper broker fills against the book of the collector.
        collector = MarketDataCollector(
            fetch_books=lambda symbols: {"BTCUSDT": book},
            token_ids=["BTCUSDT"],
            settings=settings,
        )
        collector.poll_once()
        app.collector = collector
    return app


# -- the protective exit -----------------------------------------------------


def test_a_stop_loss_is_written_to_the_order_log(settings, tmp_path):
    book = make_book("BTCUSDT", bid="38.0", ask="38.5")
    app = _app_with_long_position(settings, tmp_path, book)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0, "take_profit": 45.0}

    results = app._protective_exits({"BTCUSDT": book})

    assert len(results) == 1
    rows = app.audit.orders(limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["strategy"] == "protective"
    assert row["decision_id"] == ""
    assert "stop loss" in row["reason"]
    assert row["symbol"] == "BTCUSDT"
    assert row["side"] == "SELL"
    assert row["filled_qty"] > 0


def test_a_take_profit_is_written_to_the_order_log(settings, tmp_path):
    book = make_book("BTCUSDT", bid="46.0", ask="46.5")
    app = _app_with_long_position(settings, tmp_path, book)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0, "take_profit": 45.0}

    app._protective_exits({"BTCUSDT": book})

    rows = app.audit.orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["strategy"] == "protective"
    assert "take profit" in rows[0]["reason"]


def test_the_portfolio_stop_is_marked_as_a_risk_stop(settings, tmp_path):
    """The portfolio level stop is a different rule than the model's levels."""
    settings.risk.stop_loss_pct = 0.001
    book = make_book("BTCUSDT", bid="25.0", ask="25.5")
    app = _app_with_long_position(settings, tmp_path, book)
    # A loss of ~20 on an equity of ~1000 is 2 % - above the threshold of 0.1 %.
    app.portfolio.positions["BTCUSDT"] = Position(
        token_id="BTCUSDT", size=Decimal("1.0"), avg_price=Decimal("45.0")
    )

    app._protective_exits({"BTCUSDT": book})

    rows = app.audit.orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["strategy"] == "risk_stop"
    assert "stop loss" in rows[0]["reason"]


def test_a_blocked_exit_is_recorded_with_the_rule_that_stopped_it(settings, tmp_path):
    """A refused exit must show up as well - it is an operation worth seeing."""
    app = _app_with_long_position(settings, tmp_path)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}
    order = _order()
    result = ExecutionResult(
        ok=False, reason="daily loss limit reached", rule="daily_loss_limit", order=order
    )

    app._audit_protective_exit(result, "stop loss hit at 38.0 (level 39.0)", "protective")

    rows = app.audit.orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["status"] == "BLOCKED"
    assert "stop loss hit" in rows[0]["reason"]
    assert "daily_loss_limit" in rows[0]["reason"]


def test_an_exit_without_an_order_is_not_recorded(settings, tmp_path):
    """The risk layer may refuse before the order exists: there is nothing to log."""
    app = _app_with_long_position(settings, tmp_path)
    result = ExecutionResult(ok=False, reason="not allowed", rule="size_limit", order=None)

    app._audit_protective_exit(result, "stop loss hit at 38.0 (level 39.0)", "protective")

    assert app.audit.orders(limit=10) == []


def _order():
    from grokbot.models import Order, OrderType, Side

    return Order(
        client_order_id="cid-1",
        token_id="BTCUSDT",
        side=Side.SELL,
        order_type=OrderType.GTC,
        price=Decimal("38.0"),
        size=Decimal("0.01"),
    )


# -- the model path ----------------------------------------------------------


def test_a_model_order_records_its_strategy(settings, tmp_path):
    app = _app_with_long_position(settings, tmp_path)
    outcome = _outcome_with_a_buy_signal()
    result = ExecutionResult(ok=True, order=_buy_order())

    app._audit_execution(outcome, result)

    rows = app.audit.orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["strategy"] == "grok"
    assert rows[0]["decision_id"] == "dec-1"
    assert "momentum" in rows[0]["reason"]


def _outcome_with_a_buy_signal():
    from grokbot.decision import DecisionOutcome
    from grokbot.strategy.base import Action, Signal

    signal = Signal(
        action=Action.BUY,
        token_id="BTCUSDT",
        price=Decimal("40.0"),
        reason="momentum",
        strategy="grok",
    )
    outcome = DecisionOutcome(symbol="BTCUSDT", signal=signal)
    outcome.decision_id = "dec-1"
    return outcome


def _buy_order():
    from grokbot.models import Order, OrderType, Side

    return Order(
        client_order_id="cid-2",
        token_id="BTCUSDT",
        side=Side.BUY,
        order_type=OrderType.GTC,
        price=Decimal("40.0"),
        size=Decimal("0.01"),
    )


# -- the dashboard -----------------------------------------------------------


def test_the_exit_point_is_drawn_on_the_chart(settings, tmp_path):
    book = make_book("BTCUSDT", bid="38.0", ask="38.5")
    app = _app_with_long_position(settings, tmp_path, book)
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}

    app._protective_exits({"BTCUSDT": book})

    markers = markers_from_orders(app.audit.orders(limit=10))
    assert len(markers) == 1
    assert markers[0]["strategy"] == "protective"
    assert markers[0]["side"] == "SELL"
    assert "stop loss" in markers[0]["reason"]


def test_the_reconstructed_position_no_longer_keeps_the_closed_lot(settings, tmp_path):
    """The position is derived from the orders - the exit has to be in there."""
    book = make_book("BTCUSDT", bid="38.0", ask="38.5")
    app = _app_with_long_position(settings, tmp_path, book)
    # The entry (a model order) and the exit (the stop loss) are both in the
    # log, so the reconstruction has to end up flat.
    app.audit.log_order(
        OrderRecord(
            client_order_id="entry-1",
            symbol="BTCUSDT",
            side="BUY",
            qty=0.01,
            price=40.0,
            status="MATCHED",
            filled_qty=0.01,
            avg_fill_price=40.0,
            strategy="grok",
        )
    )
    app._protective["BTCUSDT"] = {"stop_loss": 39.0}

    app._protective_exits({"BTCUSDT": book})

    positions = positions_from_orders(app.audit.orders(limit=10))
    # Entry and exit cancel each other out.
    assert [item["symbol"] for item in positions] == []


# -- the migration -----------------------------------------------------------


def test_an_old_database_is_migrated_without_losing_a_row(tmp_path):
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE orders (
            client_order_id TEXT PRIMARY KEY,
            exchange_order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            order_type TEXT NOT NULL,
            qty REAL NOT NULL,
            price REAL NOT NULL,
            status TEXT NOT NULL,
            filled_qty REAL NOT NULL,
            avg_fill_price REAL NOT NULL,
            pnl REAL NOT NULL,
            timestamp REAL NOT NULL
        );
        INSERT INTO orders VALUES ('old-1','x-1','BTCUSDT','BUY','LIMIT',0.01,40.0,'MATCHED',0.01,40.0,0.0,1.0);
        """
    )
    conn.commit()
    conn.close()

    store = AuditStore(str(path))
    rows = store.orders(limit=10)
    assert len(rows) == 1
    assert rows[0]["client_order_id"] == "old-1"
    # The new columns exist and are empty for the old row.
    assert rows[0]["strategy"] == ""
    assert rows[0]["reason"] == ""

    store.log_order(
        OrderRecord(
            client_order_id="new-1",
            symbol="BTCUSDT",
            side="SELL",
            strategy="protective",
            reason="stop loss hit",
        )
    )
    rows = store.orders(limit=10)
    assert len(rows) == 2
    assert rows[0]["strategy"] == "protective"


def test_a_fresh_database_has_the_columns():
    store = AuditStore(":memory:")
    columns = {
        row[1] for row in store._conn.execute("PRAGMA table_info(orders)").fetchall()
    }
    assert {"strategy", "reason", "decision_id"} <= columns


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__])
