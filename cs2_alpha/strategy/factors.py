"""借鉴 Qlib CSRankNorm 思想的 CS2 无成交量截面五因子评分与共享连续打分曲线模块。"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

FACTOR_WEIGHTS: Dict[str, float] = {
    "alpha_momentum": 0.22,
    "squeeze_breakout": 0.23,
    "value_position": 0.20,
    "micro_liquidity": 0.22,
    "cross_discount": 0.13,
}

# 连续分段线性插值节点配置（与 signal_engine._evaluate_four_dimensions 共享统一源）
ALPHA_7D_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (-20.0, -18.0),
    (-10.0, -11.0),
    (0.0, 0.0),
    (8.0, 11.2),
    (15.0, 18.0),
    (25.0, 9.0),
    (38.0, 0.0),
)

RSI_MOM_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (25.0, 4.0),
    (35.0, 4.0),
    (46.0, 2.0),
    (52.0, 8.0),
    (66.0, 8.0),
    (70.0, -12.0),
    (75.0, -22.0),
    (85.0, -26.0),
)

BW_RANK_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (0.0, 24.0),
    (25.0, 22.0),
    (45.0, 14.0),
    (62.0, 2.0),
    (80.0, -14.0),
    (100.0, -16.0),
)

BW_PCT_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (10.0, 14.0),
    (26.0, 12.0),
    (40.0, 0.0),
    (55.0, -12.0),
    (80.0, -16.0),
)

POS_1Y_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (0.0, 26.0),
    (15.0, 22.0),
    (30.0, 14.0),
    (50.0, 4.0),
    (75.0, -8.5),
    (95.0, -18.5),
    (100.0, -22.0),
)

DD_60D_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (-50.0, -12.0),
    (-35.0, -8.0),
    (-25.0, 18.0),
    (-14.0, 18.0),
    (-8.0, 18.0),
    (-3.0, 6.0),
    (-1.5, -14.0),
    (0.0, -16.0),
)

BIAS_MA20_VAL_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (-18.0, -6.0),
    (-4.0, 2.0),
    (0.0, 10.0),
    (10.0, 10.0),
    (15.0, -3.0),
    (20.0, -16.0),
    (30.0, -22.0),
)

YP_SELL_CNT_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (0.0, -24.0),
    (30.0, -18.0),
    (60.0, 5.0),
    (120.0, 14.0),
    (250.0, 20.0),
    (400.0, 22.0),
)

YP_BID_CNT_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (0.0, -26.0),
    (8.0, -22.0),
    (15.0, 8.0),
    (40.0, 16.0),
    (80.0, 18.0),
)

YP_SPREAD_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (0.0, 20.0),
    (2.5, 18.0),
    (4.5, 10.0),
    (7.5, 0.0),
    (10.0, -20.0),
    (16.0, -24.0),
)

YP_VS_BUFF_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (-6.0, 20.0),
    (-2.5, 18.0),
    (-0.5, 10.0),
    (1.0, 0.0),
    (2.0, -14.0),
    (6.0, -18.0),
)

VS_AVG7_DELTA_KNOTS: Tuple[Tuple[float, float], ...] = (
    (-16.0, 6.0),
    (-8.0, 14.0),
    (3.0, 14.0),
    (8.0, -8.0),
    (15.0, -18.0),
    (25.0, -22.0),
)


def _num_or(val: Any, default: float) -> float:
    """严格判空转换数值：仅 None / 布尔 / 空串 / 非有限值才回退 default，绝不丢失合法 0.0。"""
    if val is None or isinstance(val, bool) or val == "":
        return float(default)
    try:
        num = float(val)
        return num if math.isfinite(num) else float(default)
    except (TypeError, ValueError):
        return float(default)


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, float(v)))


def piecewise_linear(x: float, knots: Sequence[Tuple[float, float]]) -> float:
    """连续分段线性插值：消除硬阶梯阈值悬崖，边界外按端点常数钳位。"""
    if not knots:
        return 0.0
    if x <= knots[0][0]:
        return float(knots[0][1])
    if x >= knots[-1][0]:
        return float(knots[-1][1])
    for i in range(1, len(knots)):
        x0, y0 = knots[i - 1]
        x1, y1 = knots[i]
        if x <= x1:
            if abs(x1 - x0) <= 1e-12:
                return float(y1)
            t = (x - x0) / (x1 - x0)
            return float(y0 + t * (y1 - y0))
    return float(knots[-1][1])


def sigmoid_delta(x: float, center: float, scale: float, max_delta: float) -> float:
    """平滑 Sigmoid 增量函数，返回区间 (-max_delta, +max_delta)。"""
    eff_scale = scale if abs(scale) > 1e-6 else 1.0
    z = max(-40.0, min(40.0, (float(x) - float(center)) / eff_scale))
    sig = 1.0 / (1.0 + math.exp(-z))
    return float(max_delta) * (sig - 0.5) * 2.0


def score_kline_short_deltas(
    *,
    bw_rank: float,
    bw_pct: float,
    pct_b: float,
    bias_ma20: float,
    rsi_val: Optional[float],
) -> Dict[str, float]:
    """导出给 signal_engine 短周期 K 线子评分复用的连续化增量配置。"""
    bw_rank_delta = piecewise_linear(bw_rank, BW_RANK_DELTA_KNOTS) * (4.5 / 22.0)
    bw_pct_delta = max(0.0, piecewise_linear(bw_pct, BW_PCT_DELTA_KNOTS)) * (2.0 / 12.0)
    if -2.0 <= bias_ma20 <= 12.0 and 40.0 <= pct_b <= 90.0:
        ext_delta = 2.5
    elif bias_ma20 > 12.0 or pct_b > 90.0:
        over_b = max(bias_ma20 - 12.0, (pct_b - 90.0) * 0.8)
        ext_delta = piecewise_linear(over_b, ((0.0, 2.5), (8.0, -4.5), (18.0, -6.5)))
    else:
        ext_delta = piecewise_linear(pct_b, ((10.0, -1.0), (40.0, 2.5)))

    rsi_delta = 0.0
    if rsi_val is not None:
        rsi_delta = piecewise_linear(
            rsi_val,
            (
                (25.0, 1.0),
                (32.0, 1.0),
                (48.0, 3.0),
                (64.0, 3.0),
                (68.0, -2.5),
                (73.0, -7.0),
                (85.0, -8.5),
            ),
        )
    return {
        "bw_rank_delta": bw_rank_delta,
        "bw_pct_delta": bw_pct_delta,
        "ext_delta": ext_delta,
        "rsi_delta": rsi_delta,
    }


def score_kline_long_deltas(*, pos_1y: float, dd_60d: float) -> Dict[str, float]:
    """导出给 signal_engine 长周期估值子评分复用的连续化增量配置。"""
    pos_delta = piecewise_linear(
        pos_1y,
        (
            (0.0, 8.0),
            (20.0, 7.0),
            (35.0, 4.5),
            (55.0, 1.5),
            (83.0, -7.0),
            (100.0, -7.5),
        ),
    )
    dd_delta = piecewise_linear(
        dd_60d,
        (
            (-50.0, -4.0),
            (-38.0, -3.0),
            (-25.0, 5.5),
            (-7.0, 5.5),
            (-2.5, 2.0),
            (-1.2, -3.5),
            (0.0, -4.0),
        ),
    )
    return {"pos_delta": pos_delta, "dd_delta": dd_delta}


def score_liquidity_components(
    *,
    yp_sell_cnt: int,
    yp_bid_cnt: int,
    yp_spread: Optional[float],
    total_cn: int,
    yp_vs_buff_pct: Optional[float],
) -> Dict[str, float]:
    """导出给 signal_engine 盘口流动性维度复用的连续化组件分（合计满分 25）。"""
    sell_pts = piecewise_linear(
        float(yp_sell_cnt),
        ((0.0, 0.0), (50.0, 2.0), (80.0, 4.0), (150.0, 5.5), (300.0, 7.0), (450.0, 7.2)),
    )
    bid_pts = piecewise_linear(
        float(yp_bid_cnt),
        ((0.0, 0.0), (10.0, 3.0), (25.0, 4.5), (50.0, 6.0), (90.0, 6.2)),
    )
    if yp_spread is not None:
        spread_pts = piecewise_linear(
            float(yp_spread),
            ((0.0, 6.2), (2.0, 6.0), (3.8, 4.8), (6.0, 3.0), (8.0, 1.2), (12.0, 0.0)),
        )
    else:
        spread_pts = 0.0
    cn_pts = piecewise_linear(
        float(total_cn),
        ((0.0, 0.0), (180.0, 1.2), (280.0, 2.2), (500.0, 3.0), (700.0, 3.2)),
    )
    disc_pts = 0.0
    if yp_vs_buff_pct is not None:
        disc_pts = piecewise_linear(
            float(yp_vs_buff_pct),
            ((-4.0, 2.2), (-2.0, 2.0), (0.0, 1.2), (2.5, -0.8), (6.0, -1.2)),
        )
    return {
        "sell_pts": sell_pts,
        "bid_pts": bid_pts,
        "spread_pts": spread_pts,
        "cn_pts": cn_pts,
        "disc_pts": disc_pts,
    }


def compute_raw_factors(
    *,
    pivots: Dict[str, Any],
    ma_info: Dict[str, Any],
    macd_info: Dict[str, Any],
    rsi_val: float | None,
    boll_info: Dict[str, Any],
    broad_ret_7d: float,
    broad_ret_14d: float,
    market_snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    """计算单品五大因子原始绝对分（0~100）及关键底稿指标（全连续化打分，无 0.0 假值陷阱）。"""
    ret_7d = _num_or(pivots.get("ret_7d_pct"), 0.0)
    ret_14d = _num_or(pivots.get("ret_14d_pct"), 0.0)
    b_7d = _num_or(broad_ret_7d, 0.0)
    b_14d = _num_or(broad_ret_14d, 0.0)
    alpha_7d = round(ret_7d - b_7d, 2)
    alpha_14d = round(ret_14d - b_14d, 2)

    # 1. 超额动量因子 alpha_momentum (超买连续衰减)
    macd_latest = macd_info.get("latest") or {}
    hist = _num_or(macd_latest.get("hist"), 0.0)
    prev_hist = _num_or(macd_latest.get("prev_hist"), 0.0)
    cross_state = str(macd_latest.get("cross_state") or "")
    dif = _num_or(macd_latest.get("dif"), 0.0)

    mom_score = 52.0 + piecewise_linear(alpha_7d, ALPHA_7D_DELTA_KNOTS)

    if "金叉" in cross_state:
        mom_score += 10.0 if dif > 0.0 else 6.0
    elif "死叉" in cross_state:
        mom_score -= 10.0
    if hist > prev_hist and hist > 0.0:
        mom_score += 8.0
    elif hist < prev_hist and hist > 0.0:
        mom_score -= 4.0

    if rsi_val is not None:
        mom_score += piecewise_linear(_num_or(rsi_val, 50.0), RSI_MOM_DELTA_KNOTS)

    # 2. 布林收口蓄势因子 squeeze_breakout
    boll_latest = boll_info.get("latest") or {}
    bw_pct = _num_or(boll_latest.get("bandwidth_pct"), 35.0)
    bw_rank = _num_or(boll_latest.get("bw_percentile_30d"), 50.0)
    pct_b = _num_or(boll_latest.get("pct_b"), 50.0)
    ma_latest = ma_info.get("latest") or {}
    bias_ma20 = _num_or(ma_latest.get("bias_ma20_pct"), 0.0)
    alignment = str(ma_info.get("alignment") or "")

    squeeze_score = 50.0
    squeeze_score += piecewise_linear(bw_rank, BW_RANK_DELTA_KNOTS)
    squeeze_score += piecewise_linear(bw_pct, BW_PCT_DELTA_KNOTS)

    if "多头" in alignment or "粘合" in alignment:
        squeeze_score += 10.0
    if 45.0 <= pct_b <= 92.0 and -2.0 <= bias_ma20 <= 12.0:
        squeeze_score += 8.0
    else:
        over_ext = max(bias_ma20 - 12.0, (pct_b - 92.0) * 0.8)
        if over_ext > 0.0:
            squeeze_score += piecewise_linear(over_ext, ((0.0, 8.0), (10.0, -18.0), (20.0, -22.0)))
        elif pct_b < 45.0:
            squeeze_score += piecewise_linear(pct_b, ((0.0, -4.0), (45.0, 8.0)))

    # 3. 估值与健康回撤因子 value_position（严格保留 pos_1y == 0.0 与 dd_60d == 0.0）
    pos_1y = _num_or(pivots.get("pos_1y_pct"), 50.0)
    dd_60d = _num_or((pivots.get("s60") or {}).get("drawdown_pct"), 0.0)
    val_score = 50.0
    val_score += piecewise_linear(pos_1y, POS_1Y_DELTA_KNOTS)
    val_score += piecewise_linear(dd_60d, DD_60D_DELTA_KNOTS)
    val_score += piecewise_linear(bias_ma20, BIAS_MA20_VAL_DELTA_KNOTS)

    # 4. 悠悠盘口微观流动性因子 micro_liquidity
    yp_sell_cnt = int(_num_or(market_snapshot.get("youpin_sell_cnt"), 0.0))
    yp_bid_cnt = int(_num_or(market_snapshot.get("youpin_bid_cnt"), 0.0))
    raw_spread = market_snapshot.get("youpin_spread_pct")
    yp_spread = _num_or(raw_spread, -1.0) if raw_spread is not None else None
    total_cn_sell = int(_num_or(market_snapshot.get("total_cn_sell_cnt"), 0.0))

    liq_score = 45.0
    liq_score += piecewise_linear(float(yp_sell_cnt), YP_SELL_CNT_DELTA_KNOTS)
    liq_score += piecewise_linear(float(yp_bid_cnt), YP_BID_CNT_DELTA_KNOTS)

    if yp_spread is not None and yp_spread >= 0.0:
        liq_score += piecewise_linear(yp_spread, YP_SPREAD_DELTA_KNOTS)
    else:
        liq_score -= 15.0

    if total_cn_sell < 260:
        liq_score += piecewise_linear(float(total_cn_sell), ((0.0, -10.0), (180.0, -8.0), (260.0, 0.0)))

    # 5. 跨平台折价与均价安全垫 cross_discount
    raw_yp_sell = market_snapshot.get("youpin_sell")
    raw_bf_sell = market_snapshot.get("buff_sell")
    yp_sell = _num_or(raw_yp_sell, 0.0) if raw_yp_sell is not None else 0.0
    bf_sell = _num_or(raw_bf_sell, 0.0) if raw_bf_sell is not None else 0.0

    avg_yp_num = _num_or(market_snapshot.get("avg_7d_youpin"), 0.0)
    avg_all_num = _num_or(market_snapshot.get("avg_7d_all"), 0.0)
    ref_avg = avg_yp_num if avg_yp_num > 0.0 else avg_all_num

    disc_score = 52.0
    yp_vs_buff_pct: Optional[float] = None
    if yp_sell > 0.0 and bf_sell > 0.0:
        yp_vs_buff_pct = round((yp_sell - bf_sell) / bf_sell * 100.0, 2)
        disc_score += piecewise_linear(yp_vs_buff_pct, YP_VS_BUFF_DELTA_KNOTS)

    vs_avg7_pct: Optional[float] = None
    if yp_sell > 0.0 and ref_avg > 0.0:
        vs_avg7_pct = round((yp_sell - ref_avg) / ref_avg * 100.0, 2)
        disc_score += piecewise_linear(vs_avg7_pct, VS_AVG7_DELTA_KNOTS)

    raw = {
        "alpha_momentum": round(_clamp(mom_score), 1),
        "squeeze_breakout": round(_clamp(squeeze_score), 1),
        "value_position": round(_clamp(val_score), 1),
        "micro_liquidity": round(_clamp(liq_score), 1),
        "cross_discount": round(_clamp(disc_score), 1),
    }
    return {
        "raw_scores": raw,
        "metrics": {
            "alpha_7d_pct": alpha_7d,
            "alpha_14d_pct": alpha_14d,
            "yp_vs_buff_pct": yp_vs_buff_pct,
            "vs_avg7_pct": vs_avg7_pct,
        },
    }


def apply_cross_sectional_rank(items_factors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    借鉴 Qlib CSRankNorm：在候选池内进行截面百分位排名标准化。
    - 统一使用 FACTOR_WEIGHTS = {0.22, 0.23, 0.20, 0.22, 0.13} 加权求 qlib_composite；
    - 小样本（n < 10，尤其 n < 5）截面权重动态收缩 w_cs = 0.30 * min(1, (n - 1) / 9)。
    """
    n = len(items_factors)
    factor_keys = list(FACTOR_WEIGHTS.keys())
    if n <= 1:
        for obj in items_factors:
            fs = dict(obj["raw_scores"])
            obj["final_scores"] = fs
            obj["qlib_composite"] = round(sum(fs.get(k, 0.0) * w for k, w in FACTOR_WEIGHTS.items()), 1)
        return items_factors

    w_cs = 0.30 * min(1.0, (n - 1) / 9.0)
    w_abs = 1.0 - w_cs

    for k in factor_keys:
        vals = [obj["raw_scores"][k] for obj in items_factors]
        for idx, val in enumerate(vals):
            less = sum(1 for x in vals if x < val)
            equal = sum(1 for x in vals if x == val)
            rank_pct = ((less + 0.5 * (equal - 1)) / max(n - 1, 1)) * 100.0
            blended = round(w_abs * val + w_cs * rank_pct, 1)
            items_factors[idx].setdefault("final_scores", {})[k] = blended

    for obj in items_factors:
        fs = obj["final_scores"]
        obj["qlib_composite"] = round(sum(fs.get(k, 0.0) * w for k, w in FACTOR_WEIGHTS.items()), 1)
    return items_factors
