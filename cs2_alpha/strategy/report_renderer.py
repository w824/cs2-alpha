"""CS2 饰品量化分析 Markdown 投研报告渲染与本地归档模块。"""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from cs2_alpha.data.db import BASE_DIR, DEFAULT_DB_PATH, Database
from cs2_alpha.strategy.factors import _num_or
from cs2_alpha.strategy.scoring_core import (
    HORIZON_PROFILES,
    TZ_CN,
    format_ts_cn as _format_ts_cn,
    normalize_horizon,
)


def _truncate_container_names(items: Any, max_names: int = 2, fallback: str = "") -> str:
    """截断过长的收藏品/武器箱/纪念包列表，超过 max_names 个时格式化为「A、B 等 N 款」。"""
    if not isinstance(items, list):
        return fallback
    names = [
        str(c.get("name") or "").strip()
        for c in items
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    if not names:
        return fallback
    if len(names) <= max_names:
        return "、".join(names)
    return f"{'、'.join(names[:max_names])} 等 {len(names)} 款"


def _md_cell(val: Any) -> str:
    """转义 Markdown 表格单元格中的未转义竖线与换行，防止表格列错位并保持对已有 \\| 的幂等性。"""
    if val is None:
        return "-"
    text = str(val).replace("\r", " ").replace("\n", " ").strip()
    if not text:
        return "-"
    return re.sub(
        r"(\\*)\|",
        lambda m: m.group(1) + ("|" if len(m.group(1)) % 2 == 1 else "\\|"),
        text,
    )


def render_signal_report_md(analysis: Dict[str, Any]) -> str:
    """生成全中文投研分析报告（支持残缺字段安全兜底，绝不含任何密钥信息）。"""
    safe_analysis = analysis if isinstance(analysis, dict) else {}
    broad = safe_analysis.get("broad") or {}
    watchlist = safe_analysis.get("watchlist") or []
    holdings = safe_analysis.get("holdings") or []
    summary = safe_analysis.get("summary") or {}
    ledger = safe_analysis.get("ledger") or {}
    fee_pct = _num_or(safe_analysis.get("fee_rate"), 0.02) * 100.0
    fee_cap_cny = _num_or(safe_analysis.get("fee_cap_cny"), 0.0)
    fee_cap_str = f"（单件封顶 ¥{fee_cap_cny:.0f}）" if fee_cap_cny > 0.0 else ""
    analyzed_str = _format_ts_cn(safe_analysis.get("analyzed_at"))

    lines: List[str] = [
        "# CS2 饰品量化投研与买卖信号报告",
        "",
        f"> **生成时间**：{analyzed_str}（北京时间） ｜ **分析周期**：{safe_analysis.get('horizon_label', '短中波段')} ｜ **综合卖出费率**：{fee_pct:.2f}%{fee_cap_str}",
        "> **声明**：本报告由本地量化引擎基于 SteamDT 实盘缓存生成，严格执行 CS2 T+7 锁仓规则与 CRO 一票否决，仅供研究参考，不构成投资建议。",
        "",
        "---",
        "",
        "## 一、CS2 大盘环境五态评估",
        "",
    ]

    ma5 = broad.get("ma5")
    ma10 = broad.get("ma10")
    ma20 = broad.get("ma20")
    ma_str = f"MA5={ma5 or '-'} / MA10={ma10 or '-'} / MA20={ma20 or '-'}"
    breadth = broad.get("breadth") or {}
    bias_s = f"{_num_or(broad.get('regime_bias'), 0.0):+.2f}"
    broad_c1 = f"**{_md_cell(broad.get('index_now', '-'))}**"
    broad_c2 = (
        f"状态：**{_md_cell(broad.get('regime_cn', '-'))}**"
        f"（基础分 {_md_cell(broad.get('base_market_score', '-'))}/20，偏置 {_md_cell(bias_s)}）"
    )
    dd_20_s = f"{_num_or(broad.get('drawdown_from_20d_high_pct'), 0.0):+.2f}%"
    reb_24_s = f"{_num_or((broad.get('intraday_24h') or {}).get('rebound_from_intraday_low_pct'), 0.0):+.2f}%"
    chg_3d_s = f"{_num_or(broad.get('chg_3d_pct'), 0.0):+.2f}%"
    chg_7d_s = f"{_num_or(broad.get('chg_7d_pct'), 0.0):+.2f}%"
    chg_14d_s = f"{_num_or(broad.get('chg_14d_pct'), 0.0):+.2f}%"
    chg_s = (
        f"3D `{_md_cell(chg_3d_s)}` / "
        f"7D `{_md_cell(chg_7d_s)}` / "
        f"14D `{_md_cell(chg_14d_s)}`"
    )
    breadth_c1 = f"有效标的 {_md_cell(breadth.get('total', 0))} 款"
    breadth_c2 = (
        f"站上 MA20 占比 `{_md_cell(breadth.get('above_ma20_pct', 0))}%`，"
        f"多头排列 `{_md_cell(breadth.get('bull_ma_pct', 0))}%`，"
        f"超买 `{_md_cell(breadth.get('overbought_pct', 0))}%`"
    )
    lines.extend(
        [
            "| 指标项 | 当前数值 | 评估结论 |",
            "| :--- | :---: | :--- |",
            f"| **大盘指数** | {broad_c1} | {broad_c2} |",
            f"| **均线与20D回撤** | {_md_cell(ma_str)} | 距20D高点 `{_md_cell(dd_20_s)}` / 24H自低点反弹 `{_md_cell(reb_24_s)}` |",
            f"| **阶段涨跌与RSI14** | {chg_s} | RSI14 = `{_md_cell(broad.get('rsi14') or '-')}` |",
            f"| **池内技术广度** | {breadth_c1} | {breadth_c2} |",
            "",
            f"- **大盘研判**：{broad.get('regime_hint', '暂无研判')}",
            "",
            "---",
            "",
            "## 二、观察池横向 PK 排名与双轨点位总表",
            "",
            f"观察池共 **{summary.get('watch_count', len(watchlist))}** 款标的，其中推荐低吸 **{summary.get('buy_count', 0)}** 款，触发 CRO 否决 **{summary.get('veto_count', 0)}** 款，池内均分 **{_num_or(summary.get('avg_score'), 0.0):.1f}**。",
            "",
        ]
    )

    if watchlist:
        lines.extend(
            [
                "| PK | 饰品名称 | 现价(口径) | 信号 | 总分(原分) | 低吸区间 | 距低吸区% | 建议行动状态 | 右侧突破 | T1保守止盈(扣费净%) | T2波段目标(扣费净%) | 止损线(净%) | 低吸/现价盈亏比 | CRO裁决 | 数据更新于 |",
                "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for it in watchlist:
            lv = it.get("levels") or {}
            rv = it.get("risk_veto") or {}
            pk_rank = f"#{it.get('pk_rank') or '-'}"
            cp_val = it.get("current_price")
            cp = f"¥{float(cp_val):.2f}({it.get('price_platform') or '-'})" if cp_val else "-"
            score_s = f"**{_num_or(it.get('total_score'), 0.0):.1f}**({_num_or(it.get('raw_score'), 0.0):.1f})"
            buy_rng = f"{lv['buy_low']:.2f}~{lv['buy_high']:.2f}" if lv.get("buy_low") and lv.get("buy_high") else "-"
            dist_val = it.get("dist_to_buy_high_pct")
            dist_s = f"{float(dist_val):+.2f}%" if dist_val is not None else "-"
            cb = it.get("chip_behavior") or {}
            cb_tag = (
                f" [{cb.get('behavior_label')}/出货:{cb.get('maker_exit_label') or '-'}]"
                if cb.get("available") and cb.get("behavior_label")
                else ""
            )
            action_s = f"{str(it.get('action_status') or '-')}{cb_tag}"
            bt = f"{lv['breakout_trigger']:.2f}" if lv.get("breakout_trigger") else "-"
            t1_s = f"{lv['t1_price']:.2f}({lv['t1_net_pct']:+.1f}%)" if lv.get("t1_price") and lv.get("t1_net_pct") is not None else "-"
            t2_s = f"{lv['t2_price']:.2f}({lv['t2_net_pct']:+.1f}%)" if lv.get("t2_price") and lv.get("t2_net_pct") is not None else "-"
            sl_s = f"{lv['stop_loss']:.2f}({lv['stop_loss_net_pct']:+.1f}%)" if lv.get("stop_loss") and lv.get("stop_loss_net_pct") is not None else "-"
            if lv.get("net_rr_ratio") is not None or lv.get("spot_net_rr_ratio") is not None:
                rr_entry = f"{lv['net_rr_ratio']:.2f}" if lv.get("net_rr_ratio") is not None else "-"
                rr_spot = f"{lv['spot_net_rr_ratio']:.2f}" if lv.get("spot_net_rr_ratio") is not None else "-"
                rr_s = f"{rr_entry} / {rr_spot}"
            else:
                rr_s = "-"
            cro_s = "已否决" if rv.get("triggered") else "通过"
            upd_s = _format_ts_cn(it.get("data_updated_at"))
            lines.append(
                f"| {_md_cell(pk_rank)} | {_md_cell(it.get('label_cn') or it.get('market_hash_name'))} | {_md_cell(cp)} | {_md_cell(it.get('signal_label') or '-')} | "
                f"{_md_cell(score_s)} | {_md_cell(buy_rng)} | {_md_cell(dist_s)} | {_md_cell(action_s)} | {_md_cell(bt)} | {_md_cell(t1_s)} | {_md_cell(t2_s)} | {_md_cell(sl_s)} | {_md_cell(rr_s)} | {_md_cell(cro_s)} | {_md_cell(upd_s)} |"
            )
    else:
        lines.append("*当前观察池暂无标的。*")

    lines.extend(["", "---", "", "## 三、重点标的四维拆解与多空对抗辩论", ""])
    for it in watchlist:
        dim = it.get("dimensions") or {}
        fac_obj = it.get("factors") or {}
        fac = fac_obj.get("final_scores") or fac_obj.get("raw_scores") or {}
        cone = it.get("prob_cone") or {}
        bt = it.get("backtest_t7") or {}
        ds = it.get("data_source") or {}
        lv = it.get("levels") or {}
        sm = it.get("skin_meta") or {}
        cp_info = it.get("changepoints") or {}
        deb = it.get("debate") or {}
        lines.append(f"### #{it.get('pk_rank') or '-'} {it.get('label_cn') or '-'}（{it.get('market_hash_name') or '-'}）")
        lines.append(
            f"- **综合结论**：**{it.get('signal_label', '-')}**（{it.get('action_status', '-')}） ｜ 总分 **{_num_or(it.get('total_score'), 0.0):.1f}/100**"
            f"（大盘 {_num_or(dim.get('dim_market'), 0.0):.1f}/20 + K线 {_num_or(dim.get('dim_kline'), 0.0):.1f}/35 + "
            f"盘口 {_num_or(dim.get('dim_liquidity'), 0.0):.1f}/25 + 盈亏比 {_num_or(dim.get('dim_rr'), 0.0):.1f}/20）｜ 数据口径：`{ds.get('kline_platform', '-')}` 日K"
        )

        # V2.0/V3.0：收藏品/武器箱/纪念包供给属性（名称超 2 个自动截断）
        if sm:
            rarity_txt = str(sm.get("rarity_name") or "").strip()
            badge_txt = str(sm.get("container_badge") or "").strip()
            cols_txt = _truncate_container_names(sm.get("collections"), max_names=2)
            crates_txt = _truncate_container_names(sm.get("crates"), max_names=2)
            is_sv_meta = bool(sm.get("is_souvenir"))
            attr_parts: List[str] = []
            if rarity_txt:
                attr_parts.append(f"稀有度 `{rarity_txt}`")
            if badge_txt:
                attr_parts.append(f"供给分类：{badge_txt}")
            if cols_txt:
                attr_parts.append(f"收藏品「{cols_txt}」")
            if crates_txt:
                container_kind = "纪念包" if is_sv_meta else "武器箱"
                attr_parts.append(f"{container_kind}「{crates_txt}」")
            attr_summary = " ｜ ".join(attr_parts) if attr_parts else "已匹配基础元数据（暂无收藏品/武器箱分类）"
        else:
            attr_summary = "暂无元数据（可先运行 sync-meta 同步）"
        lines.append(f"- **收藏品/武器箱属性**：{attr_summary}")

        cur_phase = cp_info.get("current_phase") if isinstance(cp_info, dict) else None
        if cp_info.get("available") and isinstance(cur_phase, dict) and cur_phase.get("phase"):
            ph_ret = round(_num_or(cur_phase.get("cum_ret_pct"), 0.0), 1)
            if abs(ph_ret) < 0.05:
                ph_ret = 0.0
            ph_ret_s = f"+{ph_ret:.1f}%" if ph_ret >= 0.0 else f"{ph_ret:.1f}%"
            lines.append(
                f"- **结构变点阶段**：当前处于「{cur_phase['phase']}」（持续 {int(cur_phase.get('duration_days') or 0)} 天，阶段涨跌幅 `{ph_ret_s}`，日波动 `{_num_or(cur_phase.get('volatility_pct'), 0.0):.2f}%`）"
            )
        else:
            lines.append("- **结构变点阶段**：日K样本不足（<20日），暂未识别结构变点")

        cb_info = it.get("chip_behavior") or {}
        if cb_info.get("available"):
            anc = cb_info.get("historical_anchor") or {}
            lines.append(
                f"- **筹码博弈定性**：**{cb_info.get('behavior_label', '-')}**"
                f"（庄家出货可行性 `{cb_info.get('maker_exit_label', '-')}` ｜ "
                f"自然承接 `{cb_info.get('support_absorption_label', '-')}` ｜ "
                f"波段涨幅 `+{_num_or(anc.get('wave_gain_pct'), 0.0):.1f}%` ｜ "
                f"1年分位 `{_num_or(anc.get('pos_1y_pct'), 0.0):.0f}%`）— {cb_info.get('one_line_verdict', '')}"
            )

        if lv.get("stop_loss") is not None:
            rr_entry_s = f"{lv['net_rr_ratio']:.2f}" if lv.get("net_rr_ratio") is not None else "-"
            rr_spot_s = f"{lv['spot_net_rr_ratio']:.2f}" if lv.get("spot_net_rr_ratio") is not None else "-"
            lines.append(
                f"- **差异化止损与双盈亏比**：自适应止损 `{lv['stop_loss']:.2f} 元`（低吸止损 `{lv['stop_loss_net_pct']:+.1f}%` ｜ 现价止损 `{lv['stop_loss_from_spot_net_pct']:+.1f}%`）｜ 低吸净盈亏比 `{rr_entry_s}` ｜ 现价净盈亏比 `{rr_spot_s}`"
            )
        else:
            lines.append("- **差异化止损与双盈亏比**：暂无有效买卖点位")

        lines.append(
            f"- **Qlib 截面五因子**：动量 `{fac.get('alpha_momentum', 0)}` / 收口 `{fac.get('squeeze_breakout', 0)}` / 估值 `{fac.get('value_position', 0)}` / 流动性 `{fac.get('micro_liquidity', 0)}` / 折价 `{fac.get('cross_discount', 0)}`（综合 `{fac_obj.get('qlib_composite', 0)}`）"
        )
        if cone.get("available"):
            lines.append(
                f"- **14D 概率锥 & T+7 回测**：Day+7 净盈概率 `{cone.get('prob_t7_net_profit_pct', '-')}%`、解锁触达 T1 概率 `{cone.get('prob_unlock_hit_t1_pct', '-')}%`、VaR90 `{cone.get('t7_var90_pct', '-')}%`；{bt.get('note', '')}"
            )
        else:
            lines.append(f"- **14D 概率锥 & T+7 回测**：{bt.get('note', '样本不足')}")
        for b in deb.get("bull_case") or []:
            lines.append(f"- **多方论据**：{b}")
        for b in deb.get("bear_case") or []:
            lines.append(f"- **空方论据**：{b}")
        lines.append(f"- **CRO 裁决**：{deb.get('cro_verdict', '-')}")
        lines.append("")

    lines.extend(["---", "", "## 四、持仓池 T+7 状态机与动态止盈防守", ""])
    if holdings:
        lines.extend(
            [
                "| 饰品名称 | 数量 | 买入成本 | 保本价 | 现价 | 扣费净浮盈 | T+7 锁定状态 | 持仓止盈/止损 | 状态机动作 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for it in holdings:
            h = it.get("holding") or {}
            cost_s = f"¥{h['cost_price']:.2f}" if h.get("cost_price") else "-"
            be_s = f"¥{h['breakeven_price']:.2f}" if h.get("breakeven_price") else "-"
            cp_s = f"¥{it['current_price']:.2f}" if it.get("current_price") else "-"
            pnl_s = (
                f"{h['net_pnl_pct']:+.2f}% (¥{h['net_pnl_total']:+.2f})"
                if h.get("net_pnl_pct") is not None and h.get("net_pnl_total") is not None
                else "-"
            )
            lvl_s = (
                f"T1 {h['holding_t1']:.2f} / T2 {h['holding_t2']:.2f} / SL {h['holding_stop']:.2f}"
                if h.get("holding_t1") and h.get("holding_t2") and h.get("holding_stop")
                else "-"
            )
            action_txt = str(h.get("holding_action_label") or "-")
            sell_qty = int(h.get("suggested_sell_qty") or 0)
            keep_qty = int(h.get("suggested_keep_qty") or 0)
            if sell_qty > 0:
                action_txt = f"{action_txt} (卖{sell_qty}/留{keep_qty})"
            h_cb = it.get("chip_behavior") or {}
            if h_cb.get("available") and h_cb.get("behavior_label"):
                action_txt = f"{action_txt} [{h_cb['behavior_label']}]"
            lines.append(
                f"| {_md_cell(it.get('label_cn') or it.get('market_hash_name'))} | {_md_cell(h.get('quantity', 1))} | {_md_cell(cost_s)} | {_md_cell(be_s)} | {_md_cell(cp_s)} | {_md_cell(pnl_s)} | "
                f"{_md_cell(h.get('lock_status_text', '-'))} | {_md_cell(lvl_s)} | **{_md_cell(action_txt)}** |"
            )
    else:
        lines.append("*当前持仓池暂无持仓记录。*")

    # 五、复盘账本与历史信号验证摘要（结构化列表，保持全文共 3 张 Markdown 表格且安全兜底）
    lines.extend(["", "---", "", "## 五、复盘账本与历史信号验证摘要", ""])
    l_sum = ledger.get("summary") or {}
    sv = ledger.get("signal_validation") or {}
    total_trades = int(l_sum.get("total_trades") or 0)
    if total_trades > 0:
        pf_val = l_sum.get("profit_factor")
        pf_s = f"{float(pf_val):.2f}" if pf_val is not None else "∞(无亏损)"
        sr_val = l_sum.get("sharpe_ratio")
        so_val = l_sum.get("sortino_ratio")
        ann_tag = "年化" if l_sum.get("annualized") else "单笔"
        lines.append(
            f"- **平仓实盘统计**：累计平仓 **{total_trades}** 笔（胜 {int(l_sum.get('win_count') or 0)} / 负 {int(l_sum.get('loss_count') or 0)}，"
            f"胜率 `{_num_or(l_sum.get('win_rate_pct'), 0.0):.2f}%`），已实现净盈亏 `¥{_num_or(l_sum.get('realized_net_pnl'), 0.0):+.2f}`。"
        )
        lines.append(
            f"- **风险收益指标**：盈亏比 `{pf_s}` ｜ {ann_tag}夏普 `{f'{float(sr_val):.2f}' if sr_val is not None else '-'}` ｜ "
            f"{ann_tag}索提诺 `{f'{float(so_val):.2f}' if so_val is not None else '-'}` ｜ "
            f"最大回撤 `¥{_num_or(l_sum.get('max_drawdown_cny'), 0.0):.2f}`（`{_num_or(l_sum.get('max_drawdown_pct'), 0.0):.2f}%`，本金基数 `¥{_num_or(l_sum.get('capital_base'), 0.0):.2f}`）。"
        )
    else:
        lines.append("- **平仓实盘统计**：暂无已平仓交易记录。")

    total_sigs = int(sv.get("total_signals") or 0)
    if total_sigs > 0:
        lines.append(
            f"- **历史信号双轨验证覆盖**：累计记录 **{total_sigs}** 条 ｜ "
            f"现价持有已验证 7D `{int(sv.get('evaluated_7d_count') or 0)}` 条 / 14D `{int(sv.get('evaluated_14d_count') or 0)}` 条 ｜ "
            f"7D 内回踩触及低吸区 `{int(sv.get('touched_buy_zone_count') or 0)}` 条（低吸模拟已验证 7D `{int(sv.get('evaluated_bz_7d_count') or 0)}` 条 / 14D `{int(sv.get('evaluated_bz_14d_count') or 0)}` 条）。"
        )
        stats_by_tier = sv.get("stats_by_tier") or {}
        for t_key in ("strong_buy", "buy", "watch", "caution", "avoid"):
            st = stats_by_tier.get(t_key)
            if not st or not int(st.get("count") or 0):
                continue
            wr7 = f"{float(st['win_rate_7d_pct']):.1f}%" if st.get("win_rate_7d_pct") is not None else "-"
            ar7 = f"{float(st['avg_ret_7d_pct']):+.2f}%" if st.get("avg_ret_7d_pct") is not None else "-"
            bz7 = f"{float(st['avg_ret_bz_7d_pct']):+.2f}%" if st.get("avg_ret_bz_7d_pct") is not None else "-"
            lines.append(
                f"  - 【{st.get('tier_label', t_key)}】样本 {int(st['count'])} 条：现价 7D 胜率 `{wr7}` / 均收益 `{ar7}` ｜ 低吸区模拟 7D 均收益 `{bz7}`。"
            )
    else:
        lines.append("- **历史信号双轨验证覆盖**：暂无历史信号验证记录。")

    lines.append("")
    return "\n".join(lines)


def sync_and_archive_signal_report(
    db: Database,
    analysis: Dict[str, Any],
    *,
    client: Any = None,
    reports_dir: Optional[Path | str] = None,
) -> Dict[str, str]:
    """
    将最新投研报告同步覆写到 `reports/latest_signal_report.md` 并按日归档至 `reports/archive/YYYY-MM-DD.md`：
    - 当 `db.db_path != DEFAULT_DB_PATH` 且未传入 `reports_dir` 时，自动隔离写入 `Path(db.db_path).parent / "reports"`，严禁污染生产报告目录；
    - 输出前自动脱敏可能出现的 API Key。
    """
    if reports_dir is not None:
        out_dir = Path(reports_dir)
    else:
        db_resolved = Path(db.db_path).resolve()
        default_resolved = DEFAULT_DB_PATH.resolve()
        if db_resolved != default_resolved:
            out_dir = db_resolved.parent / "reports"
        else:
            out_dir = BASE_DIR / "reports"

    archive_dir = out_dir / "archive"
    out_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    md_text = render_signal_report_md(analysis)
    if client is not None:
        get_key = getattr(client, "get_api_key", None)
        if callable(get_key):
            api_key = get_key()
            if api_key and len(str(api_key)) >= 4 and str(api_key) in md_text:
                masked_fn = getattr(client, "masked_api_key", None)
                masked = masked_fn() if callable(masked_fn) else "****"
                md_text = md_text.replace(str(api_key), masked or "****")

    ts = int((analysis or {}).get("analyzed_at") or time.time())
    date_str = datetime.fromtimestamp(ts, tz=TZ_CN).strftime("%Y-%m-%d")

    latest_path = out_dir / "latest_signal_report.md"
    archive_path = archive_dir / f"{date_str}.md"

    latest_path.write_text(md_text, encoding="utf-8")
    archive_path.write_text(md_text, encoding="utf-8")

    return {
        "latest_path": str(latest_path),
        "archive_path": str(archive_path),
    }

