"""CS2 饰品「庄家 × 散户筹码博弈」定性引擎（纯函数、零外部网络与配额消耗）。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from cs2_alpha.strategy.factors import _num_or

CHIP_BEHAVIOR_LABELS: Dict[str, str] = {
    "accumulating": "吸筹筑底",
    "stair_rally": "台阶拉升",
    "healthy_washout": "良性回调·洗盘有承接",
    "retail_dump": "散户砸盘·待测承接",
    "suspected_distribution": "疑似庄家派发/跑路",
    "weak_bleeding": "阴跌无承接",
}

EXIT_FEASIBILITY_LABELS: Dict[str, str] = {
    "low": "低",
    "medium": "中",
    "high": "高",
}

ABSORPTION_LABELS: Dict[str, str] = {
    "strong": "自然承接较强",
    "developing": "承接初现",
    "weak": "承接偏弱",
    "unconfirmed": "待确认·看次日承接",
}

CONFIRMATION_LABELS: Dict[str, str] = {
    "confirmed": "已确认",
    "pending_next_bar": "待次日承接确认",
    "low_sample": "快照样本较少·参考形态",
}


def empty_chip_behavior() -> Dict[str, Any]:
    """数据不足时的筹码博弈安全降级结构。"""
    return {
        "available": False,
        "behavior_code": "accumulating",
        "behavior_label": "数据不足·待观察",
        "maker_exit_feasibility": "low",
        "maker_exit_label": "低",
        "support_absorption": "unconfirmed",
        "support_absorption_label": "待确认",
        "confidence": 0,
        "confirmation_status": "low_sample",
        "confirmation_label": "数据不足",
        "one_line_verdict": "日K或盘口样本不足，暂无法定性筹码博弈状态。",
        "historical_anchor": {
            "high_1y": None,
            "low_1y": None,
            "pos_1y_pct": None,
            "drawdown_from_1y_high_pct": None,
            "wave_gain_pct": None,
            "rally_waves_count": 0,
            "bid_to_sell_val_ratio": None,
        },
        "group_resonance": {},
        "nearby_events": [],
        "evidence": ["当前日K或报价样本不足，先刷新行情后再评估庄家与散户博弈。"],
    }


def _bar_candle_metrics(bar: Dict[str, Any], prev_close: Optional[float] = None) -> Dict[str, float]:
    o = _num_or(bar.get("open"), 0.0)
    c = _num_or(bar.get("close"), 0.0)
    hi = _num_or(bar.get("high"), c)
    lo = _num_or(bar.get("low"), c)
    rng = max(hi - lo, 1e-6)
    lower_shadow = max(0.0, min(o, c) - lo) / rng if hi > lo else 0.0
    upper_shadow = max(0.0, hi - max(o, c)) / rng if hi > lo else 0.0
    body_pct = ((c - o) / o * 100.0) if o > 0 else 0.0
    ret_pct = ((c - prev_close) / prev_close * 100.0) if (prev_close and prev_close > 0) else body_pct
    return {
        "open": o,
        "close": c,
        "high": hi,
        "low": lo,
        "lower_shadow": lower_shadow,
        "upper_shadow": upper_shadow,
        "body_pct": body_pct,
        "ret_pct": ret_pct,
    }


def analyze_chip_behavior(
    *,
    current_price: float,
    calc_points: List[Dict[str, Any]],
    ma_info: Dict[str, Any],
    boll_info: Optional[Dict[str, Any]] = None,
    atr_info: Optional[Dict[str, Any]] = None,
    pivots: Optional[Dict[str, Any]] = None,
    changepoints: Optional[Dict[str, Any]] = None,
    market_snap: Optional[Dict[str, Any]] = None,
    snapshot_dynamics: Optional[Dict[str, Any]] = None,
    broad: Optional[Dict[str, Any]] = None,
    skin_meta: Optional[Dict[str, Any]] = None,
    group_resonance: Optional[Dict[str, Any]] = None,
    nearby_events: Optional[List[Dict[str, Any]]] = None,
    entry_traps: Optional[List[Dict[str, str]]] = None,
    rsi_val: Optional[float] = None,
) -> Dict[str, Any]:
    """
    从庄家出货可行性、散户抛压/情绪与自然承接三维度定性当前盘面：
    - 严禁依赖成交量字段（SteamDT K 线无量），完全以 OHLC + 变点台阶 + 1年空间 + 多窗跨平台快照比例代理；
    - 严格多证据确认“疑似庄家派发/跑路”，避免将一轮初段回踩或散户砸盘误杀。
    """
    cp = float(current_price or 0.0)
    if cp <= 0.0 or len(calc_points) < 2:
        return empty_chip_behavior()

    piv = pivots or {}
    ma_latest = (ma_info or {}).get("latest") or {}
    ma5 = _num_or(ma_latest.get("ma5"), 0.0)
    ma10 = _num_or(ma_latest.get("ma10"), 0.0)
    ma20 = _num_or(ma_latest.get("ma20"), 0.0)
    bias_ma20 = _num_or(ma_latest.get("bias_ma20_pct"), 0.0)
    ma_align = str((ma_info or {}).get("alignment") or "")

    boll_latest = (boll_info or {}).get("latest") or {}
    bw_rank = _num_or(boll_latest.get("bw_percentile_30d"), 50.0)
    atr_pct = _num_or((atr_info or {}).get("atr_pct"), 4.0)

    ret_1d = _num_or(piv.get("ret_1d_pct"), 0.0)
    ret_3d = _num_or(piv.get("ret_3d_pct"), 0.0)
    ret_14d = _num_or(piv.get("ret_14d_pct"), 0.0)
    ret_30d = _num_or(piv.get("ret_30d_pct"), 0.0)
    s10 = piv.get("s10") or {}
    s20 = piv.get("s20") or {}
    s60 = piv.get("s60") or {}
    dd_20d = _num_or(s20.get("drawdown_pct"), 0.0)
    rebound_60d = _num_or(s60.get("rebound_pct"), 0.0)

    high_1y = piv.get("high_1y")
    low_1y = piv.get("low_1y")
    pos_1y_pct = _num_or(piv.get("pos_1y_pct"), 50.0)
    dd_1y_pct = _num_or(piv.get("drawdown_from_1y_high_pct", piv.get("drawdown_1y_pct")), 0.0)

    cp_info = changepoints or {}
    segments = list(cp_info.get("segments") or [])
    cur_phase = cp_info.get("current_phase") if isinstance(cp_info.get("current_phase"), dict) else {}
    cur_phase_name = str(cur_phase.get("phase") or "")
    cur_phase_ret = _num_or(cur_phase.get("cum_ret_pct"), 0.0)

    # 计算本轮波段涨幅与主升台阶轮次
    rally_waves_count = sum(
        1
        for seg in segments
        if isinstance(seg, dict)
        and str(seg.get("phase") or "") == "主升拉盘"
        and _num_or(seg.get("cum_ret_pct"), 0.0) >= 12.0
    )
    wave_gain_candidates = [max(0.0, rebound_60d)]
    if cur_phase_name == "主升拉盘":
        wave_gain_candidates.append(max(0.0, cur_phase_ret))
    wave_gain_pct = round(max(wave_gain_candidates), 1)

    # 盘口与多窗口动态
    ms = market_snap or {}
    yp_sell_cnt = int(_num_or(ms.get("youpin_sell_cnt"), 0.0))
    yp_bid = _num_or(ms.get("youpin_bid"), 0.0)
    yp_bid_cnt = int(_num_or(ms.get("youpin_bid_cnt"), 0.0))
    sell_val_cny = max(cp * yp_sell_cnt, 0.0)
    bid_val_cny = max(yp_bid * yp_bid_cnt, 0.0)
    bid_to_sell_val_ratio = round(bid_val_cny / sell_val_cny, 3) if sell_val_cny > 0 else None

    dyn = snapshot_dynamics or {}
    snap_cnt = int(_num_or(dyn.get("snapshot_count"), 0.0))
    short_w = dyn.get("short_6h") or {}
    day_w = dyn.get("day_24h") or {}
    swing_w = dyn.get("swing_7d") or {}
    cross_dump = bool(dyn.get("cross_platform_dump"))
    bid_rebounding = bool(dyn.get("bid_rebounding"))
    bid_resilient = bool(dyn.get("bid_price_resilient"))

    is_collection_only = bool((skin_meta or {}).get("is_collection_only"))

    # 1) 庄家出货可行性评估（按 ATR 与供给属性自适应）
    #    低波动（ATR<3%）适当下调门槛，高波动/纯收藏品适当放宽，避免把刚起步的一轮行情误报成“出货”
    vol_scale = 0.85 if atr_pct < 3.0 else (1.15 if (atr_pct >= 6.5 or is_collection_only) else 1.0)
    low_gain_cap = 45.0 * vol_scale
    high_gain_floor = 85.0 * vol_scale
    multi_wave_floor = 62.0 * vol_scale

    if (
        (rally_waves_count >= 2 and wave_gain_pct >= multi_wave_floor and pos_1y_pct >= 55.0)
        or (wave_gain_pct >= high_gain_floor and pos_1y_pct >= 65.0)
        or (ret_30d >= 60.0 * vol_scale and bias_ma20 >= 18.0 and pos_1y_pct >= 60.0)
    ):
        maker_exit_feasibility = "high"
    elif (
        (wave_gain_pct < low_gain_cap and rally_waves_count <= 1)
        or (pos_1y_pct < 45.0 and wave_gain_pct < 55.0 * vol_scale)
    ):
        maker_exit_feasibility = "low"
    else:
        maker_exit_feasibility = "medium"

    # 若在售较少且求购承接额极薄（<10%在售货值），即便高位也提示大资金难一次性顺畅派发，但保留中/高评估在evidence中说明
    # 2) 自然承接状态评估（K线影线/均线 + 盘口回流/买一坚挺）
    real_pts = [p for p in calc_points if not bool(p.get("_is_shadow"))]
    last_real = real_pts[-1] if real_pts else calc_points[-1]
    prev_real_c = _num_or(real_pts[-2].get("close"), 0.0) if len(real_pts) >= 2 else None
    last_m = _bar_candle_metrics(last_real, prev_real_c)
    prev2_m = None
    if len(real_pts) >= 3:
        prev2_c = _num_or(real_pts[-3].get("close"), 0.0)
        prev2_m = _bar_candle_metrics(real_pts[-2], prev2_c)

    trap_codes = {str(t.get("code") or "") for t in (entry_traps or []) if isinstance(t, dict)}
    has_shadow_bar = bool(calc_points and calc_points[-1].get("_is_shadow"))
    ma20_held = (ma20 > 0.0 and cp >= ma20 * 0.985)
    ma20_loose_held = (ma20 > 0.0 and cp >= ma20 * 0.97)

    # 判断前一根刚跌但最新日线/盘口出现止跌企稳
    next_bar_stabilized = False
    if prev2_m is not None and prev2_m["ret_pct"] <= -3.5:
        if last_m["close"] >= last_m["open"] or last_m["lower_shadow"] >= 0.35 or (last_m["ret_pct"] >= -1.0 and ma20_held):
            next_bar_stabilized = True

    kline_absorption = (
        (last_m["lower_shadow"] >= 0.40 and ma20_held)
        or next_bar_stabilized
        or (last_m["lower_shadow"] >= 0.32 and last_m["ret_pct"] > -2.5 and ma20_held)
    )
    orderbook_absorption = bid_rebounding or bid_resilient

    # 昨日或最新为光脚大阴线、或跨日仅弱反抽未站回 MA5 且无求购回流
    raw_knife_unsettled = "falling_knife_bar" in trap_codes and not (
        (last_m["lower_shadow"] >= 0.45 and ma20_held) or (next_bar_stabilized and orderbook_absorption)
    )

    if raw_knife_unsettled:
        support_absorption = "unconfirmed"
        confirmation_status = "pending_next_bar"
    elif kline_absorption and (orderbook_absorption or (last_m["lower_shadow"] >= 0.45 and ma20_held)):
        support_absorption = "strong"
        confirmation_status = "confirmed"
    elif kline_absorption or (orderbook_absorption and ma20_loose_held):
        support_absorption = "developing"
        confirmation_status = "confirmed" if snap_cnt >= 2 else "low_sample"
    elif (ma20 > 0.0 and cp < ma20 * 0.97) or "continuous_bleeding" in trap_codes:
        support_absorption = "weak"
        confirmation_status = "confirmed" if snap_cnt >= 2 else "low_sample"
    elif snap_cnt < 2 and ret_1d <= -2.5:
        support_absorption = "unconfirmed"
        confirmation_status = "low_sample"
    else:
        support_absorption = "developing" if ma20_held else "weak"
        confirmation_status = "confirmed" if snap_cnt >= 2 else "low_sample"

    # 3) 提取跨窗口抛压 & 群组共振信息
    short_sell_pct = short_w.get("sell_cnt_pct")
    short_bid_pct = short_w.get("bid_cnt_pct")
    day_sell_pct = day_w.get("sell_cnt_pct")
    day_bid_pct = day_w.get("bid_cnt_pct")
    swing_sell_pct = swing_w.get("sell_cnt_pct")
    swing_bid_pct = swing_w.get("bid_cnt_pct")

    sustained_supply_surge = (
        cross_dump
        or (day_sell_pct is not None and day_sell_pct >= 12.0 and (day_bid_pct is None or day_bid_pct <= -4.0))
        or (swing_sell_pct is not None and swing_sell_pct >= 18.0 and (swing_bid_pct is None or swing_bid_pct <= -5.0))
    )
    short_sell_surge = (
        (short_sell_pct is not None and short_sell_pct >= 5.0)
        or (day_sell_pct is not None and day_sell_pct >= 6.0)
        or ("supply_dump_bid_retreat" in trap_codes)
    )
    short_bid_retreat = (
        (short_bid_pct is not None and short_bid_pct <= -5.0)
        or (day_bid_pct is not None and day_bid_pct <= -6.0)
        or ("supply_dump_bid_retreat" in trap_codes)
    )

    grp = group_resonance or {}
    grp_down_pct = _num_or(grp.get("group_down_pct"), 0.0)
    pool_down_pct = _num_or(grp.get("pool_down_pct"), 0.0)
    broad_diff = _num_or((broad or {}).get("diff_yesterday_ratio_pct"), 0.0)
    is_systemic_pullback = (grp_down_pct >= 50.0) or (pool_down_pct >= 50.0) or (broad_diff <= -1.0)
    is_solo_dump = (not is_systemic_pullback) and grp.get("group_total", 0) >= 2 and grp_down_pct <= 25.0

    # 4) 6 类盘面行为状态机（宁缺毋滥，严格分级）
    ev_dist_1 = (maker_exit_feasibility == "high")
    ev_dist_2 = (
        ("upper_shadow_distribution" in trap_codes)
        or sustained_supply_surge
        or (is_solo_dump and short_sell_surge and ret_1d <= -3.5)
    )
    ev_dist_3 = (
        (support_absorption in ("weak", "unconfirmed"))
        and (
            (ma10 > 0.0 and cp < ma10)
            or (ma20 > 0.0 and cp < ma20)
            or bool(trap_codes & {"falling_knife_bar", "continuous_bleeding", "upper_shadow_distribution"})
        )
    )

    is_bull_context = (
        (ma10 > 0.0 and ma20 > 0.0 and ma10 >= ma20 * 0.995)
        or cur_phase_name in ("主升拉盘", "回调洗盘")
        or ret_30d >= 8.0
    )

    if ev_dist_1 and ev_dist_2 and ev_dist_3:
        behavior_code = "suspected_distribution"
    elif (
        ("falling_knife_bar" in trap_codes)
        or ("supply_dump_bid_retreat" in trap_codes)
        or (ret_1d <= -3.5 and ma5 > 0.0 and cp < ma5 and (short_sell_surge or short_bid_retreat))
    ) and (is_bull_context or maker_exit_feasibility != "high") and (cp >= ma20 * 0.96 if ma20 > 0 else True):
        behavior_code = "retail_dump"
    elif (
        is_bull_context
        and (-18.0 <= dd_20d <= -2.0 or ret_3d <= -2.0 or has_shadow_bar)
        and ma20_loose_held
        and support_absorption in ("strong", "developing")
        and maker_exit_feasibility != "high"
    ):
        behavior_code = "healthy_washout"
    elif (
        ("continuous_bleeding" in trap_codes)
        or (ma20 > 0.0 and cp < ma20 * 0.97 and (ret_14d <= -8.0 or "空头" in ma_align) and support_absorption == "weak")
    ):
        behavior_code = "weak_bleeding"
    elif (
        (ma5 > 0.0 and ma20 > 0.0 and cp > ma5 and ma5 >= ma20 and ret_14d > 3.0)
        or (ma10 > 0.0 and ma20 > 0.0 and cp > ma10 > ma20 and ret_14d > 4.0)
    ) and not (trap_codes & {"falling_knife_bar", "continuous_bleeding"}):
        behavior_code = "stair_rally"
    elif (
        pos_1y_pct <= 52.0
        or bw_rank <= 35.0
        or (abs(bias_ma20) <= 6.5 and abs(ret_14d) <= 9.0)
    ):
        behavior_code = "accumulating"
    elif is_bull_context:
        behavior_code = "healthy_washout" if dd_20d <= -2.0 else "stair_rally"
    else:
        behavior_code = "weak_bleeding" if support_absorption == "weak" else "accumulating"

    # 5) 置信度计算
    conf = 58
    if snap_cnt >= 4:
        conf += 10
    elif snap_cnt >= 2:
        conf += 5
    if len(real_pts) >= 20:
        conf += 8
    if behavior_code == "suspected_distribution":
        conf += 14
    elif behavior_code == "retail_dump" and maker_exit_feasibility == "low":
        conf += 10
    elif behavior_code == "healthy_washout" and support_absorption == "strong":
        conf += 12
    elif behavior_code == "stair_rally" and "多头" in ma_align:
        conf += 10
    if confirmation_status in ("pending_next_bar", "low_sample"):
        conf -= 6
    conf = max(35, min(95, int(conf)))

    # 6) 生成清晰人话证据链与一句定性
    evidence: List[str] = []
    evidence.append(
        f"庄家出货可行性【{EXIT_FEASIBILITY_LABELS[maker_exit_feasibility]}】：本轮波段涨幅 +{wave_gain_pct:.1f}%、"
        f"主升台阶 {rally_waves_count} 轮，处于近1年价格分位 {pos_1y_pct:.0f}%（距1年高点 {dd_1y_pct:+.1f}%）。"
    )
    if short_w.get("available") or day_w.get("available"):
        ref_w = short_w if short_w.get("available") else day_w
        ref_tag = f"{ref_w['window_hours']}h"
        sc_p = ref_w.get("sell_cnt_pct")
        bc_p = ref_w.get("bid_cnt_pct")
        tot_p = ref_w.get("total_sell_cnt_pct")
        evidence.append(
            f"盘口流（{ref_tag}）：悠悠在售 {f'{sc_p:+.1f}%' if sc_p is not None else '--'}、"
            f"求购 {f'{bc_p:+.1f}%' if bc_p is not None else '--'}、三平台总在售 {f'{tot_p:+.1f}%' if tot_p is not None else '--'}"
            f"{'（跨平台同步增供）' if cross_dump else ''}。"
        )
    else:
        evidence.append(
            f"盘口快照仅 {snap_cnt} 条，暂以 K 线形态与当前在售({yp_sell_cnt}件)/求购({yp_bid_cnt}单)深度评估。"
        )

    abs_parts: List[str] = []
    if last_m["lower_shadow"] >= 0.35:
        abs_parts.append(f"下影占比 {last_m['lower_shadow'] * 100:.0f}%")
    if ma20 > 0:
        abs_parts.append("守住 MA20" if ma20_held else "失守 MA20")
    if bid_rebounding:
        abs_parts.append("求购单止跌回流")
    if bid_resilient:
        abs_parts.append("买一价抗跌收窄价差")
    evidence.append(
        f"自然承接【{ABSORPTION_LABELS[support_absorption]}】：{'、'.join(abs_parts) if abs_parts else '暂无明显承接信号'}。"
    )

    if grp.get("group_total", 0) >= 2 or abs(broad_diff) >= 0.8:
        evidence.append(
            f"板块联动：大盘日变动 {broad_diff:+.2f}%，同组下跌占比 {grp_down_pct:.0f}%（{grp.get('group_down_count', 0)}/{grp.get('group_total', 0)}）"
            + ("，偏群体回调拖累。" if is_systemic_pullback else "，属个品独立波动。")
        )

    ev_list = list(nearby_events or [])
    if ev_list:
        ev_txt = "、".join(f"{e.get('event_date', '')} {e.get('title', '')}".strip() for e in ev_list[:2])
        evidence.append(f"近期事件窗口：{ev_txt}。")

    verdict_map = {
        "accumulating": "低位/缩量整固吸筹阶段，耐心逢低潜伏等待放量催化。",
        "stair_rally": "多头台阶稳步拉升，筹码消化健康，持仓顺势、空仓等回踩。",
        "healthy_washout": "上升途中良性洗盘且已现自然承接，回调消化浮筹后利于分批低吸。",
        "retail_dump": "急跌伴随散户恐慌/获利盘出逃，但庄家高度与容量不足以跑路；T+7 下切忌首日盲接，盯紧次日承接。",
        "suspected_distribution": "高位多轮拉升后出现放量长上影/跨平台抛压且缺乏承接，高度警惕庄家派发，禁止抄底。",
        "weak_bleeding": "空头排列下持续阴跌且求购退潮，缺乏大资金承接，规避观望为主。",
    }

    return {
        "available": True,
        "behavior_code": behavior_code,
        "behavior_label": CHIP_BEHAVIOR_LABELS[behavior_code],
        "maker_exit_feasibility": maker_exit_feasibility,
        "maker_exit_label": EXIT_FEASIBILITY_LABELS[maker_exit_feasibility],
        "support_absorption": support_absorption,
        "support_absorption_label": ABSORPTION_LABELS[support_absorption],
        "confidence": conf,
        "confirmation_status": confirmation_status,
        "confirmation_label": CONFIRMATION_LABELS[confirmation_status],
        "one_line_verdict": verdict_map[behavior_code],
        "historical_anchor": {
            "high_1y": round(float(high_1y), 2) if high_1y is not None else None,
            "low_1y": round(float(low_1y), 2) if low_1y is not None else None,
            "pos_1y_pct": round(pos_1y_pct, 1),
            "drawdown_from_1y_high_pct": round(dd_1y_pct, 1),
            "wave_gain_pct": wave_gain_pct,
            "rally_waves_count": rally_waves_count,
            "bid_to_sell_val_ratio": bid_to_sell_val_ratio,
        },
        "group_resonance": {
            "group_name": grp.get("group_name") or "",
            "group_total": int(grp.get("group_total") or 0),
            "group_down_count": int(grp.get("group_down_count") or 0),
            "group_down_pct": round(grp_down_pct, 1),
            "pool_down_pct": round(pool_down_pct, 1),
            "is_systemic_pullback": is_systemic_pullback,
        },
        "nearby_events": ev_list[:3],
        "evidence": evidence[:5],
    }
