"""借鉴 Kronos 概率路径分布思想的未来 14 天 T+7 蒙特卡洛价格扇形锥生成器。"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List

import numpy as np


def _net_sell_proceeds(sell_price: float, fee_rate: float, fee_cap_cny: float) -> float:
    """计算扣除比例手续费（含单件封顶上限）后的实际卖出净回款。"""
    eff_fee = min(max(float(fee_rate), 0.0), 0.99)
    raw_fee = float(sell_price) * eff_fee
    cap = float(fee_cap_cny or 0.0)
    actual_fee = min(raw_fee, cap) if cap > 0.0 else raw_fee
    return float(sell_price) - actual_fee


def _clean_zero(val: float, digits: int = 2) -> float:
    """消除负零 (-0.0) 并按指定小数位四舍五入。"""
    if not math.isfinite(val):
        return 0.0
    rounded = round(float(val), digits)
    return 0.0 if rounded == 0.0 else rounded


def simulate_t7_price_cone(
    points: List[Dict[str, Any]],
    *,
    current_price: float,
    t1_price: float,
    stop_price: float,
    broad_regime_bias: float = 0.0,
    fee_rate: float = 0.02,
    fee_cap_cny: float = 0.0,
    horizon_days: int = 14,
    n_sims: int = 1000,
) -> Dict[str, Any]:
    """
    采用 3 日块自助重采样 (Block-Bootstrap) + EWMA 波动率缩放生成未来概率分布路径：
    - 使用 blake2b 跨进程确定性种子，确保跨进程 100% 可复现；
    - 指数加权 EWMA 波动率（lambda=0.94）与对数正态漂移项修正；
    - Day 7~14 可卖出窗口采用路径依赖顺序判定（同日或先触及止损则终止，不计入 T1 触达）；
    - 支持 horizon_days < 7 越界防护及 sim_net_returns 连续收益率输出。
    """
    if (
        horizon_days < 1
        or len(points) < 12
        or not math.isfinite(float(current_price))
        or float(current_price) <= 0.0
    ):
        return {
            "available": False,
            "horizon_days": int(horizon_days),
            "n_sims": int(n_sims),
            "days": [],
            "day7_median": None,
            "day14_median": None,
            "prob_t7_net_profit_pct": None,
            "prob_unlock_hit_t1_pct": None,
            "prob_t7_below_stop_pct": None,
            "t7_var90_pct": None,
            "sim_net_returns": [],
        }

    cp = float(current_price)
    t1_px = float(t1_price)
    sl_px = float(stop_price)
    eff_fee = min(max(float(fee_rate), 0.0), 0.99)
    eff_cap = max(0.0, float(fee_cap_cny or 0.0))
    eff_sims = max(1, int(n_sims))
    eff_horizon = int(horizon_days)

    closes = np.array([float(p["close"]) for p in points], dtype=np.float64)
    log_rets = np.diff(np.log(np.maximum(closes, 0.01)))
    if len(log_rets) < 8:
        return {
            "available": False,
            "horizon_days": eff_horizon,
            "n_sims": eff_sims,
            "days": [],
            "day7_median": None,
            "day14_median": None,
            "prob_t7_net_profit_pct": None,
            "prob_unlock_hit_t1_pct": None,
            "prob_t7_below_stop_pct": None,
            "t7_var90_pct": None,
            "sim_net_returns": [],
        }

    # 1. 全样本波动率与递推 EWMA 波动率（lambda=0.94）
    sigma_raw = float(np.std(log_rets))
    if not math.isfinite(sigma_raw) or sigma_raw <= 1e-12:
        sigma_raw = 0.02

    ewma_var = float(log_rets[0] ** 2)
    for r in log_rets[1:]:
        ewma_var = 0.94 * ewma_var + 0.06 * float(r ** 2)
    sigma_ewma = math.sqrt(max(ewma_var, 1e-12))

    vol_scale = min(max(sigma_ewma / max(sigma_raw, 1e-6), 0.7), 1.45)
    sigma_scaled = sigma_raw * vol_scale

    centered = log_rets - float(np.mean(log_rets))
    recent_rets = log_rets[-20:] if len(log_rets) >= 20 else log_rets
    drift_base = min(max(float(np.mean(recent_rets)) * 0.35 + float(broad_regime_bias) * 0.001, -0.004), 0.005)
    # 对数正态方差漂移修正项：-0.5 * (sigma_scaled^2 - sigma_raw^2)
    drift = drift_base - 0.5 * (sigma_scaled ** 2 - sigma_raw ** 2)

    # 2. blake2b 跨进程确定性随机种子
    last_ts = int(points[-1]["timestamp"])
    seed_bytes = hashlib.blake2b(
        f"{last_ts}:{cp:.2f}:{len(points)}".encode("utf-8"),
        digest_size=4,
    ).digest()
    seed = int.from_bytes(seed_bytes, "little")
    rng = np.random.default_rng(seed)

    # 3. 3 日块自助重采样（修正上界 len(centered) - block_len + 1，使末尾完整块可达）
    block_len = 3
    sim_rets = np.empty((eff_sims, eff_horizon), dtype=np.float64)
    if len(centered) < block_len:
        for i in range(eff_sims):
            picks = rng.integers(0, len(centered), size=eff_horizon)
            sim_rets[i, :] = centered[picks] * vol_scale + drift
    else:
        max_start = max(len(centered) - block_len + 1, 1)
        n_blocks = math.ceil(eff_horizon / block_len)
        for i in range(eff_sims):
            starts = rng.integers(0, max_start, size=n_blocks)
            seq = np.concatenate([centered[s : s + block_len] for s in starts])[:eff_horizon]
            sim_rets[i, :] = seq * vol_scale + drift

    cum_paths = cp * np.exp(np.cumsum(sim_rets, axis=1))  # shape: (eff_sims, eff_horizon)
    cum_paths = np.clip(cum_paths, cp * 0.35, cp * 2.5)

    days_out: List[Dict[str, Any]] = []
    for d in range(eff_horizon):
        col = cum_paths[:, d]
        p10, p25, p50, p75, p90 = np.percentile(col, [10, 25, 50, 75, 90])
        days_out.append(
            {
                "day_offset": d + 1,
                "timestamp": last_ts + (d + 1) * 86400,
                "p10": round(float(p10), 2),
                "p25": round(float(p25), 2),
                "p50": round(float(p50), 2),
                "p75": round(float(p75), 2),
                "p90": round(float(p90), 2),
            }
        )

    # 4. horizon_days < 7 越界防护
    if eff_horizon < 7:
        return {
            "available": True,
            "horizon_days": eff_horizon,
            "n_sims": eff_sims,
            "days": days_out,
            "day7_median": None,
            "day14_median": days_out[-1]["p50"] if days_out else None,
            "prob_t7_net_profit_pct": None,
            "prob_unlock_hit_t1_pct": None,
            "prob_t7_below_stop_pct": None,
            "t7_var90_pct": None,
            "sim_net_returns": [],
        }

    day7_prices = cum_paths[:, 6]  # Day +7 (0-indexed = 6)
    day7_net_ok = sum(1 for px in day7_prices if _net_sell_proceeds(float(px), eff_fee, eff_cap) >= cp)
    prob_t7_profit = day7_net_ok / eff_sims * 100.0
    prob_hit_stop_t7 = float(np.mean(day7_prices <= sl_px) * 100.0)

    p10_day7 = float(np.percentile(day7_prices, 10))
    t7_var90_pct = _clean_zero((_net_sell_proceeds(p10_day7, eff_fee, eff_cap) - cp) / cp * 100.0, 2)

    # 5. Day 7~14 可卖出窗口：严格路径依赖顺序判定（止损优先于止盈，跳空按 min(price_d, stop_price)）
    unlock_window = cum_paths[:, 6:]
    hit_t1_count = 0
    sim_net_returns: List[float] = []

    for i in range(eff_sims):
        path = unlock_window[i]
        exit_price = float(path[-1])
        for price_d_raw in path:
            price_d = float(price_d_raw)
            if price_d <= sl_px:
                exit_price = min(price_d, sl_px)
                break
            if price_d >= t1_px:
                hit_t1_count += 1
                exit_price = t1_px
                break
        net_ret = (_net_sell_proceeds(exit_price, eff_fee, eff_cap) - cp) / cp
        sim_net_returns.append(round(float(net_ret), 6))

    prob_hit_t1 = hit_t1_count / eff_sims * 100.0

    return {
        "available": True,
        "horizon_days": eff_horizon,
        "n_sims": eff_sims,
        "days": days_out,
        "day7_median": days_out[6]["p50"],
        "day14_median": days_out[-1]["p50"],
        "prob_t7_net_profit_pct": round(prob_t7_profit, 1),
        "prob_unlock_hit_t1_pct": round(prob_hit_t1, 1),
        "prob_t7_below_stop_pct": round(prob_hit_stop_t7, 1),
        "t7_var90_pct": t7_var90_pct,
        "sim_net_returns": sim_net_returns,
    }
