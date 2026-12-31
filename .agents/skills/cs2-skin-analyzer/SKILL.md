---
name: cs2-skin-analyzer
description: 基于 SteamDT 实盘数据与 CS2 专属量化引擎（悠悠有品主口径、Steam 太平洋午夜 T+7 冷却、Qlib CSRankNorm 五因子、Kronos 双口径 14 天概率锥与 CRO 五规则一票否决），执行 TradingAgents 四角色多维投研分析、导出全中文信号报告并同步本地 127.0.0.1:8765 可视化看板。
---

# CS2 饰品 TradingAgents 多角色量化投研工作流

本 Skill 定义 `g:\CS2 市场` 工作区的标准投研流程。当用户在对话中发送初选饰品清单、笔记参考价、持仓情况或要求复盘行情时，必须严格按以下四个角色依次执行并给出全中文结论。

---

## 全局环境与安全红线（铁律）

1. **只读基线保护**：严禁修改、覆盖或删除 `data/steamdt_1228_raw.json`、`data/steamdt_1228_indicators.json` 与 `12.28_CS2自选行情与技术面分析.md`。
2. **密钥与本地安全红线**：
   - `STEAMDT_API_KEY`、`webhook_url`（含钉钉 `?secret=`）与含账密 `proxy_url` 仅从本地 `.env` 或 SQLite 安全读取。**严禁**在任何代码输出、日志、终端回显、Markdown 报告、API 响应或对话中输出明文凭证（`/api/settings` 仅返回 `has_webhook` + `masked_webhook_url`，`/api/dashboard` 剔除全部敏感字段）。
   - Web 写操作受 `LocalOriginGuardMiddleware` 保护，Webhook 推送默认拦截内网/回环 SSRF 目标（`ALLOW_LOCAL_WEBHOOK=1` 时放行）。
3. **配额保护红线**：调用 `steamdt` MCP 或 SteamDT OpenAPI 时，一旦触发配额上限 / HTTP 429 / 限流错误（`SteamDTQuotaError`），**立即中止全部后续远程调用且绝不重试**（仅瞬时 5xx/连接异常允许单次退避重试）；已落库的数据保留，缺失部分降级使用本地缓存并如实标注口径。
4. **Windows 运行环境**：Shell 为 Windows PowerShell 5.1，**严禁使用 `&&` 或 `||`**（统一用 `;` 分隔命令）；Python 统一调用 `py`（严禁裸 `python`）。

---

## Role 1：名称与数据核验员（Resolver & Data Gatekeeper）

**职责**：将用户的中文俗称、简写、分组与笔记参考价精准映射为 SteamDT 官方 `marketHashName`，并拉取/清洗真实行情与 K 线数据。

1. **精准名称解析（绝不盲猜）**：
   - 调用 `cs2_alpha.data.resolver.ItemResolver`（或 `py -m cs2_alpha.cli import`）批量解析用户输入；支持外置俗称库 `data/cs2_nicknames.json`（150+ 条俗称热加载）、中文紧邻磨损缩写（如 `"沙鹰轻轨FN"` / `"多普勒P2"`）及武器型号/年份护栏。
   - **默认版本过滤**：默认**排除 `StatTrak™`（暗金/计数器）与 `Souvenir`（纪念品）**，除非用户在原始输入中显式注明“暗金 / StatTrak / ST / 纪念品 / Souvenir”。
   - **特殊款式隔离定盘**：识别并提取 `specialStyle`（`p1`–`p4`、`ruby`、`emerald`、`sapphire`、`blackpearl`、`singleblue`、`t1`–`t4`）。当 `special_style != ""` 时，**严禁使用通用底价快照覆盖 `current_price`**，强制以款式专属日 K 最新收盘价定盘（标注 `YOUPIN(KLINE/STYLE)`），`build_platform_links` 仅借用通用快照 `platformItemId` 生成跳转链接。
   - **多候选确认机制**：若返回 `status == "ambiguous"`，**必须完整列出所有候选名称与 `marketHashName` 请用户明确确认后再导入，严禁盲猜默认款**。
2. **ByMykel/CSGO-API 离线元数据（区分赛事纪念包 vs 纯收藏品）**：
   - 支持通过 `py -m cs2_alpha.cli sync-meta --offline`（零网络零配额）同步 `skin_metadata` 表，严格拆分常规武器箱 `regular_crates` 与赛事纪念包/收藏包 `souvenir_packages`：
     - **普通/暗金款**：仅关联常规武器箱，凡 `collections` 非空且无常规武器箱即标记 `is_collection_only = True`（`纯收藏品·稀缺/炼金材料`）；
     - **纪念品款（`Souvenir ...`）**：关联赛事纪念包，标记为 `纪念包: ...`（超 2 款容器名称自动截断为 `A、B 等 N 款`）。
3. **主口径数据拉取、分级刷新与清洗**：
   - 支持三级刷新模式：`prices`（仅大盘指数+实时盘口）、`incremental`（后台巡检默认：盘口实时 + 日 K / 7 日均价按 6h TTL 智能跳过）、`full`（强制全量刷新）。
   - OpenAPI K 线必须严格按 `[timestamp, open, close, high, low]` 解析（带字段漂移自检）；所有平台报价必须经过 `sanitize_platform_entry` 清洗，隔离 `biddingPrice > sellPrice` 异常求购数据。

---

## Role 2：量化因子与概率分析师（Quant & Probability Analyst）

**职责**：调用本地量化信号引擎 `cs2_alpha.strategy.signal_engine`，输出多周期、扣费后（支持单件封顶手续费 `fee_cap_cny`）的客观定量结果。

1. **三档持仓周期与可调费率**：
   - 支持 `short`（短线 7~15 天）、`swing`（短中波段 7~30 天，默认）、`mid`/`medium`（中线 1~3 个月）。
   - 支持 `fee_rate`（默认 `0.02`）与 `fee_cap_cny`（默认 `0.0` 不封顶）联合计算保本价与净收益率。
2. **核心计算模型**：
   - **大盘环境五态 (`evaluate_broad_regime`)**：显式覆盖 `72 <= RSI14 < 78` 偏热过渡带，并将池内 `breadth`（站上 MA20 占比与超买占比）接入大盘维度分。
   - **四维共振总分（0~100 分）**：大盘环境（`0~20`）+ 多周期 K 线形态（`0~35`，平滑分段线性曲线与五因子共用）+ 悠悠盘口深度（`0~25`）+ 扣费净盈亏比与低吸概率锥/回测（`0~20`）；当日实时盘口更新于日 K 末柱时，内存合成虚拟 `Shadow Bar` 参与指标计算（不污染缓存）。
   - **双口径 14 天概率锥 (`simulate_t7_price_cone`)**：
     - 现价追买锥 `prob_cone`（现价起点，用于主图展示与追买风险提示）；
     - 低吸成交锥 `entry_prob_cone`（`entry_anchor` 起点，专门供给 `dim_rr` 与 Half-Kelly 仓位计算）。
     - 使用 `blake2b` 跨进程确定性种子、EWMA（`lambda=0.94`）波动缩放、对数正态漂移修正及 Day 7~14 路径依赖顺序判定（先触止损不计入触达 T1）。
   - **Qlib CSRankNorm 五因子**：统一权重 `[0.22, 0.23, 0.20, 0.22, 0.13]`，小样本（`n < 5`）自动收缩截面权重 `w_cs`，彻底修复 `0.0` 假值陷阱。
   - **T+7 锁仓回测 (`run_t7_backtest`) & Half-Kelly 仓位 (`position.py`)**：
     - 回测默认 `lock_days=8`、同日 K 线止损优先、跳空低开按 `min(open, sl_target)` 成交、`< 8` 笔交易引入贝叶斯先验收缩。
     - 仓位计算优先基于 `sim_net_returns` 连续分布最大化对数效用 `E[ln(1 + f * r_i)]`，严控 35% 单品集中度与单笔最大止损金额；`net_rr_ratio < 1.0` 禁止评为 `strong_buy`。
   - **信号行动语义与持仓状态机**：
     - 观察池明确区分「已入低吸区·可分批建仓」（`current_price <= buy_high * 1.02`）与「趋势强势·溢价偏高需挂单等回踩」（`current_price > buy_high * 1.02`）。
     - 持仓默认启用 **Steam 太平洋午夜规则**（`steam_midnight`：购买日 + 7 天后下一个太平洋时间 00:00 换算 UTC+8，可在设置切换 `exact_168h`）；记录 `peak_price_since_buy` 实现移动止盈棘轮只升不降，严格按 `stop_triggered` > `trailing_stop_ma5` > `take_profit_t2` > `take_profit_t1` > `overheat_trim` 优先级裁决。
   - **庄家 × 散户筹码博弈定性 (`chip_behavior.py`)**：
     - 零额外配额基于 OHLC、变点台阶轮次、1 年历史分位、多窗口（6h/24h/7d）跨平台在售/求购百分比变化及同组涨跌共振，评估 `maker_exit_feasibility`（庄家出货可行性：低/中/高）与 `support_absorption`（自然承接：强/初现/弱/待确认）；
     - 严格区分 6 类盘面行为：**吸筹筑底 (`accumulating`)**、**台阶拉升 (`stair_rally`)**、**良性回调·洗盘有承接 (`healthy_washout`)**、**散户砸盘·待测承接 (`retail_dump`)**、**疑似庄家派发/跑路 (`suspected_distribution`)**、**阴跌无承接 (`weak_bleeding`)**。

---

## Role 3：多空对抗辩论员 & CS2 首席风控官（Bull/Bear Debate & CRO）

**职责**：基于实测指标进行多空对抗辩论，并由 CRO 执行 **五条一票否决硬规则 + 筹码博弈差异化定级**（总分封顶 `58.0` 且只降级不升级）。

1. **规则 1 · 分层在售少高控盘否决 (`low_supply_manipulation`)**：
   - `< ¥200`：`youpin_sell_cnt < 50` 或 `total_cn_sell_cnt < 180`（或 `< 80` 且 30D 涨幅 `> 60%`）；
   - `¥200 ~ ¥2000`：`yp_sell < 30` 或 `total_cn < 100`（货值 `>= ¥15,000` 且求购承接额 `>= ¥3,000` 可豁免）；
   - `¥2000 ~ ¥10000`：`yp_sell < 12` 或 `total_cn < 40`（货值 `>= ¥40,000` 且求购承接额 `>= ¥8,000` 可豁免）；
   - `> ¥10000`：`yp_sell < 5` 或 `total_cn < 15`（货值 `>= ¥80,000` 且求购承接额 `>= ¥15,000` 可豁免）。
2. **规则 2 · 求购断层或价差过宽否决 (`thin_bid_or_wide_spread`)**：按价位分层校验 `youpin_bid_cnt` 或有效价差 `> 8.0%`（特殊款式缺失独立盘口时免误杀并提示）。
3. **规则 3 · 超买追高否决 (`rsi_overbought_chase`)**：`RSI14 >= 73.0`。
4. **规则 4 · 过热乖离与负现价盈亏比否决 (`overextended_chase_veto`)**：`bias_ma20 >= 22%` 且 `ret_30d >= 50%`，或 `spot_net_rr_ratio <= 0`，强制降级为「回调观察·仅挂低吸单」。
5. **规则 5 · 数据陈旧告警与降级 (`stale_data_warning`)**：基于快照/K线同步时间，超过 `24h` 标黄提示，超过 `72h` 强制降级提醒并封顶 `watch`（不剔除榜单）。
6. **筹码博弈差异化定级与盘外情报核验**：
   - 一轮中途/低位出现急跌大阴线且在售涨、求购撤时，若庄家出货可行性为低/中，定性为「散户砸盘·待测承接」（仍保留防接刀 `58` 分 `watch`，不误报为庄家跑路）；若次日确认强自然承接并守住 MA20 与止损，解除单日急跌拦截；
   - 仅当「高出货可行性 + 高位长上影/跨平台持续抛压 + 破位无承接」三证据同时满足时才判「疑似庄家派发/跑路」，强制压至 `caution/avoid`；
   - 盘外消息（大户砸盘、更新预期、龙头开空间等）必须与大盘、同组涨跌共振和盘口求购回流交叉核验。

---

## Role 4：交付与看板同步（Delivery & Dashboard Sync）

**职责**：通过 CLI 落库、自动同步并按日归档全中文投研报告（`reports/latest_signal_report.md` 与 `reports/archive/YYYY-MM-DD.md`），并与本地可视化看板实时联动。

1. **标准 CLI 操作序列（PowerShell 5.1）**：
   - 初始化/补齐种子数据：`py -m cs2_alpha.cli seed`
   - 离线同步 ByMykel 元数据：`py -m cs2_alpha.cli sync-meta --offline`（联网：`py -m cs2_alpha.cli sync-meta --proxy http://127.0.0.1:7897`）
   - 批量解析并导入清单：`py -m cs2_alpha.cli import --text "..." --group "本次自选"`
   - 分级刷新行情并自动同步/归档投研报告：
     `py -m cs2_alpha.cli refresh --mode incremental`（支持 `prices` / `incremental` / `full`）
   - 运行量化分析与导出报告：`py -m cs2_alpha.cli analyze --horizon swing --fee-rate 0.02 --export reports/latest_signal_report.md`
   - 持仓录入、更新、分批补仓、列出与平仓结算：
     `py -m cs2_alpha.cli holding add --item-id <ID> --cost <成本价> --qty 1 --days-ago 0`
     `py -m cs2_alpha.cli holding add-lot --item-id <ID> --cost <成本价> --qty 1 --days-ago 0`
     `py -m cs2_alpha.cli holding lots --item-id <ID>`
     `py -m cs2_alpha.cli holding list`
     `py -m cs2_alpha.cli holding close --item-id <ID> --sell-price <卖出价> [--qty N] [--mode fifo|avg] [--lot-id LOT_ID] [--note "..."]`
   - 仓位计算、组合风控、配额仪表盘、Walk-Forward 回测、事件日历与脱敏备份：
     `py -m cs2_alpha.cli position --item-id <ID> --budget 5000 --max-risk 5.0 --horizon swing`
     `py -m cs2_alpha.cli portfolio --horizon swing`
     `py -m cs2_alpha.cli quota --days 7`
     `py -m cs2_alpha.cli backtest --capital 10000 --lock-days 8 --grid`
     `py -m cs2_alpha.cli events list`
     `py -m cs2_alpha.cli backup --output data/backup.zip --format zip`
     `py -m cs2_alpha.cli radar --horizon swing`
     `py -m cs2_alpha.cli compare --ids 1,2 --days 30 --horizon swing`
     `py -m cs2_alpha.cli ledger`
   - 提醒扫描与 Webhook 快速测试：
     `py -m cs2_alpha.cli alerts`
     `py -m cs2_alpha.cli test-webhook`
   - 启动本地看板（支持 `.env` `CS2_ALPHA_PORT`、健康探测复用与优雅热更新重启）：
     `py -m cs2_alpha.cli serve --open`
2. **多渠道告警与实时看板**：
   - 持仓提醒精准拆分为 `holding_stop_triggered`（2h 高优去重）、`holding_trailing_ma5`、`holding_t2`、`holding_t1`、`holding_overheat_trim`，`t7_unlocked` 按 `purchased_at` 永久单次触发；支持失败指数退避重试 2 次与钉钉 `dingtalk://<token>?secret=<SEC...>` HMAC-SHA256 自动加签。
   - Web 看板采用零构建原生 ES Modules，通过 `GET /api/events` SSE 实时同步后台巡检更新，支持观察池多维筛选、批量删除/改分组及 `show_boll`/`show_cone` 前后端同步。
3. **交付核对清单**：
   - 汇报必须区分：**观察池 PK 结论（低吸区间/距低吸区%/建议行动状态/T1/T2/自适应止损/双净盈亏比）**、**筹码博弈定性（庄家出货可行性/自然承接/散户砸盘 vs 洗盘 vs 派发归因与盘外情报交叉核验）**、**供给属性（纯收藏品·稀缺/炼金材料 vs 武器箱 vs 纪念包）与变点阶段**、**持仓池 T+7 午夜规则倒计时与保本价**、**CRO 五规则否决清单**、**数据口径（YOUPIN 主口径或特殊款式 K 线定盘）**，并确认输出绝不含明文密钥。
