"""CS2 饰品四维共振量化信号引擎、CRO 一票否决、双池状态机与投研报告生成器。"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cs2_alpha.data.csgo_api_metadata import (
    build_platform_links,
    extract_base_name_en,
    format_skin_meta_summary,
    get_skin_meta_for_mhn,
)
from cs2_alpha.data.db import BASE_DIR, DEFAULT_DB_PATH, Database
from cs2_alpha.data.steamdt_client import sanitize_platform_entry
from cs2_alpha.strategy.backtest_t7 import run_t7_backtest
from cs2_alpha.strategy.changepoints import detect_market_changepoints
from cs2_alpha.strategy.chip_behavior import analyze_chip_behavior, empty_chip_behavior
from cs2_alpha.strategy.factors import (
    _num_or,
    apply_cross_sectional_rank,
    compute_raw_factors,
)
from cs2_alpha.strategy.indicators import (
    calc_atr,
    calc_boll_full,
    calc_macd_full,
    calc_ma_system,
    calc_pivots_and_fib,
    calc_rsi_full,
)
from cs2_alpha.strategy.prob_cone import simulate_t7_price_cone
from cs2_alpha.strategy.scoring_core import (
    ENTRY_TRAP_CODES,
    HORIZON_PROFILES,
    TIER_LABELS,
    TIER_ORDER,
    breakeven_price as _breakeven,
    clamp as _clamp,
    compute_levels as _compute_levels,
    detect_entry_traps,
    evaluate_broad_regime,
    evaluate_cro_veto as _evaluate_cro_veto,
    evaluate_four_dimensions as _evaluate_four_dimensions,
    format_ts_cn as _format_ts_cn,
    net_return_pct as _net_ret_pct,
    normalize_horizon,
    pct_change as _pct_change,
    unit_fee as _unit_fee,
)

from datetime import tzinfo


from cs2_alpha.strategy.holding_state import (
    TZ_LA,
    _USPacificFallbackTZ,
    _is_macd_hist_shrinking,
    compute_holding_state,
    compute_t7_unlock_ts,
)
from cs2_alpha.strategy.report_renderer import (
    _md_cell,
    render_signal_report_md,
    sync_and_archive_signal_report,
)
from cs2_alpha.strategy.scoring_core import TZ_CN


def _parse_ts_seconds(raw_ts: Any) -> Optional[int]:
    """将秒级或毫秒级时间戳归一化为秒级整数。"""
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    try:
        ts_val = int(float(raw_ts))
    except (TypeError, ValueError):
        return None
    if ts_val <= 0:
        return None
    if ts_val > 10**11:
        ts_val //= 1000
    return ts_val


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




def _extract_avg_7d(avg_7d: Any) -> Tuple[Optional[float], Optional[float]]:
    """兼容多种 SteamDT 7日均价结构，提取 (avg_7d_youpin, avg_7d_all)。"""
    if not isinstance(avg_7d, dict) or not avg_7d:
        return None, None

    yp_val: Optional[float] = None
    all_val: Optional[float] = None

    for k in ("YOUPIN", "youpin", "youpinAvgPrice", "avgPriceYoupin"):
        if avg_7d.get(k) is not None:
            try:
                v = float(avg_7d[k])
                if v > 0:
                    yp_val = round(v, 2)
                    break
            except (TypeError, ValueError):
                pass

    for k in ("ALL", "all", "avgPrice", "averagePrice"):
        if avg_7d.get(k) is not None:
            try:
                v = float(avg_7d[k])
                if v > 0:
                    all_val = round(v, 2)
                    break
            except (TypeError, ValueError):
                pass

    data_list = avg_7d.get("dataList") or avg_7d.get("platforms")
    if isinstance(data_list, list):
        for row in data_list:
            if not isinstance(row, dict):
                continue
            plat = str(row.get("platform") or "").upper()
            raw_p = row.get("avgPrice") or row.get("price")
            if raw_p is None:
                continue
            try:
                val = float(raw_p)
            except (TypeError, ValueError):
                continue
            if val <= 0:
                continue
            if plat == "YOUPIN" and yp_val is None:
                yp_val = round(val, 2)
            elif plat in ("ALL", "") and all_val is None:
                all_val = round(val, 2)

    if all_val is None and yp_val is not None:
        all_val = yp_val
    return yp_val, all_val


# evaluate_broad_regime 已抽离至 cs2_alpha.strategy.scoring_core 并在此重导出。






def _select_kline_with_priority(
    db: Database,
    mhn: str,
    special_style: str,
    granularity: str,
    platforms: Tuple[str, ...],
    preloaded: Optional[Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]]] = None,
) -> Optional[Dict[str, Any]]:
    style = str(special_style or "")
    for plat in platforms:
        plat_u = plat.upper()
        if preloaded is not None:
            bucket = preloaded.get((plat_u, granularity))
            if bucket is not None:
                k = bucket.get((mhn, style))
                if k and k.get("points"):
                    return k
                continue
        k = db.get_kline(mhn, platform=plat_u, granularity=granularity, special_style=style)
        if k and k.get("points"):
            return k
    return None


# _compute_levels、_evaluate_four_dimensions、_evaluate_cro_veto 已抽离至 cs2_alpha.strategy.scoring_core 并在此重导出。


def _build_debate(
    *,
    current_price: float,
    broad: Dict[str, Any],
    ma_info: Dict[str, Any],
    macd_info: Dict[str, Any],
    rsi_val: Optional[float],
    boll_info: Dict[str, Any],
    pivots: Dict[str, Any],
    market_snap: Dict[str, Any],
    levels: Dict[str, Any],
    prob_cone: Dict[str, Any],
    backtest_t7: Dict[str, Any],
    vs_note_pct: Optional[float],
    risk_veto: Dict[str, Any],
    skin_meta: Optional[Dict[str, Any]] = None,
    changepoints: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ma_latest = ma_info.get("latest") or {}
    boll_latest = boll_info.get("latest") or {}
    macd_latest = macd_info.get("latest") or {}

    ret_7d = _num_or(pivots.get("ret_7d_pct"), 0.0)
    ret_30d = _num_or(pivots.get("ret_30d_pct"), 0.0)
    alpha_7d = round(ret_7d - _num_or(broad.get("chg_7d_pct"), 0.0), 2)
    pos_1y = _num_or(pivots.get("pos_1y_pct"), 50.0)
    dd_60d = _num_or((pivots.get("s60") or {}).get("drawdown_pct"), 0.0)
    bias_ma20 = _num_or(ma_latest.get("bias_ma20_pct"), 0.0)
    bw_pct = boll_latest.get("bandwidth_pct")
    pct_b = boll_latest.get("pct_b")

    bull_case: List[str] = []
    bear_case: List[str] = []

    bw_str = f"BOLL 带宽 {bw_pct:.1f}%（%B={pct_b:.0f}%）" if bw_pct is not None and pct_b is not None else "短线均线构建支撑"
    bull_case.append(
        f"均线与形态：{ma_info.get('alignment', '结构整理')}，{bw_str}，MACD {macd_latest.get('cross_state', '运行中')}"
        f"（柱体 {_num_or(macd_latest.get('hist'), 0.0):+.2f}）。"
    )
    alpha_disp = round(alpha_7d, 1)
    if abs(alpha_disp) < 0.05:
        alpha_disp = 0.0
    alpha_text = f"跑赢大盘 +{alpha_disp:.1f}%" if alpha_disp >= 0.0 else f"弱于大盘 {alpha_disp:.1f}%"
    bull_case.append(
        f"估值与相对强弱：近 7D {ret_7d:+.1f}%（{alpha_text}），处于近 1 年 {pos_1y:.1f}% 分位，"
        f"距 60D 高点回撤 {dd_60d:+.1f}%。"
    )
    yp_sell_cnt = int(_num_or(market_snap.get("youpin_sell_cnt"), 0.0))
    yp_bid_cnt = int(_num_or(market_snap.get("youpin_bid_cnt"), 0.0))
    yp_spread = market_snap.get("youpin_spread_pct")
    spread_txt = f"{yp_spread:.2f}%" if yp_spread is not None else "N/A"
    bull_case.append(
        f"盘口与盈亏比：悠悠在售 {yp_sell_cnt} 件 / 求购 {yp_bid_cnt} 单（价差 {spread_txt}），"
        f"低吸锚定 {levels['buy_low']:.2f}~{levels['buy_high']:.2f} 元对应 T1 扣费净收益 {levels['t1_net_pct']:+.1f}%、净盈亏比 {levels['net_rr_ratio']:.2f}。"
    )
    if prob_cone.get("available"):
        p7_s = f"{prob_cone['prob_t7_net_profit_pct']:.1f}%" if prob_cone.get("prob_t7_net_profit_pct") is not None else "N/A"
        p1_s = f"{prob_cone['prob_unlock_hit_t1_pct']:.1f}%" if prob_cone.get("prob_unlock_hit_t1_pct") is not None else "N/A"
        bull_case.append(
            f"量化概率验证：Kronos 14D 模拟 Day+7 扣费净盈概率 {p7_s}，"
            f"解锁窗口触达 T1 概率 {p1_s}"
            + (
                f"；T+7 历史回测胜率 {backtest_t7['win_rate_pct']:.1f}%（均盈 {backtest_t7['avg_net_return_pct']:+.1f}%）。"
                if int(backtest_t7.get("trades_count") or 0) > 0 and backtest_t7.get("win_rate_pct") is not None
                else "。"
            )
        )

    rsi_txt = f"{rsi_val:.1f}" if rsi_val is not None else "N/A"
    bear_case.append(
        f"短线拥挤与乖离：现价 {current_price:.2f} 元相对 MA20 乖离 {bias_ma20:+.1f}%，RSI14={rsi_txt}，"
        f"近 30D 累计涨幅 {ret_30d:+.1f}%（跌破 {levels['stop_loss']:.2f} 元需防 {levels['stop_loss_net_pct']:+.1f}% 止损）。"
    )
    note_txt = f"较笔记参考价偏离 {vs_note_pct:+.1f}%，" if vs_note_pct is not None else ""
    var_val = prob_cone.get("t7_var90_pct")
    var_txt = f"Day+7 VaR90 极端下行 {float(var_val):+.1f}%，" if (prob_cone.get("available") and var_val is not None) else ""
    fee_cap_note = f"（单件封顶 ¥{levels['fee_cap_cny']:.0f}）" if (levels.get("fee_cap_cny") or 0.0) > 0.0 else ""
    bear_case.append(
        f"流动性与 T+7 摩擦：{note_txt}{var_txt}国内三平台总在售 {int(_num_or(market_snap.get('total_cn_sell_cnt'), 0.0))} 件，"
        f"买入即锁定 7 天无法止损且卖出扣除 {levels['fee_rate']*100:.1f}%{fee_cap_note} 手续费（现价保本需 {levels['spot_breakeven_price']:.2f} 元）。"
    )
    if risk_veto["warnings"]:
        bear_case.append("盘口与结构警示：" + "；".join(risk_veto["warnings"]) + "。")

    # ByMykel 供给侧属性增强多空论据（P0-4：区分普通款与纪念品款，超长容器名超过 2 个截断）
    if isinstance(skin_meta, dict) and skin_meta:
        collections = skin_meta.get("collections") or []
        crates = skin_meta.get("crates") or []
        is_sv_meta = bool(skin_meta.get("is_souvenir"))
        if is_sv_meta:
            pkg_names = _truncate_container_names(crates, max_names=2, fallback="赛事纪念包")
            if crates:
                bear_case.append(
                    f"供给释放属性：隶属「{pkg_names}」赛事纪念包产出，赛事期间存续释放与流通量相对常规武器箱更受赛程影响。"
                )
        else:
            if skin_meta.get("is_collection_only"):
                col_names = _truncate_container_names(collections, max_names=2, fallback="收藏品序列")
                bull_case.append(
                    f"供给稀缺属性：隶属「{col_names}」纯收藏品序列（无常规武器箱产出），具备稀缺/炼金材料溢价支撑。"
                )
            if crates:
                crate_names = _truncate_container_names(crates, max_names=2, fallback="常规武器箱")
                bear_case.append(
                    f"供给释放属性：由「{crate_names}」武器箱开箱产出，需关注常规开箱增量供应与置换抛压。"
                )

    # 结构变点阶段增强多空论据
    cp_phase = (changepoints or {}).get("current_phase")
    if isinstance(cp_phase, dict) and cp_phase.get("phase"):
        phase_name = str(cp_phase.get("phase") or "")
        dur_days = int(cp_phase.get("duration_days") or 0)
        cum_ret_disp = round(_num_or(cp_phase.get("cum_ret_pct"), 0.0), 1)
        if abs(cum_ret_disp) < 0.05:
            cum_ret_disp = 0.0
        cum_ret_str = f"+{cum_ret_disp:.1f}%" if cum_ret_disp >= 0.0 else f"{cum_ret_disp:.1f}%"

        if phase_name == "横盘吸筹":
            bull_case.append(
                f"结构变点阶段：当前处于「{phase_name}」阶段（持续 {dur_days} 天，阶段涨跌幅 {cum_ret_str}），"
                f"波动收敛且筹码充分换手，利于低吸建仓。"
            )
        elif phase_name == "主升拉盘":
            is_overheated_phase = (
                (rsi_val is not None and float(rsi_val) >= 70.0)
                or bias_ma20 >= 15.0
                or (dur_days >= 18 and cum_ret_disp >= 25.0)
            )
            if is_overheated_phase:
                bear_case.append(
                    f"结构变点阶段：当前「{phase_name}」阶段已持续 {dur_days} 天（累计涨跌幅 {cum_ret_str}），"
                    f"短线偏热且获利盘较厚，谨防高位过热回撤。"
                )
            else:
                bull_case.append(
                    f"结构变点阶段：当前处于健康「{phase_name}」阶段（持续 {dur_days} 天，阶段涨跌幅 {cum_ret_str}），"
                    f"趋势动能稳健且尚未过热，顺势承接有效。"
                )
        elif phase_name == "回调洗盘":
            bear_case.append(
                f"结构变点阶段：当前处于「{phase_name}」阶段（持续 {dur_days} 天，阶段涨跌幅 {cum_ret_str}），"
                f"抛压仍需时间消化，需防惯性下探与 T+7 锁定回撤。"
            )

    return {
        "bull_case": bull_case,
        "bear_case": bear_case,
        "cro_verdict": risk_veto["verdict"],
    }


def _resolve_meta_with_batch(
    db: Database,
    mhn: str,
    meta_batch: Optional[Dict[str, Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """优先从批量 skin_metadata 字典中匹配并按是否 Souvenir 动态格式化，未命中时回退单条多级匹配。"""
    base_name = extract_base_name_en(mhn)
    is_sv = str(mhn or "").strip().startswith("Souvenir ")
    if meta_batch is not None and base_name and base_name in meta_batch:
        return format_skin_meta_summary(meta_batch[base_name], is_souvenir=is_sv)
    return get_skin_meta_for_mhn(db, mhn)


def _compute_breadth_from_klines(
    rows: List[Dict[str, Any]],
    klines_cache: Optional[Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]]],
    db: Database,
) -> Dict[str, Any]:
    """前置轻量计算池内标的 MA20/RSI14 技术广度（零写库副作用），供大盘环境维度评分消费。"""
    total = 0
    above_ma20 = 0
    bull_ma = 0
    overbought = 0

    for row in rows:
        mhn = row["market_hash_name"]
        style = str(row.get("special_style") or "")
        kline = _select_kline_with_priority(db, mhn, style, "day", ("YOUPIN", "BUFF", "ALL"), preloaded=klines_cache)
        pts = (kline or {}).get("points") or []
        closes = [
            float(p["close"])
            for p in pts
            if isinstance(p, dict) and p.get("close") is not None and float(p["close"]) > 0
        ]
        if len(closes) < 2:
            continue
        total += 1
        ma_info = calc_ma_system(closes)
        rsi_val = calc_rsi_full(closes, 14).get("latest")
        ma20_val = (ma_info.get("latest") or {}).get("ma20")
        if ma20_val and closes[-1] > float(ma20_val):
            above_ma20 += 1
        if "多头" in str(ma_info.get("alignment") or ""):
            bull_ma += 1
        if rsi_val is not None and float(rsi_val) >= 70.0:
            overbought += 1

    if total == 0:
        return {
            "total": 0,
            "above_ma20_count": 0,
            "above_ma20_pct": 0.0,
            "bull_ma_count": 0,
            "bull_ma_pct": 0.0,
            "overbought_count": 0,
            "overbought_pct": 0.0,
        }
    return {
        "total": total,
        "above_ma20_count": above_ma20,
        "above_ma20_pct": round(above_ma20 / total * 100.0, 1),
        "bull_ma_count": bull_ma,
        "bull_ma_pct": round(bull_ma / total * 100.0, 1),
        "overbought_count": overbought,
        "overbought_pct": round(overbought / total * 100.0, 1),
    }


def _analyze_item_core(
    db: Database,
    item: Dict[str, Any],
    *,
    broad: Dict[str, Any],
    profile: Dict[str, Any],
    fee_rate: float,
    fee_cap_cny: float = 0.0,
    t7_rule: str = "steam_midnight",
    now_ts: int,
    chart_granularity: str = "day",
    chart_platform_pref: str = "YOUPIN",
    include_chart_series: bool = False,
    include_sim_returns: bool = False,
    skin_meta: Optional[Dict[str, Any]] = None,
    klines_cache: Optional[Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]]] = None,
    snapshots_cache: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    meta_batch: Optional[Dict[str, Dict[str, Any]]] = None,
    lots_by_item: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    dynamics_batch: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
    group_resonance_map: Optional[Dict[str, Dict[str, Any]]] = None,
    nearby_events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    mhn = item["market_hash_name"]
    style = str(item.get("special_style") or "").strip()

    # 1) 日 K 主口径计算基准 (YOUPIN -> BUFF -> ALL)
    calc_kline = _select_kline_with_priority(
        db, mhn, style, "day", ("YOUPIN", "BUFF", "ALL"), preloaded=klines_cache
    )
    raw_calc_points = (calc_kline or {}).get("points") or []
    calc_platform = (calc_kline or {}).get("platform") or "NONE"
    summary_1y = (calc_kline or {}).get("summary") or {}

    hour_kline = _select_kline_with_priority(db, mhn, style, "hour", ("YOUPIN", "BUFF"), preloaded=klines_cache)
    week_kline = _select_kline_with_priority(db, mhn, style, "week", ("YOUPIN", "BUFF"), preloaded=klines_cache)

    # 2) 展示图表 K 线选择（允许 hour/week/BUFF 切换，缺失回退日K）
    pref_plat = (chart_platform_pref or "YOUPIN").upper()
    pref_gran = chart_granularity if chart_granularity in ("hour", "day", "week") else "day"
    plat_order = tuple(dict.fromkeys([pref_plat, "YOUPIN", "BUFF", "ALL"]))
    chart_kline = _select_kline_with_priority(db, mhn, style, pref_gran, plat_order, preloaded=klines_cache)
    if not chart_kline:
        chart_kline = calc_kline
    chart_points = (chart_kline or {}).get("points") or []
    chart_platform = (chart_kline or {}).get("platform") or calc_platform
    chart_gran = (chart_kline or {}).get("granularity") or ("day" if raw_calc_points else pref_gran)

    # 3) 盘口快照读取与特殊款式隔离（P0-5：special_style != "" 严禁混用通用底价快照）
    if snapshots_cache is not None:
        snapshot = snapshots_cache.get((mhn, style))
    else:
        snapshot = db.get_latest_snapshot(mhn, special_style=style)

    has_style_snapshot = snapshot is not None
    raw_platforms = (snapshot or {}).get("platforms") or []
    sanitized_platforms = [sanitize_platform_entry(p) for p in raw_platforms]
    pmap = {p["platform"]: p for p in sanitized_platforms}

    yp_entry = pmap.get("YOUPIN", {})
    bf_entry = pmap.get("BUFF", {})
    c5_entry = pmap.get("C5", {})

    youpin_sell = yp_entry.get("sellPrice")
    youpin_sell_cnt = yp_entry.get("sellCount")
    youpin_bid = yp_entry.get("effectiveBidPrice")
    youpin_bid_anomalous = bool(yp_entry.get("bidAnomalous"))
    youpin_bid_cnt = yp_entry.get("biddingCount")
    youpin_spread_pct = yp_entry.get("spreadPct")

    buff_sell = bf_entry.get("sellPrice")
    buff_sell_cnt = bf_entry.get("sellCount")
    total_cn_sell_cnt = (yp_entry.get("sellCount") or 0) + (bf_entry.get("sellCount") or 0) + (c5_entry.get("sellCount") or 0)

    avg_7d = (snapshot or {}).get("avg_7d") or {}
    avg_7d_youpin, avg_7d_all = _extract_avg_7d(avg_7d)
    snapshot_delta = db.get_snapshot_delta(mhn, special_style=style)
    if dynamics_batch is not None:
        snapshot_dynamics = dynamics_batch.get((mhn, style)) or db.get_snapshot_dynamics(
            mhn, special_style=style, now_ts=now_ts
        )
    else:
        snapshot_dynamics = db.get_snapshot_dynamics(mhn, special_style=style, now_ts=now_ts)

    # 定盘现价：特殊款式强制以款式专属 K 线收盘价定盘
    current_price: Optional[float] = None
    price_platform: Optional[str] = None
    if style:
        hour_pts = (hour_kline or {}).get("points") or []
        use_hour = False
        if hour_pts and raw_calc_points:
            h_ts = _parse_ts_seconds(hour_pts[-1].get("timestamp")) or 0
            d_ts = _parse_ts_seconds(raw_calc_points[-1].get("timestamp")) or 0
            if h_ts > d_ts:
                use_hour = True
        elif hour_pts and not raw_calc_points:
            use_hour = True

        if use_hour and hour_pts:
            current_price = round(float(hour_pts[-1]["close"]), 2)
            h_plat = str((hour_kline or {}).get("platform") or calc_platform or "YOUPIN")
            price_platform = f"{h_plat}(KLINE/STYLE)"
        elif raw_calc_points:
            current_price = round(float(raw_calc_points[-1]["close"]), 2)
            price_platform = f"{calc_platform}(KLINE/STYLE)"
    else:
        if youpin_sell is not None and youpin_sell > 0:
            current_price = round(float(youpin_sell), 2)
            price_platform = "YOUPIN"
        elif buff_sell is not None and buff_sell > 0:
            current_price = round(float(buff_sell), 2)
            price_platform = "BUFF"
        elif raw_calc_points:
            current_price = round(float(raw_calc_points[-1]["close"]), 2)
            price_platform = calc_platform

    # 内存中合成虚拟今日 Shadow Bar（P1-3：绝不写入 kline_cache）
    calc_points = list(raw_calc_points)
    if (not style) and youpin_sell is not None and float(youpin_sell) > 0.0 and calc_points:
        snap_ts = _parse_ts_seconds(yp_entry.get("updateTime") or (snapshot or {}).get("captured_at"))
        last_bar_ts = _parse_ts_seconds(calc_points[-1].get("timestamp"))
        if snap_ts is not None and last_bar_ts is not None and snap_ts > last_bar_ts:
            snap_date = datetime.fromtimestamp(snap_ts, tz=TZ_CN).strftime("%Y-%m-%d")
            last_date = datetime.fromtimestamp(last_bar_ts, tz=TZ_CN).strftime("%Y-%m-%d")
            if snap_date != last_date or (snap_ts - last_bar_ts) > 4 * 3600:
                prev_close = float(calc_points[-1]["close"])
                live_px = float(youpin_sell)
                shadow_bar = {
                    "timestamp": int(snap_ts),
                    "open": round(prev_close, 4),
                    "close": round(live_px, 4),
                    "high": round(max(prev_close, live_px), 4),
                    "low": round(min(prev_close, live_px), 4),
                    "_is_shadow": True,
                }
                calc_points.append(shadow_bar)

    note_ref = item.get("note_ref_price")
    vs_note_pct = _pct_change(current_price, float(note_ref)) if (note_ref and current_price) else None

    # ByMykel 元数据与四平台直达链接（特殊款式无独立快照时，仅提取通用快照 platformItemId，严禁读取价格）
    resolved_skin_meta = skin_meta if skin_meta is not None else _resolve_meta_with_batch(db, mhn, meta_batch)
    link_platforms = raw_platforms
    if style and not link_platforms:
        if snapshots_cache is not None:
            gen_snap = snapshots_cache.get((mhn, ""))
        else:
            gen_snap = db.get_latest_snapshot(mhn, special_style="")
        if isinstance(gen_snap, dict):
            link_platforms = [
                {"platform": p.get("platform"), "platformItemId": p.get("platformItemId")}
                for p in (gen_snap.get("platforms") or [])
                if isinstance(p, dict)
            ]
    platform_links = build_platform_links(mhn, link_platforms)

    latest_data_ts = _parse_ts_seconds((snapshot or {}).get("captured_at")) or _parse_ts_seconds(
        (calc_kline or {}).get("fetched_at")
    )

    market_snap = {
        "youpin_sell": youpin_sell,
        "youpin_sell_cnt": youpin_sell_cnt,
        "youpin_bid": youpin_bid,
        "youpin_bid_cnt": youpin_bid_cnt,
        "youpin_bid_anomalous": youpin_bid_anomalous,
        "youpin_spread_pct": youpin_spread_pct,
        "buff_sell": buff_sell,
        "buff_sell_cnt": buff_sell_cnt,
        "total_cn_sell_cnt": total_cn_sell_cnt,
        "avg_7d_youpin": avg_7d_youpin,
        "avg_7d_all": avg_7d_all,
    }

    degraded_reasons: List[str] = []
    if calc_platform != "YOUPIN":
        degraded_reasons.append(f"日K主口径缺失YOUPIN，当前使用{calc_platform}")
    if chart_platform != pref_plat or chart_gran != pref_gran:
        degraded_reasons.append(f"图表请求({pref_plat}/{pref_gran})无缓存，回退至{chart_platform}/{chart_gran}")

    data_source = {
        "kline_platform": calc_platform,
        "chart_platform": chart_platform,
        "chart_granularity": chart_gran,
        "is_youpin_primary": calc_platform == "YOUPIN",
        "has_hour": bool(hour_kline and hour_kline.get("points")),
        "has_week": bool(week_kline and week_kline.get("points")),
        "has_avg_7d": bool(avg_7d),
        "degraded_reason": "；".join(degraded_reasons) if degraded_reasons else None,
    }

    # 3.5) 轻量 30 日收盘走势序列（供持仓实时收益榜迷你趋势图使用，零额外查询）
    sparkline_closes: List[float] = []
    for pt in calc_points[-30:]:
        c_val = pt.get("close")
        if c_val is not None:
            try:
                cf = float(c_val)
                if math.isfinite(cf) and cf > 0:
                    sparkline_closes.append(round(cf, 2))
            except (TypeError, ValueError):
                pass
    if not sparkline_closes and current_price is not None and float(current_price) > 0:
        sparkline_closes = [round(float(current_price), 2)]

    # 4) 空 K 线 / 缺失现价安全降级路径
    if len(calc_points) < 2 or current_price is None:
        empty_levels = {
            "fee_rate": round(fee_rate, 4),
            "fee_cap_cny": round(max(0.0, float(fee_cap_cny or 0.0)), 2),
            "buy_low": None,
            "buy_high": None,
            "entry_anchor": None,
            "breakout_trigger": None,
            "t1_price": None,
            "t1_net_pct": None,
            "t1_from_spot_net_pct": None,
            "t2_price": None,
            "t2_net_pct": None,
            "t2_from_spot_net_pct": None,
            "stop_loss": None,
            "stop_loss_net_pct": None,
            "stop_loss_from_spot_net_pct": None,
            "breakeven_price": None,
            "entry_breakeven_price": None,
            "spot_breakeven_price": None,
            "net_rr_ratio": None,
            "spot_net_rr_ratio": None,
        }
        empty_backtest = {
            "trades_count": 0,
            "win_rate_pct": None,
            "raw_win_rate_pct": None,
            "avg_net_return_pct": None,
            "worst_t7_mae_pct": None,
            "avg_hold_days": None,
            "lock_days": 8,
            "recent_trades": [],
            "note": "K线数据不足",
        }
        empty_cone = {
            "available": False,
            "days": [],
            "prob_t7_net_profit_pct": None,
            "prob_unlock_hit_t1_pct": None,
            "prob_t7_below_stop_pct": None,
            "t7_var90_pct": None,
        }
        empty_factors = {
            "raw_scores": {
                "alpha_momentum": 0.0,
                "squeeze_breakout": 0.0,
                "value_position": 0.0,
                "micro_liquidity": 0.0,
                "cross_discount": 0.0,
            },
            "metrics": {
                "alpha_7d_pct": 0.0,
                "alpha_14d_pct": 0.0,
                "yp_vs_buff_pct": None,
                "vs_avg7_pct": None,
            },
        }
        holding_info = (
            compute_holding_state(
                item,
                current_price=current_price,
                levels=empty_levels,
                fee_rate=fee_rate,
                fee_cap_cny=fee_cap_cny,
                t7_rule=t7_rule,
                now_ts=now_ts,
                chip_behavior=empty_chip_behavior(),
            )
            if item.get("pool") == "holding"
            else None
        )
        out_degraded: Dict[str, Any] = {
            "id": item["id"],
            "pool": item["pool"],
            "group_name": item.get("group_name") or "",
            "label_cn": item["label_cn"],
            "market_hash_name": mhn,
            "special_style": style,
            "note_ref_price": note_ref,
            "vs_note_pct": vs_note_pct,
            "user_note": item.get("user_note") or "",
            "alert_low": item.get("alert_low"),
            "alert_high": item.get("alert_high"),
            "cost_price": item.get("cost_price"),
            "purchased_at": item.get("purchased_at"),
            "quantity": item.get("quantity", 1),
            "peak_price_since_buy": item.get("peak_price_since_buy"),
            "current_price": current_price,
            "price_platform": price_platform,
            "total_score": 0.0,
            "raw_score": 0.0,
            "signal_tier": "watch",
            "signal_label": "数据不足·待刷新",
            "action_status": "数据不足·待刷新",
            "dist_to_buy_high_pct": None,
            "data_freshness": "unknown",
            "data_updated_at": latest_data_ts,
            "pk_rank": None,
            "dimensions": {"dim_market": 0.0, "dim_kline": 0.0, "dim_liquidity": 0.0, "dim_rr": 0.0},
            "levels": empty_levels,
            "factors": empty_factors,
            "risk_veto": {
                "triggered": False,
                "rules_hit": [],
                "warnings": [f"当前仅采集到 {len(calc_points)} 根日K，需先刷新行情与 K 线缓存"],
                "verdict": f"当前日K仅 {len(calc_points)} 根或缺少现价，数据不足暂不评级。",
            },
            "debate": {
                "bull_case": [f"当前已采集 {len(calc_points)} 根日K，待补齐至少 12 根日K与盘口快照后生成多头论据。"],
                "bear_case": [f"当前日K仅 {len(calc_points)} 根，缺少连续OHLC或实时报价，暂无法量化 T+7 风险。"],
                "cro_verdict": f"数据不足（日K={len(calc_points)} 根），请先点击刷新行情。",
            },
            "holding": holding_info,
            "market_snapshot": market_snap,
            "platforms": sanitized_platforms,
            "avg_7d": avg_7d,
            "snapshot_delta": snapshot_delta,
            "snapshot_dynamics": snapshot_dynamics,
            "chip_behavior": empty_chip_behavior(),
            "data_source": data_source,
            "data_insufficient": True,
            "prob_cone": empty_cone,
            "entry_prob_cone": dict(empty_cone),
            "backtest_t7": empty_backtest,
            "changepoints": {
                "available": False,
                "changepoint_indices": [],
                "changepoint_timestamps": [],
                "segments": [],
                "current_phase": None,
            },
            "skin_meta": resolved_skin_meta,
            "platform_links": platform_links,
            "sparkline_closes": sparkline_closes,
            "_calc_meta": {"above_ma20": False, "bull_ma": False, "overbought": False},
        }
        if holding_info is not None:
            out_degraded.update(holding_info)
        if include_chart_series:
            out_degraded["kline"] = chart_points
            out_degraded["kline_meta"] = {
                "platform": chart_platform,
                "granularity": chart_gran,
                "summary": (chart_kline or {}).get("summary") or {},
                "fetched_at": (chart_kline or {}).get("fetched_at"),
            }
            out_degraded["indicators"] = {
                "ma": {"series": {}, "latest": {}, "alignment": "数据不足"},
                "macd": {"series": {"dif": [], "dea": [], "hist": []}, "latest": None},
                "rsi": {"series": [], "latest": None, "state": "数据不足"},
                "boll": {"series": {"upper": [], "mid": [], "lower": []}, "latest": None},
                "atr": {"atr": None, "atr_pct": None},
                "pivots": {},
                "latest": {},
            }
        return out_degraded

    # 5) 计算基础日 K 技术指标（含内存中虚拟 Shadow Bar）
    calc_closes = [float(p["close"]) for p in calc_points]
    ma_base = calc_ma_system(calc_closes)
    macd_base = calc_macd_full(calc_closes)
    rsi_base = calc_rsi_full(calc_closes, 14)
    boll_base = calc_boll_full(calc_closes, 20, 2.0)
    atr_base = calc_atr(calc_points, 14)
    pivots_base = calc_pivots_and_fib(calc_points, summary_1y=summary_1y)

    rsi_val = rsi_base.get("latest")

    # 6) 双轨买点与三级止盈止损
    levels = _compute_levels(
        current_price=current_price,
        ma_info=ma_base,
        boll_info=boll_base,
        rsi_val=rsi_val,
        atr_info=atr_base,
        pivots=pivots_base,
        youpin_bid=youpin_bid,
        profile=profile,
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
    )

    # 行动语义与距低吸区上沿偏离百分比（先算偏离，待 CRO 核验后再确定最终行动标签）
    buy_high_val = levels.get("buy_high")
    if buy_high_val and float(buy_high_val) > 0.0:
        dist_to_buy_high_pct = round((current_price - float(buy_high_val)) / float(buy_high_val) * 100.0, 2)
        if dist_to_buy_high_pct == 0.0:
            dist_to_buy_high_pct = 0.0
    else:
        dist_to_buy_high_pct = None

    # 7) T+7/T+8 回测 & 双口径 14 天概率锥 & 结构变点检测
    spread_for_bt = float(youpin_spread_pct) if youpin_spread_pct is not None else 2.5
    backtest_lock_days = 7 if str(t7_rule or "steam_midnight") == "exact_168h" else 8
    backtest_t7 = run_t7_backtest(
        calc_points,
        horizon=profile["code"],
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
        spread_pct=spread_for_bt,
        lock_days=backtest_lock_days,
    )

    spot_t1_target = max(float(levels["t1_price"]), current_price * (1.0 + float(profile["tp1_mult"])))
    broad_bias = _num_or(broad.get("regime_bias"), 0.0)

    # 现价追买锥 prob_cone
    prob_cone = simulate_t7_price_cone(
        calc_points,
        current_price=current_price,
        t1_price=spot_t1_target,
        stop_price=float(levels["stop_loss"]),
        broad_regime_bias=broad_bias,
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
        horizon_days=14,
        n_sims=1000,
    )

    # 低吸成交锥 entry_prob_cone（供给 dim_rr 与凯利仓位计算）
    entry_prob_cone = simulate_t7_price_cone(
        calc_points,
        current_price=float(levels["entry_anchor"]),
        t1_price=float(levels["t1_price"]),
        stop_price=float(levels["stop_loss"]),
        broad_regime_bias=broad_bias,
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
        horizon_days=14,
        n_sims=1000,
    )

    changepoints = detect_market_changepoints(calc_points)

    # 8) 四维共振评分 & CRO 一票否决
    is_special_style_no_snap = bool(style) and (not has_style_snapshot)
    dimensions = _evaluate_four_dimensions(
        broad=broad,
        profile=profile,
        ma_info=ma_base,
        macd_info=macd_base,
        rsi_val=rsi_val,
        boll_info=boll_base,
        pivots=pivots_base,
        hour_kline=hour_kline,
        week_kline=week_kline,
        market_snap=market_snap,
        snapshot_delta=snapshot_delta,
        levels=levels,
        entry_prob_cone=entry_prob_cone,
        backtest_t7=backtest_t7,
        is_special_style_no_snap=is_special_style_no_snap,
    )
    raw_score = round(
        dimensions["dim_market"] + dimensions["dim_kline"] + dimensions["dim_liquidity"] + dimensions["dim_rr"],
        1,
    )
    pre_traps = detect_entry_traps(
        current_price=current_price,
        calc_points=calc_points,
        ma_info=ma_base,
        macd_info=macd_base,
        pivots=pivots_base,
        market_snap=market_snap,
        snapshot_delta=snapshot_delta,
        broad=broad,
        backtest_t7=backtest_t7,
    )
    grp_key = str(item.get("group_name") or "").strip() or "默认"
    grp_resonance = (group_resonance_map or {}).get(grp_key) or (group_resonance_map or {}).get("__default__")
    chip_behavior = analyze_chip_behavior(
        current_price=current_price,
        calc_points=calc_points,
        ma_info=ma_base,
        boll_info=boll_base,
        atr_info=atr_base,
        pivots=pivots_base,
        changepoints=changepoints,
        market_snap=market_snap,
        snapshot_dynamics=snapshot_dynamics,
        broad=broad,
        skin_meta=resolved_skin_meta,
        group_resonance=grp_resonance,
        nearby_events=nearby_events,
        entry_traps=pre_traps[0],
        rsi_val=rsi_val,
    )
    risk_veto, total_score, signal_tier, signal_label, data_freshness = _evaluate_cro_veto(
        raw_score=raw_score,
        current_price=current_price,
        market_snap=market_snap,
        ma_info=ma_base,
        pivots=pivots_base,
        levels=levels,
        rsi_val=rsi_val,
        sanitized_platforms=sanitized_platforms,
        vs_note_pct=vs_note_pct,
        is_youpin_primary=(calc_platform == "YOUPIN"),
        prob_cone=prob_cone,
        special_style=style,
        has_style_snapshot=has_style_snapshot,
        latest_data_ts=latest_data_ts,
        now_ts=now_ts,
        calc_points=calc_points,
        macd_info=macd_base,
        snapshot_delta=snapshot_delta,
        broad=broad,
        backtest_t7=backtest_t7,
        chip_behavior=chip_behavior,
        precomputed_traps=pre_traps,
    )

    hit_codes = {r.get("code") for r in (risk_veto.get("rules_hit") or [])}
    if "maker_distribution_risk" in hit_codes:
        action_status = "疑似高位派发·禁止抄底"
    elif any(c in ENTRY_TRAP_CODES for c in hit_codes):
        action_status = "急跌/异动未企稳·暂缓接刀"
    elif buy_high_val and float(buy_high_val) > 0.0:
        if current_price <= float(buy_high_val):
            action_status = "已入低吸区·可分批建仓"
        elif current_price <= float(buy_high_val) * 1.02:
            action_status = "逼近低吸上沿·可挂单等待"
        else:
            action_status = "趋势强势·溢价偏高需挂单等回踩"
    else:
        action_status = "观望等信号"

    # 9) Qlib 原始因子（池内截面稍后统一运行）
    factors_raw = compute_raw_factors(
        pivots=pivots_base,
        ma_info=ma_base,
        macd_info=macd_base,
        rsi_val=rsi_val,
        boll_info=boll_base,
        broad_ret_7d=_num_or(broad.get("chg_7d_pct"), 0.0),
        broad_ret_14d=_num_or(broad.get("chg_14d_pct"), 0.0),
        market_snapshot=market_snap,
    )

    # 10) 多空对抗论据
    debate = _build_debate(
        current_price=current_price,
        broad=broad,
        ma_info=ma_base,
        macd_info=macd_base,
        rsi_val=rsi_val,
        boll_info=boll_base,
        pivots=pivots_base,
        market_snap=market_snap,
        levels=levels,
        prob_cone=prob_cone,
        backtest_t7=backtest_t7,
        vs_note_pct=vs_note_pct,
        risk_veto=risk_veto,
        skin_meta=resolved_skin_meta,
        changepoints=changepoints,
    )

    # 默认剥离 sim_net_returns，避免看板与详情 API JSON 载荷膨胀
    if not include_sim_returns:
        prob_cone.pop("sim_net_returns", None)
        entry_prob_cone.pop("sim_net_returns", None)

    # 11) 持仓状态机（接入多批次独立 T+7、Steam 午夜规则、Ratchet 棘轮与优先顺序）
    item_lots = (lots_by_item or {}).get(int(item["id"])) if item.get("pool") == "holding" else None
    holding_info = (
        compute_holding_state(
            item,
            current_price=current_price,
            levels=levels,
            fee_rate=fee_rate,
            fee_cap_cny=fee_cap_cny,
            t7_rule=t7_rule,
            now_ts=now_ts,
            ma5=(ma_base.get("latest") or {}).get("ma5"),
            rsi14=rsi_val,
            macd_hist_series=(macd_base.get("series") or {}).get("hist"),
            lots=item_lots,
            chip_behavior=chip_behavior,
        )
        if item.get("pool") == "holding"
        else None
    )

    ma20_val = (ma_base.get("latest") or {}).get("ma20")
    above_ma20 = bool(ma20_val and current_price > ma20_val)
    bull_ma = "多头" in str(ma_base.get("alignment") or "")
    overbought = bool(rsi_val is not None and rsi_val >= 70.0)

    out: Dict[str, Any] = {
        "id": item["id"],
        "pool": item["pool"],
        "group_name": item.get("group_name") or "",
        "label_cn": item["label_cn"],
        "market_hash_name": mhn,
        "special_style": style,
        "note_ref_price": note_ref,
        "vs_note_pct": vs_note_pct,
        "user_note": item.get("user_note") or "",
        "alert_low": item.get("alert_low"),
        "alert_high": item.get("alert_high"),
        "cost_price": item.get("cost_price"),
        "purchased_at": item.get("purchased_at"),
        "quantity": item.get("quantity", 1),
        "peak_price_since_buy": (holding_info or {}).get("peak_price_since_buy") or item.get("peak_price_since_buy"),
        "current_price": current_price,
        "price_platform": price_platform,
        "total_score": total_score,
        "raw_score": raw_score,
        "signal_tier": signal_tier,
        "signal_label": signal_label,
        "action_status": action_status,
        "dist_to_buy_high_pct": dist_to_buy_high_pct,
        "data_freshness": data_freshness,
        "data_updated_at": latest_data_ts,
        "pk_rank": None,
        "dimensions": dimensions,
        "levels": levels,
        "factors": factors_raw,
        "risk_veto": risk_veto,
        "debate": debate,
        "holding": holding_info,
        "market_snapshot": market_snap,
        "platforms": sanitized_platforms,
        "avg_7d": avg_7d,
        "snapshot_delta": snapshot_delta,
        "snapshot_dynamics": snapshot_dynamics,
        "chip_behavior": chip_behavior,
        "data_source": data_source,
        "data_insufficient": False,
        "prob_cone": prob_cone,
        "entry_prob_cone": entry_prob_cone,
        "backtest_t7": backtest_t7,
        "changepoints": changepoints,
        "skin_meta": resolved_skin_meta,
        "platform_links": platform_links,
        "sparkline_closes": sparkline_closes,
        "indicators_summary": {
            "ma": ma_base.get("latest") or {},
            "ma_alignment": ma_base.get("alignment"),
            "macd": macd_base.get("latest"),
            "rsi14": rsi_val,
            "rsi_state": rsi_base.get("state"),
            "boll": boll_base.get("latest"),
            "atr": atr_base,
            "pivots": pivots_base,
        },
        "_calc_meta": {"above_ma20": above_ma20, "bull_ma": bull_ma, "overbought": overbought},
    }

    if holding_info is not None:
        out.update(holding_info)

    if include_chart_series:
        if chart_gran == "day" and chart_platform == calc_platform and (not calc_points or not calc_points[-1].get("_is_shadow")):
            ma_chart, macd_chart, rsi_chart, boll_chart = ma_base, macd_base, rsi_base, boll_base
        else:
            c_closes = [float(p["close"]) for p in chart_points]
            ma_chart = calc_ma_system(c_closes)
            macd_chart = calc_macd_full(c_closes)
            rsi_chart = calc_rsi_full(c_closes, 14)
            boll_chart = calc_boll_full(c_closes, 20, 2.0)

        out["kline"] = chart_points
        out["kline_meta"] = {
            "platform": chart_platform,
            "granularity": chart_gran,
            "summary": (chart_kline or {}).get("summary") or {},
            "fetched_at": (chart_kline or {}).get("fetched_at"),
        }
        out["indicators"] = {
            "ma": ma_chart,
            "macd": macd_chart,
            "rsi": rsi_chart,
            "boll": boll_chart,
            "atr": atr_base,
            "pivots": pivots_base,
            "latest": {
                "ma": ma_base.get("latest") or {},
                "ma_alignment": ma_base.get("alignment"),
                "macd": macd_base.get("latest"),
                "rsi14": rsi_val,
                "rsi_state": rsi_base.get("state"),
                "boll": boll_base.get("latest"),
            },
        }

    return out


def _apply_pool_cross_section_and_rank(items: List[Dict[str, Any]], *, assign_pk_rank: bool) -> None:
    """对同池内有效样本执行 Qlib CSRankNorm 截面融合，并按规则排序赋 pk_rank。"""
    valid_items = [it for it in items if not it["data_insufficient"]]
    if valid_items:
        factor_objs = [it["factors"] for it in valid_items]
        apply_cross_sectional_rank(factor_objs)
    for it in items:
        if it["data_insufficient"]:
            it["factors"]["final_scores"] = dict(it["factors"]["raw_scores"])
            it["factors"]["qlib_composite"] = 0.0

    if assign_pk_rank:
        items.sort(
            key=lambda it: (
                not it["data_insufficient"],
                not it["risk_veto"]["triggered"],
                it["total_score"],
                it["factors"].get("qlib_composite", 0.0),
                it["levels"].get("net_rr_ratio") if it["levels"].get("net_rr_ratio") is not None else -999.0,
                -int(it["id"]),
            ),
            reverse=True,
        )
        for idx, it in enumerate(items, start=1):
            it["pk_rank"] = idx


def _preload_batch_caches(
    db: Database,
    rows: List[Dict[str, Any]],
) -> Tuple[
    Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]],
    Dict[Tuple[str, str], Dict[str, Any]],
    Dict[str, Dict[str, Any]],
]:
    """批量预加载 K 线、盘口快照与基础枪皮元数据，显著减少 N+1 SQL 查询。"""
    style_pairs = [(r["market_hash_name"], str(r.get("special_style") or "").strip()) for r in rows]
    snap_pairs = list(style_pairs)
    for r in rows:
        if str(r.get("special_style") or "").strip():
            snap_pairs.append((r["market_hash_name"], ""))

    klines_cache: Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]] = {}
    for plat, gran in (
        ("YOUPIN", "day"),
        ("BUFF", "day"),
        ("ALL", "day"),
        ("YOUPIN", "hour"),
        ("BUFF", "hour"),
        ("YOUPIN", "week"),
        ("BUFF", "week"),
    ):
        klines_cache[(plat, gran)] = db.get_klines_batch(style_pairs, platform=plat, granularity=gran)

    snapshots_cache = db.get_latest_snapshots_batch(snap_pairs)

    base_names = list(
        dict.fromkeys(
            extract_base_name_en(r["market_hash_name"])
            for r in rows
            if extract_base_name_en(r["market_hash_name"])
        )
    )
    meta_batch = db.get_skin_metadata_batch(base_names)
    return klines_cache, snapshots_cache, meta_batch


def _compute_group_resonance(
    all_rows: List[Dict[str, Any]],
    klines_cache: Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]],
    snapshots_cache: Dict[Tuple[str, str], Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """计算观察池与各分组当日涨跌共振统计，区分系统性砸盘与单品独立走弱。"""
    pool_total = 0
    pool_down = 0
    group_stats: Dict[str, Dict[str, int]] = {}

    for row in all_rows:
        mhn = row["market_hash_name"]
        style = str(row.get("special_style") or "").strip()
        grp = str(row.get("group_name") or "").strip() or "默认"

        kline = None
        for plat in ("YOUPIN", "BUFF", "ALL"):
            cand = (klines_cache.get((plat, "day")) or {}).get((mhn, style))
            if cand and cand.get("points"):
                kline = cand
                break
        pts = (kline or {}).get("points") or []
        if not pts:
            continue

        snap = snapshots_cache.get((mhn, style)) or {}
        yp_sell = None
        for p in snap.get("platforms") or []:
            if isinstance(p, dict) and str(p.get("platform") or "").upper() == "YOUPIN":
                yp_sell = p.get("sellPrice")
                break

        chg_pct: Optional[float] = None
        if (not style) and yp_sell is not None and float(yp_sell) > 0.0:
            snap_ts = _parse_ts_seconds(snap.get("captured_at"))
            last_bar_ts = _parse_ts_seconds(pts[-1].get("timestamp"))
            prev_c: Optional[float] = None
            if snap_ts is not None and last_bar_ts is not None and snap_ts > last_bar_ts:
                snap_d = datetime.fromtimestamp(snap_ts, tz=TZ_CN).strftime("%Y-%m-%d")
                last_d = datetime.fromtimestamp(last_bar_ts, tz=TZ_CN).strftime("%Y-%m-%d")
                if snap_d != last_d or (snap_ts - last_bar_ts) > 4 * 3600:
                    prev_c = float(pts[-1]["close"])
            if prev_c is None and len(pts) >= 2:
                prev_c = float(pts[-2]["close"])
            if prev_c and prev_c > 0:
                chg_pct = (float(yp_sell) - prev_c) / prev_c * 100.0
        elif len(pts) >= 2 and float(pts[-2]["close"]) > 0:
            chg_pct = (float(pts[-1]["close"]) - float(pts[-2]["close"])) / float(pts[-2]["close"]) * 100.0

        if chg_pct is None:
            continue
        is_down = chg_pct <= -1.5
        pool_total += 1
        if is_down:
            pool_down += 1
        gs = group_stats.setdefault(grp, {"total": 0, "down": 0})
        gs["total"] += 1
        if is_down:
            gs["down"] += 1

    pool_down_pct = round(pool_down / pool_total * 100.0, 1) if pool_total > 0 else 0.0
    out: Dict[str, Dict[str, Any]] = {
        "__default__": {
            "group_name": "",
            "group_total": pool_total,
            "group_down_count": pool_down,
            "group_down_pct": pool_down_pct,
            "pool_total": pool_total,
            "pool_down_count": pool_down,
            "pool_down_pct": pool_down_pct,
        }
    }
    for grp, st in group_stats.items():
        tot = st["total"]
        dn = st["down"]
        out[grp] = {
            "group_name": grp,
            "group_total": tot,
            "group_down_count": dn,
            "group_down_pct": round(dn / tot * 100.0, 1) if tot > 0 else 0.0,
            "pool_total": pool_total,
            "pool_down_count": pool_down,
            "pool_down_pct": pool_down_pct,
        }
    return out


def _preload_chip_context(
    db: Database,
    all_rows: List[Dict[str, Any]],
    klines_cache: Dict[Tuple[str, str], Dict[Tuple[str, str], Dict[str, Any]]],
    snapshots_cache: Dict[Tuple[str, str], Dict[str, Any]],
    now: int,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """预加载多窗口筹码动态、同组共振统计与近期 ±7 天事件窗口。"""
    style_pairs = [(r["market_hash_name"], str(r.get("special_style") or "").strip()) for r in all_rows]
    dynamics_batch = db.get_snapshot_dynamics_batch(style_pairs)
    group_resonance_map = _compute_group_resonance(all_rows, klines_cache, snapshots_cache)
    dt_now = datetime.fromtimestamp(int(now), tz=TZ_CN)
    start_d = (dt_now - timedelta(days=7)).strftime("%Y-%m-%d")
    end_d = (dt_now + timedelta(days=7)).strftime("%Y-%m-%d")
    nearby_events = db.list_market_events(start_date=start_d, end_date=end_d)
    return dynamics_batch, group_resonance_map, nearby_events


def analyze_market_snapshot(
    db: Database,
    *,
    horizon: Optional[str] = None,
    fee_rate: Optional[float] = None,
    fee_cap_cny: Optional[float] = None,
    t7_rule: Optional[str] = None,
    now_ts: Optional[int] = None,
    persist_signals: bool = False,
) -> Dict[str, Any]:
    """
    全市场大盘评估 + 观察池 PK 排名 + 持仓池 T+7 状态机完整快照分析。
    - 默认 `persist_signals=False` 保持严格只读隔离（GET 展示路由不写入任何数据库表）；
    - 仅在 `persist_signals=True` 时落库信号历史、回填验证与刷新持仓峰值棘轮。
    """
    settings = db.get_settings()
    norm_horizon = normalize_horizon(horizon if horizon is not None else settings.get("horizon"))
    profile = HORIZON_PROFILES[norm_horizon]

    raw_fee = fee_rate if fee_rate is not None else settings.get("fee_rate", 0.02)
    eff_fee = _clamp(float(raw_fee), 0.0, 0.25)

    raw_cap = fee_cap_cny if fee_cap_cny is not None else settings.get("fee_cap_cny", 0.0)
    eff_fee_cap = max(0.0, _num_or(raw_cap, 0.0))

    raw_t7 = t7_rule if t7_rule is not None else settings.get("t7_rule", "steam_midnight")
    eff_t7_rule = str(raw_t7 or "steam_midnight").strip()
    if eff_t7_rule not in ("steam_midnight", "exact_168h"):
        eff_t7_rule = "steam_midnight"

    now = int(now_ts if now_ts is not None else time.time())

    all_rows = db.list_watchlist()
    klines_cache, snapshots_cache, meta_batch = _preload_batch_caches(db, all_rows)
    dynamics_batch, group_resonance_map, nearby_events = _preload_chip_context(
        db, all_rows, klines_cache, snapshots_cache, now
    )
    items_breadth = _compute_breadth_from_klines(all_rows, klines_cache, db)
    lots_by_item: Dict[int, List[Dict[str, Any]]] = {}
    for lot_row in db.list_holding_lots(active_only=True):
        lots_by_item.setdefault(int(lot_row["item_id"]), []).append(lot_row)

    broad_index = db.get_broad("index")
    broad_kline_day = db.get_broad("kline_day")
    broad = evaluate_broad_regime(broad_index, broad_kline_day, items_breadth=items_breadth)

    watch_items: List[Dict[str, Any]] = []
    holding_items: List[Dict[str, Any]] = []

    for row in all_rows:
        analyzed = _analyze_item_core(
            db,
            row,
            broad=broad,
            profile=profile,
            fee_rate=eff_fee,
            fee_cap_cny=eff_fee_cap,
            t7_rule=eff_t7_rule,
            now_ts=now,
            include_chart_series=False,
            include_sim_returns=False,
            klines_cache=klines_cache,
            snapshots_cache=snapshots_cache,
            meta_batch=meta_batch,
            lots_by_item=lots_by_item,
            dynamics_batch=dynamics_batch,
            group_resonance_map=group_resonance_map,
            nearby_events=nearby_events,
        )
        if row.get("pool") == "holding":
            holding_items.append(analyzed)
        else:
            watch_items.append(analyzed)

    _apply_pool_cross_section_and_rank(watch_items, assign_pk_rank=True)
    _apply_pool_cross_section_and_rank(holding_items, assign_pk_rank=False)

    if persist_signals:
        try:
            from cs2_alpha.strategy.ledger import evaluate_signal_history, record_signals_from_analysis

            record_signals_from_analysis(
                db,
                watch_items,
                horizon=norm_horizon,
                fee_rate=eff_fee,
                now_ts=now,
            )
            evaluate_signal_history(db, now_ts=now)
        except ImportError:
            pass

        # 更新持仓峰值棘轮 peak_price_since_buy
        row_by_id = {int(r["id"]): r for r in all_rows}
        for hit in holding_items:
            hid = int(hit["id"])
            new_peak = (hit.get("holding") or {}).get("peak_price_since_buy")
            old_peak = (row_by_id.get(hid) or {}).get("peak_price_since_buy")
            if new_peak is not None:
                if old_peak is None or float(new_peak) > float(old_peak):
                    db.update_watchlist_item(hid, {"peak_price_since_buy": float(new_peak)})

    all_analyzed = watch_items + holding_items
    valid_analyzed = [it for it in all_analyzed if not it["data_insufficient"]]
    total_cnt = len(valid_analyzed)
    if total_cnt > 0:
        above_cnt = sum(1 for it in valid_analyzed if it["_calc_meta"]["above_ma20"])
        bull_cnt = sum(1 for it in valid_analyzed if it["_calc_meta"]["bull_ma"])
        ob_cnt = sum(1 for it in valid_analyzed if it["_calc_meta"]["overbought"])
        broad["breadth"] = {
            "total": total_cnt,
            "above_ma20_count": above_cnt,
            "above_ma20_pct": round(above_cnt / total_cnt * 100.0, 1),
            "bull_ma_count": bull_cnt,
            "bull_ma_pct": round(bull_cnt / total_cnt * 100.0, 1),
            "overbought_count": ob_cnt,
            "overbought_pct": round(ob_cnt / total_cnt * 100.0, 1),
        }

    for it in all_analyzed:
        it.pop("_calc_meta", None)

    locked_cnt = sum(1 for it in holding_items if (it.get("holding") or {}).get("is_locked"))
    unlocked_cnt = sum(
        1
        for it in holding_items
        if (it.get("holding") or {}).get("holding_state") not in (None, "data_incomplete", "locked_hold")
    )
    total_holding_pnl = round(
        sum(float((it.get("holding") or {}).get("net_pnl_total") or 0.0) for it in holding_items),
        2,
    )
    avg_score = (
        round(sum(it["total_score"] for it in watch_items) / len(watch_items), 1)
        if watch_items
        else 0.0
    )

    # 只读附加复盘账本与历史信号验证摘要（不触发写库）
    ledger_payload: Optional[Dict[str, Any]] = None
    try:
        from cs2_alpha.strategy.ledger import build_ledger_payload

        ledger_payload = build_ledger_payload(db, evaluate=False)
    except Exception:
        ledger_payload = None

    return {
        "horizon": norm_horizon,
        "horizon_label": profile["label_cn"],
        "horizon_profile": profile,
        "fee_rate": round(eff_fee, 4),
        "fee_cap_cny": round(eff_fee_cap, 2),
        "t7_rule": eff_t7_rule,
        "analyzed_at": now,
        "settings": settings,
        "broad": broad,
        "watchlist": watch_items,
        "holdings": holding_items,
        "ledger": ledger_payload,
        "summary": {
            "horizon": norm_horizon,
            "horizon_label": profile["label_cn"],
            "watch_count": len(watch_items),
            "holding_count": len(holding_items),
            "strong_buy_count": sum(1 for it in watch_items if it["signal_tier"] == "strong_buy"),
            "buy_count": sum(1 for it in watch_items if it["signal_tier"] in ("strong_buy", "buy")),
            "veto_count": sum(1 for it in watch_items if it["risk_veto"]["triggered"]),
            "locked_count": locked_cnt,
            "unlocked_count": unlocked_cnt,
            "total_holding_pnl": total_holding_pnl,
            "avg_score": avg_score,
        },
    }


def analyze_single_item(
    db: Database,
    item_id: int,
    *,
    horizon: Optional[str] = None,
    fee_rate: Optional[float] = None,
    fee_cap_cny: Optional[float] = None,
    t7_rule: Optional[str] = None,
    granularity: str = "day",
    platform: str = "YOUPIN",
    now_ts: Optional[int] = None,
    skin_meta: Optional[Dict[str, Any]] = None,
    include_sim_returns: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    单品详情分析（严格只读）：
    - 评分、买卖点、止盈止损、T+7回测、双口径概率锥始终以日K（YOUPIN优先）计算；
    - 内部通过全池批量加载与截面融合，确保与观察池 PK 数值完全一致；
    - 默认剥离 `sim_net_returns`，仅 `/api/position-size` 传 `include_sim_returns=True`。
    """
    target_row = db.get_watchlist_item(item_id)
    if not target_row:
        return None

    settings = db.get_settings()
    norm_horizon = normalize_horizon(horizon if horizon is not None else settings.get("horizon"))
    profile = HORIZON_PROFILES[norm_horizon]

    raw_fee = fee_rate if fee_rate is not None else settings.get("fee_rate", 0.02)
    eff_fee = _clamp(float(raw_fee), 0.0, 0.25)

    raw_cap = fee_cap_cny if fee_cap_cny is not None else settings.get("fee_cap_cny", 0.0)
    eff_fee_cap = max(0.0, _num_or(raw_cap, 0.0))

    raw_t7 = t7_rule if t7_rule is not None else settings.get("t7_rule", "steam_midnight")
    eff_t7_rule = str(raw_t7 or "steam_midnight").strip()
    if eff_t7_rule not in ("steam_midnight", "exact_168h"):
        eff_t7_rule = "steam_midnight"

    now = int(now_ts if now_ts is not None else time.time())

    all_rows = db.list_watchlist()
    klines_cache, snapshots_cache, meta_batch = _preload_batch_caches(db, all_rows)
    dynamics_batch, group_resonance_map, nearby_events = _preload_chip_context(
        db, all_rows, klines_cache, snapshots_cache, now
    )
    items_breadth = _compute_breadth_from_klines(all_rows, klines_cache, db)

    broad_index = db.get_broad("index")
    broad_kline_day = db.get_broad("kline_day")
    broad = evaluate_broad_regime(broad_index, broad_kline_day, items_breadth=items_breadth)

    target_pool = target_row.get("pool") or "watch"
    pool_rows = [r for r in all_rows if (r.get("pool") or "watch") == target_pool]
    lots_by_item: Dict[int, List[Dict[str, Any]]] = {}
    if target_pool == "holding":
        lots_by_item[int(item_id)] = db.list_holding_lots(item_id=int(item_id), active_only=True)
    analyzed_pool: List[Dict[str, Any]] = []
    target_out: Optional[Dict[str, Any]] = None

    for row in pool_rows:
        is_target = int(row["id"]) == int(item_id)
        item_res = _analyze_item_core(
            db,
            row,
            broad=broad,
            profile=profile,
            fee_rate=eff_fee,
            fee_cap_cny=eff_fee_cap,
            t7_rule=eff_t7_rule,
            now_ts=now,
            chart_granularity=granularity if is_target else "day",
            chart_platform_pref=platform if is_target else "YOUPIN",
            include_chart_series=is_target,
            include_sim_returns=(include_sim_returns and is_target),
            skin_meta=skin_meta if is_target else None,
            klines_cache=klines_cache,
            snapshots_cache=snapshots_cache,
            meta_batch=meta_batch,
            lots_by_item=lots_by_item,
            dynamics_batch=dynamics_batch,
            group_resonance_map=group_resonance_map,
            nearby_events=nearby_events,
        )
        item_res.pop("_calc_meta", None)
        analyzed_pool.append(item_res)
        if is_target:
            target_out = item_res

    _apply_pool_cross_section_and_rank(analyzed_pool, assign_pk_rank=(target_pool != "holding"))
    if target_out is not None:
        target_out["horizon"] = norm_horizon
        target_out["horizon_label"] = profile["label_cn"]
        target_out["fee_rate"] = round(eff_fee, 4)
        target_out["fee_cap_cny"] = round(eff_fee_cap, 2)
        target_out["t7_rule"] = eff_t7_rule
        target_out["broad"] = broad
    return target_out






