"""CS2 饰品动态仓位计算器（连续分布期望对数效用最大化凯利 + CRO 风险封顶 + 两批分批挂求购）。"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def _safe_float(val: Any) -> Optional[float]:
    """将输入安全转换为有限浮点数；若为 None、非数字或 NaN/inf 则返回 None。"""
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _clean_zero(val: float, ndigits: int = 2) -> float:
    """四舍五入并消除 -0.0，确保返回值始终为有限浮点数。"""
    if not math.isfinite(val):
        return 0.0
    rounded = round(val, ndigits)
    return 0.0 if rounded == 0.0 else rounded


def _normalize_horizon(horizon: Optional[str]) -> str:
    """统一持仓周期参数，兼容 medium 与 mid。"""
    h = (horizon or "").strip().lower()
    if h == "short":
        return "short"
    if h in ("mid", "medium"):
        return "mid"
    return "swing"


def _unit_net_sell(sell_price: float, fee_rate: float, fee_cap_cny: float) -> float:
    """计算单件卖出扣费净回款（支持单件封顶手续费）。"""
    raw_fee = float(sell_price) * float(fee_rate)
    actual_fee = min(raw_fee, float(fee_cap_cny)) if fee_cap_cny > 0.0 else raw_fee
    return float(sell_price) - actual_fee


def _optimize_continuous_kelly(sim_rets: List[float]) -> float:
    """
    基于概率锥样本收益率序列 r_i 最大化期望对数效用 E[ln(1 + f * r_i)]：
    - 严格保护 1 + f * r_i > 1e-6 防止对数域崩溃；
    - 通过粗网格 101 点 + 局部细化 101 点求解全局最优全凯利比例 f* ∈ [0, 1]。
    """
    valid_rets = [float(r) for r in sim_rets if r is not None and math.isfinite(float(r))]
    if not valid_rets:
        return 0.0
    mean_ret = sum(valid_rets) / len(valid_rets)
    if mean_ret <= 0.0:
        return 0.0

    # 计算可行上界，保证对所有样本均满足 1 + f * r_i > 1e-6
    f_upper = 1.0
    for r in valid_rets:
        if r <= -1.0 + 1e-6:
            max_f = (1.0 - 1e-6) / abs(r)
            if max_f < f_upper:
                f_upper = max_f
    if f_upper <= 1e-6:
        return 0.0

    def _expected_log_util(f: float) -> float:
        total = 0.0
        for r in valid_rets:
            term = 1.0 + f * r
            if term <= 1e-6:
                return float("-inf")
            total += math.log(term)
        return total / len(valid_rets)

    best_f = 0.0
    best_u = 0.0
    steps = 100
    for i in range(1, steps + 1):
        f_cand = f_upper * (i / steps)
        u = _expected_log_util(f_cand)
        if u > best_u:
            best_u = u
            best_f = f_cand

    if best_f <= 0.0 and best_u <= 0.0:
        return 0.0

    step_w = f_upper / steps
    lo = max(0.0, best_f - step_w)
    hi = min(f_upper, best_f + step_w)
    for i in range(steps + 1):
        f_cand = lo + (hi - lo) * (i / steps)
        u = _expected_log_util(f_cand)
        if u > best_u:
            best_u = u
            best_f = f_cand

    return max(0.0, min(1.0, best_f)) if best_u > 0.0 else 0.0


def calculate_position_size(
    item_analysis: Dict[str, Any],
    *,
    budget: float,
    max_risk_pct: float = 5.0,
    fee_rate: float = 0.02,
    fee_cap_cny: Optional[float] = None,
    horizon: str = "swing",
) -> Dict[str, Any]:
    """
    基于单品分析结果计算推荐仓位、两批挂求购方案、期望净利与 T+7 最坏回撤金额。

    - 优先消费 `entry_prob_cone`（低吸成交锥），兼容仅传入 `prob_cone` 的单测输入；
    - 当存在 `sim_net_returns` 时，采用连续分布期望对数效用最大化凯利，缺失时回退严格二元事件概率；
    - 循环校严格收紧挂单总额 `<= min(budget, concentration_cap_cny)` 与实际风险 `<= max_risk_cny`。
    """
    budget_val = _safe_float(budget)
    if budget_val is None or budget_val <= 0.0:
        raise ValueError("资金预算 budget 必须为大于 0 的有效数字。")

    risk_pct_val = _safe_float(max_risk_pct)
    if risk_pct_val is None or not (0.0 < risk_pct_val <= 100.0):
        raise ValueError("最大风险比例 max_risk_pct 必须位于 (0, 100] 区间内。")

    fee_val = _safe_float(fee_rate)
    if fee_val is None or not (0.0 <= fee_val < 1.0):
        raise ValueError("卖出手续费率 fee_rate 必须位于 [0, 1) 区间内。")
    eff_fee = min(max(fee_val, 0.0), 0.25)

    if not isinstance(item_analysis, dict):
        item_analysis = {}

    levels = item_analysis.get("levels") or {}
    if fee_cap_cny is None:
        raw_cap = _safe_float(levels.get("fee_cap_cny"))
        eff_fee_cap = max(0.0, raw_cap) if raw_cap is not None else 0.0
    else:
        cap_val = _safe_float(fee_cap_cny)
        if cap_val is None or cap_val < 0.0:
            raise ValueError("单件封顶手续费 fee_cap_cny 必须为大于等于 0 的有效数字。")
        eff_fee_cap = cap_val

    item_id = item_analysis.get("id")
    if item_id is None:
        item_id = item_analysis.get("item_id")
    label_cn = str(item_analysis.get("label_cn") or item_analysis.get("market_hash_name") or "未知饰品")
    norm_horizon = _normalize_horizon(horizon or item_analysis.get("horizon"))

    risk_veto = item_analysis.get("risk_veto") or {}
    risk_veto_triggered = bool(risk_veto.get("triggered"))

    # 优先采用低吸成交锥 entry_prob_cone，兼容旧版仅传 prob_cone 的字典
    prob_cone = item_analysis.get("entry_prob_cone") or item_analysis.get("prob_cone") or {}
    backtest_t7 = item_analysis.get("backtest_t7") or {}

    entry_anchor = _safe_float(levels.get("entry_anchor"))
    buy_low = _safe_float(levels.get("buy_low"))
    buy_high = _safe_float(levels.get("buy_high"))
    stop_loss = _safe_float(levels.get("stop_loss"))
    t1_price = _safe_float(levels.get("t1_price"))
    t2_price = _safe_float(levels.get("t2_price"))

    required_invalid = any(
        v is None or v <= 0.0
        for v in (entry_anchor, buy_low, buy_high, stop_loss, t1_price)
    )
    if bool(item_analysis.get("data_insufficient")) or required_invalid:
        return {
            "item_id": item_id,
            "label_cn": label_cn,
            "horizon": norm_horizon,
            "budget": _clean_zero(budget_val, 2),
            "max_risk_pct": _clean_zero(risk_pct_val, 2),
            "risk_veto_triggered": risk_veto_triggered,
            "win_prob_pct": 0.0,
            "net_odds": 0.0,
            "kelly_fraction_pct": 0.0,
            "half_kelly_pct": 0.0,
            "recommended_qty": 0,
            "recommended_amount": 0.0,
            "tranches": [],
            "expected_t1_net_profit_cny": 0.0,
            "expected_t2_net_profit_cny": 0.0,
            "t7_worst_drawdown_cny": 0.0,
            "note": "当前标的行情K线或关键点位数据不足，暂无法生成有效仓位方案（建议件数已降级为 0）。",
        }

    assert entry_anchor is not None
    assert buy_low is not None
    assert buy_high is not None
    assert stop_loss is not None
    assert t1_price is not None

    if buy_low > buy_high:
        buy_low, buy_high = buy_high, buy_low

    # 3. 胜率估计 p（严格匹配 T1 触达 vs 止损事件条件概率，不混用不匹配的 Day7 净盈概率）
    p_cone: Optional[float] = None
    if prob_cone.get("available"):
        p_t1_pct = _safe_float(prob_cone.get("prob_unlock_hit_t1_pct"))
        if p_t1_pct is not None:
            p_cone = p_t1_pct / 100.0

    trades_cnt = int(_safe_float(backtest_t7.get("trades_count")) or 0)
    bt_win_rate_pct = _safe_float(backtest_t7.get("win_rate_pct"))

    if p_cone is not None:
        if trades_cnt >= 3 and bt_win_rate_pct is not None:
            p_raw = 0.7 * p_cone + 0.3 * (bt_win_rate_pct / 100.0)
        else:
            p_raw = p_cone
        p = min(max(p_raw, 0.05), 0.85)
    elif trades_cnt >= 3 and bt_win_rate_pct is not None:
        p = min(max(bt_win_rate_pct / 100.0, 0.05), 0.85)
    else:
        p = 0.50

    # 4. 净赔率 b 与 Half-Kelly 计算（连续期望对数效用优先，缺失时回退严格二元事件）
    t1_net_pct = _safe_float(levels.get("t1_net_pct"))
    if t1_net_pct is None:
        t1_net_pct = (_unit_net_sell(t1_price, eff_fee, eff_fee_cap) - entry_anchor) / entry_anchor * 100.0

    raw_rr = _safe_float(levels.get("net_rr_ratio"))
    if t1_net_pct <= 0.0 or raw_rr is None or raw_rr <= 0.0:
        b = 0.0
    else:
        b = raw_rr

    sim_net_returns = prob_cone.get("sim_net_returns") if prob_cone.get("available") else None
    used_continuous_kelly = False
    if isinstance(sim_net_returns, list) and len(sim_net_returns) > 0:
        used_continuous_kelly = True
        if b <= 0.0:
            f_kelly = 0.0
        else:
            f_kelly = _optimize_continuous_kelly(sim_net_returns)
            if p_cone is None:
                pos_cnt = sum(1 for r in sim_net_returns if _safe_float(r) is not None and float(r) > 0.0)
                p = min(max(pos_cnt / len(sim_net_returns), 0.05), 0.85)
    else:
        if b <= 0.0:
            f_kelly = 0.0
        else:
            f_kelly = (p * b - (1.0 - p)) / b

    f_half = max(0.0, 0.5 * f_kelly)

    # 5. CRO 风险封顶与单品集中度上限（35%）
    max_risk_cny = budget_val * (risk_pct_val / 100.0)
    stop_net_proceeds = _unit_net_sell(stop_loss, eff_fee, eff_fee_cap)
    unit_risk_cny = max(entry_anchor - stop_net_proceeds, entry_anchor * 0.02)
    risk_cap_cny = max_risk_cny * (entry_anchor / unit_risk_cny)
    concentration_cap_cny = 0.35 * budget_val
    max_allowed_amount = min(budget_val, concentration_cap_cny)

    if risk_veto_triggered or f_half <= 0.0:
        target_cny = 0.0
    else:
        target_cny = min(budget_val * f_half, risk_cap_cny, concentration_cap_cny)

    # 6. 两批分批挂求购价与双重收紧防超支/超风险收敛
    bid1 = _clean_zero(max(buy_high, 0.01), 2)
    bid2 = _clean_zero(max(buy_low, 0.01), 2)

    recommended_qty = int(math.floor(target_cny / entry_anchor)) if target_cny > 0.0 else 0
    while recommended_qty > 0:
        q1_try = int(math.ceil(recommended_qty / 2))
        q2_try = recommended_qty - q1_try
        amt_try = round(q1_try * bid1 + q2_try * bid2, 2)
        avg_entry_try = amt_try / recommended_qty
        actual_unit_risk = max(avg_entry_try - stop_net_proceeds, avg_entry_try * 0.02)
        actual_risk_cny = recommended_qty * actual_unit_risk
        if amt_try <= max_allowed_amount + 1e-9 and actual_risk_cny <= max_risk_cny + 1e-9:
            break
        recommended_qty -= 1

    tranches: List[Dict[str, Any]] = []
    if recommended_qty > 0:
        q1 = int(math.ceil(recommended_qty / 2))
        q2 = recommended_qty - q1
        if q1 > 0:
            tranches.append(
                {
                    "batch": "第一批底仓",
                    "bid_price": bid1,
                    "qty": q1,
                    "amount": _clean_zero(q1 * bid1, 2),
                }
            )
        if q2 > 0:
            tranches.append(
                {
                    "batch": "第二批补仓",
                    "bid_price": bid2,
                    "qty": q2,
                    "amount": _clean_zero(q2 * bid2, 2),
                }
            )
        recommended_amount = _clean_zero(sum(float(t["amount"]) for t in tranches), 2)
    else:
        recommended_amount = 0.0

    # 7. 期望扣费净利与 T+7 最坏回撤金额
    if recommended_qty > 0 and recommended_amount > 0.0:
        expected_t1_net_profit_cny = _clean_zero(
            recommended_qty * _unit_net_sell(t1_price, eff_fee, eff_fee_cap) - recommended_amount,
            2,
        )
        if t2_price is not None and t2_price > 0.0:
            expected_t2_net_profit_cny = _clean_zero(
                recommended_qty * _unit_net_sell(t2_price, eff_fee, eff_fee_cap) - recommended_amount,
                2,
            )
        else:
            expected_t2_net_profit_cny = 0.0

        sl_net_pct = _safe_float(levels.get("stop_loss_net_pct"))
        if sl_net_pct is None:
            sl_net_pct = (stop_net_proceeds - entry_anchor) / entry_anchor * 100.0
        var90_pct = _safe_float(prob_cone.get("t7_var90_pct")) if prob_cone.get("available") else None
        worst_pct = min(sl_net_pct, var90_pct) if var90_pct is not None else sl_net_pct
        worst_pct = min(0.0, worst_pct)
        t7_worst_drawdown_cny = _clean_zero(recommended_amount * (worst_pct / 100.0), 2)
    else:
        expected_t1_net_profit_cny = 0.0
        expected_t2_net_profit_cny = 0.0
        t7_worst_drawdown_cny = 0.0

    # 8. 生成中文决策说明 note
    kelly_mode_txt = "连续分布对数效用" if used_continuous_kelly else "二元事件凯利"
    if risk_veto_triggered:
        veto_verdict = str(risk_veto.get("verdict") or "触发 CRO 一票否决风控规则")
        note = f"CRO 一票否决已触发，强制封顶建议仓位为 0 件（{veto_verdict}）。"
    elif f_half <= 0.0 or b <= 0.0:
        note = (
            f"当前（{kelly_mode_txt}）胜率 {p * 100.0:.1f}%、净赔率 {b:.2f} 下凯利期望为非正（Half-Kelly=0.0%），"
            "不具备正期望开仓优势，建议观望（0 件）。"
        )
    elif recommended_qty == 0:
        note = (
            f"目标风险/凯利上限金额为 ¥{target_cny:.2f}（或分批挂单需 ¥{bid1:.2f}/件），"
            f"不足以覆盖 1 件有效挂单成本（预算 ¥{budget_val:.2f} / 单品集中度上限 ¥{max_allowed_amount:.2f}），建议暂不强行开仓。"
        )
    else:
        q1_cnt = tranches[0]["qty"]
        if len(tranches) == 2:
            q2_cnt = tranches[1]["qty"]
            split_desc = (
                f"分两批挂求购：第一批底仓 ¥{bid1:.2f} × {q1_cnt} 件，"
                f"第二批补仓 ¥{bid2:.2f} × {q2_cnt} 件"
            )
        else:
            split_desc = f"第一批底仓挂求购 ¥{bid1:.2f} × {q1_cnt} 件"
        note = (
            f"半凯利仓位（{kelly_mode_txt}）{f_half * 100.0:.1f}%（受单品 35% 集中度与 {risk_pct_val:.1f}% 止损风险上限约束），"
            f"建议买入 {recommended_qty} 件（{split_desc}），合计 ¥{recommended_amount:.2f}。"
        )

    return {
        "item_id": item_id,
        "label_cn": label_cn,
        "horizon": norm_horizon,
        "budget": _clean_zero(budget_val, 2),
        "max_risk_pct": _clean_zero(risk_pct_val, 2),
        "risk_veto_triggered": risk_veto_triggered,
        "win_prob_pct": _clean_zero(p * 100.0, 1),
        "net_odds": _clean_zero(b, 2),
        "kelly_fraction_pct": _clean_zero(f_kelly * 100.0, 1),
        "half_kelly_pct": _clean_zero(f_half * 100.0, 1),
        "recommended_qty": recommended_qty,
        "recommended_amount": recommended_amount,
        "tranches": tranches,
        "expected_t1_net_profit_cny": expected_t1_net_profit_cny,
        "expected_t2_net_profit_cny": expected_t2_net_profit_cny,
        "t7_worst_drawdown_cny": t7_worst_drawdown_cny,
        "note": note,
    }
