# 安装与配置

> 本文档带你从一台空机器走到跑起纸面交易，并说明动真金白银之前必须改什么。
> 相关：[`CONFIGURATION.md`](CONFIGURATION.md)、[`OPERATIONS.md`](OPERATIONS.md)。

---

## 1. 环境要求

| 项 | 版本 | 说明 |
| --- | --- | --- |
| Python | ≥ 3.10 | 用了 `X \| None` 形式的类型标注、`dataclasses`、`match` 无关的新语法 |
| 操作系统 | Windows / Linux / macOS | 纯 Python，无平台相关依赖 |
| 运行时依赖 | `requests>=2.31`、`PyYAML>=6.0` | 见 `requirements.txt` |
| 开发依赖 | `pytest>=8.0`、`pytest-cov>=5.0` | `pip install -e ".[dev]"` |
| 可选依赖 | `PySocks>=1.7` | 只有走 SOCKS5 代理时需要，`pip install -e ".[proxy]"` |

**不需要**编译工具、不需要 numpy/pandas、不需要数据库服务
（SQLite 是标准库自带的）。

> Binance 下单客户端是自研的（`src/grokbot/clients/binance.py`），
> 用标准库 `hmac` + `hashlib` 做签名，没有第三方交易 SDK 依赖。

---

## 2. 克隆与安装

```bash
git clone <your-repo-url> grokbot
cd grokbot

python -m venv .venv
```

激活虚拟环境：

```bash
# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# Windows CMD
.venv\Scripts\activate.bat

# Linux / macOS
source .venv/bin/activate
```

安装：

```bash
pip install -r requirements.txt
pip install -e .            # 安装 `grokbot` 命令
```

或者一次装好开发环境：

```bash
pip install -e ".[dev]"
```

验证：

```bash
grokbot --help
python -m pytest -q        # 524 个用例
```

---

## 3. 配置

### 3.1 复制配置模板

```bash
cp config/config.yaml config/config.local.yaml     # Linux/macOS
copy config\config.yaml config\config.local.yaml   # Windows CMD
```

直接用默认的 `config/config.yaml` 也能跑——它是完整可用的保守默认配置。

### 3.2 至少要改的三处

```yaml
mode: paper                    # 先保持 paper，别一上来就 live

symbols:
  - "BTCUSDT"                  # 你要交易的标的
  - "ETHUSDT"

risk:
  bankroll: 1000.0             # 改成你账户的真实权益
```

### 3.3 环境变量与密钥

密钥**只从环境变量读**，永远不写进 YAML。

```bash
# Windows PowerShell
$env:XAI_API_KEY = "xai-..."
$env:BINANCE_API_KEY = "..."
$env:BINANCE_API_SECRET = "..."

# Linux/macOS
export XAI_API_KEY="xai-..."
export BINANCE_API_KEY="..."
export BINANCE_API_SECRET="..."
```

`.env.example` 是模板，可以复制成 `.env`（已在 `.gitignore` 里）。
**程序会自动加载 `.env`**：先找当前工作目录，再找仓库根目录；
真实环境变量优先级最高，其次是工作目录的 `.env`，最后是仓库根目录的 `.env`。
所以密钥可以留在 `.env` 里，不必每次都在 shell 里重新导出。

```dotenv
# .env
XAI_API_KEY=xai-...
BINANCE_API_KEY=...
BINANCE_API_SECRET=...
```

| 变量 | 必需？ |
| --- | --- |
| `XAI_API_KEY` | `paper` / `live` 需要（模型层） |
| `BINANCE_API_KEY` / `BINANCE_API_SECRET` | 只有 `live` 需要 |

### 3.4 需要代理时

交易所直连不通时，把代理写进 `.env` 或环境变量：

```dotenv
GROKBOT_PROXY=socks5://127.0.0.1:1080
```

SOCKS5 需要额外装 `requests` 的 SOCKS 传输：

```bash
pip install "grokbot[proxy]"      # 等价于 pip install "PySocks>=1.7"
```

模型网关在内网、代理到不了时，用 `GROKBOT_XAI_PROXY=none` 让决策层直连，
交易所流量仍走代理——两层代理是独立配置的。

完整的变量清单见 [`CONFIGURATION.md`](CONFIGURATION.md) 第 13 节。

---

## 4. 首次验证（不联网，不花钱）

```bash
grokbot doctor --offline
```

逐项检查配置、风控限额、交易对、`XAI_API_KEY` 是否存在、kill switch 状态。

再跑一次可复现的合成仿真：

```bash
grokbot simulate --scenario calm --seed 42 --steps 400
```

> **工作目录**：相对路径（`config/config.yaml`、`data/`、`logs/`）都相对于当前工作目录。
> 请在仓库根目录执行。

---

## 5. 连通性检查

```bash
grokbot doctor
```

多一项 `binance-api` 检查，会真实打一次 Binance 行情接口。

还想看看盘口：

```bash
grokbot symbols
grokbot book --symbol BTCUSDT --depth 20
```

---

## 6. 让模型先给一个提议（不下单）

```bash
grokbot decide --symbol BTCUSDT
```

会打印：模型的原始提议、确定性筛查结果（通过还是被哪条规则拒）、
延迟、token 用量。

**这一步消耗 token 但不产生任何订单**——是上线前确认模型行为的最快方式。

---

## 7. 纸面交易

```bash
grokbot paper --duration 300
```

真实行情 + 真实模型 + 纸面撮合，不动真钱。

建议至少跑 30 分钟：

```bash
grokbot paper --duration 1800
```

期间观察：

```bash
# 另一个终端
tail -f logs/grokbot.log
grokbot decisions --symbol BTCUSDT --limit 20
```

---

## 8. 配置告警（可选但推荐）

```yaml
alerts:
  feishu_webhook: "https://open.feishu.cn/open-apis/bot/v2/hook/..."
  dry_run: true          # 先保持 true
```

或者用环境变量：

```bash
export GROKBOT_FEISHU_WEBHOOK="https://open.feishu.cn/open-apis/bot/v2/hook/..."
```

测试：

```bash
grokbot alerts-test --kind decision --message "grokbot 告警测试" --severity info
grokbot alerts-test --kind risk_block --severity critical
```

确认内容无误后，把 `dry_run` 改成 `false`（或 `GROKBOT_DRY_RUN=0`）。

---

## 9. 实盘

```bash
grokbot live --yes --duration 3600
```

前置条件：

1. `grokbot doctor`（含联网）全部通过。
2. `paper` 已经稳定跑过一段时间。
3. `risk.bankroll` 已设为账户真实权益。
4. Binance API key 权限范围符合预期（建议**只开现货交易，不开提现**）。

不带 `--yes` 时命令会拒绝执行，退出码 3。

**详细清单见** [`OPERATIONS.md`](OPERATIONS.md) 第 11 节。

---

## 10. 目录与产物

```
grokbot/
├── config/config.yaml      # 配置
├── data/
│   ├── audit.sqlite        # 审计库（决策/风控/订单/事件）
│   ├── marketdata.sqlite   # 行情录制（供回测）
│   └── kill_switch.json    # 紧急停止状态
├── logs/grokbot.log        # 运行日志
└── artifacts/              # verify.py 的产物
```

`data/` 与 `logs/` 已在 `.gitignore` 里。

---

## 11. 常见安装问题

### `grokbot: command not found`

虚拟环境没激活，或者 `pip install -e .` 没执行。
也可以直接用模块方式：`python -m grokbot.cli --help`。

### `ModuleNotFoundError: No module named 'grokbot'`

同上。`pip install -e .` 会把 `src/` 布局装进去；
或者临时用 `PYTHONPATH=src python -m grokbot.cli`。

### 配置读不到

相对路径基于**当前工作目录**。要么在仓库根运行，要么用绝对路径：

```bash
grokbot --config /absolute/path/to/config.yaml paper
```

### `ConfigError: unknown configuration section/key`

YAML 里写了配置模型里不存在的键。加载器是**严格**的，不会静默忽略拼错的键。
对照 [`CONFIGURATION.md`](CONFIGURATION.md) 改名字。

### PowerShell 里 `$env:XAI_API_KEY` 设了但程序读不到

环境变量是**进程级**的：在一个终端设了，另一个终端看不到。
在同一个终端里启动程序，或用系统级/用户级环境变量。

### pip install 卡在网络

国内网络可以换源：

```bash
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 429 / 连接超时

xAI 和 Binance 都有速率限制。`http.py` 已经内置令牌桶限速、指数退避和熔断器；
**HTTP 429 走的是另一条路**：它不会被重试（对一个刚要求你慢下来的端点连打几次
只会更糟），而是立刻失败并给该主机挂上冷却——`network.rate_limit_cooldown_s`
（默认 60 秒）内该主机的请求在本地就被拒，一个网络请求都不发；连续 429 会把冷却
翻倍，上限 `network.rate_limit_cooldown_max_s`（默认 300 秒），一次成功响应清零。

仍然频繁被限流就调低 `triggers.max_evaluations_per_hour` 和
`network.rate_limit_per_s`，或调大 `network.rate_limit_cooldown_s`。

---

## 12. 卸载

```bash
pip uninstall grokbot
```

数据目录不会被自动删除——`data/` 和 `logs/` 里是你自己的审计与日志，
确认不再需要后手动清理。
