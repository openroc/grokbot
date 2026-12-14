"""Configuration model.

Settings come from a YAML file (``config/config.yaml`` by default), are
overridden by environment variables, and are validated on load so that a
broken configuration fails fast at start-up rather than mid-trade.

Environment overrides
---------------------
``GROKBOT_MODE``            ``paper`` | ``live`` | ``backtest`` | ``simulation``
``GROKBOT_CONFIG``          path to the YAML config
``GROKBOT_BANKROLL``        starting bankroll in quote currency (USDT)
``GROKBOT_SYMBOLS``         comma separated list of trading symbols
``GROKBOT_LOG_LEVEL``       DEBUG | INFO | WARNING | ERROR
``GROKBOT_LOG_FILE``        log file path
``GROKBOT_DB_PATH``         market-data recorder database
``GROKBOT_PROXY``           proxy for all HTTP calls
``GROKBOT_MODEL``           Grok model id, e.g. ``grok-4.7``
``GROKBOT_XAI_API_KEY``     xAI API key (read at call time, never persisted here)
``GROKBOT_XAI_BASE_URL``    chat-completions base URL of an OpenAI-compatible endpoint
``GROKBOT_FEISHU_WEBHOOK``  Feishu/Lark bot webhook for alerts
``GROKBOT_ALERT_WEBHOOK``   generic webhook for error-monitoring alerts
``GROKBOT_DRY_RUN``         ``1`` keeps outbound alerts on the log only

A ``.env`` file in the working directory (or in the repository root) is
loaded automatically; values already present in the real environment win.
The file is git-ignored, so secrets never reach the repository.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .errors import ConfigError

DEFAULT_CONFIG_PATH = Path("config/config.yaml")

TRIGGER_MODES = ("paper", "live", "backtest", "simulation")

#: Environment variables that must never be written to a log or a report.
SECRET_ENV_HINTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")


# Explicit field types.  The module uses ``from __future__ import annotations``,
# so runtime annotations are strings; an explicit map keeps coercion simple and
# avoids evaluating annotations.
FIELD_TYPES: dict[str, dict[str, Any]] = {
    "NetworkConfig": {
        "exchange_host": str, "data_host": str, "request_timeout_s": float, "max_retries": int,
        "backoff_base_s": float, "backoff_max_s": float, "rate_limit_per_s": float,
        "circuit_failure_threshold": int, "circuit_reset_s": float,
        "rate_limit_cooldown_s": float, "rate_limit_cooldown_max_s": float,
        "proxy": str, "user_agent": str,
    },
    "MarketDataConfig": {
        "poll_interval_s": float, "max_staleness_s": float, "record": bool,
        "db_path": str, "history_window": int, "book_depth": int, "kline_interval": str,
        "kline_limit": int,
    },
    "StrategyConfig": {"name": str, "params": dict},
    "RiskConfig": {
        "bankroll": float, "risk_per_trade": float, "max_position_per_market": float,
        "max_total_exposure": float, "max_daily_loss": float, "max_drawdown": float,
        "min_cash_reserve": float, "max_orders_per_minute": int, "max_orders_per_day": int,
        "max_open_orders": int, "max_price_deviation": float,
        "min_order_size": float, "max_order_size": float, "stop_loss_pct": float,
        "max_book_participation": float, "max_leverage": float, "require_stop_loss": bool,
        "min_confidence": float, "cooldown_after_stop_s": float, "size_quantum": float,
        "min_order_notional": float,
    },
    "ExecutionConfig": {
        "order_timeout_s": float, "cancel_on_timeout": bool, "max_attempts": int,
        "retry_backoff_s": float, "duplicate_window_s": float, "price_tick": float,
        "slippage_bps": float, "latency_ms_mean": float, "latency_ms_std": float,
        "partial_fill_ratio": float, "paper_fill_ratio": float,
    },
    "MonitoringConfig": {
        "log_level": str, "log_file": str, "json_logs": bool, "error_threshold": int,
        "error_window_s": float, "alert_webhook": str, "heartbeat_interval_s": float,
        "audit_db_path": str, "kill_switch_path": str,
    },
    "WebConfig": {
        "enabled": bool, "host": str, "port": int, "refresh_interval_s": float,
        "candle_interval": str, "candle_limit": int, "max_decisions": int,
        "cache_ttl_s": float,
    },
    "GrokConfig": {
        "enabled": bool, "base_url": str, "model": str, "api_key_env": str,
        "temperature": float, "max_tokens": int, "timeout_s": float,
        "decision_timeout_s": float,
        "max_tool_rounds": int, "daily_token_budget": int, "enable_live_search": bool,
        "conversation_id": str, "system_prompt": str, "price_band_pct": float,
        "proxy": str,
    },
    "TriggerConfig": {
        "interval_s": float, "event_price_move_pct": float, "event_atr_spike": float,
        "event_news": bool, "min_eval_interval_s": float, "max_evaluations_per_hour": int,
        "position_pnl_threshold_pct": float, "enabled": bool,
    },
    "IntelConfig": {
        "enabled": bool, "feeds": list, "lookback_minutes": int, "max_items": int,
        "request_timeout_s": float, "use_grok_sentiment": bool, "min_relevance": float,
        "refresh_interval_s": float,
        "max_retries": int, "fetch_workers": int,
        "proxy": str,
    },
    "AlertConfig": {
        "feishu_webhook": str, "telegram_bot_token": str, "telegram_chat_id": str,
        "slack_webhook": str, "dry_run": bool, "notify_on": list, "timeout_s": float,
    },
}


def _coerce(value: Any, target_type: Any) -> Any:
    """Best-effort conversion of a YAML/env value into the annotated type."""
    if value is None:
        return None
    if target_type is bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)
    if target_type is int:
        return int(value)
    if target_type is float:
        return float(value)
    if target_type is str:
        return str(value)
    if target_type in (dict, list):
        if not isinstance(value, target_type):
            raise ConfigError(f"expected {target_type.__name__}, got {type(value).__name__}")
        return value
    return value


def build_dataclass(cls: type, data: Mapping[str, Any]) -> Any:
    """Instantiate a dataclass from a mapping, rejecting unknown keys."""
    known = {f.name for f in fields(cls)}
    types = FIELD_TYPES.get(cls.__name__, {})
    kwargs: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if key not in known:
            raise ConfigError(f"unknown configuration key '{key}' for {cls.__name__}")
        kwargs[key] = _coerce(value, types.get(key, str))
    return cls(**kwargs)


@dataclass
class NetworkConfig:
    """HTTP transport tuning."""

    exchange_host: str = "https://api.binance.com"
    data_host: str = "https://api.binance.com"
    request_timeout_s: float = 10.0
    max_retries: int = 3
    backoff_base_s: float = 0.5
    backoff_max_s: float = 8.0
    rate_limit_per_s: float = 8.0
    circuit_failure_threshold: int = 5
    circuit_reset_s: float = 30.0
    #: Cool-down after an HTTP 429: no request is sent to that host while it
    #: lasts.  Consecutive 429s double the cool-down, up to the maximum.
    rate_limit_cooldown_s: float = 60.0
    rate_limit_cooldown_max_s: float = 300.0
    proxy: str | None = None
    user_agent: str = "grokbot/0.1"


@dataclass
class MarketDataConfig:
    """Market-data collection settings."""

    poll_interval_s: float = 2.0
    max_staleness_s: float = 15.0
    record: bool = True
    db_path: str = "data/marketdata.sqlite"
    history_window: int = 200
    book_depth: int = 20
    kline_interval: str = "15m"
    kline_limit: int = 100


@dataclass
class StrategyConfig:
    """Strategy selection and parameters."""

    name: str = "grok"
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskConfig:
    """Hard risk limits. Every value is validated in :meth:`RiskConfig.validate`."""

    bankroll: float = 1000.0
    risk_per_trade: float = 0.01
    max_position_per_market: float = 0.25
    max_total_exposure: float = 0.60
    max_daily_loss: float = 0.03
    max_drawdown: float = 0.10
    min_cash_reserve: float = 0.10
    max_orders_per_minute: int = 10
    max_orders_per_day: int = 200
    max_open_orders: int = 8
    max_price_deviation: float = 0.05
    min_order_size: float = 0.00001
    max_order_size: float = 5.0
    size_quantum: float = 0.00001
    #: Floor for the order notional (quote asset, e.g. USDT).  ``0`` disables
    #: the check; the minimum the exchange accepts is always enforced.
    min_order_notional: float = 5.0
    stop_loss_pct: float = 0.02
    max_book_participation: float = 0.25
    max_leverage: float = 1.0
    require_stop_loss: bool = True
    min_confidence: float = 0.55
    cooldown_after_stop_s: float = 1800.0

    def validate(self) -> None:
        if self.bankroll <= 0:
            raise ConfigError("risk.bankroll must be > 0")
        if not 0 < self.risk_per_trade <= 1:
            raise ConfigError("risk.risk_per_trade must be in (0, 1]")
        if not 0 < self.max_position_per_market <= 1:
            raise ConfigError("risk.max_position_per_market must be in (0, 1]")
        if not 0 < self.max_total_exposure <= 1:
            raise ConfigError("risk.max_total_exposure must be in (0, 1]")
        if not 0 < self.max_daily_loss <= 1:
            raise ConfigError("risk.max_daily_loss must be in (0, 1]")
        if not 0 < self.max_drawdown <= 1:
            raise ConfigError("risk.max_drawdown must be in (0, 1]")
        if not 0 <= self.min_cash_reserve < 1:
            raise ConfigError("risk.min_cash_reserve must be in [0, 1)")
        if self.max_position_per_market > self.max_total_exposure:
            raise ConfigError("risk.max_position_per_market must not exceed max_total_exposure")
        if self.max_orders_per_minute <= 0:
            raise ConfigError("risk.max_orders_per_minute must be > 0")
        if self.max_orders_per_day <= 0:
            raise ConfigError("risk.max_orders_per_day must be > 0")
        if self.min_order_size <= 0:
            raise ConfigError("risk.min_order_size must be > 0")
        if self.max_order_size < self.min_order_size:
            raise ConfigError("risk.max_order_size must be >= min_order_size")
        if self.size_quantum <= 0:
            raise ConfigError("risk.size_quantum must be > 0")
        if self.size_quantum > self.min_order_size:
            raise ConfigError("risk.size_quantum must not exceed min_order_size")
        if self.min_order_notional < 0:
            raise ConfigError("risk.min_order_notional must be >= 0")
        if not 0 < self.max_price_deviation <= 1:
            raise ConfigError("risk.max_price_deviation must be in (0, 1]")
        if not 0 < self.stop_loss_pct <= 1:
            raise ConfigError("risk.stop_loss_pct must be in (0, 1]")
        if not 0 < self.max_book_participation <= 1:
            raise ConfigError("risk.max_book_participation must be in (0, 1]")
        if self.max_leverage < 1:
            raise ConfigError("risk.max_leverage must be >= 1")
        if not 0 <= self.min_confidence <= 1:
            raise ConfigError("risk.min_confidence must be in [0, 1]")


@dataclass
class ExecutionConfig:
    """Order lifecycle settings."""

    order_timeout_s: float = 30.0
    cancel_on_timeout: bool = True
    max_attempts: int = 3
    retry_backoff_s: float = 1.0
    duplicate_window_s: float = 60.0
    price_tick: float = 0.01
    slippage_bps: float = 20.0
    latency_ms_mean: float = 120.0
    latency_ms_std: float = 40.0
    partial_fill_ratio: float = 0.35
    paper_fill_ratio: float = 1.0


@dataclass
class MonitoringConfig:
    """Logging and error monitoring."""

    log_level: str = "INFO"
    log_file: str = "logs/grokbot.log"
    json_logs: bool = False
    error_threshold: int = 5
    error_window_s: float = 300.0
    alert_webhook: str | None = None
    heartbeat_interval_s: float = 30.0
    audit_db_path: str = "data/audit.sqlite"
    kill_switch_path: str = "data/kill_switch.json"


@dataclass
class GrokConfig:
    """Grok (xAI) decision-engine settings.

    The API key is *never* stored in the configuration file: only the name of
    the environment variable that holds it (``api_key_env``).
    """

    enabled: bool = True
    base_url: str = "https://api.x.ai/v1"
    model: str = "grok-4.7"
    api_key_env: str = "XAI_API_KEY"
    temperature: float = 0.2
    max_tokens: int = 1024
    #: Timeout of a *single* HTTP request to the model endpoint.  The HTTP
    #: layer may retry such a request, so this is not the time the decision
    #: layer is willing to wait.
    timeout_s: float = 30.0
    #: Hard timeout of one whole decision (model call *including* all HTTP
    #: retries).  ``0`` derives it from the HTTP budget, see
    #: :meth:`Settings.decision_timeout_s`.
    decision_timeout_s: float = 0.0
    max_tool_rounds: int = 3
    daily_token_budget: int = 2_000_000
    enable_live_search: bool = False
    conversation_id: str = ""
    system_prompt: str = ""
    price_band_pct: float = 0.02
    #: Proxy for the model endpoint.  Empty inherits ``network.proxy``;
    #: ``none`` / ``direct`` bypasses the proxy (for a gateway on the LAN).
    proxy: str = ""

    def validate(self) -> None:
        if not self.base_url.startswith(("https://", "http://")):
            raise ConfigError("grok.base_url must be an http(s) URL")
        if self.base_url.startswith("http://") and not _is_private_host(self.base_url):
            raise ConfigError(
                "grok.base_url must use https unless it points at a loopback or private host"
            )
        if not self.model:
            raise ConfigError("grok.model must not be empty")
        if not 0 <= self.temperature <= 2:
            raise ConfigError("grok.temperature must be in [0, 2]")
        if self.max_tokens <= 0:
            raise ConfigError("grok.max_tokens must be > 0")
        if self.timeout_s <= 0:
            raise ConfigError("grok.timeout_s must be > 0")
        if self.decision_timeout_s < 0:
            raise ConfigError("grok.decision_timeout_s must be >= 0")
        if self.max_tool_rounds < 0:
            raise ConfigError("grok.max_tool_rounds must be >= 0")
        if self.daily_token_budget < 0:
            raise ConfigError("grok.daily_token_budget must be >= 0")
        if not 0 <= self.price_band_pct <= 1:
            raise ConfigError("grok.price_band_pct must be in [0, 1]")


@dataclass
class TriggerConfig:
    """When the decision engine is allowed to run."""

    enabled: bool = True
    interval_s: float = 900.0
    event_price_move_pct: float = 0.03
    event_atr_spike: float = 2.5
    event_news: bool = True
    position_pnl_threshold_pct: float = 0.02
    min_eval_interval_s: float = 60.0
    max_evaluations_per_hour: int = 20

    def validate(self) -> None:
        if self.interval_s <= 0:
            raise ConfigError("triggers.interval_s must be > 0")
        if self.min_eval_interval_s < 0:
            raise ConfigError("triggers.min_eval_interval_s must be >= 0")
        if self.max_evaluations_per_hour <= 0:
            raise ConfigError("triggers.max_evaluations_per_hour must be > 0")
        if not 0 < self.event_price_move_pct <= 1:
            raise ConfigError("triggers.event_price_move_pct must be in (0, 1]")


@dataclass
class IntelConfig:
    """News / social sentiment ingestion."""

    enabled: bool = True
    feeds: list[str] = field(default_factory=list)
    lookback_minutes: int = 120
    max_items: int = 20
    request_timeout_s: float = 15.0
    #: How often a *single* feed may be retried after a timeout or a network
    #: error.  The default is **0** (no retry): the news fetch runs *inside* the
    #: trading loop, so a retry doubles the time the loop is blocked - a round
    #: in which every source stalls costs one timeout (15 s) without a retry and
    #: two of them plus a back-off (about 31 s) with one.  A feed that times out
    #: once is often a tunnel that hiccuped, so raising this to 1 is a sensible
    #: option when the loop may afford the stall.  HTTP 429 is **not** retried
    #: in any case (that is handled by the per-host cool-down in the HTTP
    #: layer).
    max_retries: int = 0
    #: How many feeds are fetched at the same time.  The sources are fetched
    #: concurrently, so a round where every source stalls costs one timeout
    #: instead of one timeout per source.  ``1`` restores the serial fetch.
    fetch_workers: int = 4
    use_grok_sentiment: bool = False
    min_relevance: float = 0.2
    #: How often the news digest is re-fetched (seconds).  The digest is
    #: refreshed far more often than the model is allowed to think, so this
    #: value is the *request rate* towards the RSS sources.  A short interval
    #: burns the sources' rate limit for nothing: a feed that answers HTTP 429
    #: for one exit IP stays empty until the window closes, and the items that
    #: do arrive are only read at the next evaluation.
    refresh_interval_s: float = 300.0
    #: Proxy used for the news fetches only.  ``""`` inherits ``network.proxy``;
    #: a different value gives the feeds their own route, which matters when
    #: the model endpoint lives in the LAN but the news sites do not.
    proxy: str = ""

    def validate(self) -> None:
        if self.lookback_minutes <= 0:
            raise ConfigError("intel.lookback_minutes must be > 0")
        if self.max_items <= 0:
            raise ConfigError("intel.max_items must be > 0")
        if self.request_timeout_s <= 0:
            raise ConfigError("intel.request_timeout_s must be > 0")
        if self.max_retries < 0:
            raise ConfigError("intel.max_retries must be >= 0")
        if self.fetch_workers < 1:
            raise ConfigError("intel.fetch_workers must be >= 1")
        if self.refresh_interval_s <= 0:
            raise ConfigError("intel.refresh_interval_s must be > 0")


@dataclass
class AlertConfig:
    """Outbound notification channels."""

    feishu_webhook: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    slack_webhook: str | None = None
    dry_run: bool = True
    notify_on: list[str] = field(
        default_factory=lambda: ["decision", "fill", "risk_block", "circuit_breaker", "kill_switch"]
    )
    timeout_s: float = 5.0

    def validate(self) -> None:
        if self.timeout_s <= 0:
            raise ConfigError("alerts.timeout_s must be > 0")
        if self.telegram_bot_token and not self.telegram_chat_id:
            raise ConfigError("alerts.telegram_chat_id is required when a bot token is set")


@dataclass
class WebConfig:
    """The local web dashboard.

    The dashboard is a *local* tool: it binds to the loopback interface by
    default and serves the audit data of the bot.  Nothing is sent to the
    outside world.
    """

    #: Serve the dashboard from the trading loop (``paper`` / ``live``).
    enabled: bool = False
    #: Interface to bind; keep it on the loopback unless the dashboard has to
    #: be reached from another machine (the audit data is not secret, but it
    #: is not meant to be public either).
    host: str = "127.0.0.1"
    #: TCP port of the dashboard.
    port: int = 8787
    #: How often the browser refreshes the data (seconds).
    refresh_interval_s: float = 3.0
    #: Candle interval of the chart; empty inherits ``market_data.kline_interval``.
    candle_interval: str = ""
    #: Number of candles shown on the chart.
    candle_limit: int = 200
    #: Number of decisions kept in the conversation panel.
    max_decisions: int = 50
    #: How long a fetched candle series is reused before it is fetched again.
    cache_ttl_s: float = 5.0

    def validate(self) -> None:
        if not (0 < int(self.port) < 65536):
            raise ConfigError("web.port must be in (0, 65536)")
        if self.refresh_interval_s <= 0:
            raise ConfigError("web.refresh_interval_s must be > 0")
        if self.candle_limit <= 0:
            raise ConfigError("web.candle_limit must be > 0")
        if self.max_decisions <= 0:
            raise ConfigError("web.max_decisions must be > 0")
        if self.cache_ttl_s < 0:
            raise ConfigError("web.cache_ttl_s must be >= 0")


@dataclass
class Settings:
    """Top-level configuration."""

    mode: str = "paper"
    symbols: list[str] = field(default_factory=list)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    market_data: MarketDataConfig = field(default_factory=MarketDataConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    grok: GrokConfig = field(default_factory=GrokConfig)
    triggers: TriggerConfig = field(default_factory=TriggerConfig)
    intel: IntelConfig = field(default_factory=IntelConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    web: WebConfig = field(default_factory=WebConfig)

    # -- validation --------------------------------------------------------
    def model_request_budget_s(self) -> float:
        """Return the worst-case time one model call may take in the HTTP layer.

        A single model call is retried ``network.max_retries`` times; every
        attempt may burn the full ``grok.timeout_s`` and every retry waits for
        a back-off of up to ``network.backoff_max_s``.
        """
        attempts = self.network.max_retries + 1
        return (
            self.grok.timeout_s * attempts
            + self.network.backoff_max_s * self.network.max_retries
        )

    @property
    def decision_timeout_s(self) -> float:
        """Return the hard timeout of one decision.

        The decision layer has to wait at least as long as the HTTP layer may
        need: a decision timeout that is shorter than the retry budget throws
        away the retries that would have succeeded (and burns their tokens).
        """
        configured = self.grok.decision_timeout_s
        if configured > 0:
            return configured
        return self.model_request_budget_s() + 10.0

    def validate(self) -> "Settings":
        if self.mode not in TRIGGER_MODES:
            raise ConfigError("mode must be one of: " + ", ".join(TRIGGER_MODES))
        self.risk.validate()
        self.grok.validate()
        self.triggers.validate()
        self.intel.validate()
        self.alerts.validate()
        self.web.validate()
        if self.network.max_retries < 0:
            raise ConfigError("network.max_retries must be >= 0")
        if self.network.request_timeout_s <= 0:
            raise ConfigError("network.request_timeout_s must be > 0")
        if self.network.circuit_failure_threshold <= 0:
            raise ConfigError("network.circuit_failure_threshold must be > 0")
        if self.network.rate_limit_cooldown_s <= 0:
            raise ConfigError("network.rate_limit_cooldown_s must be > 0")
        if self.network.rate_limit_cooldown_max_s < self.network.rate_limit_cooldown_s:
            raise ConfigError(
                "network.rate_limit_cooldown_max_s must be >= network.rate_limit_cooldown_s"
            )
        budget = self.model_request_budget_s()
        if self.grok.decision_timeout_s > 0 and self.grok.decision_timeout_s < budget:
            raise ConfigError(
                "grok.decision_timeout_s must cover the HTTP retry budget "
                f"({budget:.0f}s for {self.network.max_retries + 1} attempts of "
                f"{self.grok.timeout_s:.0f}s): a shorter decision timeout throws "
                "away retries that would have succeeded"
            )
        if self.market_data.poll_interval_s <= 0:
            raise ConfigError("market_data.poll_interval_s must be > 0")
        if self.market_data.max_staleness_s <= self.market_data.poll_interval_s:
            raise ConfigError("market_data.max_staleness_s must exceed poll_interval_s")
        if self.market_data.book_depth <= 0:
            raise ConfigError("market_data.book_depth must be > 0")
        if self.execution.max_attempts <= 0:
            raise ConfigError("execution.max_attempts must be > 0")
        if self.execution.price_tick <= 0:
            raise ConfigError("execution.price_tick must be > 0")
        return self

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    # -- loading -----------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "Settings":
        """Load settings from YAML (if present) plus environment overrides.

        A ``.env`` file in the working directory or repository root is loaded
        first, so secrets can stay out of the configuration file and out of
        the shell history.
        """
        load_dotenv()
        cfg_path = Path(path or os.environ.get("GROKBOT_CONFIG", DEFAULT_CONFIG_PATH))
        raw: dict[str, Any] = {}
        if cfg_path.exists():
            raw = _read_yaml(cfg_path)
        elif path is not None:
            raise ConfigError(f"configuration file not found: {cfg_path}")

        settings = _merge_env(raw)
        return cls.validate(settings)  # type: ignore[arg-type]


def resolve_proxy(proxy: str | None) -> str | None:
    """Resolve a proxy setting into a value ``requests`` understands.

    ``None``, an empty string and the words ``none`` / ``direct`` / ``off``
    mean "no proxy".  Anything else is returned unchanged.
    """
    if not proxy:
        return None
    value = proxy.strip()
    if not value or value.lower() in {"none", "direct", "off", "no"}:
        return None
    return value


def resolve_grok_proxy(settings: "Settings") -> str | None:
    """Return the proxy the decision layer should use.

    ``grok.proxy`` wins when it is set; otherwise the shared ``network.proxy``
    is inherited.
    """
    raw = settings.grok.proxy if settings.grok.proxy else settings.network.proxy
    return resolve_proxy(raw)


def _is_private_host(url: str) -> bool:
    """Return ``True`` when ``url`` points at a loopback or private host.

    Plain HTTP is only acceptable for endpoints that do not leave the local
    network: an OpenAI-compatible gateway on the LAN, a container, or
    localhost.  Anything else must use HTTPS so the API key is not sent in
    clear text.
    """
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain"}:
        return True
    if "." not in host:  # a bare host name can only be resolved inside the LAN
        return True
    import ipaddress

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def _parse_dotenv(path: Path) -> dict[str, str]:
    """Parse a ``.env`` file into a mapping.

    Supports ``KEY=value``, an optional ``export`` prefix, single or double
    quotes and ``#`` comments.  Malformed lines are skipped.
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


def load_dotenv(*, override: bool = False) -> dict[str, str]:
    """Load ``.env`` files into ``os.environ``.

    The working directory is searched first, then the repository root.  Values
    that already exist in the environment are kept, so an explicit environment
    variable always wins over the file.  Between the two files the working
    directory wins - it is the more specific location.

    Args:
        override: When ``True`` the files win over the existing environment.

    Returns:
        The variables that were applied.
    """
    cwd_env = Path.cwd() / ".env"
    repo_env = Path(__file__).resolve().parents[2] / ".env"
    candidates = [repo_env]
    if cwd_env != repo_env:
        candidates.append(cwd_env)

    # Merge the files first (the working directory overrides the repository
    # root), then apply the result to the environment.
    merged: dict[str, str] = {}
    for path in candidates:
        if path.is_file():
            merged.update(_parse_dotenv(path))

    applied: dict[str, str] = {}
    for key, value in merged.items():
        if override or key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise ConfigError("PyYAML is required to read configuration files") from exc
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise ConfigError(f"failed to parse YAML config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"configuration root must be a mapping, got {type(data).__name__}")
    return data


def _merge_env(raw: dict[str, Any]) -> Settings:
    data = dict(raw)
    sections = {
        "network": NetworkConfig,
        "market_data": MarketDataConfig,
        "strategy": StrategyConfig,
        "risk": RiskConfig,
        "execution": ExecutionConfig,
        "monitoring": MonitoringConfig,
        "grok": GrokConfig,
        "triggers": TriggerConfig,
        "intel": IntelConfig,
        "alerts": AlertConfig,
        "web": WebConfig,
    }
    kwargs: dict[str, Any] = {}
    top_fields = {f.name for f in fields(Settings)}
    for key, value in data.items():
        if key in sections:
            kwargs[key] = build_dataclass(sections[key], value)
        elif key in top_fields:
            kwargs[key] = _coerce(value, {"symbols": list}.get(key, str))
        else:
            raise ConfigError(f"unknown configuration section/key '{key}'")

    env = os.environ

    def section(name: str) -> None:
        kwargs.setdefault(name, sections[name]())

    if "GROKBOT_MODE" in env:
        kwargs["mode"] = env["GROKBOT_MODE"]
    if "GROKBOT_BANKROLL" in env:
        section("risk")
        kwargs["risk"].bankroll = float(env["GROKBOT_BANKROLL"])
    if "GROKBOT_SYMBOLS" in env:
        kwargs["symbols"] = [s.strip() for s in env["GROKBOT_SYMBOLS"].split(",") if s.strip()]
    if "GROKBOT_LOG_LEVEL" in env:
        section("monitoring")
        kwargs["monitoring"].log_level = env["GROKBOT_LOG_LEVEL"]
    if "GROKBOT_LOG_FILE" in env:
        section("monitoring")
        kwargs["monitoring"].log_file = env["GROKBOT_LOG_FILE"]
    if "GROKBOT_DB_PATH" in env:
        section("market_data")
        kwargs["market_data"].db_path = env["GROKBOT_DB_PATH"]
    if "GROKBOT_PROXY" in env:
        section("network")
        kwargs["network"].proxy = env["GROKBOT_PROXY"]
    if "GROKBOT_MODEL" in env:
        section("grok")
        kwargs["grok"].model = env["GROKBOT_MODEL"]
    if "GROKBOT_XAI_BASE_URL" in env:
        section("grok")
        kwargs["grok"].base_url = env["GROKBOT_XAI_BASE_URL"].strip().rstrip("/")
    if "GROKBOT_XAI_API_KEY" in env:
        section("grok")
        key = env["GROKBOT_XAI_API_KEY"].strip()
        if key:
            # The client reads the key from the environment at call time.
            os.environ.setdefault(kwargs["grok"].api_key_env, key)
    if "GROKBOT_XAI_PROXY" in env:
        section("grok")
        kwargs["grok"].proxy = env["GROKBOT_XAI_PROXY"].strip()
    if "GROKBOT_INTEL_PROXY" in env:
        section("intel")
        kwargs["intel"].proxy = env["GROKBOT_INTEL_PROXY"].strip()
    if "GROKBOT_XAI_MAX_TOKENS" in env:
        section("grok")
        kwargs["grok"].max_tokens = int(env["GROKBOT_XAI_MAX_TOKENS"])
    if "GROKBOT_ALERT_WEBHOOK" in env:
        section("monitoring")
        kwargs["monitoring"].alert_webhook = env["GROKBOT_ALERT_WEBHOOK"]
    if "GROKBOT_FEISHU_WEBHOOK" in env:
        section("alerts")
        kwargs["alerts"].feishu_webhook = env["GROKBOT_FEISHU_WEBHOOK"]
    if "GROKBOT_DRY_RUN" in env:
        section("alerts")
        kwargs["alerts"].dry_run = env["GROKBOT_DRY_RUN"].strip().lower() in {"1", "true", "yes", "on"}
    if "GROKBOT_WEB_ENABLED" in env:
        section("web")
        kwargs["web"].enabled = env["GROKBOT_WEB_ENABLED"].strip().lower() in {
            "1", "true", "yes", "on"
        }
    if "GROKBOT_WEB_HOST" in env:
        section("web")
        kwargs["web"].host = env["GROKBOT_WEB_HOST"].strip()
    if "GROKBOT_WEB_PORT" in env:
        section("web")
        kwargs["web"].port = int(env["GROKBOT_WEB_PORT"])
    return Settings(**kwargs)  # type: ignore[arg-type]


__all__ = [
    "Settings",
    "NetworkConfig",
    "MarketDataConfig",
    "StrategyConfig",
    "RiskConfig",
    "ExecutionConfig",
    "MonitoringConfig",
    "GrokConfig",
    "TriggerConfig",
    "IntelConfig",
    "AlertConfig",
    "WebConfig",
    "DEFAULT_CONFIG_PATH",
    "load_dotenv",
    "resolve_proxy",
    "resolve_grok_proxy",
]
