# 配置参考

> 本文档列出 `grokbot` 的全部配置键、环境变量与调整建议。
> 相关：[`INSTALLATION.md`](INSTALLATION.md)、[`RISK_CONTROLS.md`](RISK_CONTROLS.md)。

---

## 0. 关于 PRD 第 9 节的待定项

PRD 第 9 节列出三项尚未最终拍板的细节：**目标市场/品种**、**交易风格与周期**、
**技术栈与交互方式**。当前代码按下述**默认假设**实现：

| PRD 待定项 | 当前默认假设 |
| --- | --- |
| 目标市场/品种 | 加密货币，Binance **现货**（`BTCUSDT`、`ETHUSDT`），无杠杆 |
| 交易风格与周期 | 波段 / 日内；默认 K 线周期 `15m`，轮询 `2s`，决策评测间隔 `300s` |
| 技术栈与交互方式 | Python 3.10+；交互方式为 CLI（12 个子命令）+ 飞书告警；回测用自研引擎 |

这三项**尚未经最终确认**。如果实际需求不同，改动集中在：
交易所接入（`clients/`）、`config.yaml` 的 `market_data` / `triggers` 段、
以及 `README` / `docs` 里的措辞；风控与决策层的结构不需要动。

---

## 1. 三层加载顺序

1. **默认值**——`src/grokbot/config.py` 里的 dataclass 默认值。
2. **YAML 文件**——默认 `config/config.yaml`，路径可用 `--config` 或 `GROKBOT_CONFIG` 指定。
3. **环境变量**——**永远覆盖**文件。

```python
from grokbot.config import Settings
settings = Settings.load("config/config.yaml")
```

**加载即校验**：任何不合法的值在启动时抛 `ConfigError`，不会拖到交易中途才炸。
YAML 里出现未知的段或未知的键，也会直接报错——不会静默忽略。

### 1.1 `.env` 文件（第四层，密钥不进命令行）

`Settings.load()` 会自动读取 `.env`：先找**当前工作目录**，再找**仓库根目录**。
真实环境变量优先级最高，其次是工作目录的 `.env`，最后是仓库根目录的 `.env`；
同名变量以更具体的位置为准。

`.env` 已被 `.gitignore` 忽略，密钥因此不会进入仓库，也不用出现在 shell 历史里：

```dotenv
GROKBOT_PROXY=socks5://127.0.0.1:1080
GROKBOT_XAI_BASE_URL=http://192.168.3.80:4000/v1
GROKBOT_XAI_API_KEY=sk-...
GROKBOT_MODEL=MiniMax-M2.7
GROKBOT_XAI_PROXY=none
```

模板见 [`.env.example`](../.env.example)。

---

## 2. 顶层

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `mode` | str | `paper` | `paper` / `live` / `backtest` / `simulation` |
| `symbols` | list[str] | `[]` | 交易对列表，Binance 现货大写，如 `BTCUSDT` |

`mode` 只接受这四个值，其它值在加载时就被拒绝。

---

## 3. `network` —— HTTP 传输

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `exchange_host` | `https://api.binance.com` | 下单接口主机 |
| `data_host` | `https://api.binance.com` | 行情接口主机 |
| `request_timeout_s` | `10.0` | 单次请求超时 |
| `max_retries` | `3` | 可重试错误的最大重试次数 |
| `backoff_base_s` | `0.5` | 指数退避基数 |
| `backoff_max_s` | `8.0` | 退避上限 |
| `rate_limit_per_s` | `8.0` | 令牌桶速率 |
| `circuit_failure_threshold` | `5` | 连续失败多少次打开熔断器 |
| `circuit_reset_s` | `30.0` | 熔断后多久进入半开状态 |
| `rate_limit_cooldown_s` | `60.0` | 收到 HTTP 429 后该主机冷却多久（期间一个请求都不发） |
| `rate_limit_cooldown_max_s` | `300.0` | 连续 429 时冷却的最长上限（每次 429 翻倍） |
| `proxy` | `null` | 代理，如 `http://127.0.0.1:7890` 或 `socks5://127.0.0.1:1080` |
| `user_agent` | `grokbot/0.1` | User-Agent |

可重试的 HTTP 状态码：`408, 425, 500, 502, 503, 504`——这些走指数退避 + 抖动。

**HTTP 429 不在其中。** 429 的含义是"你已经太频繁了"，两秒内再打三次只会让限流更严重。
现在收到 429 时：立刻失败（不再重试）、给该主机挂上 `rate_limit_cooldown_s` 秒的冷却，
冷却期内该主机的请求**在本地就被拒**（不发网络请求），连续 429 会把冷却翻倍
（上限 `rate_limit_cooldown_max_s`），一次成功响应会清零。冷却时长优先采用响应头
`Retry-After`（同样受上限约束）。

**代理**：所有交易所请求（行情、下单）都走 `network.proxy`。
`requests` 走 SOCKS5 需要额外的 `PySocks`：

```bash
pip install "grokbot[proxy]"
```

`grokbot doctor` 的联网体检用的是**同一个**代理配置——代理不通时它会直接报
`binance-api` 不可达，而不是悄悄直连。

---

## 4. `market_data` —— 行情采集

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `poll_interval_s` | `2.0` | 轮询间隔 |
| `max_staleness_s` | `15.0` | 超过这个时间的盘口视为陈旧，**不会进模型上下文** |
| `record` | `true` | 是否把行情录进 SQLite |
| `db_path` | `data/marketdata.sqlite` | 录制库路径 |
| `history_window` | `200` | 内存中保留的盘口历史长度 |
| `book_depth` | `20` | 盘口深度档数 |
| `kline_interval` | `15m` | K 线周期 |
| `kline_limit` | `100` | K 线根数 |

---

## 5. `strategy` —— 策略选择

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `name` | `grok` | `grok` / `grok_replay` / `order_book_imbalance` / `momentum` |
| `params` | `{}` | 策略参数（JSON 对象） |

- `grok`：实时调用模型。
- `grok_replay`：消费审计库里已记录的模型决策，**不消耗 token**。
- `order_book_imbalance` / `momentum`：确定性策略，作为回测基线。

---

## 6. `risk` —— 风控限额

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `bankroll` | `1000.0` | `> 0` | 起始资金（计价货币，通常 USDT） |
| `risk_per_trade` | `0.01` | `(0,1]` | 单笔风险占权益比例 |
| `max_position_per_market` | `0.25` | `(0,1]` | 单市场敞口上限 |
| `max_total_exposure` | `0.60` | `(0,1]` | 总敞口上限 |
| `max_daily_loss` | `0.03` | `(0,1]` | 日亏熔断阈值 |
| `max_drawdown` | `0.10` | `(0,1]` | 回撤熔断阈值 |
| `min_cash_reserve` | `0.10` | `[0,1)` | 保留现金比例 |
| `max_orders_per_minute` | `10` | `> 0` | 每分钟下单上限 |
| `max_orders_per_day` | `200` | `> 0` | 每日下单上限 |
| `max_open_orders` | `8` | — | 未完成订单数上限 |
| `max_price_deviation` | `0.05` | `(0,1]` | 与参考价的最大偏离 |
| `min_order_size` | `0.00001` | `> 0` | 最小下单量，**基础数量口径**（BTC 即 0.00001 BTC ≈ 0.5 USDT），不是计价货币金额 |
| `max_order_size` | `5.0` | `≥ min_order_size` | 最大下单量 |
| `size_quantum` | `0.00001` | `(0, min_order_size]` | 数量步进**兜底值**；交易所 `stepSize` 已知时以交易所为准 |
| `min_order_notional` | `5.0` | `≥ 0` | 名义金额下限（计价货币，如 USDT）；`0` = 关闭该检查，交易所自带的下限始终生效 |
| `stop_loss_pct` | `0.02` | `(0,1]` | 系统级浮亏强平（**当前仅回测链路生效**） |
| `max_book_participation` | `0.25` | `(0,1]` | 最多吃掉多少比例的可见深度 |
| `max_leverage` | `1.0` | `≥ 1` | 杠杆上限（现货恒为 1） |
| `require_stop_loss` | `true` | — | 无止损的方向性提议是否拒绝 |
| `min_confidence` | `0.55` | `[0,1]` | 最低置信度 |
| `cooldown_after_stop_s` | `1800.0` | — | 止损后冷却秒数（**当前未接线**） |

交叉校验：`max_position_per_market` 不得大于 `max_total_exposure`；
`size_quantum` 不得大于 `min_order_size`。

**两个下限的分工**：`min_order_size` 是基础数量下限，`min_order_notional` 是名义金额
下限。交易所报告的 `minQty` 与 `NOTIONAL` 下限**始终**参与校验，实际生效的是
「配置值与交易所值中更严的那个」。

> **配置的三个下限只管开仓**：减仓 / 保护性平仓单豁免 `min_order_size`、
> `min_order_notional` 与 `max_order_size`（详见 `docs/RISK_CONTROLS.md` 2.6），
> 否则名义额已经跌破下限的仓位就再也平不掉。交易所自己的 `minQty` / `NOTIONAL`
> 下限对减仓单仍然生效——那是交易所的硬规则。

> **当前配置走的是「名义金额口径」**：`min_order_size` / `size_quantum` 都压到
> `0.00001`（交易所 `stepSize` 级别），真正的下限由 `min_order_notional: 5.0`
> （5 USDT ≈ 1000 USDT 本金的 0.5%）和交易所的 `NOTIONAL` 共同把关。
> 这样模型请求 1%~3% 的 BTC 小单（1000 USDT 本金下约 10~30 USDT）可以正常成交，
> 而不会因为「0.001 BTC ≈ 48 USDT ≈ 本金 4.8%」的基础数量门槛被挡下。

**调整建议**：第一次跑实盘前，先把 `bankroll` 设成你实际账户的权益，
其余保持默认。想更保守就把 `risk_per_trade` 降到 `0.005`、
`max_total_exposure` 降到 `0.3`。

---

## 7. `execution` —— 订单生命周期

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `order_timeout_s` | `30.0` | 订单超时 |
| `cancel_on_timeout` | `true` | 超时是否撤单 |
| `max_attempts` | `3` | 最大尝试次数 |
| `retry_backoff_s` | `1.0` | 重试退避基数 |
| `duplicate_window_s` | `60.0` | 去重窗口 |
| `price_tick` | `0.01` | 默认 tick size（symbol 未登记时回落到它） |
| `slippage_bps` | `20.0` | 滑点基点 |
| `latency_ms_mean` | `120.0` | 延迟模型均值（毫秒） |
| `latency_ms_std` | `40.0` | 延迟模型标准差 |
| `partial_fill_ratio` | `0.35` | 部分成交比例 |
| `paper_fill_ratio` | `1.0` | 纸面成交比例 |

`latency_*` 与 `partial_fill_ratio` 是仿真用的随机模型，
种子固定则结果可复现；真实 `live` 模式下延迟由交易所决定。

---

## 8. `monitoring` —— 日志与监控

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `log_level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `log_file` | `logs/grokbot.log` | 日志文件 |
| `json_logs` | `false` | 是否输出 JSON 结构化日志 |
| `error_threshold` | `5` | 错误窗口内多少次错误触发告警 |
| `error_window_s` | `300.0` | 错误窗口长度 |
| `alert_webhook` | `null` | 通用错误告警 webhook |
| `heartbeat_interval_s` | `30.0` | 心跳间隔 |
| `audit_db_path` | `data/audit.sqlite` | 审计库路径（`--new` 归档时的原库，归档副本写到同级 `archive/`） |
| `kill_switch_path` | `data/kill_switch.json` | kill switch 文件路径 |

---

## 9. `grok` —— 模型

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `enabled` | `true` | — | 是否启用模型 |
| `base_url` | `https://api.x.ai/v1` | 公网必须 `https://`；内网可 `http://` | API 基址 |
| `model` | `grok-4.7` | 非空 | 模型 ID |
| `api_key_env` | `XAI_API_KEY` | — | **存放密钥的环境变量名**（不是密钥本身） |
| `temperature` | `0.2` | `[0,2]` | 采样温度 |
| `max_tokens` | `1024` | `> 0` | 单次最大输出 token |
| `timeout_s` | `15.0` | `> 0` | **单次** HTTP 请求的超时（模型端点） |
| `decision_timeout_s` | `120.0` | `≥ 0` | 一次**决策**的硬超时（含全部 HTTP 重试）；`0` = 按 HTTP 预算自动推导 |
| `max_tool_rounds` | `3` | `≥ 0` | 工具调用最大轮数 |
| `daily_token_budget` | `2000000` | `≥ 0` | 每日 token 上限；`0` = 不限。剩余不足 20% 时告警一次，耗尽后所有决策降级为 HOLD |
| `enable_live_search` | `false` | — | 是否启用服务端 `web_search` |
| `conversation_id` | `""` | — | 会话 ID，用于服务端缓存 |
| `system_prompt` | `""` | — | 自定义系统提示词；留空用内置 |
| `price_band_pct` | `0.02` | `[0,1]` | 模型价格与市价的最大允许距离 |
| `proxy` | `""` | — | 模型端点专用代理：留空=继承 `network.proxy`，`none`/`direct`=直连 |

> **两层超时，不要混用**
>
> | 层 | 配置项 | 覆盖范围 | 出厂值 |
> | --- | --- | --- | --- |
> | 单次 HTTP 请求 | `grok.timeout_s` | 一次请求（它自己的读超时） | 15 s |
> | 一次决策 | `grok.decision_timeout_s` | 模型调用 **+ 全部 HTTP 重试** | 120 s |
>
> HTTP 重试预算是
> `grok.timeout_s × (network.max_retries + 1) + network.backoff_max_s × network.max_retries`
> （出厂 = 15 × 4 + 8 × 3 = **84 秒**）。**决策超时必须 ≥ 这个预算**：否则决策层会在重试
> 成功之前放弃，把本可以拿到的答复连同它消耗的 token 一起丢掉。
> （2026-12-14 18:01 实测：第一次请求读超时，重试 6 秒后成功，但决策层已经放弃，
> 这一轮白烧 3309 + 342 token。）
>
> 显式写成小于该预算的值会在启动时被 `ConfigError` 拒绝；写 `0` 则按预算自动推导
> （预算 + 10 秒余量）。

### 9.1 指向 OpenAI 兼容网关

`base_url` 可以指向任何 OpenAI 兼容的 chat-completions 网关
（oneapi、vLLM、Ollama 兼容层……）：

```yaml
grok:
  base_url: "http://192.168.3.80:4000/v1"
  model: "MiniMax-M2.7"
  proxy: "none"          # 网关在内网，不能走出站代理
```

**安全约束**：`http://` 只对 **loopback / 私有网段** 放行；
公网地址仍必须 `https://`，避免 API key 明文外发。

**代理分层**：`network.proxy` 管交易所，`grok.proxy` 管模型。
两者一致时复用同一个 session，不同则单独建一个——
典型场景是「交易所必须走代理、网关在内网直连」。

**强制思考的模型**（MiniMax、DeepSeek-R1 等）会把思维链内联在 `content` 里，
`grokbot` 会自动剥掉 `<think>...</think>` 再解析 JSON，
因此这些网关返回的答案可以直接用。

---

## 10. `triggers` —— 何时允许模型思考

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `enabled` | `true` | — | 是否启用门控 |
| `interval_s` | `900.0` | `> 0` | 定时触发间隔 |
| `event_price_move_pct` | `0.03` | `(0,1]` | 价格异动阈值 |
| `event_atr_spike` | `2.5` | — | ATR 尖峰倍数 |
| `event_news` | `true` | — | 有**新**出现的相关条目时触发（旧条目不再重复触发） |
| `position_pnl_threshold_pct` | `0.02` | — | 持仓浮动盈亏阈值 |
| `min_eval_interval_s` | `60.0` | `≥ 0` | 去抖间隔 |
| `max_evaluations_per_hour` | `20` | `> 0` | 每小时评测次数上限 |

### 10.1 新闻触发只看「新条目」

`event_news` 的判据是 **「上一次评估之后才出现的条目」**，而不是「回看窗口里有没有条目」。

- **条目标识（新闻键）**：优先用条目的 `url`；没有 URL 时回落成 `source|title`。
- **已看过的条目会被记住**：每次评估结束后，该 symbol 当前快照里的所有新闻键都被记入
  「已看过」集合；集合里已经有键的条目**不再**触发下一次评估。
  于是「一条新闻还留在 `intel.lookback_minutes` 窗口里」不会反复唤醒模型。
- **每个 symbol 最多记住 500 条**（`triggers.py` 的 `MAX_SEEN_NEWS`），超出后按首次看到的时间
  淘汰最旧的条目，长时间运行也不会让状态无限增长。
- 每个 symbol **各自**记忆，互不影响。
- **门控状态不落盘**：「已看过」集合和 `last_evaluation` 都只存在进程内存里（与门控既有行为一致）。
  因此**重启进程后，旧摘要会触发一次新闻评测**，随后立即回到正常节奏；若需要跨重启的
  严格「绝不重复」，得把 `TriggerState` 持久化（本版本未做）。

> **为什么必须这样**：旧口径下，回看窗口（出厂 1440 分钟）里只要还有一条相关条目，
> `news` 触发族就恒为真。实测两小时实盘里 `triggers.interval_s: 900` 被架空成约 60 秒
> 一次评估（18 次触发里 15 次是 news），`max_evaluations_per_hour: 20` 的全局预算也被
> news 吃满，把另一个 symbol 的 timer 饿死到 3600 秒以上。改成「只看新条目」之后，
> 陈旧摘要不再触发，节奏回到 900 秒的 timer。

> **注意**：条目被记住是在**评估尝试**时发生的。若这次评估因为 HTTP 429 降级成
> `DEGRADED`，该条目仍算「已看过」——但它并没有消失：条目仍在回看窗口里，
> 下一次评估时照样出现在模型上下文中，只是不再单独触发一次评估。

---

## 11. `intel` —— 舆情

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `enabled` | `true` | — | 是否启用新闻抓取 |
| `feeds` | `[]` | — | RSS 源列表 |
| `lookback_minutes` | `120` | `> 0` | 回看窗口（**出厂配置 1440**，见下） |
| `max_items` | `20` | `> 0` | 最多保留条数 |
| `request_timeout_s` | `15.0` | `> 0` | 抓取超时（**出厂配置 15**，见下） |
| `max_retries` | `0` | `>= 0` | 单个 feed 的重试次数（**只针对超时/网络错误**，429 不重试；出厂 **0 = 不重试**，见下） |
| `fetch_workers` | `4` | `>= 1` | 并发抓取的源数量（**出厂配置 4**，见下） |
| `refresh_interval_s` | `300.0` | `> 0` | 新闻摘要的**重新抓取间隔**（**出厂配置 300**，见下） |
| `use_grok_sentiment` | `false` | — | 是否用模型做情绪打分（默认用词典） |
| `min_relevance` | `0.2` | — | 相关度阈值 |
| `proxy` | `""` | — | 新闻抓取专用代理；`""` 表示继承 `network.proxy` |

> `feeds: []` 时，**模型看不到任何新闻与情绪**（快照里的 `news` / `sentiment` 为空），
> 即使 `enabled: true` 也一样。`grokbot doctor` 会明确提示这一点。

> **`lookback_minutes` 出厂配置是 1440（24 h），类默认值仍是 120（2 h）**：低频源（decrypt、theblock）
> 一天只更新几次，2 小时的窗口会把它们的条目全部滤掉——实测四个源共抓到 60 条原始新闻，
> 120 分钟窗口下只剩 **1 条**进模型上下文，1440 分钟下是 **11 条**。
> 真正进模型的条数仍由 `max_items`（默认 20）封顶，所以放宽窗口不会撑大模型输入。

> **`refresh_interval_s` 出厂配置是 300 秒（5 分钟）**：这个值**就是对 RSS 源的请求频率**。
> 主循环每 2 秒就会为每个 symbol 构建一次快照 → 取新闻摘要，所以刷新间隔决定了对每个源的
> 抓取节奏。此前该值硬编码为 60 秒，于是每个源每小时被抓 60 次，而模型最多 900 秒才读一次
> 摘要——约 93% 的抓取是白抓的，它们同时把按出口 IP 限流的源（CoinDesk）推进 429 窗口。
> 实测（2026-12-13）：429 的失败时间戳恰好间隔 60 秒（`09:58:50` → `09:59:50` → `10:00:51`）。
> 改成 300 秒后每源每小时 12 次；代价是新闻最多滞后一个刷新周期——但回看窗口有 1440 分钟，
> 条目不会丢，只是「新条目触发」可能晚几分钟。
> 注意：**抓取失败不会缩短等待**，下一次尝试同样在一个间隔之后。

> **`proxy` 为什么独立于 `network.proxy`**：模型网关通常在局域网内、**不能**走代理，
> 而新闻站点可能**只能**走代理。`intel.proxy` 给新闻单独一条路由，
> 未配置时继承 `network.proxy`；也可以用环境变量 `GROKBOT_INTEL_PROXY` 覆盖。

> **SOCKS5 代理请用 `socks5h://`**：`socks5://` 会先用**本机 DNS** 解析域名再连隧道，
> `socks5h://` 则把域名交给代理去解析。本机 DNS 被污染/劫持时（解析结果落在
> 无关网段），`socks5://` 的每一个新闻源都会失败，而同一个站点在浏览器里能正常打开——
> 因为浏览器走的是代理的远端解析。`grokbot doctor` 的 `intel-route` 检查项会指出这一点：
> 路由是 `socks5://` 时该项 `ok: false` 并计入 `warnings`，提示改用 `socks5h://`。

> **`doctor` 会逐个探活 feed**：探活不只看 HTTP 状态码，还用**生产解析器**
> （`intel/news.py::parse_rss`）把正文解析一遍，因此「HTTP 200 但正文是拦截页」
> 不会再被报成健康源。检查项形如
> `feed-cointelegraph.com: HTTP 200, 52705 bytes, 30 item(s)`；
> 解析出 0 条时该项 `ok: false`（提示 challenge page 或空 feed），
> 失败的 feed 记入 `warnings`（**不**影响整体 `ok`
> 与退出码），因为一个新闻源挂掉不应该让交易所、模型或风控网关跟着判失败。
> 源名取 URL 的主机名（去掉 `www.`），例如 `feed-cointelegraph.com`。

> **新闻抓取不会拖住主循环**：新闻用专用会话，超时取 `intel.request_timeout_s`，
> 重试次数取 `intel.max_retries`（**出厂 0 = 不重试**；只对超时/网络错误生效，
> **HTTP 429 绝不重试**，由按 host 的冷却窗口处理）。交易所与模型请求仍按 `network`
> 的重试策略走。

> **新闻会话每次请求后关闭连接（`Connection: close`）**：摘要按 `intel.refresh_interval_s`
> （出厂 300 秒）刷新，连接会空闲一整个间隔；期间连接可能被对端关闭，下一轮再复用这条
> 已失效的连接时，读操作一路等到超时才报错——实测（2026-12-13）四个源在空闲 300 秒后
> **同时**以 15 秒读超时失败、该轮新闻全灭（对照：新建连接 0.9 秒、7 条正常）。
> 新闻专用会话因此每次请求后关闭连接，从根上排除复用失效连接；代价是每轮多一次
> 握手（≈0.5 秒，相对 300 秒刷新间隔可忽略）。**这条只作用于新闻会话**——
> 交易所与模型网关的共享会话仍复用连接池。

> **`request_timeout_s` 出厂配置是 15 秒**：此前是 10 秒。实测（2026-12-13 10:30、10:40 两轮）
> 四个源**全部**以 `read timeout=10.0` 失败——出口代理链路整体卡住，而不是某个源慢。
> 10 秒的读超时几乎不给慢链路任何机会，15 秒是这类代理出口更现实的余量。
> 代价：一轮最坏耗时 = 4 个源**并发**等待一个超时 ≈ **15 秒**（见下）。

> **`max_retries` 出厂配置是 0（不重试）**：新闻抓取跑在**主循环里**，所以一次重试
> 就会把主循环的停顿翻倍——实测（2026-12-13 13:39 那一轮）：
> 不重试 = 一轮 ≈ **15 秒**；重试 1 次 = `15 秒 + 退避 + 15 秒` ≈ **31 秒**
> （心跳从 13:39:08 跳到 13:39:51，证实主循环被堵了 ≈31 秒）。
> 而旧代码（四源串行、10 秒、不重试）在四源全挂时要 **40 秒**。
> 因此出厂取 0：宁可少一篇新闻，也不要让主循环多停 16 秒。
> 想让「隧道抖一下」的源有第二次机会时，把它调到 `1` 即可（该项仍可配置）。

> **`fetch_workers` 出厂配置是 4（四个源并发）**：此前四个源是**串行**抓取的，
> 于是「所有源都卡住」的一轮要付 `4 × 超时` 的墙钟时间（10 秒时是 40 秒），
> 这些时间全花在主循环里。并发之后一轮只付**一个**超时，墙钟从 `4 × 超时` 降到
> `≈ 1 × 超时`（出厂配置约 15 秒）。并发是**每个源一个线程**，
> 结果仍按源的配置顺序拼接，因此一轮的内容与串行时**完全一致**；
> 单个源失败只影响它自己（该源视为无条目），不会带崩整批。
> 共享的 HTTP 会话的计数器已加锁（`http.py::_count`），并发的读不会破坏统计。
> `fetch_workers: 1` 可回到串行行为。
>
> **已知边界**：四个线程共享**同一个** `requests.Session`。`requests` 官方并不保证
> `Session` 线程安全；这里依赖的是 urllib3 的连接池本身线程安全、以及 cookie jar 自带锁，
> 且本系统的会话只做**无状态的 GET**（不写 cookie、不改共享 header）。
> 会话内部的限速器、熔断器、429 冷却字典、计数器**全部有锁**。
> 已有并发压力用例（6 线程 / 100 次成功 + 1 次 429 + 1 次超时，假会话）验证计数不丢、
> 429 只发一次、超时的重试次数严格等于配置值；**真实网络上的并发尚未专门验证**。

---

## 12. `alerts` —— 告警

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `feishu_webhook` | `null` | — | 飞书机器人 webhook |
| `telegram_bot_token` | `null` | — | Telegram bot token |
| `telegram_chat_id` | `null` | 有 token 时必填 | Telegram chat id |
| `slack_webhook` | `null` | — | Slack incoming webhook |
| `dry_run` | `true` | — | `true` = 只记日志，不发请求 |
| `notify_on` | `decision, fill, risk_block, circuit_breaker, kill_switch` | — | 哪些事件发通知 |
| `timeout_s` | `5.0` | `> 0` | 发送超时 |

**`dry_run` 默认为 `true`**。第一次配置告警时先保持 dry-run，
用 `grokbot alerts-test` 确认内容无误，再关掉它。

> 当前**没有 Discord 通道**（PRD 提到过）。

---

## 13. `web` —— 本地看板

| 键 | 默认 | 校验 | 说明 |
| --- | --- | --- | --- |
| `enabled` | `false` | — | 是否在交易循环里启动看板 |
| `host` | `"127.0.0.1"` | — | 监听地址；**默认只留在本机** |
| `port` | `8787` | `(0, 65536)` | TCP 端口 |
| `refresh_interval_s` | `3.0` | `> 0` | 页面自动刷新的间隔（秒） |
| `candle_interval` | `""` | — | K 线周期；留空则用 `market_data.kline_interval` |
| `candle_limit` | `200` | `> 0` | 图表显示的 K 线根数 |
| `max_decisions` | `50` | `> 0` | 对话面板保留的决策条数 |
| `cache_ttl_s` | `5.0` | `>= 0` | K 线结果的缓存时间（秒） |

`grokbot web` 不受 `enabled` 限制：它总是启动看板（只读审计库视图）。
`grokbot paper --web` / `grokbot live --web` 会在机器人运行时一起启动看板，
此时页面显示的是**进程内的真实持仓**。

改成非回环地址（如 `0.0.0.0`）时，日志会有一条警告：审计数据将可从网络访问。

详见 [本地 Web 看板](WEB_DASHBOARD.md)。

---

## 14. 环境变量

| 变量 | 作用 |
| --- | --- |
| `GROKBOT_CONFIG` | 配置文件路径 |
| `GROKBOT_MODE` | 覆盖 `mode` |
| `GROKBOT_BANKROLL` | 覆盖 `risk.bankroll` |
| `GROKBOT_SYMBOLS` | 覆盖 `symbols`（逗号分隔） |
| `GROKBOT_LOG_LEVEL` | 覆盖 `monitoring.log_level` |
| `GROKBOT_LOG_FILE` | 覆盖 `monitoring.log_file` |
| `GROKBOT_DB_PATH` | 覆盖 `market_data.db_path` |
| `GROKBOT_PROXY` | 覆盖 `network.proxy` |
| `GROKBOT_MODEL` | 覆盖 `grok.model` |
| `GROKBOT_XAI_BASE_URL` | 覆盖 `grok.base_url`（OpenAI 兼容端点） |
| `GROKBOT_XAI_API_KEY` | 覆盖模型密钥，按 `grok.api_key_env` 指定的名字导出 |
| `GROKBOT_XAI_PROXY` | 覆盖 `grok.proxy`（模型端点专用代理） |
| `GROKBOT_INTEL_PROXY` | 覆盖 `intel.proxy`（新闻源专用代理） |
| `GROKBOT_XAI_MAX_TOKENS` | 覆盖 `grok.max_tokens` |
| `GROKBOT_FEISHU_WEBHOOK` | 覆盖 `alerts.feishu_webhook` |
| `GROKBOT_ALERT_WEBHOOK` | 覆盖 `monitoring.alert_webhook` |
| GROKBOT_WEB_ENABLED | 覆盖 web.enabled |
| GROKBOT_WEB_HOST | 覆盖 web.host |
| GROKBOT_WEB_PORT | 覆盖 web.port |
| `GROKBOT_DRY_RUN` | 覆盖 `alerts.dry_run`（`1/true/yes/on` 为真） |

### 凭证类环境变量（不经过配置系统）

| 变量 | 用途 |
| --- | --- |
| `XAI_API_KEY` | 模型 API key（变量名由 `grok.api_key_env` 指定） |
| `BINANCE_API_KEY` | Binance API key |
| `BINANCE_API_SECRET` | Binance API secret |

> `GROKBOT_XAI_API_KEY` **现在会被读取**：它把密钥导出到 `grok.api_key_env`
> 指向的变量名（默认 `XAI_API_KEY`），**不会**覆盖已经存在的同名变量。
> 也可以直接设置 `XAI_API_KEY`，或把 `grok.api_key_env` 指向你习惯的变量名。

---

## 15. 完整示例

```yaml
mode: paper

symbols:
  - "BTCUSDT"
  - "ETHUSDT"

network:
  exchange_host: "https://api.binance.com"
  data_host: "https://api.binance.com"
  request_timeout_s: 10.0
  max_retries: 3
  backoff_base_s: 0.5
  backoff_max_s: 8.0
  rate_limit_per_s: 8.0
  circuit_failure_threshold: 5
  circuit_reset_s: 30.0
  rate_limit_cooldown_s: 60.0
  rate_limit_cooldown_max_s: 300.0
  proxy: null
  user_agent: "grokbot/1.0"

market_data:
  poll_interval_s: 2.0
  max_staleness_s: 15.0
  record: true
  db_path: "data/marketdata.sqlite"
  history_window: 200
  book_depth: 20
  kline_interval: "15m"
  kline_limit: 100

strategy:
  name: "grok"
  params: {}

risk:
  bankroll: 1000.0
  risk_per_trade: 0.01
  max_position_per_market: 0.25
  max_total_exposure: 0.60
  max_daily_loss: 0.03
  max_drawdown: 0.10
  min_cash_reserve: 0.10
  max_orders_per_minute: 10
  max_orders_per_day: 200
  max_open_orders: 8
  max_price_deviation: 0.05
  min_order_size: 0.00001
  max_order_size: 5.0
  size_quantum: 0.00001
  min_order_notional: 5.0
  stop_loss_pct: 0.02
  max_book_participation: 0.25
  max_leverage: 1.0
  require_stop_loss: true
  min_confidence: 0.55
  cooldown_after_stop_s: 1800

execution:
  order_timeout_s: 30.0
  cancel_on_timeout: true
  max_attempts: 3
  retry_backoff_s: 1.0
  duplicate_window_s: 60.0
  price_tick: 0.01
  slippage_bps: 20.0
  latency_ms_mean: 120.0
  latency_ms_std: 40.0
  partial_fill_ratio: 0.35
  paper_fill_ratio: 1.0

monitoring:
  log_level: "INFO"
  log_file: "logs/grokbot.log"
  json_logs: false
  error_threshold: 5
  error_window_s: 300.0
  alert_webhook: null
  heartbeat_interval_s: 30.0
  audit_db_path: "data/audit.sqlite"
  kill_switch_path: "data/kill_switch.json"

web:
  enabled: false
  host: "127.0.0.1"
  port: 8787
  refresh_interval_s: 3.0
  candle_interval: ""
  candle_limit: 200
  max_decisions: 50
  cache_ttl_s: 5.0

grok:
  enabled: true
  base_url: "https://api.x.ai/v1"
  model: "grok-4.7"
  api_key_env: "XAI_API_KEY"
  temperature: 0.2
  max_tokens: 1024
  timeout_s: 15.0
  decision_timeout_s: 120.0
  max_tool_rounds: 3
  daily_token_budget: 2000000
  enable_live_search: false
  conversation_id: ""
  system_prompt: ""
  price_band_pct: 0.02
  proxy: ""

triggers:
  enabled: true
  interval_s: 900.0
  event_price_move_pct: 0.03
  event_atr_spike: 2.5
  event_news: true
  position_pnl_threshold_pct: 0.02
  min_eval_interval_s: 60.0
  max_evaluations_per_hour: 20

intel:
  enabled: true
  feeds:
    - "https://cointelegraph.com/rss"
    - "https://www.coindesk.com/arc/outboundfeeds/rss/"
    - "https://decrypt.co/feed"
    - "https://theblock.co/rss.xml"
  lookback_minutes: 1440
  max_items: 20
  request_timeout_s: 15.0
  max_retries: 0
  fetch_workers: 4
  refresh_interval_s: 300.0
  use_grok_sentiment: false
  min_relevance: 0.2
  proxy: ""

alerts:
  feishu_webhook: null
  telegram_bot_token: null
  telegram_chat_id: null
  slack_webhook: null
  dry_run: true
  notify_on:
    - decision
    - fill
    - risk_block
    - circuit_breaker
    - kill_switch
  timeout_s: 5.0
```

---

## 16. 命令行覆盖

全局参数（放在子命令**之前**）：

```bash
grokbot --mode paper --bankroll 500 --symbols BTCUSDT,ETHUSDT doctor --offline
grokbot --config /etc/grokbot/config.yaml paper --duration 600
```

命令行参数优先于环境变量，环境变量优先于 YAML。

---

## 17. 密钥管理

- **永远不要**把 API key 写进 `config.yaml`、`.env` 提交进仓库或日志。
- 配置里只出现**变量名**（`grok.api_key_env`）。
- `.env.example` 是模板，里面没有真实值。
- 真实密钥放 `.env`（已被 git 忽略）或系统环境变量、进程管理器、密钥管理服务。
- 轮换密钥时只需更新环境变量或 `.env`，不用改配置。
- 日志与错误信息只出现变量名，不出现密钥值。
