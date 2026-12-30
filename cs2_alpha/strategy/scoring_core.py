"""共享量化打分核：统一实盘信号引擎（signal_engine）与 Walk-Forward 回测（walkforward）的大盘五态、四维打分、ATR 点位与 CRO 风控逻辑。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from cs2_alpha.strategy.factors import (
    _num_or,
    compute_raw_factors,
    piecewise_linear,
    score_kline_long_deltas,
    score_kline_short_deltas,
    score_liquidity_components,
)
from cs2_alpha.strategy.indicators import (
    calc_atr,
    calc_boll_full,
    calc_ma_system,
    calc_macd_full,
    calc_pivots_and_fib,
    calc_rsi_full,
    sma_series,
)

TZ_CN = timezone(timedelta(hours=8))

# 校准后的持仓周期模板（P1-1）
HORIZON_PROFILES: Dict[str, Dict[str, Any]] = {
    "short": {
        "code": "short",
        "label_cn": "短线 (7~15天)",
        "max_hold_days": 14,
        "tp1_mult": 0.07,
        "tp1_atr_mult": 1.6,
        "tp2_mult": 0.13,
        "tp2_atr_mult": 2.6,
        "sl_atr_mult": 1.5,
        "sl_max_pct": 0.085,
        "kline_short_weight": 0.65,
        "kline_long_weight": 0.35,
        "prob_focus": "聚焦 Day+7 净盈概率与 10D 触达 T1",
    },
    "swing": {
        "code": "swing",
        "label_cn": "短中波段 (7~30天)",
        "max_hold_days": 25,
        "tp1_mult": 0.11,
        "tp1_atr_mult": 2.0,
        "tp2_mult": 0.20,
        "tp2_atr_mult": 3.5,
        "sl_atr_mult": 1.9,
        "sl_max_pct": 0.115,
        "kline_short_weight": 0.50,
        "kline_long_weight": 0.50,
        "prob_focus": "聚焦 Day+7~14 解锁触达 T1 与 VaR90",
    },
    "mid": {
        "code": "mid",
        "label_cn": "中线 (1~3个月)",
        "max_hold_days": 50,
        "tp1_mult": 0.17,
        "tp1_atr_mult": 2.6,
        "tp2_mult": 0.32,
        "tp2_atr_mult": 4.6,
        "sl_atr_mult": 2.4,
        "sl_max_pct": 0.15,
        "kline_short_weight": 0.30,
        "kline_long_weight": 0.70,
        "prob_focus": "聚焦 Day+7 下行风险过滤 (t7_var90_pct)",
    },
}

TIER_ORDER: Dict[str, int] = {
    "avoid": 0,
    "caution": 1,
    "watch": 2,
    "buy": 3,
    "strong_buy": 4,
}

TIER_LABELS: Dict[str, str] = {
    "strong_buy": "强烈推荐低吸",
    "buy": "建议分批低吸",
    "watch": "观望等回踩",
    "caution": "偏热谨防回撤",
    "avoid": "高危规避",
}


def normalize_horizon(horizon: Optional[str]) -> str:
    """统一持仓周期参数，兼容 medium 与 mid。"""
    h = (horizon or "").strip().lower()
    if h == "short":
        return "short"
    if h in ("mid", "medium"):
        return "mid"
    return "swing"


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def pct_change(now: Optional[float], ref: Optional[float]) -> Optional[float]:
    if now is None or ref is None or ref <= 0:
        return None
    return round((float(now) - float(ref)) / float(ref) * 100.0, 2)


def unit_fee(sell_price: float, fee_rate: float, fee_cap_cny: float = 0.0) -> float:
    """计算单件卖出扣费金额（支持封顶上限）。"""
    eff_fee = clamp(float(fee_rate), 0.0, 0.99)
    raw_fee = float(sell_price) * eff_fee
    cap = float(fee_cap_cny or 0.0)
    return min(raw_fee, cap) if cap > 0.0 else raw_fee


def breakeven_price(price: float, fee_rate: float, fee_cap_cny: float = 0.0) -> float:
    """计算卖出保本价（兼容比例费率与单件封顶手续费）。"""
    eff_fee = clamp(float(fee_rate), 0.0, 0.99)
    cap = float(fee_cap_cny or 0.0)
    uncapped = float(price) / max(1.0 - eff_fee, 0.01)
    if cap > 0.0 and uncapped * eff_fee > cap:
        return round(float(price) + cap, 2)
    return round(uncapped, 2)


def net_return_pct(sell_price: float, buy_price: float, fee_rate: float, fee_cap_cny: float = 0.0) -> float:
    """计算扣除比例手续费（及单件封顶上限）后的净收益率%。"""
    if buy_price <= 0:
        return 0.0
    net_proceeds = float(sell_price) - unit_fee(float(sell_price), fee_rate, fee_cap_cny)
    return round((net_proceeds - float(buy_price)) / float(buy_price) * 100.0, 2)


def format_ts_cn(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), tz=TZ_CN).strftime("%Y-%m-%d %H:%M")


def evaluate_broad_regime(
    broad_index: Optional[Dict[str, Any]],
    broad_kline_day: Optional[Dict[str, Any]],
    items_breadth: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """评估 CS2 大盘环境五态（显式覆盖 72<=RSI<78 边界）+ 均线/涨跌/24H分时/广度统计。"""
    bi = broad_index or {}
    bk = broad_kline_day or {}
    pts = bk.get("points") or []

    closes = [float(p["close"]) for p in pts if p.get("close") is not None]
    highs = [float(p["high"]) for p in pts if p.get("high") is not None]
    lows = [float(p["low"]) for p in pts if p.get("low") is not None]

    idx_raw = bi.get("broadMarketIndex")
    if idx_raw is not None and float(idx_raw) > 0:
        index_now = round(float(idx_raw), 2)
    elif closes:
        index_now = round(closes[-1], 2)
    else:
        index_now = 0.0

    diff_yesterday = round(float(bi.get("diffYesterday")), 2) if bi.get("diffYesterday") is not None else None
    diff_ratio = round(float(bi.get("diffYesterdayRatio")), 2) if bi.get("diffYesterdayRatio") is not None else None

    ma5 = round(sma_series(closes, 5)[-1], 2) if len(closes) >= 5 and sma_series(closes, 5)[-1] is not None else None
    ma10 = round(sma_series(closes, 10)[-1], 2) if len(closes) >= 10 and sma_series(closes, 10)[-1] is not None else None
    ma20 = round(sma_series(closes, 20)[-1], 2) if len(closes) >= 20 and sma_series(closes, 20)[-1] is not None else None

    high_20d = round(max(highs[-20:]), 2) if highs else index_now
    low_20d = round(min(lows[-20:]), 2) if lows else index_now
    drawdown_20d = pct_change(index_now, high_20d) or 0.0
    rebound_20d = pct_change(index_now, low_20d) or 0.0

    def _chg_n(k: int) -> float:
        if not closes or index_now <= 0:
            return 0.0
        ref = closes[-k] if len(closes) >= k else closes[0]
        return pct_change(index_now, ref) or 0.0

    chg_3d = _chg_n(4)
    chg_7d = _chg_n(8)
    chg_14d = _chg_n(15)

    rsi_res = calc_rsi_full(closes, 14) if closes else {"latest": None}
    rsi14 = rsi_res.get("latest")

    hist_raw = bi.get("historyMarketIndexList") or []
    hist_pts: List[List[float]] = []
    for row in hist_raw:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            try:
                ts_v = int(float(row[0]))
                if ts_v > 10**11:
                    ts_v //= 1000
                val_v = float(row[1])
                if val_v > 0:
                    hist_pts.append([ts_v, round(val_v, 2)])
            except (TypeError, ValueError):
                continue

    if hist_pts:
        vals_24h = [x[1] for x in hist_pts]
        low_24h = min(vals_24h)
        high_24h = max(vals_24h)
        reb_intra = pct_change(index_now, low_24h) or 0.0
        chg_24h = pct_change(index_now, vals_24h[0]) or 0.0
        intraday_24h = {
            "low": round(low_24h, 2),
            "high": round(high_24h, 2),
            "rebound_from_intraday_low_pct": reb_intra,
            "chg_24h_pct": chg_24h,
            "points": hist_pts,
        }
    else:
        reb_intra = 0.0
        intraday_24h = {
            "low": index_now or None,
            "high": index_now or None,
            "rebound_from_intraday_low_pct": 0.0,
            "chg_24h_pct": 0.0,
            "points": [],
        }

    bias_ma20 = ((index_now - ma20) / ma20 * 100.0) if (ma20 and ma20 > 0 and index_now > 0) else 0.0
    bull_aligned = (
        ma5 is not None
        and ma10 is not None
        and ma20 is not None
        and ((index_now > ma5 > ma10 > ma20) or (index_now > ma10 > ma20 and chg_7d > 2.0))
    )

    # 五态判定（显式覆盖 72 <= RSI14 < 78 边界 + 第6条安全兜底）
    if bull_aligned and (rsi14 is not None and rsi14 < 72.0) and drawdown_20d > -2.5:
        regime_code = "bull_trend"
        regime_cn = "多头主升"
        regime_bias = 0.7
        base_market_score = 18.0
        regime_hint = (
            f"指数 {index_now:.2f} 稳站 MA5({ma5:.2f})/MA10({ma10:.2f})/MA20({ma20:.2f}) 上方，"
            f"近7日 {chg_7d:+.2f}%、RSI14={rsi14:.1f} 未过热，顺势分批低吸容错率高。"
        )
    elif (
        ma20 is not None
        and index_now > ma20 * 1.10
        and (rsi14 is not None and rsi14 >= 78.0)
        and chg_14d >= 15.0
        and reb_intra < 0.6
    ):
        regime_code = "overheated_top"
        regime_cn = "高位过热钝化"
        regime_bias = -0.2
        base_market_score = 10.5
        regime_hint = (
            f"指数偏离 MA20 达 +{bias_ma20:.1f}%、14日涨幅 {chg_14d:+.2f}% 且 RSI14={rsi14:.1f} 钝化，"
            f"分时反弹仅 {reb_intra:+.2f}%，警惕获利盘回吐，严控追高。"
        )
    elif bull_aligned and (rsi14 is not None and 72.0 <= rsi14 < 78.0):
        # 显式补齐 72 <= RSI < 78 偏热过渡边界，不再漏入兜底分支
        if drawdown_20d <= -0.5 or reb_intra >= 0.6:
            regime_code = "pullback_stabilize"
            regime_cn = "强势回踩企稳"
            regime_bias = 0.3
            base_market_score = 14.0
            regime_hint = (
                f"指数 {index_now:.2f} 处于多头排列但 RSI14={rsi14:.1f}（72~78 偏热区间），"
                f"当前浅回踩 {drawdown_20d:+.2f}%（24H 自低点反弹 {reb_intra:+.2f}%），宜等均线承接确认。"
            )
        elif bias_ma20 >= 8.0 or chg_14d >= 12.0:
            regime_code = "overheated_top"
            regime_cn = "高位过热钝化"
            regime_bias = -0.1
            base_market_score = 11.5
            regime_hint = (
                f"指数多头加速且 RSI14={rsi14:.1f} 已进入 72~78 高位预警带（乖离 +{bias_ma20:.1f}%、14日 {chg_14d:+.2f}%），"
                "警惕随时回踩均线，严控追高。"
            )
        else:
            regime_code = "bull_trend"
            regime_cn = "多头主升·偏热预警"
            regime_bias = 0.4
            base_market_score = 15.5
            regime_hint = (
                f"指数 {index_now:.2f} 维持多头排列（近7日 {chg_7d:+.2f}%），但 RSI14={rsi14:.1f} 进入 72~78 偏热预警带，"
                "建议低吸为主、避免右侧大幅追高。"
            )
    elif (
        ma10 is not None
        and ma20 is not None
        and index_now > ma20
        and ma10 > ma20
        and (reb_intra >= 0.6 or (-6.0 <= drawdown_20d <= -0.5))
    ):
        regime_code = "pullback_stabilize"
        regime_cn = "强势回踩企稳"
        if rsi14 is not None and rsi14 >= 73.0:
            regime_bias = 0.3
            base_market_score = 14.0
            regime_hint = (
                f"指数 {index_now:.2f} 站稳 MA10({ma10:.2f})/MA20({ma20:.2f})，24H 自低点反弹 {reb_intra:+.2f}%，"
                f"但 RSI14={rsi14:.1f} 偏热，属强势上升途中的浅回踩，防再次回踩均线。"
            )
        else:
            regime_bias = 0.5
            base_market_score = 16.0
            rsi_txt = f"{rsi14:.1f}" if rsi14 is not None else "N/A"
            regime_hint = (
                f"指数回踩 20D 高点 {drawdown_20d:+.2f}% 后在 MA10/MA20 上方企稳（24H 反弹 {reb_intra:+.2f}%，RSI14={rsi_txt}），"
                f"具备波段承接基础。"
            )
    elif ma20 is not None and (-4.0 <= bias_ma20 <= 4.0) and abs(chg_7d) <= 4.0:
        regime_code = "sideways_range"
        regime_cn = "震荡筑底整固"
        regime_bias = 0.0
        base_market_score = 12.5
        regime_hint = (
            f"指数围绕 MA20({ma20:.2f}) 窄幅震荡（偏离 {bias_ma20:+.2f}%，7日 {chg_7d:+.2f}%），"
            f"建议聚焦布林收口与高性价比回踩低吸标的。"
        )
    elif ma20 is not None and index_now < ma20 and (
        chg_7d < -3.0 or (ma5 is not None and ma10 is not None and ma5 < ma10 < ma20)
    ):
        regime_code = "bear_risk"
        regime_cn = "空头破位下行"
        regime_bias = -0.8
        base_market_score = 5.5
        regime_hint = (
            f"指数 {index_now:.2f} 跌破 MA20({ma20:.2f}) 且近7日 {chg_7d:+.2f}%，空头压制明显，"
            f"T+7 锁仓期间容错率极低，建议收缩仓位、严守止损。"
        )
    else:
        if ma20 is not None and index_now < ma20:
            regime_code = "bear_risk"
            regime_cn = "空头破位下行"
            regime_bias = -0.5
            base_market_score = 7.5
            regime_hint = f"指数 {index_now:.2f} 位于 MA20({ma20:.2f}) 下方，情绪偏弱，优先防守。"
        elif chg_7d > 2.0:
            regime_code = "pullback_stabilize"
            regime_cn = "强势回踩企稳"
            regime_bias = 0.2
            base_market_score = 13.5
            regime_hint = f"短线样本尚短，指数近7日录得 {chg_7d:+.2f}% 偏强修复，保持低吸不追高。"
        else:
            regime_code = "sideways_range"
            regime_cn = "震荡筑底整固"
            regime_bias = 0.0
            base_market_score = 12.5
            regime_hint = "大盘暂按震荡整固格局对待，严格精选高流动性与低位收口标的。"

    breadth = items_breadth or {
        "total": 0,
        "above_ma20_count": 0,
        "above_ma20_pct": 0.0,
        "bull_ma_count": 0,
        "bull_ma_pct": 0.0,
        "overbought_count": 0,
        "overbought_pct": 0.0,
    }

    return {
        "index_now": index_now,
        "update_time_cn": format_ts_cn(bi.get("updateTime")),
        "diff_yesterday": diff_yesterday,
        "diff_yesterday_ratio_pct": diff_ratio,
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "high_20d": high_20d,
        "low_20d": low_20d,
        "drawdown_from_20d_high_pct": drawdown_20d,
        "rebound_from_20d_low_pct": rebound_20d,
        "chg_3d_pct": chg_3d,
        "chg_7d_pct": chg_7d,
        "chg_14d_pct": chg_14d,
        "rsi14": rsi14,
        "intraday_24h": intraday_24h,
        "kline_points": pts,
        "summary_1y": bk.get("summary") or {},
        "regime_code": regime_code,
        "regime_cn": regime_cn,
        "regime_hint": regime_hint,
        "regime_bias": regime_bias,
        "base_market_score": base_market_score,
        "breadth": breadth,
    }


def compute_levels(
    *,
    current_price: float,
    ma_info: Dict[str, Any],
    boll_info: Dict[str, Any],
    rsi_val: Optional[float],
    atr_info: Dict[str, Any],
    pivots: Dict[str, Any],
    youpin_bid: Optional[float],
    profile: Dict[str, Any],
    fee_rate: float,
    fee_cap_cny: float = 0.0,
) -> Dict[str, Any]:
    """计算低吸区间、突破触发价、T1/T2 止盈位、自适应结构/ATR 止损位与扣费净盈亏比。"""
    ma_latest = ma_info.get("latest") or {}
    boll_latest = boll_info.get("latest") or {}
    s20 = pivots.get("s20") or {}
    s30 = pivots.get("s30") or {}
    s60 = pivots.get("s60") or {}
    fib_1y = pivots.get("fib_1y") or {}

    ma10 = ma_latest.get("ma10")
    ma20 = ma_latest.get("ma20")
    ma60 = ma_latest.get("ma60")
    bias_ma20 = _num_or(ma_latest.get("bias_ma20_pct"), 0.0)
    boll_mid = boll_latest.get("mid")
    boll_upper = boll_latest.get("upper")

    atr_raw = atr_info.get("atr")
    atr_val = max(_num_or(atr_raw, current_price * 0.035), current_price * 0.012)
    atr_pct_raw = atr_info.get("atr_pct")
    atr_pct = _num_or(atr_pct_raw, atr_val / max(current_price, 0.01) * 100.0)

    s20_low = s20.get("low")
    s20_high = s20.get("high")
    box_support = (s20_low + 0.25 * (s20_high - s20_low)) if (s20_low and s20_high and s20_high > s20_low) else None

    overheated = (rsi_val is not None and rsi_val >= 68.0) or (bias_ma20 > 12.0)
    if overheated:
        cap_candidates = [x for x in (ma10, (ma20 * 1.03 if ma20 else None)) if x and x > 0]
        cap = max(cap_candidates) if cap_candidates else current_price * 0.96
        if cap > current_price * 0.995:
            cap = current_price * 0.96
        buy_high = min(cap, current_price * 0.995)
        band_w = min(max(1.1 * atr_val, buy_high * 0.025), buy_high * 0.10)
        low_floor = max((ma20 * 0.97) if ma20 else buy_high * 0.90, buy_high * 0.85)
        buy_low = max(buy_high - band_w, low_floor)
    else:
        anchors: List[float] = []
        for cand in (ma10, ma20, boll_mid, box_support, youpin_bid):
            if cand is not None and 0 < float(cand) <= current_price * 1.01:
                anchors.append(float(cand))
        if anchors:
            anchors.sort()
            anchor_ref = anchors[len(anchors) // 2]
            buy_high = min(max(anchor_ref + 0.35 * atr_val, current_price * 0.94), current_price * 1.015)
        else:
            buy_high = current_price * 0.995
        band_w = clamp(1.1 * atr_val, max(buy_high * 0.015, 0.02), buy_high * 0.10)
        buy_low = max(buy_high - band_w, buy_high * 0.86)

    buy_high = round(min(buy_high, current_price * 1.015), 2)
    buy_low = round(max(min(buy_low, buy_high * 0.99), 0.01), 2)
    if buy_low >= buy_high:
        buy_low = round(max(buy_high * 0.985, 0.01), 2)

    entry_anchor = round((buy_low + buy_high) / 2.0, 2)

    s30_high = s30.get("high")
    if s30_high and current_price * 1.01 <= float(s30_high) <= current_price * 1.08:
        bt = max(float(s30_high) * 1.005, float(s20_high or 0.0), current_price * 1.02)
    else:
        bt = max(float(s20_high or 0.0), float(boll_upper or 0.0), current_price * 1.02)
    breakout_trigger = round(max(bt, buy_high * 1.015), 2)

    # T1 保守止盈
    t1_base = max(entry_anchor * (1.0 + profile["tp1_mult"]), entry_anchor + profile["tp1_atr_mult"] * atr_val)
    near_res = [
        float(x)
        for x in (s60.get("high"), fib_1y.get("fib_236"), fib_1y.get("fib_382"))
        if x and float(x) >= entry_anchor * 1.05
    ]
    if near_res:
        nearest_r = min(near_res)
        if nearest_r <= t1_base * 1.20:
            t1_base = 0.7 * t1_base + 0.3 * nearest_r
    t1_floor = round(breakeven_price(entry_anchor, fee_rate, fee_cap_cny) * 1.04, 2)
    t1_price = round(max(t1_base, t1_floor), 2)

    # T2 波段目标
    t2_base = max(entry_anchor * (1.0 + profile["tp2_mult"]), entry_anchor + profile["tp2_atr_mult"] * atr_val)
    far_res = [float(x) for x in (fib_1y.get("fib_382"), fib_1y.get("fib_500")) if x and float(x) >= t1_price * 1.06]
    if far_res:
        t2_cand = min(far_res)
        if t2_cand <= t2_base * 1.25:
            t2_base = 0.7 * t2_base + 0.3 * t2_cand
    t2_price = round(max(t2_base, t1_price * 1.05), 2)

    # 自适应结构止损（按波动率连续差异化 + 周期缩放 + 结构低点/均线融合 + 防倒挂上下界钳位）
    vol_ratio = clamp((atr_pct - 3.5) / 5.5, 0.0, 1.0)
    h_scale_map = {"short": 0.85, "swing": 1.00, "mid": 1.25}
    h_scale = h_scale_map.get(str(profile.get("code") or "swing"), 1.00)

    min_sl_pct = clamp((0.050 + 0.050 * vol_ratio) * h_scale, 0.045, 0.130)
    max_sl_pct = clamp((0.080 + 0.085 * vol_ratio) * h_scale, 0.070, 0.210)

    struct_cands: List[float] = []
    s20_low_v = s20.get("low")
    if s20_low_v is not None and 0 < float(s20_low_v) < buy_low:
        struct_cands.append(float(s20_low_v) * 0.985)
    s60_low_v = s60.get("low")
    if (
        s60_low_v is not None
        and entry_anchor * (1.0 - max_sl_pct * 1.1) <= float(s60_low_v) < buy_low
    ):
        struct_cands.append(float(s60_low_v) * 0.985)
    if ma60 is not None and 0 < float(ma60) < buy_low:
        struct_cands.append(float(ma60) * 0.975)
    if ma20 is not None and 0 < float(ma20) < buy_low:
        struct_cands.append(float(ma20) * 0.97)

    atr_stop = entry_anchor - (1.35 + 0.65 * vol_ratio) * h_scale * atr_val
    if struct_cands:
        struct_cands.sort()
        mid_idx = len(struct_cands) // 2
        if len(struct_cands) % 2 == 1:
            struct_ref = struct_cands[mid_idx]
        else:
            struct_ref = 0.5 * (struct_cands[mid_idx - 1] + struct_cands[mid_idx])
        sl_raw = 0.55 * atr_stop + 0.45 * struct_ref
    else:
        sl_raw = atr_stop

    hi_bound = min(entry_anchor * (1.0 - min_sl_pct), buy_low * 0.985)
    lo_bound = min(entry_anchor * (1.0 - max_sl_pct), hi_bound * 0.99)
    sl_clamped = min(max(sl_raw, lo_bound), hi_bound)
    stop_loss = round(max(sl_clamped, 0.01), 2)
    if buy_low > 0.01 and stop_loss >= buy_low:
        stop_loss = round(max(buy_low - 0.01, 0.01), 2)

    t1_net_pct = net_return_pct(t1_price, entry_anchor, fee_rate, fee_cap_cny)
    t1_from_spot_net_pct = net_return_pct(t1_price, current_price, fee_rate, fee_cap_cny)
    t2_net_pct = net_return_pct(t2_price, entry_anchor, fee_rate, fee_cap_cny)
    t2_from_spot_net_pct = net_return_pct(t2_price, current_price, fee_rate, fee_cap_cny)
    stop_loss_net_pct = net_return_pct(stop_loss, entry_anchor, fee_rate, fee_cap_cny)
    stop_loss_from_spot_net_pct = net_return_pct(stop_loss, current_price, fee_rate, fee_cap_cny)

    net_rr_ratio = round(t1_net_pct / max(abs(stop_loss_net_pct), 0.5), 2)
    spot_net_rr_ratio = round(t1_from_spot_net_pct / max(abs(stop_loss_from_spot_net_pct), 0.5), 2)
    if net_rr_ratio == 0.0:
        net_rr_ratio = 0.0
    if spot_net_rr_ratio == 0.0:
        spot_net_rr_ratio = 0.0

    entry_be = breakeven_price(entry_anchor, fee_rate, fee_cap_cny)
    spot_be = breakeven_price(current_price, fee_rate, fee_cap_cny)

    return {
        "fee_rate": round(fee_rate, 4),
        "fee_cap_cny": round(max(0.0, float(fee_cap_cny or 0.0)), 2),
        "buy_low": buy_low,
        "buy_high": buy_high,
        "entry_anchor": entry_anchor,
        "breakout_trigger": breakout_trigger,
        "t1_price": t1_price,
        "t1_net_pct": t1_net_pct,
        "t1_from_spot_net_pct": t1_from_spot_net_pct,
        "t2_price": t2_price,
        "t2_net_pct": t2_net_pct,
        "t2_from_spot_net_pct": t2_from_spot_net_pct,
        "stop_loss": stop_loss,
        "stop_loss_net_pct": stop_loss_net_pct,
        "stop_loss_from_spot_net_pct": stop_loss_from_spot_net_pct,
        "breakeven_price": entry_be,
        "entry_breakeven_price": entry_be,
        "spot_breakeven_price": spot_be,
        "net_rr_ratio": net_rr_ratio,
        "spot_net_rr_ratio": spot_net_rr_ratio,
    }


def evaluate_four_dimensions(
    *,
    broad: Dict[str, Any],
    profile: Dict[str, Any],
    ma_info: Dict[str, Any],
    macd_info: Dict[str, Any],
    rsi_val: Optional[float],
    boll_info: Dict[str, Any],
    pivots: Dict[str, Any],
    hour_kline: Optional[Dict[str, Any]],
    week_kline: Optional[Dict[str, Any]],
    market_snap: Dict[str, Any],
    snapshot_delta: Dict[str, Any],
    levels: Dict[str, Any],
    entry_prob_cone: Dict[str, Any],
    backtest_t7: Dict[str, Any],
    is_special_style_no_snap: bool = False,
    neutral_liquidity_score: Optional[float] = None,
    neutral_prob_bonus: float = 0.0,
) -> Dict[str, float]:
    """计算四维共振评分（大盘 0~20 + K线 0~35 + 流动性 0~25 + 盈亏比/概率锥 0~20）。"""
    # 1) 大盘环境分 (0~20)，接入池内广度 breadth
    ret_7d = _num_or(pivots.get("ret_7d_pct"), 0.0)
    alpha_7d = ret_7d - _num_or(broad.get("chg_7d_pct"), 0.0)
    base_mkt = _num_or(broad.get("base_market_score"), 12.5)
    mkt_adj = 0.0
    if 0.0 <= alpha_7d <= 12.0:
        mkt_adj += min(alpha_7d * 0.15, 1.5)
    elif alpha_7d < -5.0:
        mkt_adj -= min(abs(alpha_7d + 5.0) * 0.15, 1.5)
    if broad.get("regime_code") in ("bull_trend", "pullback_stabilize") and ret_7d > 0.0:
        mkt_adj += 0.5
    elif broad.get("regime_code") == "bear_risk" and ret_7d < 0.0:
        mkt_adj -= 1.0

    breadth = broad.get("breadth") or {}
    if int(breadth.get("total") or 0) > 0:
        above_ma20_pct = _num_or(breadth.get("above_ma20_pct"), 50.0)
        overbought_pct = _num_or(breadth.get("overbought_pct"), 0.0)
        mkt_adj += piecewise_linear(above_ma20_pct, ((0.0, -0.8), (50.0, 0.0), (80.0, 0.8), (100.0, 1.0)))
        mkt_adj += piecewise_linear(overbought_pct, ((0.0, 0.2), (25.0, 0.0), (60.0, -0.8), (100.0, -1.2)))

    dim_market = round(clamp(base_mkt + clamp(mkt_adj, -2.5, 2.5), 0.0, 20.0), 1)

    # 2) 多周期 K 线形态分 (0~35)，与 factors.py 共享连续化打分曲线
    ma_latest = ma_info.get("latest") or {}
    alignment = str(ma_info.get("alignment") or "")
    bias_ma20 = _num_or(ma_latest.get("bias_ma20_pct"), 0.0)
    boll_latest = boll_info.get("latest") or {}
    bw_rank = _num_or(boll_latest.get("bw_percentile_30d"), 50.0)
    bw_pct = _num_or(boll_latest.get("bandwidth_pct"), 35.0)
    pct_b = _num_or(boll_latest.get("pct_b"), 50.0)
    macd_latest = macd_info.get("latest") or {}
    cross_state = str(macd_latest.get("cross_state") or "")
    momentum = str(macd_latest.get("momentum") or "")
    divergence = macd_latest.get("divergence")

    short_sub = 17.5
    if "多头" in alignment:
        short_sub += 4.5
    elif "粘合" in alignment:
        short_sub += 3.5
    elif "空头" in alignment:
        short_sub -= 5.0

    short_deltas = score_kline_short_deltas(
        bw_rank=bw_rank,
        bw_pct=bw_pct,
        pct_b=pct_b,
        bias_ma20=bias_ma20,
        rsi_val=rsi_val,
    )
    short_sub += (
        short_deltas["bw_rank_delta"]
        + short_deltas["bw_pct_delta"]
        + short_deltas["ext_delta"]
        + short_deltas["rsi_delta"]
    )

    if "金叉" in cross_state:
        short_sub += 3.0
    elif "死叉" in cross_state:
        short_sub -= 3.5
    if "放大" in momentum or "转强" in momentum:
        short_sub += 2.0
    elif "缩短" in momentum or "转弱" in momentum:
        short_sub -= 1.0
    if divergence == "疑似顶背离":
        short_sub -= 3.0
    elif divergence == "疑似底背离":
        short_sub += 2.5

    short_sub = clamp(short_sub, 0.0, 35.0)

    pos_1y = _num_or(pivots.get("pos_1y_pct"), 50.0)
    dd_60d = _num_or((pivots.get("s60") or {}).get("drawdown_pct"), 0.0)
    long_deltas = score_kline_long_deltas(pos_1y=pos_1y, dd_60d=dd_60d)
    long_sub = 17.5 + long_deltas["pos_delta"] + long_deltas["dd_delta"]

    ma20_v = ma_latest.get("ma20")
    ma60_v = ma_latest.get("ma60")
    if ma20_v and ma60_v:
        if ma20_v > ma60_v:
            long_sub += 4.0
        else:
            long_sub -= 2.5

    long_sub = clamp(long_sub, 0.0, 35.0)

    mtf_adj = 0.0
    if hour_kline and len(hour_kline.get("points") or []) >= 12:
        h_closes = [float(p["close"]) for p in hour_kline["points"]]
        h_rsi = calc_rsi_full(h_closes, 14).get("latest")
        h_macd = calc_macd_full(h_closes).get("latest") or {}
        if h_rsi is not None:
            if 42.0 <= h_rsi <= 62.0:
                mtf_adj += 1.0
            elif h_rsi >= 75.0:
                mtf_adj -= 1.5
        if "金叉" in str(h_macd.get("cross_state") or ""):
            mtf_adj += 0.8
    if week_kline and len(week_kline.get("points") or []) >= 6:
        w_closes = [float(p["close"]) for p in week_kline["points"]]
        w_ma5 = sma_series(w_closes, 5)[-1]
        if w_ma5 and w_closes[-1] >= w_ma5:
            mtf_adj += 1.2
        elif w_ma5 and w_closes[-1] < w_ma5 * 0.96:
            mtf_adj -= 1.2

    kline_score = (
        profile["kline_short_weight"] * short_sub
        + profile["kline_long_weight"] * long_sub
        + clamp(mtf_adj, -3.0, 3.0)
    )
    dim_kline = round(clamp(kline_score, 0.0, 35.0), 1)

    # 3) 悠悠盘口深度与流动性分 (0~25)
    if neutral_liquidity_score is not None:
        dim_liquidity = round(clamp(float(neutral_liquidity_score), 0.0, 25.0), 1)
    elif is_special_style_no_snap:
        dim_liquidity = 12.5
    else:
        yp_sell_cnt = int(_num_or(market_snap.get("youpin_sell_cnt"), 0.0))
        yp_bid_cnt = int(_num_or(market_snap.get("youpin_bid_cnt"), 0.0))
        raw_spread = market_snap.get("youpin_spread_pct")
        yp_spread = _num_or(raw_spread, -1.0) if raw_spread is not None else None
        if yp_spread is not None and yp_spread < 0.0:
            yp_spread = None
        total_cn = int(_num_or(market_snap.get("total_cn_sell_cnt"), 0.0))
        yp_sell = _num_or(market_snap.get("youpin_sell"), 0.0) if market_snap.get("youpin_sell") is not None else 0.0
        bf_sell = _num_or(market_snap.get("buff_sell"), 0.0) if market_snap.get("buff_sell") is not None else 0.0
        yp_vs_buff_pct = ((yp_sell - bf_sell) / bf_sell * 100.0) if (yp_sell > 0.0 and bf_sell > 0.0) else None

        liq_parts = score_liquidity_components(
            yp_sell_cnt=yp_sell_cnt,
            yp_bid_cnt=yp_bid_cnt,
            yp_spread=yp_spread,
            total_cn=total_cn,
            yp_vs_buff_pct=yp_vs_buff_pct,
        )
        liq = (
            liq_parts["sell_pts"]
            + liq_parts["bid_pts"]
            + liq_parts["spread_pts"]
            + liq_parts["cn_pts"]
            + liq_parts["disc_pts"]
        )

        d_sell = snapshot_delta.get("delta_youpin_sell_cnt")
        d_bid = snapshot_delta.get("delta_youpin_bid_cnt")
        if d_sell is not None and d_sell < 0 and _num_or(d_bid, 0.0) >= 0.0:
            liq += 1.0
        elif d_sell is not None and d_sell > 20 and _num_or(d_bid, 0.0) < 0.0:
            liq -= 0.8

        dim_liquidity = round(clamp(liq, 0.0, 25.0), 1)

    # 4) 扣费净盈亏比与低吸成交概率锥/回测分 (0~20)
    rr_score = 4.0
    net_rr = levels.get("net_rr_ratio")
    if net_rr is not None:
        rr_score += piecewise_linear(
            _num_or(net_rr, 0.0),
            ((0.0, 0.0), (1.0, 2.2), (1.5, 3.8), (2.2, 5.0), (3.5, 5.5)),
        )

    if entry_prob_cone.get("available"):
        p_t7 = _num_or(entry_prob_cone.get("prob_t7_net_profit_pct"), 50.0)
        p_t1 = _num_or(entry_prob_cone.get("prob_unlock_hit_t1_pct"), 30.0)
        var90 = _num_or(entry_prob_cone.get("t7_var90_pct"), -10.0)
        rr_score += piecewise_linear(p_t7, ((20.0, -1.5), (35.0, -1.0), (48.0, 2.2), (60.0, 3.5), (80.0, 4.0)))
        rr_score += piecewise_linear(p_t1, ((10.0, 0.0), (28.0, 1.5), (45.0, 2.5), (70.0, 3.0)))
        if profile["code"] == "mid" and var90 < -12.0:
            rr_score -= 1.5
    elif neutral_prob_bonus:
        rr_score += float(neutral_prob_bonus)

    if int(backtest_t7.get("trades_count") or 0) > 0:
        wr = _num_or(backtest_t7.get("win_rate_pct"), 50.0)
        avg_r = _num_or(backtest_t7.get("avg_net_return_pct"), 0.0)
        rr_score += piecewise_linear(wr, ((20.0, -1.2), (35.0, -1.0), (50.0, 2.2), (65.0, 3.5), (85.0, 4.0)))
        rr_score += piecewise_linear(avg_r, ((-8.0, -1.5), (0.0, 0.0), (5.0, 1.5), (12.0, 2.0)))
    else:
        rr_score += 1.5

    dim_rr = round(clamp(rr_score, 0.0, 20.0), 1)

    return {
        "dim_market": dim_market,
        "dim_kline": dim_kline,
        "dim_liquidity": dim_liquidity,
        "dim_rr": dim_rr,
    }


def evaluate_cro_veto(
    *,
    raw_score: float,
    current_price: float,
    market_snap: Dict[str, Any],
    ma_info: Dict[str, Any],
    pivots: Dict[str, Any],
    levels: Dict[str, Any],
    rsi_val: Optional[float],
    sanitized_platforms: List[Dict[str, Any]],
    vs_note_pct: Optional[float],
    is_youpin_primary: bool,
    prob_cone: Dict[str, Any],
    special_style: str = "",
    has_style_snapshot: bool = True,
    latest_data_ts: Optional[int] = None,
    now_ts: int = 0,
    rsi_veto_threshold: float = 73.0,
    skip_liquidity_rules: bool = False,
) -> Tuple[Dict[str, Any], float, str, str, str]:
    """
    执行 CRO 5 项风控核验（只降级不升级）：
    - 规则 1：按 4 档价位与在售货值/求购承接额分层判定低流动性高控盘；
    - 规则 2：求购断层或价差过宽（特殊款式无独立盘口或纯历史回测切片时免误杀）；
    - 规则 3：RSI >= rsi_veto_threshold（默认 73.0）超买追高否决；
    - 规则 4：高乖离过热追高（bias_ma20 >= 22% 且 ret_30d >= 50%）或现价负盈亏比（spot_net_rr_ratio <= 0）强制降级；
    - 规则 5：基于 snapshot["captured_at"] / kline["fetched_at"] 的 24h/72h 陈旧度告警与降级封顶。
    """
    rules_hit: List[Dict[str, str]] = []
    warnings: List[str] = []

    yp_sell_cnt = market_snap.get("youpin_sell_cnt")
    yp_bid_cnt = market_snap.get("youpin_bid_cnt")
    yp_bid_px = market_snap.get("youpin_bid")
    yp_spread = market_snap.get("youpin_spread_pct")
    total_cn = int(_num_or(market_snap.get("total_cn_sell_cnt"), 0.0))
    ret_30d = _num_or(pivots.get("ret_30d_pct"), 0.0)
    bias_ma20 = _num_or((ma_info.get("latest") or {}).get("bias_ma20_pct"), 0.0)
    net_rr_ratio = levels.get("net_rr_ratio")
    spot_net_rr_ratio = levels.get("spot_net_rr_ratio")

    is_style_exempt = bool(special_style) and (not has_style_snapshot)

    cp = float(current_price or 0.0)
    yp_sell_num = int(_num_or(yp_sell_cnt, 0.0))
    yp_bid_num = int(_num_or(yp_bid_cnt, 0.0))
    yp_bid_val = _num_or(yp_bid_px, 0.0)
    sell_val_cny = yp_sell_num * cp
    bid_val_cny = yp_bid_num * yp_bid_val

    if cp < 200.0:
        min_yp_sell, min_total_cn, min_yp_bid = 50, 180, 10
        val_exempt = False
    elif cp < 2000.0:
        min_yp_sell, min_total_cn, min_yp_bid = 30, 100, 6
        val_exempt = sell_val_cny >= 15000.0 and bid_val_cny >= 3000.0
    elif cp <= 10000.0:
        min_yp_sell, min_total_cn, min_yp_bid = 12, 40, 3
        val_exempt = sell_val_cny >= 40000.0 and bid_val_cny >= 8000.0
    else:
        min_yp_sell, min_total_cn, min_yp_bid = 5, 15, 2
        val_exempt = sell_val_cny >= 80000.0 and bid_val_cny >= 15000.0

    # 规则 1 & 规则 2（特殊款式缺失独立盘口或纯历史回测切片时免误杀）
    if skip_liquidity_rules:
        if yp_spread is not None and float(yp_spread) > 8.0:
            rules_hit.append(
                {
                    "code": "thin_bid_or_wide_spread",
                    "title": "求购断层或价差过宽否决",
                    "detail": f"设定买卖价差 {float(yp_spread):.2f}% (>8.0%)",
                }
            )
    elif is_style_exempt:
        warnings.append("特殊款式暂无独立盘口价差，已按款式专属K线收盘价定盘")
    else:
        surge_sell_floor = max(min_yp_sell + 30, int(round(min_yp_sell * 1.6)))
        if (not val_exempt) and (
            yp_sell_num < min_yp_sell
            or total_cn < min_total_cn
            or (yp_sell_num < surge_sell_floor and ret_30d > 60.0)
        ):
            reasons = []
            if yp_sell_num < min_yp_sell:
                reasons.append(f"悠悠在售 {yp_sell_num} 件(<{min_yp_sell})")
            if total_cn < min_total_cn:
                reasons.append(f"国内三平台总在售 {total_cn} 件(<{min_total_cn})")
            if yp_sell_num < surge_sell_floor and ret_30d > 60.0:
                reasons.append(f"悠悠在售 {yp_sell_num} 件(<{surge_sell_floor}) 且近30日暴涨 {ret_30d:+.1f}%(>60%)")
            rules_hit.append(
                {
                    "code": "low_supply_manipulation",
                    "title": "在售少高控盘否决",
                    "detail": "；".join(reasons),
                }
            )

        bid_cnt_fail = (not val_exempt) and (yp_bid_num < min_yp_bid)
        if bid_cnt_fail or yp_spread is None or float(yp_spread) > 8.0:
            reasons = []
            if bid_cnt_fail:
                reasons.append(f"悠悠求购仅 {yp_bid_num} 单(<{min_yp_bid})")
            if yp_spread is None:
                if market_snap.get("youpin_bid_anomalous"):
                    reasons.append("悠悠求购价高于在售价(异常已隔离，有效价差缺失)")
                else:
                    reasons.append("悠悠有效买一价缺失(无法评估买卖价差)")
            elif float(yp_spread) > 8.0:
                reasons.append(f"悠悠买卖价差 {yp_spread:.2f}% (>8.0%)")
            rules_hit.append(
                {
                    "code": "thin_bid_or_wide_spread",
                    "title": "求购断层或价差过宽否决",
                    "detail": "；".join(reasons),
                }
            )

    # 规则 3：RSI >= rsi_veto_threshold 超买追高否决
    eff_rsi_veto = float(rsi_veto_threshold)
    if rsi_val is not None and float(rsi_val) >= eff_rsi_veto:
        rules_hit.append(
            {
                "code": "rsi_overbought_chase",
                "title": "RSI超买追高否决",
                "detail": f"RSI14 = {float(rsi_val):.2f} (>= {eff_rsi_veto:.1f})，短线严重超买禁止追高",
            }
        )

    # 规则 4：高乖离过热或现价负盈亏比追高否决
    chase_reasons: List[str] = []
    if bias_ma20 >= 22.0 and ret_30d >= 50.0:
        chase_reasons.append(f"相对 MA20 乖离 +{bias_ma20:.1f}%(>=22%) 且近30日涨幅 {ret_30d:+.1f}%(>=50%)")
    if spot_net_rr_ratio is not None and float(spot_net_rr_ratio) <= 0.0:
        chase_reasons.append(f"现价追买净盈亏比 {float(spot_net_rr_ratio):.2f} (<=0，现价已透支 T1 目标)")
    if chase_reasons:
        rules_hit.append(
            {
                "code": "overextended_chase_veto",
                "title": "过热追高或负现价盈亏比否决",
                "detail": "；".join(chase_reasons),
            }
        )

    # 规则 5：快照与缓存数据陈旧度检查（严格使用 snapshot["captured_at"] or kline["fetched_at"]）
    data_freshness = "unknown"
    if latest_data_ts is not None and latest_data_ts > 0:
        age_sec = max(0, int(now_ts) - int(latest_data_ts))
        if age_sec > 259200:
            data_freshness = "stale_72h"
            stale_hours = round(age_sec / 3600.0, 1)
            warnings.append(f"行情数据已陈旧 {stale_hours:.1f} 小时(>72h)，已强制降级观察并建议先刷新行情")
            rules_hit.append(
                {
                    "code": "stale_data_warning",
                    "title": "数据陈旧超72小时降级",
                    "detail": f"最新快照/K线同步距今 {stale_hours:.1f} 小时（>72h），仅保留观察参考",
                }
            )
        elif age_sec > 86400:
            data_freshness = "stale_24h"
            stale_hours = round(age_sec / 3600.0, 1)
            warnings.append(f"黄色提醒：行情数据已超过 24 小时未更新（距今 {stale_hours:.1f} 小时），建议刷新")
        else:
            data_freshness = "fresh"

    # 软风控提示
    anom_plats = [p["platform"] for p in sanitized_platforms if p.get("bidAnomalous")]
    if anom_plats:
        warnings.append(f"{'/'.join(anom_plats)} 存在求购价高于在售价的异常脏数据，已自动隔离")
    if not is_youpin_primary:
        warnings.append("当前缺失悠悠有品日K，已降级采用 BUFF/全网日K 计算技术指标")
    if vs_note_pct is not None and vs_note_pct >= 25.0:
        warnings.append(f"现价较笔记参考价偏离 +{vs_note_pct:.1f}%，谨防追高接盘")
    if rsi_val is not None and 65.0 <= float(rsi_val) < eff_rsi_veto:
        warnings.append(f"RSI14 = {float(rsi_val):.1f} 接近超买阈值，仅宜挂单低吸")
    if prob_cone.get("available") and prob_cone.get("t7_var90_pct") is not None and float(prob_cone["t7_var90_pct"]) < -12.0:
        warnings.append(f"T+7 VaR90 极端下行风险 {float(prob_cone['t7_var90_pct']):.1f}%，控制单品仓位")

    # 原始信号档位（P1-1：net_rr_ratio < 1.0 禁止评为 strong_buy）
    if raw_score >= 80.0:
        raw_tier = "strong_buy"
    elif raw_score >= 66.0:
        raw_tier = "buy"
    elif raw_score >= 50.0:
        raw_tier = "watch"
    elif raw_score >= 35.0:
        raw_tier = "caution"
    else:
        raw_tier = "avoid"

    if raw_tier == "strong_buy" and net_rr_ratio is not None and float(net_rr_ratio) < 1.0:
        raw_tier = "buy"
        warnings.append(f"低吸净盈亏比 {float(net_rr_ratio):.2f} (<1.0)，已禁止进入强烈推荐档位")

    triggered = len(rules_hit) > 0
    if not triggered:
        final_tier = raw_tier
        final_label = TIER_LABELS[final_tier]
        total_score = raw_score
        verdict = (
            f"CRO 核验通过：未触发一票否决（总分 {total_score:.1f}，{final_label}），"
            f"可严格按低吸区间与 T1/T2/止损纪律执行。"
        )
    else:
        total_score = min(raw_score, 58.0)
        codes = {r["code"] for r in rules_hit}
        non_stale_codes = codes - {"stale_data_warning"}
        if ("low_supply_manipulation" in codes and "thin_bid_or_wide_spread" in codes) or (
            len(non_stale_codes) >= 2 and raw_score < 60.0
        ):
            cap_tier = "avoid"
            cap_label = "高危规避"
        elif "rsi_overbought_chase" in codes or "thin_bid_or_wide_spread" in codes:
            cap_tier = "caution"
            cap_label = "风控否决·谨防回撤"
        elif "overextended_chase_veto" in codes:
            cap_tier = "watch"
            cap_label = "回调观察·仅挂低吸单"
        elif codes == {"stale_data_warning"}:
            cap_tier = "watch"
            cap_label = "数据陈旧·建议先刷新"
        else:
            cap_tier = "watch"
            cap_label = "风控否决·观望等回踩"

        if TIER_ORDER[cap_tier] < TIER_ORDER[raw_tier]:
            final_tier = cap_tier
            final_label = cap_label
        else:
            final_tier = raw_tier
            final_label = TIER_LABELS[final_tier] if final_tier == "avoid" else cap_label

        hit_txt = "、".join(f"{r['title']}({r['detail']})" for r in rules_hit)
        verdict = f"CRO 一票否决：命中 {hit_txt}；总分封顶 {total_score:.1f}（原 {raw_score:.1f}），信号判定为「{final_label}」。"

    risk_veto = {
        "triggered": triggered,
        "rules_hit": rules_hit,
        "warnings": warnings,
        "verdict": verdict,
    }
    return risk_veto, round(total_score, 1), final_tier, final_label, data_freshness


def evaluate_historical_slice(
    bars_hist: List[Dict[str, float]],
    *,
    broad: Dict[str, Any],
    horizon: str = "swing",
    fee_rate: float = 0.02,
    fee_cap_cny: float = 0.0,
    rsi_veto_threshold: float = 73.0,
    spread_pct: float = 1.5,
) -> Optional[Dict[str, Any]]:
    """
    面向 Walk-Forward 历史切片的纯函数打分入口（严格仅消费截至当日 t 的 OHLC 切片）：
    复用实盘的 HORIZON_PROFILES、compute_levels（ATR 动态点位）、evaluate_four_dimensions、
    evaluate_cro_veto 与 factors.compute_raw_factors，确保回测与实盘口径一致且零未来函数。
    """
    if len(bars_hist) < 20:
        return None
    cp = float(bars_hist[-1]["close"])
    if cp <= 0.0:
        return None

    norm_horizon = normalize_horizon(horizon)
    profile = HORIZON_PROFILES[norm_horizon]

    closes = [float(b["close"]) for b in bars_hist]
    ma_info = calc_ma_system(closes)
    macd_info = calc_macd_full(closes)
    rsi_val = calc_rsi_full(closes, 14).get("latest")
    boll_info = calc_boll_full(closes, 20, 2.0)
    atr_info = calc_atr(bars_hist, 14)
    pivots = calc_pivots_and_fib(bars_hist, summary_1y=None)

    eff_spread = clamp(float(spread_pct), 0.0, 15.0)
    synthetic_bid = round(cp * (1.0 - eff_spread / 100.0), 4)
    levels = compute_levels(
        current_price=cp,
        ma_info=ma_info,
        boll_info=boll_info,
        rsi_val=rsi_val,
        atr_info=atr_info,
        pivots=pivots,
        youpin_bid=synthetic_bid,
        profile=profile,
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
    )

    # 历史日K无逐日盘口深度记录：按设定点差接入连续流动性曲线并保留中性盘口深度基准，保持与实盘 0~100 刻度对齐
    liq_parts = score_liquidity_components(
        yp_sell_cnt=120,
        yp_bid_cnt=25,
        yp_spread=eff_spread,
        total_cn=320,
        yp_vs_buff_pct=0.0,
    )
    neutral_liq = (
        liq_parts["sell_pts"]
        + liq_parts["bid_pts"]
        + liq_parts["spread_pts"]
        + liq_parts["cn_pts"]
        + liq_parts["disc_pts"]
    )
    synthetic_snap = {
        "youpin_sell": cp,
        "youpin_bid": synthetic_bid,
        "youpin_spread_pct": eff_spread,
        "youpin_sell_cnt": 120,
        "youpin_bid_cnt": 25,
        "total_cn_sell_cnt": 320,
    }

    dimensions = evaluate_four_dimensions(
        broad=broad,
        profile=profile,
        ma_info=ma_info,
        macd_info=macd_info,
        rsi_val=rsi_val,
        boll_info=boll_info,
        pivots=pivots,
        hour_kline=None,
        week_kline=None,
        market_snap=synthetic_snap,
        snapshot_delta={},
        levels=levels,
        entry_prob_cone={"available": False},
        backtest_t7={},
        is_special_style_no_snap=False,
        neutral_liquidity_score=neutral_liq,
        neutral_prob_bonus=3.0,
    )
    raw_score = round(
        dimensions["dim_market"]
        + dimensions["dim_kline"]
        + dimensions["dim_liquidity"]
        + dimensions["dim_rr"],
        1,
    )

    risk_veto, total_score, signal_tier, signal_label, _ = evaluate_cro_veto(
        raw_score=raw_score,
        current_price=cp,
        market_snap=synthetic_snap,
        ma_info=ma_info,
        pivots=pivots,
        levels=levels,
        rsi_val=rsi_val,
        sanitized_platforms=[],
        vs_note_pct=None,
        is_youpin_primary=True,
        prob_cone={"available": False},
        special_style="",
        has_style_snapshot=True,
        latest_data_ts=None,
        now_ts=0,
        rsi_veto_threshold=rsi_veto_threshold,
        skip_liquidity_rules=True,
    )

    factors_raw = compute_raw_factors(
        pivots=pivots,
        ma_info=ma_info,
        macd_info=macd_info,
        rsi_val=rsi_val,
        boll_info=boll_info,
        broad_ret_7d=_num_or(broad.get("chg_7d_pct"), 0.0),
        broad_ret_14d=_num_or(broad.get("chg_14d_pct"), 0.0),
        market_snapshot=synthetic_snap,
    )

    return {
        "total_score": total_score,
        "raw_score": raw_score,
        "signal_tier": signal_tier,
        "signal_label": signal_label,
        "risk_veto": risk_veto,
        "dimensions": dimensions,
        "levels": levels,
        "factors": factors_raw,
        "ma_info": ma_info,
        "rsi_val": rsi_val,
        "atr_info": atr_info,
    }
