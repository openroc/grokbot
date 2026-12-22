"""grokbot - a Grok-driven automated trading system for Binance.

The model (xAI Grok) only *proposes* trades; deterministic code validates
every proposal against a fail-closed risk gateway and executes it.

Modules
-------
``config``       configuration model and validation
``errors``       exception hierarchy
``models``       domain models (books, orders, positions, snapshots)
``http``         resilient HTTP transport (retries, rate limit, breaker)
``clients``      Binance REST client and credential handling
``llm``          Grok client, decision schema, prompts and read-only tools
``screening``    deterministic screening rules (online and replay share them)
``decision``     market snapshot -> Grok proposal -> screened signal
``triggers``     gate that decides when the model may think
``features``     technical indicators
``intel``        news and sentiment ingestion
``marketdata``   order-book collection, recording and snapshot building
``strategy``     trading strategies and the signal model
``risk``         position sizing, exposure limits and pre-trade guards
``execution``    brokers (paper/live) and the execution engine
``simulation``   synthetic data, backtests, decision replay and metrics
``audit``        SQLite audit store (decisions, risk verdicts, orders, events)
``alerts``       operator notification channels (Feishu / Telegram / Slack)
``killswitch``   file-based emergency stop
``monitoring``   error counters and alerting
"""

__version__ = "1.0.0"

__all__ = ["__version__"]
