# 测试与验证

> 本文档说明 `grokbot` 的测试套件、可复现仿真与验证边界。
> 相关：[`ARCHITECTURE.md`](ARCHITECTURE.md)、[`RISK_CONTROLS.md`](RISK_CONTROLS.md)。

---

## 0. 验证边界（先说清楚）

| 已验证 | 未验证 |
| --- | --- |
| 524 个单元测试全部通过 | **与 `api.x.ai` 官方端点的真实连通性**（当前走 OpenAI 兼容网关） |
| 4 个合成场景仿真可复现 | **真实交易所的成交、撤单、部分成交行为** |
| 相同种子产生逐字节一致的输出 | **`live` 端到端真实下单**（`paper` 已跑通，未真实下单） |
| 外部依赖路径由假 transport / 假 session 覆盖 | 真实 API key 下的模型输出质量 |
| CLI 各子命令的离线冒烟 | |
| **与 `api.binance.com` 的真实连通性**（`grokbot doctor`，直连） | |
| **经 OpenAI 兼容网关的真实模型调用**（`grokbot decide`） | |

测试套件本身**完全离线**：外部依赖路径都用假 transport / 假 session 覆盖，
仿真结果来自进程内生成的合成行情。

**联网部分单独验证**（不进入 CI）：在一台有连通性的主机上跑
`grokbot doctor`（行情可达性 + 配置 + 凭据）与 `grokbot decide`
（真实模型调用），再按 [`OPERATIONS.md`](OPERATIONS.md) 的上线检查清单
逐项核对数字。

---

## 1. 跑测试

```bash
python -m pytest -q
```

当前 **524 个用例**全部通过（约 9 秒）。

```
524 passed
```

> **不装包也能跑**：`pyproject.toml` 里 `pythonpath = ["src"]`，pytest 会自己把
> `src` 加进 `sys.path`，所以 `pip install -e .` 不是跑单测的前提。
> 需要 `pip install -e ".[dev]"` 的只有覆盖率（`pytest-cov`）与 `grokbot`
> 这个命令行入口。

单个文件 / 单个用例：

```bash
python -m pytest tests/test_risk.py -v
python -m pytest tests/test_guards.py::test_kill_switch_blocks_orders -v
```

带覆盖率：

```bash
python -m pytest --cov=grokbot --cov-report=term-missing
```

需要 `pip install -e ".[dev]"`（`dev` extra 只有 `pytest` 与 `pytest-cov`）。

---

## 2. 测试套件结构

| 文件 | 覆盖的东西 |
| --- | --- |
| `tests/test_config.py` | 配置加载、环境变量覆盖、非法配置被拒 |
| `tests/test_guards.py` | 守卫：kill switch、去重、价带、tick、数量 |
| `tests/test_risk.py` | 风控：定量、敞口、日亏/回撤熔断、频率限制 |
| `tests/test_engine.py` | 执行引擎 7 步安全链、重试、幂等 |
| `tests/test_paper_broker.py` | 纸面撮合：限价成交、部分成交 |
| `tests/test_decision.py` | 确定性筛查、硬超时降级、快照构建 |
| `tests/test_llm_schema.py` | JSON Schema、解析、非法输入被拒 |
| `tests/test_llm_grok.py` | xAI 客户端：请求构造、预算、错误降级 |
| `tests/test_llm_tools.py` | 只读工具白名单、`ensure_read_only` 拦截写工具 |
| `tests/test_triggers.py` | 触发门控：五类触发、去抖、限流 |
| `tests/test_killswitch.py` | 文件式 kill switch 读写与切换 |
| `tests/test_alerts.py` | 告警渲染、通道、dry-run |
| `tests/test_audit.py` | 审计库四张表的读写 |
| `tests/test_binance.py` | Binance 客户端签名、请求构造、错误处理 |
| `tests/test_app.py` | 主循环装配、step 顺序、doctor |
| `tests/test_cli.py` | CLI 子命令与退出码 |
| `tests/test_replay.py` | 决策回放与在线同源 |
| `tests/test_simulation.py` | 合成行情与回测指标 |
| `tests/test_strategy.py` | 策略注册表与信号 |
| `tests/test_features.py` | 技术指标数值 |
| `tests/test_intel.py` | RSS 解析、相关度、情绪打分 |
| `tests/test_http.py` | 限速、退避、熔断器 |
| `tests/test_marketdata.py` | 采集与陈旧数据检测 |
| `tests/test_monitoring.py` | 错误窗口 |
| `tests/test_regressions.py` | 28 条代码审查缺陷的回归用例（毛敞口、减仓放行、挂单不阻塞、冷却、预算重置等） |
| `tests/test_fix_intel_triggers.py` | 新闻代码归一、指标兜底、触发器价格基准 |
| `tests/test_fix_killswitch.py` | kill switch 失败即熔断、原子写 |
| `tests/test_fix_llm_http.py` | 凭据脱敏、熔断按 host、只读工具拦截、新闻去重、情绪摘要 |
| `tests/test_fix_monitoring_models.py` | 告警去重、持仓市值回退 |
| `tests/test_proxy_env.py` | `.env` 加载与优先级、代理解析、doctor 走代理、强制思考模型的 JSON 解析、网关兼容的 JSON Schema |
| `tests/test_fix_context_sizing.py` | CLI 决定路径带 candles/indicators/news/sentiment 上下文，情绪为空时返回空字典 |
| `tests/test_fix_position_percent.py` | 仓位字段的百分比契约（`3` = 3%）、旧字段名兼容、旧审计行回放保值 |
| `tests/test_fix_confidence_percent.py` | 置信度的百分比容忍（`45` → `0.45`）、越界拒绝、审计回放保值 |
| `tests/test_fix_min_order_notional.py` | 名义金额口径的下限（配置值与交易所值取更严者）、减仓/平仓豁免本地开仓下限、交易所下限对减仓仍然生效 |
| `tests/test_fix_news_rate_limit.py` | 新闻触发只看新条目（旧条目不再重复触发、陈旧摘要不再饿死 timer、已看条目上限 500、新闻键构造）、HTTP 429 不重试且按主机冷却（冷却期不发请求、只影响该主机、成功清零、连续 429 翻倍、`Retry-After` 生效、冷却参数来自配置） |
| `tests/test_fix_intel_timeout.py` | 新闻抓取的超时/重试/并发（出厂不重试：卡住的源只付一次超时；重试开启时超时重试一次后放弃、429 不重试、四个源并发只付一个超时、并发结果与串行一致、单个源失败不带崩整批、一个会话被多线程共用时计数不丢） |
| `tests/test_fix_adjust_sl_tp.py` | `ADJUST_SL_TP` 的映射与筛查（有持仓才可调、只能在正确一侧、只能收紧、`null` = 保持不变、不是订单因而 `is_actionable` 为假、执行引擎拒绝、主循环写回保护价位且未提及的价位保持原值、空仓不生效、上下文里带当前保护位） |
| `tests/test_fix_degraded_reporting.py` | 降级的可观测性（决策超时与 HTTP 重试预算分层：预算推导、显式超时、显式值小于 HTTP 预算即 `ConfigError`、引擎优先用决策超时；`decisions.error` 落库与旧库 `ALTER TABLE` 迁移；超时后晚到的调用经 `usage_sink` 回写真实 token 与更具体的原因，占位原因让位给具体原因、含糊原因不覆盖具体原因；看板 payload 带 `error`；前端文案区分 HOLD 与 DEGRADED） |
| `tests/test_fix_protective_audit.py` | 保护性平仓的审计（止损 / 止盈 / 组合级止损都写进 `orders` 表，`strategy` 区分 `protective` 与 `risk_stop`、`reason` 记录触发的价位，被风控挡下的平仓留痕为 `BLOCKED`；模型单记 `strategy=grok`；看板画出离场点；由成交流水推导的持仓不再保留已平仓位；旧库 `ALTER TABLE` 迁移不丢行） |
| `tests/test_layering.py` | 分层规则（AST 解析包内导入逐条对照层表：无向上导入、层表与真实模块双向对齐、相对导入解析正确、包 `__init__` 聚合边不误判、策略层不得依赖决策运行时、公开 API 与策略注册名不变、架构文档不与层表漂移） |

### 关键测试点

**风控是 fail-closed 的**：

- 日亏超过 `max_daily_loss` → 抛 `RiskViolation`，规则名 `max_daily_loss`。
- 回撤超过 `max_drawdown` → 拒绝。
- 总敞口、单市场上限、频率限制同理。
- 数量永远被量化到 `size_quantum` 的整数倍（向下取整，不会超出上限）。

**守卫顺序固定**：`kill_switch → open_orders → duplicate → price_bounds → size`。
`kill_switch` 排在最前，保证停止状态下不会有任何订单漏出去。

**模型层永不抛错**：`test_llm_grok.py` 覆盖了鉴权失败、HTTP 错误、
非法 JSON、预算耗尽四种降级路径，全部返回 `degraded=True` 且 `decision=None`。

**只读约束**：`test_llm_tools.py` 断言 `place_order` / `cancel_order` /
`transfer` 等写工具既不能注册、也不能通过 `ensure_read_only`。

**回放与在线同源**：`test_replay.py` 断言回放走的是与在线相同的
`screen_decision()` 与 `risk → engine` 链路。

---

## 3. 可复现仿真

```bash
grokbot simulate --scenario calm --seed 42 --steps 400
```

四个场景：

| 场景 | 含义 |
| --- | --- |
| `calm` | 低波动、正常流动性 |
| `volatile` | 高波动 |
| `illiquid` | 稀薄盘口 |
| `stressed` | 高波动 + 拒单率 + 部分成交 |

参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--scenario` | `calm` | 场景名，或 `custom` |
| `--seed` | `42` | 随机种子 |
| `--steps` | `500` | 迭代步数 |
| `--strategy` | `order_book_imbalance` | 策略（默认用确定性策略做基线） |
| `--params` | `""` | 策略参数 JSON |
| `--rejection-rate` | `0.0` | 模拟拒单率 |
| `--fill-ratio` | `1.0` | 模拟成交比例 |
| `--out` | — | 把结果 JSON 写到文件 |

输出是 JSON，包含 `metrics`（总收益率、最大回撤、Sharpe、Sortino、胜率、
交易数）与 `risk_blocks`（被风控拒绝的次数）。

### 确定性

**相同种子 → 逐字节一致的输出。** 所有随机性（合成行情、延迟模型、成交比例）
都被种子固定。`scripts/verify.py` 会把同一仿真跑两遍并比对 SHA-256。

> **确定性是「同一解释器版本内」的承诺。** 输出的 SHA-256 会随 Python 版本
> 变化（3.12 改了 `float` 的 `repr`，同一组数值的 JSON 文本就不同），所以
> 不同 Python 版本之间的哈希不能直接 diff。跨版本请比对 `metrics` 与
> `risk_blocks` 的数值，它们是一致的：
>
> | 解释器 | 仿真输出 SHA-256 前缀 |
> | --- | --- |
> | CPython 3.12.13 | `03a00ce0fca54d71` |
> | CPython 3.11.15 | `0c6df5c0cbb9f7b8`（当前代码实测） |

---

## 4. 决策回放

```bash
grokbot replay --decisions decisions.json --db data/marketdata.sqlite --symbol BTCUSDT
```

回放**审计库里已记录的模型决策**：

- **不消耗 token**，不调用模型。
- 走的是与实盘完全相同的筛查 + 风控 + 执行链路（`screen_decision()` 是共用的模块级函数）。
- 结果里附带 `replayed` / `consumed` / `remaining_decisions`，方便确认消费进度。

这是回答「当时那次决策如果按现在的风控参数跑会怎样」的工具。

---

## 5. 完整验证脚本

```bash
python scripts/verify.py
```

它做三件事：

1. **跑全量测试**（pytest，带一个自定义 collector 收集每个用例的结果）。
2. **跑 4 个场景的仿真**：

   | 场景 | 种子 | 步数 | 拒单率 | 成交比例 |
   | --- | --- | --- | --- | --- |
   | `calm` | 42 | 400 | 0.0 | 1.0 |
   | `volatile` | 13 | 400 | 0.0 | 1.0 |
   | `illiquid` | 7 | 400 | 0.0 | 1.0 |
   | `stressed` | 99 | 400 | 0.25 | 0.6 |

3. **确定性检查**：同一仿真跑两遍，比对输出是否完全一致。

产物：

| 文件 | 内容 |
| --- | --- |
| `artifacts/test_report.md` | 人读的报告（测试统计、按文件分组、仿真表、确定性结论、环境约束） |
| `artifacts/test_results.json` | 机器读的完整结果（含每个用例的 nodeid、耗时、结果） |

`verify.py` 的退出码：全部测试通过 + 所有仿真退出码为 0 + 确定性检查通过 → `0`，否则 `1`。

> `verify.py` 会把 `src` 注入到子进程的 `PYTHONPATH` 里，所以即使没有
> `pip install -e .`，仿真子进程也能 `import grokbot`。

只跑仿真、不跑测试：

```bash
python scripts/verify.py --skip-tests
```

指定输出目录：

```bash
python scripts/verify.py --out artifacts
```

---

## 6. CLI 冒烟（离线）

```bash
grokbot doctor --offline
grokbot simulate --scenario calm --steps 30 --seed 7
grokbot kill-switch status
grokbot decisions --limit 5
```

> **相对路径**：`config/config.yaml`、`data/`、`logs/` 都相对于**当前工作目录**。
> 请在仓库根目录执行，或用 `--config` 指向绝对路径。

---

## 7. 如何新增测试

1. 在 `tests/` 下新建 `test_<模块>.py`。
2. 外部依赖（HTTP、交易所、模型）一律用**假 transport / 假 session**，
   不要写真实网络请求的测试。
3. 时间相关逻辑注入可控的 `clock`，不要用 `time.sleep`。
4. 随机逻辑固定种子。
5. 跑 `python -m pytest -q` 确认全绿。

**约定**：这个项目**不**需要像某些 JS 项目那样登记 MANIFEST——
pytest 会自动发现 `tests/test_*.py`。

---

## 8. 覆盖范围

### 已覆盖

- 风控两层（组合级 + 订单级）的每一条限额与拒绝路径
- 执行引擎的 7 步安全链、重试与幂等
- 模型的四类降级路径、Schema 校验、只读工具约束
- 触发门控的五类触发、去抖、限流
- **新闻触发只看新条目**：同一条目不二次触发、新条目触发、按 symbol 分别记忆、
  已看集合上限 500、陈旧摘要下 timer 不被饿死
- **HTTP 429 冷却**：429 不进通用重试、只发一个请求、冷却期本地拒发、
  冷却只影响该 host、成功清零、连续 429 翻倍、冷却过期、`Retry-After` 生效
- **新闻刷新周期由配置控制**：默认 300 秒、配置项生效、非正数被拒绝、出厂配置已放缓
- 审计库读写、告警渲染与 dry-run、kill switch
- 合成行情、回测指标、决策回放
- CLI 各子命令与退出码

### 未覆盖（重要）

| 缺口 | 影响 |
| --- | --- |
| 真实 xAI / Binance 连通性 | `api.binance.com` 与 OpenAI 兼容网关已实测可达；官方 `api.x.ai` 端点未使用，无法证明其鉴权与限流行为 |
| `paper` / `live` 端到端 | `paper` 已跑通（实时行情 + 真实模型调用）；**未真实下单**，无法证明成交、撤单、部分成交在交易所侧的行为正确 |
| 模型输出质量 | 单测只验证「格式对不对」，不验证「判断好不好」 |
| 人工审批门控 | 未实现，无从测起 |
| 撤单重挂（reprice） | 未实现 |
| 对账（reconciliation） | 未实现 |
| 交易所维护/限频的真实行为 | 熔断器只在假 session 上验证过 |

---

## 9. 复现本文档里的数字

```bash
python -m pytest -q
python scripts/verify.py
```

在 Windows 10 上的记录：

| 解释器 | 结果 |
| --- | --- |
| CPython 3.11.15（本轮实测） | **524 passed**，`scripts/verify.py` 退出码 `0`，仿真输出 SHA-256 前缀 `0c6df5c0cbb9f7b8` |
| CPython 3.12.13（上一轮基线，未在本轮重跑） | **363 passed**，`scripts/verify.py` 退出码 `0`，仿真输出 SHA-256 前缀 `03a00ce0fca54d71` |

两个版本的 `metrics` 与 `risk_blocks` 数值完全一致（见第 3 节的说明）。
`artifacts/test_report.md` 里记录了每次运行的环境、Python 版本、
仿真指标与确定性校验的 SHA-256 前缀，方便第三方 diff。
