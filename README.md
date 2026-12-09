# grokbot — Grok 驱动的自动化交易机器人

`grokbot` 是一个**风险优先**的自动化交易系统：xAI 的 Grok 负责语义推理与舆情洞察，
只输出「提议」；**确定性代码**负责校验、定价、下单、审计与熔断。

核心设计目标不是追求激进的收益，而是 **fail-closed**：任何无法证明安全的订单都会被
以具名规则拒绝（而不是被静默缩量），每一次拒绝、每一次决策、每一张订单都会落库可查。

```
Grok(xAI)  ──提议──▶  确定性筛查  ──▶  风控网关  ──▶  OMS/执行  ──▶  审计 + 告警
  只读工具        置信度/止损/符号      仓位/敞口/熔断    幂等/重试     SQLite + 飞书
```

---

## 它解决什么

| 能力 | 位置 |
| --- | --- |
| 行情采集（Binance 现货深度、ticker、K 线、交易对规则） | `src/grokbot/clients/binance.py`、`src/grokbot/marketdata/` |
| 技术指标（SMA/EMA/RSI/MACD/ATR/量能 z-score/已实现波动） | `src/grokbot/features/indicators.py` |
| 舆情与情绪（RSS 抓取、相关度、词典情绪打分） | `src/grokbot/intel/` |
| Grok 决策引擎（严格 JSON Schema、只读工具、硬超时降级） | `src/grokbot/llm/`、`src/grokbot/decision.py` |
| 触发门控（定时 + 价格 + ATR + 新闻 + 持仓 P&L，去抖与限流） | `src/grokbot/triggers.py` |
| 确定性风控网关（两层：组合级限额 + 下单前守卫） | `src/grokbot/risk/` |
| OMS / 执行引擎（幂等 client_order_id、部分成交、重试） | `src/grokbot/execution/` |
| 审计（决策、风控裁定、订单、系统事件 → SQLite） | `src/grokbot/audit.py` |
| 告警（飞书 / Telegram / Slack，默认 dry-run） | `src/grokbot/alerts.py` |
| 紧急停止（文件式 kill switch，一个轮询周期内生效） | `src/grokbot/killswitch.py` |
| 回测 / 合成仿真 / **决策回放** | `src/grokbot/simulation/` |
| 命令行入口（12 个子命令） | `src/grokbot/cli.py` |

---

## 快速开始

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
pip install -e .            # 安装 `grokbot` 命令

# 1. 只读自检（不联网）
grokbot doctor --offline

# 2. 可复现的合成仿真
grokbot simulate --scenario calm --seed 42 --steps 400

# 3. 纸面交易（需要行情连通性 + XAI_API_KEY）
$env:XAI_API_KEY = "xai-..."
grokbot paper --duration 300
```

完整步骤见 [`docs/INSTALLATION.md`](docs/INSTALLATION.md)。

---

## 包结构

```
src/grokbot/
├── app.py              # TradingApp：装配全部组件并驱动交易主循环
├── cli.py              # `grokbot` 命令行接口
├── config.py           # YAML + 环境变量配置模型，加载即校验
├── decision.py         # 快照构建 → Grok 提议 → 确定性筛查
├── triggers.py         # 触发门控：什么时候允许模型思考
├── killswitch.py       # 文件式紧急停止
├── alerts.py           # 飞书 / Telegram / Slack 通知
├── audit.py            # SQLite 审计库（4 张表）
├── errors.py           # 异常层次（GrokBotError → ApiError / RiskViolation / ...）
├── http.py             # ResilientSession：限速、重试退避、熔断
├── logging_setup.py    # 结构化日志、上下文过滤器、JSON 日志
├── models.py           # OrderBook / Order / Fill / Position / Portfolio / MarketSnapshot
├── monitoring.py       # ErrorMonitor：滑动错误窗口与告警
├── clients/
│   └── binance.py      # Binance REST 客户端（HMAC-SHA256 签名）
├── llm/
│   ├── schema.py       # 决策 JSON Schema 与解析
│   ├── grok.py         # xAI 客户端（chat / decide / tool loop / token 预算）
│   ├── prompts.py      # 提示词装配与上下文裁剪
│   └── tools.py        # 只读工具白名单 + ensure_read_only 守卫
├── features/
│   └── indicators.py   # 纯标准库技术指标
├── intel/
│   ├── news.py         # RSS 源、相关度打分、去重
│   └── sentiment.py    # 词典情绪打分与汇总
├── marketdata/
│   ├── collector.py    # 轮询采集器（含陈旧数据检测）
│   └── recorder.py     # SQLite 行情录制，供回测
├── strategy/
│   ├── base.py         # Strategy 协议、Signal、Action
│   ├── grok_strategy.py# GrokStrategy / RecordedDecisionStrategy
│   └── strategies.py   # order_book_imbalance / momentum / grok / grok_replay 注册表
├── risk/
│   ├── manager.py      # 组合级限额、仓位测算、日亏/回撤熔断
│   └── guards.py       # 下单前守卫（kill switch、去重、价带、数量）
├── execution/
│   ├── broker.py       # Broker 协议、OrderAck、OrderState
│   ├── engine.py       # 安全链：Signal → 定量 → 守卫 → 限额 → 幂等下单
│   ├── paper.py        # 纸面撮合（限价正确成交、部分成交）
│   └── live.py         # 真实下单（Binance）
└── simulation/
    ├── synthetic.py    # 种子化合成行情（4 个场景）
    ├── backtest.py     # 复用 strategy → risk → engine → broker
    ├── replay.py       # 回放**已记录的模型决策**
    └── metrics.py      # 收益、回撤、Sharpe、Sortino、胜率
```

---

## 一次交易是怎么发生的

```
行情轮询 → 触发门控 → Grok 提议 → 确定性筛查 → 风控网关 → OMS → 成交 → 审计 + 告警
             │            │            │           │          │
             去抖/限流     硬超时降级   具名拒绝    幂等重试    SQLite
```

1. **触发门控**（`triggers.py`）：五类触发（定时/价格/ATR/新闻/持仓 P&L）任一命中才允许调用模型，
   再叠加去抖（每 symbol 最小间隔）与每小时评测次数上限。模型很贵也很慢，不该每个 tick 都叫它。
2. **Grok 提议**（`llm/grok.py`）：走 xAI 兼容的 `POST /v1/chat/completions`，带
   `response_format=json_schema` 强制结构化输出。**任何失败（超时、HTTP 错误、JSON 非法、
   预算耗尽）都降级为 HOLD，绝不阻断主循环**。超时用独立线程硬超时（默认 30s）。
3. **确定性筛查**（`decision.py::screen_decision`）：符号必须匹配、置信度 ≥ `min_confidence`、
   方向性动作必须带止损、止损必须在价格正确一侧、仓位权重按 `max_position_per_market` 折算。
   任何一条不过 → HOLD，并带具名拒绝原因。
4. **风控网关**（`risk/`）：组合级限额（日亏、回撤、总敞口、单市场敞口、下单频率）+ 下单前守卫
   （kill switch、挂单数、去重窗口、绝对价带、tick 对齐、数量上下限）。两层都是 fail-closed。
5. **执行**（`execution/`）：稳定 `client_order_id` 保证重试幂等；只在瞬时错误上重试；
   连续失败触发 kill switch。
6. **保护性平仓**（`app.py::_protective_exits`）：模型给出的 stop_loss / take_profit 会被记为保护价位，
   命中即强制平仓；平仓价必须**穿越价差**（多头用 bid、空头用 ask），否则挂单不成交。

> **实盘与回放同源**：在线引擎和回放共用同一个模块级 `screen_decision()`，
> 所以 `grokbot replay` 复现的就是实盘当时真正做的判定，而不是另一套近似逻辑。

---

## 命令参考

| 命令 | 用途 |
| --- | --- |
| `grokbot doctor [--offline]` | 配置、风控限额、API key、kill switch、连通性自检 |
| `grokbot symbols [--symbol X]` | 列出交易所可交易对及 tick size |
| `grokbot book --symbol BTCUSDT` | 打印盘口（中间价、价差、失衡、前 10 档） |
| `grokbot decide --symbol BTCUSDT` | 让模型给一个提议，展示筛查结果与 token 用量 |
| `grokbot simulate --scenario S --seed N --steps N` | 可复现合成仿真 |
| `grokbot backtest --db <sqlite>` | 回放已录制行情 |
| `grokbot replay [--decisions f.json] [--db f.sqlite]` | 回放**已记录的模型决策**，不消耗 token |
| `grokbot paper --duration 300` | 用实时行情做纸面交易 |
| `grokbot live --yes --duration 3600` | 实盘（真实资金） |
| `grokbot alerts-test [--severity warning]` | 发一条测试告警 |
| `grokbot kill-switch {status\|engage\|release\|toggle}` | 紧急停止的查看/拉起/解除 |
| `grokbot decisions [--symbol X] [--limit N]` | 查看审计库里的模型决策 |

`grokbot live` 不带 `--yes` 会拒绝执行，退出码 3，并在 stderr 打印 "real money" 警告。

---

## 测试与验证

```bash
python -m pytest -q          # 249 个用例
python scripts/verify.py     # 测试 + 多场景仿真 + 确定性校验
```

`scripts/verify.py` 输出 `artifacts/test_report.md` 与 `artifacts/test_results.json`。
相同种子始终产生逐字节一致的输出，报告中记录仿真输出的 SHA-256 前缀，方便第三方 diff。

见 [`docs/TESTING.md`](docs/TESTING.md)。

---

## 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/INSTALLATION.md`](docs/INSTALLATION.md) | 安装、配置、验证、启动 |
| [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) | 全部配置键与环境变量 |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 组件、数据流、扩展点 |
| [`docs/GROK_INTEGRATION.md`](docs/GROK_INTEGRATION.md) | 模型层细节：提示词、Schema、工具、超时与预算 |
| [`docs/RISK_CONTROLS.md`](docs/RISK_CONTROLS.md) | 每一条限额、触发与恢复规则 |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | 纸面/实盘运行、监控、kill switch |
| [`docs/TESTING.md`](docs/TESTING.md) | 测试套件、仿真、确定性、边界 |

---

## 状态与已知限制

- **验证是在离线环境完成的。** 构建该系统的机器无法访问 `api.x.ai` 与 `api.binance.com`，
  因此 **真实连通性、`paper` / `live` 端到端运行均未经验证**。所有外部依赖路径都由
  假 transport / 假 session 的单元测试覆盖，仿真结果来自进程内生成的合成行情。
  在动真金白银之前，请在一台有连通性的主机上跑 `grokbot doctor`、`grokbot paper` 和
  `grokbot simulate` 并自行核对数字。
- **模型只有建议权。** 所有仓位、杠杆、熔断、频率限制都在确定性代码里，模型无法绕过。
  模型给出的置信度只作为一道额外的过滤门槛。
- **默认配置偏保守**：单笔风险 1%、单市场敞口 25%、总敞口 60%、日亏熔断 3%、
  回撤熔断 10%、强制要求止损、最低置信度 0.55。
- **现货、无杠杆**：`max_leverage` 默认为 1.0。
- **PRD 第 9 节的三项待定细节**（目标市场/品种、交易风格与周期、技术栈与交互方式）
  目前按默认假设实现：**加密货币（Binance 现货）+ 波段/日内 + Python + 飞书告警 + 自研回测引擎**。
  详见 [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md) 顶部说明。
- **尚未实现的可选增强**：Discord 告警通道、人工审批门控、撤单重挂（reprice）、对账（reconciliation）流程。

## License

MIT
