"""F2：组合级资金管理、四维集中度相关性风控（Portfolio Guard）与最优资金分配引擎。"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from cs2_alpha.data.db import Database
from cs2_alpha.strategy.position import calculate_position_size

TZ_CN = timezone(timedelta(hours=8))


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _extract_weapon_name(mhn: str) -> str:
    text = str(mhn or "").strip()
    if " | " in text:
        prefix = text.split(" | ", 1)[0]
    else:
        prefix = text
    for strip_tok in ("StatTrak™ ", "Souvenir ", "★ "):
        prefix = prefix.replace(strip_tok, "")
    return prefix.strip() or "未知武器"


def _first_bucket_name(entries: Any) -> str:
    """兼容 dict({'id', 'name'}) 与纯字符串列表，安全提取首个有效容器名。"""
    if not isinstance(entries, list):
        return ""
    for entry in entries:
        if isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("id") or "").strip()
            if name:
                return name
        elif entry is not None:
            name = str(entry).strip()
            if name:
                return name
    return ""


def _extract_cone_var90_pct(cone: Dict[str, Any]) -> Optional[float]:
    """统一读取概率锥 T+7 VaR90 字段（主口径 t7_var90_pct，兼容旧键名 var_90_t7_pct）。"""
    if not isinstance(cone, dict):
        return None
    for key in ("t7_var90_pct", "var_90_t7_pct"):
        val = _safe_float(cone.get(key))
        if val is not None:
            return val
    return None


def _extract_buckets(item: Dict[str, Any]) -> Tuple[str, str, str]:
    """提取标的所属的 (收藏品, 武器箱, 武器型号) 三维桶标签。"""
    sm = item.get("skin_meta") or {}
    col_name = _first_bucket_name(sm.get("collections")) or "未归类收藏品"
    crate_first = _first_bucket_name(sm.get("crates"))
    if crate_first:
        crate_name = crate_first
    elif sm.get("is_collection_only"):
        crate_name = "纯收藏品(无常规箱)"
    else:
        crate_name = "其他来源/未归类"
    weapon_name = _extract_weapon_name(str(item.get("market_hash_name") or ""))
    return col_name, crate_name, weapon_name


def _build_concentration_list(
    buckets: Dict[str, Dict[str, Any]],
    total_base: float,
    limit_pct: float,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    denom = total_base if total_base > 0 else 1.0
    for name, info in buckets.items():
        cost_cny = round(float(info["cost_cny"]), 2)
        mkt_cny = round(float(info["market_value_cny"]), 2)
        # 按当前市值敞口优先（缺失时回退成本）评估真实集中度风险，避免暴涨标的权重被历史成本低估
        exposure_cny = mkt_cny if mkt_cny > 0 else cost_cny
        weight_pct = round(exposure_cny / denom * 100.0, 2) if total_base > 0 else 0.0
        rows.append(
            {
                "name": name,
                "cost_cny": cost_cny,
                "market_value_cny": mkt_cny,
                "weight_pct": weight_pct,
                "limit_pct": round(limit_pct, 1),
                "exceeded": weight_pct > limit_pct + 1e-6,
                "items_count": len(info["items"]),
                "items": info["items"],
            }
        )
    rows.sort(key=lambda r: (r["weight_pct"], r["market_value_cny"], r["cost_cny"]), reverse=True)
    return rows


def _compute_portfolio_var90_and_corr(
    holdings: List[Dict[str, Any]],
    db: Database,
    holding_values: List[float],
) -> Dict[str, Any]:
    """计算持仓组合 T+7 VaR90（优先基于历史对齐日K协方差与7日滚动收益，不足时保守合成）。"""
    if not holdings or sum(holding_values) <= 0:
        return {
            "portfolio_t7_var90_pct": 0.0,
            "portfolio_t7_var90_cny": 0.0,
            "avg_pairwise_corr": None,
            "high_corr_pairs": [],
            "var_method": "empty",
        }

    total_mv = sum(holding_values)
    weights = np.array([mv / total_mv for mv in holding_values], dtype=float)

    if len(holdings) == 1:
        cone = holdings[0].get("prob_cone") or {}
        v_raw = _extract_cone_var90_pct(cone)
        if v_raw is None:
            v_pct = -12.0
        elif v_raw < 0:
            v_pct = float(v_raw)
        else:
            v_pct = -1.0
        return {
            "portfolio_t7_var90_pct": round(v_pct, 2),
            "portfolio_t7_var90_cny": round(total_mv * abs(v_pct) / 100.0, 2),
            "avg_pairwise_corr": None,
            "high_corr_pairs": [],
            "var_method": "single_holding_cone",
        }

    pairs = [(str(h["market_hash_name"]), str(h.get("special_style") or "")) for h in holdings]
    klines_yp = db.get_klines_batch(pairs, platform="YOUPIN", granularity="day")
    klines_bf = db.get_klines_batch(pairs, platform="BUFF", granularity="day")

    series_by_item: List[Dict[str, float]] = []
    for h, key in zip(holdings, pairs):
        kobj = klines_yp.get(key) or klines_bf.get(key) or {}
        pts = kobj.get("points") or []
        day_close: Dict[str, float] = {}
        for p in pts:
            ts = p.get("timestamp")
            c = _safe_float(p.get("close"))
            if ts and c and c > 0:
                d_str = datetime.fromtimestamp(int(ts), TZ_CN).strftime("%Y-%m-%d")
                day_close[d_str] = c
        series_by_item.append(day_close)

    common_dates = sorted(set.intersection(*(set(d.keys()) for d in series_by_item))) if all(series_by_item) else []
    high_corr_pairs: List[Dict[str, Any]] = []
    avg_corr: Optional[float] = None

    if len(common_dates) >= 16:
        price_mat = np.array(
            [[series_by_item[j][d] for j in range(len(holdings))] for d in common_dates],
            dtype=float,
        )
        ret_mat = np.diff(np.log(price_mat), axis=0)
        port_daily = ret_mat @ weights

        if len(port_daily) >= 25:
            # 7日滚动累计收益率
            roll_7d = np.array(
                [float(np.exp(np.sum(port_daily[i : i + 7])) - 1.0) for i in range(len(port_daily) - 6)],
                dtype=float,
            )
            var_pct = float(np.percentile(roll_7d, 10) * 100.0)
            var_method = "historical_aligned_7d"
        else:
            sigma_d = float(np.std(port_daily, ddof=1)) if len(port_daily) > 1 else 0.03
            var_pct = -sigma_d * math.sqrt(7.0) * 1.2816 * 100.0
            var_method = "historical_cov_parametric"

        if var_pct > -1.0:
            var_pct = -min(abs(var_pct), 1.0) if var_pct < 0 else -1.0

        # 计算持仓标的间两两相关性
        corr_vals: List[float] = []
        for i in range(len(holdings)):
            for j in range(i + 1, len(holdings)):
                xi = ret_mat[:, i]
                xj = ret_mat[:, j]
                if np.std(xi) > 1e-9 and np.std(xj) > 1e-9:
                    c_val = float(np.corrcoef(xi, xj)[0, 1])
                    if math.isfinite(c_val):
                        corr_vals.append(c_val)
                        if c_val >= 0.70:
                            high_corr_pairs.append(
                                {
                                    "item_a": holdings[i].get("label_cn") or holdings[i]["market_hash_name"],
                                    "item_b": holdings[j].get("label_cn") or holdings[j]["market_hash_name"],
                                    "corr": round(c_val, 2),
                                }
                            )
        if corr_vals:
            avg_corr = round(sum(corr_vals) / len(corr_vals), 2)

        return {
            "portfolio_t7_var90_pct": round(var_pct, 2),
            "portfolio_t7_var90_cny": round(total_mv * abs(var_pct) / 100.0, 2),
            "avg_pairwise_corr": avg_corr,
            "high_corr_pairs": high_corr_pairs,
            "var_method": var_method,
        }

    # 小样本保守降级：使用各标的 VaR90 按保守相关系数 0.65 合成
    indiv_vars: List[float] = []
    for h in holdings:
        cone = h.get("prob_cone") or {}
        v_raw = _extract_cone_var90_pct(cone)
        if v_raw is None:
            indiv_vars.append(12.0)
        elif v_raw < 0:
            indiv_vars.append(abs(float(v_raw)))
        else:
            indiv_vars.append(1.0)

    rho = 0.65
    var_sq = sum((weights[i] * indiv_vars[i]) ** 2 for i in range(len(holdings)))
    for i in range(len(holdings)):
        for j in range(i + 1, len(holdings)):
            var_sq += 2.0 * rho * weights[i] * weights[j] * indiv_vars[i] * indiv_vars[j]
    port_var_pct = -math.sqrt(max(0.0, var_sq))
    return {
        "portfolio_t7_var90_pct": round(port_var_pct, 2),
        "portfolio_t7_var90_cny": round(total_mv * abs(port_var_pct) / 100.0, 2),
        "avg_pairwise_corr": rho,
        "high_corr_pairs": [],
        "var_method": "conservative_fallback_rho065",
    }


def analyze_portfolio_guard(
    analysis: Dict[str, Any],
    db: Database,
    *,
    total_capital_cny: Optional[float] = None,
    max_single_item_pct: float = 25.0,
    max_collection_pct: float = 35.0,
    max_crate_pct: float = 40.0,
    max_weapon_pct: float = 45.0,
) -> Dict[str, Any]:
    """
    计算组合级资金占用、四维集中度（单品/收藏品/武器箱/武器）、T+7 组合 VaR90 与最优组合资金分配方案。
    """
    settings = analysis.get("settings") or db.get_settings()
    holdings = list(analysis.get("holdings") or [])
    watchlist = list(analysis.get("watchlist") or [])

    fee_rate = float(analysis.get("fee_rate") if analysis.get("fee_rate") is not None else settings.get("fee_rate", 0.02))
    fee_cap_cny = float(analysis.get("fee_cap_cny") if analysis.get("fee_cap_cny") is not None else settings.get("fee_cap_cny", 0.0))
    horizon = str(analysis.get("horizon") or settings.get("horizon") or "swing")

    occupied_cost_cny = 0.0
    market_value_cny = 0.0
    unrealized_net_pnl_cny = 0.0
    holding_values: List[float] = []

    col_buckets: Dict[str, Dict[str, Any]] = {}
    crate_buckets: Dict[str, Dict[str, Any]] = {}
    weapon_buckets: Dict[str, Dict[str, Any]] = {}
    item_buckets: Dict[str, Dict[str, Any]] = {}

    for h in holdings:
        h_info = h.get("holding") or {}
        qty = max(1, int(h_info.get("quantity") or h.get("quantity") or 1))
        cost_u = _safe_float(h_info.get("cost_price") or h.get("cost_price")) or 0.0
        cp = _safe_float(h.get("current_price")) or cost_u
        item_cost = cost_u * qty
        item_mv = cp * qty
        pnl_t = _safe_float(h_info.get("net_pnl_total"))
        if pnl_t is None and cost_u > 0 and cp > 0:
            raw_fee = cp * fee_rate
            unit_fee = min(raw_fee, fee_cap_cny) if fee_cap_cny > 0 else raw_fee
            pnl_t = ((cp - unit_fee) - cost_u) * qty

        occupied_cost_cny += item_cost
        market_value_cny += item_mv
        unrealized_net_pnl_cny += float(pnl_t or 0.0)
        holding_values.append(item_mv)

        col_name, crate_name, weapon_name = _extract_buckets(h)
        label = str(h.get("label_cn") or h.get("market_hash_name") or "--")
        for b_map, b_key in (
            (col_buckets, col_name),
            (crate_buckets, crate_name),
            (weapon_buckets, weapon_name),
            (item_buckets, label),
        ):
            slot = b_map.setdefault(b_key, {"cost_cny": 0.0, "market_value_cny": 0.0, "items": []})
            slot["cost_cny"] += item_cost
            slot["market_value_cny"] += item_mv
            slot["items"].append(label)

    # 资金池总规模确定
    cap_param = _safe_float(total_capital_cny)
    setting_cap = _safe_float(settings.get("initial_capital"))
    capital_estimated = False
    if cap_param is not None and cap_param > 0:
        eff_capital = round(cap_param, 2)
    elif setting_cap is not None and setting_cap > 0:
        eff_capital = round(setting_cap, 2)
    else:
        capital_estimated = True
        eff_capital = max(round(occupied_cost_cny * 1.5, -2), 10000.0)

    available_cash_cny = round(max(0.0, eff_capital - occupied_cost_cny), 2)
    utilization_pct = round(occupied_cost_cny / eff_capital * 100.0, 2) if eff_capital > 0 else 0.0

    # 集中度分析（以总资金 eff_capital 为基准评估真实风险敞口）
    by_item = _build_concentration_list(item_buckets, eff_capital, max_single_item_pct)
    by_collection = _build_concentration_list(col_buckets, eff_capital, max_collection_pct)
    by_crate = _build_concentration_list(crate_buckets, eff_capital, max_crate_pct)
    by_weapon = _build_concentration_list(weapon_buckets, eff_capital, max_weapon_pct)

    warnings: List[Dict[str, Any]] = []
    for dim_cn, rows in (
        ("单品集中度", by_item),
        ("同收藏品集中度", by_collection),
        ("同武器箱集中度", by_crate),
        ("同武器型号集中度", by_weapon),
    ):
        for r in rows:
            if r["exceeded"]:
                warnings.append(
                    {
                        "level": "high" if r["weight_pct"] >= r["limit_pct"] * 1.25 else "medium",
                        "dimension": dim_cn,
                        "bucket": r["name"],
                        "weight_pct": r["weight_pct"],
                        "limit_pct": r["limit_pct"],
                        "message": f"{dim_cn}过高：「{r['name']}」占用总资金 {r['weight_pct']:.1f}%（上限 {r['limit_pct']:.0f}%），存在共振回撤风险。",
                    }
                )

    var_stats = _compute_portfolio_var90_and_corr(holdings, db, holding_values)
    for pair in var_stats.get("high_corr_pairs") or []:
        warnings.append(
            {
                "level": "medium",
                "dimension": "持仓相关性",
                "bucket": f"{pair['item_a']} × {pair['item_b']}",
                "weight_pct": round(pair["corr"] * 100.0, 1),
                "limit_pct": 70.0,
                "message": f"「{pair['item_a']}」与「{pair['item_b']}」日收益高度正相关（r={pair['corr']:.2f}），建议分散配置不同系列。",
            }
        )

    # 最优组合资金分配方案（在可用现金与四维硬约束下按总分优先配置；按市值/成本较大值守卫既有风险敞口）
    rem_cash = available_cash_cny
    col_used = {k: max(float(v["cost_cny"]), float(v["market_value_cny"])) for k, v in col_buckets.items()}
    crate_used = {k: max(float(v["cost_cny"]), float(v["market_value_cny"])) for k, v in crate_buckets.items()}
    weapon_used = {k: max(float(v["cost_cny"]), float(v["market_value_cny"])) for k, v in weapon_buckets.items()}
    held_mhns: Dict[Tuple[str, str], float] = {}
    for h in holdings:
        h_info = h.get("holding") or {}
        qty_h = max(1, int(h_info.get("quantity") or h.get("quantity") or 1))
        cost_h = _safe_float(h_info.get("cost_price") or h.get("cost_price")) or 0.0
        cp_h = _safe_float(h.get("current_price")) or cost_h
        k_h = (str(h.get("market_hash_name") or ""), str(h.get("special_style") or ""))
        held_mhns[k_h] = held_mhns.get(k_h, 0.0) + max(cost_h, cp_h) * qty_h

    single_cap_cny = eff_capital * (max_single_item_pct / 100.0)
    col_cap_cny = eff_capital * (max_collection_pct / 100.0)
    crate_cap_cny = eff_capital * (max_crate_pct / 100.0)
    weapon_cap_cny = eff_capital * (max_weapon_pct / 100.0)

    candidates = [
        it
        for it in watchlist
        if not it.get("data_insufficient")
        and not (it.get("risk_veto") or {}).get("triggered")
        and ((it.get("levels") or {}).get("net_rr_ratio") or 0.0) >= 1.0
        and ((it.get("levels") or {}).get("entry_anchor") or 0.0) > 0.0
    ]
    candidates.sort(key=lambda x: float(x.get("total_score") or 0.0), reverse=True)

    allocation_plan: List[Dict[str, Any]] = []
    planned_total_cny = 0.0
    planned_expected_t1_profit_cny = 0.0

    for cand in candidates:
        if rem_cash <= 1.0:
            break
        lv = cand.get("levels") or {}
        anchor = float(lv.get("entry_anchor") or 0.0)
        if anchor <= 0:
            continue
        col_n, crate_n, weapon_n = _extract_buckets(cand)
        item_key = (str(cand.get("market_hash_name") or ""), str(cand.get("special_style") or ""))

        item_rem_cap = max(0.0, single_cap_cny - held_mhns.get(item_key, 0.0))
        col_rem_cap = max(0.0, col_cap_cny - col_used.get(col_n, 0.0))
        crate_rem_cap = max(0.0, crate_cap_cny - crate_used.get(crate_n, 0.0))
        weapon_rem_cap = max(0.0, weapon_cap_cny - weapon_used.get(weapon_n, 0.0))

        hard_cap = min(rem_cash, item_rem_cap, col_rem_cap, crate_rem_cap, weapon_rem_cap)
        if hard_cap < anchor:
            continue

        pos_res = calculate_position_size(
            cand,
            budget=eff_capital,
            max_risk_pct=5.0,
            fee_rate=fee_rate,
            fee_cap_cny=fee_cap_cny,
            horizon=horizon,
        )
        kelly_amt = float(pos_res.get("recommended_amount") or 0.0)
        # 严格尊重半凯利风控结论：负期望或推荐仓位为 0 时绝不强行配资
        if kelly_amt <= 0.0:
            continue
        target_amt = min(hard_cap, kelly_amt)
        alloc_qty = int(target_amt // anchor)
        if alloc_qty < 1:
            continue

        alloc_amt = round(alloc_qty * anchor, 2)
        t1_price = float(lv.get("t1_price") or anchor)
        raw_t1_fee = t1_price * fee_rate
        t1_fee = min(raw_t1_fee, fee_cap_cny) if fee_cap_cny > 0 else raw_t1_fee
        exp_t1_profit = round(((t1_price - t1_fee) - anchor) * alloc_qty, 2)

        rem_cash = round(rem_cash - alloc_amt, 2)
        held_mhns[item_key] = held_mhns.get(item_key, 0.0) + alloc_amt
        col_used[col_n] = col_used.get(col_n, 0.0) + alloc_amt
        crate_used[crate_n] = crate_used.get(crate_n, 0.0) + alloc_amt
        weapon_used[weapon_n] = weapon_used.get(weapon_n, 0.0) + alloc_amt

        planned_total_cny = round(planned_total_cny + alloc_amt, 2)
        planned_expected_t1_profit_cny = round(planned_expected_t1_profit_cny + exp_t1_profit, 2)

        allocation_plan.append(
            {
                "item_id": cand["id"],
                "label_cn": cand.get("label_cn") or cand["market_hash_name"],
                "total_score": cand.get("total_score"),
                "signal_label": cand.get("signal_label"),
                "collection": col_n,
                "crate": crate_n,
                "entry_anchor": round(anchor, 2),
                "buy_low": lv.get("buy_low"),
                "buy_high": lv.get("buy_high"),
                "allocated_qty": alloc_qty,
                "allocated_amount_cny": alloc_amt,
                "weight_of_capital_pct": round(alloc_amt / eff_capital * 100.0, 2),
                "expected_t1_net_profit_cny": exp_t1_profit,
                "net_rr_ratio": lv.get("net_rr_ratio"),
            }
        )

    post_plan_utilization = (
        round((occupied_cost_cny + planned_total_cny) / eff_capital * 100.0, 2) if eff_capital > 0 else 0.0
    )

    return {
        "total_capital_cny": eff_capital,
        "capital_estimated": capital_estimated,
        "occupied_cost_cny": round(occupied_cost_cny, 2),
        "market_value_cny": round(market_value_cny, 2),
        "available_cash_cny": available_cash_cny,
        "utilization_pct": utilization_pct,
        "unrealized_net_pnl_cny": round(unrealized_net_pnl_cny, 2),
        "holdings_count": len(holdings),
        "portfolio_t7_var90_pct": var_stats["portfolio_t7_var90_pct"],
        "portfolio_t7_var90_cny": var_stats["portfolio_t7_var90_cny"],
        "avg_pairwise_corr": var_stats["avg_pairwise_corr"],
        "high_corr_pairs": var_stats["high_corr_pairs"],
        "var_method": var_stats["var_method"],
        "limits": {
            "max_single_item_pct": max_single_item_pct,
            "max_collection_pct": max_collection_pct,
            "max_crate_pct": max_crate_pct,
            "max_weapon_pct": max_weapon_pct,
        },
        "concentrations": {
            "by_item": by_item,
            "by_collection": by_collection,
            "by_crate": by_crate,
            "by_weapon": by_weapon,
        },
        "warnings": warnings,
        "allocation_plan": allocation_plan,
        "planned_total_cny": planned_total_cny,
        "planned_expected_t1_profit_cny": planned_expected_t1_profit_cny,
        "post_plan_utilization_pct": post_plan_utilization,
    }
