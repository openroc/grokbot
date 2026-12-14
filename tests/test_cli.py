"""CLI behaviour."""
from __future__ import annotations

import json
from pathlib import Path

from grokbot.cli import main


def test_simulate_command_writes_json(tmp_path, capsys):
    out = tmp_path / "sim.json"
    exit_code = main(
        [
            "--config",
            "config/config.yaml",
            "simulate",
            "--scenario",
            "calm",
            "--seed",
            "7",
            "--steps",
            "50",
            "--out",
            str(out),
        ]
    )
    assert exit_code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["metrics"]["final_equity"] > 0
    assert payload["books_processed"] == 50
    assert "metrics" in payload


def test_simulate_is_reproducible(tmp_path, capsys):
    results = []
    for _ in range(2):
        main(
            [
                "--config",
                "config/config.yaml",
                "simulate",
                "--scenario",
                "volatile",
                "--seed",
                "13",
                "--steps",
                "80",
            ]
        )
        results.append(json.loads(capsys.readouterr().out))
    assert results[0]["metrics"] == results[1]["metrics"]


def test_doctor_offline_runs(capsys):
    exit_code = main(["--config", "config/config.yaml", "doctor", "--offline"])
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload["checks"], list)
    assert exit_code in (0, 1)


def test_live_requires_confirmation(capsys):
    exit_code = main(["--config", "config/config.yaml", "live"])
    assert exit_code == 3
    assert "real money" in capsys.readouterr().err


def test_kill_switch_status_and_toggle(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mode: paper\nmonitoring:\n  kill_switch_path: {tmp_path / 'kill.json'}\n",
        encoding="utf-8",
    )
    assert main(["--config", str(config), "kill-switch", "status"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["engaged"] is False

    assert main(["--config", str(config), "kill-switch", "engage", "--reason", "test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["engaged"] is True
    assert payload["reason"] == "test"

    assert main(["--config", str(config), "kill-switch", "release"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["engaged"] is False


def test_alerts_test_is_a_dry_run(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        "mode: paper\nalerts:\n  dry_run: true\n  notify_on:\n    - decision\n",
        encoding="utf-8",
    )
    assert main(["--config", str(config), "alerts-test", "--kind", "decision"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True


def test_decisions_command_lists_the_audit_store(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mode: paper\nmonitoring:\n  audit_db_path: {tmp_path / 'audit.sqlite'}\n",
        encoding="utf-8",
    )
    assert main(["--config", str(config), "decisions"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 0


def test_replay_without_decisions_fails_cleanly(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(
        f"mode: paper\nmonitoring:\n  audit_db_path: {tmp_path / 'audit.sqlite'}\n",
        encoding="utf-8",
    )
    exit_code = main(["--config", str(config), "replay"])
    assert exit_code == 2
    assert "no recorded decisions" in capsys.readouterr().err


def test_the_web_command_serves_the_dashboard(tmp_path, capsys):
    """`grokbot web` starts the dashboard and stops it again."""
    import socket
    import urllib.request

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    exit_code = main(
        [
            "--config",
            "config/config.yaml",
            "web",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--duration",
            "3",
        ]
    )
    assert exit_code == 0
    assert "127.0.0.1" in capsys.readouterr().out


def test_the_web_command_is_registered():
    from grokbot.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["web", "--port", "9001"])
    assert args.command == "web"
    assert args.port == 9001


def test_paper_accepts_the_web_flag():
    from grokbot.cli import build_parser

    parser = build_parser()
    args = parser.parse_args(["paper", "--web"])
    assert args.web is True