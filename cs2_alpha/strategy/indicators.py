"""技术指标计算引擎（MA / EMA / MACD / RSI14 / BOLL / ATR14 / 箱体与斐波那契位）。"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def _round_or_none(v: Optional[float], digits: int = 2) -> Optional[float]:
    if v is None or math.isnan(v) or math.isinf(v):
        return None
    return round(float(v), digits)


def sma_series(values: List[float], window: int) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= window:
            acc -= values[i - window]
        if i >= window - 1:
            out.append(round(acc / window, 4))
        else:
            out.append(None)
    return out


def ema_series(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1.0 - k))
    return out


def calc_ma_system(closes: List[float]) -> Dict[str, Any]:
    if not closes:
        return {"series": {}, "latest": {}, "alignment": "数据不足"}
    ma5_s = sma_series(closes, 5)
    ma10_s = sma_series(closes, 10)
    ma20_s = sma_series(closes, 20)
    ma60_s = sma_series(closes, 60)
    ma120_s = sma_series(closes, 120)

    now = closes[-1]
    ma5 = ma5_s[-1]
    ma10 = ma10_s[-1]
    ma20 = ma20_s[-1]
    ma60 = ma60_s[-1]
    ma120 = ma120_s[-1]

    alignment = _ma_alignment(ma5, ma10, ma20, ma60)
    bias_ma20 = round((now - ma20) / ma20 * 100.0, 2) if ma20 and ma20 > 0 else None
    bias_ma60 = round((now - ma60) / ma60 * 100.0, 2) if ma60 and ma60 > 0 else None

    spread_short = None
    if ma5 and ma10 and ma20 and ma20 > 0:
        spread_short = round((max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / ma20 * 100.0, 2)

    return {
        "series": {
            "ma5": [ _round_or_none(x, 2) for x in ma5_s ],
            "ma10": [ _round_or_none(x, 2) for x in ma10_s ],
            "ma20": [ _round_or_none(x, 2) for x in ma20_s ],
            "ma60": [ _round_or_none(x, 2) for x in ma60_s ],
            "ma120": [ _round_or_none(x, 2) for x in ma120_s ],
        },
        "latest": {
            "ma5": _round_or_none(ma5, 2),
            "ma10": _round_or_none(ma10, 2),
            "ma20": _round_or_none(ma20, 2),
            "ma60": _round_or_none(ma60, 2),
            "ma120": _round_or_none(ma120, 2),
            "bias_ma20_pct": bias_ma20,
            "bias_ma60_pct": bias_ma60,
            "spread_short_pct": spread_short,
        },
        "alignment": alignment,
    }


def _ma_alignment(
    ma5: Optional[float], ma10: Optional[float], ma20: Optional[float], ma60: Optional[float]
) -> str:
    if None in (ma5, ma10, ma20):
        return "数据不足"
    assert ma5 is not None and ma10 is not None and ma20 is not None
    spread_short = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / ma20 * 100.0 if ma20 > 0 else 99.0
    if spread_short <= 2.5:
        if ma60 is not None and ma20 >= ma60 * 0.99:
            return "高位粘合蓄势"
        return "短中均线高度粘合"
    if ma5 > ma10 > ma20:
        if ma60 is not None and ma20 > ma60:
            return "完全多头排列"
        return "短线多头排列"
    if ma5 < ma10 < ma20:
        if ma60 is not None and ma20 < ma60:
            return "完全空头排列"
        return "短线空头排列"
    return "均线交错震荡"


def calc_macd_full(closes: List[float], fast: int = 12, slow: int = 26, signal: int = 9) -> Dict[str, Any]:
    if len(closes) < 5:
        return {"series": {"dif": [], "dea": [], "hist": []}, "latest": None}

    ema_f = ema_series(closes, fast)
    ema_s = ema_series(closes, slow)
    dif = [f - s for f, s in zip(ema_f, ema_s)]
    dea = ema_series(dif, signal)
    hist = [(d - e) * 2.0 for d, e in zip(dif, dea)]

    if len(closes) < slow + 2:
        return {
            "series": {
                "dif": [round(x, 3) for x in dif],
                "dea": [round(x, 3) for x in dea],
                "hist": [round(x, 3) for x in hist],
            },
            "latest": {
                "dif": round(dif[-1], 2),
                "dea": round(dea[-1], 2),
                "hist": round(hist[-1], 2),
                "prev_hist": round(hist[-2], 2),
                "cross_state": "水上金叉延续" if dif[-1] > dea[-1] and dif[-1] > 0 else ("水下金叉延续" if dif[-1] > dea[-1] else "空头整理"),
                "momentum": "动能边际转强" if hist[-1] > hist[-2] else "动能边际转弱",
                "zone": "零轴上方" if dif[-1] > 0 else "零轴下方",
                "divergence": None,
            },
        }

    d_now, e_now, h_now = dif[-1], dea[-1], hist[-1]
    d_prev, e_prev, h_prev = dif[-2], dea[-2], hist[-2]
    h_prev2 = hist[-3]

    if d_prev <= e_prev and d_now > e_now:
        cross = "刚金叉"
    elif d_prev >= e_prev and d_now < e_now:
        cross = "刚死叉"
    elif d_now > e_now:
        cross = "水上金叉延续" if d_now > 0 else "水下金叉延续"
    else:
        cross = "水上死叉延续" if d_now > 0 else "水下死叉延续"

    if h_now > h_prev > h_prev2:
        mom = "柱体连续放大(多头加速)" if h_now > 0 else "绿柱连续缩短(空头减弱)"
    elif h_now < h_prev < h_prev2:
        mom = "红柱连续缩短(动能减弱)" if h_now > 0 else "绿柱连续放大(空头加速)"
    elif h_now > h_prev:
        mom = "动能边际转强"
    elif h_now < h_prev:
        mom = "动能边际转弱"
    else:
        mom = "动能持平"

    # 简易 20 日顶底背离初筛
    divergence = None
    if len(closes) >= 20:
        recent_c = closes[-20:]
        recent_d = dif[-20:]
        if recent_c[-1] >= max(recent_c[:-3]) * 0.99 and recent_d[-1] < max(recent_d[:-3]) * 0.85 and d_now > 0:
            divergence = "疑似顶背离"
        elif recent_c[-1] <= min(recent_c[:-3]) * 1.01 and recent_d[-1] > min(recent_d[:-3]) * 0.85 and d_now < 0:
            divergence = "疑似底背离"

    return {
        "series": {
            "dif": [round(x, 3) for x in dif],
            "dea": [round(x, 3) for x in dea],
            "hist": [round(x, 3) for x in hist],
        },
        "latest": {
            "dif": round(d_now, 2),
            "dea": round(e_now, 2),
            "hist": round(h_now, 2),
            "prev_hist": round(h_prev, 2),
            "cross_state": cross,
            "momentum": mom,
            "zone": "零轴上方" if d_now > 0 and e_now > 0 else ("零轴下方" if d_now < 0 and e_now < 0 else "零轴附近"),
            "divergence": divergence,
        },
    }


def calc_rsi_full(closes: List[float], period: int = 14) -> Dict[str, Any]:
    n = len(closes)
    if n < period + 1:
        return {"series": [None] * n, "latest": None, "state": "数据不足"}

    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, n)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, n)]

    series: List[Optional[float]] = [None] * period
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    series.append(_rsi_val(avg_gain, avg_loss))

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        series.append(_rsi_val(avg_gain, avg_loss))

    latest = series[-1]
    return {
        "series": series,
        "latest": latest,
        "state": rsi_label(latest),
    }


def _rsi_val(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def rsi_label(r: Optional[float]) -> str:
    if r is None:
        return "数据不足"
    if r >= 72:
        return "超买"
    if r >= 58:
        return "偏强"
    if r >= 44:
        return "中性"
    if r >= 30:
        return "偏弱"
    return "超卖"


def calc_boll_full(closes: List[float], period: int = 20, k: float = 2.0) -> Dict[str, Any]:
    n = len(closes)
    upper_s: List[Optional[float]] = [None] * n
    mid_s: List[Optional[float]] = [None] * n
    lower_s: List[Optional[float]] = [None] * n
    bws: List[float] = []

    if n < period:
        return {
            "series": {"upper": upper_s, "mid": mid_s, "lower": lower_s},
            "latest": None,
        }

    for i in range(period - 1, n):
        window = closes[i - period + 1 : i + 1]
        mid = sum(window) / period
        var = sum((x - mid) ** 2 for x in window) / period
        std = math.sqrt(max(var, 0.0))
        upper = mid + k * std
        lower = max(mid - k * std, 0.01)
        bw = (upper - lower) / mid * 100.0 if mid > 0 else 0.0
        upper_s[i] = round(upper, 2)
        mid_s[i] = round(mid, 2)
        lower_s[i] = round(lower, 2)
        bws.append(bw)

    u_now = upper_s[-1]
    m_now = mid_s[-1]
    l_now = lower_s[-1]
    bw_now = round(bws[-1], 2)
    pct_b = round((closes[-1] - l_now) / (u_now - l_now) * 100.0, 1) if (u_now and l_now and u_now > l_now) else 50.0
    recent_bws = bws[-30:] if len(bws) >= 30 else bws
    rank = round(sum(1 for x in recent_bws if x <= bws[-1]) / len(recent_bws) * 100.0, 1)

    squeeze_hint = (
        "明显收口" if rank <= 25 else ("中等收敛" if rank <= 50 else ("扩张中" if rank >= 75 else "常态"))
    )

    return {
        "series": {"upper": upper_s, "mid": mid_s, "lower": lower_s},
        "latest": {
            "upper": u_now,
            "mid": m_now,
            "lower": l_now,
            "bandwidth_pct": bw_now,
            "pct_b": pct_b,
            "bw_percentile_30d": rank,
            "bw_min_30d": round(min(recent_bws), 2),
            "bw_max_30d": round(max(recent_bws), 2),
            "squeeze_hint": squeeze_hint,
        },
    }


def calc_atr(points: List[Dict[str, Any]], period: int = 14) -> Dict[str, Any]:
    if len(points) < 2:
        return {"atr": None, "atr_pct": None}
    trs: List[float] = []
    for i in range(1, len(points)):
        h = float(points[i]["high"])
        l = float(points[i]["low"])
        prev_c = float(points[i - 1]["close"])
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        trs.append(max(tr, 0.0))

    if len(trs) < period:
        atr = sum(trs) / len(trs)
    else:
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period

    last_close = float(points[-1]["close"])
    atr_pct = round(atr / last_close * 100.0, 2) if last_close > 0 else None
    return {"atr": round(atr, 2), "atr_pct": atr_pct}


def calc_pivots_and_fib(points: List[Dict[str, Any]], summary_1y: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not points:
        return {}
    closes = [float(p["close"]) for p in points]
    highs = [float(p["high"]) for p in points]
    lows = [float(p["low"]) for p in points]
    now = closes[-1]

    def _window_stats(k: int) -> Dict[str, Any]:
        w_h = max(highs[-k:])
        w_l = min(lows[-k:])
        ret = round((now - closes[-min(k + 1, len(closes))]) / closes[-min(k + 1, len(closes))] * 100.0, 2)
        dd = round((now - w_h) / w_h * 100.0, 2) if w_h > 0 else 0.0
        rb = round((now - w_l) / w_l * 100.0, 2) if w_l > 0 else 0.0
        rng = round((w_h - w_l) / w_l * 100.0, 2) if w_l > 0 else 0.0
        return {"high": round(w_h, 2), "low": round(w_l, 2), "ret_pct": ret, "drawdown_pct": dd, "rebound_pct": rb, "range_pct": rng}

    s10 = _window_stats(min(10, len(points)))
    s20 = _window_stats(min(20, len(points)))
    s60 = _window_stats(min(60, len(points)))

    hi_1y = float((summary_1y or {}).get("highestPrice") or s60["high"])
    lo_1y = float((summary_1y or {}).get("lowestPrice") or s60["low"])
    if hi_1y < max(highs):
        hi_1y = max(highs)
    if lo_1y > min(lows) or lo_1y <= 0:
        lo_1y = min(lows)
    pos_1y_pct = round((now - lo_1y) / (hi_1y - lo_1y) * 100.0, 1) if hi_1y > lo_1y else 50.0

    # 1Y 下跌波段的斐波那契阻力回撤位（从 1Y 低点向 1Y 高点反弹）
    span_1y = max(hi_1y - lo_1y, 0.01)
    fib_1y = {
        "fib_236": round(lo_1y + span_1y * 0.236, 2),
        "fib_382": round(lo_1y + span_1y * 0.382, 2),
        "fib_500": round(lo_1y + span_1y * 0.500, 2),
        "fib_618": round(lo_1y + span_1y * 0.618, 2),
    }

    # 近期局部波动率收口判定（近 10 日振幅 vs 近 30 日振幅）
    s30 = _window_stats(min(30, len(points)))
    box_compression = round(s10["range_pct"] / max(s30["range_pct"], 1.0), 2)

    return {
        "ret_1d_pct": round((now - closes[-2]) / closes[-2] * 100.0, 2) if len(closes) >= 2 else 0.0,
        "ret_3d_pct": round((now - closes[-4]) / closes[-4] * 100.0, 2) if len(closes) >= 4 else 0.0,
        "ret_7d_pct": round((now - closes[-8]) / closes[-8] * 100.0, 2) if len(closes) >= 8 else 0.0,
        "ret_14d_pct": round((now - closes[-15]) / closes[-15] * 100.0, 2) if len(closes) >= 15 else 0.0,
        "ret_30d_pct": round((now - closes[-31]) / closes[-31] * 100.0, 2) if len(closes) >= 31 else s20["ret_pct"],
        "ret_60d_pct": round((now - closes[-61]) / closes[-61] * 100.0, 2) if len(closes) >= 61 else s60["ret_pct"],
        "s10": s10,
        "s20": s20,
        "s30": s30,
        "s60": s60,
        "high_1y": round(hi_1y, 2),
        "low_1y": round(lo_1y, 2),
        "pos_1y_pct": pos_1y_pct,
        "drawdown_1y_pct": round((now - hi_1y) / hi_1y * 100.0, 2) if hi_1y > 0 else 0.0,
        "fib_1y": fib_1y,
        "box_compression": box_compression,
    }
