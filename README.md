# grokbot — a Grok-driven automated trading bot

`grokbot` is a **risk-first** automated trading system: xAI's Grok handles semantic
reasoning and news insight and produces **proposals** only; **deterministic code**
is responsible for validation, pricing, order placement, auditing and circuit
breaking.

The core design goal is not aggressive returns but **fail-closed** behaviour: any
order whose safety cannot be proven is rejected with a *named* rule (rather than
silently shrunk), and every rejection, every decision and every order is written to
an auditable store.

```
Grok(xAI)  ──proposal──▶  deterministic screen  ──▶  risk gateway  ──▶  OMS/execution  ──▶  audit + alerts
  read-only tools      confidence/stop/symbol        size/exposure/circuit    idempotent/retry    SQLite + Feishu
```

---

## What it does

| Capability | Location |
| --- | --- |
| Market data collection (Binance spot depth, ticker, klines, symbol rules) | `src/grokbot/clients/binance.py`, `src/grokbot/marketdata/` |
| Technical indicators (SMA/EMA/RSI/MACD/ATR/volume z-score/realised volatility) | `src/grokbot/features/indicators.py` |
| News and sentiment (RSS fetching, relevance scoring, dictionary sentiment) | `src/grokbot/intel/` |
| Grok decision engine (strict JSON Schema, read-only tools, hard-timeout degradation) | `src/grokbot/llm/`, `src/grokbot/decision.py` |
| Trigger gate (timed + price + ATR + news + position P&L, with debounce and rate limiting) | `src/grokbot/triggers.py` |
| Deterministic risk gateway (two layers: portfolio-level limits + pre-order guards) | `src/grokbot/risk/` |
| OMS / execution engine (idempotent client_order_id, partial fills, retries) | `src/grokbot/execution/` |
| Auditing (decisions, risk verdicts, orders, system events → SQLite) | `src/grokbot/audit.py` |
| Alerting (Feishu / Telegram / Slack, dry-run by default) | `src/grokbot/alerts.py` |
| Emergency stop (file-based kill switch, effective within one polling cycle) | `src/grokbot/killswitch.py` |
| Backtesting / synthetic simulation / **decision replay** | `src/grokbot/simulation/` |
| Command line entry point (12 subcommands) | `src/grokbot/cli.py` |

---

## Quick start

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
pip install -e .            # installs the `grokbot` command

# 1. Read-only self-check (no network)
grokbot doctor --offline

# 2. Reproducible synthetic simulation
grokbot simulate --scenario calm --seed 42 --steps 400

# 3. Paper trading (needs market connectivity + XAI_API_KEY)
$env:XAI_API_KEY = "xai-..."
grokbot paper --duration 300
```

Full instructions: [`docs/INSTALLATION.md`](docs/INSTALLATION.md).

---

## Local web dashboard

grokbot ships a small **read-only** web page that shows what the bot is doing
right now:

* the candlestick chart of the symbols it holds (live market data),
* the buy and sell points (only orders that really filled),
* the conversation with the model (the actual prompt and the actual reply),
* the token usage of the model, summed over every decision of the shown scope
  (abbreviated as `K` / `M` / `B`; the exact numbers are in the tool tip).

It is dependency-free: a `http.server` on the standard library and a single
HTML file with a hand-drawn chart.

```bash
grokbot paper --web     # run the bot and serve the dashboard next to it
grokbot web             # serve the dashboard from the audit database (the bot may be stopped)
```

The page is served on <http://127.0.0.1:8787/> by default. When it runs next
to the bot, the positions it shows are the **live** ones; the standalone
command reconstructs them from the order log and labels them as such.

### Starting with a clean history (`--new`)

The dashboard shows everything that was ever recorded, so a new run would
still display the decisions, conversations and orders of the previous one.
Add `--new` to archive that history and start empty:

```bash
grokbot paper --web --new   # archive the old session, then run the bot and the dashboard
grokbot web --new           # archive the old session, then serve the (now empty) dashboard
```

The archive is a standalone SQLite copy of the audit database, written to
`data/archive/audit-<timestamp>.sqlite`; only after it has been written and
verified is the live database emptied. Archiving a database that another
grokbot instance still holds open is refused.

See [`docs/WEB_DASHBOARD.md`](docs/WEB_DASHBOARD.md).

---

## Network access, proxies and the model endpoint

**Proxies.** Every exchange request (market data *and* order placement) goes
through `network.proxy` / `GROKBOT_PROXY`. HTTP proxies and SOCKS5 proxies are
both supported; SOCKS5 needs the optional transport dependency:

```bash
pip install "grokbot[proxy]"     # PySocks
```

```dotenv
GROKBOT_PROXY=socks5://127.0.0.1:1080
```

`grokbot doctor` uses the very same proxy, so a blocked exchange shows up as
`binance-api: unreachable` instead of silently bypassing the tunnel.

**A `.env` file** in the working directory (or the repository root) is loaded
automatically. Real environment variables always win over the file, and the
file is git-ignored - secrets never reach the repository:

```dotenv
GROKBOT_PROXY=socks5://127.0.0.1:1080
GROKBOT_XAI_BASE_URL=http://192.168.3.80:4000/v1
GROKBOT_XAI_API_KEY=sk-...
GROKBOT_MODEL=MiniMax-M2.7
GROKBOT_XAI_PROXY=none
```

**OpenAI-compatible gateways.** `grok.base_url` may point at any compatible
chat-completions endpoint (oneapi, vLLM, Ollama-compatible gateways). Plain
`http://` is only accepted for loopback / private hosts, so an API key is never
sent in clear text to the public internet.

**Two proxy layers.** `network.proxy` carries the exchange traffic, while
`grok.proxy` routes the model traffic independently - set it to `none` when the
gateway lives inside the LAN and the outbound tunnel cannot reach it. Models
that always think (MiniMax, DeepSeek-R1) are handled: the inline
`<think>...</think>` block is stripped before the JSON payload is parsed.

See [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) for the full reference.

---

## Package layout

```
src/grokbot/
├── app.py              # TradingApp: assembles every component and drives the trading loop
├── archive.py          # archives the audit database so a new session starts with a clean history
├── cli.py              # the `grokbot` command line interface
├── config.py           # YAML + environment variable configuration model, validated on load
├── decision.py         # snapshot building → Grok proposal → deterministic screening
├── triggers.py         # trigger gate: when the model is allowed to think
├── killswitch.py       # file-based emergency stop
├── alerts.py           # Feishu / Telegram / Slack notifications
├── audit.py            # SQLite audit store (5 tables: decisions, risk, orders, model messages, events)
├── errors.py           # exception hierarchy (GrokBotError → ApiError / RiskViolation / ...)
├── http.py             # ResilientSession: rate limiting, retry backoff, circuit breaker
├── logging_setup.py    # structured logging, context filter, JSON logs
├── models.py           # OrderBook / Order / Fill / Position / Portfolio / MarketSnapshot
├── monitoring.py       # ErrorMonitor: sliding error window and alerting
├── clients/
│   └── binance.py      # Binance REST client (HMAC-SHA256 signing)
├── llm/
│   ├── schema.py       # decision JSON Schema and parsing
│   ├── grok.py         # xAI client (chat / decide / tool loop / token budget)
│   ├── prompts.py      # prompt assembly and context trimming
│   └── tools.py        # read-only tool allow-list + ensure_read_only guard
├── features/
│   └── indicators.py   # pure standard-library technical indicators
├── intel/
│   ├── news.py         # RSS sources, relevance scoring, de-duplication
│   └── sentiment.py    # dictionary sentiment scoring and aggregation
├── marketdata/
│   ├── collector.py    # polling collector (with stale-data detection)
│   └── recorder.py     # SQLite market-data recorder, used for backtests
├── web/
│   ├── server.py        # local dashboard: stdlib HTTP server + JSON API
│   ├── state.py         # dashboard data providers (live app / read-only audit view)
│   └── static/index.html# the page: hand-drawn candlestick chart + conversation feed
├── strategy/
│   ├── base.py         # Strategy protocol, Signal, Action
│   ├── grok_strategy.py# GrokStrategy / RecordedDecisionStrategy
│   └── strategies.py   # order_book_imbalance / momentum / grok / grok_replay registry
├── risk/
│   ├── manager.py      # portfolio limits, position sizing, daily-loss/drawdown circuit breakers
│   └── guards.py       # pre-order guards (kill switch, duplicates, price band, quantity)
├── execution/
│   ├── broker.py       # Broker protocol, OrderAck, OrderState
│   ├── engine.py       # safety chain: Signal → sizing → guards → limits → idempotent order
│   ├── paper.py        # paper matching (correct limit-price fills, partial fills)
│   └── live.py         # real order placement (Binance)
└── simulation/
    ├── synthetic.py    # seeded synthetic market data (4 scenarios)
    ├── backtest.py     # reuses strategy → risk → engine → broker
    ├── replay.py       # replays **recorded model decisions**
    └── metrics.py      # returns, drawdown, Sharpe, Sortino, win rate
```

---

## How a trade happens

```
market poll → trigger gate → Grok proposal → deterministic screen → risk gateway → OMS → fill → audit + alert
             │              │              │              │           │
             debounce/limit  hard timeout  named rejection  idempotent retry  SQLite
```

1. **Trigger gate** (`triggers.py`): the model is only called when one of five trigger
   families fires (timed / price / ATR / news / position P&L), combined with a debounce
   (minimum interval per symbol) and a per-hour evaluation cap. The model is expensive
   and slow; it should not run on every tick.
2. **Grok proposal** (`llm/grok.py`): a call to the xAI-compatible
   `POST /v1/chat/completions` with `response_format=json_schema` to force structured
   output. **Any failure (timeout, HTTP error, invalid JSON, exhausted budget) degrades
   to HOLD and never blocks the main loop.** The timeout is a hard timeout enforced on a
   separate thread (30 s by default). The model is given the market context it needs to
   judge the market — the candles, the derived indicators, the relevant news items and
   the sentiment summary — in every path (`grokbot decide`, `paper` and `live`). In the
   trading paths the model may additionally pull extra market data through read-only
   tools. A single decision may span several model rounds, and the reported token usage
   is the sum over **all** rounds.
3. **Deterministic screen** (`decision.py::screen_decision`): the symbol must match,
   confidence must be ≥ `min_confidence`, a directional action must carry a stop loss,
   the stop loss must sit on the correct side of the price, the take profit must be
   reachable in the trade direction, and the proposed position size is converted from the
   model's `position_percent` (a **percentage** of the bankroll — `3` means 3%) into a
   fraction exactly once, in `decision.py::size_weight`. Any failed check → HOLD with a
   named rejection reason.
   The model's `confidence` is a fraction (`0.62` = 62%); because the gateway does not
   enforce the JSON schema, a percentage answer (`45`) is accepted and converted once at
   the parsing boundary (`llm/schema.py::_parse_confidence`), so a valid proposal is never
   dropped over a unit mismatch.
   The model may also propose `ADJUST_SL_TP`, which re-prices the protective levels of an
   **open** position instead of placing an order. It has its own screening branch
   (`decision.py::screen_adjustment`): there must be an open position, the levels must sit
   on the correct side of the price, and the proposal may only **tighten** the existing
   protection (a `null` level means *unchanged*, never *remove it*). It is not part of
   `Signal.is_actionable`, so it can never reach the exchange; the trading loop applies it
   to its protective book instead.
4. **Risk gateway** (`risk/`): portfolio-level limits (daily loss, drawdown, total
   exposure, per-market exposure, order frequency) plus pre-order guards (kill switch,
   open-order count, duplicate window, absolute price band, tick alignment, quantity
   bounds) and a gross-notional leverage check. Both layers fail closed. Order sizes are
   quantised with the **exchange step size** (falling back to `risk.size_quantum`), and the
   effective minimum order is the stricter of the configured limit and the exchange's own
   `minQty` / `MIN_NOTIONAL` filters.
5. **Execution** (`execution/`): a stable `client_order_id` makes retries idempotent;
   only transient errors are retried; consecutive failures trip the kill switch.
   Fill collection is non-blocking — resting orders are polled on later cycles and
   cancelled once `execution.order_timeout_s` elapses.
6. **Protective exits** (`app.py::_protective_exits`): the model's stop loss / take
   profit are remembered as protective levels and force a close when hit; the close
   price must **cross the spread** (bid for longs, ask for shorts) or the order would
   rest and never fill. A portfolio-level `stop_loss_pct` check closes positions whose
   unrealised loss exceeds the configured fraction of equity. The model sees the current
   levels (they travel in the snapshot context) and may tighten them with an
   `ADJUST_SL_TP` proposal.

> **Live and replay share one implementation**: the online engine and the replay use the
> same module-level `screen_decision()`, so `grokbot replay` reproduces exactly the
> judgement that was made live — not a second, approximate logic path.

---

## Command reference

| Command | Purpose |
| --- | --- |
| `grokbot doctor [--offline]` | Self-check of config, risk limits, exchange size filters, token budget, news/sources, API key, kill switch and connectivity |
| `grokbot symbols [--symbol X]` | List tradable pairs and their tick size |
| `grokbot book --symbol BTCUSDT` | Print the order book (mid, spread, imbalance, top 10 levels) |
| `grokbot decide --symbol BTCUSDT` | Ask the model for a proposal (with the full market context) and show the screening result and token usage |
| `grokbot simulate --scenario S --seed N --steps N` | Reproducible synthetic simulation |
| `grokbot backtest --db <sqlite>` | Replay recorded market data |
| `grokbot replay [--decisions f.json] [--db f.sqlite]` | Replay **recorded model decisions**, consuming no tokens |
| `grokbot paper --duration 300 [--web] [--new]` | Paper trading against live market data (optionally with the local web dashboard); `--new` archives the previous session first |
| `grokbot web [--host H] [--port P] [--duration N] [--new]` | Serve the local web dashboard (read-only) from the audit database; `--new` archives the previous session first |
| `grokbot live --yes --duration 3600 [--web]` | Live trading (real money) |
| `grokbot alerts-test [--severity warning]` | Send a test alert |
| `grokbot kill-switch {status\|engage\|release\|toggle}` | Inspect / engage / release the emergency stop |
| `grokbot decisions [--symbol X] [--limit N]` | Show the model decisions stored in the audit store |

`grokbot live` refuses to run without `--yes`, exits with code 3 and prints a
"real money" warning on stderr.

---

## Tests and verification

```bash
python -m pytest -q          # the full unit-test suite
python scripts/verify.py     # tests + multi-scenario simulation + determinism check
```

`scripts/verify.py` writes `artifacts/test_report.md` and `artifacts/test_results.json`.
The same seed always produces byte-identical output, and the report records the SHA-256
prefix of the simulation output so that a third party can diff it.

See [`docs/TESTING.md`](docs/TESTING.md).

---

## Documentation

| Document | Contents |
| --- | --- |
| [`docs/INSTALLATION.md`](docs/INSTALLATION.md) | Installation, configuration, verification, startup |
| [`docs/WEB_DASHBOARD.md`](docs/WEB_DASHBOARD.md) | The local web dashboard: chart, fills, model conversation |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | Every configuration key and environment variable |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Components, data flow, extension points |
| [`docs/GROK_INTEGRATION.md`](docs/GROK_INTEGRATION.md) | Model layer details: prompts, schema, tools, timeout and budget |
| [`docs/RISK_CONTROLS.md`](docs/RISK_CONTROLS.md) | Every limit, its trigger and its recovery rule |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | Running in paper/live mode, monitoring, kill switch |
| [`docs/TESTING.md`](docs/TESTING.md) | Test suite, simulation, determinism, edge cases |

---

## Status and known limitations

- **End-to-end runs are partially verified.** Market data and paper-trading loops were
  exercised against the live exchange, and the model was reached through an
  OpenAI-compatible gateway. The official `api.x.ai` endpoint was **not** used, and
  **real order execution against the exchange (fills, cancels, partial fills) is still
  unverified** — no live order has been placed. Every path that touches an external
  dependency is additionally covered by unit tests with fake transports / fake
  sessions, and the simulation results come from in-process synthetic market data.
  Before risking real money, run `grokbot doctor`, `grokbot paper` and `grokbot simulate`
  on a host with connectivity and check the numbers yourself.
- **The model only advises.** Position sizing, leverage, circuit breakers and rate
  limits all live in deterministic code and cannot be bypassed by the model. The
  confidence reported by the model is merely one extra filter threshold.
- **The defaults are conservative**: 1% risk per trade, 25% exposure per market, 60%
  total exposure, a 3% daily-loss circuit breaker, a 10% drawdown circuit breaker,
  mandatory stop losses and a minimum confidence of 0.55.
- **Spot only, no leverage**: `max_leverage` defaults to 1.0.
- **The minimum order is expressed as a notional, not as a base-asset quantity.**
  `risk.min_order_size` and `risk.size_quantum` are set to `0.00001` (the exchange's own
  `stepSize` level), and the real floor is `risk.min_order_notional` (5 USDT, ~0.5% of a
  1000 USDT bankroll) together with the exchange's own `minQty` / `MIN_NOTIONAL` filters —
  the stricter of the configured and the exchange limit applies. A 1%-risk BTC proposal
  (~10 USDT) is therefore tradeable, whereas a base-asset floor of 0.001 BTC would have
  required ~48 USDT (~4.8% of the bankroll) and rejected it.
- **The local minimums guard entries, not exits.** An order that reduces an existing
  position (a protective exit or a partial close) is exempt from the configured
  minimum size, minimum notional, per-order size cap and the cap on simultaneous
  orders — so a position can always be flattened, mirroring the circuit breakers,
  which also let de-risking trades through. A repeated exit is suppressed only
  while the earlier identical order is still live. The exchange's own `minQty` /
  `MIN_NOTIONAL` filters still apply to exits and cannot be waived locally; a
  position that has fallen below the venue's minimum is reported as
  `min_order_notional` with a critical alert instead of being silently dropped.
- **`grok.daily_token_budget` is sized against the evaluation frequency.** At the observed
  ~10.6k tokens per decision, `daily_token_budget=2000000` with `triggers.interval_s=900`
  (roughly 8 evaluations/hour for two symbols, ~80k tokens/hour) covers about one working
  day of continuous evaluation. The run status returned by `grokbot paper` / `grokbot live`
  reports `llm_tokens`, `llm_token_budget` and `llm_tokens_remaining`, the
  `grokbot doctor` `token-budget` check shows the configured budget, a warning
  is raised below 20%, and the run degrades to HOLD once the budget is exhausted.
- **News and sentiment are enabled with four RSS feeds.** `intel.enabled=true` and
  `intel.feeds` lists CoinDesk and Cointelegraph — the two sources the operator picked —
  plus Decrypt and The Block as redundancy, so the model sees headlines and a
  sentiment summary in every decision even when one source is rate limited. The feeds may use their own route:
  `intel.proxy` (or `GROKBOT_INTEL_PROXY`) is independent of `network.proxy` and of
  `grok.proxy`, because a model gateway inside the LAN must not go through an outbound
  proxy while a news site may require one. `grokbot doctor` probes every configured
  feed and lists a source that fails under `warnings` — an unreachable feed is reported
  but never fails the environment check as a whole. News fetching uses its own transport
  (own timeout `intel.request_timeout_s`, at most `intel.max_retries` retries per feed —
  `0` by default, because the fetch runs inside the trading loop and a retry doubles the
  time the loop is blocked; an HTTP 429 is never retried), and the configured feeds are
  fetched **concurrently** (`intel.fetch_workers`, four by default) so a round in which the
  whole exit link stalls costs one timeout instead of one timeout per feed. A dead feed
  therefore costs one timeout per evaluation instead of stalling the trading loop. With `intel.enabled=true` and an
  empty `intel.feeds` list the model would still see no news and no sentiment at all;
  `grokbot doctor` reports that explicitly under the `intel` check. Use a **`socks5h://`**
  proxy for the feeds: `socks5://` resolves the host name with the local resolver, so a
  filtered or poisoned local DNS breaks every feed while the same site still opens in a
  browser. The `intel-route` check of `grokbot doctor` reports the effective route and
  flags a `socks5://` route under `warnings`.
- **Three open details in section 9 of the PRD** (target market/instruments, trading
  style and timeframe, technology stack and interaction model) are currently
  implemented against these default assumptions: **cryptocurrency (Binance spot) +
  swing/intraday + Python + Feishu alerts + a self-built backtest engine**. See the
  note at the top of [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md).
- **Optional enhancements that are not implemented**: a Discord alert channel, manual
  approval gating, cancel-and-reprice, and a reconciliation workflow.

## License

MIT
