# 风控

> 本文档逐条列出 `grokbot` 的每一道闸门：触发条件、默认值、拒绝时会发生什么。
> 相关：[`ARCHITECTURE.md`](ARCHITECTURE.md)、[`GROK_INTEGRATION.md`](GROK_INTEGRATION.md)。

---

## 0. 总原则

> **Fail-closed：无法证明安全的订单，一律不发。**

具体表现为四条：

1. **只拒不放。** 超限的订单被拒绝并记录，**不做静默缩量**。
   缩量会让模型以为「我要的仓位已经建好了」，从而在后续逻辑里做出错误判断。
2. **每条拒绝都有名字。** 每一次拒绝都带一个 `rule` 字段
   （如 `max_daily_loss`、`price_tick`、`duplicate_order`），可统计、可告警、可复盘。
3. **拒绝即留痕。** 拒绝写入日志、写入审计库的 `risk_evaluations` 表、
   计入 `AppStatus.risk_blocks` 与仿真的 `risk_violations` 指标。
4. **模型无法绕过任何一道闸门。** 模型只有提议权；筛查、风控、执行三层都在确定性代码里。

风控分两层：

| 层 | 文件 | 管什么 |
| --- | --- | --- |
| 组合层 | `risk/manager.py`（`RiskManager`） | 资金、仓位、敞口、亏损、频率 |
| 订单层 | `risk/guards.py`（`GuardSet`） | 单笔订单的卫生检查 |

---

## 1. 组合层 `RiskManager`

### 1.1 仓位测算 `size_order()`

固定分数风险模型，逐层取最小值：

```
① 目标名义额 = 权益 × weight ÷ 价格
   其中 weight = clamp(position_percent ÷ 100, 0, 1)
   （模型给出的 `position_percent` 是占总资金的**百分比**，如 3 = 3%；
     单位换算只在 `decision.size_weight()` 这一处发生）
② 风险预算额 = 权益 × risk_per_trade ÷ max(0.01, max_price_deviation × 价格)
   实际基础仓位 = min(①, ②)
③ 单市场上限 = 权益 × max_position_per_market ÷ 价格  （减掉当前持仓）
④ 流动性上限 = 可见深度 × max_book_participation
⑤ 单笔上限   = max_order_size
⑥ 现金上限   = (现金 − 现金 × min_cash_reserve) ÷ 价格   （仅买入）
⑦ 量化       = 向下取整到「交易所 stepSize」的整数倍
```

第④ 步的含义：**永远不吞掉整个盘口**。吃掉 25% 以上的挂单量，实际成交价会远差于
挂单价，那笔交易的真实风险远超模型设想的止损距离。

第⑦ 步保证数量符合交易所的 `stepSize`，避免下单被交易所拒绝。
**步进取自交易所**（`LOT_SIZE.stepSize`，启动时按 symbol 登记到
`RiskManager.set_step_size()`）；symbol 未登记时才回落到配置的 `size_quantum`。
这一步很关键：`size_quantum` 是兜底值，若它比交易所的粒度粗，小仓位会被
**直接取整成 0**——例如 1000 USDT 本金、1% 仓位、BTC 价 47660 时，
`size_quantum=0.001` 会把 0.00021 BTC 抹成 0，而交易所实际的
`stepSize=0.00001` 本可以正常成交。

**卖出是减仓**：SELL 的数量就是当前多头持仓本身（减仓不吃风险预算，也不受
`risk_per_trade` 约束），再依次套用③④⑤⑦。没有多头持仓时数量为 0，
`risk.evaluate` 会以 `no_position_to_sell` 拒绝，引擎同样拒绝裸卖空。

**减仓有特殊待遇**：`market_headroom()` 在卖出（减仓）时返回当前多头持仓的股数，
即可以一次清空；买入时返回 `cap_shares − current`，也就是「上限减掉已经占用的部分」。
减仓不应该被仓位上限挡住。

### 1.2 限额检查 `check_limits()`

按顺序检查，**第一个触发就抛 `RiskViolation`**，附带规则名与上下文：

| 规则名 | 条件 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `max_daily_loss` | 当日亏损比例 > 阈值 | `0.03`（3%） | 当日权益较日初的跌幅 |
| `max_drawdown` | 当前回撤 > 阈值 | `0.10`（10%） | 相对当日峰值权益 |
| `max_total_exposure` | 总毛敞口 / 权益 > 阈值 | `0.60` | 所有持仓**毛额**（`abs(size) × mark`）之和 |
| `max_orders_per_minute` | 最近 60 秒下单数 ≥ 阈值 | `10` | 滑动窗口 |
| `max_orders_per_day` | 当日下单总数 ≥ 阈值 | `200` | 自然日切分，跨日自动清零 |

- 当日亏损 = 已实现 + 浮动盈亏，相对**当日开盘权益**（`_day_start_equity`）。
- 回撤 = `(峰值权益 − 当前权益) / 峰值权益`，峰值随权益新高上移。
- 订单计数在每次成功下单后 `register_order()` 累加；分钟窗口与**日计数是两条独立的计数**
  （`_order_times` / `_orders_today`），日计数在跨日时清零。
- **减仓永远允许**：`check_limits(reducing=True)` 会跳过 `max_daily_loss`、`max_drawdown`
  与 `max_total_exposure`。熔断不能把机器人锁死在触发熔断的那个仓位里 —— 日亏熔断之后
  保护性平仓仍然必须能执行。
- 日单检查**先于**分钟检查，命中即拒绝，避免同一次下单被记两次。

### 1.3 其它组合级约束

| 项 | 配置 | 默认 | 作用 |
| --- | --- | --- | --- |
| 单市场敞口 | `max_position_per_market` | `0.25` | 单个 symbol 的市值上限 |
| 现金保留 | `min_cash_reserve` | `0.10` | 至少留 10% 现金不用于开仓 |
| 单笔风险 | `risk_per_trade` | `0.01` | 单笔最多亏 1% 权益 |
| 杠杆 | `max_leverage` | `1.0` | 现货，不加杠杆 |
| 止损 | `stop_loss_pct` | `0.02` | 浮亏达 2% 触发止损离场（**仅回测链路启用**，见第 3 节） |
| 止损后冷却 | `cooldown_after_stop_s` | `1800` | **已定义但尚未接线**，见第 9 节 |
| 最低置信度 | `min_confidence` | `0.55` | 低于此值的提议直接 HOLD |
| 强制止损 | `require_stop_loss` | `true` | 无止损的方向性提议直接 HOLD |

> PRD 给出的单笔风险区间是 0.5%~1%。默认取上限 1%，
> 其余按「宁可少做，不可做错」的取向收紧。

---

## 2. 订单层 `GuardSet`

`validate(order, reference_price)` 依次执行，**第一个失败即抛 `RiskViolation`**，
并把这次拒绝追加到 `GuardSet.rejected`：

| 顺序 | 规则名 | 检查 | 配置 |
| --- | --- | --- | --- |
| 1 | `kill_switch` | 全局紧急停止是否拉起 | 文件 `data/kill_switch.json` |
| 2 | `max_open_orders` | 未完成订单数 ≥ 上限 | `max_open_orders`（8） |
| 3 | `duplicate_order` | 是否与 `duplicate_window_s` 内的订单完全相同 | `duplicate_window_s`（60s） |
| 4 | `price_out_of_range` | 价格是否在绝对区间内 | `min_price` / `max_price` |
| 5 | `price_tick` | 价格是否为 tick size 的整数倍 | 按 symbol 取交易所 `tickSize` |
| 6 | `max_price_deviation` | 与参考价的偏离是否超限 | `max_price_deviation`（5%） |
| 7 | `min_order_size` | 数量是否过小 | 配置下限 `min_order_size` 与交易所 `minQty` **取更严者**（仅开仓单） |
| 8 | `min_order_notional` | 名义金额（数量 × 价格）是否低于下限 | 配置 `min_order_notional` 与交易所 `NOTIONAL` 下限取更严者（仅开仓单） |
| 9 | `max_order_size` | 数量是否过大 | `max_order_size`（5.0）（仅开仓单） |

### 2.1 去重指纹

```python
raw = f"{token_id}|{side}|{price:.6f}|{size:.4f}"
fingerprint = sha256(raw)[:16]
```

同一个 symbol、同方向、同价格、同数量，在 `duplicate_window_s` 内只能发一次。
防止模型在行情震荡时反复发出同一笔委托。

### 2.2 绝对价格区间

早期版本假设价格在 `(0, 1)`（那是预测市场概率的价格）。
加密货币价格远高于 1，因此改为可配置的绝对区间：

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `min_price` | `0.00000001` | 低于此价视为无效报价 |
| `max_price` | `1000000` | 高于此价视为异常 |

### 2.3 Tick 对齐

`round_price()` 把价格对齐到交易所报告的 tick size：

```python
(price / tick).quantize(Decimal("1")) * tick
```

`GuardSet.set_tick_size(symbol, tick)` 在运行时装载交易所的 `tickSize`，
`tick_size_for()` 在 symbol 未登记时回落到 `execution.price_tick`。

### 2.4 幂等 `client_order_id`

`new_client_order_id()` 给每张订单生成稳定 ID，**重试时复用同一个 ID**。
这样即使网络超时后重发，交易所也只会把它认作同一张订单，不会变成两张。
这是 OMS 幂等性的基础。

### 2.5 交易所过滤器：数量与名义金额下限

启动时（`setup_collector()` → `_load_tick_sizes()`）按 symbol 读取交易所过滤器，
登记到 `GuardSet`：

| 过滤器 | 登记位置 | 作用 |
| --- | --- | --- |
| `PRICE_FILTER.tickSize` | `guards.set_tick_size()` | 价格对齐（见 2.3） |
| `LOT_SIZE.stepSize` | `risk.set_step_size()` | 数量量化网格（见 1.1 第⑦步） |
| `LOT_SIZE.minQty` / `maxQty` | `guards.set_min_order()` | 数量下限 |
| `NOTIONAL` / `MIN_NOTIONAL.minNotional` | `guards.set_min_order()` | 名义金额下限 |

**下限取「更严的那个」**：配置值与交易所值都参与校验，报错信息会写明是哪一边拦的
（`the configured minimum` / `the exchange minimum`），便于定位。

> ℹ️ `risk.min_order_size` 仍是**基础数量**口径，但当前配置已改为**名义金额口径**：
> `min_order_size` / `size_quantum` 都压到 `0.00001`（交易所 `stepSize` 级别，
> BTC 约 0.5 USDT），真正的下限由 `risk.min_order_notional: 5.0`（5 USDT ≈
> 1000 USDT 本金的 0.5%）与交易所的 `NOTIONAL` 共同把关。
> 这样模型请求 1%~3% 的 BTC 小单（1000 USDT 本金下约 10~30 USDT）可以正常成交，
> 不再被「0.001 BTC ≈ 48 USDT ≈ 本金 4.8%」的基础数量门槛挡下；
> 小于 5 USDT 的单仍然会被 `min_order_notional` 拦下（这是刻意的下限）。
>
> 若要更保守，把 `min_order_notional` 调大即可（它是计价货币口径，与币价无关）；
> `min_order_size` 与 `size_quantum` 必须满足 `size_quantum ≤ min_order_size`。

### 2.6 减仓 / 保护性平仓：豁免本地开仓下限

`ExecutionEngine.execute()` 会判断这张单是否在**减少已有仓位**（卖出有长仓、
买入有空仓），判断口径与 `RiskManager.evaluate()` 里的 `reducing` 完全一致。
减仓单在守卫层的待遇与开仓单不同：

| 守卫 | 开仓单 | 减仓 / 平仓单 |
| --- | --- | --- |
| `kill_switch` | 生效 | **生效**（人工急停永远优先） |
| `max_open_orders` | 生效 | **豁免**（订单簿忙不能挡住退出） |
| `duplicate_order` | 生效（60s 窗口内完全相同即拒） | 只在**同样的单还挂着**时才算重复；已成交 / 已撤销的退出允许重试 |
| `price_out_of_range` / `price_tick` / `max_price_deviation` | 生效 | 生效（价格仍须合规） |
| `min_order_size`（配置值） | 生效 | **豁免** |
| `min_order_notional`（配置值） | 生效 | **豁免** |
| `max_order_size` | 生效 | **豁免** |
| 交易所 `minQty` | 生效 | 生效 |
| 交易所 `NOTIONAL` 下限 | 生效 | 生效 |

理由：这些本地下限的作用是**不让灰尘单进场**；如果它们也拦平仓，一个名义额
已经跌到下限以下的仓位就再也平不掉，只能裸奔。交易所自己的下限不豁免——那是
交易所的硬规则，本地规则无法豁免它。

风控层同理：`RiskManager.check_limits(reducing=True)` 在日亏 / 回撤 / 敞口熔断
触发时放行减仓单（保护性平仓优先于限额保护），但**频率限制仍然生效**
（每分钟 / 每天下单数）。

> ℹ️ **现货没有 reduce-only 这个概念**。Binance 现货下单接口（`POST /api/v3/order`）
> 的参数表里没有 `reduceOnly`（它是合约的字段），因此客户端不再下发这个参数；
> 平仓单就是一张普通的限价卖单。相应地，现货的 `NOTIONAL` / `MIN_NOTIONAL`
> 过滤器对平仓单同样生效（官方表述：`price * quantity >= minNotional`），
> **没有**「减仓可豁免」的说法。
>
> 因此一个名义额已经低于交易所下限的仓位，**在交易所层面就无法用订单平掉**
> （dust 卖不掉）。此时机器人会明确报 `min_order_notional`、保留保护位并发出
> critical 告警，而不是发一笔注定被拒的单——这需要人工介入，属于交易所规则
> 造成的已知边界，不是可以本地修复的问题。

---

## 3. 保护性平仓

模型给的 `stop_loss` / `take_profit` 不只是建议——它们会被 `app.py` 记为
**保护价位**：

```python
self._protective[symbol] = {"stop_loss": ..., "take_profit": ...}
```

每轮循环末尾 `_protective_exits()` 检查：

- 多头：价格 ≤ stop_loss 或 ≥ take_profit → 强制平仓
- 空头：价格 ≥ stop_loss 或 ≤ take_profit → 强制平仓

**平仓价必须穿越价差**：多头用 `book.best_bid`、空头用 `book.best_ask`。
用中间价挂单在盘口上是不现实的，那样单子会一直挂着不成交。

另外还有一层系统级止损：`risk.stop_loss_pct`（默认 2%）按持仓浮动盈亏触发，
不依赖模型是否给了止损价位。

**平仓留痕**：保护性平仓没有模型决策，所以它的 `decision_id` 为空，
但它照样写进审计库的 `orders` 表，并用两列标出「谁平的仓、为什么平」：

| `orders.strategy` | 含义 | `orders.reason` |
| --- | --- | --- |
| `protective` | 止损 / 止盈 | `stop loss hit at … (level …)` / `take profit hit at … (level …)` |
| `risk_stop` | 组合级浮亏强平 | `stop loss: unrealised P&L … exceeds …` |

被风控挡下的平仓也会留痕（状态 `BLOCKED`，原因里带上拦下它的规则名），
所以「平仓被拒绝」在审计里看得见，而不是只留在日志里。

> **注意实现范围**：`RiskManager.stop_loss_signals()`（系统级按浮动亏损强平）
> 目前只在**回测链路**（`simulation/backtest.py`）中被调用。
> 在线 `paper` / `live` 链路当前依赖的是上面那层「模型保护价位」触发。
> 若要在实盘也启用系统级强平，需要在 `app.py::step()` 的收尾处补一次
> `risk.stop_loss_signals(marks)` 调用。

---

## 4. 紧急停止（kill switch）

文件式开关，路径 `monitoring.kill_switch_path`（默认 `data/kill_switch.json`）：

```json
{
  "engaged": true,
  "reason": "manual stop",
  "timestamp": 1730000000.0
}
```

**为什么用文件而不是内存标志**：进程可能已经不可靠了。
运维可以在一台没挂到交易进程上的机器上直接写这个文件，
下一个轮询周期（`market_data.poll_interval_s`，默认 2 秒）内生效。

```bash
grokbot kill-switch engage --reason "manual stop"
grokbot kill-switch status
grokbot kill-switch release
grokbot kill-switch toggle
```

拉起后：**所有新订单被拒绝**（`kill_switch` 规则），主循环继续运行但不再下单。
解除必须由人显式执行，系统不会自动恢复。

执行失败连续超过阈值时也会自动拉起（见 [`OPERATIONS.md`](OPERATIONS.md)）。

---

## 5. 熔断器与错误监控

### 5.1 HTTP 熔断器（`http.py`）

`CircuitBreaker` 三态：`closed` → `open` → `half_open`。

- 连续失败达到 `network.circuit_failure_threshold`（默认 5）→ 打开，
  之后所有请求直接失败，不再打到交易所。
- 经过 `network.circuit_reset_s`（默认 30 秒）→ 进入 `half_open`，
  放行一个探测请求；成功则回到 `closed`，失败则重新打开。

### 5.2 错误窗口（`monitoring.py`）

`ErrorMonitor` 维护一个滑动窗口（`monitoring.error_window_s`，默认 300 秒），
窗口内错误数达到 `monitoring.error_threshold`（默认 5）时触发告警。
用于捕捉「不是单次失败、而是系统性故障」。

---

## 6. 模式隔离

不同模式下的行为是硬隔离的，不是靠一个 if 判断：

| 模式 | 下单目标 | 凭证要求 |
| --- | --- | --- |
| `simulation` | 进程内合成 broker | 无 |
| `backtest` | 合成 broker | 无 |
| `paper` | 纸面撮合 broker | 行情连通性 |
| `live` | **真实下单** | Binance 凭证 + CLI `--yes` |

`live` 模式：

1. 启动即校验 `BINANCE_API_KEY` / `BINANCE_API_SECRET` 是否存在，缺失直接拒绝启动。
2. CLI 的 `live` 子命令必须带 `--yes`，否则**退出码 3**，
   并在 stderr 打印含 "real money" 的警告。

---

## 7. 配置参考（默认值）

```yaml
risk:
  bankroll: 1000.0
  risk_per_trade: 0.01          # 单笔风险 1%
  max_position_per_market: 0.25 # 单市场上限 25%
  max_total_exposure: 0.60      # 总敞口 60%
  max_daily_loss: 0.03          # 日亏熔断 3%
  max_drawdown: 0.10            # 回撤熔断 10%
  min_cash_reserve: 0.10        # 保留 10% 现金
  max_orders_per_minute: 10
  max_orders_per_day: 200
  max_open_orders: 8
  max_price_deviation: 0.05     # 价格偏离参考价 5%
  min_order_size: 0.00001
  max_order_size: 5.0
  size_quantum: 0.00001       # 数量步进（交易所 stepSize 已知时以交易所为准）
  min_order_notional: 5.0     # 名义金额下限（USDT）
  stop_loss_pct: 0.02           # 系统级止损 2%
  max_book_participation: 0.25  # 最多吃 25% 可见深度
  max_leverage: 1.0             # 现货，无杠杆
  require_stop_loss: true
  min_confidence: 0.55
  cooldown_after_stop_s: 1800
```

全部键的含义与调整建议见 [`CONFIGURATION.md`](CONFIGURATION.md)。

---

## 8. 尚未实现的风控能力

诚实列出，避免误解：

| PRD 要求 | 状态 |
| --- | --- |
| 人工审批门控（人工确认后才下单） | ❌ 未实现 |
| 撤单重挂（reprice） | ❌ 未实现（超时会撤单，但不以新价重挂） |
| 对账（reconciliation）流程 | ❌ 未实现 |
| 杠杆控制 | ⚠️ 现货场景，`max_leverage` 固定 1.0，没有多空杠杆账户支持 |
| 逐仓/全仓保证金模型 | ❌ 未实现（现货无保证金） |

---

## 9. 已定义但未接线的配置项

以下配置项在 `config.py` 中有定义、有默认值、能通过校验，
但**当前代码路径里没有实际生效**。列在这里是为了避免给出「已经生效」的错觉。

| 配置项 | 默认 | 现状 |
| --- | --- | --- |
| `risk.cooldown_after_stop_s` | `1800` | 止损后冷却时间。止损触发后本应暂停该标的的新开仓，当前未实现 |
| `risk.stop_loss_pct` | `0.02` | 系统级浮亏强平。目前只在回测链路生效，在线链路未接线（见第 3 节） |
| `risk.max_leverage` | `1.0` | 只被记录进审计字段，不用于计算（现货恒为 1） |

