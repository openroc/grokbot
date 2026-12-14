# 本地 Web 看板

grokbot 自带一个**只读**的本地网页，用于实时查看：

1. **当前持仓标的的 K 线**（实时行情，Canvas 手绘，无第三方图表库）
2. **买卖点**（只标记真实成交过的订单）
3. **与模型交互的对话内容**（真实的 prompt 与模型回复，不是摘要）

看板不含任何外部依赖：HTTP 服务用 Python 标准库的 `http.server`，
前端是单个 HTML 文件加原生 JavaScript。

---

## 1. 两种运行方式

| 方式 | 命令 | 持仓口径 | 适用场景 |
| --- | --- | --- | --- |
| 跟随机器人 | `grokbot paper --web` / `grokbot live --web` | **实时**（直接读进程内的 `TradingApp.portfolio.positions`） | 边跑边看 |
| 独立查看 | `grokbot web` | **由成交流水推导**（从审计库的成交记录反推） | 机器人没在跑时回看历史 |

页面表头会用徽标区分这两种口径：

- `持仓：实时` —— 绿色，表示读的是运行中实例的真实持仓
- `持仓：由成交流水推导` —— 黄色，表示持仓是从成交记录反推出来的

> 独立模式下**没有净值、没有可用资金**（显示 `–`），因为审计库不记录这两项。

表头指标：净值 / 可用 / 持仓 / 决策 / **订单** / 运行。
`订单` 统计的是**提交或落库的订单条数**（含未成交的挂单），
真正动过仓位的成交数量看图表下方的 `成交点 N（买 x / 卖 y）`。

---

## 2. 启动

### 跟随机器人

```powershell
grokbot paper --web              # 纸面交易 + 看板
grokbot paper --web --duration 600
grokbot live --web --yes         # 实盘 + 看板（仍需 --yes 确认）
```

也可以在配置里长期打开（见 `config/config.yaml` 的 `web:` 段）：

```yaml
web:
  enabled: true
  host: "127.0.0.1"
  port: 8787
```

### 独立查看

```powershell
grokbot web                              # 默认 127.0.0.1:8787
grokbot web --port 9000
grokbot web --duration 60                # 60 秒后自动退出（0 = 一直运行到 Ctrl+C）
```

启动后终端会打印地址：

```
grokbot dashboard: http://127.0.0.1:8787/  (Ctrl+C to stop)
```

### 从空白会话开始（`--new`）

看板里的对话和成交点是审计库里**累计**的记录，不加 `--new` 时新一次运行
仍会看到上一轮的内容。加上 `--new` 就会先归档、再清空：

```powershell
grokbot paper --web --new     # 归档上一场会话，然后跑机器人 + 看板
grokbot web --new             # 归档上一场会话，然后开一个空看板
```

* 归档文件：`data/archive/audit-<YYYYmmdd-HHMMSS>.sqlite`，是独立可打开的 SQLite 副本；
* 顺序：先写归档 → 逐表核对行数 → 核对一致后才清空在线库（失败时在线库不动）；
* 清空范围：`decisions`、`model_messages`、`risk_evaluations`、`orders`、`system_events`；
* 占用保护：审计库仍被另一个 grokbot 进程打开时直接报错拒绝（退出码 1），请先停掉旧实例；
  只开着独立看板（`grokbot web`）时同样会被拒绝，因为看板也一直打开着这个库。

归档目录默认在审计库同级（`data/archive/`），可用
`grokbot.archive.archive_audit_database(path, archive_dir=...)` 换位置。

---

## 3. 页面构成

```
┌──────────────────────────────────────────────┬─────────────────────┐
│ 模式 paper │ 运行中的实例 │ 持仓：实时 │ ● 已连接 │ 净值 可用 持仓 … │
├──────────────────────────────────────────────┤  与模型的对话       │
│ [BTCUSDT 0.5] [ETHUSDT]                     │  ┌────────────────┐ │
│                                              │  │ 12:03:11 BUY   │ │
│              K 线 + 成交量                    │  │ system         │ │
│         ▲ 买入点      ▼ 卖出点                │  │ user           │ │
│                                              │  │ assistant      │ │
│  ─ ─ ─ ─ ─ 最新价 ─ ─ ─ ─ ─ ─                │  │ 风控通过/拒绝   │ │
├──────────────────────────────────────────────┤  └────────────────┘ │
│ 涨 跌 最新 104.00 成交点 3（买 2 / 卖 1）      │                     │
└──────────────────────────────────────────────┴─────────────────────┘
```

- **左上**：图表。鼠标移动显示十字光标与当根 K 线的开高低收/成交量。
- **顶部标签页**：每个标的一个标签；有持仓的标的后面带持仓数量。
  标的列表来自「持仓 ∪ 配置的交易标的」。
- **右上**：与模型的对话。每一张卡片是一次决策。
  标题栏下方有一条 **Token 合计** 统计：`Token 合计 1.11M tok · 提示 1.05M / 生成 68.5K · 106 次决策 · 当前标的 BTCUSDT`。
  这条统计的**口径是「该范围内全部决策记录」**，不是面板里显示的那几十条卡片——
  列表受 `max_decisions` 限制，token 用量是累计值；鼠标悬停可看到同样的口径说明。
  数字过大时自动缩写为 **K / M / B**（1,113,892 → `1.11M`），小于 1000 的值保留完整数字；
  悬停提示里始终是**精确值**（`合计 1,113,892 tok = 提示 1,045,395 + 生成 68,497`）。
  卡片**默认折叠**，只显示标题行（时间 / 标的 / 动作 / 置信度 / 模型与耗时 / 消息条数）；
  **点击标题行展开**完整内容：system / user / assistant 的原文、风控裁决和该次决策产生的成交。
  标题行可以用 Tab 聚焦，回车或空格展开/收起。
  展开状态按 `decision_id` 记住，轮询刷新（每 3 秒重建列表）后仍然保持展开，
  对话列的滚动位置也会在刷新后保留。
- 页面默认每 `web.refresh_interval_s` 秒轮询一次。
- **滚动条**：右侧对话列（`.feed`）和卡片里的消息正文（`.msg pre`）可以滚动，
  但不显示垂直滚动条——这一列很窄，滚动条会占掉正文的宽度。
  实现上是 `scrollbar-width: none` / `-ms-overflow-style: none` 配
  `::-webkit-scrollbar { width: 0 }`（只设 `width`，不设 `height`）：
  Chromium/Edge 下只隐藏垂直条、水平条仍会显示；
  Firefox 的 `scrollbar-width: none` 会同时隐藏两个方向的滚动条。

---

## 4. 数据来源与口径

| 展示项 | 来源 | 口径 |
| --- | --- | --- |
| K 线 | `BinanceClient.get_klines` | 走 `network.proxy`；结果缓存 `web.cache_ttl_s` 秒 |
| 买卖点 | 审计库 `orders` 表 | **只取 `filled_qty > 0` 且方向为 BUY/SELL** 的记录 |
| 持仓（跟随模式） | 进程内 `TradingApp.portfolio.positions` | 真实持仓，带止损/止盈 |
| 持仓（独立模式） | 审计库 `orders` 表 | 由成交流水推导 |
| 对话 | 审计库 `model_messages` 表 | 真实的 system/user/assistant 原文 |
| 决策字段 | 审计库 `decisions.raw_response` | 模型的结构化提案 |
| 上下文摘要 | 审计库 `decisions.input_summary` | 仅当该决策没有原始对话时作为兜底展示 |
| Token 合计 | 审计库 `decisions` 表 | `SUM(prompt_tokens)` / `SUM(completion_tokens)`，**覆盖该范围内全部决策**（不受面板条数限制） |

### 为什么买卖点只标记真实成交

`orders` 表里也有被风控拒绝、超时未成交、只部分成交的记录。
只有 `filled_qty > 0` 的记录真正动过仓位，把没成交的订单画到 K 线上
会让人误判交易点。因此看板只画真实成交。

### 窗口外的成交为什么不画

图表只覆盖最近若干根 K 线，几周前的一笔成交在这张图里**没有对应的 K 线**。
把它钉到最新的一根 K 线上，会让人以为成交发生在当下 —— 这是一个错误的时间。

因此：

- **页面把自己实际渲染的那批 K 线的窗口**（`window_start` / `window_end`，毫秒）
  作为查询参数传给 `/api/markers`，服务端按这个窗口过滤，
  返回 `markers`（窗口内）、`total`（成交总数）和 `outside`（窗口外数量）；
- 页面不传窗口参数时，服务端退回到用自己的 `interval` + `candle_limit` 取窗口；
- 前端把落在**最后一根已开盘 K 线**上的成交画在那根线上
  （最新一根 K 线还在成型，成交不会因此消失）；
- 图例会显示「窗口外 N 个未画」，说明这些成交存在但没有画出来。

> 为什么由页面传窗口：15 分钟 K 线窗口会随着新 K 线成型而滑动。
> 如果页面和服务端各取各的时间窗，两边的计数会对不上（图例说 3 个成交、图上只有 1 个点）。
> 由页面下发窗口，图与点必然同源。

### K 线的缓存与并发请求

页面每几秒刷新一次：先取 K 线，再带着**这批 K 线的窗口**取买卖点，
最后取对话。`CandleProvider` 带一个短 TTL 缓存，
并用一把取数锁做 **single-flight**：同一批请求只会有一次真正打到 Binance，
其余直接命中缓存，不会因为并发把交易所请求翻倍。

### 历史数据没有对话怎么办

`model_messages` 表是随本功能新增的。**升级前产生的决策**没有原始对话，
这些卡片会退化为展示 `input_summary`（上下文摘要），并在页面上标注为
「上下文摘要」。升级后产生的决策显示完整原文。

### 对话面板的阅读位置

「与模型的对话」面板每几秒就会被整体重建一次（新的决策插到最前面），
重建本身不能把读者正在看的内容顶走，所以位置**由脚本显式接管**：

- 不用裸的 `scrollTop` 记位置，而是记**锚点卡片**（视口顶部那张卡的
  `data-key`）加上它到面板顶部的距离。新决策前插会让所有卡片整体下移，
  只有锚点能保证「同一段文字还在原来那个位置」。
- 浏览器原生的 scroll anchoring 关闭（`overflow-anchor: none`），
  避免浏览器和脚本各挪一次。
- 重建后恢复焦点时用 `focus({ preventScroll: true })`；普通 `focus()`
  会把卡片头滚进视野，那正是「点开卡片后面板自己跳走」的根因。
- 点击卡片头时在 `mousedown` 阶段记下位置并抑制原生聚焦，展开/收起
  不会让面板跳一下。

---

## 5. HTTP 接口

全部只读，`POST` 一律返回 `405`。

| 路由 | 参数 | 返回 |
| --- | --- | --- |
| `GET /` | — | 页面 HTML |
| `GET /api/status` | — | 模式、数据来源、净值/资金、持仓、计数器 |
| `GET /api/candles` | `symbol`（必填）、`interval`、`limit` | `{"symbol","interval","candles":[…]}` |
| `GET /api/markers` | `symbol`（必填）、`limit`、`interval`、`candle_limit`、`window_start`、`window_end` | `{"symbol","markers":[…],"total":N,"outside":N}` |
| `GET /api/conversations` | `symbol`、`limit` | `{"decisions":[…],"token_totals":{"scope","symbol","decisions","prompt_tokens","completion_tokens","total_tokens"}}` |
| `GET /api/events` | `limit` | `{"events":[…]}` |
| `GET /api/config` | — | 刷新间隔、K 线周期、根数、决策条数 |

错误约定：

| 情况 | 状态码 | 说明 |
| --- | --- | --- |
| 未知路由 | `404` | `{"error": "unknown route: /api/nope"}` |
| 缺少 `symbol` | `400` | |
| `symbol` 非法 | `400` | 只允许字母和数字 |
| `limit` 不是整数或 ≤ 0 | `400` | 不再静默回退，避免藏起坏掉的脚本 |
| `interval` 不在支持列表 | `400` | |
| `window_start` / `window_end` 只给一个 | `400` | 两个参数必须同时出现 |
| `window_start` / `window_end` 不是非负整数，或 `start > end` | `400` | 窗口按毫秒计 |
| 任何未预期异常 | `500` | 记录到日志，页面显示错误条 |

---

## 6. 安全边界

- **默认只绑定 `127.0.0.1`**，数据留在本机。
- 改成非回环地址（如 `0.0.0.0`）时，日志里会打一条
  `the dashboard binds to ...: the audit data is reachable from the network` 警告。
- 服务**只读**：没有任何会改变交易状态或审计库的接口。
- 审计库里含模型输入、模型回复、成交价与数量，不适合暴露到公网。

---

## 7. 生命周期

- 跟随模式：看板线程在 `TradingApp.shutdown()` 里**先于审计库关闭**停止 ——
  否则关闭过程中的请求会打到已关闭的数据库上。
- 独立模式：`Ctrl+C` 或 `--duration` 到期后停止服务、关闭 HTTP 会话和审计库。

---

## 8. 常见问题

**页面显示「暂无 K 线数据」**
Binance 不可达。本机直连 `api.binance.com` 会 SSL 失败，需要在
`.env` 里配置 `GROKBOT_PROXY=socks5://127.0.0.1:1080`。

**买卖点一个都没有**
说明审计库里还没有成交记录。本项目在纸面模式下也记录成交，
若仍为空，看 `logs/grokbot.log` 里的 `orders=` 计数和风控拒绝原因
（常见于 `min_confidence` 未达标）。

**对话面板只有「上下文摘要」**
该决策是升级前产生的，没有原始对话。见第 4 节。

**端口被占用**
`grokbot web --port 9000`，或改 `config/config.yaml` 的 `web.port`。

---

## 9. 实测记录（2026-12-14）

- `scripts/verify.py`：退出码 0，`tests: 582 passed, 0 failed, 0 errors, 0 skipped`。
- 独立模式（`grokbot web`，真实 Binance 15m K 线，200 根）：
  `/api/markers?symbol=BTCUSDT&window_start=…&window_end=…` → `total=3`、`outside=2`、
  窗口内 1 个买点（`t=1797209130`）。
- 画布绘制路径级复验（记录 `CanvasRenderingContext2D.fill` 的路径顶点）：
  7 秒内 3 次重绘，每次**恰好 1 个**三角路径，
  顶点 `x=669.9975` —— 与 `xOf(198)`（成交时已开盘的最后一根 K 线）逐像素吻合，
  `y=282.95..291.95`（买点，位于该根 K 线下沿下方 10 px）。
  窗口外的 2 个成交**没有出现在任何绘制路径里**（不画、不错钉）。
- 图例与接口计数一致：「成交点 1（买 1 / 卖 0）」「窗口外 2 个未画」。
- **买卖两个方向**（临时审计库播种「窗口内已成交 BUY + 窗口内已成交 SELL」）：
  图例「成交点 2（买 1 / 卖 1）」；绘制路径级复验同时抓到
  买点三角 `#26a69a`（`y=517.3..526.3`，K 线下沿下方）与
  卖点三角 `#ef5350`（`y=394.9..403.9`，K 线上沿上方），
  两点横坐标同为 `722.6` = `xOf(198)`（成交当时已开盘的那根 K 线），
  而最新一根（仍在成型）K 线是 199 —— 成交没有落到未来，也没有被丢弃。
- **运行中机器的持仓口径**：用真实应用（`build_app`）启动看板并把一笔成交后的
  持仓放进 `portfolio`，`/api/status` 返回 `source=app`、`positions_source=live`、
  `symbol=BTCUSDT`、`derived=false` —— 页面显示的是机器自己的持仓，不是订单流水推导。
- **Token 合计**（真实审计库，页面 + 接口双向核对）：
  `/api/conversations?symbol=BTCUSDT` → `token_totals` =
  `{"scope":"symbol","decisions":106,"prompt_tokens":1045395,"completion_tokens":68497,"total_tokens":1113892}`，
  页面对应显示 `Token 合计 1.11M tok · 提示 1.05M / 生成 68.5K · 106 次决策 · 当前标的 BTCUSDT`，
  悬停提示为 `合计 1,113,892 tok = 提示 1,045,395 + 生成 68,497，106 次决策`（精确值）。
  面板只渲染 50 张卡片（`显示 50 条记录`），但合计覆盖全部 106 次决策 —— 列表受限、累计不限。
  切到 ETHUSDT 后合计随之切换为 `582K tok / 72 次决策`（精确 581,966 tok），轮询刷新后保持不变。
  空审计库时显示 `Token 合计 0 tok · 提示 0 / 生成 0 · 0 次决策`，不报错（本轮已在浏览器复核）。
- **K / M / B 缩写**：卡片标题行里的单次 token 用量（如 `4.16K+221 tok`）与合计条用同一套缩写；
  换算在页面内的 `compact()` 里做，取值 `1000 → 1K`、`1500 → 1.5K`、`999999 → 1M`、
  `1045395 → 1.05M`、`1680973 → 1.68M`、`2500000000 → 2.5B`、`1234567890123 → 1.23T`，
  小于 1000 的值保持完整数字（如 `999`）。这套换算由一条 pytest 用例**直接执行页面里的
  `compact()`** 来守护（用 node 运行，node 缺失时跳过该用例）。
- **对话面板的阅读位置**（浏览器实测，修复前后对比）：
  - 修复前复现：点开卡片头后把 `scrollTop` 设为 400，等一次轮询（4s）后
    `scrollTop` **变回 0**，`document.activeElement` 始终是 `card-head`
    —— 根因是 `restoreFocus()` 里的 `head.focus()` 把卡片头滚进了视野。
  - 修复后：`scrollTop=400`、锚点卡 `d03b99…`（偏移 -390）；4.5s（跨过一次以上轮询）后
    `scrollTop` 仍为 400，锚点 key 与偏移**逐项一致**（同一段文字还在原处）。
  - 点击视口中部卡片头：`scrollTop` 1653 → 1653 不变，卡片确实展开（展开数 1→2），
    焦点落在 `card-head`（键盘可继续操作）。
  - 点击被面板下边缘切掉约 90% 的卡片头（只剩 10px 可见，浏览器原生会把它滚进视野）：
    `scrollTop` 1375 → 1375 →（轮询后）1375，没有跳动。
  - **收起视口之外的卡片**（两张卡片都展开、`scrollTop=1865`）：上面的卡片收起后内容变短，
    浏览器把 `scrollTop` 夹到新的上限 1844（这是内容变短的必然结果），下一次轮询后
    `scrollTop` 仍是 1844，锚点卡片与偏移逐项一致 —— **没有二次漂移**。
  - 如果收起后剩下的内容比面板还短（实测 `scrollHeight` 从 2256 掉到 603 = 面板高度），
    `scrollTop` 只能是 0：这时面板根本无处可滚，不是脚本把位置挪走。
  - 锚点算法由一条 pytest 用例**直接执行页面里的 `captureAnchor()` / `restoreAnchor()` /
    `anchoredScrollTop()`** 来守护（node 运行）：锚点命中视口顶部那张可见卡（偏移 70），
    重建后卡片整体下移 120px 时恢复出 `490-70=420`，锚点卡片消失时回退到原来的
    `scrollTop=300`，越界位置钳到 0。

---

相关文档：[配置参考](CONFIGURATION.md) · [运维手册](OPERATIONS.md) · [架构说明](ARCHITECTURE.md)
