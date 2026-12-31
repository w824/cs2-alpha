# CS2 Alpha 更新日志（CHANGELOG）

本文档记录 **CS2 Alpha** 各版本的核心功能演进、风控优化、架构重构与缺陷修复。所有改动均保持对现有 Web API、CLI 命令及全量单元测试的兼容。

---

## [2026-12-31] 实时持仓收益（涨跌榜）与开源版完善

### 新增与优化
- **持仓实时收益（涨跌榜）看板**：
  - **后端轻量走势字段**：`cs2_alpha/strategy/signal_engine.py` 在单品分析输出中新增 `sparkline_closes`（截取最近最多 30 日收盘价序列，零额外查询与配额消耗）。
  - **前端收益模块与界面**：新增 `cs2_alpha/web/static/js/holding_pnl.js`，并在 `index.html`、`main.js`、`state.js`、`styles.css` 中接入顶栏「持仓收益」按钮、左侧持仓池迷你收益总览条与「持仓实时收益（涨跌榜）」弹窗。
  - **多维交互能力**：支持「账面涨跌 / 扣费净盈亏」双口径切换、关键词/分组/款式搜索、多状态筛选（全部 / 盈利 / 亏损 / 已解锁 / 锁定中）、多列升降序排序（名称 / 购入价 / 市场价 / 涨跌额 / 涨跌幅 %）、30 日 SVG 迷你走势图切换、多批次 T+7 明细折叠展开及一键增量刷新。
- **回归测试扩充**：在 `tests/test_v3_frontend_static.py` 新增持仓收益模块契约校验与 `test_dashboard_holdings_include_sparkline_closes` 接口测试。
- **验证基线**：全量单元测试 **135 / 135 通过**。

---

## [2026-12-31] V5/V6 筹码博弈、AI 深度研判与开源发布

### 新增与优化
- **庄家 × 散户筹码博弈定性引擎（`cs2_alpha/strategy/chip_behavior.py`）**：结合 OHLC、变点台阶轮次、1 年分位、多窗口跨平台在售/求购动态与同组共振，输出 6 类盘面行为定性及 CRO 差异化风控裁决，并在看板新增「庄家 × 散户筹码博弈」独立诊断卡片。
- **多维防接飞刀与假低吸陷阱规则（`detect_entry_traps`）**：识别急跌大阴线、连阴阴跌、高位长上影派发、放量抛压买单撤退等陷阱信号。
- **多提供方 AI 深度研判（`cs2_alpha/ai_analyst.py`）**：支持 DeepSeek、通义千问、硅基流动、Gemini、OpenAI、本地 Ollama、Antigravity CLI 及无 Key 离线规则引擎，支持盘外情报交叉核验与一键复制 Prompt。
- **开源工程化完善**：新增 `README.md`（含 AI 一键部署提示词）、MIT `LICENSE`、终端 `KunJun · 造物` 水印与脱敏/路径泛化处理。

---

## [4.0.0] - 2026-12-30（Phase 1–3 架构重构与策略对齐）

### Phase 1：前端刷新风暴治理、性能与环境容错修复
- **消除前端 SSE 与手动刷新双重请求风暴**：优化前端事件监听与手动触发刷新节流逻辑，避免单次行情更新触发重复全量拉取。
- **去除分析缓存热点深拷贝**：移除 `get_or_compute_analysis` 中的冗余 `copy.deepcopy`，降低看板高频访问时的 CPU 与内存开销。
- **统一版本号声明**：将全局版本标识统一对齐为 `APP_VERSION = "4.0.0"`。
- **`.env` 加载容错增强**：新增 `_safe_load_dotenv`，捕获受限/只读环境下的 `OSError`，防止模块导入阶段意外崩溃。
- **修复 Windows 平台 T+7 太平洋午夜时区降级**：补全无 `tzdata` 环境下美国太平洋夏令时（PDT/PST）的回退时区计算，确保 T+7 解锁时间准确。
- **验证基线**：全量测试 117 / 117 通过。

---

### Phase 2：共享打分与风控核抽离，对齐实盘引擎与 Walk-Forward 回测
- **新增共享核心模块 `cs2_alpha/strategy/scoring_core.py`**：
  - 抽离并统一 `TZ_CN`、`HORIZON_PROFILES`、`TIER_ORDER`、`TIER_LABELS`、`normalize_horizon`、`clamp`、`pct_change`、`unit_fee`、`breakeven_price`、`net_return_pct`、`format_ts_cn`。
  - 统一四维打分、大盘环境评估、点位计算、CRO 风控否决与历史切片评估函数：`evaluate_broad_regime`、`compute_levels`、`evaluate_four_dimensions`、`evaluate_cro_veto`、`evaluate_historical_slice`。
- **对齐实盘策略引擎（`cs2_alpha/strategy/signal_engine.py`）**：
  - 改为从 `scoring_core.py` 导入并完整 re-export，消除与回测引擎的逻辑分叉（主体精简至 2,179 行）。
- **重构 Walk-Forward 样本外回测（`cs2_alpha/strategy/walkforward.py`）**：
  - 全面接入 `scoring_core.py` 与横截面排名 `apply_cross_sectional_rank`。
  - 支持 `horizon` 驱动 K 线权重、最大持有天数与 ATR 动态止盈/止损（`use_atr_levels`）。
  - 在回测信号链路中强制执行 CRO 风控否决（如高点差/低流动性过滤）。
  - 引入双边点差（`spread_pct`，默认 `1.5%`）与滑点（`slippage_pct`，默认 `0.5%`）真实成交成本建模。
- **打通 Web API 与 CLI 回测参数**：
  - 更新 `server.py`（`_parse_walkforward_params`）与 `cli.py`（`backtest` 子命令），透传 `horizon`、`spread_pct`、`slippage_pct`、`use_atr_levels` 及可选 `tp1_pct`/`stop_loss_pct`/`max_hold_days`。
- **新增专项回归测试**：
  - 在 `tests/test_v4_features.py` 新增 `test_walkforward_shared_scoring_horizon_slippage_and_cro_veto`，覆盖共享打分核、周期切换、双边点差/滑点与 CRO 否决逻辑。
- **验证基线**：全量测试 118 / 118 通过。

---

### Phase 3：三大核心模块按业务域拆分（100% 兼容）

#### 3A. 策略层拆分（`cs2_alpha/strategy/`）
- **`cs2_alpha/strategy/signal_engine.py`**（2,179 行 → **1,363 行**）：保留核心市场/单品分析流程，并完整 re-export 已拆出模块的全部符号。
- **新增 `cs2_alpha/strategy/holding_state.py`**（533 行）：独立封装 `_USPacificFallbackTZ`、`TZ_LA`、`compute_t7_unlock_ts`、`_is_macd_hist_shrinking` 与持仓状态机 `compute_holding_state`。
- **新增 `cs2_alpha/strategy/report_renderer.py`**（367 行）：独立封装 Markdown 报告单元格转义 `_md_cell`、容器名称截断 `_truncate_container_names`、投研报告渲染 `render_signal_report_md` 与本地归档同步 `sync_and_archive_signal_report`。

#### 3B. 数据仓储层拆分（`cs2_alpha/data/`）
- **`cs2_alpha/data/db.py`**（精简至 **703 行**）：`Database` 专注连接管理与 Schema 初始化/迁移，通过多重继承组合 5 个业务仓储 Mixin，同时 re-export `_common.py` 全部常量与辅助函数。
- **新增 `cs2_alpha/data/repos/` 仓储子包**：
  - `_common.py`：共享路径常量、默认配置与时间/字段辅助工具
  - `catalog_repo.py`（322 行）：基础饰品目录、FTS5 全文搜索与皮肤元数据缓存
  - `watchlist_repo.py`（698 行）：自选池管理、分组、多批次持仓（Lots）与平仓台账
  - `market_repo.py`（451 行）：实时行情快照、K 线存取与 30d/180d 历史清理
  - `ops_repo.py`（478 行）：系统配置、告警记录、配额遥测与市场事件日历
  - `backup_repo.py`（334 行）：脱敏备份导出与原子恢复

#### 3C. Web 路由层拆分（`cs2_alpha/server.py` → `cs2_alpha/web/routes/`）
- **`cs2_alpha/server.py`**（2,805 行 → **579 行**）：收敛为精简入口，仅负责 `create_app()`、生命周期 `lifespan`、`LocalOriginGuardMiddleware`、`_ServerContext` 及核心健康检查/SSE 流端点，并完整 re-export 共享辅助函数。
- **新增 `cs2_alpha/web/routes/` 路由子包**：
  - `_helpers.py`（310 行）：请求体/参数解析、密钥与代理脱敏、大盘广度计算与日线工具
  - `dashboard.py`（561 行）：看板、大盘详情、单品详情/快照、对比、雷达与报告导出
  - `items.py`（468 行）：饰品解析、导入、批量删除/分组、编辑删除与行情刷新
  - `holdings.py`（363 行）：转持仓、多批次增删查、平仓、仓位计算、台账与组合风控
  - `backtest.py`（145 行）：Walk-Forward 回测参数解析、执行与报告导出
  - `events.py`（71 行）：市场事件日历 CRUD
  - `admin.py`（499 行）：系统设置、调度状态、元数据同步、告警/Webhook、配额与备份恢复

#### 验证结果
- 执行全量测试套件（`tests/` 下全部 14 个测试模块）：**`Ran 118 tests in 27.296s — OK`**（0 失败 / 0 错误）。
