"""The local web dashboard: data providers, HTTP API and lifecycle."""
from __future__ import annotations

import json
import shutil
import socket
import sqlite3
import subprocess
import urllib.error
import urllib.request
from decimal import Decimal
from typing import Any

import pytest

from grokbot.audit import AIDecisionLog, AuditStore, OrderRecord, RiskEvaluation
from grokbot.config import Settings
from grokbot.models import Portfolio, Position
from grokbot.web.server import WebDashboard
from grokbot.web.state import (
    AppDashboardState,
    AuditDashboardState,
    CandleProvider,
    conversations_from_audit,
    markers_from_orders,
    markers_in_range,
    markers_in_window,
    positions_from_orders,
    token_totals_from_audit,
)


# -- helpers ----------------------------------------------------------------
def _free_port() -> int:
    """Return a port that is free right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


#: One canned candle (the fields the exchange returns).
CANDLE_ROW = {
    "open_time": "1700000000000",
    "close_time": "1700000899999",
    "open": "100.0",
    "high": "105.0",
    "low": "99.0",
    "close": "104.0",
    "volume": "12.5",
}


class _FakeClient:
    """A Binance client stub that returns canned candles."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = [CANDLE_ROW] if rows is None else rows
        self.calls: list[tuple[str, str, int]] = []

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100) -> list[dict[str, Any]]:
        self.calls.append((symbol, interval, limit))
        return self.rows[:limit]


class _FakeApp:
    """The part of :class:`~grokbot.app.TradingApp` the dashboard reads."""

    def __init__(self, audit: AuditStore, positions: dict[str, Position] | None = None) -> None:
        self.audit = audit
        self.client = _FakeClient(
            [
                {
                    "open_time": "1700000000000",
                    "close_time": "1700000899999",
                    "open": "100.0",
                    "high": "105.0",
                    "low": "99.0",
                    "close": "104.0",
                    "volume": "12.5",
                }
            ]
        )
        self.portfolio = type("P", (), {"positions": positions or {}})()
        self._protective = {"BTCUSDT": {"stop_loss": 95.0, "take_profit": 120.0}}

    def status(self) -> Any:
        return type(
            "S",
            (),
            {
                "mode": "paper",
                "symbols": ["BTCUSDT"],
                "equity": 1000.0,
                "cash": 900.0,
                "decisions": 3,
                "degraded_decisions": 1,
                "orders_submitted": 2,
                "orders_blocked": 1,
                "risk_blocks": 1,
                "open_orders": 0,
                "llm_tokens": 42,
                "kill_switch": False,
                "uptime_s": 12.0,
                "last_error": "",
            },
        )()


@pytest.fixture()
def audit(tmp_path) -> AuditStore:
    """An audit store with one decision, its risk verdict and two orders."""
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    store.log_decision(
        AIDecisionLog(
            decision_id="d1",
            timestamp=1000.0,
            symbol="BTCUSDT",
            model_name="grok-4.7",
            prompt_version="v2",
            input_summary=json.dumps({"ask": 100.0}),
            raw_response=json.dumps({"action": "BUY", "confidence": 0.7}),
            action="BUY",
            latency_s=1.5,
            prompt_tokens=10,
            completion_tokens=20,
            trace_id="t1",
        )
    )
    store.log_risk(
        RiskEvaluation(
            decision_id="d1",
            passed=False,
            rejected_reasons=["min_confidence"],
            timestamp=1001.0,
        )
    )
    store.log_model_messages(
        "d1",
        [
            {"role": "system", "content": "you are a trader"},
            {"role": "user", "content": "what is the price?"},
            {"role": "assistant", "content": '{"action": "BUY"}'},
        ],
        timestamp=1000.0,
    )
    store.log_order(
        OrderRecord(
            client_order_id="c1",
            exchange_order_id="e1",
            symbol="BTCUSDT",
            side="BUY",
            order_type="LIMIT",
            qty=0.5,
            price=100.0,
            status="FILLED",
            filled_qty=0.5,
            avg_fill_price=99.5,
            pnl=0.0,
            timestamp=1700000100.0,
            decision_id="d1",
        )
    )
    # An order that never filled must not become a trade on the chart.
    store.log_order(
        OrderRecord(
            client_order_id="c2",
            exchange_order_id="e2",
            symbol="BTCUSDT",
            side="SELL",
            order_type="LIMIT",
            qty=0.5,
            price=120.0,
            status="REJECTED",
            filled_qty=0.0,
            avg_fill_price=0.0,
            pnl=0.0,
            timestamp=1700000200.0,
            decision_id="d1",
        )
    )
    # A fill from long before the candle window: it has no candle to sit on
    # and must not be pinned to the newest one.
    store.log_order(
        OrderRecord(
            client_order_id="c3",
            exchange_order_id="e3",
            symbol="BTCUSDT",
            side="SELL",
            order_type="LIMIT",
            qty=0.25,
            price=120.0,
            status="FILLED",
            filled_qty=0.25,
            avg_fill_price=120.0,
            pnl=0.0,
            timestamp=1000.0,
            decision_id="d1",
        )
    )
    yield store
    store.close()


# -- markers ----------------------------------------------------------------
def test_only_filled_orders_become_a_buy_or_sell_point():
    markers = markers_from_orders(
        [
            {"side": "BUY", "filled_qty": 0.5, "avg_fill_price": 100.0, "timestamp": 10.0},
            {"side": "SELL", "filled_qty": 0.0, "avg_fill_price": 0.0, "timestamp": 11.0},
            {"side": "BUY", "filled_qty": 0.0, "avg_fill_price": 0.0, "timestamp": 12.0},
            {"side": "HOLD", "filled_qty": 1.0, "avg_fill_price": 1.0, "timestamp": 13.0},
        ]
    )
    assert [marker["side"] for marker in markers] == ["BUY"]
    assert markers[0]["price"] == 100.0
    assert markers[0]["qty"] == 0.0


def test_the_markers_are_sorted_by_time():
    markers = markers_from_orders(
        [
            {"side": "SELL", "filled_qty": 1.0, "avg_fill_price": 2.0, "timestamp": 20.0},
            {"side": "BUY", "filled_qty": 1.0, "avg_fill_price": 1.0, "timestamp": 10.0},
        ]
    )
    assert [marker["t"] for marker in markers] == [10.0, 20.0]


# -- the window of the chart ------------------------------------------------
#: One candle (in milliseconds, as the exchange reports it).
CANDLE = {"t": 1700000000000, "te": 1700000899999, "o": 100.0, "h": 105.0, "l": 99.0, "c": 104.0, "v": 12.5}


def test_a_fill_outside_the_candle_window_is_left_out():
    """A fill without a candle must not be drawn on the chart."""
    kept, outside = markers_in_window(
        [
            {"t": 1700000100.0, "side": "BUY"},   # inside the window
            {"t": 1000.0, "side": "SELL"},        # long before the window
        ],
        [CANDLE],
    )
    assert [marker["side"] for marker in kept] == ["BUY"]
    assert outside == 1


def test_a_fill_inside_the_newest_candle_is_kept():
    """The newest candle is still forming - a fill inside it belongs to it."""
    kept, outside = markers_in_window(
        [{"t": 1700000899.0, "side": "BUY"}],
        [CANDLE],
    )
    assert len(kept) == 1
    assert outside == 0


def test_without_candles_every_fill_is_kept():
    """No chart, no window: the data is not silently dropped."""
    markers = [{"t": 1000.0, "side": "BUY"}]
    kept, outside = markers_in_window(markers, [])
    assert kept == markers
    assert outside == 0


def test_a_fill_is_kept_when_it_falls_into_the_given_range():
    kept, outside = markers_in_range(
        [{"t": 1700000100.0, "side": "BUY"}, {"t": 1000.0, "side": "SELL"}],
        1700000000000.0,
        1700000899999.0,
    )
    assert [marker["side"] for marker in kept] == ["BUY"]
    assert outside == 1


# -- positions --------------------------------------------------------------
def test_positions_are_derived_from_the_filled_orders():
    positions = positions_from_orders(
        [
            {"symbol": "BTCUSDT", "side": "BUY", "filled_qty": 2.0, "avg_fill_price": 100.0},
            {"symbol": "BTCUSDT", "side": "BUY", "filled_qty": 1.0, "avg_fill_price": 120.0},
            {"symbol": "BTCUSDT", "side": "SELL", "filled_qty": 1.0, "avg_fill_price": 130.0},
            {"symbol": "ETHUSDT", "side": "BUY", "filled_qty": 0.0, "avg_fill_price": 0.0},
        ]
    )
    assert len(positions) == 1
    position = positions[0]
    assert position["symbol"] == "BTCUSDT"
    assert position["size"] == pytest.approx(2.0)
    assert position["avg_price"] == pytest.approx((2 * 100.0 + 120.0 - 130.0) / 2.0)
    assert position["derived"] is True


# -- conversations ----------------------------------------------------------
def test_the_conversation_holds_the_real_messages(audit: AuditStore):
    rows = conversations_from_audit(audit, None, 10)
    assert len(rows) == 1
    row = rows[0]
    assert row["decision_id"] == "d1"
    assert [message["role"] for message in row["messages"]] == ["system", "user", "assistant"]
    assert row["messages"][2]["content"] == '{"action": "BUY"}'
    assert row["risk"] is not None
    assert row["risk"]["passed"] is False
    assert row["risk"]["rejected_reasons"] == ["min_confidence"]
    # The order of the decision is attached to it.
    assert len(row["orders"]) == 3


def test_the_conversations_can_be_filtered_by_symbol(audit: AuditStore):
    assert conversations_from_audit(audit, "ETHUSDT", 10) == []
    assert len(conversations_from_audit(audit, "BTCUSDT", 10)) == 1


# -- token totals ---------------------------------------------------------
def _log_decision(store: AuditStore, decision_id: str, symbol: str, prompt: int, completion: int) -> None:
    """Record a decision with a known token usage."""
    store.log_decision(
        AIDecisionLog(
            decision_id=decision_id,
            timestamp=1000.0,
            symbol=symbol,
            model_name="grok-4.7",
            prompt_version="v2",
            input_summary="{}",
            raw_response="{}",
            action="HOLD",
            latency_s=1.0,
            prompt_tokens=prompt,
            completion_tokens=completion,
            trace_id="t",
        )
    )


def test_the_token_totals_sum_the_prompt_and_the_completion_tokens(audit: AuditStore):
    totals = token_totals_from_audit(audit, "BTCUSDT")
    assert totals["scope"] == "symbol"
    assert totals["symbol"] == "BTCUSDT"
    assert totals["decisions"] == 1
    assert totals["prompt_tokens"] == 10
    assert totals["completion_tokens"] == 20
    assert totals["total_tokens"] == 30


def test_the_token_totals_can_cover_every_symbol(audit: AuditStore):
    _log_decision(audit, "d2", "ETHUSDT", 100, 50)
    totals = token_totals_from_audit(audit, None)
    assert totals["scope"] == "all"
    assert totals["decisions"] == 2
    assert totals["prompt_tokens"] == 110
    assert totals["completion_tokens"] == 70
    assert totals["total_tokens"] == 180
    # The sum of one symbol stays the sum of that symbol.
    assert token_totals_from_audit(audit, "ETHUSDT")["total_tokens"] == 150


def test_the_token_totals_are_not_limited_by_the_number_of_rows(tmp_path):
    """The panel shows the last decisions; the token usage counts them all."""
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    try:
        for index in range(5):
            _log_decision(store, f"d{index}", "BTCUSDT", 10, 5)
    finally:
        store.close()
    reader = AuditStore(str(tmp_path / "audit.sqlite"), read_only=True)
    try:
        totals = token_totals_from_audit(reader, "BTCUSDT")
    finally:
        reader.close()
    assert totals["decisions"] == 5
    assert totals["total_tokens"] == 75


def test_the_token_totals_of_an_empty_database_are_zero(tmp_path):
    reader = AuditStore(str(tmp_path / "missing.sqlite"), read_only=True)
    try:
        totals = token_totals_from_audit(reader, None)
    finally:
        reader.close()
    assert totals["decisions"] == 0
    assert totals["total_tokens"] == 0


# -- state providers --------------------------------------------------------
def test_the_running_app_reports_its_live_positions(audit: AuditStore):
    position = Position(token_id="BTCUSDT", size=Decimal("0.5"), avg_price=Decimal("100"))
    app = _FakeApp(audit, {"BTCUSDT": position})
    state = AppDashboardState(app)
    status = state.status()
    assert status["source"] == "app"
    assert status["positions_source"] == "live"
    assert status["positions"][0]["symbol"] == "BTCUSDT"
    assert status["positions"][0]["size"] == pytest.approx(0.5)
    assert status["positions"][0]["stop_loss"] == 95.0


def test_the_position_symbol_is_the_token_id_of_the_portfolio(audit: AuditStore):
    """The dashboard must show the symbol the exchange trades.

    The portfolio keys its positions by the token id, and the client sets that
    token id to the upper-case symbol.  The dashboard therefore shows exactly
    the symbol the orders were placed for.
    """
    portfolio = Portfolio(cash=Decimal("100"))
    portfolio.position("BTCUSDT")
    assert list(portfolio.positions) == ["BTCUSDT"]

    state = AppDashboardState(_FakeApp(audit, portfolio.positions))
    status = state.status()
    assert status["positions"][0]["symbol"] == portfolio.positions["BTCUSDT"].symbol


def test_the_audit_view_marks_its_positions_as_derived(audit: AuditStore):
    state = AuditDashboardState(audit, CandleProvider(_FakeClient()), symbols=["BTCUSDT"])
    status = state.status()
    assert status["source"] == "audit"
    assert status["positions_source"] == "derived"
    assert status["positions"][0]["derived"] is True
    assert status["equity"] is None
    # The fill of 0.5 and the sell of 0.25 leave a long of 0.25.
    assert status["positions"][0]["size"] == pytest.approx(0.25)


def test_the_candles_are_cached_for_a_short_while():
    client = _FakeClient([{"open_time": "1", "close_time": "2", "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "3"}])
    provider = CandleProvider(client, ttl_s=30.0)
    first = provider.candles("btcusdt", "15m", 10)
    second = provider.candles("BTCUSDT", "15m", 10)
    assert first == second
    assert len(client.calls) == 1
    assert first[0]["t"] == 1
    assert first[0]["c"] == 1.5


def test_a_failing_candle_fetch_does_not_raise():
    class _Broken:
        def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100) -> list[Any]:
            raise RuntimeError("no network")

    assert CandleProvider(_Broken()).candles("BTCUSDT", "15m", 10) == []


# -- HTTP API ---------------------------------------------------------------
@pytest.fixture()
def server(audit: AuditStore):
    """A running dashboard on a free port."""
    state = AuditDashboardState(audit, CandleProvider(_FakeClient()), symbols=["BTCUSDT"])
    dashboard = WebDashboard(state, host="127.0.0.1", port=_free_port())
    dashboard.start()
    yield dashboard
    dashboard.stop()


def _get(url: str) -> tuple[int, Any]:
    request = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body) if body else None


def test_the_page_is_served(server: WebDashboard):
    with urllib.request.urlopen(server.url, timeout=10) as response:
        assert response.status == 200
        body = response.read().decode("utf-8")
    assert "<canvas id=\"chart\"></canvas>" in body
    assert "与模型的对话" in body


def test_the_decision_cards_start_collapsed(server: WebDashboard):
    """A card shows only its header until the header is clicked."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    # The body of a card is hidden, and only an opened card shows it.
    assert ".card-body { display: none; }" in body
    assert ".card.open .card-body { display: block; }" in body
    # The header is the clickable part and carries the expand state.
    assert "role='button' tabindex='0' aria-expanded='" in body
    assert "class='chev'" in body
    assert "view.expanded[key]" in body
    assert "toggleCard(head)" in body
    # The opened state survives the poll that rebuilds the list.
    assert "restoreFocus(box, activeKey)" in body


def test_the_status_endpoint_reports_the_source(server: WebDashboard):
    status, payload = _get(f"{server.url}api/status")
    assert status == 200
    assert payload["source"] == "audit"
    assert payload["positions_source"] == "derived"


def test_the_candles_endpoint_returns_the_candles(server: WebDashboard):
    status, payload = _get(f"{server.url}api/candles?symbol=BTCUSDT&interval=15m&limit=10")
    assert status == 200
    assert payload["symbol"] == "BTCUSDT"
    assert payload["candles"][0]["o"] == 100.0


def test_the_markers_endpoint_only_returns_fills(server: WebDashboard):
    status, payload = _get(f"{server.url}api/markers?symbol=BTCUSDT")
    assert status == 200
    assert len(payload["markers"]) == 1
    assert payload["markers"][0]["side"] == "BUY"


def test_the_markers_endpoint_leaves_out_the_fills_outside_the_window(server: WebDashboard):
    """A fill without a candle in the window is reported, but not returned."""
    status, payload = _get(f"{server.url}api/markers?symbol=BTCUSDT")
    assert status == 200
    assert payload["total"] == 2       # the fill inside and the one outside
    assert len(payload["markers"]) == 1  # only the one inside the window
    assert payload["outside"] == 1


def test_the_markers_endpoint_uses_the_window_of_the_page(server: WebDashboard):
    """The page sends the window it shows - the fills must match it."""
    status, payload = _get(
        f"{server.url}api/markers?symbol=BTCUSDT&window_start=1700000000000&window_end=1700000899999"
    )
    assert status == 200
    assert len(payload["markers"]) == 1
    assert payload["outside"] == 1

    # A window that only holds the fill from long before the chart.
    status, payload = _get(
        f"{server.url}api/markers?symbol=BTCUSDT&window_start=0&window_end=2000000"
    )
    assert status == 200
    assert [marker["side"] for marker in payload["markers"]] == ["SELL"]
    assert payload["outside"] == 1


def test_an_incomplete_window_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/markers?symbol=BTCUSDT&window_start=1700000000000")
    assert status == 400
    assert "window_end" in payload["error"]


def test_a_broken_window_answers_400(server: WebDashboard):
    status, payload = _get(
        f"{server.url}api/markers?symbol=BTCUSDT&window_start=abc&window_end=1700000899999"
    )
    assert status == 400
    assert "window_start" in payload["error"]


def test_a_reversed_window_answers_400(server: WebDashboard):
    status, payload = _get(
        f"{server.url}api/markers?symbol=BTCUSDT&window_start=1700000899999&window_end=1700000000000"
    )
    assert status == 400
    assert "window_start" in payload["error"]


def test_the_conversations_endpoint_returns_the_decisions(server: WebDashboard):
    status, payload = _get(f"{server.url}api/conversations?limit=5")
    assert status == 200
    assert payload["decisions"][0]["decision_id"] == "d1"


def test_the_conversations_endpoint_reports_the_token_totals(server: WebDashboard):
    """The panel needs the token usage of the model, not only the messages."""
    status, payload = _get(f"{server.url}api/conversations?symbol=BTCUSDT&limit=5")
    assert status == 200
    totals = payload["token_totals"]
    assert totals["scope"] == "symbol"
    assert totals["symbol"] == "BTCUSDT"
    assert totals["decisions"] == 1
    assert totals["prompt_tokens"] == 10
    assert totals["completion_tokens"] == 20
    assert totals["total_tokens"] == 30


def test_the_conversation_panel_shows_the_token_total(server: WebDashboard):
    """The page sums the tokens of the model and says which scope it uses."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    assert 'id="feed-tokens"' in body
    assert "Token 合计" in body
    # The scope of the sum is part of the page, not an implicit detail.
    assert "renderTokenTotals()" in body
    assert "token_totals" in body


def test_the_token_total_is_written_with_short_units(server: WebDashboard):
    """A six-digit token count is unreadable as raw digits, so the panel uses K/M/B."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    assert "function compact(" in body
    # The three units the user asked for are the ones in use.
    for unit in ('"K"', '"M"', '"B"'):
        assert unit in body
    # The counter of decisions stays short as well.
    assert "compact(totals.total_tokens)" in body
    assert "compact(totals.prompt_tokens)" in body
    assert "compact(totals.completion_tokens)" in body
    assert "compact(totals.decisions)" in body


def _extract_function(source: str, name: str) -> str:
    """Return the body of a JavaScript function defined in `source`."""
    start = source.find("function " + name + "(")
    assert start >= 0, name
    depth = 0
    for index in range(source.index("{", start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError("unbalanced function: " + name)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_short_unit_conversion_uses_the_expected_values(server: WebDashboard, tmp_path):
    """The real `compact()` of the page is executed, so the units cannot drift."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    function = _extract_function(body, "compact")
    cases = [0, 999, 1000, 1500, 999999, 1000000, 1045395, 1680973, 1000000000, 2500000000]
    script = tmp_path / "compact_check.js"
    script.write_text(
        "const compact = " + function + ";\n"
        "const cases = " + json.dumps(cases) + ";\n"
        "console.log(JSON.stringify(cases.map((v) => compact(v))));\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(shutil.which("node")), str(script)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == [
        "0", "999", "1K", "1.5K", "1M", "1M", "1.05M", "1.68M", "1B", "2.5B",
    ]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_anchored_scroll_position_keeps_the_same_card_in_view(server: WebDashboard, tmp_path):
    """The real anchor helpers of the page are executed with a stubbed DOM."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    capture = _extract_function(body, "captureAnchor")
    restore = _extract_function(body, "restoreAnchor")
    anchored = _extract_function(body, "anchoredScrollTop")
    script = tmp_path / "anchor_check.js"
    script.write_text(
        capture + "\n" + restore + "\n" + anchored + "\n"
        + """
function card(key, top, bottom) {
  return { getAttribute: (name) => (name === 'data-key' ? key : null),
           getBoundingClientRect: () => ({ top: top, bottom: bottom }) };
}
function box(cards, top) {
  return { scrollTop: 0,
           getBoundingClientRect: () => ({ top: top, bottom: top + 600 }),
           querySelectorAll: () => cards };
}
const out = [];
// The panel starts 100px below the top of the window.  The first card is
// above the view, the second one straddles the top edge of the panel: it is
// the anchor, 70px below the top edge.
const cards = [card('a', -300, -240), card('b', 170, 270), card('c', 310, 410)];
const b = box(cards, 100);
b.scrollTop = 300;
const anchor = captureAnchor(b);
out.push({ step: 'capture', key: anchor.key, offset: anchor.offset, scrollTop: anchor.scrollTop });
// The list is rebuilt: the same cards sit 120px lower now.  With a scrollTop
// of zero the anchored card is drawn 490px down inside the content.
const moved = [card('a', 120, 180), card('b', 590, 690), card('c', 730, 830)];
const b2 = box(moved, 100);
b2.scrollTop = 0;
restoreAnchor(b2, anchor);
out.push({ step: 'restore', scrollTop: b2.scrollTop });
// The anchored card is gone (the filter changed): the raw position is the
// best guess that is left.
const b3 = box([card('z', 100, 150)], 100);
b3.scrollTop = 0;
restoreAnchor(b3, anchor);
out.push({ step: 'fallback', scrollTop: b3.scrollTop });
out.push({ step: 'clamp', value: anchoredScrollTop(10, 400) });
console.log(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(shutil.which("node")), str(script)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    steps = {item["step"]: item for item in json.loads(result.stdout.strip())}
    # The anchor is the card that is still visible, not the one above it.
    assert steps["capture"]["key"] == "b"
    assert steps["capture"]["offset"] == 70
    # The card was 120px lower after the rebuild: 490 - 70 = 420.
    assert steps["restore"]["scrollTop"] == 420
    # The anchored card disappeared: the previous raw position is kept.
    assert steps["fallback"]["scrollTop"] == 300
    # A position above the top of the content is clamped to zero.
    assert steps["clamp"]["value"] == 0


def test_the_feed_does_not_scroll_the_panel_when_a_card_is_opened(server: WebDashboard):
    """The panel must not scroll on its own: no native anchor, no bare focus."""
    with urllib.request.urlopen(server.url, timeout=10) as response:
        body = response.read().decode("utf-8")
    # The browser scroll anchoring is switched off, the script owns the position.
    assert "overflow-anchor: none" in body
    # The focus must not scroll the header into view.
    assert "focus({ preventScroll: true })" in body
    # The position is restored from the anchored card, not from a raw offset.
    assert "captureAnchor(box)" in body
    assert "restoreAnchor(box, anchor)" in body
    # A click records the position and puts it back if the browser moved it.
    assert "scrollBeforeClick" in body
    assert "if (previous !== null && box.scrollTop !== previous)" in body
    # The native focus on mousedown is suppressed, and the header is focused
    # by hand after the toggle.
    assert "event.preventDefault()" in body
    assert "focusWithoutScroll(head)" in body


def test_the_payload_is_json_serialisable(server: WebDashboard):
    for route in ("api/status", "api/candles?symbol=BTCUSDT", "api/markers?symbol=BTCUSDT", "api/conversations", "api/events", "api/config"):
        status, payload = _get(f"{server.url}{route}")
        assert status == 200, route
        assert json.dumps(payload)  # must not raise


def test_an_unknown_route_answers_404(server: WebDashboard):
    status, payload = _get(f"{server.url}api/nope")
    assert status == 404
    assert "error" in payload


def test_a_missing_symbol_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/candles")
    assert status == 400
    assert "symbol" in payload["error"]


def test_an_invalid_limit_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/candles?symbol=BTCUSDT&limit=abc")
    assert status == 400
    assert "limit" in payload["error"]


def test_a_negative_limit_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/markers?symbol=BTCUSDT&limit=-5")
    assert status == 400
    assert "limit" in payload["error"]


def test_an_invalid_interval_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/candles?symbol=BTCUSDT&interval=7x")
    assert status == 400
    assert "interval" in payload["error"]


def test_an_invalid_symbol_answers_400(server: WebDashboard):
    status, payload = _get(f"{server.url}api/candles?symbol=../../etc/passwd")
    assert status == 400
    assert "symbol" in payload["error"]


def test_a_post_is_refused(server: WebDashboard):
    request = urllib.request.Request(f"{server.url}api/status", data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 405
    except urllib.error.HTTPError as exc:
        assert exc.code == 405


# -- lifecycle --------------------------------------------------------------
def test_the_server_thread_stops(server: WebDashboard):
    assert server.running
    port = server.port
    server.stop()
    assert not server.running
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(2.0)
        with pytest.raises(OSError):
            sock.connect(("127.0.0.1", port))


def test_the_dashboard_is_stopped_before_the_audit_store_is_closed(tmp_path, settings: Settings):
    """The dashboard reads the audit store - it must be stopped first."""
    from grokbot.app import build_app

    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.web.enabled = True
    settings.web.port = _free_port()
    app = build_app(settings)
    app.start_web()
    assert app.web_url

    order: list[str] = []
    original_close = app.audit.close

    def close() -> None:
        # The web dashboard must already be down at this point.
        order.append("audit")
        assert app.web_url == ""
        original_close()

    app.audit.close = close  # type: ignore[method-assign]
    app.shutdown()
    assert order == ["audit"]
    assert app.web_url == ""


def test_the_audit_store_can_be_opened_read_only(tmp_path):
    path = tmp_path / "audit.sqlite"
    store = AuditStore(str(path))
    store.log_decision(
        AIDecisionLog(
            decision_id="d1",
            timestamp=1.0,
            symbol="BTCUSDT",
            model_name="m",
            prompt_version="v1",
            input_summary="{}",
            raw_response="{}",
            action="HOLD",
        )
    )
    store.close()

    reader = AuditStore(str(path), read_only=True)
    try:
        assert len(reader.decisions(limit=10)) == 1
    finally:
        reader.close()


def test_a_missing_audit_database_yields_an_empty_read_only_store(tmp_path):
    reader = AuditStore(str(tmp_path / "missing.sqlite"), read_only=True)
    try:
        assert reader.decisions(limit=10) == []
        assert reader.orders(limit=10) == []
    finally:
        reader.close()
    assert not (tmp_path / "missing.sqlite").exists()


#: The schema of an audit file written before the conversations were recorded.
OLD_SCHEMA = """
CREATE TABLE decisions (
    decision_id TEXT PRIMARY KEY, timestamp REAL NOT NULL, symbol TEXT NOT NULL,
    model_name TEXT NOT NULL, prompt_version TEXT NOT NULL, input_summary TEXT NOT NULL,
    raw_response TEXT NOT NULL, action TEXT NOT NULL, latency_s REAL NOT NULL,
    prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL, trace_id TEXT NOT NULL
);
CREATE TABLE risk_evaluations (
    decision_id TEXT PRIMARY KEY, passed INTEGER NOT NULL, rejected_reasons TEXT NOT NULL,
    approved_qty REAL NOT NULL, approved_leverage REAL NOT NULL, timestamp REAL NOT NULL
);
CREATE TABLE orders (
    client_order_id TEXT PRIMARY KEY, exchange_order_id TEXT NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, order_type TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL,
    status TEXT NOT NULL, filled_qty REAL NOT NULL, avg_fill_price REAL NOT NULL,
    pnl REAL NOT NULL, timestamp REAL NOT NULL
);
CREATE TABLE system_events (
    event_id TEXT PRIMARY KEY, timestamp REAL NOT NULL, kind TEXT NOT NULL,
    message TEXT NOT NULL, context TEXT NOT NULL
);
"""


def test_an_old_audit_database_can_be_opened_read_only(tmp_path):
    """An audit file of an older version must still open (and stay readable).

    It has neither the conversations nor the decision id of the orders, so the
    dashboard has to cope with the missing columns and tables instead of
    answering with a server error.
    """
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO decisions VALUES ('d1', 1.0, 'BTCUSDT', 'm', 'v1', '{}', '{}',"
            " 'HOLD', 0.5, 10, 20, 't1')"
        )
        conn.execute(
            "INSERT INTO orders VALUES ('c1', 'e1', 'BTCUSDT', 'BUY', 'LIMIT', 1.0, 100.0,"
            " 'FILLED', 1.0, 99.0, 0.0, 2.0)"
        )
        conn.commit()
    finally:
        conn.close()

    reader = AuditStore(str(path), read_only=True)
    try:
        assert len(reader.decisions(limit=10)) == 1
        assert len(reader.orders(limit=10)) == 1
        assert reader.orders(limit=10)[0].get("decision_id", "") == ""
        # The missing table must not raise.
        assert reader.model_messages("d1") == []
        counts = reader.counts()
        assert counts["orders"] == 1
        assert counts["model_messages"] == 0
    finally:
        reader.close()


def test_the_dashboard_serves_an_old_audit_database(tmp_path):
    """The endpoints must answer instead of failing on an older audit file."""
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO decisions VALUES ('d1', 1.0, 'BTCUSDT', 'm', 'v1', '{}', '{}',"
            " 'HOLD', 0.5, 10, 20, 't1')"
        )
        conn.execute(
            "INSERT INTO orders VALUES ('c1', 'e1', 'BTCUSDT', 'BUY', 'LIMIT', 1.0, 100.0,"
            " 'FILLED', 1.0, 99.0, 0.0, 2.0)"
        )
        conn.commit()
    finally:
        conn.close()

    reader = AuditStore(str(path), read_only=True)
    state = AuditDashboardState(reader, CandleProvider(_FakeClient()), symbols=["BTCUSDT"])
    dashboard = WebDashboard(state, host="127.0.0.1", port=_free_port())
    dashboard.start()
    try:
        status, payload = _get(f"{dashboard.url}api/conversations?limit=5")
        assert status == 200
        assert payload["decisions"][0]["decision_id"] == "d1"
        # The old file has no conversations.
        assert payload["decisions"][0]["messages"] == []
        status, payload = _get(f"{dashboard.url}api/markers?symbol=BTCUSDT")
        assert status == 200
        assert payload["total"] == 1
        status, payload = _get(f"{dashboard.url}api/status")
        assert status == 200
        assert payload["positions"][0]["size"] == pytest.approx(1.0)
    finally:
        dashboard.stop()
        reader.close()


# -- both trade directions ---------------------------------------------------
def _two_sided_audit(tmp_path) -> AuditStore:
    """An audit store with a filled buy *and* a filled sell inside the window."""
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    for client_id, side, price, timestamp in (
        ("b1", "BUY", 99.5, 1700000100.0),
        ("s1", "SELL", 104.5, 1700000300.0),
    ):
        store.log_order(
            OrderRecord(
                client_order_id=client_id,
                exchange_order_id=f"e-{client_id}",
                symbol="BTCUSDT",
                side=side,
                order_type="LIMIT",
                qty=0.5,
                price=price,
                status="FILLED",
                filled_qty=0.5,
                avg_fill_price=price,
                pnl=0.0,
                timestamp=timestamp,
                decision_id="d1",
            )
        )
    return store


def test_a_filled_sell_inside_the_window_is_a_sell_point():
    """Both directions have to survive the window filter."""
    markers = markers_from_orders(
        [
            {"side": "BUY", "filled_qty": 0.5, "avg_fill_price": 99.5, "timestamp": 1700000100.0},
            {"side": "SELL", "filled_qty": 0.5, "avg_fill_price": 104.5, "timestamp": 1700000300.0},
        ]
    )
    assert [marker["side"] for marker in markers] == ["BUY", "SELL"]
    kept, outside = markers_in_window(markers, [CANDLE])
    assert [marker["side"] for marker in kept] == ["BUY", "SELL"]
    assert outside == 0


def test_the_markers_endpoint_returns_both_directions(tmp_path):
    """The chart has to get the buys and the sells of the window."""
    store = _two_sided_audit(tmp_path)
    try:
        state = AuditDashboardState(store, CandleProvider(_FakeClient()), symbols=["BTCUSDT"])
        dashboard = WebDashboard(state, host="127.0.0.1", port=_free_port())
        dashboard.start()
        try:
            status, payload = _get(f"{dashboard.url}api/markers?symbol=BTCUSDT")
            assert status == 200
            assert [marker["side"] for marker in payload["markers"]] == ["BUY", "SELL"]
            assert payload["outside"] == 0
            assert payload["total"] == 2
        finally:
            dashboard.stop()
    finally:
        store.close()


def test_the_app_mode_status_endpoint_reports_the_live_position(audit: AuditStore):
    """A running bot answers with its own portfolio, not with the order log."""
    portfolio = Portfolio(cash=Decimal("100"))
    position = portfolio.position("BTCUSDT")
    position.size = Decimal("0.25")
    position.avg_price = Decimal("47722.49")
    state = AppDashboardState(_FakeApp(audit, portfolio.positions))
    dashboard = WebDashboard(state, host="127.0.0.1", port=_free_port())
    dashboard.start()
    try:
        status, payload = _get(f"{dashboard.url}api/status")
        assert status == 200
        assert payload["source"] == "app"
        assert payload["positions_source"] == "live"
        assert [item["symbol"] for item in payload["positions"]] == ["BTCUSDT"]
        assert payload["positions"][0]["size"] == pytest.approx(0.25)
        # The live position is not the derived one.
        assert payload["positions"][0].get("derived") is not True
    finally:
        dashboard.stop()
