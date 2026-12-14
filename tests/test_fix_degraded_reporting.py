"""A degraded decision has to be explainable: reason, tokens and wording.

The dashboard used to show a bare ``DEGRADED`` label and a generic
"未进入风控链路" sentence, and the token totals silently ignored the round
that timed out.  These tests pin the fixed behaviour:

1. the decision timeout covers the HTTP retry budget (a retry that would
   have succeeded is no longer thrown away),
2. the reason of a degraded decision is stored and shown,
3. the tokens of a model call that outlived the decision timeout are
   written back instead of being counted as zero.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from grokbot.app import TradingApp
from grokbot.audit import AIDecisionLog, AuditStore
from grokbot.config import ConfigError, RiskConfig, Settings
from grokbot.decision import DecisionEngine, DecisionOutcome
from grokbot.errors import decision_timeout_reason, merge_reason
from grokbot.llm.grok import DecisionResult
from grokbot.models import MarketSnapshot, OrderBook
from grokbot.strategy.base import Action, Signal
from grokbot.web.state import conversations_from_audit

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "grokbot" / "web" / "static"


@pytest.fixture()
def tmp_settings(settings, tmp_path):
    """Settings that write their audit database into the temporary folder."""
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return settings


# -- helpers -----------------------------------------------------------------


class FakeClient:
    """Exchange client double (never used by these tests)."""

    def get_books(self, symbols, depth: int = 20) -> dict[str, OrderBook]:
        return {}

    def symbol_filters(self, symbol: str) -> dict[str, Any]:
        return {}

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100) -> list[dict]:
        return []

    def has_credentials(self) -> bool:
        return False


class SlowGrokClient:
    """Model double that answers after ``delay`` seconds."""

    def __init__(self, delay: float = 0.2, result: DecisionResult | None = None):
        self.delay = delay
        self.result = result or DecisionResult(
            decision=None,
            raw={},
            prompt_tokens=3309,
            completion_tokens=342,
            error="",
        )
        self.config = type("Cfg", (), {"timeout_s": 1.0, "decision_timeout_s": 0})()

    def decide(self, request) -> DecisionResult:
        time.sleep(self.delay)
        return self.result


def snapshot(symbol: str = "BTCUSDT") -> MarketSnapshot:
    snap = MarketSnapshot(symbol=symbol)
    snap.bid = 40.0
    snap.ask = 41.0
    snap.price = 40.5
    return snap


def hold_outcome(symbol: str = "BTCUSDT", error: str = "", decision_id: str = "d1") -> DecisionOutcome:
    return DecisionOutcome(
        symbol=symbol,
        degraded=True,
        error=error,
        decision_id=decision_id,
        signal=Signal(
            action=Action.HOLD,
            token_id=symbol,
            reason="decision unavailable",
            strategy="grok",
        ),
    )


# -- 1. the decision timeout covers the HTTP retry budget ---------------------


def test_the_decision_timeout_is_derived_from_the_http_retry_budget():
    settings = Settings()
    settings.grok.timeout_s = 15.0
    settings.network.max_retries = 3
    settings.network.backoff_max_s = 8.0

    budget = settings.model_request_budget_s()
    # Four attempts of 15s plus the back-off of three retries.
    assert budget == pytest.approx(15.0 * 4 + 8.0 * 3)
    # 0 means "derive it", so the decision is never shorter than the budget.
    assert settings.grok.decision_timeout_s == 0
    assert settings.decision_timeout_s > budget


def test_a_decision_timeout_below_the_retry_budget_is_a_configuration_error():
    settings = Settings()
    settings.grok.timeout_s = 15.0
    settings.network.max_retries = 3
    settings.grok.decision_timeout_s = settings.model_request_budget_s() - 1

    with pytest.raises(ConfigError):
        settings.validate()


def test_an_explicit_decision_timeout_is_used_as_it_is():
    settings = Settings()
    settings.grok.timeout_s = 15.0
    settings.network.max_retries = 3
    settings.grok.decision_timeout_s = 120.0

    settings.validate()
    assert settings.decision_timeout_s == 120.0


def test_the_engine_prefers_the_decision_timeout_of_the_configuration():
    client = SlowGrokClient()
    client.config = type("Cfg", (), {"timeout_s": 1.0, "decision_timeout_s": 42.0})()

    engine = DecisionEngine(client, RiskConfig())
    assert engine.timeout_s == 42.0


# -- 2. the reason of a degraded decision is recorded ------------------------


def test_the_audit_store_records_the_degrade_reason(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    try:
        store.log_decision(
            AIDecisionLog(
                decision_id="d1",
                timestamp=time.time(),
                symbol="ETHUSDT",
                model_name="m",
                action="DEGRADED",
                error="timeout after 30s",
            )
        )
        rows = store.decisions()
        assert rows[0]["error"] == "timeout after 30s"
        assert rows[0]["action"] == "DEGRADED"
    finally:
        store.close()


def test_the_audit_store_migrates_an_old_database(tmp_path):
    """A database written before the column existed keeps working."""
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, timestamp REAL NOT NULL,"
        " symbol TEXT NOT NULL, model_name TEXT NOT NULL, prompt_version TEXT NOT NULL,"
        " input_summary TEXT NOT NULL, raw_response TEXT NOT NULL, action TEXT NOT NULL,"
        " latency_s REAL NOT NULL, prompt_tokens INTEGER NOT NULL,"
        " completion_tokens INTEGER NOT NULL, trace_id TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO decisions VALUES ('d1', 1.0, 'ETHUSDT', 'm', 'v1', '{}', '',"
        " 'DEGRADED', 30.0, 0, 0, 'd1')"
    )
    conn.commit()
    conn.close()

    store = AuditStore(str(path))
    try:
        rows = store.decisions()
        assert rows[0]["decision_id"] == "d1"
        assert rows[0]["error"] == ""
    finally:
        store.close()


def test_the_app_records_the_degrade_reason(tmp_settings):
    app = TradingApp(tmp_settings, client=FakeClient(), decision_engine=None)
    try:
        app._audit_decision(hold_outcome(error="timeout after 30s"), snapshot())
        rows = app.audit.decisions()
        assert rows[0]["action"] == "DEGRADED"
        assert rows[0]["error"] == "timeout after 30s"
    finally:
        app.audit.close()


def test_the_dashboard_reports_the_degrade_reason(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    try:
        store.log_decision(
            AIDecisionLog(
                decision_id="d1",
                timestamp=time.time(),
                symbol="ETHUSDT",
                model_name="m",
                action="DEGRADED",
                error="timeout after 30s",
            )
        )
        conversations = conversations_from_audit(store, None, 10)
        assert conversations[0]["error"] == "timeout after 30s"
    finally:
        store.close()


# -- 3. the tokens of an abandoned call are not lost -------------------------


def test_the_late_usage_corrects_the_recorded_tokens(tmp_path):
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    try:
        store.log_decision(
            AIDecisionLog(
                decision_id="d1",
                timestamp=time.time(),
                symbol="ETHUSDT",
                model_name="m",
                action="DEGRADED",
                error=decision_timeout_reason(30.0),
            )
        )
        assert store.update_decision_usage("d1", 3309, 342, "timeout after 30.0s calling POST")
        row = store.decisions()[0]
        assert row["prompt_tokens"] == 3309
        assert row["completion_tokens"] == 342
        # The placeholder is replaced by the precise reason.
        assert "calling POST" in row["error"]

        # A vaguer later reason does not overwrite a precise one.
        store.update_decision_usage("d1", 3309, 342, "timeout after 30s")
        assert "calling POST" in store.decisions()[0]["error"]
    finally:
        store.close()


def test_a_precise_reason_replaces_the_timeout_placeholder(tmp_path):
    """The placeholder must not hide the reason the abandoned call failed with."""
    store = AuditStore(str(tmp_path / "audit.sqlite"))
    try:
        store.log_decision(
            AIDecisionLog(
                decision_id="d1",
                timestamp=time.time(),
                symbol="ETHUSDT",
                model_name="m",
                action="DEGRADED",
                error=decision_timeout_reason(120.0),
            )
        )
        # "HTTP 429 ..." is shorter than the placeholder but far more precise.
        assert store.update_decision_usage("d1", 3309, 342, "HTTP 429 rate limited")
        assert store.decisions()[0]["error"] == "HTTP 429 rate limited"
    finally:
        store.close()


def test_the_reason_merging_keeps_the_more_informative_one():
    # The placeholder always yields to a specific reason.
    assert merge_reason(decision_timeout_reason(120.0), "HTTP 429 rate limited") == (
        "HTTP 429 rate limited"
    )
    # A specific reason is never replaced by a vaguer one.
    assert merge_reason("HTTP 429 rate limited", "late model call failed: boom") == (
        "HTTP 429 rate limited"
    )
    # Two specific reasons: the longer one carries more information.
    assert merge_reason("HTTP 429", "timeout after 30.0s calling POST") == (
        "timeout after 30.0s calling POST"
    )
    # An empty reason never overwrites anything.
    assert merge_reason("HTTP 429", "") == "HTTP 429"
    assert merge_reason("", "HTTP 429") == "HTTP 429"


def test_a_timed_out_decision_reports_its_late_tokens():
    reported: list[tuple[str, int, int, str]] = []
    client = SlowGrokClient(delay=0.2)
    engine = DecisionEngine(
        client,
        RiskConfig(),
        timeout_s=0.05,
        usage_sink=lambda *args: reported.append(args),  # type: ignore[arg-type]
    )

    outcome = engine.decide("BTCUSDT", snapshot(), None)
    assert outcome.degraded is True
    assert "timeout" in outcome.error

    deadline = time.time() + 3.0
    while not reported and time.time() < deadline:
        time.sleep(0.02)

    assert reported, "the result of the abandoned call was not reported"
    decision_id, prompt_tokens, completion_tokens, _error = reported[0]
    assert decision_id == outcome.decision_id
    assert prompt_tokens == 3309
    assert completion_tokens == 342


def test_the_app_merges_the_pending_usage_into_the_recorded_decision(tmp_settings):
    app = TradingApp(tmp_settings, client=FakeClient(), decision_engine=None)
    try:
        # The late result arrives before the decision is written.
        app._late_usage["d1"] = (3309, 342, "timeout after 30.0s calling POST")
        app._audit_decision(hold_outcome(error="timeout after 30s"), snapshot())
        row = app.audit.decisions()[0]
        assert row["prompt_tokens"] == 3309
        assert row["completion_tokens"] == 342
    finally:
        app.audit.close()


# -- 4. the wording of the dashboard -----------------------------------------


def test_the_dashboard_separates_a_degraded_decision_from_a_hold():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "降级：没有产生可执行订单，风控未被咨询" in html
    assert "未产生可执行订单，风控未被咨询" in html
    assert "降级原因" in html
    # The ambiguous sentence is gone: it also appeared for plain HOLDs.
    assert "未进入风控链路" not in html
