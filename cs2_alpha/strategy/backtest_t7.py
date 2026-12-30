"""借鉴 Backtrader 思想、硬编码 CS2 T+7/T+8 冷却锁与悠悠手续费摩擦的历史回测器。"""

from __future__ import annotations

from typing import Any, Dict, List

from cs2_alpha.strategy.indicators import calc_atr, calc_boll_full, calc_rsi_full, sma_series

HORIZON_MAX_HOLD = {
    "short": 14,
    "swing": 25,
    "mid": 50,
}


def _net_sell_proceeds(sell_price: float, fee_rate: float, fee_cap_cny: float) -> float:
    """计算扣除比例手续费（含单件封顶上限）后的实际卖出净回款。"""
    eff_fee = min(max(float(fee_rate), 0.0), 0.99)
    raw_fee = float(sell_price) * eff_fee
    cap = float(fee_cap_cny or 0.0)
    actual_fee = min(raw_fee, cap) if cap > 0.0 else raw_fee
    return float(sell_price) - actual_fee


def run_t7_backtest(
    points: List[Dict[str, Any]],
    *,
    horizon: str = "swing",
    fee_rate: float = 0.02,
    fee_cap_cny: float = 0.0,
    spread_pct: float = 2.5,
    lock_days: int = 8,
) -> Dict[str, Any]:
    """
    在单品历史日 K 上扫描同类波段买点并模拟交易：
    - 默认强制 `lock_days=8` 天锁仓（匹配 Steam 太平洋午夜解锁规则，可配置 7/8 天）；
    - 同根 K 线同时触及止损与止盈时按止损优先原则处理，止损检查日内 `lows[k]` 且跳空低开按 `min(open, sl_target)` 成交；
    - 有效交易笔数 `< 8` 笔时对胜率引入贝叶斯先验收缩（向 50% 收缩，权重 `n / (n + 6)`）。
    """
    eff_lock = max(1, int(lock_days))
    eff_fee = min(max(float(fee_rate), 0.0), 0.99)
    eff_cap = max(0.0, float(fee_cap_cny or 0.0))

    n = len(points)
    if n < 35 or n <= 25 + eff_lock:
        return {
            "trades_count": 0,
            "win_rate_pct": None,
            "raw_win_rate_pct": None,
            "avg_net_return_pct": None,
            "worst_t7_mae_pct": None,
            "avg_hold_days": None,
            "lock_days": eff_lock,
            "recent_trades": [],
            "note": f"历史日 K 仅 {n} 根（需 >=35 根），暂无法统计 T+{eff_lock} 历史胜率",
        }

    closes = [float(p["close"]) for p in points]
    highs = [float(p["high"]) for p in points]
    lows = [float(p["low"]) for p in points]
    ma20_s = sma_series(closes, 20)
    boll = calc_boll_full(closes, 20, 2.0)
    rsi = calc_rsi_full(closes, 14)
    rsi_s = rsi["series"]

    max_hold = max(HORIZON_MAX_HOLD.get(horizon, 25), eff_lock + 1)
    tp_mult = 0.09 if horizon == "short" else (0.14 if horizon == "swing" else 0.22)
    sl_mult = 0.08 if horizon == "short" else (0.11 if horizon == "swing" else 0.15)
    slippage = min(max(float(spread_pct if spread_pct is not None else 2.5), 0.5), 6.0) / 100.0 * 0.25

    trades: List[Dict[str, Any]] = []
    next_allowed_entry = 25

    for t in range(25, n - eff_lock):
        if t < next_allowed_entry:
            continue
        ma20 = ma20_s[t]
        r_t = rsi_s[t]
        bw_u = boll["series"]["upper"][t]
        bw_l = boll["series"]["lower"][t]
        if ma20 is None or r_t is None or bw_u is None or bw_l is None:
            continue

        c_t = closes[t]
        bias = (c_t - ma20) / ma20 * 100.0
        # 两类买点触发条件：
        # 1) 趋势低吸：站稳 MA20 附近 (-3.5% ~ +5.5%) 且 RSI 处于 40~64 健康区，当日止跌或高于昨日
        pullback_signal = (-3.5 <= bias <= 5.5) and (40.0 <= r_t <= 64.0) and (c_t >= closes[t - 1] * 0.995)
        # 2) 收口蓄势启动：带宽 <= 28% 且价格站上布林中轨、RSI 在 48~67
        bw_pct = (bw_u - bw_l) / ma20 * 100.0 if ma20 > 0 else 40.0
        squeeze_signal = (bw_pct <= 28.0) and (c_t >= ma20) and (48.0 <= r_t <= 67.0)

        if not (pullback_signal or squeeze_signal):
            continue

        entry_price = c_t * (1.0 + slippage)
        atr_slice = calc_atr(points[max(0, t - 20) : t + 1], 14).get("atr") or (c_t * 0.04)
        tp_target = max(entry_price * (1.0 + tp_mult), entry_price + 2.0 * atr_slice)
        sl_target = min(entry_price * (1.0 - sl_mult), entry_price - 1.8 * atr_slice)

        # 强制锁仓期统计最大不利回撤 MAE，禁售期内严禁卖出
        lock_end = min(t + eff_lock, n - 1)
        min_lock_low = min(lows[t + 1 : lock_end + 1])
        t7_mae_pct = round(
            (_net_sell_proceeds(min_lock_low, eff_fee, eff_cap) - entry_price) / entry_price * 100.0,
            2,
        )

        exit_idx = min(t + max_hold, n - 1)
        exit_price = closes[exit_idx]
        exit_reason = "到期平仓"

        for k in range(t + eff_lock, min(t + max_hold, n - 1) + 1):
            open_k = float(points[k]["open"])
            # 止损优先原则：先检查日内最低价是否触及或跳空击穿止损位
            if lows[k] <= sl_target:
                exit_idx = k
                exit_price = min(open_k, sl_target)
                exit_reason = "破位止损"
                break
            if highs[k] >= tp_target:
                exit_idx = k
                exit_price = max(tp_target, open_k) if open_k >= tp_target else tp_target
                exit_reason = "触及止盈"
                break

        net_ret = round(
            (_net_sell_proceeds(exit_price, eff_fee, eff_cap) - entry_price) / entry_price * 100.0,
            2,
        )
        trades.append(
            {
                "entry_ts": int(points[t]["timestamp"]),
                "exit_ts": int(points[exit_idx]["timestamp"]),
                "entry_price": round(entry_price, 2),
                "exit_price": round(exit_price, 2),
                "hold_days": exit_idx - t,
                "t7_mae_pct": t7_mae_pct,
                "net_return_pct": net_ret,
                "signal_kind": "蓄势启动" if squeeze_signal else "回踩低吸",
                "exit_reason": exit_reason,
            }
        )
        next_allowed_entry = exit_idx + 2

    if not trades:
        return {
            "trades_count": 0,
            "win_rate_pct": None,
            "raw_win_rate_pct": None,
            "avg_net_return_pct": None,
            "worst_t7_mae_pct": None,
            "avg_hold_days": None,
            "lock_days": eff_lock,
            "recent_trades": [],
            "note": "历史样本内未触发同类低吸/蓄势买点",
        }

    wins = sum(1 for tr in trades if tr["net_return_pct"] > 0)
    raw_wr_pct = round(wins / len(trades) * 100.0, 1)
    if len(trades) < 8:
        shrunk_wr = (wins + 0.5 * 6.0) / (len(trades) + 6.0)
        win_rate_pct = round(shrunk_wr * 100.0, 1)
        wr_note = f"，小样本贝叶斯收缩胜率 {win_rate_pct:.1f}%"
    else:
        win_rate_pct = raw_wr_pct
        wr_note = ""

    return {
        "trades_count": len(trades),
        "win_rate_pct": win_rate_pct,
        "raw_win_rate_pct": raw_wr_pct,
        "avg_net_return_pct": round(sum(tr["net_return_pct"] for tr in trades) / len(trades), 2),
        "worst_t7_mae_pct": round(min(tr["t7_mae_pct"] for tr in trades), 2),
        "avg_hold_days": round(sum(tr["hold_days"] for tr in trades) / len(trades), 1),
        "lock_days": eff_lock,
        "recent_trades": trades[-5:],
        "note": f"基于近 {n} 根日K模拟 {len(trades)} 次 T+{eff_lock} 锁仓交易（已扣 {eff_fee*100:.1f}% 费率+滑点{wr_note}）",
    }
