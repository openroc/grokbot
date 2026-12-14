# Grok 集成

> 本文档描述 `grokbot` 的认知层：提示词、输出 Schema、只读工具、超时降级与 token 预算。
> 相关：[`ARCHITECTURE.md`](ARCHITECTURE.md)、[`RISK_CONTROLS.md`](RISK_CONTROLS.md)。

---

## 1. 边界：模型能做什么、不能做什么

| | 模型（Grok） | 确定性代码 |
| --- | --- | --- |
| 读行情、读指标、读新闻 | ✅ | ✅ |
| 读持仓、读组合、读历史决策 | ✅ | ✅ |
| 决定「做多还是做空」 | ✅ 提议 | — |
| 给出止损/止盈价位 | ✅ 提议 | 校验方向与存在性 |
| 给出建议仓位 | ✅ 提议 | 折算成风险预算内的实际数量 |
| **决定实际下多少单** | ❌ | ✅ |
| **决定是否放行一笔订单** | ❌ | ✅ |
| **下单、撤单、改仓、转账** | ❌ | ✅ |

模型的输出叫「提议（proposal）」，它离「订单」中间隔着**两道独立的确定性闸门**：
确定性筛查（`decision.py::screen_decision`）和风控网关（`risk/`）。

---

## 2. 端点与配置

xAI 提供 OpenAI 兼容的 Chat Completions 接口：

| 项 | 值 |
| --- | --- |
| Base URL | `https://api.x.ai/v1`（`grok.base_url`） |
| 端点 | `POST /v1/chat/completions` |
| 鉴权 | `Authorization: Bearer $XAI_API_KEY` |
| 默认模型 | `grok-4.7`（`grok.model`） |

配置项全部在 `config/config.yaml` 的 `grok:` 段：

```yaml
grok:
  enabled: true
  base_url: "https://api.x.ai/v1"
  model: "grok-4.7"
  api_key_env: "XAI_API_KEY"     # 只写变量名，永远不写密钥本身
  temperature: 0.2
  max_tokens: 1024
  timeout_s: 15.0                # 单次 HTTP 请求超时
  decision_timeout_s: 120.0      # 一次决策的硬超时（含全部 HTTP 重试）；超时即降级 HOLD
  max_tool_rounds: 3
  daily_token_budget: 2000000
  enable_live_search: false
  conversation_id: ""
  system_prompt: ""              # 留空则用内置 DEFAULT_SYSTEM_PROMPT
  price_band_pct: 0.02           # 模型价格与市价的最大允许距离
```

**密钥**：`XAI_API_KEY` 是环境变量，不落配置文件、不落日志。
`grok.api_key_env` 里存的是**变量名**；缺失时 `GrokClient.api_key()` 抛 `AuthError`，
决策层把它降级为 HOLD 并记 `degraded=True`。

### 2.1 指向 OpenAI 兼容网关

xAI 之外，任何 OpenAI 兼容的 chat-completions 端点都可以用：

```yaml
grok:
  base_url: "http://192.168.3.80:4000/v1"   # oneapi / vLLM / 兼容层
  model: "MiniMax-M2.7"
  api_key_env: "XAI_API_KEY"
  proxy: "none"                              # 网关在内网，走直连
```

- `http://` **只对 loopback / 私有网段放行**；公网必须 `https://`，
  避免 API key 明文外发。
- `grok.proxy` 与 `network.proxy` 是**两层独立**的代理：
  留空继承 `network.proxy`，`none` / `direct` 表示直连。
  典型组合是「交易所走代理、网关在内网直连」。
- 环境变量写法：`GROKBOT_XAI_BASE_URL`、`GROKBOT_XAI_API_KEY`、
  `GROKBOT_XAI_PROXY`、`GROKBOT_XAI_MAX_TOKENS`（见
  [`CONFIGURATION.md`](CONFIGURATION.md) 第 13 节）。

---

## 3. 输出 Schema

模型必须返回一个 JSON 对象，字段由 `llm/schema.py::DECISION_JSON_SCHEMA` 定义，
并通过 `response_format` 强制：

```json
{
  "type": "json_schema",
  "json_schema": {
    "name": "trading_decision",
    "strict": true,
    "schema": { "...": "全部字段 required，additionalProperties: false" }
  }
}
```

| 字段 | 类型 | 约束 | 含义 |
| --- | --- | --- | --- |
| `action` | string | `BUY` / `SELL` / `CLOSE` / `HOLD` / `ADJUST_SL_TP` | 建议的动作 |
| `symbol` | string | 非空 | 交易对，如 `BTCUSDT` |
| `confidence` | number | `0.0 ~ 1.0`（`>1` 视为百分比） | 置信度；`0.62` = 62%，`62` 也读作 62% |
| `position_percent` | number | `0.0 ~ 100.0` | 建议仓位占资金的**百分比**（`3` = 3%） |
| `stop_loss` | number\|null | `> 0` | 止损价；`BUY`/`SELL`/`CLOSE` 必须有；`ADJUST_SL_TP` 中 `null` = **保持不变** |
| `take_profit` | number\|null | `> 0` | 止盈价，可为 null；`ADJUST_SL_TP` 中 `null` = **保持不变** |
| `rationale` | string | — | 简短理由 |
| `time_horizon` | string | — | 预期持仓周期 |

> **仓位字段的单位是百分比，不是分数。**
> 模型必须写 `3`（= 3% 的资金），不能写 `0.03`。
> 这个契约在 Schema 描述、系统提示词和字段名（`position_percent`）里三处写明，
> 因为网关（oneapi → MiniMax）**不强制执行** JSON Schema 的取值范围：
> 实测模型曾回答 `suggested_position_pct: 3.0`（意为 3%），而旧 Schema 要求
> `[0,1]` 的分数，于是这条有效提议被判非法、静默降级为 `DEGRADED`。
>
> 旧字段名 `suggested_position_pct` 仍然被解析器接受（模型若继续使用旧名字，不会丢提议），
> 同时打一条 WARNING 日志。它的读法与旧契约一致：**`≤1` 按分数**（`0.1` = 10%），
> **`>1` 按百分比**（`3` = 3%）。换算由 `llm/schema.py::legacy_position_to_percent`
> 统一完成，实时解析与回放共用同一个函数。

> **置信度字段允许模型用百分比回答。**
> 契约是分数（`0.62` = 62%），但实测模型曾回答 `confidence: 45`（意为 45%），
> 旧 Schema 要求 `[0,1]`，于是这条有效提议被判非法、静默降级为 `DEGRADED`。
> 现在解析器接受 `0 ~ 100`：`≤1` 按分数原样使用，`>1` 按百分比除以 100
> （`45` → `0.45`）并打一条 WARNING。`TradingDecision.confidence` 内部始终是
> `0~1` 的分数，下游（`risk.min_confidence` 比较、信号、审计回放）不受影响。
> 唯一的例外仍是新仓位字段：`position_percent` 恒按百分比解释，不做分数兜底
> （只有旧字段 `suggested_position_pct` 保留分数兜底，见上）。

> **可空字段用 `anyOf` 而不是 `"type": ["number", "null"]`。**
> 部分 OpenAI 兼容网关（oneapi → MiniMax 等）会拒绝联合 `type` 数组并返回
> HTTP 400；`anyOf` 语义相同且被广泛支持。

> **强制思考的模型**（MiniMax、DeepSeek-R1）会把思维链内联在 `content` 里。
> `llm/schema.py::strip_reasoning()` 会剥掉 `<think>...</think>`（含被截断的残块），
> `extract_json_object()` 再从剩下的内容里取出 JSON 对象（容忍代码围栏、前后废话、
> 字符串里的花括号）。

解析在 `TradingDecision.from_dict()` 里做**二次校验**（不信任 Schema 已被服务端执行）：

- `action` 大小写不敏感解析；未知动作 → `DecisionError`。
- `confidence` 必须是 `[0,100]` 内的数字（bool 不算数字）；`>1` 按百分比换算成分数
  （`45` → `0.45`）并记 WARNING。
- `position_percent` 必须是 `[0,100]` 内的数字且恒按百分比解释；旧字段
  `suggested_position_pct` 按旧契约读取（`≤1` 是分数、`>1` 是百分比）并记 WARNING。
- `stop_loss` / `take_profit` 为 `null` 或严格正数。
- `rationale` / `time_horizon` 必须是字符串。

**任何一条不满足 → 整个提议作废，降级为 HOLD。** 不做「尽力修复」。
唯一例外是两个单位字段：仓位与置信度用百分比回答时会被正确换算，不再被当成非法值丢弃。

---

## 4. 提示词

系统提示词（`llm/prompts.py::DEFAULT_SYSTEM_PROMPT`）逐条声明硬规则：

```
You are the trade analyst of a risk-controlled trading bot.
You never place, modify or cancel orders; deterministic risk code executes your proposals.
Always answer with a single JSON object that matches the trading_decision schema ... and nothing else.
BUY, SELL and CLOSE proposals require a stop_loss; HOLD and ADJUST_SL_TP do not.
ADJUST_SL_TP re-prices the protective levels of an OPEN position: write the new stop_loss and/or take_profit and leave a level you do not want to change at null (null means 'unchanged', never 'remove the protection'). The adjustment may only tighten the protection: never move the stop loss away from the price and never move the take profit further away.
position_percent is the size of the position as a PERCENTAGE of the bankroll: write 3 for three percent, never 0.03 for three percent; the allowed range is 0 to 100.
confidence is a FRACTION between 0 and 1: write 0.62 for 62 percent, never 62; the allowed range is 0 to 1.
Be conservative: keep position_percent small (1 to 5 percent is typical), never exceed the supplied risk limits, and do not invent data that is missing from the context.
When the signal is weak or the data is ambiguous, return HOLD with low confidence.
Do not include markdown fences, comments or extra keys.
```

用户消息由 `build_messages()` 装配：

```
Symbol: BTCUSDT
Market context:
{"symbol":"BTCUSDT","price":"104231.5","bid":"104230.1","ask":"104232.9","spread_pct":0.0000268,...}
```

上下文装配规则：

| 规则 | 值 | 目的 |
| --- | --- | --- |
| 白名单键 | `symbol / price / bid / ask / spread_pct / indicators / position / portfolio / candles / news / recent_decisions` | 不把无关字段喂给模型 |
| K 线上限 | `MAX_CANDLES = 20` | 控制 token 与注意力 |
| 新闻上限 | `MAX_NEWS = 10` | 同上 |
| 价格渲染 | 价格类键转成字符串 | 避免浮点精度在模型侧丢失 |

自定义提示词可以通过 `grok.system_prompt` 覆盖，但**必须保留**「不下单 / 只输出 JSON /
方向性动作必须带止损」这三条语义约束，否则模型可能开始尝试执行动作。

---

## 5. 只读工具

模型可以调用工具，但工具集是**只读白名单**（`llm/tools.py`）：

| 工具 | 参数 | 作用 |
| --- | --- | --- |
| `get_market_snapshot` | `symbol` | 最新价、买一、卖一、价差 |
| `get_order_book` | `symbol`, `depth` | 当前盘口档位 |
| `get_candles` | `symbol`, `interval`, `limit` | 近期 OHLCV |
| `get_position` | `symbol` | 当前持仓 |
| `get_portfolio` | — | 权益、现金、总敞口 |
| `get_recent_decisions` | `symbol`, `limit` | 最近的交易提议 |
| `get_news` | `symbol`, `limit` | 相关新闻 |

### 写操作拦截

```python
WRITE_TOOL_NAMES = {"place_order", "create_order", "cancel_order",
                    "set_leverage", "transfer", "withdraw"}
WRITE_TOOL_PREFIXES = ("place", "create", "cancel", "transfer", "withdraw", "set_leverage")
```

两道防线：

1. `ensure_read_only(tools)`——应用构造时调用，命中任何写工具直接
   `ValueError: write tools are not allowed for the model: ...`，**启动失败**。
2. `ToolRegistry.register()`——注册 handler 时再查一次，写工具无法注册。

`ToolRegistry.call()` 永不抛异常：未知工具或 handler 失败都返回
`{"error": "..."}` 的 JSON，让模型自己看到这个错误而不是让整个循环崩掉。

### 服务端搜索

`grok.enable_live_search = true` 时，请求里会追加服务端工具 `{"type": "web_search"}`，
让 Grok 直接检索实时信息。默认关闭——它会显著增加延迟与 token 消耗，
且把外部不可控内容带进决策上下文。

### 对话缓存

xAI 支持 `conversation_id`（以及 `x-grok-conv-id` 请求头）做会话缓存。
配置 `grok.conversation_id` 即可启用连续对话；留空则每次请求相互独立（默认，更可复现）。

---

## 6. 超时与降级

**唯一允许的模型失败模式是降级，不是崩溃。**

```
DecisionEngine._call()
 └─ ThreadPoolExecutor(max_workers=1).submit(client.decide)
      └─ future.result(timeout=grok.decision_timeout_s)
           ├─ 正常返回 → 解析 → 筛查
           └─ FutureTimeout → cancel() → DecisionResult(decision=None, degraded=True,
                                                       error="decision timeout after 120s …")
```

> 超时那一行先记的是**占位原因**（只说「不再等了」，不说「为什么」），
> 后台调用结束后会把真实原因替换掉——见本节末尾。

**两层超时**：决策层等的是 `grok.decision_timeout_s`（一次决策，含全部 HTTP 重试），
HTTP 层等的是 `grok.timeout_s`（单次请求）。决策超时必须覆盖重试预算，否则会把
本可成功的重试连同它的 token 一起丢掉——详见
[`CONFIGURATION.md` §9「两层超时」](CONFIGURATION.md#9-grok--模型)。

`GrokClient.decide()` 内部把下列错误全部转成降级结果（`decision=None`）：

| 失败 | 降级原因 `error` |
| --- | --- |
| 缺少 API key | `AuthError` 文案 |
| token 预算耗尽 | `token budget exhausted` |
| HTTP 错误 | API 错误信息 |
| 网络/传输异常 | `TransportError` |
| JSON 非法 / Schema 不符 | 解析错误信息 |
| 响应缺少 `choices` | 解析错误信息 |

**降级 = HOLD = 不下单**，主循环继续跑，下一轮照常重试。
模型不可用时，机器人不会停止交易循环，也不会做出任何未经校验的动作。

> 硬超时用的是独立线程，而不是 `requests` 的 socket 超时。
> 这样即使底层 socket 卡死，上层也能在 `decision_timeout_s` 后立刻放弃这一轮。

**降级原因会被记录下来**：降级时 `outcome.error` 写入 `decisions.error` 列（新建库即带该列，
旧库启动时自动 `ALTER TABLE` 补上），看板在卡片里直接显示「降级原因」。此前该列不存在，
降级行只有 `action=DEGRADED`，只能靠翻日志才知道到底是超时、限流还是 Schema 不符。

**被放弃的那次调用不会白烧 token**：决策层超时后，模型调用**仍在后台继续**（HTTP 重试可能
仍然成功）。它结束时会把真实消耗的 `prompt_tokens` / `completion_tokens` 回写到那一行
`decisions`，看板的「Token 合计」因此不再低估。

回写原因时有一条**信息量优先**规则（`errors.merge_reason`）：

| 已记录的原因 | 新学到的原因 | 结果 |
| --- | --- | --- |
| 空 | 任意 | 用新原因 |
| 占位原因（`decision timeout after …`） | 具体原因（`HTTP 429 …`） | **用具体原因**（占位永远让位） |
| 具体原因 | 占位原因 | 保留具体原因 |
| 具体原因 | 含糊原因（`late model call failed: …`） | 保留具体原因 |
| 具体原因 | 更长的具体原因 | 用更长的那个 |

因此超时那一行最终显示的是**真实失败原因**，而不是笼统的「超时了」。

---

## 7. Token 用量与预算

`GrokClient` 维护累计统计：

```
requests, prompt_tokens, completion_tokens, total_tokens, errors, budget_exhausted
```

- 响应里的 `usage.prompt_tokens` / `usage.completion_tokens` 直接累加。
- **一次决策的用量 = 所有轮次之和。** `run_tool_loop()` 会把首轮与每一次工具往返的
  token 累加后再返回，因此 `decisions` 表里记录的 `prompt_tokens` 与
  `GrokClient.stats` 的累计口径一致（修复前只记了最后一轮，看起来只有几十 token）。
- **请求前**先用 `estimate_tokens()`（4 字符 ≈ 1 token 的粗估）估算 prompt 体量，
  若 `total_tokens + 估算 > grok.daily_token_budget` 则抛 `BudgetExceededError`，
  这一轮不发请求，直接降级 HOLD。
- `daily_token_budget <= 0` 表示不限制。
- `reset_daily_budget()` 用于跨日重置（按本地日期切分统计）。
- 剩余额度低于 20% 时 `app.py` 会打一条警告并发一次 `budget` 告警；
  额度耗尽后所有决策降级为 HOLD。

查看当前用量：

```bash
grokbot decide --symbol BTCUSDT
```

输出里会带上本次的 `prompt_tokens` / `completion_tokens` 与累计统计。
运行结束后 `paper` / `live` 的状态 JSON 里还有 `llm_token_budget` 与
`llm_tokens_remaining`，以及 `intel_enabled` / `intel_feeds`（后者为 `0` 表示
模型这一轮完全没拿到新闻与情绪）。

---

## 8. 确定性筛查：提议 → 信号

模型输出**还不是**可执行信号。`decision.py::screen_decision()` 逐条检查：

| # | 检查 | 不通过的后果 |
| --- | --- | --- |
| 1 | `decision.symbol` 与当前 symbol 一致（忽略大小写） | HOLD，`symbol mismatch: ...` |
| 2 | 动作不是 HOLD | HOLD，`model action HOLD` |
| 3 | `confidence >= risk.min_confidence`（默认 0.55） | HOLD，`confidence 0.42 below minimum 0.55` |
| 4 | 有可执行价格（买用 ask，卖用 bid） | HOLD，`no executable price ...` |
| 5 | `risk.require_stop_loss` 为真时必须带 `stop_loss` | HOLD，`proposal has no stop loss` |
| 6 | 止损在价格正确一侧（BUY: stop < price；SELL: stop > price） | HOLD，`stop loss ... is on the wrong side of price ...` |
| 7 | 止盈在价格正确一侧（BUY: tp > price；SELL: tp < price） | HOLD，`take profit ... is on the wrong side of price ...` |
| 8 | 仓位折算 | 通过 |

**仓位折算**（`size_weight`）：

```python
weight = clamp(position_percent / 100.0, 0.0, 1.0)
```

`position_percent` 是模型要求的**占总资金百分比**（Schema 描述、字段名与系统提示词
三处都写明），因此这里做**唯一一次**单位换算：模型说「用 10% 的资金」，
`position_percent = 10`，折算成 `weight = 0.10`。换算只发生在这一个地方，
审计库里存的也是百分比（`raw_response` 里是 `position_percent`）。

单市场上限 `max_position_per_market` **不再**折进这个数字，而是由风控网关作为独立硬限额
拦截（`risk.evaluate` 的 per-market headroom 检查）。模型说 50% 而上限是 25% 时，
下出来的订单会被 headroom 截到 25% —— 模型**永远无法**突破 `max_position_per_market`。

> 旧版本的审计行（`suggested_position_pct` = 分数）在回放时会被换算成百分比
> （`strategy/grok_strategy.py::_normalize_position`），所以回放出来的仓位与当时一致，
> 不会变成原来的百分之一。该换算与实时解析共用 `llm/schema.py::legacy_position_to_percent`，
> 同一个数值在两条路径上不会解释成差 100 倍的两种仓位。

通过后生成 `Signal`：

```python
Signal(action=..., token_id=symbol, price=..., confidence=...,
       size_weight=..., reason=rationale, strategy="grok",
       metadata={"rationale", "time_horizon", "position_percent", "stop_loss",
                 "take_profit", "model_action", "decision_id"})
```

`metadata` 里的 `stop_loss` / `take_profit` 会被 `app.py` 记为**保护价位**，
后续由 `_protective_exits()` 在命中时强制平仓（平仓价穿越价差）。

### 8.1 `ADJUST_SL_TP`：调整已有仓位的保护价位

`ADJUST_SL_TP` **不是订单**，它只重新定价一个**已开仓位**的保护价位
（止损 / 止盈）。它有独立的筛查分支（`decision.py::screen_adjustment()`），
不走上表的 BUY / SELL / CLOSE 流程：

| # | 检查 | 不通过的后果 |
| --- | --- | --- |
| 1 | 该 symbol **有持仓**（`snapshot.position.size != 0`） | HOLD，`no open position to adjust` |
| 2 | `confidence >= risk.min_confidence` | HOLD，`confidence ... below minimum ...` |
| 3 | 至少改一个价位（两个都是 `null` 等于什么都没提） | HOLD，`proposal changes no protective level` |
| 4 | 止损 / 止盈在价格**正确一侧**（多头：止损 < 价 < 止盈；空头相反） | HOLD，`... is on the wrong side of price ...` |
| 5 | 只能**收紧**：多头止损只能上移、止盈只能下移（空头相反）；与现值相等视为「没变」 | HOLD，`... would be loosened ...` / `... is unchanged at ...` |

**`null` = 保持不变，绝不是「取消保护」。** 该语义同时写在 Schema 描述、系统提示词
和本文档里，避免模型把 `null` 读成「把止损撤掉」。

现值来自快照里的 `protective` 字段（`MarketSnapshot.protective`）——
`app.py` 每轮从自己的保护价位簿 `self._protective` 注入，模型因此能看见
「当前止损在哪」，「调整」才有参照系。收紧判定与实盘、回放共用同一份代码
（`screen_decision`），因此实时与回放口径一致。

调整**不会下单**：

- `Action.ADJUST_SL_TP` **不在** `Signal.is_actionable` 里，因此永远不会进入
  交易所 / 风控下单路径；回测与回放把它当作 no-op。
- `execution/engine.py::execute()` 另有一道防御：即使有人硬把这条信号塞进来，
  也只返回 `ok=False, rule="not_an_order"`，绝不生成订单。
- 主循环在 `is_actionable` 判断**之前**拦截它，改为写回 `self._protective`
  （未提及的价位保持原值），并记一条 `protective_adjustment` 事件与一条通知。
  下一轮 `_protective_exits()` 就会用新的价位判断止盈止损。

审计库里 `action` 列记的是**模型原始动作**，所以 `ADJUST_SL_TP` 行表示
「模型提过这个提议」；真正的执行结果看同一条决策对应的日志与事件。

---

## 9. 触发门控：模型不是每个 tick 都被调用

`triggers.py::TriggerGate.should_evaluate(symbol, price, atr, news_keys, pnl_pct)`：

| 顺序 | 检查 | 配置 | 理由 |
| --- | --- | --- | --- |
| 1 | 每小时评测次数 | `triggers.max_evaluations_per_hour`（20） | 成本上限 |
| 2 | 去抖间隔 | `triggers.min_eval_interval_s`（60） | 避免同一行情反复问 |
| 3 | 定时 | `triggers.interval_s`（900） | 兜底心跳 |
| 4 | 价格异动 | `triggers.event_price_move_pct`（0.03） | 行情变了才值得想 |
| 5 | ATR 尖峰 | `triggers.event_atr_spike`（2.5） | 波动放大 |
| 6 | 新鲜新闻 | `triggers.event_news` | 事件驱动；**仅未评估过的新条目**（键 = 条目 URL，回落 `source|title`）才算 |
| 7 | 持仓 P&L | `triggers.position_pnl_threshold_pct`（0.02） | 持仓需要被管理 |

返回 `TriggerVerdict(triggered, reason, family)`，`reason` 说明为什么触发或为什么不触发，
会写进日志便于统计模型的实际使用效率。

**第 6 项的口径**：门控记住「每个 symbol 已经评估过的新闻键」，只有**没见过的键**才算
新鲜条目。条目只是还留在 `intel.lookback_minutes` 窗口里是不够的——那样 `news` 触发族
会恒为真，把 `triggers.interval_s` 架空成约 60 秒一次评估，并把
`max_evaluations_per_hour` 的预算吃满。评估结束后（`TriggerGate.mark_evaluated(symbol,
news_keys=...)`）该 symbol 快照里的新闻键被记入「已看过」集合，每个 symbol 最多记 500 条。

---

## 10. 单次调用看结果

```bash
grokbot decide --symbol BTCUSDT
```

会打印：模型原始提议、筛查结果（通过还是被哪条规则拒）、延迟、token 用量。
这是**唯一一条会消耗 token 但不下单**的路径——适合上线前核对模型行为。

**喂给模型的上下文是完整的**：当前盘口、K 线（默认 100 根，取最近 20 根进快照）、
由 K 线算出的技术指标、新闻与情绪摘要、当前持仓与权益。
输出里的 `context` 字段是这次上下文的体检表：

```json
"context": {"candles": 20, "indicators": ["sma_20", "rsi_14"], "news": 0, "sentiment": false}
```

`candles` 为 0 说明 K 线没接上，模型只能凭空作答（早期版本正是如此，
模型会回答「insufficient market data」）；`news` / `sentiment` 为空说明
`intel` 没开或没配 feed。

---

## 11. 已知限制

- **没有人工审批门控。** PRD 提到「人工确认后才下单」，当前未实现：
  模型提议直接进入风控网关。若要加，建议插在 `screen_decision()` 之后、
  `engine.execute()` 之前，写成一个可配置的等待环节。
- **没有 Discord 通道。** 当前支持飞书 / Telegram / Slack。
- **没有服务端 `x_search` 接入。** 只保留了 `web_search` 的开关位。
- **重放不消耗 token。** `grokbot replay` 用的是审计库里已记录的决策，
  想验证「如果当时模型答得不一样会怎样」需要重新调用模型，属于未实现的能力。
