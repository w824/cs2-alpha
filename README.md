# CS2 Alpha — CS2 饰品量化投研与 T+7 信号终端

基于 **SteamDT** 行情接口与本地量化引擎构建的 CS2 饰品投研与本地可视化看板工具（当前版本 `v4.0.0`），内置 **Steam 太平洋午夜 T+7 锁仓冷却建模**、多平台盘口清洗、四维打分与 CRO 风控否决、14 天概率锥与 Walk-Forward 样本外回测、多批次持仓台账与 Webhook 到价提醒。

> **免责声明**：本项目仅用于量化研究与行情数据可视化参考，**不构成任何投资或买卖建议**。CS2 饰品市场受 Valve 版本更新、流动性深度、平台手续费与 T+7 交易冷却限制影响较大，请独立判断并自担风险。

---

## 核心功能

- **多平台行情与盘口清洗**：支持导入 SteamDT 实盘快照与日 K，自动隔离异常脏数据（如求购价高于在售价的异常报价），支持 `prices` / `incremental` / `full` 三级省流刷新。
- **中文俗称精准解析**：内置 `data/cs2_nicknames.json` 俗称词库与磨损/款式识别，支持普通版、暗金（StatTrak™）、纪念品（Souvenir）及多普勒等特殊款式隔离定盘，多候选时严格提示确认而不盲猜。
- **量化打分与风控核 (`scoring_core`)**：
  - 大盘环境五态评估 + 观察池技术广度联动
  - 四维打分（大盘 / K 线结构 / 盘口深度 / 盈亏比）与 `short` / `swing` / `mid` 三档周期切换
  - CRO 五规则一票否决与自适应止盈止损点位
- **T+7 持仓台账与组合风控**：按美国太平洋午夜（PST/PDT）精确计算 T+7 解锁时间，支持多批次（Lots）录入与 FIFO/均价平仓复盘、Half-Kelly 动态仓位计算。
- **Walk-Forward 样本外回测**：支持周期模板、ATR 动态止盈止损、双边点差（`spread_pct`）与单边滑点（`slippage_pct`）真实摩擦成本建模。
- **本地安全防线与多渠道提醒**：仅监听本机回环地址，内置 `LocalOriginGuardMiddleware` 拦截非本机写请求；支持飞书、企业微信、钉钉、Telegram 及通用 JSON Webhook 提醒，并支持脱敏备份与恢复。

---

## 环境要求

- **Python**：建议 `3.10+`（已实测 `Python 3.12.10`）
- **操作系统**：**Windows 10/11**（完整支持 `.bat` 一键启动、独立桌面窗口与系统托盘）；Linux / macOS 可运行核心 Web 看板与 CLI（不支持 `.bat` 与 Windows 托盘/快捷方式）
- **API 凭证**：如需拉取实时行情，需自备 [SteamDT](https://www.steamdt.com/my/setting) 的 `STEAMDT_API_KEY`（未配置时可使用内置基线种子数据体验本地看板）

---

## 快速开始

### 1. 克隆仓库与安装依赖

```bash
git clone https://github.com/w824/cs2-alpha.git
cd cs2-alpha
```

建议创建虚拟环境后安装依赖（Windows 可用 `py -m` 代替 `python`）：

```bash
python -m venv .venv
# Windows PowerShell 激活：
.venv\Scripts\Activate.ps1
# Linux / macOS 激活：
# source .venv/bin/activate

pip install -r requirements.txt
```

如需运行单元测试或开发调试，可安装测试依赖（补充 `httpx`）：

```bash
pip install -r requirements-dev.txt
```

### 2. 配置环境变量

复制环境变量模板并按需填写：

```bash
# Windows CMD / PowerShell
copy .env.example .env
# Linux / macOS
# cp .env.example .env
```

编辑 `.env`（切勿将该文件提交到任何仓库）：

```dotenv
# SteamDT OpenAPI & MCP API Key（在 https://www.steamdt.com/my/setting 获取）
STEAMDT_API_KEY=你的SteamDT_API_Key

# 悠悠有品综合费率（交易+提现，默认 0.02 即 2.0%）
YOUPIN_FEE_RATE=0.02

# 本地可视化 Web 看板端口（默认 8765）
CS2_ALPHA_PORT=8765

# 可选：到价/解锁提醒 Webhook（支持飞书/企业微信/钉钉/Telegram/通用 JSON POST）
WEBHOOK_URL=
```

> 也可以先不填 `STEAMDT_API_KEY` 直接启动看板，之后在网页右上角「系统设置」弹窗中填写并保存（仅保存至本地 `.env`，接口与前端均不回显明文密钥）。

### 3. 启动本地 Web 看板

- **Windows 一键启动**（需已全局安装 Python 或将虚拟环境加入 PATH，`.bat` 内部使用 `py` 命令）：
  - 双击 `start_dashboard.bat` 或 `一键启动CS2看板.bat`：启动服务并自动打开默认浏览器
  - 双击 `一键启动CS2看板(独立窗口).bat`：以无地址栏独立桌面窗口打开
  - 双击 `一键启动CS2托盘.bat`：启动后台服务并常驻 Windows 系统托盘
  - 双击 `停止CS2看板服务.bat`：优雅停止后台看板服务
- **跨平台命令行启动**（推荐在虚拟环境激活后使用）：
  ```bash
  python -m cs2_alpha.cli serve --open
  ```
  服务启动后默认访问：`http://127.0.0.1:8765`

> **首次启动说明**：初次启动时会自动创建 `data/cs2_alpha.db` 并导入仓库内置的 `data/steamdt_1228_raw.json` 演示基线与 `data/cs2_nicknames.json` 俗称词库。如需补齐皮肤图片与收藏品/武器箱分类元数据（零 SteamDT 配额消耗），可运行一次：
> ```bash
> python -m cs2_alpha.cli sync-meta
> ```
> 若需代理访问外网元数据源，可追加 `--proxy http://127.0.0.1:7897`。

---

## 常用 CLI 命令

所有命令均支持 `--db-path` 和 `--env-path` 指定自定义路径（Windows 可将 `python` 替换为 `py`）：

```bash
# 1. 导入中文俗称/自选列表（仅自动导入唯一匹配项，多候选严格列出供确认）
python -m cs2_alpha.cli import --text "AK绿色层压板崭新; 沙鹰轻轨FN" --auto-unique

# 2. 刷新实时行情（prices: 仅盘口指数 / incremental: 6h智能省流 / full: 全量刷新）
python -m cs2_alpha.cli refresh --mode incremental

# 3. 运行量化分析并输出信号与点位
python -m cs2_alpha.cli analyze --horizon swing --export reports/latest_signal_report.md

# 4. 持仓与多批次管理（查看 / 新增 / 补仓 / 平仓复盘）
python -m cs2_alpha.cli holding list
python -m cs2_alpha.cli holding add --item-id 1 --cost 320 --qty 1 --days-ago 2
python -m cs2_alpha.cli holding close --item-id 1 --sell-price 365 --mode fifo

# 5. Half-Kelly 动态仓位计算 / 异动雷达 / 横向 PK
python -m cs2_alpha.cli position --item-id 1 --budget 5000
python -m cs2_alpha.cli radar
python -m cs2_alpha.cli compare --ids 1,2,3 --days 30

# 6. 运行 Walk-Forward 样本外回测与四组参数网格对比
python -m cs2_alpha.cli backtest --capital 10000 --horizon swing --grid

# 7. 导出脱敏备份（不含 API Key、Webhook 与代理账密） / 恢复备份
python -m cs2_alpha.cli backup --output backup_safe.zip --format zip
python -m cs2_alpha.cli restore --input backup_safe.zip
```

---

## 运行测试

安装 `requirements-dev.txt` 后，在项目根目录执行全量单元测试：

```bash
python -m unittest discover -s tests
```

---

## 目录结构

```text
cs2-alpha/
├── cs2_alpha/                  # 核心源码包
│   ├── cli.py                  # 命令行入口（分析、导入、刷新、回测等子命令）
│   ├── launcher.py             # 智能启动器（端口检测、热更新重启、独立窗口）
│   ├── server.py               # Starlette Web 服务、SSE 推送与本地安全中间件
│   ├── scheduler.py            # 后台定时巡检与省流调度器
│   ├── alerts.py               # 提醒引擎与多渠道 Webhook（含 SSRF 防护）
│   ├── tray.py                 # Windows 系统托盘入口
│   ├── data/                   # SQLite 仓储层、SteamDT 客户端、俗称解析器与元数据
│   ├── strategy/               # 量化打分核、CRO 风控、T+7 状态机、概率锥与回测
│   └── web/                    # REST 路由与前端静态页面（内置 ECharts，离线可用）
├── data/                       # 静态词库与基线种子数据（运行期 DB/日志已忽略）
├── scripts/                    # 辅助迁移与种子校验脚本
├── tests/                      # 单元测试套件（14 个测试模块）
├── .env.example                # 环境变量配置模板
├── CHANGELOG.md                # v4.0.0 重构与版本更新日志
├── requirements.txt            # 运行时依赖
└── requirements-dev.txt        # 开发与测试依赖
```
