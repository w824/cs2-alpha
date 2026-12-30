"""F5：真实 Walk-Forward 多标的策略回测与参数沙盒引擎（严格零未来函数、共享打分核、CRO 风控、ATR/滑点与 T+7 锁定）。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import numpy as np

from cs2_alpha.data.db import Database
from cs2_alpha.strategy.factors import apply_cross_sectional_rank
from cs2_alpha.strategy.indicators import calc_ma_system, calc_rsi_full
from cs2_alpha.strategy.scoring_core import (
    HORIZON_PROFILES,
    breakeven_price,
    clamp,
    evaluate_broad_regime,
    evaluate_historical_slice,
    normalize_horizon,
    unit_fee,
)

TZ_CN = timezone(timedelta(hours=8))


def _unit_fee(sell_price: float, fee_rate: float, fee_cap_cny: float) -> float:
    return unit_fee(sell_price, fee_rate, fee_cap_cny)


def _score_candidate_on_slice(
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
    仅基于截断至当日 t 的历史 OHLC 切片调用共享打分核（scoring_core），
    触发 CRO 一票否决或样本不足时返回 None。
    """
    ev = evaluate_historical_slice(
        bars_hist,
        broad=broad,
        horizon=horizon,
        fee_rate=fee_rate,
        fee_cap_cny=fee_cap_cny,
        rsi_veto_threshold=rsi_veto_threshold,
        spread_pct=spread_pct,
    )
    if ev is None:
        return None
    if (ev.get("risk_veto") or {}).get("triggered"):
        return None
    return ev


def _compute_slice_breadth(
    bars_histories: Dict[int, List[Dict[str, float]]],
) -> Dict[str, Any]:
    """仅基于截至当日 t 的各标的截断历史计算池内市场广度（零未来函数）。"""
    total = 0
    above_ma20 = 0
    bull_ma = 0
    overbought = 0
    for hist in bars_histories.values():
        if len(hist) < 20:
            continue
        closes = [float(b["close"]) for b in hist]
        cp = closes[-1]
        if cp <= 0:
            continue
        total += 1
        ma_info = calc_ma_system(closes)
        ma20 = (ma_info.get("latest") or {}).get("ma20")
        if ma20 and cp > float(ma20):
            above_ma20 += 1
        if "多头" in str(ma_info.get("alignment") or ""):
            bull_ma += 1
        rsi_v = calc_rsi_full(closes, 14).get("latest")
        if rsi_v is not None and float(rsi_v) >= 70.0:
            overbought += 1

    denom = max(total, 1)
    return {
        "total": total,
        "above_ma20_count": above_ma20,
        "above_ma20_pct": round(above_ma20 / denom * 100.0, 1) if total > 0 else 0.0,
        "bull_ma_count": bull_ma,
        "bull_ma_pct": round(bull_ma / denom * 100.0, 1) if total > 0 else 0.0,
        "overbought_count": overbought,
        "overbought_pct": round(overbought / denom * 100.0, 1) if total > 0 else 0.0,
    }


def run_walkforward_backtest(
    db: Database,
    *,
    item_ids: Optional[List[int]] = None,
    initial_capital: float = 10000.0,
    horizon: str = "swing",
    fee_rate: float = 0.02,
    fee_cap_cny: float = 0.0,
    lock_days: int = 8,
    min_score_threshold: float = 68.0,
    rsi_veto_threshold: float = 73.0,
    tp1_pct: Optional[float] = None,
    stop_loss_pct: Optional[float] = None,
    max_positions: int = 3,
    max_hold_days: Optional[int] = None,
    use_broad_filter: bool = True,
    spread_pct: float = 1.5,
    slippage_pct: float = 0.5,
    use_atr_levels: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    真实多标的对齐 Walk-Forward 策略回测（严格禁止读取 t+1 及以后未来数据）。
    - 复用 scoring_core.py 的 HORIZON_PROFILES、大盘五态、四维共振打分、ATR 动态止盈止损与 CRO 风控；
    - 支持买卖点差（spread_pct）与单边成交滑点（slippage_pct）双边冲击成本建模；
    - 支持同日多候选 Qlib CSRankNorm 横截面排序择优开仓。
    """
    init_cap = float(initial_capital)
    if not math.isfinite(init_cap) or init_cap < 100.0:
        raise ValueError("初始资金 initial_capital 必须 >= 100。")

    norm_horizon = normalize_horizon(horizon)
    profile = HORIZON_PROFILES[norm_horizon]

    eff_fee = clamp(float(fee_rate), 0.0, 0.25)
    eff_cap = max(0.0, float(fee_cap_cny or 0.0))
    eff_lock = max(7, min(int(lock_days), 15))
    eff_max_pos = max(1, min(int(max_positions), 10))

    raw_hold = profile["max_hold_days"] if max_hold_days is None else int(max_hold_days)
    eff_hold = max(eff_lock + 1, min(int(raw_hold), 120))

    # 若未显式指定固定止盈/止损百分比，默认启用与实盘一致的 ATR 动态止盈止损（受 horizon 驱动）
    if use_atr_levels is None:
        eff_use_atr = (tp1_pct is None) and (stop_loss_pct is None)
    else:
        eff_use_atr = bool(use_atr_levels)

    eff_tp = clamp(
        float(tp1_pct) if tp1_pct is not None else round(float(profile["tp1_mult"]) * 100.0, 1),
        2.0,
        100.0,
    )
    eff_sl = clamp(
        float(stop_loss_pct) if stop_loss_pct is not None else round(float(profile["sl_max_pct"]) * 100.0, 1),
        2.0,
        60.0,
    )
    eff_spread = clamp(float(spread_pct), 0.0, 15.0)
    eff_slippage = clamp(float(slippage_pct), 0.0, 10.0)
    # 买卖双边冲击成本：买入承担半点差 + 滑点，卖出承担半点差 + 滑点（额外于卖出平台手续费）
    half_spread = eff_spread / 200.0
    slip_frac = eff_slippage / 100.0
    buy_impact = 1.0 + half_spread + slip_frac
    sell_impact = max(0.5, 1.0 - half_spread - slip_frac)

    all_items = db.list_watchlist()
    if item_ids:
        id_set = {int(i) for i in item_ids}
        items = [it for it in all_items if int(it["id"]) in id_set]
    else:
        items = all_items

    if not items:
        return {
            "available": False,
            "reason": "当前观察/持仓池为空，无法运行 Walk-Forward 回测。",
        }

    pairs = [(str(it["market_hash_name"]), str(it.get("special_style") or "")) for it in items]
    klines_yp = db.get_klines_batch(pairs, platform="YOUPIN", granularity="day")
    klines_bf = db.get_klines_batch(pairs, platform="BUFF", granularity="day")

    # 按自然日构建各标的日K字典
    item_bars: Dict[int, Dict[str, Dict[str, float]]] = {}
    item_meta: Dict[int, Dict[str, Any]] = {}
    all_dates_set = set()

    for it, key in zip(items, pairs):
        kobj = klines_yp.get(key) or klines_bf.get(key) or {}
        pts = kobj.get("points") or []
        bars_by_day: Dict[str, Dict[str, float]] = {}
        for p in pts:
            ts = p.get("timestamp")
            try:
                o = float(p["open"])
                h = float(p["high"])
                l = float(p["low"])
                c = float(p["close"])
            except (KeyError, TypeError, ValueError):
                continue
            if ts and min(o, h, l, c) > 0:
                d_str = datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d")
                bars_by_day[d_str] = {
                    "open": o,
                    "high": max(h, o, c),
                    "low": min(l, o, c),
                    "close": c,
                }
        if len(bars_by_day) >= 35:
            iid = int(it["id"])
            item_bars[iid] = bars_by_day
            item_meta[iid] = it
            all_dates_set.update(bars_by_day.keys())

    dates = sorted(all_dates_set)
    if len(item_bars) == 0 or len(dates) < 30:
        return {
            "available": False,
            "reason": f"有效日K不足（需至少 1 款标的存在 >=35 根且总交易日 >=30 天，当前有效标的 {len(item_bars)} 款，交易日 {len(dates)} 天）。",
        }

    broad_kline = db.get_broad("kline_day") or {}
    broad_by_day: Dict[str, Dict[str, float]] = {}
    for p in broad_kline.get("points") or []:
        ts = p.get("timestamp")
        c = p.get("close")
        if ts and c and float(c) > 0:
            c_f = float(c)
            h_f = float(p.get("high") or c_f)
            l_f = float(p.get("low") or c_f)
            o_f = float(p.get("open") or c_f)
            d_str = datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d")
            broad_by_day[d_str] = {
                "open": o_f,
                "high": max(h_f, o_f, c_f),
                "low": min(l_f, o_f, c_f),
                "close": c_f,
            }

    warmup = min(25, max(15, len(dates) // 4))
    cash = init_cap
    positions: List[Dict[str, Any]] = []
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []

    # 按标的预先维护截至 day_idx 的 OHLC 历史序列（严格增量追加，杜绝未来信息泄露）
    bars_histories: Dict[int, List[Dict[str, float]]] = {iid: [] for iid in item_bars}
    last_known_close: Dict[int, float] = {}
    broad_bars_hist: List[Dict[str, float]] = []
    bench_base: Optional[float] = None

    for day_idx, d_str in enumerate(dates):
        for iid, bars in item_bars.items():
            bar = bars.get(d_str)
            if bar is not None:
                bars_histories[iid].append(bar)
                last_known_close[iid] = bar["close"]

        if d_str in broad_by_day:
            broad_bars_hist.append(broad_by_day[d_str])

        if day_idx < warmup:
            continue

        if bench_base is None and broad_bars_hist:
            bench_base = broad_bars_hist[-1]["close"]

        # Step A: 持仓出场检查（严格遵守 T+7 lock_days、止损优先与卖出点差滑点）
        remaining_positions: List[Dict[str, Any]] = []
        for pos in positions:
            iid = int(pos["item_id"])
            bar = item_bars[iid].get(d_str)
            hold_days = day_idx - int(pos["buy_day_idx"])
            if bar is None or hold_days < eff_lock:
                remaining_positions.append(pos)
                continue

            raw_exit_price: Optional[float] = None
            exit_reason: Optional[str] = None
            if bar["low"] <= pos["stop_price"]:
                raw_exit_price = min(bar["open"], pos["stop_price"])
                exit_reason = "stop_loss"
            elif bar["high"] >= pos["tp_price"]:
                raw_exit_price = max(bar["open"], pos["tp_price"])
                exit_reason = "take_profit"
            elif hold_days >= eff_hold:
                raw_exit_price = bar["close"]
                exit_reason = "time_exit"

            if raw_exit_price is None or exit_reason is None:
                remaining_positions.append(pos)
                continue

            exit_price = max(0.01, float(raw_exit_price) * sell_impact)
            qty = int(pos["qty"])
            buy_px = float(pos["buy_price"])
            unit_net = exit_price - _unit_fee(exit_price, eff_fee, eff_cap)
            proceeds = unit_net * qty
            cost_total = buy_px * qty
            net_pnl = round(proceeds - cost_total, 2)
            net_ret_pct = round((unit_net - buy_px) / buy_px * 100.0, 2)
            cash += proceeds
            trades.append(
                {
                    "item_id": iid,
                    "label_cn": pos["label_cn"],
                    "buy_date": pos["buy_date"],
                    "sell_date": d_str,
                    "hold_days": hold_days,
                    "qty": qty,
                    "buy_price": round(buy_px, 2),
                    "sell_price": round(exit_price, 2),
                    "net_pnl_cny": 0.0 if net_pnl == 0.0 else net_pnl,
                    "net_return_pct": 0.0 if net_ret_pct == 0.0 else net_ret_pct,
                    "exit_reason": exit_reason,
                }
            )
        positions = remaining_positions

        # Step B: 大盘五态与池内广度评估（严格仅使用截断至当日的大盘与池内历史）
        breadth = _compute_slice_breadth(bars_histories)
        effective_min_score = float(min_score_threshold)
        allow_new_entry = True

        if use_broad_filter and len(broad_bars_hist) >= 20:
            broad_ctx = evaluate_broad_regime(
                None,
                {"points": broad_bars_hist},
                items_breadth=breadth,
            )
            b_rsi = broad_ctx.get("rsi14")
            b_regime = broad_ctx.get("regime_code")
            if (b_rsi is not None and float(b_rsi) >= 80.0) or b_regime == "overheated_top":
                allow_new_entry = False
            elif b_regime == "bear_risk":
                effective_min_score += 6.0
        else:
            broad_ctx = {
                "regime_code": "sideways_range",
                "base_market_score": 12.5,
                "chg_7d_pct": 0.0,
                "chg_14d_pct": 0.0,
                "rsi14": None,
                "breadth": breadth,
            }

        # Step C: 共享核四维打分 + CRO 否决 + 横截面排序择优开仓
        held_ids = {int(p["item_id"]) for p in positions}
        if allow_new_entry and len(positions) < eff_max_pos and cash > 0:
            scored: List[Dict[str, Any]] = []
            for iid, bars in item_bars.items():
                if iid in held_ids or d_str not in bars:
                    continue
                hist = bars_histories[iid]
                ev = _score_candidate_on_slice(
                    hist,
                    broad=broad_ctx,
                    horizon=norm_horizon,
                    fee_rate=eff_fee,
                    fee_cap_cny=eff_cap,
                    rsi_veto_threshold=float(rsi_veto_threshold),
                    spread_pct=eff_spread,
                )
                if ev is not None and float(ev["total_score"]) >= effective_min_score:
                    scored.append(
                        {
                            "item_id": iid,
                            "score": float(ev["total_score"]),
                            "close": bars[d_str]["close"],
                            "levels": ev["levels"],
                            "factors": ev["factors"],
                            "atr_info": ev.get("atr_info") or {},
                        }
                    )

            if scored:
                apply_cross_sectional_rank([c["factors"] for c in scored])
                scored.sort(
                    key=lambda x: (
                        x["score"],
                        float((x["factors"] or {}).get("qlib_composite") or 0.0),
                        float((x["levels"] or {}).get("net_rr_ratio") or -999.0),
                        -x["item_id"],
                    ),
                    reverse=True,
                )

            for cand in scored:
                if len(positions) >= eff_max_pos:
                    break
                cur_equity = cash + sum(
                    int(p["qty"]) * last_known_close.get(int(p["item_id"]), float(p["buy_price"]))
                    for p in positions
                )
                slot_budget = min(cash, cur_equity / eff_max_pos)
                close_px = float(cand["close"])
                buy_px = close_px * buy_impact
                if buy_px <= 0 or slot_budget < buy_px:
                    continue
                qty = int(slot_budget // buy_px)
                if qty < 1:
                    continue
                cost_amt = buy_px * qty
                cash -= cost_amt
                iid = int(cand["item_id"])

                atr_info = cand.get("atr_info") or {}
                if eff_use_atr:
                    # 直接以含滑点与点差的实际买入价 buy_px 为锚点构建 ATR 动态止盈/止损，
                    # 避免低吸锚点低于现价时导致止盈位倒挂并在净保本线下方平仓
                    atr_raw = atr_info.get("atr")
                    atr_val = max(
                        float(atr_raw) if (atr_raw is not None and float(atr_raw) > 0) else close_px * 0.035,
                        close_px * 0.012,
                    )
                    atr_pct = atr_val / max(close_px, 0.01) * 100.0
                    tp_raw = max(
                        buy_px * (1.0 + float(profile["tp1_mult"])),
                        buy_px + float(profile["tp1_atr_mult"]) * atr_val,
                    )
                    # 保底净盈：止盈价需覆盖卖出冲击成本与平台手续费后再留出至少 +3% 净盈利空间
                    net_be_sell = breakeven_price(buy_px, eff_fee, eff_cap) / max(sell_impact, 0.5)
                    tp_price = round(max(tp_raw, net_be_sell * 1.03), 4)

                    vol_ratio = clamp((atr_pct - 3.5) / 5.5, 0.0, 1.0)
                    h_scale = {"short": 0.85, "swing": 1.00, "mid": 1.25}.get(norm_horizon, 1.00)
                    min_sl_pct = clamp((0.050 + 0.050 * vol_ratio) * h_scale, 0.045, 0.130)
                    max_sl_pct = clamp((0.080 + 0.085 * vol_ratio) * h_scale, 0.070, 0.210)
                    sl_raw = buy_px - (1.35 + 0.65 * vol_ratio) * h_scale * atr_val
                    hi_sl = buy_px * (1.0 - min_sl_pct)
                    lo_sl = buy_px * (1.0 - max_sl_pct)
                    stop_price = round(max(min(max(sl_raw, lo_sl), hi_sl), 0.01), 4)
                else:
                    tp_price = buy_px * (1.0 + eff_tp / 100.0)
                    stop_price = buy_px * (1.0 - eff_sl / 100.0)

                positions.append(
                    {
                        "item_id": iid,
                        "label_cn": item_meta[iid].get("label_cn") or item_meta[iid]["market_hash_name"],
                        "buy_date": d_str,
                        "buy_day_idx": day_idx,
                        "qty": qty,
                        "buy_price": buy_px,
                        "tp_price": tp_price,
                        "stop_price": stop_price,
                        "entry_score": cand["score"],
                    }
                )

        # Step D: 当日盯市净值记录
        mkt_val = sum(
            int(p["qty"]) * last_known_close.get(int(p["item_id"]), float(p["buy_price"]))
            for p in positions
        )
        equity = round(cash + mkt_val, 2)
        bench_eq = (
            round(init_cap * (broad_bars_hist[-1]["close"] / bench_base), 2)
            if (bench_base and bench_base > 0 and broad_bars_hist)
            else init_cap
        )
        equity_curve.append(
            {
                "date": d_str,
                "equity": equity,
                "benchmark_equity": bench_eq,
                "cash": round(cash, 2),
                "positions_count": len(positions),
            }
        )

    final_equity = equity_curve[-1]["equity"] if equity_curve else init_cap
    final_bench = equity_curve[-1]["benchmark_equity"] if equity_curve else init_cap
    total_return_pct = round((final_equity - init_cap) / init_cap * 100.0, 2)
    benchmark_return_pct = round((final_bench - init_cap) / init_cap * 100.0, 2)
    alpha_pct = round(total_return_pct - benchmark_return_pct, 2)

    peak = init_cap
    max_dd_pct = 0.0
    daily_rets: List[float] = []
    prev_eq = init_cap
    for pt in equity_curve:
        eq = float(pt["equity"])
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (eq - peak) / peak * 100.0
            if dd < max_dd_pct:
                max_dd_pct = dd
        if prev_eq > 0:
            daily_rets.append((eq - prev_eq) / prev_eq)
        prev_eq = eq

    sharpe_ratio: Optional[float] = None
    if len(daily_rets) >= 5:
        std_d = float(np.std(daily_rets, ddof=1))
        if std_d > 1e-9:
            # CS2 饰品市场 7×24 全年 365 天自然日连续交易，按 sqrt(365) 年化
            sharpe_ratio = round(float(np.mean(daily_rets)) / std_d * math.sqrt(365.0), 2)

    wins = [t for t in trades if t["net_pnl_cny"] > 0]
    losses = [t for t in trades if t["net_pnl_cny"] <= 0]
    win_rate_pct = round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0
    gross_win = sum(t["net_pnl_cny"] for t in wins)
    gross_loss = abs(sum(t["net_pnl_cny"] for t in losses))
    profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 1e-6 else (99.0 if gross_win > 0 else 0.0)
    avg_hold_days = round(sum(t["hold_days"] for t in trades) / len(trades), 1) if trades else 0.0

    return {
        "available": True,
        "params": {
            "initial_capital": round(init_cap, 2),
            "horizon": norm_horizon,
            "fee_rate": round(eff_fee, 4),
            "fee_cap_cny": round(eff_cap, 2),
            "lock_days": eff_lock,
            "min_score_threshold": round(float(min_score_threshold), 1),
            "rsi_veto_threshold": round(float(rsi_veto_threshold), 1),
            "tp1_pct": round(eff_tp, 1),
            "stop_loss_pct": round(eff_sl, 1),
            "max_positions": eff_max_pos,
            "max_hold_days": eff_hold,
            "use_broad_filter": bool(use_broad_filter),
            "spread_pct": round(eff_spread, 2),
            "slippage_pct": round(eff_slippage, 2),
            "use_atr_levels": eff_use_atr,
        },
        "universe_count": len(item_bars),
        "start_date": equity_curve[0]["date"] if equity_curve else None,
        "end_date": equity_curve[-1]["date"] if equity_curve else None,
        "trading_days": len(equity_curve),
        "final_equity": final_equity,
        "total_return_pct": total_return_pct,
        "benchmark_return_pct": benchmark_return_pct,
        "alpha_pct": alpha_pct,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "sharpe_ratio": sharpe_ratio,
        "trades_count": len(trades),
        "win_rate_pct": win_rate_pct,
        "profit_factor": profit_factor,
        "avg_hold_days": avg_hold_days,
        "open_positions_count": len(positions),
        "equity_curve": equity_curve,
        "trades": trades,
    }


def run_parameter_grid_sandbox(
    db: Database,
    *,
    base_params: Optional[Dict[str, Any]] = None,
    grid: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """多组参数网格对比沙盒（单次最多 12 组），返回横向对比表及最优方案完整净值曲线。"""
    base = dict(base_params or {})
    if not grid:
        grid = [
            {"name": "标准均衡（大盘滤网开启）", "use_broad_filter": True},
            {"name": "紧止损高胜率（止损8% / 止盈10%）", "stop_loss_pct": 8.0, "tp1_pct": 10.0, "min_score_threshold": 70.0, "use_atr_levels": False},
            {"name": "宽波段趋势（止盈18% / 止损14%）", "tp1_pct": 18.0, "stop_loss_pct": 14.0, "max_hold_days": 30, "use_atr_levels": False},
            {"name": "无大盘滤网对照组", "use_broad_filter": False},
        ]
    limited_grid = list(grid)[:12]
    comparisons: List[Dict[str, Any]] = []
    best_result: Optional[Dict[str, Any]] = None
    best_rank_key = (-999999.0, -999999.0)

    for idx, variant in enumerate(limited_grid):
        params = dict(base)
        name = str(variant.get("name") or f"参数方案 #{idx + 1}")
        for k, v in variant.items():
            if k != "name" and v is not None:
                params[k] = v
        res = run_walkforward_backtest(db, **params)
        if not res.get("available"):
            comparisons.append({"name": name, "available": False, "reason": res.get("reason")})
            continue
        dd_abs = max(abs(float(res.get("max_drawdown_pct") or 0.0)), 1.0)
        calmar_like = round(float(res["total_return_pct"]) / dd_abs, 2)
        comparisons.append(
            {
                "name": name,
                "available": True,
                "params": res["params"],
                "total_return_pct": res["total_return_pct"],
                "alpha_pct": res["alpha_pct"],
                "max_drawdown_pct": res["max_drawdown_pct"],
                "calmar_like": calmar_like,
                "sharpe_ratio": res["sharpe_ratio"],
                "trades_count": res["trades_count"],
                "win_rate_pct": res["win_rate_pct"],
                "profit_factor": res["profit_factor"],
            }
        )
        rank_key = (calmar_like, float(res["total_return_pct"]))
        if best_result is None or rank_key > best_rank_key:
            best_rank_key = rank_key
            best_result = res

    comparisons.sort(
        key=lambda r: (bool(r.get("available")), r.get("calmar_like") or -999.0, r.get("total_return_pct") or -999.0),
        reverse=True,
    )
    return {
        "available": best_result is not None,
        "comparisons": comparisons,
        "best_result": best_result,
    }


def render_walkforward_report_md(result: Dict[str, Any]) -> str:
    """导出纯中文 Walk-Forward 策略回测 Markdown 报告（不含任何密钥）。"""
    if not result or not result.get("available"):
        reason = (result or {}).get("reason") or "暂无有效回测数据"
        return f"# CS2 Walk-Forward 策略回测报告\n\n> 当前无法生成回测结果：{reason}\n"

    p = result.get("params") or {}
    h_code = normalize_horizon(p.get("horizon"))
    h_label = HORIZON_PROFILES[h_code]["label_cn"]
    tp_sl_mode = "ATR动态止盈止损" if p.get("use_atr_levels") else f"止盈 +{p.get('tp1_pct')}% / 止损 -{p.get('stop_loss_pct')}%"
    lines = [
        "# CS2 Walk-Forward 策略回测与参数沙盒报告",
        "",
        f"> **测试区间**：{result.get('start_date')} ~ {result.get('end_date')}（共 {result.get('trading_days')} 个交易日，入池标的 {result.get('universe_count')} 款）",
        (
            f"> **核心参数**：周期 {h_label} ｜ 初始资金 ¥{p.get('initial_capital', 10000):.2f} ｜ "
            f"卖出费率 {float(p.get('fee_rate', 0.02))*100:.2f}% ｜ 点差 {float(p.get('spread_pct', 1.5)):.2f}% / 滑点 {float(p.get('slippage_pct', 0.5)):.2f}% ｜ "
            f"T+7 锁定 {p.get('lock_days')} 天 ｜ {tp_sl_mode} ｜ 大盘滤网 {'开启' if p.get('use_broad_filter') else '关闭'}"
        ),
        "",
        "## 一、核心回测绩效汇总",
        "",
        "| 期末净值 | 累计收益率 | 大盘同期 | 超额 Alpha | 最大回撤 | 年化夏普 | 成交笔数 | 胜率 | 盈亏比 | 平均持有 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| ¥{result.get('final_equity', 0):.2f} | {result.get('total_return_pct', 0):+.2f}% | {result.get('benchmark_return_pct', 0):+.2f}% | {result.get('alpha_pct', 0):+.2f}% | {result.get('max_drawdown_pct', 0):.2f}% | {result.get('sharpe_ratio') if result.get('sharpe_ratio') is not None else '--'} | {result.get('trades_count', 0)} | {result.get('win_rate_pct', 0):.1f}% | {result.get('profit_factor', 0):.2f} | {result.get('avg_hold_days', 0):.1f}天 |",
        "",
        "## 二、逐笔仿真平仓记录",
        "",
    ]
    trades = result.get("trades") or []
    if not trades:
        lines.append("（该参数区间内暂无已平仓成交记录）")
    else:
        lines.append("| 饰品 | 买入日 | 卖出日 | 持有天数 | 数量 | 买入价 | 卖出价 | 扣费净盈亏 | 净收益率 | 离场原因 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        reason_cn = {"stop_loss": "触发止损", "take_profit": "触发止盈", "time_exit": "到期离场"}
        for t in trades:
            lines.append(
                f"| {t['label_cn']} | {t['buy_date']} | {t['sell_date']} | {t['hold_days']}天 | {t['qty']} | ¥{t['buy_price']:.2f} | ¥{t['sell_price']:.2f} | ¥{t['net_pnl_cny']:+.2f} | {t['net_return_pct']:+.2f}% | {reason_cn.get(t['exit_reason'], t['exit_reason'])} |"
            )
    return "\n".join(lines) + "\n"
