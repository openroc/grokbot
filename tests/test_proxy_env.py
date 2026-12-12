"""Proxy routing, ``.env`` loading and model-endpoint compatibility.

Covers the pieces that let a deployment reach Binance through an outbound
proxy while the model gateway stays on the LAN:

* ``.env`` loading and precedence (real environment wins),
* proxy resolution for the shared network layer and for the model layer,
* the ``doctor`` connectivity probe actually using the configured proxy,
* JSON extraction from reasoning models and the JSON-schema flavour that
  OpenAI-compatible gateways accept.
"""
from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

import pytest

from grokbot import app as app_module
from grokbot.config import (
    GrokConfig,
    Settings,
    _merge_env,
    _parse_dotenv,
    load_dotenv,
    resolve_grok_proxy,
    resolve_proxy,
)
from grokbot.errors import ConfigError
from grokbot.http import build_session
from grokbot.llm.schema import (
    DECISION_JSON_SCHEMA,
    DecisionError,
    extract_json_object,
    strip_reasoning,
)

PROXY = "socks5://127.0.0.1:1080"


# -- .env ------------------------------------------------------------------

def test_parse_dotenv_handles_quotes_export_and_comments(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "\n".join(
            [
                "# a comment",
                "PLAIN=value",
                'QUOTED="quoted value"',
                "SINGLE='single value'",
                "export EXPORTED=exported",
                "TRAILING=value # trailing comment",
                "MALFORMED",
            ]
        ),
        encoding="utf-8",
    )
    values = _parse_dotenv(path)
    assert values["PLAIN"] == "value"
    assert values["QUOTED"] == "quoted value"
    assert values["SINGLE"] == "single value"
    assert values["EXPORTED"] == "exported"
    assert values["TRAILING"] == "value"
    assert "MALFORMED" not in values


def test_load_dotenv_does_not_override_real_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROKBOT_PROXY", raising=False)
    monkeypatch.setenv("GROKBOT_MODEL", "from-environment")
    (tmp_path / ".env").write_text(
        "GROKBOT_PROXY=" + PROXY + "\nGROKBOT_MODEL=from-file\n", encoding="utf-8"
    )
    applied = load_dotenv()
    assert applied["GROKBOT_PROXY"] == PROXY
    # The real environment wins over the file.
    assert os.environ["GROKBOT_MODEL"] == "from-environment"
    assert os.environ["GROKBOT_PROXY"] == PROXY
    monkeypatch.delenv("GROKBOT_PROXY", raising=False)


def test_load_dotenv_override_replaces_existing_value(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GROKBOT_MODEL", "from-environment")
    (tmp_path / ".env").write_text("GROKBOT_MODEL=from-file\n", encoding="utf-8")
    load_dotenv(override=True)
    assert os.environ["GROKBOT_MODEL"] == "from-file"
    monkeypatch.delenv("GROKBOT_MODEL", raising=False)


def test_settings_load_reads_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROKBOT_PROXY", raising=False)
    (tmp_path / ".env").write_text("GROKBOT_PROXY=" + PROXY + "\n", encoding="utf-8")
    settings = Settings.load()
    assert settings.network.proxy == PROXY
    monkeypatch.delenv("GROKBOT_PROXY", raising=False)


# -- proxy resolution ------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "  ", "none", "None", "direct", "off", "no"])
def test_resolve_proxy_treats_disabled_values_as_no_proxy(value):
    assert resolve_proxy(value) is None


def test_resolve_proxy_keeps_a_real_proxy():
    assert resolve_proxy(PROXY) == PROXY
    assert resolve_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"


def test_resolve_grok_proxy_prefers_the_model_layer_setting():
    settings = Settings()
    settings.network.proxy = PROXY
    settings.grok.proxy = ""
    assert resolve_grok_proxy(settings) == PROXY

    settings.grok.proxy = "none"
    assert resolve_grok_proxy(settings) is None

    settings.grok.proxy = "http://127.0.0.1:7890"
    assert resolve_grok_proxy(settings) == "http://127.0.0.1:7890"


def test_build_session_inherits_and_overrides_the_proxy():
    settings = Settings()
    settings.network.proxy = PROXY
    inherited = build_session(settings)
    assert inherited.proxy == PROXY
    assert inherited.session.proxies["https"] == PROXY

    disabled = build_session(settings, proxy="")
    assert disabled.proxy is None
    assert disabled.session.proxies == {}

    other = build_session(settings, proxy="http://127.0.0.1:7890")
    assert other.proxy == "http://127.0.0.1:7890"


# -- environment overrides for the model endpoint --------------------------

def test_merge_env_applies_the_model_endpoint_overrides(monkeypatch):
    monkeypatch.setenv("GROKBOT_XAI_BASE_URL", "http://192.168.3.80:4000/v1")
    monkeypatch.setenv("GROKBOT_XAI_PROXY", "none")
    monkeypatch.setenv("GROKBOT_XAI_MAX_TOKENS", "2048")
    monkeypatch.setenv("GROKBOT_XAI_API_KEY", "secret-value")
    monkeypatch.delenv("XAI_API_KEY", raising=False)

    settings = _merge_env({})
    assert settings.grok.base_url == "http://192.168.3.80:4000/v1"
    assert settings.grok.proxy == "none"
    assert settings.grok.max_tokens == 2048
    # The key is exported under the variable name the client reads.
    assert os.environ["XAI_API_KEY"] == "secret-value"
    monkeypatch.delenv("XAI_API_KEY", raising=False)


def test_grok_base_url_allows_http_only_for_private_hosts():
    GrokConfig(base_url="https://api.x.ai/v1").validate()
    GrokConfig(base_url="http://192.168.3.80:4000/v1").validate()
    GrokConfig(base_url="http://localhost:4000/v1").validate()
    with pytest.raises(ConfigError):
        GrokConfig(base_url="http://api.example.com/v1").validate()
    with pytest.raises(ConfigError):
        GrokConfig(base_url="ftp://api.x.ai/v1").validate()


# -- the doctor connectivity probe -----------------------------------------

class _FakeClient:
    """Stand-in for :class:`BinanceClient` that records the session."""

    instances: list["_FakeClient"] = []

    def __init__(self, base_url: str = "", session=None, **kwargs):
        self.base_url = base_url
        self.session = session
        _FakeClient.instances.append(self)

    def has_credentials(self) -> bool:
        return False

    def get_ticker_price(self, symbol: str) -> Decimal:
        return Decimal("47664.69")


def test_doctor_probe_uses_the_configured_proxy(monkeypatch, settings, tmp_path):
    _FakeClient.instances = []
    monkeypatch.setattr(app_module, "BinanceClient", _FakeClient)
    settings.network.proxy = PROXY
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")

    report = app_module.doctor(settings, check_network=True)

    check = next(c for c in report["checks"] if c["name"] == "binance-api")
    assert check["ok"] is True
    assert _FakeClient.instances, "the probe never created a client"
    session = _FakeClient.instances[-1].session
    assert session is not None, "the probe must reuse a proxy-aware session"
    assert session.proxy == PROXY


def test_doctor_offline_does_not_open_a_session(monkeypatch, settings, tmp_path):
    _FakeClient.instances = []
    monkeypatch.setattr(app_module, "BinanceClient", _FakeClient)
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")

    report = app_module.doctor(settings, check_network=False)

    assert report["ok"] is True
    assert not any(c["name"] == "binance-api" for c in report["checks"])


# -- model response parsing -------------------------------------------------

def test_strip_reasoning_removes_the_think_block():
    raw = '<think>I should buy because...</think>\n\n{"action": "BUY"}'
    assert strip_reasoning(raw) == '{"action": "BUY"}'


def test_strip_reasoning_handles_a_truncated_block():
    raw = '{"action": "BUY"}<think>the model was cut off here'
    assert strip_reasoning(raw) == '{"action": "BUY"}'


def test_extract_json_object_tolerates_fences_and_prose():
    raw = (
        "<think>reasoning</think>\n\nHere is the decision:\n"
        "```json\n{\"action\": \"BUY\", \"symbol\": \"BTCUSDT\"}\n```"
    )
    assert extract_json_object(raw) == {"action": "BUY", "symbol": "BTCUSDT"}


def test_extract_json_object_ignores_braces_inside_strings():
    raw = '{"action": "BUY", "rationale": "close the } brace and the { one"}'
    data = extract_json_object(raw)
    assert data["action"] == "BUY"
    assert data["rationale"] == "close the } brace and the { one"


def test_extract_json_object_rejects_a_non_json_answer():
    with pytest.raises(DecisionError):
        extract_json_object("<think>only prose</think>no json here")


def test_decision_schema_avoids_union_type_arrays():
    """Union ``type`` arrays are rejected by several OpenAI-compatible gateways."""
    for name, spec in DECISION_JSON_SCHEMA["properties"].items():
        assert not isinstance(spec.get("type"), list), f"{name} uses a union type"
        if "anyOf" in spec:
            for branch in spec["anyOf"]:
                assert isinstance(branch["type"], str)
    nullable = DECISION_JSON_SCHEMA["properties"]["stop_loss"]
    assert {branch["type"] for branch in nullable["anyOf"]} == {"number", "null"}


# -- the model layer uses its own route ------------------------------------

def test_app_grok_session_bypasses_the_proxy_when_configured(settings):
    settings.network.proxy = PROXY
    settings.grok.proxy = "none"
    app = app_module.TradingApp(settings, client=_FakeClient(), broker=object())
    grok_session = app._grok_session()
    assert grok_session.proxy is None
    assert grok_session is not app.session

    settings.grok.proxy = ""
    assert app._grok_session() is app.session
