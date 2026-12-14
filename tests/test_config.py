"""Configuration loading and validation."""
from __future__ import annotations

import pytest

from grokbot.config import RiskConfig, Settings, WebConfig
from grokbot.errors import ConfigError


def write_config(tmp_path, text: str):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_are_valid():
    settings = Settings()
    assert settings.validate() is settings
    assert settings.risk.bankroll > 0
    assert settings.mode == "paper"


def test_load_yaml_roundtrip(tmp_path):
    path = write_config(
        tmp_path,
        """
mode: simulation
risk:
  bankroll: 250.0
  max_total_exposure: 0.4
strategy:
  name: momentum
  params:
    lookback: 3
""",
    )
    settings = Settings.load(path)
    assert settings.mode == "simulation"
    assert settings.risk.bankroll == 250.0
    assert settings.risk.max_total_exposure == 0.4
    assert settings.strategy.name == "momentum"
    assert settings.strategy.params == {"lookback": 3}


def test_unknown_key_is_rejected(tmp_path):
    path = write_config(tmp_path, "risk:\n  not_a_real_limit: 1\n")
    with pytest.raises(ConfigError):
        Settings.load(path)


def test_invalid_exposure_is_rejected(tmp_path):
    path = write_config(tmp_path, "risk:\n  max_total_exposure: 1.5\n")
    with pytest.raises(ConfigError):
        Settings.load(path)


def test_position_limit_cannot_exceed_total_exposure():
    config = RiskConfig(max_position_per_market=0.9, max_total_exposure=0.5)
    with pytest.raises(ConfigError):
        config.validate()


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / "nope.yaml")


def test_environment_overrides(monkeypatch, tmp_path):
    path = write_config(tmp_path, "mode: paper\nrisk:\n  bankroll: 100.0\n")
    monkeypatch.setenv("GrokBot_MODE", "simulation")
    monkeypatch.setenv("GrokBot_BANKROLL", "777.0")
    settings = Settings.load(path)
    assert settings.mode == "simulation"
    assert settings.risk.bankroll == 777.0


def test_proxy_environment_override(monkeypatch, tmp_path):
    path = write_config(tmp_path, "mode: paper\n")
    monkeypatch.setenv("GROKBOT_PROXY", "http://127.0.0.1:7890")
    settings = Settings.load(path)
    assert settings.network.proxy == "http://127.0.0.1:7890"


def test_staleness_must_exceed_poll_interval(tmp_path):
    path = write_config(
        tmp_path,
        "market_data:\n  poll_interval_s: 10\n  max_staleness_s: 5\n",
    )
    with pytest.raises(ConfigError):
        Settings.load(path)


def test_the_web_defaults_to_a_local_dashboard():
    config = WebConfig()
    assert config.enabled is False
    assert config.host == "127.0.0.1"
    assert config.port == 8787


def test_the_web_section_is_read_from_the_yaml(tmp_path):
    path = write_config(
        tmp_path,
        "web:\n  enabled: true\n  host: \"0.0.0.0\"\n  port: 9000\n  refresh_interval_s: 5.0\n",
    )
    settings = Settings.load(path)
    assert settings.web.enabled is True
    assert settings.web.host == "0.0.0.0"
    assert settings.web.port == 9000
    assert settings.web.refresh_interval_s == 5.0


def test_an_invalid_web_port_is_rejected():
    with pytest.raises(ConfigError):
        WebConfig(port=0).validate()


def test_a_non_positive_refresh_interval_is_rejected():
    with pytest.raises(ConfigError):
        WebConfig(refresh_interval_s=0).validate()


def test_the_web_environment_overrides(monkeypatch, tmp_path):
    path = write_config(tmp_path, "mode: paper\n")
    monkeypatch.setenv("GROKBOT_WEB_ENABLED", "1")
    monkeypatch.setenv("GROKBOT_WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("GROKBOT_WEB_PORT", "9911")
    settings = Settings.load(path)
    assert settings.web.enabled is True
    assert settings.web.port == 9911