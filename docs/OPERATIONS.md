# 运维手册

> 本文档覆盖：怎么跑、怎么观察、怎么停下来、出事了怎么办。
> 相关：[`INSTALLATION.md`](INSTALLATION.md)、[`RISK_CONTROLS.md`](RISK_CONTROLS.md)。

---

## 1. 运行模式

| 模式 | 命令 | 行情 | 下单去向 | 真实资金 | 需要凭证 |
| --- | --- | --- | --- | --- | --- |
| `simulation` | `grokbot simulate ...` | 进程内合成 | 合成 broker | ❌ | 无 |
| `backtest` | `grokbot backtest --db ...` | 录制数据库 | 合成 broker | ❌ | 无 |
| `paper` | `grokbot paper --duration 300` | 实时 Binance | 纸面撮合 | ❌ | 行情可达 + `XAI_API_KEY` |
| `live` | `grokbot live --yes --duration 3600` | 实时 Binance | **真实下单** | ✅ | 上面全部 + `BINANCE_API_KEY`/`SECRET` |

**上线路径**：`simulation` → `backtest` → `paper` → `live`。
不要跳过 `paper` 阶段。

---

## 2. 启动前自检

```bash
grokbot doctor --offline
```

只读、不联网，检查：

| 检查项 | 含义 |
| --- | --- |
| `config` | 模式与资金 |
| `risk-limits` | 风控限额是否通过校验 |
| `symbols` | 是否配置了交易对 |
| `size-limits` | 数量下限口径：`min_order_size`（基础数量）、`size_quantum`（兜底步进）、`min_order_notional`（名义金额，`0` = 关闭） |
| `token-budget` | 每日 token 上限（`0` = 不限） |
| `intel` | 新闻/情绪是否启用；关闭时会明确提示「模型看不到任何新闻与情绪」 |
| `grok-api-key` | `XAI_API_KEY` 是否已设置（**只检查存在性，不打印值**） |
| `grok-model` | 模型 ID |
| `binance-credentials` | 仅 `live` 模式检查 Binance 凭证 |
| `kill-switch` | 当前是否处于停止状态 |

加联网检查（会打一次 Binance 行情接口）：

```bash
grokbot doctor
```

联网时还会对每个交易对加一项 `filters-<SYMBOL>`，打印交易所报告的
`tick / step / min_qty / min_notional`，用来核对第 2 节说的两个下限。

`intel.enabled` 为真且配了 feed 时，还会逐个探活每个源，检查项形如
`feed-cointelegraph.com`（源名取 URL 主机名）。探活走的是**新闻专用路由**
（`intel.proxy`，未配置则继承 `network.proxy`）、超时取 `intel.request_timeout_s`、
重试次数取 `intel.max_retries`（出厂 0），与交易循环里抓新闻用的传输完全一致。
探活**不只看状态码**，还会用生产解析器把正文解析一遍，检查项会给出条数（例如
`HTTP 200, 52705 bytes, 30 item(s)`）；「200 但正文是拦截页 / 空 feed」会被判为
该项失败（`no parsable item`），因为模型上下文里其实没有这个源的内容。
**单个 feed 失败只进 `warnings`**，
不影响整体 `ok` 与退出码——一个新闻源挂掉不应该让交易所、模型或风控网关跟着判失败。
`doctor` 的输出里 `warnings: [...]` 列出失败的源名。

> **探活是逐源串行的**：每个源按自己的超时与重试预算走完再探下一个（出厂配置下
> 一个挂掉的源最坏 `15 秒`）。四个源全挂时 `doctor` 最坏要等 **≈1 分钟**——这是有意的：
> 探活要拿到每个源的真实内容（而不是一个 200），串行才不会把出口代理打爆。

另有一项 `intel-route`：打印新闻实际走的路由（例如 `feed route: socks5h://127.0.0.1:1080`）。
当路由是 `socks5://` 时该项 `ok: false`——**本机 DNS 会先解析域名**，
一旦本机解析被污染/劫持，所有新闻源都会失败（典型症状：浏览器能打开该站点，
但 bot 抓不到，日志里是 TLS 握手失败或超时）。改用 `socks5h://`（由代理解析域名）即可。
该项同样只进 `warnings`，不影响退出码。

**限流**：部分源（实测 `www.coindesk.com` 的 RSS 出口按 IP 限流）会在短时间内
返回 HTTP 429。表现是 `feed-<host>` 偶发失败、隔一会儿又恢复。bot 的新闻抓取
频率是每个决策周期一次（本机 900 s），正常不会被触发；但连续跑 `doctor` +
`paper` + `decide` 容易把配额打满，这时某个源会掉出这一轮的新闻。
需要冗余时可以往 `intel.feeds` 里多配几个源。

**HTTP 429 不重试，而是让主机冷却**：收到 429 时该次请求**立即失败**
（`RateLimitError`），随后该主机进入冷却：

| 参数 | 默认 | 作用 |
| --- | --- | --- |
| `network.rate_limit_cooldown_s` | `60.0` | 收到 429 后该主机冷却多久 |
| `network.rate_limit_cooldown_max_s` | `300.0` | 连续 429 时冷却的上限（每次翻倍） |

- 冷却期内该主机的请求**在本地就被拒**，一个网络请求都不发（日志里是
  `... is cooling down ...`），因此不会对刚刚要求你慢下来的端点继续加压。
- 连续 429 会把冷却时间翻倍（60 s → 120 s → 240 s …，封顶 300 s），
  一次成功响应清零。
- 冷却时长优先采用响应头 `Retry-After`（同样受上限约束）。
- 429 本身计入熔断器的失败次数，熔断阈值行为不变；冷却期内被**本地拒绝**的请求只累加
  会话的失败计数，不重复计入熔断器（它并没有真的打到网络上）。

> **为什么 429 不走通用重试**：通用重试策略（`network.max_retries` 默认 3，
> `backoff_base_s` 0.5）实测会在 2 秒内连打 4 次——对一个刚刚回你 429 的端点，
> 这只会让限流更严重。现在 429 是「失败即停 + 冷却」。

**新闻触发只看新条目**：`triggers.event_news` 只在**上次评估之后新出现**的条目
出现时触发（键 = 条目 URL，退回 `source|title`）。一条新闻只是还留在
`intel.lookback_minutes` 回看窗口里**不会**再次唤醒模型——旧口径下这会让
`news` 触发族恒为真，把 `triggers.interval_s`（900 s）架空成约 60 s 一次评估，
并把 `max_evaluations_per_hour` 的预算吃满。日志里触发原因为
`new relevant news item (news)` 就是新条目触发的；`periodic interval elapsed (timer)`
是定时触发。

所有检查项 `ok` 才继续。任一失败都会让整体 `ok: false`。

---

## 3. 纸面交易

```bash
grokbot paper --duration 300          # 跑 5 分钟
grokbot paper --iterations 50         # 跑 50 轮
```

- 行情是真实的 Binance 行情，订单走纸面撮合，不产生任何真实委托。
- 会真实消耗 token（模型在思考）。
- 日志落在 `logs/grokbot.log`。

**跑之前先看**：

```bash
grokbot decide --symbol BTCUSDT   # 只让模型给一个提议，不下单
```

`decide` 会抓取当前盘口、K 线（并据此算出技术指标）、新闻与情绪，
把它们一起喂给模型；输出里的 `context` 字段是这次上下文的体检表：

```json
"context": {"candles": 20, "indicators": ["sma_20", "rsi_14"], "news": 0, "sentiment": false}
```

`candles` 为 0 说明行情没接上（模型只能瞎猜）；`news`/`sentiment` 为空说明
`intel` 没开或没配 feed。确认模型的输出符合预期（动作合理、止损方向正确、
仓位不夸张）再跑长一点。

---

## 4. 实盘

```bash
grokbot live --yes --duration 3600
```

**两道锁**：

1. 启动即校验 `BINANCE_API_KEY` / `BINANCE_API_SECRET` 存在，缺失直接拒绝启动。
2. CLI 必须带 `--yes`。不带时**退出码 3**，stderr 打印含 "real money" 的警告：

```console
$ grokbot live
Live trading moves real money. Re-run with --yes to confirm, after a successful paper-trading run. See docs/OPERATIONS.md.
$ echo $?
3
```

> `--yes` 只是「我确认过要动真钱」，它**不会**放宽任何风控限额。
> 上线前请先用 `--bankroll` 设成你账户的真实权益，否则仓位测算会失真。

---

## 5. 观察运行状态

### 5.1 心跳日志

每 `monitoring.heartbeat_interval_s`（默认 30 秒）打一行：

```
heartbeat: equity=1000.00 cash=900.12 positions=1 decisions=14 (degraded 0) orders=3 blocked=2
```

关键字段：`equity` / `cash` / `positions` / `decisions`（含 degraded 计数）/ `orders` / `blocked`。

**`degraded` 持续增长 = 模型层在持续失败**（超时、鉴权、预算耗尽、解析失败）。
此时机器人不会下单，但也不会自己恢复。

### 5.1.1 Token 预算余量

`paper` / `live` 结束时会打印一份状态 JSON，其中：

| 字段 | 含义 |
| --- | --- |
| `llm_tokens` | 本次运行累计消耗的 token（含工具调用的每一轮） |
| `llm_token_budget` | 配置的每日上限（`0` = 不限） |
| `llm_tokens_remaining` | 剩余额度（预算为 0 时恒为 0） |
| `intel_enabled` | 新闻/情绪是否真的开着（`intel.enabled` 为真**且**至少配了一个源） |
| `intel_feeds` | 配置的新闻源数量（`0` 表示模型看不到任何新闻与情绪） |

剩余额度低于 20% 时会打一条 `the daily token budget is running low` 警告并
发一次 `budget` 告警；额度耗尽后**所有决策降级为 HOLD**，日志里是
`the daily token budget is exhausted`。

> 单次决策的 token 用量 = 该次对话**所有轮次**之和（首轮 + 每次工具往返），
> 与 `llm_tokens` 的累计口径一致，不再出现「审计表里一次决策只有几十 token、
> 实际消耗上万」的对不上的情况。
> 按实测约 1 万 token/决策估算，`daily_token_budget=2000000` 配合
> `triggers.interval_s=900`（2 个标的约 8 次/小时 ≈ 80k token/小时）可支撑约
> 一个工作日的连续评估；再往上跑就要同时抬预算和拉长间隔。

### 5.2 审计库

```bash
grokbot decisions --symbol BTCUSDT --limit 20
```

四张表：

| 表 | 内容 |
| --- | --- |
| `decisions` | 每次模型决策：动作、置信度、建议仓位、止损止盈、理由、是否降级、token 用量 |
| `risk_evaluations` | 每次风控裁定：通过还是被哪条规则拒 |
| `orders` | 每张订单：client_order_id、数量、价格、状态 |
| `system_events` | 启动、停止、kill switch 等系统级事件 |

库文件：`monitoring.audit_db_path`（默认 `data/audit.sqlite`，WAL 模式）。

### 5.3 告警

通道：飞书 / Telegram / Slack。

**默认 `dry_run: true`**——只写日志，不发请求。配置完成后先测：

```bash
grokbot alerts-test --kind decision --message "hello" --severity info
grokbot alerts-test --kind risk_block --severity critical
```

确认内容无误后，把 `alerts.dry_run` 改成 `false`（或设 `GROKBOT_DRY_RUN=0`）。

触发事件（`alerts.notify_on`）：

| 事件 | 严重级别 |
| --- | --- |
| `decision` | info |
| `fill` | info |
| `risk_block` | warning |
| `circuit_breaker` | critical |
| `kill_switch` | critical |

### 5.4 本地看板

只读的本地网页，实时看 K 线、买卖点和与模型的对话。

```bash
grokbot paper --web        # 跟机器人一起跑，持仓是实时的
grokbot web                # 独立查看审计库（机器人不用在跑）
```

默认地址 <http://127.0.0.1:8787/>。详见 [本地 Web 看板](WEB_DASHBOARD.md)。

### 5.5 用 `--new` 开一场干净的会话

看板展示的是审计库里**累计**的记录，新一次运行默认会看到上一轮的决策、
对话和订单。想让新一轮从空白开始，给命令加上 `--new`：

```bash
grokbot paper --web --new   # 先归档上一场会话，再跑机器人 + 看板
grokbot web --new           # 只归档，然后开一个（空的）看板
```

行为说明：

| 项 | 说明 |
| --- | --- |
| 归档位置 | `data/archive/audit-<YYYYmmdd-HHMMSS>.sqlite`（审计库同级 `archive/` 目录） |
| 归档内容 | 用 `VACUUM INTO` 生成的独立 SQLite 副本，包含 WAL 里已提交的数据 |
| 清空时机 | 先写归档、再逐表核对行数，**核对一致后**才清空在线库 |
| 清空范围 | `decisions`、`model_messages`、`risk_evaluations`、`orders`、`system_events` |
| 占用保护 | 库仍被另一个 grokbot 进程占用时**拒绝归档**并报错，请先停掉旧实例 |
| 同秒归档 | 文件名冲突时自动追加 `-1`、`-2`，不会互相覆盖 |

归档失败（例如磁盘写满、库被占用）时，**在线库保持原样**，不会丢历史。
杀掉旧实例后再跑一次 `--new` 即可。

> **占用判定包含只读看板。** `grokbot web` 也会一直打开审计库，所以只开着一个
> 独立看板时同样会被拒绝（退出码 1，报错 `the audit database ... is in use by another
> process`）。先把看板进程停掉再执行 `--new`。

---

## 6. 紧急停止

### 6.1 命令行

```bash
grokbot kill-switch engage --reason "手动止损"
grokbot kill-switch status
grokbot kill-switch release
grokbot kill-switch toggle
```

### 6.2 直接写文件

文件路径 `monitoring.kill_switch_path`（默认 `data/kill_switch.json`）：

```json
{"engaged": true, "reason": "manual stop", "timestamp": 1730000000.0}
```

**为什么用文件**：进程本身可能已经不可靠了。文件开关不依赖进程状态，
运维可以在任何一台机器上直接写，主循环在下一个轮询周期（默认 2 秒）内生效。

### 6.3 拉起后会发生什么

1. 立刻撤销所有未完成订单（`engine.cancel_all_open()`）。
2. 记录一条 `system_events` 里的 `kill_switch` 事件。
3. 发一条 `critical` 级告警。
4. **所有新订单被拒绝**（规则 `kill_switch`），主循环继续跑但不再下单。
5. 解除必须由人显式执行 `release`，系统不会自动恢复。

---

## 7. 常见故障与处理

### 7.1 模型一直降级（`degraded` 计数上涨）

按可能性排查：

| 症状 | 检查 | 处理 |
| --- | --- | --- |
| `grok-api-key` 失败 | `XAI_API_KEY` 是否设置 | `export XAI_API_KEY=...` |
| 每次都超时 | 决策超时 `grok.decision_timeout_s` 是否小于 HTTP 重试预算、单次请求 `grok.timeout_s` 是否太小、网络延迟 | 先看看板卡片的「降级原因」（那一列会写明是超时、限流还是 Schema 不符）；确认 `decision_timeout_s ≥ grok.timeout_s × (network.max_retries+1) + network.backoff_max_s × network.max_retries`，否则启动即报 `ConfigError`；查 `logs/grokbot.log` 的 `grok decision timed out` |
| `token budget exhausted` | 每日 token 用量超 `grok.daily_token_budget` | 调大预算，或收紧 `triggers.max_evaluations_per_hour` |
| 解析失败 | 模型返回了非 JSON | 看日志里的原始响应；确认 `response_format` 被服务端支持 |

`grokbot decide --symbol BTCUSDT` 是最快的诊断手段——它会打印原始提议与失败原因。

### 7.2 没有订单（风控在拒）

查审计库 `risk_evaluations` 表，或日志里的 `risk block [<rule>] <reason>`：

| 规则 | 常见原因 | 处理 |
| --- | --- | --- |
| `max_daily_loss` / `max_drawdown` | 当日已亏到阈值 | 这是熔断，**不要**直接调高阈值；先查为什么亏 |
| `max_total_exposure` | 敞口已满 | 正常，等仓位平掉 |
| `max_orders_per_minute` / `max_orders_per_day` | 频率超限 | 正常保护 |
| `min_confidence` | 模型置信度不够 | 正常；想放宽就调 `risk.min_confidence` |
| `min_order_size` | 数量太小 | 看提示里的 `the configured minimum` 还是 `the exchange minimum`：前者是 `risk.min_order_size`（**基础数量**口径，当前 `0.00001`），后者是交易所 `minQty` |
| `min_order_notional` | 名义金额太小 | `risk.min_order_notional`（当前 5 USDT，名义金额口径）或交易所 `NOTIONAL` 下限；两者都只拦**开仓单**，减仓/平仓单豁免本地的数量下限、名义下限与同时挂单上限 |
| `min_order_notional`（出现在保护性平仓失败里） | 仓位名义额已低于交易所下限 | 交易所规则无法豁免（现货 dust 卖不掉）。机器人会保留保护位并告警，需人工介入 |
| `price_out_of_range` / `price_tick` | 价格或精度不合规 | 检查 `size_quantum` 是否匹配交易所 `stepSize` |
| `duplicate_order` | 重复委托 | 正常保护 |
| `max_price_deviation` | 价格偏离参考价超 5% | 行情剧烈波动时的正常保护 |

### 7.3 行情陈旧

日志出现 `stale_data`。检查：

- 网络是否可达（`grokbot doctor`）。
- `market_data.max_staleness_s`（默认 15 秒）是否太短。
- `market_data.poll_interval_s`（默认 2 秒）是否太慢。

陈旧数据**不会**进模型上下文——这是刻意的，宁可不交易也不拿旧价格下单。

### 7.4 Binance 连不上

`http.py` 的熔断器会在连续 `network.circuit_failure_threshold`（默认 5）次失败后打开，
之后直接拒绝请求，等待 `network.circuit_reset_s`（默认 30 秒）进入半开状态。

检查：出口网络、代理（`network.proxy`）、地区限制、时间同步。

### 7.5 HTTP 429（被限流）

日志出现 `HTTP 429 from ...` 或 `... is cooling down ...` 时，说明对应主机正在限流：

- **429 不会被重试**：一次 429 就是一次失败（`RateLimitError`），随后来的是
  `network.rate_limit_cooldown_s`（默认 60 秒）的**主机冷却**——冷却期内该主机的请求
  在本地就被拒，**一个网络请求都不发**。连续 429 会把冷却翻倍，上限
  `network.rate_limit_cooldown_max_s`（默认 300 秒），一次成功响应清零。
- **排查**：日志里 `HTTP 429 from POST http://<网关>` 指向模型网关，
  `feed fetch failed for source=<host>` 指向新闻源。模型网关限流先确认是不是
  本机多个进程（`doctor` / `paper` / `decide` 同时在跑）在抢同一份配额；
  新闻源限流是按出口 IP 的（实测 CoinDesk 对本机代理出口持续 429），
  靠 `intel.feeds` 里的冗余源兜底。
- **缓解**：降低 `triggers.max_evaluations_per_hour`（少问几次）、
  调大 `network.rate_limit_cooldown_s`（更久不打扰它）、或换一条出口路由。
- **新闻源被限流时，先看 `intel.refresh_interval_s`**：这个值就是**对 RSS 源的请求频率**
  （主循环每 2 秒构建一次快照，摘要按这个间隔重抓）。出厂 300 秒 = 每源每小时 12 次；
  曾经硬编码的 60 秒 = 每源每小时 60 次，而模型最多 900 秒才读一次摘要——多出来的请求
  纯属浪费，还把限流窗口越推越长。日志里 429 的时间戳间隔正好等于刷新间隔时，就是它。
- 冷却期内决策会降级成 `DEGRADED`（不出单），冷却结束并成功一次后自动恢复。
  这里说的是 **HTTP 429 的主机冷却**：请求在本地被拒 → 模型调用失败 → 该次决策降级为
  `DEGRADED`。**止损后的标的冷却**（`risk.cooldown_after_stop_s`）机制不同：它在触发门控
  里就返回「本轮不评估」，**根本不产生决策行**，既不计入 `degraded` 计数，也不会留下卡片。

### 7.6 新闻源读取超时（read timeout）

日志出现 `HTTP timeout (attempt 1/2) GET <feed>` 或
`feed fetch failed for source=<host>: timeout after 15.0s` 时，有两种成因，先分清：

- **A｜长空闲后的失效连接（2026-12-13 15:20–16:42 实测）**：四个源**同时**超时，且时间戳
  恰好距上一轮 ≈ `intel.refresh_interval_s`（300 秒）。成因是 keep-alive 连接池：连接在
  空闲期内被对端关闭，下一轮复用这条已死的连接时，读操作一路等到超时才报错。
  对照实验（同一目标、顺序可控）：空闲 300 秒后复用池连接 → **15.5 秒超时、0 条**；
  同样空闲后新建连接 → **0.9 秒、7 条**。逐级空闲 0/60/120/180/240 秒全部正常，
  说明空闲本身无害，跨过 ≈300 秒复用旧连接才会炸。
  **已修复**：新闻专用会话现在每次请求后关闭连接（`Connection: close`），不可能再复用
  已失效的连接。实测跨 320 秒空闲后仍是 0.89 秒、7 条、零超时。
- **B｜出口链路整体卡住**：代理进程挂掉、隧道抖动或出口被针对时也会整轮超时，
  但时间戳与刷新间隔无关，空闲多短都会发生。判断方法见下面的「排查」。

- **代价**：四个源是**并发**抓取的（`intel.fetch_workers`，出厂 4），所以一轮只付
  **一个**超时，而不是四个；出厂配置（`intel.max_retries: 0`，不重试）下最坏 ≈
  **15 秒**。串行且重试 1 次时同样的故障要 31 秒；旧代码（四源串行、10 秒、不重试）
  是 40 秒。
- **重试**：单个源超时或网络错误的重试次数由 `intel.max_retries` 决定，**出厂 0
  （不重试）**——重试会把主循环的停顿翻倍；想给「隧道抖一下」的源第二次机会就调到 1。
  **HTTP 429 不重试**（见 §7.5）。
- **排查**：先看**超时那轮与上一轮的时间差**——≈`intel.refresh_interval_s` 指向成因 A
  （已修复，一般不再出现），与间隔无关则查代理进程是否活着、`intel.proxy` 是否是
  `socks5h://`（见 §2 的 `intel-route`）、代理出口 IP 是否被新闻站针对。
- **缓解**：调大 `intel.request_timeout_s`（给慢链路更多余量）、调小 `intel.fetch_workers`
  （回到串行，减轻单连接压力）、或换一条出口路由。

### 7.7 进程异常退出

主循环对单轮异常是**容错**的：捕获异常 → 记 `trading_cycle` 错误 → 继续下一轮。
真正会终止进程的是 `KeyboardInterrupt`（Ctrl+C）。

退出时 `shutdown()` 会：撤销所有未完成订单 → 关闭录制库 → 关闭审计库 → 关闭 HTTP 会话。

### 7.8 模型提议 `ADJUST_SL_TP`（调整止损 / 止盈）

`ADJUST_SL_TP` **不是订单**：它只重新定价一个已开仓位的保护价位，不下单、不改仓位。

| 日志 | 含义 |
| --- | --- |
| `adjusted protective levels for BTCUSDT: stop_loss 47690.0 -> 47750.0, ...` | 调整**已生效**，写回保护价位簿，下一轮即按新价位判断止盈止损 |
| `proposal for BTCUSDT rejected: ...` + 原因里带 `would be loosened` / `is on the wrong side` / `no open position to adjust` | 提议**被拒**（放宽保护、价位在价格错误一侧、没有持仓） |
| 审计库 `decisions.action = ADJUST_SL_TP` | 模型**提过**这个动作；是否生效看日志 |

- 该动作**只在有持仓时**可用，且只能**收紧**：多头止损只能上移、止盈只能下移。
- `null` 表示**保持不变**，不是「取消保护」。
- 生效时会发一条 `decision` 通知与一条 `protective_adjustment` 事件。
- 详细规则见 `docs/GROK_INTEGRATION.md` §8.1。

---

## 8. 优雅停机

| 方式 | 行为 |
| --- | --- |
| Ctrl+C | `KeyboardInterrupt` → `shutdown()` → 撤单、关库 |
| `--duration` 到期 | 循环自然结束 → `shutdown()` |
| `--iterations` 到期 | 同上 |
| `grokbot kill-switch engage` | **不退出进程**，只是停止下单；进程继续跑 |

注意：**kill switch 不等于停机**。要真正停机请 Ctrl+C 或设置 `duration`/`iterations`。

`shutdown()` 的顺序是：撤单 → **停掉看板线程** → 关审计库 → 关 HTTP 会话。
看板排在关库之前，因为它要读审计库；顺序反了会出现「请求打到已关闭的数据库」。

---

## 9. 作为系统服务运行

`grokbot` 是一个普通的 Python 程序，可以用任何进程管理器托管。

**Linux（systemd）** 示例：

```ini
[Unit]
Description=grokbot trading bot
After=network-online.target

[Service]
Type=simple
User=trader
WorkingDirectory=/opt/grokbot
Environment=XAI_API_KEY=...
Environment=BINANCE_API_KEY=...
Environment=BINANCE_API_SECRET=...
Environment=GROKBOT_MODE=paper
ExecStart=/opt/grokbot/.venv/bin/grokbot paper --duration 3600
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

**Windows**：用 NSSM 或任务计划程序，把工作目录设为仓库根目录
（相对路径 `config/config.yaml`、`data/`、`logs/` 都相对于工作目录）。

要点：

1. **工作目录必须是仓库根**，否则相对路径全部失效。
2. 密钥用服务管理器的环境变量注入，**不要**写进 unit 文件或 `.env` 提交进仓库。
3. `Restart=on-failure` + `RestartSec` 防止网络抖动导致反复重启风暴。
4. 如果要跑 `live`，**不要**在 unit 里加 `--yes` 之外还要确认 `GROKBOT_MODE=live` 与账户权益一致。

---

## 10. 备份与数据

| 路径 | 内容 | 建议 |
| --- | --- | --- |
| `data/audit.sqlite` | 决策与订单审计 | 每日备份，这是复盘的唯一依据 |
| `data/marketdata.sqlite` | 行情录制 | 保留，供回测；体积大可定期清理 |
| `data/kill_switch.json` | 紧急停止状态 | 不需要备份 |
| `logs/grokbot.log` | 运行日志 | 按需轮转 |

审计库用 WAL 模式，备份时建议用 `sqlite3 data/audit.sqlite ".backup"` 而不是直接复制文件。

---

## 11. 上线检查清单

在动真金白银之前，逐条确认：

- [ ] `grokbot doctor` 全部通过（含联网检查）
- [ ] `grokbot decide --symbol <你的标的>` 的输出合理
- [ ] `grokbot paper --duration 1800` 跑满 30 分钟无异常
- [ ] 审计库里能看到完整的决策、风控裁定与订单记录
- [ ] `risk.bankroll` 已设为**账户真实权益**
- [ ] 告警通道已测试过（`alerts-test`），且 `dry_run` 已按需关闭
- [ ] `grokbot kill-switch engage` 验证过能挡住下单
- [ ] Binance API key 的**权限范围**符合预期（只现货交易，不提现）
- [ ] 确认理解：当前**没有人工审批门控**，模型提议会直接进入风控与下单流程
