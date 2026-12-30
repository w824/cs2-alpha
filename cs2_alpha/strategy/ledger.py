"""平仓复盘账本与历史信号双轨事后验证模块。"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from cs2_alpha.data.db import Database

TZ_CN = timezone(timedelta(hours=8))

TIER_KEYS_ORDER = ("strong_buy", "buy", "watch", "caution", "avoid")
TIER_LABELS_MAP = {
    "strong_buy": "强烈推荐低吸",
    "buy": "建议分批低吸",
    "watch": "观望等回踩",
    "caution": "偏热谨防回撤",
    "avoid": "高危规避",
}

FUTURE_WINDOW_TOLERANCE_SEC = 3 * 86400


def _finite_float(val: Any) -> Optional[float]:
    """将输入安全转换为有限浮点数，遇到 None / 布尔 / 空串 / NaN / Inf 返回 None。"""
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return 0.0 if num == 0.0 else num


def _clean_zero(val: float) -> float:
    """消除浮点负零 (-0.0) 并兜底非有限值。"""
    if not math.isfinite(val) or val == 0.0:
        return 0.0
    return float(val)


def _normalize_horizon(horizon: Optional[str]) -> str:
    """统一持仓周期口径（short / swing / mid）。"""
    h = str(horizon or "").strip().lower()
    if h == "short":
        return "short"
    if h in ("mid", "medium"):
        return "mid"
    return "swing"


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


def _net_sell_proceeds(sell_price: float, fee_rate: float, fee_cap_cny: float = 0.0) -> float:
    """计算扣除比例费率（含单件封顶上限）后的实际卖出净回款。"""
    eff_fee = min(max(float(fee_rate), 0.0), 0.99)
    raw_fee = float(sell_price) * eff_fee
    cap = float(fee_cap_cny or 0.0)
    actual_fee = min(raw_fee, cap) if cap > 0.0 else raw_fee
    return float(sell_price) - actual_fee


def _sanitize_payload(obj: Any) -> Any:
    """递归消毒输出载荷，严禁任何字段出现 NaN 或 Inf。"""
    if isinstance(obj, float):
        return None if not math.isfinite(obj) else (0.0 if obj == 0.0 else obj)
    if isinstance(obj, dict):
        return {k: _sanitize_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_payload(v) for v in obj]
    return obj


def record_signals_from_analysis(
    db: Database,
    watch_items: List[Dict[str, Any]],
    *,
    horizon: str,
    fee_rate: float,
    now_ts: Optional[int] = None,
) -> int:
    """将观察池有效分析结果按北京时间当日幂等记录至 signal_history（含 buy_low / buy_high）。"""
    if not watch_items:
        return 0

    ts = int(now_ts if now_ts is not None else time.time())
    signal_date = datetime.fromtimestamp(ts, tz=TZ_CN).strftime("%Y-%m-%d")
    norm_horizon = _normalize_horizon(horizon)
    eff_fee = _finite_float(fee_rate)
    if eff_fee is None or not (0.0 <= eff_fee < 1.0):
        eff_fee = 0.02

    recorded = 0
    for item in watch_items:
        if not isinstance(item, dict):
            continue
        if item.get("data_insufficient"):
            continue

        mhn = str(item.get("market_hash_name") or "").strip()
        entry_price = _finite_float(item.get("current_price"))
        if not mhn or entry_price is None or entry_price <= 0.0:
            continue

        levels = item.get("levels") if isinstance(item.get("levels"), dict) else {}
        risk_veto = item.get("risk_veto") if isinstance(item.get("risk_veto"), dict) else {}

        total_score = _finite_float(item.get("total_score"))
        if total_score is None:
            total_score = 0.0

        buy_low = _finite_float(levels.get("buy_low"))
        buy_high = _finite_float(levels.get("buy_high"))
        t1_price = _finite_float(levels.get("t1_price"))
        stop_loss = _finite_float(levels.get("stop_loss"))

        db.upsert_signal_history(
            {
                "signal_date": signal_date,
                "signal_ts": ts,
                "market_hash_name": mhn,
                "special_style": str(item.get("special_style") or ""),
                "label_cn": str(item.get("label_cn") or mhn),
                "horizon": norm_horizon,
                "signal_tier": str(item.get("signal_tier") or "watch"),
                "signal_label": str(item.get("signal_label") or "观望等回踩"),
                "total_score": round(total_score, 2),
                "entry_price": round(entry_price, 2),
                "buy_low": round(buy_low, 2) if buy_low is not None and buy_low > 0 else None,
                "buy_high": round(buy_high, 2) if buy_high is not None and buy_high > 0 else None,
                "t1_price": round(t1_price, 2) if t1_price is not None and t1_price > 0 else None,
                "stop_loss": round(stop_loss, 2) if stop_loss is not None and stop_loss > 0 else None,
                "fee_rate": round(eff_fee, 4),
                "cro_vetoed": bool(risk_veto.get("triggered")),
                "created_at": ts,
            }
        )
        recorded += 1

    return recorded


def _load_daily_bars_for_item(
    db: Database,
    market_hash_name: str,
    special_style: str,
    cache: Dict[Tuple[str, str], List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """读取并缓存指定标的日 K OHLC 序列（优先 YOUPIN/day，回退 BUFF/day）。"""
    key = (market_hash_name, special_style)
    if key in cache:
        return cache[key]

    points: List[Dict[str, Any]] = []
    for platform in ("YOUPIN", "BUFF"):
        kline = db.get_kline(market_hash_name, platform=platform, granularity="day", special_style=special_style)
        if kline and isinstance(kline.get("points"), list) and kline["points"]:
            points = kline["points"]
            break

    bars: List[Dict[str, Any]] = []
    for pt in points:
        if not isinstance(pt, dict):
            continue
        pt_ts = _parse_ts_seconds(pt.get("timestamp") if pt.get("timestamp") is not None else pt.get("t"))
        close_px = _finite_float(pt.get("close"))
        if pt_ts is None or close_px is None or close_px <= 0.0:
            continue
        open_px = _finite_float(pt.get("open"))
        high_px = _finite_float(pt.get("high"))
        low_px = _finite_float(pt.get("low"))
        o_val = open_px if (open_px is not None and open_px > 0.0) else close_px
        h_val = high_px if (high_px is not None and high_px > 0.0) else max(o_val, close_px)
        l_val = low_px if (low_px is not None and low_px > 0.0) else min(o_val, close_px)
        bars.append(
            {
                "ts": pt_ts,
                "open": o_val,
                "high": max(h_val, o_val, close_px),
                "low": min(l_val, o_val, close_px),
                "close": close_px,
            }
        )

    bars.sort(key=lambda b: b["ts"])
    cache[key] = bars
    return bars


def _resolve_future_price(
    db: Database,
    *,
    market_hash_name: str,
    special_style: str,
    target_ts: int,
    now_ts: int,
    kline_cache: Dict[Tuple[str, str], List[Dict[str, Any]]],
    snapshot_cache: Dict[Tuple[str, str], Optional[Dict[str, Any]]],
) -> Optional[float]:
    """解析目标事后时点对应的有效市场价格（严格限定时间窗 [target_ts, target_ts + 3 * 86400]）。"""
    max_ts = target_ts + FUTURE_WINDOW_TOLERANCE_SEC
    bars = _load_daily_bars_for_item(db, market_hash_name, special_style, kline_cache)
    for bar in bars:
        pt_ts = bar["ts"]
        if target_ts <= pt_ts <= max_ts:
            return float(bar["close"])

    if now_ts < target_ts:
        return None

    snap_key = (market_hash_name, special_style)
    if snap_key not in snapshot_cache:
        snapshot_cache[snap_key] = db.get_latest_snapshot(market_hash_name, special_style=special_style)
    snap = snapshot_cache[snap_key]
    if not isinstance(snap, dict):
        return None

    snap_ts = _parse_ts_seconds(snap.get("captured_at"))
    snap_sell = _finite_float(snap.get("youpin_sell"))
    if (
        snap_ts is not None
        and target_ts <= snap_ts <= max_ts
        and snap_sell is not None
        and snap_sell > 0.0
    ):
        return snap_sell

    return None


def evaluate_signal_history(db: Database, *, now_ts: Optional[int] = None) -> int:
    """扫描未完结历史信号，自动回填「现价持有 7D/14D」与「7D 低吸回踩模拟」双轨事后验证结果。"""
    now = int(now_ts if now_ts is not None else time.time())
    pending_rows = db.list_signal_history(limit=5000, only_pending=True)
    if not pending_rows:
        return 0

    settings = db.get_settings() or {}
    fee_cap_cny = _finite_float(settings.get("fee_cap_cny")) or 0.0
    if fee_cap_cny < 0.0:
        fee_cap_cny = 0.0

    kline_cache: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    snapshot_cache: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    updated_signals = 0

    for row in pending_rows:
        sig_id = row.get("id")
        mhn = str(row.get("market_hash_name") or "").strip()
        style = str(row.get("special_style") or "")
        sig_ts = _parse_ts_seconds(row.get("signal_ts"))
        entry_price = _finite_float(row.get("entry_price"))

        if sig_id is None or not mhn or sig_ts is None or entry_price is None or entry_price <= 0.0:
            continue

        fee_rate = _finite_float(row.get("fee_rate"))
        if fee_rate is None or not (0.0 <= fee_rate < 1.0):
            fee_rate = 0.02

        update_kwargs: Dict[str, Any] = {}

        # 轨道 A：现价持有 7D / 14D 扣费净收益
        if _finite_float(row.get("ret_7d_net_pct")) is None:
            target_7d = sig_ts + 7 * 86400
            px_7d = _resolve_future_price(
                db,
                market_hash_name=mhn,
                special_style=style,
                target_ts=target_7d,
                now_ts=now,
                kline_cache=kline_cache,
                snapshot_cache=snapshot_cache,
            )
            if px_7d is not None and px_7d > 0.0:
                net_px_7d = _net_sell_proceeds(px_7d, fee_rate, fee_cap_cny)
                ret_7d = _clean_zero(round((net_px_7d - entry_price) / entry_price * 100.0, 2))
                if math.isfinite(ret_7d):
                    update_kwargs["ret_7d_net_pct"] = ret_7d
                    update_kwargs["evaluated_7d_at"] = now

        if _finite_float(row.get("ret_14d_net_pct")) is None:
            target_14d = sig_ts + 14 * 86400
            px_14d = _resolve_future_price(
                db,
                market_hash_name=mhn,
                special_style=style,
                target_ts=target_14d,
                now_ts=now,
                kline_cache=kline_cache,
                snapshot_cache=snapshot_cache,
            )
            if px_14d is not None and px_14d > 0.0:
                net_px_14d = _net_sell_proceeds(px_14d, fee_rate, fee_cap_cny)
                ret_14d = _clean_zero(round((net_px_14d - entry_price) / entry_price * 100.0, 2))
                if math.isfinite(ret_14d):
                    update_kwargs["ret_14d_net_pct"] = ret_14d
                    update_kwargs["evaluated_14d_at"] = now

        # 轨道 B：7D 内是否回踩触及低吸区 (buy_low ~ buy_high) 及触及后模拟收益
        buy_high = _finite_float(row.get("buy_high"))
        raw_touched = row.get("touched_buy_zone_7d")
        touched_state: Optional[int] = int(raw_touched) if raw_touched is not None else None
        touch_ts: Optional[int] = _parse_ts_seconds(row.get("buy_zone_touch_ts"))
        touch_price: Optional[float] = _finite_float(row.get("buy_zone_touch_price"))

        if buy_high is not None and buy_high > 0.0:
            bars = _load_daily_bars_for_item(db, mhn, style, kline_cache)
            window_end = sig_ts + 7 * 86400

            if touched_state is None:
                for bar in bars:
                    b_ts = bar["ts"]
                    if sig_ts < b_ts <= window_end:
                        if bar["low"] <= buy_high:
                            t_px = round(min(buy_high, max(bar["low"], bar["open"])), 2)
                            if t_px > 0.0:
                                touched_state = 1
                                touch_ts = b_ts
                                touch_price = t_px
                                update_kwargs["touched_buy_zone_7d"] = 1
                                update_kwargs["buy_zone_touch_ts"] = b_ts
                                update_kwargs["buy_zone_touch_price"] = t_px
                                break
                if touched_state is None:
                    has_day7_coverage = any(b["ts"] >= window_end for b in bars)
                    if has_day7_coverage or now >= sig_ts + 10 * 86400:
                        touched_state = 0
                        update_kwargs["touched_buy_zone_7d"] = 0

            if touched_state == 1 and touch_ts is not None and touch_price is not None and touch_price > 0.0:
                if _finite_float(row.get("sim_buy_zone_ret_7d_pct")) is None:
                    px_bz_7d = _resolve_future_price(
                        db,
                        market_hash_name=mhn,
                        special_style=style,
                        target_ts=touch_ts + 7 * 86400,
                        now_ts=now,
                        kline_cache=kline_cache,
                        snapshot_cache=snapshot_cache,
                    )
                    if px_bz_7d is not None and px_bz_7d > 0.0:
                        net_bz_7d = _net_sell_proceeds(px_bz_7d, fee_rate, fee_cap_cny)
                        ret_bz_7d = _clean_zero(round((net_bz_7d - touch_price) / touch_price * 100.0, 2))
                        if math.isfinite(ret_bz_7d):
                            update_kwargs["sim_buy_zone_ret_7d_pct"] = ret_bz_7d

                if _finite_float(row.get("sim_buy_zone_ret_14d_pct")) is None:
                    px_bz_14d = _resolve_future_price(
                        db,
                        market_hash_name=mhn,
                        special_style=style,
                        target_ts=touch_ts + 14 * 86400,
                        now_ts=now,
                        kline_cache=kline_cache,
                        snapshot_cache=snapshot_cache,
                    )
                    if px_bz_14d is not None and px_bz_14d > 0.0:
                        net_bz_14d = _net_sell_proceeds(px_bz_14d, fee_rate, fee_cap_cny)
                        ret_bz_14d = _clean_zero(round((net_bz_14d - touch_price) / touch_price * 100.0, 2))
                        if math.isfinite(ret_bz_14d):
                            update_kwargs["sim_buy_zone_ret_14d_pct"] = ret_bz_14d

        if update_kwargs:
            db.update_signal_history_evaluation(int(sig_id), **update_kwargs)
            updated_signals += 1

    return updated_signals


def _estimate_capital_base(
    trades_asc: List[Dict[str, Any]],
    initial_capital: Optional[float],
) -> float:
    """
    计算最大回撤百分比的分母本金基数：
    - 若用户配置了 initial_capital > 0，直接使用该值；
    - 否则通过区间扫描线计算 [purchased_at, closed_at] 最大同时占用成本，与单笔最大投入取较大值兜底。
    """
    cfg_cap = _finite_float(initial_capital)
    if cfg_cap is not None and cfg_cap > 0.0:
        return float(cfg_cap)

    events: List[Tuple[int, int, float]] = []
    max_single_cost = 0.0
    for tr in trades_asc:
        cost_u = _finite_float(tr.get("cost_price")) or 0.0
        qty_u = max(int(_finite_float(tr.get("quantity")) or 1), 1)
        trade_cost = max(0.0, cost_u * qty_u)
        if trade_cost > max_single_cost:
            max_single_cost = trade_cost
        p_ts = int(tr.get("purchased_at") or tr.get("closed_at") or 0)
        c_ts = max(int(tr.get("closed_at") or p_ts), p_ts)
        if trade_cost > 0.0:
            # 同一秒先平仓释放再开仓，避免瞬时换仓重复计入
            events.append((p_ts, 1, trade_cost))
            events.append((c_ts, 0, -trade_cost))

    events.sort(key=lambda e: (e[0], e[1]))
    running_cost = 0.0
    max_concurrent_cost = 0.0
    for _ts, _typ, delta in events:
        running_cost += delta
        if running_cost > max_concurrent_cost:
            max_concurrent_cost = running_cost

    return max(max_concurrent_cost, max_single_cost, 1.0)


def _compute_trades_summary_and_curve(
    trades_desc: List[Dict[str, Any]],
    *,
    initial_capital: Optional[float] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """根据平仓记录计算复盘摘要指标（无虚假 sqrt(N) 放大 + 本金基数回撤）与时间升序累计净值曲线。"""
    total_trades = len(trades_desc)
    cfg_cap = _finite_float(initial_capital)
    if total_trades == 0:
        summary = {
            "total_trades": 0,
            "win_count": 0,
            "loss_count": 0,
            "win_rate_pct": 0.0,
            "realized_net_pnl": 0.0,
            "profit_factor": 0.0,
            "sharpe_ratio": None,
            "sortino_ratio": None,
            "per_trade_sharpe": None,
            "per_trade_sortino": None,
            "annualized": False,
            "max_drawdown_cny": 0.0,
            "max_drawdown_pct": 0.0,
            "capital_base": _clean_zero(round(float(cfg_cap), 2)) if (cfg_cap is not None and cfg_cap > 0.0) else 0.0,
        }
        return summary, []

    trades_asc = sorted(
        trades_desc,
        key=lambda t: (int(t.get("closed_at") or 0), int(t.get("id") or 0)),
    )
    capital_base = _estimate_capital_base(trades_asc, cfg_cap)

    win_count = 0
    loss_count = 0
    gross_profit = 0.0
    gross_loss = 0.0
    realized_sum = 0.0
    rets: List[float] = []

    cum_pnl = 0.0
    peak_pnl = 0.0
    max_dd_cny = 0.0
    max_dd_pct = 0.0
    equity_curve: List[Dict[str, Any]] = []

    for tr in trades_asc:
        pnl_total = _finite_float(tr.get("net_pnl_total"))
        if pnl_total is None:
            pnl_total = 0.0
        ret_pct = _finite_float(tr.get("net_return_pct"))
        if ret_pct is None:
            ret_pct = 0.0

        realized_sum += pnl_total
        rets.append(ret_pct)

        if pnl_total > 0.0:
            win_count += 1
            gross_profit += pnl_total
        elif pnl_total < 0.0:
            loss_count += 1
            gross_loss += abs(pnl_total)

        cum_pnl = _clean_zero(round(cum_pnl + pnl_total, 2))
        if cum_pnl > peak_pnl:
            peak_pnl = cum_pnl

        dd_cny = cum_pnl - peak_pnl
        if dd_cny < max_dd_cny:
            max_dd_cny = dd_cny

        denom = capital_base + peak_pnl
        if denom > 0.0 and dd_cny < 0.0:
            dd_pct = (dd_cny / denom) * 100.0
            if dd_pct < max_dd_pct:
                max_dd_pct = dd_pct

        equity_curve.append(
            {
                "trade_id": tr.get("id"),
                "closed_at": int(tr.get("closed_at") or 0),
                "label_cn": str(tr.get("label_cn") or tr.get("market_hash_name") or ""),
                "net_pnl_total": _clean_zero(round(pnl_total, 2)),
                "cum_pnl": cum_pnl,
            }
        )

    win_rate_pct = _clean_zero(round(win_count / total_trades * 100.0, 2))
    realized_net_pnl = _clean_zero(round(realized_sum, 2))

    if gross_loss <= 1e-12:
        profit_factor: Optional[float] = None if gross_profit > 1e-12 else 0.0
    else:
        profit_factor = _clean_zero(round(gross_profit / gross_loss, 2))

    # 单笔风险调整收益 + 累计跨度 >= 30 天时的年化折算（上限 252）
    per_trade_sharpe: Optional[float] = None
    per_trade_sortino: Optional[float] = None
    sharpe_ratio: Optional[float] = None
    sortino_ratio: Optional[float] = None
    annualized = False

    if len(rets) >= 2:
        n_rets = len(rets)
        mean_ret = sum(rets) / n_rets
        var_ret = sum((r - mean_ret) ** 2 for r in rets) / (n_rets - 1)
        std_ret = math.sqrt(max(var_ret, 0.0))

        first_closed = int(trades_asc[0].get("closed_at") or 0)
        last_closed = int(trades_asc[-1].get("closed_at") or 0)
        span_days = max((last_closed - first_closed) / 86400.0, 1.0)
        annualized = span_days >= 30.0
        ann_factor = math.sqrt(min(n_rets * 365.0 / span_days, 252.0)) if annualized else 1.0

        if std_ret >= 1e-9:
            pts_val = mean_ret / std_ret
            if math.isfinite(pts_val):
                per_trade_sharpe = _clean_zero(round(pts_val, 2))
                sharpe_ratio = _clean_zero(round(pts_val * ann_factor, 2))

        neg_rets = [r for r in rets if r < 0.0]
        if neg_rets:
            downside_var = sum((r ** 2) for r in neg_rets) / n_rets
            downside_dev = math.sqrt(max(downside_var, 0.0))
            if downside_dev >= 1e-9:
                ptso_val = mean_ret / downside_dev
                if math.isfinite(ptso_val):
                    per_trade_sortino = _clean_zero(round(ptso_val, 2))
                    sortino_ratio = _clean_zero(round(ptso_val * ann_factor, 2))

    summary = {
        "total_trades": total_trades,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate_pct": win_rate_pct,
        "realized_net_pnl": realized_net_pnl,
        "profit_factor": profit_factor,
        "sharpe_ratio": sharpe_ratio,
        "sortino_ratio": sortino_ratio,
        "per_trade_sharpe": per_trade_sharpe,
        "per_trade_sortino": per_trade_sortino,
        "annualized": annualized,
        "max_drawdown_cny": _clean_zero(round(max_dd_cny, 2)),
        "max_drawdown_pct": _clean_zero(round(max_dd_pct, 2)),
        "capital_base": _clean_zero(round(capital_base, 2)),
    }
    return summary, equity_curve


def _compute_signal_validation(signals: List[Dict[str, Any]]) -> Dict[str, Any]:
    """统计历史信号「现价持有 7D/14D」与「7D 低吸回踩模拟」双轨覆盖率及分档位胜率/平均净收益。"""
    total_signals = len(signals)
    evaluated_7d_count = 0
    evaluated_14d_count = 0
    touched_buy_zone_count = 0
    evaluated_bz_7d_count = 0
    evaluated_bz_14d_count = 0

    buckets: Dict[str, Dict[str, Any]] = {
        tier: {
            "tier": tier,
            "tier_label": TIER_LABELS_MAP.get(tier, tier),
            "count": 0,
            "rets_7d": [],
            "rets_14d": [],
            "touched_bz_cnt": 0,
            "bz_rets_7d": [],
            "bz_rets_14d": [],
        }
        for tier in TIER_KEYS_ORDER
    }

    for sig in signals:
        tier = str(sig.get("signal_tier") or "watch")
        if tier not in buckets:
            buckets[tier] = {
                "tier": tier,
                "tier_label": str(sig.get("signal_label") or tier),
                "count": 0,
                "rets_7d": [],
                "rets_14d": [],
                "touched_bz_cnt": 0,
                "bz_rets_7d": [],
                "bz_rets_14d": [],
            }
        buckets[tier]["count"] += 1

        r7 = _finite_float(sig.get("ret_7d_net_pct"))
        if r7 is not None:
            evaluated_7d_count += 1
            buckets[tier]["rets_7d"].append(r7)

        r14 = _finite_float(sig.get("ret_14d_net_pct"))
        if r14 is not None:
            evaluated_14d_count += 1
            buckets[tier]["rets_14d"].append(r14)

        if sig.get("touched_buy_zone_7d") == 1:
            touched_buy_zone_count += 1
            buckets[tier]["touched_bz_cnt"] += 1

        bz7 = _finite_float(sig.get("sim_buy_zone_ret_7d_pct"))
        if bz7 is not None:
            evaluated_bz_7d_count += 1
            buckets[tier]["bz_rets_7d"].append(bz7)

        bz14 = _finite_float(sig.get("sim_buy_zone_ret_14d_pct"))
        if bz14 is not None:
            evaluated_bz_14d_count += 1
            buckets[tier]["bz_rets_14d"].append(bz14)

    stats_by_tier: Dict[str, Dict[str, Any]] = {}
    for tier, b in buckets.items():
        r7_list: List[float] = b["rets_7d"]
        r14_list: List[float] = b["rets_14d"]
        bz7_list: List[float] = b["bz_rets_7d"]
        bz14_list: List[float] = b["bz_rets_14d"]
        n7 = len(r7_list)
        n14 = len(r14_list)
        nbz7 = len(bz7_list)
        nbz14 = len(bz14_list)

        stats_by_tier[tier] = {
            "tier": tier,
            "tier_label": b["tier_label"],
            "count": b["count"],
            "evaluated_7d_count": n7,
            "win_rate_7d_pct": _clean_zero(round(sum(1 for x in r7_list if x > 0.0) / n7 * 100.0, 2)) if n7 > 0 else None,
            "avg_ret_7d_pct": _clean_zero(round(sum(r7_list) / n7, 2)) if n7 > 0 else None,
            "evaluated_14d_count": n14,
            "win_rate_14d_pct": _clean_zero(round(sum(1 for x in r14_list if x > 0.0) / n14 * 100.0, 2)) if n14 > 0 else None,
            "avg_ret_14d_pct": _clean_zero(round(sum(r14_list) / n14, 2)) if n14 > 0 else None,
            "touched_buy_zone_count": b["touched_bz_cnt"],
            "evaluated_bz_7d_count": nbz7,
            "win_rate_bz_7d_pct": _clean_zero(round(sum(1 for x in bz7_list if x > 0.0) / nbz7 * 100.0, 2)) if nbz7 > 0 else None,
            "avg_ret_bz_7d_pct": _clean_zero(round(sum(bz7_list) / nbz7, 2)) if nbz7 > 0 else None,
            "evaluated_bz_14d_count": nbz14,
            "win_rate_bz_14d_pct": _clean_zero(round(sum(1 for x in bz14_list if x > 0.0) / nbz14 * 100.0, 2)) if nbz14 > 0 else None,
            "avg_ret_bz_14d_pct": _clean_zero(round(sum(bz14_list) / nbz14, 2)) if nbz14 > 0 else None,
        }

    return {
        "total_signals": total_signals,
        "evaluated_7d_count": evaluated_7d_count,
        "evaluated_14d_count": evaluated_14d_count,
        "touched_buy_zone_count": touched_buy_zone_count,
        "evaluated_bz_7d_count": evaluated_bz_7d_count,
        "evaluated_bz_14d_count": evaluated_bz_14d_count,
        "stats_by_tier": stats_by_tier,
        "records": signals,
    }


def build_ledger_payload(
    db: Database,
    *,
    evaluate: bool = True,
    now_ts: Optional[int] = None,
    initial_capital: Optional[float] = None,
) -> Dict[str, Any]:
    """构建复盘账本与历史信号验证完整响应载荷（严禁任何 NaN / Inf）。"""
    if evaluate:
        evaluate_signal_history(db, now_ts=now_ts)

    eff_cap = _finite_float(initial_capital)
    if eff_cap is None:
        settings = db.get_settings() or {}
        eff_cap = _finite_float(settings.get("initial_capital"))

    closed_trades = db.list_closed_trades(limit=500)
    signals = db.list_signal_history(limit=500)

    summary, equity_curve = _compute_trades_summary_and_curve(closed_trades, initial_capital=eff_cap)
    signal_validation = _compute_signal_validation(signals)

    payload = {
        "summary": summary,
        "equity_curve": equity_curve,
        "closed_trades": closed_trades,
        "signal_validation": signal_validation,
    }
    return _sanitize_payload(payload)
