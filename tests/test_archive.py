"""Archiving the audit database (``--new``) behaviour."""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from grokbot.archive import archive_audit_database
from grokbot.audit import AIDecisionLog, AuditStore, OrderRecord, RiskEvaluation
from grokbot.errors import AuditDatabaseBusy


def _seed(path: Path) -> None:
    """Fill the audit database with one decision, its conversation and one order."""
    store = AuditStore(str(path))
    store.log_decision(
        AIDecisionLog(
            decision_id="d1",
            timestamp=1.0,
            symbol="BTCUSDT",
            model_name="MiniMax-M2.7",
            action="BUY",
            prompt_tokens=10,
            completion_tokens=20,
        )
    )
    store.log_model_messages("d1", [{"role": "user", "content": "buy?"}])
    store.log_risk(RiskEvaluation(decision_id="d1", passed=True))
    store.log_order(
        OrderRecord(
            client_order_id="o1",
            symbol="BTCUSDT",
            side="BUY",
            status="FILLED",
            filled_qty=0.01,
            avg_fill_price=100.0,
            decision_id="d1",
        )
    )
    store.close()


def _counts(path: Path) -> dict[str, int]:
    store = AuditStore(str(path))
    try:
        return store.counts()
    finally:
        store.close()


def test_the_archive_keeps_the_old_records_and_empties_the_live_database(tmp_path):
    db = tmp_path / "audit.sqlite"
    _seed(db)

    result = archive_audit_database(db)

    assert result.archived is True
    assert result.archive_path is not None and result.archive_path.exists()
    assert result.archive_path.parent == tmp_path / "archive"
    assert result.counts["decisions"] == 1
    assert result.counts["model_messages"] == 1
    assert result.counts["orders"] == 1
    assert result.counts["risk_evaluations"] == 1

    # The archive still holds everything...
    archived = _counts(result.archive_path)
    assert archived["decisions"] == 1
    assert archived["model_messages"] == 1
    assert archived["orders"] == 1
    # ...and the database the bot writes to is empty.
    live = _counts(db)
    assert live["decisions"] == 0
    assert live["model_messages"] == 0
    assert live["orders"] == 0
    assert live["risk_evaluations"] == 0


def test_archiving_a_missing_database_does_nothing(tmp_path):
    db = tmp_path / "audit.sqlite"

    result = archive_audit_database(db)

    assert result.archived is False
    assert result.archive_path is None
    assert "no audit database" in result.reason
    assert not (tmp_path / "archive").exists()


def test_archiving_an_empty_database_creates_no_archive(tmp_path):
    db = tmp_path / "audit.sqlite"
    AuditStore(str(db)).close()

    result = archive_audit_database(db)

    assert result.archived is False
    assert "already empty" in result.reason
    assert not (tmp_path / "archive").exists()


def test_a_database_that_is_locked_by_another_process_is_not_archived(tmp_path):
    import sqlite3

    db = tmp_path / "audit.sqlite"
    _seed(db)

    holder = sqlite3.connect(db, isolation_level=None, timeout=2.0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(AuditDatabaseBusy):
            archive_audit_database(db)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    # The refused archive changed nothing.
    assert _counts(db)["decisions"] == 1
    assert not (tmp_path / "archive").exists()


def test_the_archive_name_carries_a_timestamp(tmp_path):
    db = tmp_path / "audit.sqlite"
    _seed(db)

    result = archive_audit_database(db)

    assert result.archive_path is not None
    assert result.archive_path.name.startswith("audit-")
    assert result.archive_path.suffix == ".sqlite"
    stamp = result.archive_path.stem.removeprefix("audit-")
    assert len(stamp) == 15  # YYYYMMDD-HHMMSS
    assert stamp[8] == "-"


def test_two_archives_in_the_same_second_do_not_overwrite_each_other(tmp_path):
    db = tmp_path / "audit.sqlite"
    _seed(db)

    first = archive_audit_database(db, now=1_700_000_000.0)
    _seed(db)
    second = archive_audit_database(db, now=1_700_000_000.0)

    assert first.archive_path != second.archive_path
    assert first.archive_path.exists()
    assert second.archive_path.exists()


def test_the_parser_accepts_the_new_flag():
    from grokbot.cli import build_parser

    parser = build_parser()
    for command in ("paper", "live", "web"):
        args = parser.parse_args([command, "--new"])
        assert args.new is True
        assert parser.parse_args([command]).new is False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_json(url: str, timeout: float = 2.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def test_the_new_dashboard_shows_no_previous_interactions(tmp_path):
    """`grokbot web --new` serves an empty history to the browser."""
    from grokbot.cli import main

    db = tmp_path / "audit.sqlite"
    _seed(db)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mode: paper\nmonitoring:\n  audit_db_path: {db}\n",
        encoding="utf-8",
    )
    port = _free_port()

    worker = threading.Thread(
        target=main,
        args=(
            [
                "--config",
                str(config),
                "web",
                "--new",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--duration",
                "12",
            ],
        ),
        daemon=True,
    )
    worker.start()

    payload: dict = {}
    markers: dict = {}
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            payload = _get_json(f"http://127.0.0.1:{port}/api/conversations")
            break
        except (urllib.error.URLError, OSError, ConnectionError):
            time.sleep(0.2)
    # The buy and sell points are fed by the (now empty) order log.
    try:
        markers = _get_json(f"http://127.0.0.1:{port}/api/markers?symbol=BTCUSDT")
    except (urllib.error.URLError, OSError, ConnectionError, ValueError):
        markers = {}
    worker.join(timeout=15)

    assert payload, "the dashboard did not answer"
    assert payload["decisions"] == []
    assert payload["token_totals"]["total_tokens"] == 0
    assert payload["token_totals"]["decisions"] == 0
    # The archive kept the old session.
    archives = list((tmp_path / "archive").glob("*.sqlite"))
    assert len(archives) == 1
    assert _counts(archives[0])["decisions"] == 1

    if markers:
        assert markers["markers"] == []
        assert markers["total"] == 0


def test_the_paper_command_archives_before_it_starts_the_bot(tmp_path, monkeypatch):
    """`grokbot paper --new` empties the history before the bot can write to it."""
    import grokbot.app as app_module
    from grokbot.cli import main

    db = tmp_path / "audit.sqlite"
    _seed(db)
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mode: paper\nmonitoring:\n  audit_db_path: {db}\n",
        encoding="utf-8",
    )

    observed: dict = {}

    class _FakeApp:
        def run(self, duration_s=None, max_iterations=None):
            observed["counts_at_start"] = _counts(db)
            return type("Status", (), {"__dict__": {}})()

    monkeypatch.setattr(app_module, "build_app", lambda settings, **kwargs: _FakeApp())
    exit_code = main(
        ["--config", str(config), "paper", "--new", "--duration", "1"]
    )

    assert exit_code == 0
    # The bot saw an empty database right from the start.
    assert observed["counts_at_start"]["decisions"] == 0
    assert observed["counts_at_start"]["model_messages"] == 0
    assert observed["counts_at_start"]["orders"] == 0
    # The previous session is in the archive.
    archives = list((tmp_path / "archive").glob("*.sqlite"))
    assert len(archives) == 1
    assert _counts(archives[0])["decisions"] == 1
