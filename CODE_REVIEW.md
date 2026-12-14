# grokbot v1.0.0 代码审查报告

| 项目 | 内容 |
| --- | --- |
| 审查对象 | `src/grokbot`（48 个 Python 模块）+ `tests/`（基线 249 passed） |
| 版本 | `v1.0.0`（tag object `8c32586` → commit `4143189`），仓库仅有一次初始提交 |
| 审查日期 | 2026-12-10 |
| 审查方式 | 主会话逐文件通读 + 2 个并行 verifier 子代理交叉核验 + 对每条候选缺陷做可执行复现 |
| 审查约束 | 只读（未修改任何源码、未提交、未推送）；所有外部依赖以假 transport / 假 session 复现（本机无 `api.x.ai`、`api.binance.com` 网络） |

---

## 结论摘要

共记录 **28 条可复现缺陷**：Critical 3 条、High 10 条、Medium 11 条、Low 4 条。

> 这 28 条是**首轮代码审查**的结论，全部已修复。之后的**两轮复审**又各自新查出缺陷并已修复：
> **F1–F4**（2026-12-12，见下文「复审发现与修复」）与 **F5–F6**（2026-12-13，两小时实盘暴露的两个 P0，
> 见文末「第二轮」）。这 6 条不计入上面的 28 条统计。

其中最要紧的是三条内核缺陷，它们直接推翻项目 README 与 `docs/` 承诺的两条核心性质——**fail-closed 风控**与**降级不阻塞主循环**：

1. **执行层把所有订单数量硬编码压到 2 位小数**（`execution/engine.py:212`）。BTC 这类高价币的最小下单量是 `0.001`，被压成 `0.00` 后直接被 `min_order_size` 守卫拒绝——**BTC 完全无法开仓，同样无法平仓**。而 `risk.size_quantum`（默认 `0.001`）本身是配好的、并在 `config.py` 里做了校验，却因为执行层的这一次多余量化而彻底失效。
2. **无持仓时 `SELL` 会建立裸空仓**（`execution/engine.py:198-210`）。这是一个 Binance **现货**机器人，现货不可做空，但代码允许凭空开出负仓位并且现金凭空增加。
3. **风控在熔断后禁止自己减仓**。`max_daily_loss` / `max_total_exposure` 触发后，连保护性平仓（CLOSE）都会被同一套风控规则拒绝；更糟的是 `app.py:409` 在平仓失败后**无条件删掉该仓位的止损位**，仓位从此彻底失去保护。

其余高频失效点：kill switch 文件格式异常会让整个机器人崩溃；每日 token 预算永不跨日重置且耗尽时完全静默；告警 dry-run 日志把 Telegram token 与飞书/Slack webhook 原文打进日志；新闻相关性对真实交易对符号（`BTCUSDT`）恒为 0，导致新闻/情绪链路整体失效。

---

## 严重度定义

| 级别 | 含义 |
| --- | --- |
| **critical** | 使机器人无法在其目标市场正常交易，或破坏账户记账/风控语义 |
| **high** | 破坏 README/`docs/` 明示的安全承诺（fail-closed、不中断、不泄密），或使某条业务链路恒定失效 |
| **medium** | 功能可用但语义错误、配置失效，或在特定输入下产生错误结论 |
| **low** | 口径/可观测性/线程安全等次级问题 |

---

# Critical

- **[severity: critical] 执行层硬编码 2 位小数量化，把 BTC 等高价币的下单量压成 0** — `src/grokbot/execution/engine.py:212-215`（相关：`src/grokbot/risk/manager.py:261`）

  **Trigger**：`engine._build_order` 在拿到 `risk.size_order()` 返回的数量后，先执行 `size.quantize(Decimal("0.01"), ROUND_DOWN)`，再套用 `risk.size_quantum`。`size_order` 末尾已按 `size_quantum`（默认 `0.001`）正确量化过一次，但执行层的这次 2 位小数量化发生在其之前，把精度直接抹掉。

  **Impact**：BTC 价格 60000、bankroll 1000 时，风控算出的下单量为 `0.003` → 被压成 `0.00` → 命中 `min_order_size` 守卫被拒；`CLOSE` 走同一路径（`engine.py:200` 取 `abs(position.size)`），小仓位同样变成 `0.00` 而**无法平仓**。也就是说机器人对 BTC 这类主流标的既不能开仓也不能止损。实测：

  ```
  ok=False rule=min_order_size reason=size 0.00 below 0.001
  ```

  **Remediation**：删除 `engine.py:212` 的 `quantize(Decimal("0.01"))`，只保留按 `size_quantum` 的量化；数量精度应由 `risk.size_quantum` 与交易所 `LOT_SIZE` 过滤器单一来源决定。

- **[severity: critical] 无持仓时 SELL 会建立裸空仓（现货机器人做空）** — `src/grokbot/execution/engine.py:198-210`（相关：`src/grokbot/risk/manager.py:200-209,336-344`）

  **Trigger**：模型给出 `SELL` 提案，而该 symbol 当前无持仓。`_build_order` 对非 `CLOSE` 动作一律走 `risk.size_order(side=SELL, ...)`；`market_headroom` 在 `position is None` 时 `current=0`、`reducing=False`，返回完整的 `cap_shares`，即允许开出一个全新空头。`risk.evaluate` 只检查敞口上限，不检查"卖之前是否有多头"。

  **Impact**：在 Binance 现货上这会直接被交易所拒单（`reduceOnly` 不适用、无对应持仓）；在 paper 模式下则产生真实的错误账：实测卖出 0.10 ETH（@2000）后 `position.size = -0.1`、`cash = 1199.9`、`equity = 999.9`——现金凭空增加 200，持仓为负。空仓还会污染 `total_exposure`、`market_headroom`、止损计算与审计流水。

  **Remediation**：在 `risk.evaluate` 中显式区分"平多"与"开空"：无多头持仓的 `SELL` 必须拒绝（现货）或改为 `CLOSE`；`market_headroom` 对 `SELL` 且无多头时返回 0。

- **[severity: critical] `total_exposure` 用净市值计算，总敞口上限形同虚设** — `src/grokbot/risk/manager.py:113-119`（相关：`src/grokbot/models.py:283-289`、`risk/manager.py:356-364`）

  **Trigger**：`Portfolio.market_value` = `sum(p.size * p.last_mark)`，即多空**净额**；`total_exposure` = 该净值 / equity。`evaluate()` 里的 `projected_exposure_value` 同样基于净额。

  **Impact**：一旦账户同时存在多头和空头（上一条缺陷使空头很容易产生），二者相互抵消：实测毛敞口 186000 时 `total_exposure` 报 `0.0`，`max_total_exposure`（默认 60%）永远不会触发。风控看到的是"没有敞口"，实际风险敞口却是名义值的数倍。

  **Remediation**：`total_exposure` 与 `projected_exposure_value` 改用毛额 `sum(abs(p.size) * mark)`；单 market 的敞口同样按毛额计。

---

# High

- **[severity: high] `max_orders_per_day` 永远不可能触发** — `src/grokbot/risk/manager.py:285-294`（相关：`risk/manager.py:135-141`）

  **Trigger**：`check_limits()` 先求值 `self.orders_last_minute`——这个 property **有副作用**，会把 `_order_times` 这个 deque 里超过 60 秒的记录 `popleft` 掉；紧接着第 290 行用 `len(self._order_times) >= self.config.max_orders_per_day` 判断，但此时 deque 里只剩最近 1 分钟的记录。

  **Impact**：`max_orders_per_day`（默认 200）实际阈值变成了"1 分钟内 200 单"，而 1 分钟上限本身是 10 单——两者不可能同时满足。每日下单量限制完全无效，bot 可以在一天内无限次下单（只受每分钟 10 单和循环节流约束）。

  **Remediation**：把"最近一分钟"与"今日累计"拆成两个独立计数（今日计数只在 `_roll_day()` 里清零），不要复用同一个被裁剪的 deque。

- **[severity: high] 风控熔断后禁止自己减仓，保护性平仓被同一套风控规则拒绝** — `src/grokbot/risk/manager.py:264-294` + `src/grokbot/execution/engine.py:116-128`（相关：`src/grokbot/app.py:370-417`）

  **Trigger**：日亏损超过 `max_daily_loss` 或总敞口超过 `max_total_exposure` 后，`engine.execute` 对**任何**订单（包括 `CLOSE`）先调 `risk.evaluate` → `check_limits()` → 直接 `RiskViolation` → 订单被拒。

  **Impact**：熔断状态下机器人无法减仓、无法止损、无法平掉亏损仓位，只能继续持有敞口——风控从"限制风险"变成"锁死风险"。实测拒绝规则为 `max_daily_loss` / `max_total_exposure`。

  **Remediation**：`check_limits` 对减仓方向（平多、减仓）放行；敞口与日亏检查只应作用于**增加**风险的订单。

- **[severity: high] 保护性平仓失败后止损位被无条件删除，仓位永久失去保护** — `src/grokbot/app.py:407-409`（相关：`app.py:419-431`）

  **Trigger**：`_protective_exits` 执行平仓信号后，**不检查** `result.ok` 就执行 `self._protective.pop(symbol, None)`。

  **Impact**：只要平仓因任何原因被拒（上一条的熔断拒绝、守卫 `min_order_size`、行情过期导致的 `no_price`、下单失败），该仓位的 stop-loss / take-profit 记录就被删除。而 `_remember_protective_levels` 只在**下一次成功开仓**时才会重建止损位——持仓期间不会重建。结果是仓位还在、止损没了，而且没有任何告警区分"已平仓"和"平仓被拒"（`app.py:410-416` 无论成败都发 `protective exit` 告警）。

  **Remediation**：仅在 `result.ok` 为真时移除保护位；失败时保留并重试，同时把"平仓被拒"作为 `critical` 级别告警上报。

- **[severity: high] 畸形 kill-switch 文件抛 ValueError，整个交易循环崩溃；写入非原子且解析失败按"未拉起"处理（fail-open）** — `src/grokbot/killswitch.py:44-51,54-70,73-78`（相关：`src/grokbot/app.py:594`）

  **Trigger**：`read_state` 用 `try/except (OSError, ValueError)` 包住了 `json.loads`，但 `KillSwitchState.from_dict` 在 **try 之外**（`killswitch.py:70`），其中 `timestamp=float(data.get("timestamp") or 0.0)` 对字符串时间戳（如 `"2026-12-10"`）抛 `ValueError`。`app.run()` 第 594 行调用 `_check_kill_switch()` 时没有 try 包裹。

  **Impact**：实测 `ValueError: could not convert string to float: '2026-12-10'` 直接抛出 `read_state` → 整个 bot 崩溃退出（而不是"拒绝交易"）。反向问题同样存在：`write_state` 用 `write_text` 非原子写（`killswitch.py:77`），进程在写入中途被杀会留下半截 JSON；此后 `read_state` 走到 `json.loads` 失败分支 → 返回"未拉起"状态 → **kill switch fail-open，机器人在人工已拉下急停开关的情况下继续交易**。

  **Remediation**：`from_dict` 放进同一个 try 内并对非法值做兜底；解析失败必须按 **engaged=True** 处理（fail-closed）；`write_state` 改为写临时文件 + `os.replace` 原子替换。

- **[severity: high] 每日 token 预算从不跨日重置，且耗尽时完全静默** — `src/grokbot/llm/grok.py:137-141,188-199,309-316`

  **Trigger**：`reset_daily_budget()` 在整个 `src/` 中**没有任何调用点**（全仓 grep 仅命中定义处）。`_check_budget` 用累计的 `self._stats["total_tokens"]` 与 `daily_token_budget` 比较，跨天后计数不归零。此外 `decide()` 的 `except BudgetExceededError` 分支（`grok.py:309-316`）既不增加 `self._stats["errors"]`，也不打任何日志——而同一函数里其它所有异常分支都会 `logger.warning` + `errors += 1`。

  **Impact**：实测统计为 `{'errors': 0, 'budget_exhausted': 1}`——预算耗尽后机器人**静默停摆**：所有决策都降级为 HOLD，但日志、监控计数器、告警链路里看不到任何异常，`errors` 恒为 0，运维无法察觉"模型已停止工作"。第二天零点预算也不会恢复，机器人永久瘫痪。

  **Remediation**：在主循环每日切换处调用 `reset_daily_budget()`；`BudgetExceededError` 分支必须 `errors += 1` 并 `logger.warning`，同时触发告警。

- **[severity: high] dry-run 告警日志把 Telegram token、飞书/Slack webhook 原文打进日志** — `src/grokbot/alerts.py:87-91`（相关：`alerts.py:109-132,135-162`）

  **Trigger**：`_WebhookChannel._post` 在 `dry_run` 分支直接 `logger.info("[dry-run] %s alert -> %s: %s", self.name, self.url, text)`，而 `self.url` 对 Telegram 是 `f"{TELEGRAM_API}/bot{bot_token}/sendMessage"`（`alerts.py:155`），对飞书/Slack 就是完整 webhook URL。

  **Impact**：实测输出 `grokbot.alerts [dry-run] telegram alert -> https://api.telegram.org/bot123456:SECRET-TOKEN/sendMessage: ...`。任何能读日志的人（日志文件、告警转发、日志聚合平台）都能直接拿到机器人 token 并以该 bot 身份发消息；飞书/Slack webhook 同样可直接被用于向群里发任意消息。`dry_run` 恰是默认与推荐的上线前配置。

  **Remediation**：dry-run 日志中把 URL 脱敏（只保留 host 与路径，token 段替换为 `***`）；真实发送路径的异常日志也要检查是否回显了 URL。

- **[severity: high] K 线 `high`/`low`/`volume` 为 None 时抛 TypeError，整个交易周期中断** — `src/grokbot/features/indicators.py:209-221`

  **Trigger**：循环里只有 `close` 被 try/except 保护（`indicators.py:214-217`），而 `highs.append(float(candle.get("high", close_value)))`（第 219 行）在键存在但值为 `None` 时执行 `float(None)` → `TypeError`，没有任何捕获。

  **Impact**：任意一根 K 线缺 `high` 即抛出未捕获异常。`compute_indicators` 由 `SnapshotBuilder.build` 调用，位于 `app.step()` 的 try 之外（`app.py:307`）→ 抛错后整个交易周期 abort，该 symbol 本轮完全不参与决策；若发生在 `_protective_exits` 之前，还会连带影响止损检查。

  **Remediation**：`high`/`low`/`volume` 采用与 `close` 相同的"解析失败则跳过该根 K 线"的处理，或在缺值时回退到 `close`。

- **[severity: high] 新闻相关性对真实交易对符号恒为 0，整个新闻/情绪链路失效** — `src/grokbot/intel/news.py:37-55,139-150,153-184`（相关：`config.py` 的 `GROKBOT_SYMBOLS`）

  **Trigger**：`SYMBOL_ALIASES` 只按裸 ticker 索引（`"BTC"`、`"ETH"`…），而 `_keywords_for` 用 `SYMBOL_ALIASES.get(upper, ())`，`upper` 是配置里的完整交易对（`BTCUSDT`）→ 永远命中不到别名表。

  **Impact**：实测 `relevance(item, ['BTCUSDT']) = 0.0`，而 `relevance(item, ['BTC']) = 0.5`。由于 `min_relevance` 默认 0.2，按真实配置（`BTCUSDT`/`ETHUSDT`…）过滤后新闻集合恒为空 → 提示词里的 `news` 段永远是空的，`has_news` 触发器永不触发，情绪分析也永远拿不到输入。整条资讯链路在生产配置下静默失效。

  **Remediation**：`_keywords_for` 先剥离交易对后缀（`BTCUSDT` → `BTC`）再查别名表，或在别名表里补全带后缀的键。

- **[severity: high] 未成交的 LIMIT 单在 paper 模式阻塞主循环 30 秒** — `src/grokbot/execution/engine.py:250-270`（相关：`config.py` 的 `execution.order_timeout_s`）

  **Trigger**：`_collect_fills` 在 `wait_for_fills=True` 且订单状态为 `LIVE` 时，用 `time.monotonic()` 轮询到 `deadline = now + order_timeout_s`（默认 30 秒）为止。

  **Impact**：实测一个不成交的 LIMIT 单让单次 `engine.execute` 耗时 **30.1 秒**。paper/live 模式下这发生在主交易循环内 → 行情刷新、止损检查、模型调用全部被挂起 30 秒。在波动行情中，单个未成交单就足以让机器人错过止损触发点。

  **Remediation**：paper 模式不应等待成交（回测里已经用 `wait_for_fills=False`）；live 模式下等待应放在独立线程或由后续轮询异步收集，不应阻塞交易循环。

- **[severity: high] 工具调用响应被直接丢弃，模型永远无法完成多轮推理，永久 HOLD** — `src/grokbot/llm/grok.py:268-284,348-361`（相关：`src/grokbot/app.py:155-161`）

  **Trigger**：模型返回 `tool_calls` 时，`message["content"]` 通常为 `None`；`chat()` 把 `content` 归一为 `""`，`decide()` 随即 `json.loads("")` → `ValueError` → 返回 `degraded=True`、无决策。`run_tool_loop` 在全仓无调用点，工具循环从未被执行。

  **Impact**：任何触发工具调用的场景（模型想先看行情快照再决定）都会降级为 HOLD，而日志里只有一句 `invalid decision json`——运维会误判为"模型输出格式不稳定"，实际是工具协议根本没接通。

  **Remediation**：在 `decide()` 中检测 `result.tool_calls` 并转入工具循环（执行工具后把结果追加进 messages 再请求一次）；`content` 为空但存在 `tool_calls` 时不得按 JSON 解析失败处理。

---

# Medium

- **[severity: medium] 单一熔断器不按 host 隔离，模型侧故障会熔断交易所行情链路** — `src/grokbot/http.py:54-93,136-137,192-210`

  **Trigger**：`ResilientSession` 持有单个 `CircuitBreaker` 实例，所有请求（x.ai、Binance、告警 webhook）共用。`record_failure` 累加的是同一个计数器。

  **Impact**：x.ai 连续返回 5 次 5xx → 熔断器打开 → 同一 session 上的 Binance 行情请求全部被 `CircuitOpenError` 拒绝 → 机器人拿不到行情、无法交易，而故障源其实在模型侧。影响面被放大到整个网络层。

  **Remediation**：按 host（或按客户端实例）各持一个熔断器。

- **[severity: medium] Grok 客户端改写共享 `ResilientSession` 的超时，污染 Binance 与告警请求** — `src/grokbot/llm/grok.py:155-171`（第 163 行）

  **Trigger**：`_default_transport` 里执行 `session.timeout_s = timeout_s`，而 `self._session` 在注入时是 app 与 Binance/告警共享的那个实例。

  **Impact**：模型请求一旦把 session 超时改成 30 秒，交易所行情与告警 webhook 的超时也随之变成 30 秒（或反向），请求耗时行为失去控制；且这是对共享对象的隐式全局副作用，调用方不可见。

  **Remediation**：给模型调用单独建 session，或改为按请求传 timeout（`ResilientSession.post` 已支持的话就不要写回实例属性）。

- **[severity: medium] 提示词里的新闻条目重复且来源单一** — `src/grokbot/llm/prompts.py:132-135`（相关：`prompts.py:83-87,109-113`，`src/grokbot/decision.py:298-304`）

  **Trigger**：`decision.py` 同时把 `snapshot.news` 放进 `context`（经 `MarketSnapshot.to_context()`）和独立的 `request.news` 参数；`build_messages` 又执行 `merged["news"] + news` 并截断到 `MAX_NEWS=10`。

  **Impact**：同一批新闻在上下文里被拼接两遍。6 条新闻时截断后的结果是 `[n3,n4,n5,n6,n1,n2,n3,n4,n5,n6]`——近一半槽位是重复条目，真正被模型看到的独立新闻只有 5 条左右。

  **Remediation**：`build_messages` 里对 news 做去重（按 id）后再截断；或二选一——要么只用 context 里的 news，要么只传独立参数。

- **[severity: medium] 空头部分平仓后平均成本记错** — `src/grokbot/risk/manager.py:166-181`

  **Trigger**：`Side.SELL` 分支在 `position.size <= 0` 时执行 `total_cost = position.avg_price * abs(position.size) + price * size`、`position.size -= size`，随后 `position.avg_price = total_cost / abs(position.size)`。

  **Impact**：空头部分回补时，`total_cost` 里混入了回补价，但分母是**回补后**的剩余空头量，均价被系统性压低。实测：入场价 2000 的 0.2 空头回补一半后，剩余 0.1 空头的 `avg_price` 变成 1990，而正确值应为 2000。后续的止损/止盈判定（`risk/manager.py:396` 的 `(mark - avg_price) * size`）因此全部偏移。

  **Remediation**：部分减仓不应改动均价。均价只在仓位方向翻转或归零时更新。

- **[severity: medium] `suggested_position_pct` 语义错位：模型的"占总资金百分比"被当作"占总敞口上限百分比"** — `src/grokbot/decision.py:82-93,152`（相关：`src/grokbot/llm/schema.py:172-173`）

  **Trigger**：schema 描述 `suggested_position_pct` 为"as a fraction of the bankroll"，提示词也要求模型给资金占比；但 `size_weight()` 计算的是 `pct / max_position_per_market`（默认 cap=0.25），再被 `risk.size_order` 当作**风险预算的权重**（`equity × risk_per_trade × weight`）使用。

  **Impact**：实测（bankroll=1000，ETH@2000）：

  | 模型请求 | 实际 weight | 实际名义 | 请求名义 |
  | --- | --- | --- | --- |
  | 5% | 0.20 | 40（4%） | 50 |
  | 10% | 0.40 | 80（8%） | 100 |
  | 25% | 1.00 | 200（20%） | 250 |
  | 50% | 1.00 | 200（20%） | 500 |
  | 100% | 1.00 | 200（20%） | 1000 |

  即：所有 ≥25% 的请求被截成同一个尺寸，模型无法表达更大仓位；而 25% 以下的请求又系统性偏小（只有请求值的 0.8 倍）。

  **Remediation**：明确单一语义。若坚持"占总资金百分比"，`size_weight` 应直接用 `pct`，并由 `risk.size_order` 按目标名义金额反推数量；`max_position_per_market` 作为独立上限在 `risk.evaluate` 里拦截，而不是混进 weight 换算。

- **[severity: medium] `screen_decision` 不校验 `take_profit` 方向** — `src/grokbot/decision.py:120-160`（对照：`decision.py:70-79`）

  **Trigger**：对 `stop_loss` 有 `stop_on_correct_side()` 校验（BUY 要求 stop < price、SELL 要求 stop > price），但 `take_profit` 完全没有对称校验。

  **Impact**：模型给出 `BUY` + `take_profit=100`（远低于入场价）也会被放行；该值随后写入 `signal.metadata["take_profit"]` 并被 `app._remember_protective_levels` 记为止盈位 → 一旦价格回落到 100 附近，机器人会把它当成"止盈触发"而平仓，实际是止损。语义反转且无告警。

  **Remediation**：为 `take_profit` 增加对称的方向校验（BUY 要求 tp > price，SELL 要求 tp < price），不满足即降级为 HOLD。

- **[severity: medium] 价格移动触发器基准价每周期刷新，几乎永不触发** — `src/grokbot/triggers.py:131-134,168-175`（相关：`src/grokbot/app.py:345-352`）

  **Trigger**：`app._should_evaluate` 在每次 `gate.should_evaluate()` **之后**无条件调用 `gate.note_price(symbol, price)`，把基准价覆盖成当前价。于是 `should_evaluate` 中的 `move = abs(price - previous) / previous` 比较的是"本周期 vs 上周期"，而不是"本周期 vs 60 秒前"。

  **Impact**：文档描述的是"价格相对近期移动超过 `event_price_move_pct`（默认 5%）"，实际要求 5% 的跳空必须发生在**一个轮询周期内**（秒级）。实测 5% / 60 秒的价格移动从未触发该触发器 → 模型只在定时器触发时被调用，价格异动这条最重要的唤醒路径形同虚设。

  **Remediation**：`note_price` 只在触发器真正命中时更新基准，或另设一个带时间戳的价格历史，用 `now - 60s` 的价格作比较基准。

- **[severity: medium] `risk.stop_loss_pct` 只在回测中生效，实盘/模拟盘链路从不调用** — `src/grokbot/risk/manager.py:376-397`（相关：`src/grokbot/simulation/backtest.py:193`、`src/grokbot/app.py:370-417`）

  **Trigger**：`RiskManager.stop_loss_signals(marks)` 全仓**只有回测引擎调用**；`app.py` 的 `_protective_exits` 只认模型给出的 `signal.metadata["stop_loss"]` / `take_profit`，从不参考 `risk.stop_loss_pct`。

  **Impact**：`stop_loss_pct`（默认 2%）在真实交易链路中完全无效——实盘的风控止损完全依赖模型自己在提案里给出 `stop_loss`。同时回测与实盘的行为不一致：回测有固定比例止损，实盘没有，因此**回测结果系统性乐观**，不能用来验证实盘策略（这恰好是本项目"自研回测"的核心卖点）。

  **Remediation**：在 `app._protective_exits` 中同时应用 `risk.stop_loss_signals`；或者把 `stop_loss_pct` 从配置中移除并明确文档说明止损只由模型提供。

- **[severity: medium] 回测指标口径错误：`signals_generated` 恒等于处理过的行情数，`signals_actionable` 把止损单也算作策略信号** — `src/grokbot/simulation/backtest.py:233-235`（相关：`backtest.py:190-202,210-214`）

  **Trigger**：`signals_generated=steps`（`steps` 是行情条数，与策略是否产生信号无关）；`signals_actionable=sum(1 for o in orders if o.ok)` 统计的是**所有成交订单**，其中包含 `risk.stop_loss_signals` 产生的保护性平仓。`exposure_ratio` 用"权益发生变化的步数占比"计算（`backtest.py:210-216`），与"仓位敞口占比"不是一回事。

  **Impact**：回测报告里的策略行为指标全部失真：策略可能一个信号都没产生，`signals_generated` 仍显示为 N；止损单被计成"可执行信号"，虚高模型表现；`exposure_ratio` 数值无意义。

  **Remediation**：分别统计 `strategy_signals`、`strategy_signals_actionable`、`protective_exits`；`exposure_ratio` 改用 `sum(|position value|)/equity` 的时间加权平均。

- **[severity: medium] 写工具黑名单漏项，且 `ensure_read_only` 只校验常量列表而非实际发送的工具集** — `src/grokbot/llm/tools.py:14-33,156-163`

  **Trigger**：`WRITE_TOOL_NAMES` 只含 `place_order / create_order / cancel_order / set_leverage / transfer / withdraw`，缺少 `update_order / submit_order / market_order / buy_btc / sell_eth / set_stop_loss / close_position` 等常见命名；`ensure_read_only` 校验的是模块常量 `READ_ONLY_TOOLS`，而不是实际随请求发出的工具集合。

  **Impact**：只要将来在 `READ_ONLY_TOOLS` 中加入一个名称不在黑名单里的写工具，`ensure_read_only` 仍会放行，安全检查形同虚设。

  **Remediation**：`ensure_read_only` 应对**传入的工具列表**逐个校验；黑名单改为按前缀 + 显式名单双层匹配，并补齐上述命名。

- **[severity: medium] 四个已定义、已校验却从未接线的配置项** — `src/grokbot/config.py:55-61,170-190,285,339`

  **Trigger**：以下配置在 `config.py` 中定义并做了 `validate()` 校验，但全仓没有任何读取点：

  | 配置项 | 默认值 | 状态 |
  | --- | --- | --- |
  | `risk.cooldown_after_stop_s` | 1800.0 | 止损后应冷却 30 分钟，实际无冷却 |
  | `risk.max_leverage` | 1.0 | 只在审计记录里回填（`app.py:480`），不参与任何校验 |
  | `grok.price_band_pct` | 0.02 | 不影响提示词内容 |
  | `intel.use_grok_sentiment` | False | 情绪分析链路恒不启用 |

  **Impact**：运维改这些值没有任何效果，却被 `config.py` 的校验逻辑和文档口径暗示为生效项；尤其 `cooldown_after_stop_s`（止损后冷却）缺失会让机器人止损后立刻重新进场。

  **Remediation**：要么接线，要么从配置模板与文档中移除（`GROKBOT_XAI_API_KEY` 已属后者，见文末"文档已声明"一节）。

---

# Low

- **[severity: low] 情绪摘要算出来了但进不了提示词** — `src/grokbot/llm/prompts.py:21-33`（对照：`src/grokbot/models.py:247,250-266`）

  **Trigger**：`SUPPORTED_KEYS` 不含 `sentiment`，而 `MarketSnapshot.to_context()` 会输出 `"sentiment": dict(self.sentiment)`。`render_context` 按 `SUPPORTED_KEYS` 白名单过滤 → `sentiment` 键被丢弃。

  **Impact**：情绪分析（若有实现）计算的成本全部浪费，模型永远看不到情绪信号。

  **Remediation**：把 `sentiment` 加入 `SUPPORTED_KEYS`，或在文档中说明情绪不进入提示词。

- **[severity: low] 审计库 sqlite 连接未设 `check_same_thread=False`，跨线程写入会抛 ProgrammingError** — `src/grokbot/audit.py:145`

  **Trigger**：`sqlite3.connect(self.path, isolation_level=None)` 使用默认的 `check_same_thread=True`；`AuditStore` 的写入方法都在 `self._lock` 保护下执行，但 sqlite 的线程检查发生在**连接**层面，锁并不能绕过它。

  **Impact**：只要有一个审计写入发生在非创建线程（例如告警回调线程、行情回调线程），就会抛 `sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that same thread`，丢失该条审计记录（取决于调用方是否捕获）。

  **Remediation**：`sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)`。

- **[severity: low] 未标记仓位的 `market_value` 静默返回 0** — `src/grokbot/models.py:217-221`（相关：`models.py:283-289`）

  **Trigger**：`Position.market_value` 在 `last_mark is None` 时返回 `Decimal(0)`。

  **Impact**：`Portfolio.equity = cash + market_value` 会把"没有市价"当成"市值为零"，敞口与权益在标记之前被低估。引擎在 `engine.py:105-106` 会先标记再评估，所以主链路暂时安全，但任何绕过该路径的调用（审计、快照构建、单元测试外的新代码）都会读到偏小的权益。

  **Remediation**：无标记时应回退到 `avg_price`（或显式抛错），而不是 0。

- **[severity: low] 错误监控的滑动窗口没有成功路径复位，且阈值命中后每次错误都会重复告警** — `src/grokbot/monitoring.py:54-68,70-73`

  **Trigger**：`record_success()`（清空滑动窗口）在 `src/` 中**没有任何调用点**；`record_error` 在 `window_count >= threshold` 时**每次都**调用 `raise_alert`。

  **Impact**：`ErrorMonitor` 实际是"累计计数"而非"滑动窗口"：一次故障风暴过后，接下来 5 分钟内的每一条错误都会各发一次 `error_rate` 告警，形成告警风暴；文档中"成功即复位"的语义没有实现。

  **Remediation**：在成功的关键操作后调用 `record_success()`；告警加去重/冷却（同一 `kind` 在窗口内只发一次）。

---

# 复现方法

所有缺陷均可用下列方式在无外网条件下复现（假 transport / 假 session）。基线：

```powershell
$py='H:\MovedFolders\.minimax\sessions\mvs_6f8be6316110401c9fc256e52e4daafa\workspace\.venv\Scripts\python.exe'
$w='H:\MovedFolders\.minimax\sessions\mvs_609324ca8db0402289727624fac6991f\workspace'
$env:PYTHONPATH="$w\src"

# 全量测试基线
& $py -m pytest "$w\tests" -q 2>&1 | Select-Object -Last 4
```

关键复现（脚本已写入工作区 `_tmp_review_pct.py` 等临时文件，可直接重跑）：

| 缺陷 | 复现要点 | 实测输出 |
| --- | --- | --- |
| C1 数量量化清零 | 构造 `BTCUSDT` @60001 的 OrderBook，`RiskManager.size_order` → `ExecutionEngine.execute` | `ok=False rule=min_order_size size=0.00` |
| C2 裸空仓 | 无持仓时对 ETH 发 SELL | `position.size=-0.1 cash=1199.9 equity=999.9` |
| C3 敞口净额 | 多空对冲 | `total_exposure=0.0`（毛敞口 186000） |
| H1 日单上限 | 连续 300 次 `register_order()` 后 `check_limits()` | PASS（未触发 `max_orders_per_day`） |
| H4 kill switch | 写入 `{"engaged":true,"timestamp":"2026-12-10"}` 后 `read_state()` | `ValueError: could not convert string to float` |
| H5 预算耗尽 | `_check_budget` 越界后 `decide()` | `{'errors': 0, 'budget_exhausted': 1}`（无日志） |
| H6 密钥泄露 | `TelegramChannel('123456:SECRET-TOKEN','chat-1',dry_run=True).send(...)` | `[dry-run] telegram alert -> https://api.telegram.org/bot123456:SECRET-TOKEN/sendMessage` |
| H7 指标异常 | 一根 K 线 `high=None` | `TypeError: float() argument must be a string or a real number, not 'NoneType'` |
| H8 新闻相关性 | `relevance(item, ['BTCUSDT'])` vs `['BTC']` | `0.0` vs `0.5` |
| H9 阻塞 30 秒 | paper 模式提交不成交 LIMIT 单 | `elapsed=30.1s` |
| M5 仓位语义 | 见正文表格 | 25%/50%/100% 三种请求得到同一名义 200 |

---

# 已确认为「文档已声明」而非缺陷的事项

以下能力在 PRD/需求中提及但未实现，且**文档中已明确声明**，因此不计入缺陷清单：

- Discord 告警通道、人工审批门控、撤单重挂、对账流程。
- `config.py` 模块 docstring 中提到的 `GROKBOT_XAI_API_KEY` 环境变量（实现中确无此变量，但文档已注明）。

---

# 建议修复顺序

1. **先修 C1、C2、C3**——它们决定了机器人能否在目标市场正确交易；三者都在 10 行以内的改动范围内。
2. **再修 H2 / H3**（熔断时允许减仓 + 平仓失败保留止损位）——这是 fail-closed 承诺的反面，风险敞口最大。
3. **然后修 H4 / H5**（kill switch 的 fail-closed 与原子写、token 预算的跨日重置与告警）——这两条决定"机器人停下来"这件事本身是否可靠。
4. **H6 / H7 / H8** 分别是泄密、崩溃、功能恒空，需要在首次真实运行前修复。
5. Medium 与 Low 可以在第二轮迭代处理；其中 **M8（`stop_loss_pct` 未接线）** 建议与回测口径修正（M9）一并处理，否则回测结论对实盘没有参考价值。

---

# 修复状态（2026-12-12 更新）

本文档记录的是 **2026-12-10 的审查结论**，行号与代码片段均为当时的快照。

- **28 条缺陷已逐条修复**，回归用例分布在 `tests/test_regressions.py`（27 条核心行为）、
  `tests/test_fix_*.py`、`tests/test_simulation.py` 等文件中；当前 `scripts/verify.py`
  全量通过（**481 个用例**，退出码 0）。
  > 本轮没有重新逐条复现原始复现步骤；该结论来自代码改动本身与上述回归用例。
> 另有两轮复审各自新发现缺陷并已修复：**F1–F4**（2026-12-12 复审，见下文）、
> **F5–F6**（2026-12-13 两小时实盘暴露的两个 P0，见文末）与
> **F7**（2026-12-13 新闻刷新频率硬编码，见文末第三轮），合计 7 条，
> 均带独立回归用例。
- 随后在**真实联网运行**（`grokbot paper`）中又暴露了两个此前未发现的
  **模型字段单位契约缺陷**，同样已修复并加回归用例：

| 缺陷 | 触发 | 影响 | 修复 | 回归用例 |
| --- | --- | --- | --- | --- |
| 仓位字段单位歧义 | 模型答 `suggested_position_pct: 3.0`（意为 3%），旧 Schema 要求 `[0,1]` 分数 | 有效 BUY 提议被判非法 → 静默降级为 `DEGRADED` | wire key 改为 `position_percent`（0–100，恒按百分比），换算只在 `decision.size_weight()` 一处发生；旧 key 仍被接受并记 WARNING；旧审计行在 `strategy/grok_strategy._normalize_position` 显式换算（旧值 `≤1` 按分数、`>1` 按百分比，两个时代的行都不会被放大 100 倍） | `tests/test_fix_position_percent.py` |
| 置信度单位歧义 | 模型答 `confidence: 45`（意为 45%），旧 Schema 要求 `[0,1]` 分数 | 同上，提议被丢弃 | `llm/schema.py::_parse_confidence` 接受 `0–100`：`≤1` 按分数、`>1` 按百分比换算并记 WARNING；`TradingDecision.confidence` 内部仍是 0–1 分数 | `tests/test_fix_confidence_percent.py` |

> 两个缺陷的共同根因：**网关（oneapi → MiniMax）不强制执行 JSON Schema 的取值范围**，
> 因此单位契约必须由本地的解析边界兜底，不能依赖服务端校验。

- 再之后按用户拍板的**名义金额口径**调整了下单下限，并修掉了由此暴露的一个真实缺陷：

| 变更 | 内容 | 回归用例 |
| --- | --- | --- |
| 下限换口径 | `risk.min_order_size` / `size_quantum` 从 `0.001`（≈48 USDT ≈ 本金 4.8%）压到 `0.00001`（交易所 `stepSize` 级别），真正的下限由 `risk.min_order_notional: 5.0`（计价货币）与交易所 `NOTIONAL` 取更严者 | `tests/test_fix_min_order_notional.py` |
| 减仓豁免（缺陷修复） | 名义下限一度拦死了保护性平仓：名义额 3.70 USDT 的仓位止损平不掉。现在 `GuardSet.check_size()` 对**减仓 / 平仓单**豁免本地的 `min_order_size` / `min_order_notional` / `max_order_size`；`max_open_orders` 同样豁免，重复单只在「同样的单还挂着」时才拦。交易所自己的 `minQty` / `NOTIONAL` 仍然生效（现货 dust 卖不掉是交易所规则，本地无法豁免） | `tests/test_fix_min_order_notional.py`、`tests/test_fix_reducing_orders.py`、`tests/test_regressions.py::test_successful_stop_loss_exit_sets_a_cooldown` |
| 现货 reduce-only 清理 | 客户端把 `reduceOnly` 下发给 `POST /api/v3/order`，但 Binance 现货接口没有这个参数（官方 REST 文档全文 0 次出现） | 潜在参数错误 | 删除客户端的 `reduce_only` 参数与转发逻辑；`Order.reduce_only` 保留为本地意图标记，不参与下单 | `tests/test_binance.py` |

- 最后由用户拍板的两项**参数取舍**（不是缺陷，是取舍）：

| 参数 | 原值 | 新值 | 理由 |
| --- | --- | --- | --- |
| `grok.daily_token_budget` | `500000` | `2000000` | 实测约 1 万 token/决策，旧值约 2.1 小时就耗尽，评测会整体降级为 HOLD |
| `triggers.interval_s` | `300.0` | `900.0` | 2 个标的约 8 次/小时 ≈ 80k token/小时，配合新预算可覆盖约一个工作日 |
| `intel.enabled` | `false` | `true` | 开关打开；当时的 `intel.feeds` 仍为空，模型**仍然看不到任何新闻与情绪**，`grokbot doctor` 与状态里的 `intel_feeds=0` 会明确提示（feed 随后单独补齐，见下表） |

- 开关打开之后补齐了**新闻源接线**（用户指定 CoinDesk + Cointelegraph）：

| 变更 | 内容 | 回归用例 |
| --- | --- | --- |
| 源清单落地 | `config/config.yaml` 的 `intel.feeds` 写入 CoinDesk 与 Cointelegraph 两个 RSS 地址 | `tests/test_fix_intel_feeds.py::test_shipped_configuration_enables_the_news_feeds` |
| 新闻独立路由 | 新增 `intel.proxy`（可用 `GROKBOT_INTEL_PROXY` 覆盖），与 `network.proxy` / `grok.proxy` 分开：模型网关常在局域网内不能走代理，新闻站点可能必须走代理。未配置时继承 `network.proxy`；独立会话登记进 `_owned_sessions`，退出时关闭 | `tests/test_fix_intel_feeds.py::test_news_session_*`、`::test_shutdown_closes_the_auxiliary_news_session` |
| 挂掉的源不再拖住主循环 | 实测 `paper` 时 CoinDesk 不可达，新闻抓取按网络重试策略重试 4 次（10s 超时 ×4 ≈ 45s），**整轮决策被新闻拖住**（21:46:41 启动 → 21:47:25 才第一次评测） | 新闻改用专用会话 `build_news_session()`：超时取 `intel.request_timeout_s`、**不重试**（单次尝试）；挂掉的源每轮只付一次超时，随后由按 host 的熔断器快速失败 | `tests/test_fix_intel_feeds.py::test_a_dead_feed_cannot_stall_the_trading_loop`、`::test_news_session_*` |
| 源命名 | feed 源名从 `feed-0` 改为 URL 主机名（去 `www.`），日志与报告里可直接定位是哪个源 | `tests/test_fix_intel_feeds.py::test_feed_name_*`、`::test_news_aggregator_names_the_sources_after_their_host` |
| doctor 逐源探活 | 联网自检时逐个 GET feed，检查项形如 `feed-cointelegraph.com`；失败的源记入 `report["warnings"]`（**不**翻转整体 `ok`，退出码仍为 0） | `tests/test_fix_intel_feeds.py::test_doctor_*` |

> **实测事实（2026-12-12，本机网络）**：`cointelegraph.com/rss` 直连与经代理均可达（HTTP 200，约 52.7 KB）；
> `www.coindesk.com/arc/outboundfeeds/rss/` 直连超时、经 `socks5://` TLS 握手失败 —— 根因与修复见下节。

## 新闻源抓不到：Chrome 实测与根因定位（2026-12-12）

用户反馈「浏览器里可以打开 `https://www.coindesk.com/`」，并要求用 MCode 的 Chrome 插件实测。
用插件在用户自己的 Chrome 里取 `https://www.coindesk.com/arc/outboundfeeds/rss/`：**HTTP 200、
`application/xml`、137 883 字节真实 RSS**（`<title>CoinDesk: Bitcoin, Ethereum, Crypto News and Price Data</title>`）；
页面内 `fetch` 同一 URL 也能拿到内容，`api.ipify.org` 显示浏览器出口 IP = `52.74.177.202`
（AWS 新加坡），与本机代理出口**一致**。即：浏览器能开 ≠ bot 能抓，但两者出口相同，
差别只在 **DNS 解析位置**和**请求节奏**。

### 两个叠加的根因

1. **本机 DNS 被污染**：`www.coindesk.com` → `108.160.166.148`、`coindesk.com` → `104.244.46.85`
   （都是 Twitter 网段）；`cointelegraph.com` → `104.18.197.52/198.52`（Cloudflare，正常）。
   经 DoH（`dns.google`）查到的真实 A 记录是 `76.76.21.123` / `66.33.60.35`（Vercel）。
   `socks5://` 由**本机**解析域名 → 连到污染 IP → TLS 握手失败 / 读超时；
   `socks5h://` 由**代理**解析 → 正常抵达 Vercel（响应头 `server: Vercel`、`x-vercel-id: sin1::...`）。
   直连真实 IP 也会被 RST（`ConnectionResetError`），说明必须走代理。
2. **出口 IP 被 Vercel 限流**：连续探测把 `52.74.177.202` 打限流 → HTTP 429
   （纯文本 `Too Many Requests` 或 JSON `{"error":{"code":"429",...}}`）；
   带浏览器 UA 时还会返回 Vercel Security Checkpoint 拦截页（HTML，429）。
   **限流是 IP 级**——限流窗口内浏览器同样 429。`Accept` 头与此无关
   （`application/json` 与 `application/rss+xml` 同时 429 / 同时 200）。
   冷却后复测即恢复 200（27 991 B）。

### 落地的修复

| 变更 | 内容 | 回归用例 |
| --- | --- | --- |
| 新闻路由改用远端 DNS | 本机 `.env` 写入 `GROKBOT_INTEL_PROXY=socks5h://127.0.0.1:1080`（git-ignored，值不回显）；**代码不静默改写代理语义** | — |
| `intel-route` 自检项 | `doctor` 新增检查项，打印新闻实际路由；路由为 `socks5://`（本机解析）时 `ok: false` 并计入 `warnings`，提示改用 `socks5h://` | `tests/test_fix_intel_feeds.py::test_doctor_warns_when_the_feed_route_resolves_the_names_locally`、`::test_doctor_accepts_a_route_that_resolves_the_names_remotely`、`::test_doctor_does_not_report_a_route_when_the_news_layer_is_off` |
| 路由判定工具 | `app.news_route()` 解析新闻实际路由，`app.uses_local_dns()` 判定是否本机解析域名 | `tests/test_fix_intel_feeds.py::test_news_route_*`、`::test_a_socks5_route_resolves_the_host_name_locally` |
| RSS 的 Accept 头 | `ResilientSession` 新增 `default_accept`（默认仍是 `application/json`，模型路由不受影响），新闻会话改用 `application/rss+xml, application/xml;q=0.9, */*;q=0.8` | `tests/test_fix_intel_feeds.py::test_news_session_asks_for_a_feed_content_type`、`::test_the_shared_session_still_asks_for_json` |
| 冗余源（用户拍板） | CoinDesk 按出口 IP 限流，掉出某一轮就会让模型少掉一半新闻。经同一路由实测可达的 `https://decrypt.co/feed`（HTTP 200，约 42.0 KB）与 `https://theblock.co/rss.xml`（HTTP 200，约 34.2 KB）被加入 `intel.feeds`，源数 2 → 4 | `tests/test_fix_intel_feeds.py::test_shipped_configuration_enables_the_news_feeds` |
| 回看窗口 120 → 1440 分钟 | 加了冗余源才发现真正的问题在过滤：四个源共抓到 **60 条**原始新闻，经 120 分钟回看 + 相关度过滤后**只剩 1 条**进模型上下文——低频源（decrypt、theblock）一天只更新几次，2 小时窗口把它们全滤掉了，冗余源等于白加 | 出厂 `intel.lookback_minutes` 改为 **1440**（24 h）；实测进模型上下文的相关新闻 1 条 → **11 条**。真正进模型的条数仍由 `max_items`（20）封顶，模型输入不会因此变大 | `tests/test_fix_intel_feeds.py::test_shipped_configuration_enables_the_news_feeds` |

### 修复后的实测

- `grokbot doctor`（四个源）：退出码 0；`intel-route: feed route: socks5h://127.0.0.1:1080`（ok）、
  `feed-cointelegraph.com: HTTP 200, 52705 bytes`、`feed-decrypt.co: HTTP 200, 42021 bytes`、
  `feed-theblock.co: HTTP 200, 34187 bytes`；`feed-coindesk.com` 在限流窗口内是
  `HTTP 429`（只进 `warnings`，退出码仍为 0）。
- 真实代码路径（`build_news_session` → `RssNewsSource.fetch` → `NewsAggregator.collect`）：
  该轮 **Cointelegraph / Decrypt / The Block 各解析出 20 条**原始条目（标题 + 链接 + 发布时间齐全，
  如「Bitcoin rebounds toward $48,000 as it closes in on snapping nine-week…」），CoinDesk 那一轮是 429；
  经回看 + 相关度过滤后，**进模型上下文的相关新闻 11 条**（回看窗口 120 分钟时只有 1 条）。
- `grokbot paper --duration 45`：退出码 0，`decisions=2`、`degraded_decisions=0`、
  `orders_submitted=1`、`risk_blocks=0`、`llm_tokens=20222/2000000`、`intel_feeds=4`。
- 仍存在的客观限制：CoinDesk 的 RSS 出口按 IP 限流，连续跑 `doctor` / `paper` / `decide`
  会偶发 429，表现为某个源这一轮没有新闻（其余源照常）。bot 的新闻频率是每个决策周期一次
  （本机 900 s），正常节奏不会触发；已按用户拍板补入 decrypt / theblock 两个冗余源兜底。

---

# 复审发现与修复（2026-12-12，本轮）

对 `origin/main..HEAD` 的四个提交做了一次只读深度复审，查出 4 条缺陷并全部修复。
四条都**不是**新增代码引入的，而是既有逻辑在本次改动（打开 `intel.enabled`、接上 4 个源、
把旧字段换成新字段）之后才真正暴露或真正生效。

| 编号 | 严重度 | 缺陷 | 触发 | 修复 | 回归用例 |
| --- | --- | --- | --- | --- | --- |
| F1 | 高 | 新闻摘要在第一次抓取成功后**永不刷新** | `app.py::_refresh_news` 的刷新判据是 `if self._news_items or (now - self._news_fetched_at) < NEWS_REFRESH_S`：缓存非空时恒真，`collect()` 永远不会再被调用。实测跨 2 小时 3 次调用只触发 1 次抓取 | 判据改为**只看时间戳**：`if (now - self._news_fetched_at) < NEWS_REFRESH_S: return self._news_items`。刷新频率仍由刷新间隔与决策节奏（900 s）约束，不会产生高频请求（该常量在第三轮已改为配置项 `intel.refresh_interval_s`，见文末） | `tests/test_fix_intel_feeds.py::test_the_news_digest_is_refreshed_after_the_refresh_interval`、`::test_the_news_digest_is_refetched_after_a_failed_round` |
| F2 | 高 | 旧字段 `suggested_position_pct` 在实时解析与回放路径上语义**差 100 倍** | 实时路径 `llm/schema.py::_parse_position_percent` 按百分比原样取用（legacy `0.10` → `0.1%`），回放路径 `strategy/grok_strategy.py::_normalize_position` 按「`≤1.0` 是分数」换算（legacy `0.10` → `10%`）。同一个数值，两条路径给出差 100 倍的仓位 | 新增公开函数 `llm/schema.py::legacy_position_to_percent`：**`≤1.0` 按旧契约的分数（×100），`>1.0` 按已是百分比**，夹在 `[0, 100]`。实时解析与回放**共用这一个函数**，从结构上消除两条路径再次漂移的可能 | `tests/test_fix_position_percent.py::test_the_live_parser_and_the_replay_agree_on_the_legacy_key`、`::test_legacy_fraction_is_read_as_a_fraction_of_the_bankroll` |
| F3 | 中 | token 预算告警标志不随交易日重置 | `app.py::_maybe_reset_budget` 只调 `grok.reset_daily_budget()`，没复位 `_budget_warned` / `_budget_exhausted_reported` → 第 2 天起「预算不足」警告与「预算耗尽」告警**永久静默** | 在跨日分支里复位两个标志（告警属于交易日，不属于进程） | `tests/test_regressions.py::test_the_budget_alerts_are_armed_again_on_a_new_day`、`::test_the_budget_warning_fires_again_on_the_second_day` |
| F4 | 低 | doctor 探活只看 HTTP 状态码 | `app.py::doctor` 任何 200 都报 `ok=True`。实测「200 + 拦截页」→ 解析器出 0 条，doctor 却报健康，模型上下文里其实没有新闻 | 探活改用**生产解析器** `intel/news.py::parse_rss`：解析到条目 → `ok=True` 并在 detail 里给出条数；0 条 → `ok=False` + 「no parsable item (challenge page or empty feed)」，按 `critical=False` 进 `warnings`，**不翻转**整体 `ok` 与退出码 | `tests/test_fix_intel_feeds.py::test_doctor_reports_a_challenge_page_as_a_warning`、`::test_doctor_reports_the_number_of_parsed_items` |

> F2 的取舍说明：旧 key 保留「`>1.0` 就是百分比」的分支，是为了兼容模型**用旧字段名回答百分比**
> 的情况（实测模型确实这么答过）。旧契约的分数（`≤1.0`）按分数换算。两个时代的数值都不会被
> 放大或缩小 100 倍。

## 当轮实测（2026-12-12，CPython 3.11.15）

> 以下是 F1–F4 那一轮的快照数字；**当前**的用例数与仿真哈希见文末「第三轮」的实测小节。

- `pytest -q`：全绿，**461 passed / 0 failed**（上一轮为 453）。
- `scripts/verify.py`：退出码 0，`tests: 461 passed, 0 failed, 0 errors, 0 skipped`；
  仿真输出 SHA-256 前缀 `0c6df5c0cbb9f7b8`（与上一轮**一致** —— F1/F3/F4 不进入仿真路径，
  F2 的换算在仿真的合成数据里不触发）。
- `grokbot doctor`：退出码 0，四个源现在报的是**条数**而不是只有字节数：
  `feed-cointelegraph.com: HTTP 200, 52705 bytes, 30 item(s)`、
  `feed-coindesk.com: HTTP 200, 27782 bytes, 25 item(s)`、
  `feed-decrypt.co: HTTP 200, 42034 bytes, 37 item(s)`、
  `feed-theblock.co: HTTP 200, 34187 bytes, 20 item(s)`。
- `grokbot paper --duration 45`：退出码 0，`decisions=2`、`degraded_decisions=0`、
  `orders_submitted=2`、`risk_blocks=0`、`llm_tokens=27061/2000000`、`intel_feeds=4`。

---

# 复审发现与修复（2026-12-13，第二轮：两小时实盘暴露的两个 P0）

上一轮的 4 条缺陷是在**代码层**读出来的。这一轮的 2 条是在**真实联网跑满两小时**之后才暴露的——
静态阅读看不出问题，因为两条缺陷都只在这套配置（1440 分钟回看窗口 + 900 秒 timer + 20 次/小时预算）
同时生效时才显形。

## 触发场景

用户于 2026-12-12 23:56:41 启动 `grokbot paper --duration 7200`（PID 54636，旧代码）。
到 00:13 的部分快照（约 16.5 分钟）：

| 指标 | 实测值 |
| --- | --- |
| 触发次数 | **18**（news **15** + timer **3**） |
| 相邻触发间隔 | 5, 57, 61, 61, 62, 61, 63, 62, 63, 63, 61, 63, 60, 61, 62, 42, 19 秒 |
| 决策 / 降级 | 18 / **5** |
| 下单 | 1（BUY BTCUSDT @48099.34，3% 仓位，conf 0.55） |
| 模型调用 | 26 次，prompt 149,886 + completion 10,213 = **160,099 tokens** |

两条 P0 都由用户拍板「两项 P0 都改」后修复。

## F5（高）：新闻触发恒为真，900 秒的 timer 被架空成 60 秒

| 项 | 内容 |
| --- | --- |
| **根因链** | `app.py::_should_evaluate` 传 `has_news=bool(snapshot.news)` → `intel/news.py::relevant()` 在 1440 分钟回看窗口内**恒非空** → `triggers.py::_family` 的 `event_news` 分支**恒真**。同时 `mark_evaluated` 每次都刷新 `state.last_evaluation`，把 900 秒 timer 一次次重置 |
| **后果** | `triggers.interval_s: 900` 实际退化成 `min_eval_interval_s: 60`；`max_evaluations_per_hour: 20` 的**全局**预算被 news 触发吃满，从 t=1020 s 起压制到 t≈3600 s，**ETHUSDT 的 timer 被饿死到 3602 秒** |
| **探针实测** | news 全真 → 2 小时 40 次评测、间隔 60.0 s、timer 仅 4 次；news 全假 → 16 次、间隔 900.0 s |
| **修复** | 门控层引入「已看过的新闻条目集合」。`should_evaluate` 的入参由布尔 `has_news` 改为 `news_keys: Sequence[str] \| None`；新闻键**优先取条目的 `url`**，无 URL 时回落成 `source\|title`；`mark_evaluated(symbol, news_keys=...)` 在评估后登记本次快照里的全部新闻键；集合里已有的键**不再**触发。触发原因文案改为 `new relevant news item` |
| **容量上限** | 每个 symbol 最多记 500 条（`triggers.py::MAX_SEEN_NEWS`），超出后按**首次看到的时间**淘汰最旧的条目，长跑不会让状态无限增长 |
| **回归用例** | `tests/test_fix_news_rate_limit.py::test_the_same_news_item_does_not_trigger_twice`、`::test_a_new_news_item_triggers_an_evaluation`、`::test_news_keys_are_remembered_per_symbol`、`::test_the_seen_news_state_stays_bounded`、`::test_stale_news_no_longer_starves_the_timer`、`::test_app_builds_news_keys_from_the_snapshot`；`tests/test_triggers.py::test_news_triggers_an_evaluation`（改写为按 `news_keys`）、`::test_an_already_seen_news_item_does_not_trigger_again` |

**两个必须写清楚的语义边界**：

1. **条目在「评估尝试」时被记住**，不是「模型真的读到才记住」。若这次评估因 HTTP 429 降级成
   `DEGRADED`，该条目仍算「已看过」；但条目并没有消失——它仍在回看窗口里，下一次评估照样进模型上下文，
   只是不再单独唤醒一次评估。
2. **门控状态不落盘**。「已看过」集合与 `last_evaluation` 都只在进程内存里（与门控既有行为一致）。
   重启进程后旧摘要会触发**一次**新闻评测，随后立即回到正常节奏。要做到跨重启的严格「绝不重复」，
   需要把 `TriggerState` 持久化——**本版本未做**。

## F6（高）：429 被当成通用可重试状态，一次限流放大成四个请求

| 项 | 内容 |
| --- | --- |
| **根因** | `http.py::RETRYABLE_STATUS` 里含 429，配合 `network.max_retries: 3`（最多 4 个请求）与 `backoff_base_s: 0.5` → 实盘间隔 0.27~1.99 s |
| **后果** | 实盘日志前 5 次决策**全部** `degraded`、`risk_blocks=0`（模型压根没给出可用结论）；单线程交易循环被退避占住；CoinDesk 按出口 IP 限流时每分钟打一次 |
| **修复** | 429 **移出** `RETRYABLE_STATUS`（可重试集合变为 `408, 425, 500, 502, 503, 504`）：收到 429 **立即失败**，抛 `RateLimitError`，**不重试**；同时给该 **host** 挂冷却：冷却期内该主机的请求**在本地被拒、不发网络请求** |
| **冷却参数** | 新增 `network.rate_limit_cooldown_s`（默认 60.0）与 `network.rate_limit_cooldown_max_s`（默认 300.0）。**连续 429 时冷却翻倍**，至上限封顶；**一次成功响应即清零**；`Retry-After` 优先（同样受上限约束） |
| **为什么不做退避重试** | 429 的含义是「你已经太频繁了」，两秒内再打三次只会让限流更严重；而且退避是阻塞的，会卡住单线程的交易循环 |
| **熔断器不变** | 429 本身**计入**该 host 的熔断失败次数，熔断阈值行为不变；冷却期内被**本地拒绝**的请求只累加会话的失败计数（`stats["failures"]`），**不再重复计入熔断器**——它并没有打到网络上 |
| **新闻会话同享冷却** | `build_news_session()` 用同一套冷却参数 → CoinDesk 429 时不再每分钟打一次 |
| **回归用例** | `tests/test_fix_news_rate_limit.py::test_429_is_not_part_of_the_generic_retry_policy`、`::test_a_429_is_not_retried`、`::test_a_cooled_down_host_is_not_contacted_again`、`::test_the_cool_down_only_affects_the_cooling_host`、`::test_a_success_clears_the_cool_down`、`::test_consecutive_429s_double_the_cool_down`、`::test_the_cool_down_expires`、`::test_retry_after_is_respected`、`::test_the_cool_down_comes_from_the_configuration` |

## 第二轮实测（2026-12-13，CPython 3.11.15）

> 以下是 F5–F6 那一轮的快照数字；**当前**的用例数与仿真哈希见文末「第三轮」的实测小节。

- `pytest -q`：全绿，**477 passed / 0 failed**（上一轮为 461，新增 16 条）。
- `scripts/verify.py`：退出码 0，`tests: 477 passed, 0 failed, 0 errors, 0 skipped`；
  仿真输出 SHA-256 前缀 `0c6df5c0cbb9f7b8`（与上一轮**一致** —— F5 的触发门控与 F6 的 429 分支
  **都不进入仿真路径**，仿真的合成数据不经过这两处）。
- `grokbot doctor`：退出码 **0**，`ok: true`。CoinDesk 那一项仍是 429，但**行为已经变了**：
  `feed-coindesk.com: RateLimitError: rate limited by https://www.coindesk.com/arc/outboundfeeds/rss/
  (HTTP 429); cooling down for 60s`，日志里对应
  `HTTP 429 from GET ... - cooling down for 60s (no immediate retry)`——**不再重试**。
  其余三项正常：`feed-cointelegraph.com: HTTP 200, 52705 bytes, 30 item(s)`、
  `feed-decrypt.co: HTTP 200, 42034 bytes, 37 item(s)`、
  `feed-theblock.co: HTTP 200, 34194 bytes, 20 item(s)`。
- `grokbot paper --duration 45`：退出码 **0**，`decisions=2`、`degraded_decisions=0`、
  `orders_submitted=0`、`risk_blocks=0`、`llm_tokens=23704/2000000`、`intel_feeds=4`。
  触发原因两条都是 `first evaluation (timer)`——**没有出现 news 触发**（新闻摘要此时仍是旧条目，
  按新语义不再唤醒模型）。CoinDesk 429 同样只打了**一次**请求。
  > 该冒烟在**独立的临时工作目录**里跑（`data/`、`logs/` 都在临时目录下），避免与用户当时
  > 仍在运行的那轮 7200 秒 paper 争用同一个 `data/audit.sqlite` 与 `logs/grokbot.log`。

---

# 复审发现与修复（2026-12-13，第三轮：新闻刷新频率）

第二轮把 429 处理对了，但**没解决 429 为什么会持续出现**。用户追问「还有 429 问题」
时顺带暴露出一条独立的配置缺陷：新闻抓取频率是**硬编码常量**，与系统其余节奏脱钩。

## 触发场景

用户在第二轮修复后跑了一轮 `grokbot paper`（09:56:44 起，默认 `--duration 300`），
日志里 CoinDesk 的 429 时间戳为 `09:58:50` → `09:59:50` → `10:00:51`——
**恰好间隔 60 秒**。这个 60 来自 `app.py` 里的模块常量 `NEWS_REFRESH_S = 60.0`，
与 `triggers.interval_s: 900`（决策节奏）、`min_eval_interval_s: 60` 都无关。

## F7（中）：新闻刷新频率硬编码 60 秒，是 429 持续出现的根因

| 项 | 内容 |
| --- | --- |
| **根因** | `src/grokbot/app.py` 里 `NEWS_REFRESH_S = 60.0` 是模块级常量，`_refresh_news()` 直接引用它。刷新频率既不在 `config.yaml` 里，也无法按部署环境调整。而决策节奏是 900 秒、行情轮询是 2 秒——三套节奏各写各的 |
| **后果** | 每 60 秒对每个 RSS 源发一次请求 → 单源每小时 60 次。CoinDesk 对该出口 IP 持续限流（`52.74.177.202`），于是每分钟必撞一次 429。**加新闻源不解决问题**——限流是 IP 级的，加源只增加覆盖面，还会让请求总数翻倍 |
| **为什么不是 P0** | 429 只影响 4 个源里的 1 个，且**不影响决策**：实测 `degraded_decisions=0`，其余三源 200，新闻摘要在 1440 分钟回看窗口内依然可用。它是「一直在报警的慢性问题」，不是「系统在错」 |
| **修复** | 新增配置项 **`intel.refresh_interval_s`**，默认 **300.0**（5 分钟）；删除 `NEWS_REFRESH_S` 常量，`_refresh_news()` 改读 `self.settings.intel.refresh_interval_s`。`IntelConfig.validate()` 增加 `refresh_interval_s > 0` 校验，`FIELD_TYPES["IntelConfig"]` 增加 `"refresh_interval_s": float`；`config/config.yaml` 出厂值写入 `300.0`（每源每小时 12 次） |
| **默认值的取舍** | 300 秒 ≤ `triggers.interval_s: 900`，保证「新条目触发模型」的延迟仍在可接受范围；且远大于行情轮询 2 秒，不会被循环打爆 |
| **失败一轮不缩短等待** | `_news_fetched_at` 仍在 `collect()` **之前**更新，因此抓取失败后下一次尝试同样在一个间隔之后，而不是每 2 秒重试一次打爆源 |
| **配置是唯一真源** | 常量已删除，测试不再引用 `NEWS_REFRESH_S`，而是读 `settings.intel.refresh_interval_s`——避免「改了配置却仍读常量」的漂移 |
| **回归用例** | `tests/test_fix_intel_feeds.py::test_the_news_refresh_interval_defaults_to_five_minutes`、`::test_the_news_refresh_interval_comes_from_the_configuration`、`::test_a_non_positive_news_refresh_interval_is_rejected`、`::test_the_shipped_configuration_slows_the_news_fetches_down` |

> **范围说明**：本轮只做了「刷新周期做成配置」。**「按源失败退避/跳过」未做**——用户只授权了前者。

## 第三轮实测（2026-12-13，CPython 3.11.15）

- `pytest -q`：全绿，**481 passed / 0 failed**（上一轮为 477，新增 4 条）。
- `scripts/verify.py`：退出码 0，`tests: 481 passed, 0 failed, 0 errors, 0 skipped`；
  仿真输出 SHA-256 前缀 `0c6df5c0cbb9f7b8`（与前两轮**一致** —— F7 只改刷新节流，
  **不进入仿真路径**）。
- `grokbot doctor`：退出码 **0**，`ok: true`，`warnings: []`。**四个源本轮全部 200**：
  `feed-coindesk.com: HTTP 200, 28043 bytes, 25 item(s)`、
  `feed-decrypt.co: HTTP 200, 42034 bytes, 37 item(s)`、
  `feed-theblock.co: HTTP 200, 33437 bytes, 20 item(s)`。
- `grokbot paper --duration 45`：退出码 **0**，`decisions=2`、`degraded_decisions=0`、
  `orders_submitted=0`、`risk_blocks=0`、`llm_tokens=25178/2000000`、`intel_feeds=4`。
  两条触发都是 `first evaluation (timer)`；BTCUSDT 提议因 `confidence 0.52 below minimum 0.55`
  被拒，ETHUSDT 提议 `model action HOLD`——均属既有风控/模型行为，与本轮改动无关。
  45 秒的运行窗口内**未观察到 429**（该轮 doctor 四个源也全部 200）。
  > 需要说明：这 45 秒的窗口**不足以证明**「300 秒间隔 ⇒ 不再 429」——按新的间隔，
  > 这段时间内本来就只该有一次抓取。间隔行为本身由时钟受控的单测验证
  > （`test_the_news_digest_is_refreshed_after_the_refresh_interval`、
  > `test_the_news_digest_is_refetched_after_a_failed_round`），
  > 实盘的长期效果需要跑满一个 300 秒以上的窗口才能观察。
  > 该冒烟同样在**独立的临时工作目录**里跑，跑完即清理。

---

# 复审发现与修复（2026-12-13，第四轮：抓取超时/重试/并发 + `ADJUST_SL_TP` 缺口）

第三轮把「抓多频繁」调对了，但**没解决「抓不动时怎么办」**。这一轮的用户授权是两件事：
把超时这一轮做成改进（调 timeout / 放开 intel 重试 / 四源并发），以及把 `ADJUST_SL_TP`
的缺口补上。

## 触发场景

用户于 2026-12-13 10:25:24 起跑 `grokbot paper --duration 7200`。日志里：

| 时间 | 现象 |
| --- | --- |
| 10:30:36 – 10:31:06 | 四个源**依次**各超时 10 秒（cointelegraph → coindesk → decrypt → theblock） |
| 10:35:40 | 只有 theblock 超时，随即触发一次新闻评测 |
| 10:40:38 – 10:41:08 | 四个源**再次**依次各超时 10 秒 |
| 10:41:19 | ETHUSDT 的模型提议 `ADJUST_SL_TP`，被拒绝 |

两轮超时里四个源**同时**失败 → 不是某个源变慢，而是**出口代理链路整体卡住**；
而四源串行 + 10 秒超时 + 零重试，把一次链路抖动放大成 **40 秒**的主循环停顿。

## F8（中）：新闻抓取是「串行 + 短超时 + 不重试」，一次链路抖动放大成 40 秒停顿

| 项 | 内容 |
| --- | --- |
| **根因** | `build_news_session()` 硬编码 `max_retries=0`（新闻专用会话**不重试**）；`NewsAggregator.collect()` **逐个**串行抓取四个源；`intel.request_timeout_s` 默认 10 秒。三者叠加 |
| **后果** | 「所有源都卡住」的一轮 = `4 × 10 s` = **40 秒**全花在主循环里；10 秒的读超时对慢代理链路几乎没有余量，一次抖动就判死刑（重试=0，连一次机会都没有） |
| **修复（三项，均可配置）** | ① `intel.request_timeout_s` 默认 **10.0 → 15.0**；② 新增 **`intel.max_retries`**——只对**超时/网络错误**重试，**HTTP 429 仍然绝不重试**（429 是独立分支，走按 host 的冷却语义，不动）；③ 新增 **`intel.fetch_workers`（默认 4）**——四个源**并发**抓取 |
| **并发后的墙钟** | 从 `4 × 超时` 降到 `≈ 1 × 超时`：出厂配置（`max_retries: 0`）下最坏 ≈ **15 秒**，旧代码是 40 秒。**加一次重试会把它翻倍到 ≈31 秒**——新闻抓取跑在主循环里，重试的代价直接落在交易循环上 |
| **重试默认值的最终取舍** | 出厂 **`max_retries: 0`（不重试）**。理由见「第五小节」：实盘测得一次重试让主循环停顿 31 秒，而收益只是「隧道抖一下」的源偶尔能救回来。调到 `1` 即可恢复该行为 |
| **并发不改变语义** | 结果仍按**源的配置顺序**拼接，因此一轮的内容与串行时**逐条一致**（`test_the_parallel_fetch_returns_the_same_items_as_the_serial_one`）；单个源失败只影响它自己（该源视为无条目），不会带崩整批 |
| **线程安全** | 四个线程共享一个 `ResilientSession`：`RateLimiter` 与 `CircuitBreaker` 本来就有锁，429 冷却字典有 `_rate_limit_lock`；**计数器原本没有锁**，已加 `_stats_lock` + `_count()`（6 处 `self.stats[...] += 1` 全部改掉）。另有一条并发压力用例（6 线程 / 100 次成功 + 1 次 429 + 1 次超时）验证计数不丢、429 只发一次、超时的重试次数严格等于配置值 |
| **已知边界** | `requests.Session` 官方不保证线程安全。这里依赖 urllib3 连接池的线程安全性、cookie jar 自带锁，以及本系统只做**无状态 GET**（不写 cookie、不改共享 header）；**真实网络上的并发尚未专门验证**（压力用例用的是假会话） |
| **配置是唯一真源** | `IntelConfig.validate()` 增加 `max_retries >= 0`、`fetch_workers >= 1` 两条校验；`FIELD_TYPES["IntelConfig"]` 增加两个字段；`config/config.yaml` 出厂写入 `15.0 / 0 / 4` |
| **既有契约要改** | `tests/test_fix_intel_feeds.py` 里 4 条用例断言的是旧契约（`session.max_retries == 0`）——「新闻专用会话不重试」被本轮授权推翻，这 4 条改为断言「重试次数来自配置」 |
| **回归用例** | `tests/test_fix_intel_timeout.py`（18 条）：默认值与校验、出厂配置、会话与聚合器的装配、**出厂不重试（卡住的源只付一次超时）**、重试开启时的超时重试后放弃、429 不重试、并发只付一个超时、串行对照、并发结果一致、坏源不带崩整批、并发压力 |

> **范围说明**：本轮**没有**做「按源失败退避 / 跳过」——用户只授权了上面三项。

## F9（中）：模型提 `ADJUST_SL_TP`，内部枚举里根本没有这个动作，提议被静默丢弃

| 项 | 内容 |
| --- | --- |
| **根因** | 模型侧完整支持 `ADJUST_SL_TP`：`llm/schema.py` 的 `Action` 枚举有它、`llm/prompts.py` 的系统提示词告知模型、`docs/GROK_INTEGRATION.md` 列出了它。但**内部**的 `strategy/base.py::Action` 枚举**没有**这个值，而 `decision.py::map_action()` 只认 BUY/SELL/CLOSE——于是每一条 `ADJUST_SL_TP` 提议都被 `map_action()` 降级成 **HOLD**，**静默丢弃**：模型以为自己调了止损，日志里只有一句 `model action HOLD` |
| **实盘证据** | 2026-12-13 10:41:19，ETHUSDT 的模型提了 `ADJUST_SL_TP`——当时**没有任何**代码路径能执行它（审计表里那行 `ADJUST_SL_TP` 是**模型原始动作**，与实际执行动作不是一回事） |
| **修复** | 内部 `Action` 增加 `ADJUST_SL_TP`；`map_action` 映射到它；`screen_decision` 给出**独立的筛查分支** `screen_adjustment()` |
| **它不是订单** | `ADJUST_SL_TP` **不在** `Signal.is_actionable` 里（仍只有 BUY/SELL/CLOSE）→ 永远不会进入交易所/风控下单路径；回测与回放自然当 no-op。`execution/engine.py::execute()` 另加一道**防御性拒绝**（`ok=False, rule="not_an_order"`），即使有人硬塞信号也只会被拒，不会生成订单（`_build_order` 会把非 BUY 一律当 SELL，这是必须堵住的口子） |
| **只能收紧** | 多头止损只能上移、止盈只能下移（空头相反）；与现值相等视为「没变」被拒；**放宽一律拒**。这条规则放在 `screen_decision`（确定性层）内，用 `snapshot.protective` 里的**当前**保护位判断，因此**实盘与回放口径一致** |
| **`null` = 保持不变** | 绝不表示「移除保护」。该语义写进了系统提示词、JSON Schema 描述与文档三处 |
| **模型得看见现值** | `MarketSnapshot` 新增 `protective` 字段并入 `to_context()`；`app.py` 每轮从 `self._protective` 注入。否则模型不知道当前止损在哪，「调整」无从谈起，收紧判定也无从下手 |
| **执行** | 主循环在 `is_actionable` 判断**之前**拦截它，改为写回 `self._protective`（未提及的价位保持原值），并记 `protective_adjustment` 事件 + 一条 `decision` 通知；下一轮 `_protective_exits()` 用新价位判断止盈止损。app 层只做执行，**二次校验**（有持仓、方向、价位在正确一侧）后落地 |
| **回归用例** | `tests/test_fix_adjust_sl_tp.py`（25 条）：映射、`is_actionable` 为假、筛查五类拒绝（有持仓/置信度/价位正确一侧/只能收紧/`null` 语义）、执行引擎拒绝、主循环写回与合并、空仓不生效、上下文带 `protective`、Schema 仍接受全部动作 |

## 第四轮实测（2026-12-13，CPython 3.11.15）

- `pytest -q`：全绿，**524 passed / 0 failed**（上一轮为 481，新增 43 条：
  `test_fix_adjust_sl_tp.py` 25 条 + `test_fix_intel_timeout.py` 18 条）。
- `scripts/verify.py`：退出码 0，`tests: 524 passed, 0 failed, 0 errors, 0 skipped`；
  仿真输出 SHA-256 前缀 `0c6df5c0cbb9f7b8`（与前三轮**一致** —— F8/F9 **不进入仿真路径**：
  仿真不抓新闻，`ADJUST_SL_TP` 在回测里是 no-op）。
- `grokbot doctor`：退出码 **0**，`ok: true`，`warnings: []`（四个源本轮全部健康）。
- `grokbot paper --duration 45`：退出码 **0**，`decisions=2`、`degraded_decisions=0`、
  `orders_submitted=1`、`risk_blocks=0`、`llm_tokens=24168/2000000`、`intel_feeds=4`。
  两条触发都是 `first evaluation (timer)`；ETHUSDT 提议 `BUY`（conf 0.58，3% 仓位）并成交。
  本轮 45 秒窗口内**未出现超时**——但这只说明这段时间链路是通的，
  **不能证明**「并发把 40 秒降到 31 秒」；那一条由受控时钟的并发用例验证
  （`test_the_sources_are_fetched_in_parallel` 等），实盘效果需要真的再撞一次链路抖动才能观察。
  > 该冒烟同样在**独立的临时工作目录**里跑，跑完即清理。

> **提交状态**：前三轮 + 第四轮的改动已提交为 `861e505`
> （`feat(intel,decision): concurrent news fetching with retries and executable ADJUST_SL_TP`），
> **仍未推送**（`origin/main` 还停在 `ededd5b`）。

---

# 实盘观察与重试默认值的最终取舍（2026-12-13，13:34–13:40）

用户用**本轮的新代码**重启了一轮 paper（13:34:19 起），日志同时验证了改动与暴露了一个取舍。

## 改动确实生效（时间戳证据）

| 项 | 实测 | 旧行为（同一份日志的 12:10–12:16 段） |
| --- | --- | --- |
| 四源并发 | 四个源在 `13:39:35.814 / .814 / .815 / .815` **同一毫秒**超时 | `12:10:58 → 12:11:08 → 12:11:19`，每源各占 10 秒、错开失败 |
| 重试 | `attempt 1/2` → `attempt 2/2` | `attempt 1/1`，一次就放弃 |
| 超时 | `timeout after 15.0s` | `10.0s` |

## 取舍：一次重试 = 主循环多停 16 秒

该轮心跳从 `13:39:08` 跳到 `13:39:51`（常规 31 秒）——新闻这一轮把主循环**堵了 ≈31 秒**
（第 1 次尝试 15 s + 退避 0.8 s + 第 2 次尝试 15 s）。

| 组合 | 四源全挂时一轮的墙钟 |
| --- | --- |
| 旧代码（串行 + 10 s + 不重试） | **40 秒** |
| 新代码（并发 + 15 s + 重试 1 次） | **31 秒** |
| 新代码（并发 + 15 s + **不重试**） | **15 秒** |

也就是说：**并发省下的是「成功路径」和「单源失败」；重试又把省下来的时间还回去**。
用户据此拍板：**`intel.max_retries` 出厂改为 0（不重试）**，一轮最坏 15 秒。
该项仍可配置——调到 `1` 即可让「隧道抖一下」的源有第二次机会。

## 另一件事：两次降级来自模型网关，不是新闻

```
13:34:23 HTTP 429 from POST http://192.168.3.80:4000/v1/chat/completions - cooling down for 60s
13:34:24 grok decision degraded: rate limited by http://192.168.3.80:4000/v1/chat/completions (HTTP 429)
```

这是**模型网关**（局域网 oneapi）限流：BTCUSDT 的首次评估撞上 429，ETHUSDT 的首次评估
紧接着被 60 秒冷却**本地拒绝**（一个网络请求都没发）。同样的模式在旧进程的 12:21:18
也出现过一次 → 上游 oneapi 配额问题，与本轮改动无关。所以该轮 `positions=0 / orders=0`
是被网关限流挡住的，不是风控、也不是新代码的问题。

顺带一条历史证据：旧进程 12:11:30 的 `proposal for ETHUSDT rejected: model action ADJUST_SL_TP`
正是 F9「静默丢弃」的症状；新代码下这条提议会走真正的筛查（收紧-only + `null`=不变）。

---

# F10（中）：keep-alive 连接池在长空闲后复用已被关闭的连接，四源整轮超时（2026-12-13，15:20–16:42）

第四轮把「超时」和「重试」处理对了，但**没有解决为什么四源会同时超时**。这一轮的用户提问是
「这些 `HTTP timeout (attempt 1/1)` 到底怎么回事」。

## 触发场景

用户于 2026-12-13 15:17:13 起跑 `grokbot paper --duration 7200`。日志里反复出现：

```
15:22:31 WARNING grokbot.http  HTTP timeout (attempt 1/1) GET https://cointelegraph.com/rss
15:22:31 WARNING grokbot.http  HTTP timeout (attempt 1/1) GET https://decrypt.co/feed
15:22:31 WARNING grokbot.http  HTTP timeout (attempt 1/1) GET https://www.coindesk.com/arc/outboundfeeds/rss/
15:22:31 WARNING grokbot.http  HTTP timeout (attempt 1/1) GET https://theblock.co/rss.xml
15:22:31 WARNING grokbot.intel  feed fetch failed for source=...: Read timed out. (read timeout=15.0)
```

四源**同一毫秒**失败 → 不是某个源变慢，而是**整条链路这一轮都读不到响应**。
全灭轮次在 13:56–16:42 之间稳定复现 20 余轮，约每 5–10 分钟一轮。

## 根因

`intel.refresh_interval_s` 默认 **300 秒**，即两次新闻刷新之间连接**整整空闲 300 秒**。
`requests` 的连接池在这段时间里把 socket 交给上游，上游把它关了；池里仍留着这条已死的连接，
下一轮刷新直接把它取出来用——**失败要等到读超时才暴露**，于是每个源各付 15 秒读超时。

受控对照实验（同一进程、同一代理、同一时刻，**日志单流输出**避免 stdout/stderr 交错误读）：

```
### 300 s 空闲后
>>> [POOLED] took 15.5s items=0      ← 15 s 读超时
>>> [CLOSE ] took 0.9s items=7
### 600 s 空闲后（反转顺序，排除顺序效应）
>>> [CLOSE ] took 1.3s items=7
>>> [POOLED] took 15.8s items=5
```

`Connection: close` 的**落地形态**（session 级 header，不是 per-request wrapper）单独验证：

```
--- gap 300 s ---
>>> pooled gap=300 FAILED after 15.7s: Read timed out. (read timeout=15.0)
>>> close  gap=300 status=200 took 0.5s
```

补充证据：逐级空闲 0/60/120/180/240 秒全部 200 且 0.2–0.6 秒——**空闲本身无害**，
只有跨过 ~300 秒复用旧连接时才炸。

已排除的方向：本地 DNS 污染（本地解析出真实 Cloudflare/AWS IP）、代理被行情流量打满
（grokbot 对 1080 的连接数为 0）、CDN 缓存（`cf-cache-status: HIT`）、单请求快速连打
（12 次全 0.2 秒）、调高并发/重试/超时。

> **一处旧结论作废**：此前基于 `.probe_faithful.py` 认定「`Connection: close` 对照组也失败」是
> **误读**——该脚本 stdout 与 stderr 交错，四源超时行实际属于变体 A 而非 B。单流重做后结论翻转。

## 落地的修复

| 变更 | 内容 | 回归用例 |
| --- | --- | --- |
| `ResilientSession` 新增 `close_connection` 开关 | 默认 **False**（共享会话继续用连接池）；置 True 时给 session 加 `Connection: close` 头 | `tests/test_http.py::test_the_connection_is_kept_by_default`、`::test_a_session_can_ask_the_peer_to_close_the_connection` |
| 新闻会话启用该开关 | `build_news_session()` 传 `close_connection=True`。**只作用于新闻会话**——共享会话（Binance、模型网关）继续复用连接 | `tests/test_fix_intel_feeds.py::test_the_news_session_closes_the_connection_after_every_request`、`::test_the_shared_session_keeps_its_pooled_connections` |

代价：每轮四源各付一次握手（实测 0.4–0.9 秒），相对 300 秒的刷新间隔可忽略。

> **范围说明**：`intel.max_retries=0` 未动；「按源失败退避/跳过」仍未做；
> CoinDesk 的 429 是**独立的限流问题**，与本次读超时分开处理，429 的冷却语义不变。

## 应用级实测（修复后）

同一个 `build_news_session()` 装配的真实抓取（走 `socks5h://` 代理、真四个源）：

```
news  Connection header = close
shared Connection header = keep-alive
round1 warm   took 1.09s items=7
sleeping 320s to cross the refresh interval ...
round2 idle320 took 0.89s items=7
```

**320 秒空闲后仍是 0.89 秒、7 条、零超时**——同一场景在修复前必炸。

## 影响面（需要说清的两点）

1. **空新闻 ≠ 抓取失败**。审计表 125 行里 ETHUSDT **41 行全部**为空，这是**长期现象**，
   与本次故障无关：实时抓取 7 条全是 BTC 主题（Bitcoin ETFs、Babylon、矿工…），
   按 symbol 过滤后 ETH 相关为 0。ETH 空是**相关度**问题，不是超时问题。
2. **BTC 的止损与新闻无因果**。16:22:51 的 `stop loss hit at 48392.065 (level 48420.0)`
   是价格穿过已设保护位触发的保护性平仓，与 16:22:47 的新闻超时只是时间相邻。

另：新闻抓取失败**不计入 `degraded`**（`app.py` 只在 LLM/决策路径系统错误时置位），
所以心跳 `degraded 0` 与新闻全灭并存**符合代码**。交易与持仓不受影响，
受损的是决策时的新闻维度。

## 第五轮实测（2026-12-13，CPython 3.11.15）

- `pytest -q`：全绿，**528 passed / 0 failed**（上一轮为 524，新增 4 条：
  `test_fix_intel_feeds.py` 2 条 + `test_http.py` 2 条）。
- `scripts/verify.py`：退出码 0，`tests: 528 passed, 0 failed, 0 errors, 0 skipped`。
- 应用级实测：见上「应用级实测（修复后）」——320 秒空闲后 0.89 秒、7 条、零超时。
- 文档同步：`docs/OPERATIONS.md` §7.6 把「新闻源读取超时」拆成两种成因
  （A 长空闲后的失效连接 / B 出口链路整体卡住），并给出用「超时轮次与上一轮的时间差」
  区分的方法；`docs/CONFIGURATION.md` §11 补充新闻会话 `Connection: close` 的说明与
  「只作用于新闻会话」的边界。

> **提交状态**：F10 的改动已提交并推送：9ca7a43（`origin/main` = `9ca7a43`）。
> 本地 Web 看板的改动**尚未提交**（见下一节）。

# 本地 Web 看板（2026-12-14）

新增一个**只读、纯本地**的 web 页面，用于实时查看：当前标的的 K 线、买卖点（成交标记）、
以及与大模型的完整对话。

## 目标与数据口径（先定口径，再写代码）

| 展示项 | 数据来源 | 口径 |
| --- | --- | --- |
| K 线 | `BinanceClient.get_klines`（走配置代理） | TTL 缓存（`web.cache_ttl_s`，默认 5 秒）；抓取失败回退旧缓存并记 warning，不让页面挂掉 |
| 买卖点 | 审计库 `orders` 表 | **只标记 `filled_qty > 0` 且 `side ∈ {BUY, SELL}` 的真实成交**；未成交（`status=NEW`）不画 |
| 持仓 | 运行中的进程内 `TradingApp.portfolio.positions` | 模式 `app`，页头标注「持仓：实时」 |
| 持仓（独立模式） | 由成交流水推导 | 模式 `audit`，页头标注「持仓：由成交流水推导」，不冒充实时持仓 |
| 与模型的对话 | 新增审计表 `model_messages` | 落库的是**真实 prompt / 模型回复 / tool 消息**；`input_summary` 只是摘要、`raw_response` 只是解析后的结构化提案，不单独冒充「对话」 |
| 净值 / 可用 | 进程内组合 | 独立模式没有该数据源，显示 `–` 而不是编造 |

买卖点与 K 线的时间对齐：K 线用毫秒时间戳 `open_time`，订单用秒级时间戳 `t`；
落点时归到**最后一根已经开盘的 K 线**（`open_time <= t*1000` 中最大的一根），
与撮合所在的时间桶一致。

**为什么不是「区间匹配」**：按 `open_time <= t*1000 < next_open_time` 匹配时，
落在**最新一根（仍在成型）K 线**里的成交会因为找不到 `next_open_time` 而被整条丢弃。
改成「最后一根已开盘的 K 线」之后，成型中的那根也能承载成交，成交不会凭空消失。

**窗口外的成交不画**：图表只覆盖最近若干根 K 线，几天前的成交在这张图里没有对应的 K 线。
把它钉到最新的一根上会谎报成交时间，因此服务端按窗口过滤（`markers_in_range` / `markers_in_window`），
前端再按自己拿到的 K 线复核一次，窗口外的成交只在图例里以「窗口外 N 个未画」出现。

**窗口由页面下发**：`/api/markers` 接受 `window_start` / `window_end`（毫秒）。
页面在拿到 `/api/candles` 后，用**这批 K 线**的首尾时间作为窗口去请求成交点，
服务端缺参数时才退回自己的 `interval` + `candle_limit`。
原因：15 分钟 K 线窗口会随新 K 线成型而滑动，页面与服务端各取各的窗口会让计数对不上
（实测出现过图例说 3 个成交、图上只有 1 个点）。由页面下发窗口，图与点必然同源。
非法窗口（缺一个、不是非负整数、`start > end`）一律 400，不静默回退。

## 改动清单

| 文件 | 改动 |
| --- | --- |
| `src/grokbot/web/server.py`（新增） | 纯标准库 `ThreadingHTTPServer`；路由 `/`、`/api/status`、`/api/candles`、`/api/markers`、`/api/conversations`、`/api/events`、`/api/config`；POST → 405，未知路由 → 404，非法参数 → 400，未预期异常 → 500；`/api/markers` 按**页面下发的 `window_start`/`window_end`** 过滤（缺参数才用自己的 candle 窗口），返回 `markers`/`total`/`outside` |
| `src/grokbot/web/state.py`（新增） | `DashboardState` 协议、`CandleProvider`（TTL 缓存 + 取数锁 single-flight）、`markers_from_orders`、`markers_in_range`、`markers_in_window`、`positions_from_orders`、`conversations_from_audit`、`AppDashboardState`（live）、`AuditDashboardState`（derived） |
| `src/grokbot/web/static/index.html`（新增） | 单文件深色页：Canvas 手绘 K 线 + 成交量 + 十字光标 tooltip + 买卖三角标记 + 最后价虚线；右侧「与模型的对话」卡片流（system/user/assistant/tool、决策字段、风控裁决、关联订单）；页头徽标（模式 / 数据来源 / 持仓来源 / 连接状态） |
| `src/grokbot/audit.py` | 新增 `model_messages` 表；`orders` 表新增 `decision_id` 列（`_migrate()` 里 `ALTER TABLE` 补列，老库向后兼容）；`AuditStore(path, read_only=True)` 只读打开（文件不存在时回退到带 schema 的内存库，不创建文件）；新增 `log_model_messages` / `model_messages` / `decision_ids` / `risk_for`，`orders()` 支持按 symbol 过滤 |
| `src/grokbot/llm/grok.py` | `ChatResult` 记录所发消息；`DecisionResult` 增加 `prompt_messages` / `conversation` / `assistant_content`；`decide()` 在成功与三处降级分支都回填 |
| `src/grokbot/decision.py` | `DecisionOutcome` 透传上述三个字段 |
| `src/grokbot/app.py` | `_audit_decision()` 落库真实对话；`_audit_execution()` 给订单带上 `decision_id`；新增 `start_web()` / `stop_web()` / `web_url`；`run()` 在主循环前起看板（起不来只 warning，不影响机器人）；`shutdown()` **第一件事**就是停看板线程——**先于 `audit.close()`** |
| `src/grokbot/config.py` | 新增 `WebConfig`（`enabled/host/port/refresh_interval_s/candle_interval/candle_limit/max_decisions/cache_ttl_s`）与校验；环境变量 `GROKBOT_WEB_ENABLED/HOST/PORT` |
| `src/grokbot/cli.py` | 新增 `grokbot web` 子命令（读审计库、只读）；`paper` / `live` 新增 `--web` |

**为什么用标准库而不是 FastAPI/Flask**：看板是单机排障工具，不值得为它引入 Web 框架依赖；
Canvas 手绘而不是引第三方图表库同理——`requirements` 不变，部署面不变。

## 安全边界

- 默认只绑定 `127.0.0.1`；配置成非回环地址时打印 warning。
- 接口只读：除 `GET` 外一律 405，没有下单、改单、撤单入口。
- 页面内容包含**模型 prompt / 回复全文与成交价量**，不适合暴露到公网；这是本地工具，不是服务。

## 生命周期

`shutdown()` 的顺序被固定为：**撤单 → 停看板线程 → 关审计库 → 关 HTTP 会话**。
看板线程在审计库关闭后仍在读库会让只读连接报错，所以停看板必须排在 `audit.close()` 之前
（这一条有回归用例守着）。

## 错误契约

`limit` / `interval` / `symbol` 非法时**一律 400，不静默回退到默认值**——静默回退会让「我请求了
200 根」和「页面只画了 50 根」无法区分。`limit` 缺省才回退默认值。

## 本轮实测（2026-12-14，CPython 3.11.15）

- `scripts/verify.py`：退出码 0，`tests: 582 passed, 0 failed, 0 errors, 0 skipped`（基线 528 → 567 → 579 → 582）。
- 应用级实跑 `grokbot paper --web`：页面 200，`/api/status` 返回
  `mode=paper, source=app, positions_source=live`；`/api/conversations` 返回**真实对话**
  （system 1533 字符 / user 5844 / assistant 含 `<think>` / 4 条 tool 及其结果）。
- 浏览器实测（内置浏览器）：页头徽标、指标、标签页、对话卡片齐全；控制台 **0 条 warn/error**；
  网络面板显示 5 个接口**每 3 秒轮询一次、全部 200**，无失败请求。
- 买卖点受控验证：临时审计库播种「一笔已成交 BUY + 一笔已成交 SELL + 一笔未成交 BUY」，
  `grokbot web` 指向该库后：
  - `/api/markers` 只返回 **2 个点**（未成交订单被过滤掉）；
  - 画布像素级检查：买点三角中心像素 `#26a69a`（窗口内 25 px 同色 + 深色描边），
    卖点三角中心像素 `#ef5350`（窗口内 47 px 同色 + 深色描边），两点分别落在第 179 / 191 根 K 线上
    ——**买、卖两个方向都真的画出来了，且与 K 线时间对齐**。
  - 审计模式下页头正确显示「持仓：由成交流水推导」「审计库只读视图」，持仓数 1（买入 0.002 − 卖出 0.001）。
- 窗口口径复验（真实 Binance 15m K 线，200 根，窗口 `1797030900000..1797210899999`）：
  `/api/markers?symbol=BTCUSDT&window_start=…&window_end=…` → `total=3`、`outside=2`、
  窗口内 1 个买点（`t=1797209130`，落在 `1797209100000..1797209999999` 这根 K 线里）。
- 绘制路径级像素复验（记录 `CanvasRenderingContext2D.fill` 的路径顶点，替代肉眼数像素）：
  7 秒内 3 次重绘，每次**恰好 1 个**三角路径，顶点 `x=669.9975`
  —— 与 `xOf(198)`（200 根里成交时已开盘的最后一根）逐像素吻合，`y=282.95..291.95`（买点在 K 线下沿下方 10 px）。
  窗口外的 2 个成交**没有出现在任何绘制路径里**（不画、不错钉到最新 K 线）。
  图例「成交点 1（买 1 / 卖 0）」「窗口外 2 个未画」与接口计数一致。
- 旧版审计库只读打开：手写不含 `model_messages` / `decision_id` 的旧 schema 库，
  `AuditStore(read_only=True)` 打开后 `orders()` / `model_messages()` / `counts()` 均不抛错，
  看板三个端点全部 200。
- **买卖两个方向**（临时审计库播种「窗口内已成交 BUY + 窗口内已成交 SELL」）：
  图例「成交点 2（买 1 / 卖 1）」；绘制路径级复验同时抓到买点三角 `#26a69a`
  （`y=517.3..526.3`，K 线下沿下方）与卖点三角 `#ef5350`（`y=394.9..403.9`，K 线上沿上方），
  两点横坐标同为 `722.6` = `xOf(198)`（成交当时已开盘的那根 K 线），
  最新一根（成型中）是 199 —— 买卖两个方向都画出来了，且没有落到未来。
- **运行中机器的持仓口径**（真实 `build_app` + 放进 `portfolio` 的持仓）：
  `/api/status` → `source=app`、`positions_source=live`、`symbol=BTCUSDT`、`derived=false`。
  本轮纸面实跑模型给的是 HOLD、持仓为 0，所以这条是用真实应用实例注入持仓后验证的，
  不是靠一次真实成交凑出来的。
- **隐藏垂直滚动条**（对话列 `.feed` + 卡片内消息体 `.msg pre`）：浏览器插桩实测
  两类元素的 `scrollbarWidth` 计算值均为 `none`，`offsetWidth === clientWidth`
  （滚动条不再占位，实测 gutter = 0 px）；`overflow-y` 仍为 `auto`，
  且 `scrollHeight > clientHeight`（对话列 18896 / 632 px，消息体 466 / 260、5969 / 260 px），
  滚动能力保留、只是不显示竖条。24 张对话卡片、63 个 `pre`、10 个接口请求全部 200，页面无 pageError。
  实现：`scrollbar-width: none` + `-ms-overflow-style: none` 配 `::-webkit-scrollbar { width: 0 }`，
  Chromium/Edge 下只隐藏垂直条（不设 `height`，水平条仍在）；
  Firefox 的 `scrollbar-width: none` 会同时隐藏两个方向。
  页面里带 `overflow` 的只有 `.feed`（`overflow-y: auto`）与 `.msg pre`（`overflow: auto`），
  两者都在上面的规则覆盖范围内。
- **决策卡片默认折叠**（只显示标题行，点标题行展开）：
  - 首屏实测 24 张卡片、`open` 数 0、`.card-body` 计算样式 `display: none`，
    卡片高度 36 px（标题行 34 px）——折叠态确实只有标题行；
    标题行文案为 `▶ 09:26:34 BTCUSDT SELL 置信 0.55 MiniMax-M2.7 · 3.45s · 13648+613 tok · 7 条消息`。
  - 真实鼠标点击标题行后：`open=true`、`.card-body` `display: block`、展开高度 1799 px、
    8 条消息（8 个 `pre`）、`aria-expanded="true"`、箭头 `transform` 变成 90° 旋转矩阵；
    展开内容含决策字段（动作 SELL / 仓位% 2.00 / 止损 47,900.00 / 止盈 47,150.00 / 周期 4h-12h）
    与风控裁决（`风控拒绝：no_position_to_sell`）。再点一次收起，恢复 `display: none`。
  - 键盘可达：标题行 `tabindex="0"`，聚焦后回车展开成功（`aria-expanded="true"`）。
  - 轮询刷新不丢状态：展开后等 4.5 秒（跨过一次 3 秒轮询重建），卡片仍 `open=true`，
    页面同时只有 1 张展开卡片；对话列 `scrollTop=200` 在刷新后仍是 200。
  - 前端脚本改动做了语法校验：抽取内联 `<script>` 后 `node --check` 退出码 0。
- **复审后再修的三处**：
  - **焦点在轮询重建后丢失**：先用 `focusin`/`focusout` 记焦点，实测刷新后
    `document.activeElement` 落到 `body`（被替换的旧标题行移除时焦点事件不可靠）。
    改成**重建前捕获当前聚焦卡片的 `data-key`、重建后按 key 把焦点还给新标题行**，
    复验：轮询后 `focusIsCardHead=true`、`focusKey` 与目标卡片的 key 一致。
  - **卡片 key 可能撞车**：`decision_id` 为空时回退成 `symbol@timestamp`，
    同一秒的两个决策会共用一个 key（会一起展开）。改为在回退 key 后追加**出现序号**
    （`base#1`、`base#2`）。实测 24 张卡片 24 个 key，`unique=24`，无重复。
  - **消息计数口径**：标题行的“N 条消息”只数**模型消息**（system/user/assistant/tool），
    不含展开区里的「理由」「风控裁决」「成交」区块——所以标题写 7、展开后 `.msg` 是 8 个。
    标题文案改为「N 条模型消息」，避免误读。
  - 补了回归用例 `test_the_decision_cards_start_collapsed`（断言折叠 CSS、
    可点击标题行、`aria-expanded`、展开状态与焦点还原的调用都在页面里）。
- **本轮追加：对话面板的 Token 合计**：
  - 需求：「与模型的对话」面板里增加一个统计模型使用 token 的合计值。
  - 实现：`audit.py` 新增 `AuditStore.token_totals(symbol=None)`，
    用 `SUM(prompt_tokens)` / `SUM(completion_tokens)` 聚合；
    `web/state.py` 新增 `token_totals_from_audit()`，两个数据源
    （运行中的实例 / 审计库只读视图）都实现了 `DashboardState.token_totals`；
    `GET /api/conversations` 增加 `token_totals` 字段；
    页面在对话面板标题栏下新增一行 `#feed-tokens` 统计条。
  - **口径**：合计覆盖**该范围内全部决策记录**，不受面板条数（`max_decisions`）限制；
    页面同时写出范围（`当前标的 BTCUSDT`）和说明（悬停可见「不受面板条数限制」），
    避免与「显示 50 条记录」被误读成同一口径。
  - 实测（真实审计库）：`/api/conversations?symbol=BTCUSDT` → `token_totals` =
    `{"scope":"symbol","decisions":105,"prompt_tokens":1041233,"completion_tokens":68276,"total_tokens":1109509}`；
    页面显示 `Token 合计 1,109,509 tok · 提示 1,041,233 / 生成 68,276 · 105 次决策 · 当前标的 BTCUSDT`，
    与接口逐项一致；面板同时只渲染 50 张卡片。
  - 切换标的：点 ETHUSDT 标签后合计变为 `571,464 tok / 71 次决策`，卡片也全部换成 ETHUSDT；
    跨过一次 3 秒轮询后合计不变；网络面板无 failed/4xx/5xx 请求，页面无 JS 报错。
  - 空审计库：另起一个指向空审计文件的看板，显示 `Token 合计 0 tok · 提示 0 / 生成 0 · 0 次决策`，
    不报错、不显示 `–`。
  - 新增回归用例 6 条（合计口径、全标的聚合、不受条数限制、空库为 0、接口字段、页面元素），
    `tests/test_web.py` 由 42 条增至 48 条；全量 `scripts/verify.py` 退出码 0。
- **本轮追加：Token 合计改用 K / M / B 缩写**：
  - 需求：token 累计值数字太大（百万级），直接显示原始位数不易读，改为自动使用 K / M / B。
  - 实现：页面内新增 `compact(value)`，与 `num()` 并列；小于 1000 的值保留完整数字（带千分位），
    其余按 `K(1e3) / M(1e6) / B(1e9) / T(1e12)` 缩写，最多两位小数并去掉多余的 0。
    合计条的四个数字（合计 / 提示 / 生成 / 决策次数）以及**卡片标题行里的单次 token 用量**
    都走同一个函数，保证整页口径一致。
  - **精度不丢**：缩写只作用于显示，悬停提示里仍是精确值
    （`合计 1,113,892 tok = 提示 1,045,395 + 生成 68,497，106 次决策`），
    接口 `/api/conversations` 返回的也一直是原始整数。
  - 边界处理：四舍五入可能把数值推到下一个量级（`999999 → 1000K`），
    此时向上取一位单位显示 `1M`，不出现 `1000K` 这种别扭写法。
  - 换算取值（node 直接跑页面里的 `compact()`）：
    `0 → 0`、`999 → 999`、`1000 → 1K`、`1500 → 1.5K`、`999999 → 1M`、`1045395 → 1.05M`、
    `1113892 → 1.11M`、`1680973 → 1.68M`、`999999999 → 1B`、`2500000000 → 2.5B`、
    `1234567890123 → 1.23T`。
  - 实测（真实审计库，页面 DOM 读取）：BTCUSDT 合计条为
    `Token 合计 1.11M tok · 提示 1.05M / 生成 68.5K · 106 次决策 · 当前标的 BTCUSDT`，
    悬停为精确值；切到 ETHUSDT 变为 `582K tok · 提示 537K / 生成 45.07K · 72 次决策`；
    卡片标题行示例 `MiniMax-M2.7 · 5.11s · 4.16K+221 tok · 2 条模型消息`。
    内联脚本 `node --check` 退出码 0。
  - 新增回归用例 2 条：
    ① 页面包含 `compact()` 与 K/M/B 单位、四个合计字段都走 `compact()`；
    ② **真正执行页面里的 `compact()`**（从页面 HTML 里抽出函数体，用 node 跑，
    node 缺失时跳过），断言 `0→0`、`999→999`、`1000→1K`、`1500→1.5K`、`999999→1M`、
    `1M→1M`、`1.05M`、`1.68M`、`1B`、`2.5B`，避免单位换算在后续改动里悄悄跑偏。
    `tests/test_web.py` 由 48 条增至 50 条；全量 `scripts/verify.py` 退出码 0（591 passed）。
- 临时审计库与临时配置在验证后已删除，仓库无残留。

## 本轮修正与遗留

- 修正：页头指标「成交」改名「**订单**」。该指标统计的是**提交/落库的订单数**，
  含未成交订单；叫「成交」会与图例里的「成交点 N（买 x / 卖 y）」口径打架。
- 遗留（已知、不改）：HOLD 决策不进入执行链路，审计库里**没有**它的风控裁决行，
  所以对话卡片显示「未进入风控链路（该决策没有产生可执行订单）」——
  这是既有语义（只有进入执行链路才写风控裁决），页面用兜底文案说明，而不是伪造一条裁决。
- 遗留：独立模式没有组合数据源，净值/可用显示 `–`；独立模式也不显示保护性止损止盈
  （那属于运行中进程的 `_protective` 状态）。
- 未做（不在本轮范围）：看板不提供任何写操作，也不做历史回放；K 线只画单一周期。

---

## 本轮追加：`--new` 归档上一场会话（2026-12-14）

- 需求：每次 `grokbot paper --web` 都希望从空白开始——上一轮与模型的买卖记录要**归档**，
  新开的看板里不应再有遗留的交互记录。
- 实现：新增 `src/grokbot/archive.py`，提供 `archive_audit_database(path, *, archive_dir=None, now=None)`；
  `paper` / `live` / `web` 三个子命令新增 `--new` 开关，在创建 `AuditStore` **之前**调用
  （`cli.py` 的 `_archive_previous_session()`），因此归档发生在写入之前，新库一定是空的。
- 归档语义（`src/grokbot/archive.py`）：
  1. 占用探测：Windows 上用 `CreateFileW` 以「不共享」方式独占打开数据库文件，
     失败即判定「还有别的进程开着它」；再叠加一次 `BEGIN IMMEDIATE` 写锁探测兜底
     （覆盖 POSIX 与正在写事务的场景）。命中即抛 `AuditDatabaseBusy`，**拒绝归档**。
  2. 写归档：用 `VACUUM INTO` 生成独立 SQLite 副本。`VACUUM INTO` 读到的是数据库的
     逻辑快照，**包含 WAL 中已提交但尚未回写主库的数据**，副本可独立打开。
  3. 校验：重新打开归档文件，逐表核对行数与源库一致；不一致则报错，**源库保持不动**。
  4. 清空：核对通过后在一个 `BEGIN IMMEDIATE` 事务里清空
     `model_messages`、`risk_evaluations`、`orders`、`decisions`、`system_events`，
     随后 `VACUUM` 回收空间。清空的是**行**而不是替换文件，因此不影响其他进程对同一
     库文件的正常读写语义，也不会在 Windows 上撞到「文件被占用无法改名/删除」。
- 清空范围的选择：五张表一起清，避免出现「有决策但没有风控裁决」「有订单但没有对话」
  这类半截状态——看板的对话卡片、买卖点标记、Token 合计都直接读这些表。
- 归档文件命名：`data/archive/audit-<YYYYmmdd-HHMMSS>.sqlite`（审计库同级的 `archive/` 目录）；
  同一秒内重复归档自动追加 `-1`、`-2`，不会互相覆盖。
- 边界与保护：
  - 审计库不存在 → 不报错、不产生归档文件，直接开新会话；
  - 审计库已空 → 不产生归档文件（避免每次启动都堆一个空文件）；
  - 归档失败（磁盘写满、库被占用、行数对不上）→ 抛 `GrokBotError`，**在线库一行不删**；
  - 归档提示打到 stderr，不污染 `paper` / `live` 结束时输出的 JSON；
  - **占用判定包含只读看板**：`grokbot web` 也会一直打开审计库，因此只开着独立看板时
    同样拒绝归档（先停看板再 `--new`）。
- 现场验证（对真实运行中的实例）：
  - 运行中的实例持有 `data/audit.sqlite` 时执行 `paper --web --new` → 退出码 1，
    报 `the audit database data\audit.sqlite is in use by another process; stop the running
    grokbot instance before archiving it`；审计库行数前后不变
    （decisions 184 / model_messages 98 / orders 27 / risk_evaluations 34）；
  - 临时库上跑通完整流程：`web --new` 退出码 0，归档文件
    `archive/audit-20261214-115038.sqlite` 保留 decisions 1 / orders 1 / model_messages 1，
    在线库五张表计数全部归零。
- 新增回归用例（`tests/test_archive.py`，9 条）：归档副本保留旧记录且在线库计数归零、
  库不存在时是空操作、库已空时不产生归档文件、库被占用时拒绝且不改动数据、
  归档名带时间戳、同秒归档不互相覆盖、三个子命令都接受 `--new`、
  端到端 `grokbot web --new` 后 `/api/conversations` 的 `decisions` 为空、
  `token_totals.total_tokens` 为 0、`/api/markers` 不再有买卖点而归档里旧决策仍在，
  以及 **`grokbot paper --new` 在机器人启动前就清空了历史**（伪造 `build_app`，
  断言机器人看到的库一开始就是空的、归档里旧决策还在）。
- 遗留：归档只清审计库，不动 `data/kill_switch.json`、日志与行情录制库；
  组合状态本来就是进程内内存态，每次运行都从 `risk.bankroll` 重新开始，无需额外清理。
- 遗留：归档只清审计库，不动 `data/kill_switch.json`、日志与行情录制库；
  组合状态本来就是进程内内存态，每次运行都从 `risk.bankroll` 重新开始，无需额外清理。

---

## 本轮追加：对话面板的阅读位置（2026-12-14）

- 现象：点开「与模型的对话」里某张卡片的 head 后，右侧面板自己滚动，正在读的内容被顶走。
- 定位（浏览器 DOM 取证，非目视）：把 `feed.scrollTop` 设为 400、等一次轮询（4s）后
  `scrollTop` **变回 0**，而 `document.activeElement` 始终是 `card-head`。
  根因在 `renderFeed()` 末尾的 `restoreFocus()`：它用普通 `head.focus()` 恢复焦点，
  浏览器随即把被聚焦的卡片头 **scrollIntoView**，面板被拉回顶部。
- 修复（`src/grokbot/web/static/index.html`）：
  1. `focus()` 改为 `focus({ preventScroll: true })`（`focusWithoutScroll()`，老浏览器回退后
     由调用方再恢复位置）。
  2. 位置**不再用裸 `scrollTop`**：面板每 3 秒整体重建，且新决策是**前插**的，
     同样的像素会落到不同的文字上。改为记录**锚点卡片**（视口顶部那张可见卡的
     `data-key`）加上它到面板顶部的偏移，重建后按锚点复位
     （`captureAnchor()` / `restoreAnchor()` / 纯函数 `anchoredScrollTop()`）。
  3. 关闭浏览器原生 scroll anchoring（`.feed { overflow-anchor: none }`），
     避免浏览器与脚本各挪一次。
  4. 点击卡片头时在 `mousedown` 阶段记下位置并 `preventDefault()` 抑制原生聚焦滚动，
     `click` 里展开后再把位置放回，展开/收起不会「先跳后弹回」。
- 为什么不用像素：`audit.py` 的对话按时间**倒序**返回，最新决策排在最前，
  任何一次刷新都会把下面所有卡片整体下移；只有锚点能保证「同一段文字还在原处」。
- 复位顺序：重建 → 复位锚点 → 恢复焦点（不滚动）→ 再复位一次锚点（幂等），
  覆盖「聚焦仍造成位移」的情况。
- 回归用例（`tests/test_web.py`，新增 2 条）：
  - 一条**直接执行页面里的 `captureAnchor()` / `restoreAnchor()` / `anchoredScrollTop()`**
    （node 运行，node 缺失则跳过）：锚点必须命中视口顶部那张**可见**卡（不是上方那张）、
    重建后卡片整体下移 120px 时恢复出 `490-70=420`、锚点卡片消失时回退到原 `scrollTop`、
    越界位置钳到 0；
  - 一条守护关键约定：页面必须带 `overflow-anchor: none`、
    `focus({ preventScroll: true })`、`captureAnchor/restoreAnchor` 与点击位置还原。
- 现场实测（内置浏览器，真实运行中的看板）：
  - `scrollTop=400`、锚点 `d03b99…`（偏移 -390）；4.5s 跨过一次以上轮询后
    `scrollTop` 仍为 400，锚点 key 与偏移逐项一致；
  - 点击视口中部卡片头：`scrollTop` 1653 → 1653 不变，卡片确实展开（展开数 1→2），
    焦点落在 `card-head`；
  - 点击被面板下边缘切掉约 90% 的卡片头（只剩 10px 可见）：`scrollTop` 1375 → 1375 → 1375。
- 遗留：筛选条件变化导致锚点卡片不存在时回退到原始 `scrollTop`（尽力而为）；
  面板位置不跨会话记忆（刷新页面回到顶部）。
- 补充取证（收起视口之外的卡片）：两张卡片都展开、`scrollTop=1865` 时收起上面那张，
  内容变短后浏览器把 `scrollTop` 夹到新的上限 1844；下一次轮询后仍是 1844，
  锚点卡片与偏移逐项一致 —— 没有二次漂移。若收起后内容比面板还短
  （实测 `scrollHeight` 2256 → 603 = 面板高度），`scrollTop` 只能是 0，
  这时面板无处可滚，不是脚本挪走了位置。
- 补充加固：点击处理里 `scrollBeforeClick` 改为**任何一次点击都清空**，
  避免「按在卡片头之外松手」留下残值；用例同时守护 `mousedown` 的 `event.preventDefault()`
  与 `click` 里的 `focusWithoutScroll(head)`。
