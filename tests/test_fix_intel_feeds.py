"""News feed wiring: per-purpose proxy, feed naming and the doctor feed probe.

The news layer got its own route (``intel.proxy``) because the model gateway
usually lives in the LAN and must not go through a proxy, while a news site
may only be reachable through one.  The feed sources are also named after
their host (instead of ``feed-0``) so that a failing source is identifiable
in the logs and in the ``doctor`` report.  A single unreachable feed is a
warning, not a broken environment.
"""
from __future__ import annotations

import pytest

from grokbot import app as app_module
from grokbot.config import IntelConfig, Settings, _merge_env

PROXY = "socks5://127.0.0.1:1080"
OTHER_PROXY = "http://127.0.0.1:7890"

FEEDS = [
    "https://cointelegraph.com/rss",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
]


# -- feed naming ------------------------------------------------------------

def test_feed_name_uses_the_host_without_the_www_prefix():
    assert app_module._feed_name("https://cointelegraph.com/rss", 0) == "cointelegraph.com"
    assert app_module._feed_name("https://www.coindesk.com/rss", 1) == "coindesk.com"


def test_feed_name_falls_back_to_the_index_when_the_host_is_unknown():
    assert app_module._feed_name("not-a-url", 3) == "feed-3"


def test_news_aggregator_names_the_sources_after_their_host():
    settings = Settings()
    settings.intel.feeds = list(FEEDS)
    aggregator = app_module.build_news_aggregator(settings, session=None)
    assert [source.name for source in aggregator.sources] == [
        "cointelegraph.com",
        "coindesk.com",
    ]
    assert [source.url for source in aggregator.sources] == FEEDS


# -- the news route ---------------------------------------------------------

def test_intel_proxy_defaults_to_inheriting_the_network_proxy():
    assert IntelConfig().proxy == ""


def test_merge_env_applies_the_news_proxy_override(monkeypatch):
    monkeypatch.setenv("GROKBOT_INTEL_PROXY", OTHER_PROXY)
    settings = _merge_env({})
    assert settings.intel.proxy == OTHER_PROXY
    monkeypatch.delenv("GROKBOT_INTEL_PROXY", raising=False)


def test_news_session_is_always_its_own_session(settings, tmp_path):
    """The news layer never shares the exchange session: own timeout, own retries."""
    settings.network.proxy = ""
    settings.intel.proxy = ""
    app = _make_app(settings, tmp_path)
    session = app._news_session()
    assert session is not app.session
    assert session.timeout_s == settings.intel.request_timeout_s
    assert session.max_retries == settings.intel.max_retries
    assert session in app._owned_sessions


def test_news_session_gets_its_own_route_when_the_proxy_differs(settings, tmp_path):
    settings.network.proxy = PROXY
    settings.intel.proxy = OTHER_PROXY
    app = _make_app(settings, tmp_path)
    session = app._news_session()
    assert session is not app.session
    assert session.proxy == OTHER_PROXY
    assert session in app._owned_sessions


def test_news_session_inherits_the_network_proxy(settings, tmp_path):
    settings.network.proxy = PROXY
    settings.intel.proxy = ""
    app = _make_app(settings, tmp_path)
    session = app._news_session()
    assert session.proxy == PROXY
    assert session.max_retries == settings.intel.max_retries


def test_a_dead_feed_cannot_stall_the_trading_loop(settings, tmp_path):
    """A feed gets its own small retry budget, never the network one."""
    settings.network.max_retries = 3
    settings.intel.request_timeout_s = 5.0
    settings.intel.max_retries = 1
    session = app_module.build_news_session(settings)
    assert session.max_retries == 1
    assert session.timeout_s == 5.0


def test_no_news_session_is_opened_without_a_configured_feed(settings, tmp_path):
    settings.intel.enabled = False
    settings.intel.feeds = []
    app = _make_app(settings, tmp_path)
    assert app._owned_sessions == []
    assert app.news.sources == []


def test_shutdown_closes_the_auxiliary_news_session(settings, monkeypatch, tmp_path):
    settings.network.proxy = PROXY
    settings.intel.proxy = OTHER_PROXY
    app = _make_app(settings, tmp_path)
    session = app._news_session()
    closed: list[object] = []
    monkeypatch.setattr(session, "close", lambda: closed.append(session))
    app.shutdown()
    assert closed == [session]


def test_cli_news_session_uses_the_dedicated_news_transport():
    from grokbot import cli as cli_module

    settings = Settings()
    settings.network.proxy = PROXY
    settings.intel.proxy = OTHER_PROXY
    session = cli_module._news_session(settings)
    assert session.proxy == OTHER_PROXY
    assert session.max_retries == settings.intel.max_retries
    assert session.timeout_s == settings.intel.request_timeout_s
    session.close()


# -- the feed transport -----------------------------------------------------

def test_news_session_asks_for_a_feed_content_type(settings):
    """The feeds are RSS documents, not JSON."""
    settings.network.proxy = ""
    session = app_module.build_news_session(settings)
    try:
        assert "application/rss+xml" in session.session.headers["Accept"]
    finally:
        session.close()


def test_the_shared_session_still_asks_for_json(settings):
    """The model route keeps its JSON content type."""
    from grokbot.http import build_session

    session = build_session(settings)
    try:
        assert session.session.headers["Accept"] == "application/json"
    finally:
        session.close()


# -- the idle keep-alive connection -----------------------------------------
#
# A paper run on 2026-12-13 showed that every RSS source timed out (15 s read
# timeout) in one round out of two.  The cause was the keep-alive connection
# pool: the digest is refreshed every ``intel.refresh_interval_s`` (300 s), so
# the connection idles for a full interval, the upstream closes it in the
# meantime, and the pooled session hands the dead connection back to the next
# request.  The read then only fails when it runs into the timeout.  A session
# that closes the connection after every request does not have a stale
# connection to reuse.


def test_the_news_session_closes_the_connection_after_every_request(settings):
    """The news session must not reuse a connection that idled for a full round."""
    settings.network.proxy = ""
    session = app_module.build_news_session(settings)
    try:
        assert session.session.headers["Connection"] == "close"
    finally:
        session.close()


def test_the_shared_session_keeps_its_pooled_connections(settings):
    """The header is news-only: Binance and the model gateway keep their pool."""
    from grokbot.http import build_session

    session = build_session(settings)
    try:
        assert session.session.headers.get("Connection") != "close"
    finally:
        session.close()


def test_news_route_prefers_the_intel_proxy(settings):
    settings.network.proxy = PROXY
    settings.intel.proxy = OTHER_PROXY
    assert app_module.news_route(settings) == OTHER_PROXY


def test_news_route_inherits_the_network_proxy(settings):
    settings.network.proxy = PROXY
    settings.intel.proxy = ""
    assert app_module.news_route(settings) == PROXY


def test_a_socks5_route_resolves_the_host_name_locally():
    """``socks5://`` resolves the host locally, ``socks5h://`` at the proxy."""
    assert app_module.uses_local_dns("socks5://127.0.0.1:1080") is True
    assert app_module.uses_local_dns("socks5h://127.0.0.1:1080") is False
    assert app_module.uses_local_dns("http://127.0.0.1:7890") is False
    assert app_module.uses_local_dns(None) is False


# -- the doctor feed probe --------------------------------------------------

#: A minimal but *valid* RSS document: the doctor probe parses the body with
#: the production parser, so a well formed feed has to be served here.
FEED_BODY = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<rss version="2.0"><channel><title>Example</title>'
    "<item><title>Bitcoin pushes higher</title>"
    "<link>https://example.test/btc-1</link>"
    "<guid>https://example.test/btc-1</guid>"
    "<pubDate>Mon, 08 Dec 2026 10:00:00 GMT</pubDate>"
    "<description>BTC news</description></item>"
    "</channel></rss>"
)

#: What a bot check looks like: HTTP 200, but not a feed at all.
CHALLENGE_BODY = "<html><head><title>Just a moment...</title></head><body/></html>"


class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = FEED_BODY) -> None:
        self.status_code = status_code
        self.text = text


class _FakeSession:
    """Stand-in for :class:`ResilientSession` used by the doctor probe."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.proxy = kwargs.get("proxy")
        self.closed = False

    def get(self, url: str, **kwargs):
        behaviour = _FEED_BEHAVIOUR.get(url)
        if behaviour is None:
            return _FakeResponse()
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour

    def close(self) -> None:
        self.closed = True


_FEED_BEHAVIOUR: dict[str, object] = {}


class _FakeClient:
    """Stand-in for :class:`BinanceClient` that never touches the network."""

    def __init__(self, base_url: str = "", session=None, **kwargs) -> None:
        self.base_url = base_url
        self.session = session

    def has_credentials(self) -> bool:
        return False

    def get_ticker_price(self, symbol: str):
        from decimal import Decimal

        return Decimal("47664.69")

    def symbol_filters(self, symbol: str) -> dict[str, float]:
        return {
            "tick_size": 0.01,
            "step_size": 0.00001,
            "min_qty": 0.00001,
            "min_notional": 5.0,
        }


@pytest.fixture(autouse=True)
def _clean_feed_behaviour():
    _FEED_BEHAVIOUR.clear()
    yield
    _FEED_BEHAVIOUR.clear()


def _make_app(settings, tmp_path):
    """Build a trading app that keeps its audit database out of the repo."""
    settings.monitoring.audit_db_path = str(tmp_path / "audit.sqlite")
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return app_module.TradingApp(settings, client=_FakeClient(), broker=object())


def _doctor(settings, monkeypatch, tmp_path):
    monkeypatch.setattr(app_module, "BinanceClient", _FakeClient)
    monkeypatch.setattr(app_module, "ResilientSession", _FakeSession)
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")
    return app_module.doctor(settings, check_network=True)


def test_doctor_probes_every_configured_feed(settings, monkeypatch, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    report = _doctor(settings, monkeypatch, tmp_path)

    names = [c["name"] for c in report["checks"]]
    assert "feed-cointelegraph.com" in names
    assert "feed-coindesk.com" in names
    assert report["warnings"] == []


def test_doctor_reports_an_unreachable_feed_as_a_warning_only(settings, monkeypatch, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    _FEED_BEHAVIOUR["https://www.coindesk.com/arc/outboundfeeds/rss/"] = RuntimeError(
        "connection timed out"
    )

    report = _doctor(settings, monkeypatch, tmp_path)

    failed = next(c for c in report["checks"] if c["name"] == "feed-coindesk.com")
    assert failed["ok"] is False
    assert "RuntimeError" in failed["detail"]
    assert report["warnings"] == ["feed-coindesk.com"]
    # One broken feed must not flip the whole environment check.
    assert report["ok"] is True


def test_doctor_does_not_probe_feeds_when_the_intel_layer_is_off(settings, monkeypatch, tmp_path):
    settings.intel.enabled = False
    settings.intel.feeds = list(FEEDS)
    report = _doctor(settings, monkeypatch, tmp_path)

    names = [c["name"] for c in report["checks"]]
    assert not any(name.startswith("feed-") for name in names)


def test_doctor_does_not_probe_feeds_without_a_configured_source(settings, monkeypatch, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = []
    report = _doctor(settings, monkeypatch, tmp_path)

    names = [c["name"] for c in report["checks"]]
    assert not any(name.startswith("feed-") for name in names)
    assert report["ok"] is True


def test_doctor_probes_the_feeds_through_the_news_route(monkeypatch, settings, tmp_path):
    """The probe must use ``intel.proxy`` - the route the trading loop uses."""
    settings.intel.enabled = True
    settings.intel.feeds = [FEEDS[0]]
    settings.network.proxy = PROXY
    settings.intel.proxy = OTHER_PROXY

    created: list[_FakeSession] = []

    class _RecordingSession(_FakeSession):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            created.append(self)

    monkeypatch.setattr(app_module, "BinanceClient", _FakeClient)
    monkeypatch.setattr(app_module, "ResilientSession", _RecordingSession)
    settings.monitoring.kill_switch_path = str(tmp_path / "kill_switch.json")

    app_module.doctor(settings, check_network=True)

    assert [session.proxy for session in created] == [PROXY, OTHER_PROXY]


def test_doctor_warns_when_the_feed_route_resolves_the_names_locally(
    settings, monkeypatch, tmp_path
):
    """A "socks5://" feed route breaks every feed on a filtered local DNS."""
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    settings.network.proxy = PROXY

    report = _doctor(settings, monkeypatch, tmp_path)

    check = next(c for c in report["checks"] if c["name"] == "intel-route")
    assert check["ok"] is False
    assert "socks5h" in check["detail"]
    assert "intel-route" in report["warnings"]
    # A wrong route is worth reporting but must not fail the environment check.
    assert report["ok"] is True


def test_doctor_accepts_a_route_that_resolves_the_names_remotely(
    settings, monkeypatch, tmp_path
):
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    settings.network.proxy = "socks5h://127.0.0.1:1080"

    report = _doctor(settings, monkeypatch, tmp_path)

    check = next(c for c in report["checks"] if c["name"] == "intel-route")
    assert check["ok"] is True
    assert "socks5h" in check["detail"]
    assert "intel-route" not in report["warnings"]


def test_doctor_does_not_report_a_route_when_the_news_layer_is_off(
    settings, monkeypatch, tmp_path
):
    settings.intel.enabled = False
    settings.intel.feeds = list(FEEDS)
    report = _doctor(settings, monkeypatch, tmp_path)

    names = [c["name"] for c in report["checks"]]
    assert "intel-route" not in names


def test_doctor_reports_a_challenge_page_as_a_warning(settings, monkeypatch, tmp_path):
    """HTTP 200 with a bot check is reachable but useless - it must not be "ok"."""
    settings.intel.enabled = True
    settings.intel.feeds = [FEEDS[0]]
    _FEED_BEHAVIOUR[FEEDS[0]] = _FakeResponse(200, CHALLENGE_BODY)

    report = _doctor(settings, monkeypatch, tmp_path)

    check = next(c for c in report["checks"] if c["name"] == "feed-cointelegraph.com")
    assert check["ok"] is False
    assert "no parsable item" in check["detail"]
    assert report["warnings"] == ["feed-cointelegraph.com"]
    assert report["ok"] is True


def test_doctor_reports_the_number_of_parsed_items(settings, monkeypatch, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = [FEEDS[0]]

    report = _doctor(settings, monkeypatch, tmp_path)

    check = next(c for c in report["checks"] if c["name"] == "feed-cointelegraph.com")
    assert check["ok"] is True
    assert "1 item(s)" in check["detail"]


# -- the news digest is refreshed, not frozen --------------------------------


def test_the_news_digest_is_refreshed_after_the_refresh_interval(
    settings, monkeypatch, tmp_path
):
    """A successful fetch must not freeze the digest for the whole process."""
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    app = _make_app(settings, tmp_path)

    calls = {"n": 0}

    class _CountingNews:
        def collect(self):
            calls["n"] += 1
            return [object()]

        def relevant(self, items, symbol):
            return items

    app.news = _CountingNews()

    clock = {"t": 1000.0}
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock["t"])

    app._refresh_news()
    assert calls["n"] == 1

    # Inside the refresh interval the cached digest is reused ...
    clock["t"] += settings.intel.refresh_interval_s / 2
    app._refresh_news()
    assert calls["n"] == 1

    # ... but a non-empty cache must not stop the next refresh.
    clock["t"] += settings.intel.refresh_interval_s
    app._refresh_news()
    assert calls["n"] == 2


def test_the_news_digest_is_refetched_after_a_failed_round(settings, monkeypatch, tmp_path):
    """A failed round must not block the retry."""
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    app = _make_app(settings, tmp_path)

    calls = {"n": 0}

    class _FailingNews:
        def collect(self):
            calls["n"] += 1
            raise RuntimeError("feed is down")

        def relevant(self, items, symbol):
            return items

    app.news = _FailingNews()

    clock = {"t": 1000.0}
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock["t"])

    assert app._refresh_news() == []
    clock["t"] += settings.intel.refresh_interval_s
    assert app._refresh_news() == []
    assert calls["n"] == 2


# -- the status reports the feed count --------------------------------------

def test_status_reports_the_number_of_configured_feeds(settings, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    app = _make_app(settings, tmp_path)
    status = app.status()
    assert status.intel_feeds == 2
    assert status.intel_enabled is True


def test_status_separates_the_switch_from_the_feed_count(settings, tmp_path):
    settings.intel.enabled = True
    settings.intel.feeds = []
    app = _make_app(settings, tmp_path)
    status = app.status()
    assert status.intel_feeds == 0
    assert status.intel_enabled is False


# -- the shipped configuration ----------------------------------------------

def test_shipped_configuration_enables_the_news_feeds():
    from pathlib import Path

    import yaml

    config_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    intel = raw["intel"]
    assert intel["enabled"] is True
    assert len(intel["feeds"]) == 4
    assert any("cointelegraph" in url for url in intel["feeds"])
    assert any("coindesk" in url for url in intel["feeds"])
    # The redundant sources keep the news context alive when the rate limited
    # CoinDesk feed drops out of a round.
    assert any("decrypt.co" in url for url in intel["feeds"])
    assert any("theblock.co" in url for url in intel["feeds"])


def test_shipped_configuration_uses_a_lookback_that_keeps_the_slow_sources():
    """A 2 h window empties the context: the slow sources publish a few times a day."""
    from pathlib import Path

    import yaml

    config_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["intel"]["lookback_minutes"] == 1440


# -- the news refresh interval is a configuration value -----------------------


def test_the_news_refresh_interval_defaults_to_five_minutes():
    """Fetching every 60 s hammered the feeds 15x harder than they are read."""
    assert IntelConfig().refresh_interval_s == 300.0


def test_the_news_refresh_interval_comes_from_the_configuration(
    settings, monkeypatch, tmp_path
):
    """The digest must not be re-fetched before the configured interval."""
    settings.intel.enabled = True
    settings.intel.feeds = list(FEEDS)
    settings.intel.refresh_interval_s = 900.0
    app = _make_app(settings, tmp_path)

    calls = {"n": 0}

    class _CountingNews:
        def collect(self):
            calls["n"] += 1
            return [object()]

        def relevant(self, items, symbol):
            return items

    app.news = _CountingNews()

    clock = {"t": 1000.0}
    monkeypatch.setattr(app_module.time, "monotonic", lambda: clock["t"])

    app._refresh_news()
    assert calls["n"] == 1

    # 60 s would have been a refresh with the old hard coded constant.
    clock["t"] += 60.0
    app._refresh_news()
    assert calls["n"] == 1

    clock["t"] += 900.0
    app._refresh_news()
    assert calls["n"] == 2


def test_a_non_positive_news_refresh_interval_is_rejected():
    from grokbot.config import ConfigError

    with pytest.raises(ConfigError):
        IntelConfig(refresh_interval_s=0.0).validate()
    with pytest.raises(ConfigError):
        IntelConfig(refresh_interval_s=-1.0).validate()


def test_the_shipped_configuration_slows_the_news_fetches_down():
    """60 s per feed and hour is what pushed CoinDesk into the 429 window."""
    from pathlib import Path

    import yaml

    config_path = Path(__file__).resolve().parents[1] / "config" / "config.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["intel"]["refresh_interval_s"] == 300.0
