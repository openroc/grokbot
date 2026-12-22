# 架构

> 本文档描述 `grokbot` 的组件划分、数据流与扩展点。
> 配套阅读：[`RISK_CONTROLS.md`](RISK_CONTROLS.md)（每一道闸门）、[`GROK_INTEGRATION.md`](GROK_INTEGRATION.md)（模型层细节）。

---

## 1. 一句话概括

> **模型提议，代码决定。**

Grok（xAI）负责语义推理与舆情解读，输出一个结构化的「提议」；
确定性代码负责把这个提议翻译成订单，并在**每一个**环节上做校验。
模型没有任何直接触达交易所的路径。

```
┌────────────────────── 认知层（可能失败，可降级） ──────────────────────┐
│  行情快照 → Grok → 结构化提议（JSON Schema 强约束）                      │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   ▼
┌────────────────── 决策层（确定性，永远可判定） ─────────────────────────┐
│  触发门控 → 确定性筛查 → 风控网关 → OMS/执行引擎                        │
└──────────────────────────────────┬──────────────────────────────────────┘
                                   ▼
┌──────────────────── 记录层（可审计，可追溯） ───────────────────────────┐
│  审计库 SQLite · 结构化日志 · 告警通道 · kill switch                   │
└─────────────────────────────────────────────────────────────────────────┘
```

**为什么这样切分**：LLM 的输出不可信且不确定，把它放在「最后一步」——
也就是让它直接决定「下多少单」——会让风控形同虚设。
反过来，让它只输出「我认为该做多、止损在此」，
所有的不确定性就都被限制在一个可以被独立校验和统计的结构里。

---

## 2. 目录结构

```
src/grokbot/
├── app.py              TradingApp：装配全部组件、驱动主循环
├── cli.py              `grokbot` 命令行入口
├── config.py           配置模型（YAML + 环境变量覆盖 + 加载即校验）
├── decision.py         认知层与决策层的边界（门面模块，见 §8）
├── screening.py        确定性筛查规则（契约层，在线与回放共用）
├── triggers.py         触发门控：什么时候允许模型思考
├── killswitch.py       文件式紧急停止
├── alerts.py           飞书 / Telegram / Slack 通知
├── audit.py            SQLite 审计库
├── errors.py           异常层次
├── http.py             ResilientSession（限速 / 重试 / 熔断）
├── logging_setup.py    日志与上下文过滤器
├── models.py           领域模型
├── monitoring.py       ErrorMonitor
├── clients/binance.py  Binance REST 客户端
├── llm/                模型层
├── features/           技术指标
├── intel/              舆情与情绪
├── marketdata/         行情采集、录制与快照构建
├── strategy/           策略接口、契约协议与注册表
├── risk/               风控网关
├── execution/          OMS 与 broker
└── simulation/         仿真 / 回测 / 回放
```

---

## 3. 分层与职责

### 3.1 接入层 `clients/binance.py`

自研的 Binance REST 客户端，用标准库 `hmac` + `hashlib` 做 HMAC-SHA256 签名，
不引入第三方交易 SDK。

| 方法 | 用途 |
| --- | --- |
| `get_book(symbol, depth)` | 深度盘口 |
| `get_books(symbols)` | 批量盘口（单标的失败不影响其它标的） |
| `get_ticker_price(symbol)` | 最新价 |
| `get_klines(symbol, interval, limit)` | K 线 |
| `exchange_info()` / `symbol_filters()` | 交易对与价格/数量步进（tick size、step size） |
| `get_account()` / `get_balances()` | 账户与余额 |
| `get_open_orders()` / `place_order()` / `get_order()` / `cancel_order()` | 交易接口 |

**凭证只从环境变量读**：`BINANCE_API_KEY` / `BINANCE_API_SECRET`，
源码里只有变量名（`API_KEY_ENV` / `API_SECRET_ENV`），不存密钥本身。

### 3.2 行情层 `marketdata/`

- `collector.py`：轮询采集器，维护每个 symbol 的最新盘口；
  `require_fresh(symbol)` 在陈旧数据（超过 `market_data.max_staleness_s`）时抛错，
  **陈旧数据不会进入模型上下文**。
- `recorder.py`：把行情写进 SQLite（`market_data.db_path`），供 `backtest` 回放。

### 3.3 特征层 `features/indicators.py`

纯标准库实现，无 numpy 依赖：SMA / EMA / RSI / MACD / ATR / 量能 z-score / 已实现波动率。
`compute_indicators(candles)` 返回一个扁平字典：

```
sma_20, ema_20, rsi_14, macd, macd_signal, macd_hist,
atr_14, volume_zscore, realized_vol_20
```

K 线不足时对应指标缺失（值为 `None`），**不会抛异常**。

### 3.4 舆情层 `intel/`

- `news.py`：`RssNewsSource` 抓 RSS，`NewsAggregator` 去重、按时效过滤、按相关度排序；
  `relevance()` 结合符号别名表（`BTC → bitcoin`、`ETH → ethereum/ether` …）和关键词命中打分。
- `sentiment.py`：`LexiconSentiment` 用正/负词典打分，`SentimentAggregator.summarise` 汇总为
  `{score, label, positives, negatives, neutral}`；阈值 `±0.15` 判定正/负。

### 3.5 模型层 `llm/` + `decision.py`

详见 [`GROK_INTEGRATION.md`](GROK_INTEGRATION.md)。这里只保留结构性的三点：

1. `schema.py` 定义 `DECISION_JSON_SCHEMA`，通过 `response_format=json_schema` 强制输出结构。
2. `grok.py` 是 xAI 客户端（`https://api.x.ai/v1`），封装 chat / decide / tool loop / token 预算；
   **所有失败都返回 `DecisionResult(decision=None, degraded=True)`**。
3. `tools.py` 只提供只读工具；`ensure_read_only()` 在应用构造时校验，
   任何写工具（`place_order` / `cancel_order` / `transfer` …）都会让启动失败。

`decision.py` 负责组装快照并做确定性筛查：

| 函数 | 职责 | 现在的家 |
| --- | --- | --- |
| `SnapshotBuilder.build()` | 组装 `MarketSnapshot`（盘口、K 线、指标、新闻、持仓、组合） | `marketdata/snapshot.py` |
| `DecisionEngine.decide()` | 硬超时调用模型 → 降级 → 筛查 | `decision.py` |
| `screen_decision()` | **模块级**的确定性筛查规则（在线与回放共用） | `screening.py` |

> `screen_decision()` 放在模块级是刻意的：在线引擎和 `simulation/replay.py`
> 调用的是**同一个函数**，因此 `grokbot replay` 复现的是实盘当时真正的判定逻辑，
> 而不是另一套近似实现。

> 2026-12 的一次分层解耦把上面三者拆到了三个层：快照构建是**基础设施**
> （`marketdata/snapshot.py`），筛查规则是**契约**（`screening.py`），
> 只有真正调用模型的运行时留在 `decision.py`。`decision.py` 仍然 re-export
> 全部旧名字（`SnapshotBuilder`、`screen_decision`、`map_action` …），
> 所以 `from grokbot.decision import ...` 的老代码不受影响。详见 §8。

### 3.6 触发门控 `triggers.py`

`TriggerGate.should_evaluate(symbol, price, atr, news_keys, pnl_pct)` 返回
`TriggerVerdict(triggered, reason, family)`。

判定顺序：

1. **每小时预算**：`max_evaluations_per_hour` 用尽 → 不触发（理由 `hourly_budget`）。
2. **去抖**：`min_eval_interval_s` 内不重复触发（理由 `debounce`）。
3. **触发族**：定时 / 价格异动 / ATR 尖峰 / 新闻 / 持仓 P&L，任一命中即触发。

新闻族只看**新条目**：`news_keys` 是当前快照里相关条目的标识（条目 URL，退回
`source|title`），门控按 symbol 记住「已经评估过」的键（每个 symbol 最多 500 条）。
一条新闻只是还留在回看窗口里并不再触发——否则旧摘要会恒真，把定时触发架空成约 60 秒一次。

模型很贵也很慢，不该每个 tick 都叫它。

### 3.7 风控网关 `risk/`

两层，都 **fail-closed**：

- `manager.py::RiskManager`——组合级：仓位测算、单市场敞口、总敞口、日亏熔断、回撤熔断、
  每分钟/每日下单数、现金保留。
- `guards.py::GuardSet`——单笔订单级：kill switch、挂单数上限、去重窗口、绝对价带、
  tick 对齐、价格偏离、数量上下限、幂等 `client_order_id`。

细则见 [`RISK_CONTROLS.md`](RISK_CONTROLS.md)。

### 3.8 执行层 `execution/`

`engine.py` 是一条 **7 步安全链**：

```
1. 校验 Signal（动作可执行、有价格）
2. RiskManager 定量（固定分数模型 → 逐层 cap → size_quantum 向下取整）
3. RiskManager 限额检查（日亏/回撤/敞口/频率）
4. GuardSet.validate()（kill switch/去重/价带/tick/数量）
5. 生成幂等 client_order_id，价格对齐 tick
6. 发送（瞬时错误才重试）
7. 记录成交 / 失败，登记审计
```

broker 有三个实现：`paper.py`（纸面撮合）、`live.py`（真实下单）、`simulation/` 下的合成 broker。

### 3.9 记录层

- `audit.py`：SQLite（WAL 模式）四张表——`decisions`、`risk_evaluations`、`orders`、`system_events`。
- `alerts.py`：飞书 / Telegram / Slack，**默认 `dry_run=true`**，只落日志不发请求。
- `killswitch.py`：文件式开关（`data/kill_switch.json`），下一个轮询周期内生效，
  不依赖进程内状态，运维可以直接写一个文件进去。

### 3.10 仿真层 `simulation/`

| 模块 | 作用 |
| --- | --- |
| `synthetic.py` | 种子化合成行情，场景 `calm` / `volatile` / `illiquid` / `stressed` |
| `backtest.py` | 复用 `strategy → risk → engine → broker` 的真实链路 |
| `replay.py` | 回放**已记录的模型决策**，不消耗 token |
| `metrics.py` | 收益率、最大回撤、Sharpe、Sortino、胜率 |

---

## 4. 一次交易的数据流

```
                   ┌── collector.require_fresh(symbol) ── 陈旧？→ 记错误并跳过
                   │
 行情轮询 ─────────┴─→ SnapshotBuilder.build()  → MarketSnapshot
                                      │
                              TriggerGate.should_evaluate()
                                      │  （未触发 → 跳过本轮）
                                      ▼
                          DecisionEngine.decide()
                                      │  ┌─ 超时 → 硬超时线程 → HOLD
                                      │  ├─ HTTP 错误 → HOLD
                                      │  ├─ JSON 非法 → HOLD
                                      │  └─ 预算耗尽 → HOLD
                                      ▼
                          screen_decision()  → Signal
                                      │  ┌─ 符号不匹配 → HOLD
                                      │  ├─ 置信度不足 → HOLD
                                      │  ├─ 缺止损 → HOLD
                                      │  ├─ 止损方向错 → HOLD
                                      │  └─ 通过 → Signal(BUY/SELL/CLOSE)
                                      ▼
                    RiskManager.size_order() → RiskManager.check_limits()
                                      │  ┌─ 超限 → RiskViolation（具名规则）
                                      │  └─ 通过
                                      ▼
                              GuardSet.validate()
                                      │  ┌─ 任一守卫失败 → RiskViolation
                                      ▼
                        执行引擎 → broker → Fill
                                      ▼
              审计（决策/风控/订单/事件） + 告警 + 保护性平仓检查
```

**保护性平仓**（`app.py::_protective_exits`）：模型给出的 `stop_loss` / `take_profit`
被记为保护价位，命中即强制平仓；平仓价必须**穿越价差**
（多头用 `best_bid`，空头用 `best_ask`），否则挂单不成交。

---

## 5. 模式

| 模式 | 行情来源 | 订单去向 | 模型 |
| --- | --- | --- | --- |
| `paper` | 实时 Binance | 纸面撮合 | 调用 Grok |
| `live` | 实时 Binance | **真实资金** | 调用 Grok |
| `backtest` | 录制数据库 | 合成 broker | 确定性策略 |
| `simulation` | 进程内合成行情 | 合成 broker | 确定性策略 |

`live` 模式启动即校验 Binance 凭证是否存在；CLI 的 `live` 子命令还要求显式 `--yes`，
否则以退出码 3 拒绝，并在 stderr 打印含 "real money" 的警告。

---

## 6. 扩展点

| 想做什么 | 改哪里 |
| --- | --- |
| 换一个交易所 | 实现一个与 `clients/binance.py` 同接口的客户端，在 `app.py` 装配处替换 |
| 加一个新指标 | 在 `features/indicators.py` 加函数，键名加进 `compute_indicators` 的返回值 |
| 加一个只读工具给模型 | 在 `llm/tools.py` 的 `READ_ONLY_TOOLS` 里加 schema，并在 `app.py` 注册 handler；**不要**加入 `WRITE_TOOL_NAMES` |
| 加一条风控规则 | 在 `risk/manager.py::check_limits` 或 `risk/guards.py::validate` 里加，带具名 `rule` |
| 加一个告警通道 | 实现 `alerts.py` 的 `AlertChannel` 协议，在 `Notifier.from_config` 注册 |
| 加一个触发条件 | 在 `triggers.py` 里加一族判定，挂在 `should_evaluate` 的触发族分支 |
| 换模型 | 改 `grok.model`；xAI 兼容端点改 `grok.base_url`。换非兼容厂商需自行实现 `GrokClient` 的等价接口 |

---

## 7. 设计约束（不可随意违反）

1. **模型不得直接下单。** 工具白名单是硬约束，`ensure_read_only()` 在启动时校验。
2. **模型输出必须能被 Schema 校验。** 解析失败一律降级 HOLD，不做「尽力猜测」。
3. **超时不阻断主循环。** 硬超时由独立线程强制中断。
4. **风控只拒不放。** 超限的订单被拒绝并记录，不做静默缩量。
5. **密钥不落配置。** 配置里只有环境变量名。
6. **所有拒绝都要有名字。** 每一条拒绝都带 `rule` 字段，便于事后统计。
7. **在线与回放同源。** 共享 `screen_decision()` 与同一条 `risk → engine` 链路。

---

## 8. 分层规则与依赖地图

> 本节的数据由 AST 解析 `src/grokbot/**/*.py` 的 `import` 语句实测得出，
> 并由 `tests/test_layering.py` 在每次测试运行时重新校验。
> 文档与测试用同一张层表（层表写在测试里，测试同时检查本文档没有漂移）。

### 8.1 层表

层号越大越靠上。**一个模块只能导入层号 ≤ 自身层号的模块**（向下或同层），
向上导入即为违规。

| 层 | 名称 | 模块 |
| --- | --- | --- |
| L0 | 内核 kernel | `errors`、`logging_setup`、`models`、`config` |
| L1 | 契约 contracts | `llm.schema`、`screening`、`strategy.base`、`strategy.provider` |
| L2 | 基础设施 infrastructure | `http`、`clients.binance`、`marketdata.collector`、`marketdata.recorder`、`marketdata.snapshot`、`features.indicators`、`intel.news`、`intel.sentiment`、`triggers` |
| L3 | 策略与风控 strategy & risk | `strategy.grok_strategy`、`strategy.strategies`、`risk.guards`、`risk.manager` |
| L4 | 认知 cognition | `llm.grok`、`llm.prompts`、`llm.tools`、`decision` |
| L5 | 执行与副作用 execution & side effects | `execution.broker`、`execution.engine`、`execution.live`、`execution.paper`、`audit`、`monitoring`、`alerts`、`killswitch`、`archive` |
| L6 | 应用与展示 application & presentation | `app`、`web.server`、`web.state` |
| L7 | 入口与仿真 entry points & simulation | `cli`、`simulation.backtest`、`simulation.replay`、`simulation.synthetic`、`simulation.metrics` |

几条容易忽略的安排：

- **契约层 L1 位于所有运行时之下**，因此「谁都可以依赖契约」这条规则不需要特例：
  `screening`（确定性筛查）、`strategy.base`（Action/Signal/Strategy）、
  `strategy.provider`（DecisionProvider / SnapshotFactory 协议）、`llm.schema`（模型输出契约）。
- **策略层 L3 位于模型运行时 L4 之下**：策略只表达意图并套用确定性契约，
  决策引擎是组合根（`app.py` / `cli.py`）从上面注入的实现细节。
- **包 `__init__.py` 是聚合点，不参与分层判定**。`grokbot.llm` re-export
  `grok`、`prompts`、`schema`、`tools`，被导入的成员各自受本层规则约束；
  解析相对导入时 `from . import schema` 记为 `llm.schema` 这一条边，而不是记到包 `llm` 上。

### 8.2 规则

1. **只能向下或同层**：源模块层号 ≥ 目标模块层号，否则判为违规边。
2. **契约层人人可依赖**：契约层自身不得上行，它只依赖内核（L0）。
3. **新模块必须登记层号**：层表里没有的模块会让 `tests/test_layering.py` 失败，
   避免出现「没人管」的模块。
4. **公开 API 不变**：模块搬家时旧路径用 re-export 兜底
   （`grokbot.decision.screen_decision`、`grokbot.decision.SnapshotBuilder` 等都还在）。
5. **组合根负责接线**：跨层协作由 `app.py` / `cli.py` 完成，底层模块不反向依赖上层。

### 8.3 实测依赖地图（解耦后）

`模块 -> 直接导入的 grokbot 模块`：

```
alerts                 -> config, http, logging_setup
app                    -> alerts, audit, clients.binance, config, decision, errors,
                          execution.broker, execution.engine, execution.live, execution.paper,
                          http, intel.news, intel.sentiment, killswitch, llm.grok, llm.tools,
                          logging_setup, marketdata.collector, marketdata.recorder, models,
                          monitoring, risk.guards, risk.manager, strategy.base, triggers,
                          web.server, web.state
archive                -> audit, errors, logging_setup
audit                  -> errors, logging_setup
cli                    -> alerts, app, archive, audit, clients.binance, config, decision,
                          errors, http, intel.sentiment, killswitch, llm.grok, logging_setup,
                          marketdata.recorder, models, simulation.backtest, simulation.replay,
                          simulation.synthetic, strategy.strategies, web.server, web.state
clients.binance        -> errors, http, logging_setup, models
config                 -> errors
decision               -> config, errors, llm.grok, llm.schema, logging_setup,
                          marketdata.snapshot, models, screening, strategy.base
execution.broker       -> models
execution.engine       -> config, errors, execution.broker, logging_setup, models, monitoring,
                          risk.guards, risk.manager, strategy.base
execution.live         -> clients.binance, errors, execution.broker, logging_setup, models
execution.paper        -> execution.broker, logging_setup, models
features.indicators    -> logging_setup
http                   -> config, errors, logging_setup
intel.news             -> http, logging_setup
intel.sentiment        -> intel.news, logging_setup
killswitch             -> logging_setup
llm.grok               -> config, errors, http, llm.prompts, llm.schema, logging_setup
llm.schema             -> errors
marketdata.collector   -> config, errors, logging_setup, models
marketdata.recorder    -> logging_setup, models
marketdata.snapshot    -> features.indicators, logging_setup, models
monitoring             -> logging_setup
risk.guards            -> errors, logging_setup, models
risk.manager           -> config, errors, logging_setup, models, strategy.base
screening              -> config, llm.schema, models, strategy.base
simulation.backtest    -> config, execution.broker, execution.engine, execution.paper,
                          logging_setup, models, monitoring, risk.guards, risk.manager,
                          simulation.metrics, strategy.base
simulation.replay      -> config, logging_setup, models, simulation.backtest, strategy.grok_strategy
simulation.synthetic   -> models
strategy.base          -> models
strategy.grok_strategy -> config, llm.schema, logging_setup, marketdata.snapshot, models,
                          screening, strategy.base, strategy.provider
strategy.provider      -> models, strategy.base
strategy.strategies    -> logging_setup, models, strategy.base, strategy.grok_strategy
triggers               -> config, logging_setup
web.server             -> errors, logging_setup, web.state
web.state              -> audit, logging_setup
```

扇入最高的几个模块：`logging_setup` 29、`models` 21、`errors` 16、`config` 14、
`strategy.base` 9、`http` 6 —— 都是内核/契约层，这正是期望的形状：
「谁都需要日志和模型类型，但没有人需要知道谁需要它们」。

### 8.4 这次解耦消掉的上行边

解耦前实测存在的两条层间反向依赖：

| 上行边 | 后果 | 现在的做法 |
| --- | --- | --- |
| `strategy.grok_strategy → decision` | 策略层直接依赖认知运行时 | 引入 `strategy/provider.py` 的 `DecisionProvider` 协议，`GrokStrategy` 只吃协议；`DecisionEngine` 由组合根注入 |
| `strategy.grok_strategy → llm.grok` | 经 `decision` 传递性地把整个 LLM + HTTP 栈拖进策略层 | 策略层不再导入 `llm.grok`；回放策略改用契约层的 `screening.screen_decision` |

另外一条原先被视作跨层上行的 `decision → strategy.base`（为了取 `Action`/`Signal`），
通过把 `strategy.base` 明确归为**契约层 L1** 变成合法向下依赖，不再需要改代码。

同时完成的搬迁（都是为了消除上面的上行边）：

- `screening.py`（新）：`map_action`、`reference_price`、`stop_on_correct_side`、
  `take_profit_on_correct_side`、`position_size`、`adjustment_side_is_correct`、
  `adjustment_tightens`、`size_weight`、`hold_signal`、`screen_adjustment`、`screen_decision`；
- `marketdata/snapshot.py`（新）：`SnapshotBuilder`（它组装市场上下文，不属于认知运行时）；
- `strategy/provider.py`（新）：`DecisionProvider`、`DecisionOutcomeProtocol`、`SnapshotFactory`；
- `decision.py` 变成**门面模块**：保留 `DecisionEngine`、`DecisionOutcome`、`build_grok_client`，
  并 re-export 上面搬走的旧名字。

### 8.5 怎么验证

```bash
python -m pytest tests/test_layering.py -q
```

这个文件里的检查器用 AST 解析每个模块的导入（含相对导入 `from . import x`、
`..x`，以及包 `__init__.py` 的聚合边），逐条对照层表判定：

- `test_no_upward_imports`：全包没有向上导入；
- `test_every_module_has_a_layer` / `test_layer_table_matches_the_package`：层表与真实模块双向对齐；
- `test_checker_flags_a_synthetic_upward_import`：用一个故意违规的导入证明检查器真的能报警；
- `test_checker_resolves_relative_imports`：相对导入解析正确；
- `test_package_init_aggregation_edges_are_not_violations`：聚合边不被误判；
- `test_strategy_layer_does_not_import_the_decision_runtime`：策略层不得回退到依赖运行时；
- `test_public_api_of_the_decision_module_is_stable` 等：公开 API 与策略注册名不变；
- `test_architecture_document_lists_every_layer`：本文档不得与层表漂移。
