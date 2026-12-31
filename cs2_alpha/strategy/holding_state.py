"""持仓池 T+7 锁定倒计时（支持 Steam 太平洋午夜规则与多批次独立锁定）与移动止盈棘轮状态机。"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cs2_alpha.strategy.factors import _num_or
from cs2_alpha.strategy.scoring_core import (
    TZ_CN,
    breakeven_price as _breakeven,
    clamp as _clamp,
    format_ts_cn as _format_ts_cn,
    net_return_pct as _net_ret_pct,
    pct_change as _pct_change,
    unit_fee as _unit_fee,
)


class _USPacificFallbackTZ(tzinfo):
    """无 tzdata 环境下（如 Windows 默认 Python）的太平洋时区兜底实现，严格按 UTC 切换点支持 PST/PDT 与 fold 歧义消解。"""

    @staticmethod
    def _nth_sunday(year: int, month: int, n: int) -> datetime:
        first = datetime(year, month, 1)
        days_until_sun = (6 - first.weekday()) % 7
        return first + timedelta(days=days_until_sun + (n - 1) * 7)

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        utc_naive = dt.replace(tzinfo=None)
        # 3月第2个周日 02:00 PST (= 10:00 UTC) 切入 PDT(UTC-7)；
        # 11月第1个周日 02:00 PDT (= 09:00 UTC) 切回 PST(UTC-8)。
        dst_start_utc = self._nth_sunday(utc_naive.year, 3, 2).replace(hour=10)
        dst_end_utc = self._nth_sunday(utc_naive.year, 11, 1).replace(hour=9)
        if dst_start_utc <= utc_naive < dst_end_utc:
            local_naive = utc_naive + timedelta(hours=-7)
        else:
            local_naive = utc_naive + timedelta(hours=-8)
        fold = 1 if (dst_end_utc <= utc_naive < dst_end_utc + timedelta(hours=1)) else 0
        return local_naive.replace(tzinfo=self, fold=fold)

    def dst(self, dt: Optional[datetime]) -> timedelta:
        if dt is None:
            return timedelta(0)
        naive = dt.replace(tzinfo=None)
        dst_start = self._nth_sunday(naive.year, 3, 2).replace(hour=2)
        dst_end = self._nth_sunday(naive.year, 11, 1).replace(hour=2)
        if naive < dst_start or naive >= dst_end:
            return timedelta(0)
        if (dst_end - timedelta(hours=1)) <= naive < dst_end and getattr(dt, "fold", 0) == 1:
            return timedelta(0)
        return timedelta(hours=1)

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return timedelta(hours=-8) + self.dst(dt)

    def tzname(self, dt: Optional[datetime]) -> str:
        return "PDT" if self.dst(dt) else "PST"


try:
    TZ_LA: Any = ZoneInfo("America/Los_Angeles")
except ZoneInfoNotFoundError:
    TZ_LA = _USPacificFallbackTZ()


def compute_t7_unlock_ts(purchased_at: int, *, t7_rule: str = "steam_midnight") -> int:
    """
    计算 CS2 交易冷却解锁时间戳：
    - `steam_midnight`（默认）：购买日 + 7 天后的下一个太平洋时间 00:00:00（自动适配 PST/PDT，对应北京时间第 8 天 15:00/16:00）；
    - `exact_168h`：精确 7 * 86400 秒（168 小时）。
    """
    pts = int(purchased_at)
    rule = str(t7_rule or "steam_midnight").strip()
    if rule == "exact_168h":
        return pts + 7 * 86400

    dt_plus_7 = datetime.fromtimestamp(pts + 7 * 86400, tz=TZ_LA)
    if dt_plus_7.hour == 0 and dt_plus_7.minute == 0 and dt_plus_7.second == 0:
        unlock_dt = dt_plus_7
    else:
        next_day = dt_plus_7.date() + timedelta(days=1)
        unlock_dt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=TZ_LA)
    return int(unlock_dt.timestamp())


def _is_macd_hist_shrinking(macd_hist_series: Optional[List[Optional[float]]]) -> bool:
    """判断 MACD 多头红柱是否处于高位缩短（前一根 > 0 且当前一根 > 0 且 curr < prev）。"""
    if not macd_hist_series:
        return False
    valid: List[float] = []
    for raw in macd_hist_series:
        if raw is None:
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val):
            valid.append(val)
    if len(valid) < 2:
        return False
    prev_h, curr_h = valid[-2], valid[-1]
    return prev_h > 0.0 and curr_h > 0.0 and curr_h < prev_h


def compute_holding_state(
    item: Dict[str, Any],
    *,
    current_price: Optional[float],
    levels: Optional[Dict[str, Any]] = None,
    fee_rate: float = 0.02,
    fee_cap_cny: float = 0.0,
    t7_rule: str = "steam_midnight",
    now_ts: Optional[int] = None,
    ma5: Optional[float] = None,
    rsi14: Optional[float] = None,
    macd_hist_series: Optional[List[Optional[float]]] = None,
    lots: Optional[List[Dict[str, Any]]] = None,
    chip_behavior: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    计算持仓池 T+7 锁定倒计时（支持多批次独立 T+7 与 Steam 官方太平洋午夜规则）、保本价、扣费净浮盈、
    单调递增移动止盈棘轮（peak_price_since_buy）及按优先级排序的状态机动作。
    """
    now = int(now_ts if now_ts is not None else time.time())
    raw_cost = item.get("cost_price")
    raw_purchased = item.get("purchased_at")
    raw_qty = item.get("quantity")
    qty = max(int(raw_qty or 1), 1) if raw_qty is not None else 1

    clean_lots: List[Dict[str, Any]] = []
    if lots:
        for raw_lot in lots:
            if not isinstance(raw_lot, dict):
                continue
            try:
                l_rem = int(raw_lot.get("remaining_qty") if raw_lot.get("remaining_qty") is not None else raw_lot.get("quantity") or 0)
                l_qty = int(raw_lot.get("quantity") or l_rem)
                l_cost = float(raw_lot.get("cost_price") or 0.0)
                l_ts = int(raw_lot.get("purchased_at") or 0)
            except (TypeError, ValueError):
                continue
            if l_rem > 0 and l_cost > 0 and l_ts > 0:
                clean_lots.append(
                    {
                        "id": raw_lot.get("id"),
                        "cost_price": round(l_cost, 2),
                        "quantity": max(l_qty, l_rem),
                        "remaining_qty": l_rem,
                        "purchased_at": l_ts,
                        "note": str(raw_lot.get("note") or ""),
                    }
                )
        clean_lots.sort(key=lambda x: (int(x["purchased_at"]), int(x.get("id") or 0)))

    cost_valid = False
    cost_val: Optional[float] = None
    purchased_valid = False
    purchased_ts: Optional[int] = None

    if clean_lots:
        qty = sum(int(x["remaining_qty"]) for x in clean_lots)
        cost_val = round(sum(float(x["cost_price"]) * int(x["remaining_qty"]) for x in clean_lots) / max(1, qty), 2)
        purchased_ts = min(int(x["purchased_at"]) for x in clean_lots)
        cost_valid = cost_val > 0
        purchased_valid = purchased_ts > 0
    else:
        if raw_cost is not None:
            try:
                cost_f = float(raw_cost)
                if cost_f > 0:
                    cost_val = round(cost_f, 2)
                    cost_valid = True
            except (TypeError, ValueError):
                pass
        if raw_purchased is not None:
            try:
                purchased_ts = int(raw_purchased)
                if purchased_ts > 0:
                    purchased_valid = True
            except (TypeError, ValueError):
                pass

    cp_valid = current_price is not None and float(current_price) > 0
    raw_peak = item.get("peak_price_since_buy")
    existing_peak: Optional[float] = None
    if raw_peak is not None:
        try:
            pf = float(raw_peak)
            if math.isfinite(pf) and pf > 0:
                existing_peak = round(pf, 2)
        except (TypeError, ValueError):
            pass

    if not (cost_valid and purchased_valid and cp_valid):
        unlock_fallback = compute_t7_unlock_ts(purchased_ts, t7_rule=t7_rule) if purchased_ts is not None else None
        return {
            "holding_state": "data_incomplete",
            "is_locked": False,
            "cost_price": cost_val,
            "quantity": qty,
            "purchased_at": purchased_ts,
            "unlock_ts": unlock_fallback,
            "t7_rule": t7_rule,
            "peak_price_since_buy": existing_peak,
            "lock_remaining_seconds": None,
            "lock_remaining_days": None,
            "lock_status_text": "持仓数据待补全",
            "breakeven_price": None,
            "net_proceeds_unit": None,
            "net_pnl_unit": None,
            "net_pnl_total": None,
            "net_pnl_pct": None,
            "holding_t1": None,
            "holding_t2": None,
            "holding_stop": None,
            "holding_action_label": "持仓数据待补全",
            "holding_advice": "缺少有效买入成本、买入时间或现价快照，请补全持仓信息后查看 T+7 解锁与扣费盈亏。",
            "suggested_sell_qty": 0,
            "suggested_keep_qty": qty,
            "suggested_sell_ratio_pct": 0.0,
            "suggested_sell_price": None,
            "sell_plan_summary": "数据待补全（暂无卖出数量建议）",
            "trailing_ma5_price": None,
            "rsi14": None,
            "macd_hist_shrinking": False,
            "lots": [],
            "lots_count": len(clean_lots),
            "unlocked_qty": 0,
            "locked_qty": 0,
            "earliest_unlock_ts": unlock_fallback,
            "next_unlock_ts": unlock_fallback,
        }

    assert cost_val is not None and purchased_ts is not None and current_price is not None
    cp = float(current_price)
    fee = _clamp(fee_rate, 0.0, 0.25)
    eff_cap = max(0.0, float(fee_cap_cny or 0.0))

    if not clean_lots:
        clean_lots = [
            {
                "id": item.get("id"),
                "cost_price": cost_val,
                "quantity": qty,
                "remaining_qty": qty,
                "purchased_at": purchased_ts,
                "note": str(item.get("user_note") or ""),
            }
        ]

    net_proceeds_unit = round(cp - _unit_fee(cp, fee, eff_cap), 2)
    lot_views: List[Dict[str, Any]] = []
    for l_item in clean_lots:
        l_cost = float(l_item["cost_price"])
        l_qty = int(l_item["remaining_qty"])
        l_ts = int(l_item["purchased_at"])
        l_unlock = compute_t7_unlock_ts(l_ts, t7_rule=t7_rule)
        l_locked = now < l_unlock
        l_rem_sec = max(0, l_unlock - now)
        l_rem_days = round(l_rem_sec / 86400.0, 2)
        if l_locked:
            l_d = l_rem_sec // 86400
            l_h = (l_rem_sec % 86400) // 3600
            l_status = f"锁定中 · 剩余 {l_d}天{l_h:02d}小时"
        else:
            l_status = "已解锁"
        l_pnl_unit = round(net_proceeds_unit - l_cost, 2)
        l_pnl_total = round(l_pnl_unit * l_qty, 2)
        l_pnl_pct = round((net_proceeds_unit - l_cost) / l_cost * 100.0, 2)
        lot_views.append(
            {
                "id": l_item.get("id"),
                "cost_price": round(l_cost, 2),
                "quantity": int(l_item["quantity"]),
                "remaining_qty": l_qty,
                "purchased_at": l_ts,
                "unlock_ts": l_unlock,
                "is_locked": l_locked,
                "lock_remaining_seconds": l_rem_sec,
                "lock_remaining_days": l_rem_days,
                "lock_status_text": l_status,
                "breakeven_price": _breakeven(l_cost, fee, eff_cap),
                "net_pnl_unit": 0.0 if l_pnl_unit == 0.0 else l_pnl_unit,
                "net_pnl_total": 0.0 if l_pnl_total == 0.0 else l_pnl_total,
                "net_pnl_pct": 0.0 if l_pnl_pct == 0.0 else l_pnl_pct,
                "note": l_item.get("note") or "",
            }
        )

    unlocked_qty = sum(int(lv["remaining_qty"]) for lv in lot_views if not lv["is_locked"])
    locked_qty = sum(int(lv["remaining_qty"]) for lv in lot_views if lv["is_locked"])
    unlock_ts = min(int(lv["unlock_ts"]) for lv in lot_views)
    locked_unlock_list = [int(lv["unlock_ts"]) for lv in lot_views if lv["is_locked"]]
    next_unlock_ts = min(locked_unlock_list) if locked_unlock_list else None
    is_locked = unlocked_qty == 0
    lock_remaining_seconds = max(0, (next_unlock_ts - now) if next_unlock_ts is not None else (unlock_ts - now))
    lock_remaining_days = round(lock_remaining_seconds / 86400.0, 2)

    if len(lot_views) == 1:
        if is_locked:
            rem_days = lock_remaining_seconds // 86400
            rem_hours = (lock_remaining_seconds % 86400) // 3600
            lock_status_text = f"T+7 锁定中 · 剩余 {rem_days}天{rem_hours:02d}小时"
        else:
            lock_status_text = "已解锁可交易"
    else:
        if unlocked_qty > 0 and locked_qty > 0 and next_unlock_ts is not None:
            nd = lock_remaining_seconds // 86400
            nh = (lock_remaining_seconds % 86400) // 3600
            lock_status_text = f"已解锁 {unlocked_qty} 件 / 锁定中 {locked_qty} 件（下批 {nd}天{nh:02d}小时 后解锁）"
        elif unlocked_qty > 0:
            lock_status_text = f"全部 {len(lot_views)} 批共 {unlocked_qty} 件已解锁可交易"
        else:
            nd = lock_remaining_seconds // 86400
            nh = (lock_remaining_seconds % 86400) // 3600
            lock_status_text = f"共 {len(lot_views)} 批锁定中 · 最近解锁剩余 {nd}天{nh:02d}小时"

    breakeven_price = _breakeven(cost_val, fee, eff_cap)
    net_pnl_unit = round(net_proceeds_unit - cost_val, 2)
    net_pnl_total = round(sum(float(lv["net_pnl_total"]) for lv in lot_views), 2)
    net_pnl_pct = round((net_proceeds_unit - cost_val) / cost_val * 100.0, 2)

    # Ratchet 单调棘轮：记录买入以来最高价，回撤防守线只升不降
    peak_candidates = [cost_val, cp]
    if existing_peak is not None:
        peak_candidates.append(existing_peak)
    peak_price_since_buy = round(max(peak_candidates), 2)

    tech_t1 = (levels or {}).get("t1_price")
    tech_t2 = (levels or {}).get("t2_price")
    tech_stop = (levels or {}).get("stop_loss")

    # 解除低位翻倍硬截断：当浮盈超 16% 时，T1/T2 参考 max(cost_val, cp*0.96) 与技术阻力位
    ref_base = max(cost_val, cp * 0.96) if cp > cost_val * 1.16 else cost_val

    base_t1 = max(breakeven_price * 1.06, cost_val * 1.10)
    if tech_t1 and float(tech_t1) > 0:
        cand_t1 = min(float(tech_t1), ref_base * 1.16)
        holding_t1 = round(max(base_t1, cand_t1), 2)
    else:
        holding_t1 = round(max(base_t1, ref_base * 1.10), 2)

    base_t2 = max(holding_t1 * 1.10, cost_val * 1.24)
    if tech_t2 and float(tech_t2) > 0:
        cand_t2 = min(float(tech_t2), ref_base * 1.32)
        holding_t2 = round(max(base_t2, cand_t2), 2)
    else:
        holding_t2 = round(max(base_t2, ref_base * 1.24), 2)

    if tech_stop and float(tech_stop) > 0:
        ts_val = float(tech_stop)
        if cp > cost_val * 1.10 and ts_val > cost_val:
            base_holding_stop = round(ts_val, 2)
        else:
            base_holding_stop = round(min(cost_val * 0.93, max(cost_val * 0.86, ts_val)), 2)
    else:
        base_holding_stop = round(cost_val * 0.90, 2)

    # Ratchet 移动止盈防守位：浮盈达到 +8% 后随 peak_price_since_buy 单调抬升
    if peak_price_since_buy > cost_val * 1.08:
        peak_ratchet_stop = round(max(breakeven_price, peak_price_since_buy * 0.90), 2)
        holding_stop = round(max(base_holding_stop, peak_ratchet_stop), 2)
    else:
        holding_stop = base_holding_stop

    ma5_val: Optional[float] = None
    if ma5 is not None:
        try:
            f_ma5 = float(ma5)
            if math.isfinite(f_ma5) and f_ma5 > 0.0:
                ma5_val = round(f_ma5, 2)
        except (TypeError, ValueError):
            ma5_val = None

    rsi_val: Optional[float] = None
    if rsi14 is not None:
        try:
            f_rsi = float(rsi14)
            if math.isfinite(f_rsi):
                rsi_val = round(f_rsi, 2)
        except (TypeError, ValueError):
            rsi_val = None

    macd_shrinking = _is_macd_hist_shrinking(macd_hist_series)
    is_overheat_trim = (
        (not is_locked)
        and (net_pnl_pct >= 3.0)
        and (rsi_val is not None and rsi_val > 73.0)
        and macd_shrinking
    )
    is_trailing_ma5 = (
        (not is_locked)
        and (net_pnl_pct >= 5.0)
        and (ma5_val is not None and ma5_val > breakeven_price and cp < ma5_val)
    )

    suggested_sell_qty = 0
    suggested_keep_qty = qty
    suggested_sell_ratio_pct = 0.0
    suggested_sell_price: Optional[float] = None
    sell_plan_summary = ""

    # 严格状态机优先级：stop_triggered > trailing_stop_ma5 > take_profit_t2 > take_profit_t1 > overheat_trim > unlocked_hold
    if is_locked:
        holding_state = "locked_hold"
        holding_action_label = "T+7 锁仓观察"
        sell_plan_summary = f"锁定中（暂不可卖，持有 {qty} 件）"
        holding_advice = (
            f"{lock_status_text}，当前扣费净浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），"
            f"保本出货价 {breakeven_price:.2f}元。"
        )
    elif cp <= holding_stop:
        holding_state = "stop_triggered"
        holding_action_label = "触发止损·建议清仓"
        suggested_sell_qty = qty
        suggested_keep_qty = 0
        suggested_sell_ratio_pct = 100.0
        suggested_sell_price = round(cp, 2)
        sell_plan_summary = f"建议清仓全部 {qty} 件（现价 {cp:.2f}元）"
        holding_advice = (
            f"已解锁且现价 {cp:.2f}元 跌破持仓防守位 {holding_stop:.2f}元（峰值棘轮 {peak_price_since_buy:.2f}元），"
            f"扣费净浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），建议卖出全部 {qty} 件控制回撤。"
        )
    elif is_trailing_ma5:
        holding_state = "trailing_stop_ma5"
        holding_action_label = "破MA5移动止盈·建议兑现"
        suggested_sell_qty = qty
        suggested_keep_qty = 0
        suggested_sell_ratio_pct = 100.0
        suggested_sell_price = round(cp, 2)
        sell_plan_summary = f"跌破 MA5 ({ma5_val:.2f}元)，建议卖出 {qty} 件锁定盈利"
        holding_advice = (
            f"已解锁且现价 {cp:.2f}元 跌破移动止盈线 MA5 ({ma5_val:.2f}元)，"
            f"当前仍保留扣费净浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），建议卖出 {qty} 件兑现。"
        )
    elif cp >= holding_t2:
        holding_state = "take_profit_t2"
        holding_action_label = "触及T2·建议兑现"
        suggested_sell_qty = qty
        suggested_keep_qty = 0
        suggested_sell_ratio_pct = 100.0
        suggested_sell_price = round(cp, 2)
        sell_plan_summary = (
            f"建议卖出 {qty} 件全数兑现（余 0 件；多件可酌情留 1 件博弈）"
            if qty >= 2
            else f"建议卖出 1 件落袋兑现（现价 {cp:.2f}元）"
        )
        holding_advice = (
            f"已解锁且现价 {cp:.2f}元 达到 T2 波段目标 {holding_t2:.2f}元，"
            f"扣费净浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），{sell_plan_summary}。"
        )
    elif cp >= holding_t1:
        holding_state = "take_profit_t1"
        holding_action_label = "触及T1·可减半止盈"
        if qty >= 2:
            suggested_sell_qty = max(1, (qty + 1) // 2)
            suggested_keep_qty = qty - suggested_sell_qty
            suggested_sell_ratio_pct = round(suggested_sell_qty / qty * 100.0, 1)
            suggested_sell_price = round(cp, 2)
            sell_plan_summary = f"建议卖出 {suggested_sell_qty} 件 / 留 {suggested_keep_qty} 件看 T2"
            extra_hint = f"，余仓 {suggested_keep_qty} 件上看 {holding_t2:.2f}元（破 MA5 移动止盈）"
        else:
            suggested_sell_qty = 1
            suggested_keep_qty = 0
            suggested_sell_ratio_pct = 100.0
            suggested_sell_price = round(cp, 2)
            sell_plan_summary = "持仓仅 1 件无法减半，可卖出 1 件落袋（或改守 MA5）"
            extra_hint = f"，或持单博弈 {holding_t2:.2f}元 并守 MA5 移动止盈"
        holding_advice = (
            f"已解锁且现价 {cp:.2f}元 达到 T1 保守止盈 {holding_t1:.2f}元，"
            f"扣费净浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），{sell_plan_summary}{extra_hint}。"
        )
    elif is_overheat_trim:
        holding_state = "overheat_trim"
        holding_action_label = "RSI过热滞涨·建议减仓"
        suggested_sell_price = round(cp, 2)
        if qty >= 2:
            suggested_sell_qty = max(1, qty // 2)
            suggested_keep_qty = qty - suggested_sell_qty
            suggested_sell_ratio_pct = round(suggested_sell_qty / qty * 100.0, 1)
            sell_plan_summary = f"RSI={rsi_val:.1f}>73 且红柱缩短，建议卖 {suggested_sell_qty} 件 / 留 {suggested_keep_qty} 件"
        else:
            suggested_sell_qty = 1
            suggested_keep_qty = 0
            suggested_sell_ratio_pct = 100.0
            sell_plan_summary = f"RSI={rsi_val:.1f}>73 且红柱缩短，可逢高卖出 1 件落袋"
        holding_advice = (
            f"已解锁且浮盈 {net_pnl_pct:+.2f}%（{net_pnl_total:+.2f}元），但 RSI14={rsi_val:.1f} 过热且 MACD 红柱缩短，"
            f"{sell_plan_summary}（参考现价 {cp:.2f}元）。"
        )
    else:
        holding_state = "unlocked_hold"
        holding_action_label = "已解锁·持有待涨"
        ma5_hint = f" / MA5移盈 {ma5_val:.2f}" if (ma5_val is not None and ma5_val > breakeven_price) else ""
        sell_plan_summary = f"持有待涨（卖 0 / 留 {qty} 件，看 T1 {holding_t1:.2f}元）"
        holding_advice = (
            f"已解锁可随时交易，保本价 {breakeven_price:.2f}元，当前扣费净浮盈 {net_pnl_pct:+.2f}%，"
            f"上方 T1 目标 {holding_t1:.2f}元 / 防守止损 {holding_stop:.2f}元{ma5_hint}。"
        )

    if suggested_sell_qty > 0 and unlocked_qty < qty:
        suggested_sell_qty = min(suggested_sell_qty, unlocked_qty)
        suggested_keep_qty = qty - suggested_sell_qty
        suggested_sell_ratio_pct = round(suggested_sell_qty / qty * 100.0, 1)
        sell_plan_summary = f"{sell_plan_summary}（仅可卖已解锁 {unlocked_qty} 件，另有 {locked_qty} 件锁定中）"

    cb = chip_behavior or {}
    cb_code = str(cb.get("behavior_code") or "")
    cb_exit = str(cb.get("maker_exit_feasibility") or "low")
    chip_holding_hint = ""
    if cb_code in ("retail_dump", "healthy_washout"):
        if is_locked:
            chip_holding_hint = (
                "【筹码博弈】当前更偏向散户砸盘/洗盘而非庄家出货（出货可行性偏低），"
                "锁仓期按兵不动，切忌第一天下跌急着补仓导致新旧仓位一起锁 7 天。"
            )
        elif holding_state != "stop_triggered":
            chip_holding_hint = (
                "【筹码博弈】庄家出货可行性偏低，当前回调偏洗盘或散户恐慌盘出逃，"
                "未破结构止损前避免在情绪低点割肉，盯紧 MA20 承接与求购回流。"
            )
    elif cb_code == "suspected_distribution":
        if is_locked:
            chip_holding_hint = (
                "【筹码博弈】出现高位派发/跑路迹象，虽仍在锁仓期，建议提前规划解锁后反抽离场价位。"
            )
        else:
            chip_holding_hint = (
                "【筹码博弈】出现疑似高位派发迹象，建议借反抽优先分批减仓兑现，严守移动止盈线。"
            )

    if chip_holding_hint:
        holding_advice = f"{holding_advice} {chip_holding_hint}"

    return {
        "holding_state": holding_state,
        "is_locked": is_locked,
        "cost_price": cost_val,
        "quantity": qty,
        "purchased_at": purchased_ts,
        "unlock_ts": unlock_ts,
        "t7_rule": t7_rule,
        "peak_price_since_buy": peak_price_since_buy,
        "lock_remaining_seconds": lock_remaining_seconds,
        "lock_remaining_days": lock_remaining_days,
        "lock_status_text": lock_status_text,
        "breakeven_price": breakeven_price,
        "net_proceeds_unit": net_proceeds_unit,
        "net_pnl_unit": net_pnl_unit,
        "net_pnl_total": net_pnl_total,
        "net_pnl_pct": net_pnl_pct,
        "holding_t1": holding_t1,
        "holding_t2": holding_t2,
        "holding_stop": holding_stop,
        "holding_action_label": holding_action_label,
        "holding_advice": holding_advice,
        "chip_holding_hint": chip_holding_hint,
        "suggested_sell_qty": suggested_sell_qty,
        "suggested_keep_qty": suggested_keep_qty,
        "suggested_sell_ratio_pct": suggested_sell_ratio_pct,
        "suggested_sell_price": suggested_sell_price,
        "sell_plan_summary": sell_plan_summary,
        "trailing_ma5_price": ma5_val,
        "rsi14": rsi_val,
        "macd_hist_shrinking": macd_shrinking,
        "lots": lot_views,
        "lots_count": len(lot_views),
        "unlocked_qty": unlocked_qty,
        "locked_qty": locked_qty,
        "earliest_unlock_ts": unlock_ts,
        "next_unlock_ts": next_unlock_ts,
    }

