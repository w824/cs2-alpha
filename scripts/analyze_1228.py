import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ_CN = timezone(timedelta(hours=8))
BASE_DIR = Path(__file__).resolve().parents[1]
RAW_PATH = BASE_DIR / "data" / "steamdt_1228_raw.json"
OUT_PATH = BASE_DIR / "data" / "steamdt_1228_indicators.json"


def ts_to_str(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=TZ_CN).strftime("%Y-%m-%d %H:%M")


def ts_to_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=TZ_CN).strftime("%Y-%m-%d")


def sma(vals, n):
    if len(vals) < n:
        return None
    return sum(vals[-n:]) / n


def ema_series(vals, n):
    if not vals:
        return []
    k = 2.0 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def calc_macd(closes, fast=12, slow=26, signal=9):
    if len(closes) < slow + signal:
        return None
    ema_f = ema_series(closes, fast)
    ema_s = ema_series(closes, slow)
    dif = [f - s for f, s in zip(ema_f, ema_s)]
    dea = ema_series(dif, signal)
    hist = [(d - e) * 2.0 for d, e in zip(dif, dea)]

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

    return {
        "dif": round(d_now, 2),
        "dea": round(e_now, 2),
        "hist": round(h_now, 2),
        "prev_hist": round(h_prev, 2),
        "cross_state": cross,
        "momentum": mom,
        "zone": "零轴上方" if d_now > 0 and e_now > 0 else ("零轴下方" if d_now < 0 and e_now < 0 else "零轴附近"),
    }


def calc_rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n
    for i in range(n, len(gains)):
        avg_gain = (avg_gain * (n - 1) + gains[i]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i]) / n

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def rsi_label(r):
    if r is None:
        return "数据不足"
    if r >= 70:
        return "超买"
    if r >= 55:
        return "偏强"
    if r >= 45:
        return "中性"
    if r >= 30:
        return "偏弱"
    return "超卖"


def calc_boll_series(closes, n=20, k=2.0):
    bws = []
    last = None
    for i in range(n - 1, len(closes)):
        window = closes[i - n + 1 : i + 1]
        mid = sum(window) / n
        var = sum((x - mid) ** 2 for x in window) / n
        std = math.sqrt(var)
        upper = mid + k * std
        lower = mid - k * std
        bw = (upper - lower) / mid * 100.0 if mid > 0 else 0.0
        bws.append(bw)
        if i == len(closes) - 1:
            pct_b = (closes[i] - lower) / (upper - lower) * 100.0 if upper > lower else 50.0
            last = {
                "upper": round(upper, 2),
                "mid": round(mid, 2),
                "lower": round(lower, 2),
                "bandwidth_pct": round(bw, 2),
                "pct_b": round(pct_b, 1),
            }
    if last is not None and bws:
        recent_bws = bws[-30:] if len(bws) >= 30 else bws
        rank = sum(1 for x in recent_bws if x <= last["bandwidth_pct"]) / len(recent_bws) * 100.0
        last["bw_percentile_30d"] = round(rank, 1)
        last["bw_min_30d"] = round(min(recent_bws), 2)
        last["bw_max_30d"] = round(max(recent_bws), 2)
        last["squeeze_hint"] = (
            "明显收口" if rank <= 25 else ("中等收敛" if rank <= 50 else ("扩张中" if rank >= 75 else "常态"))
        )
    return last


def pct_change(now, ref):
    if ref is None or ref == 0:
        return None
    return round((now - ref) / ref * 100.0, 2)


def ma_alignment(ma5, ma10, ma20, ma60):
    if None in (ma5, ma10, ma20):
        return "数据不足"
    spread_short = (max(ma5, ma10, ma20) - min(ma5, ma10, ma20)) / ma20 * 100.0
    if spread_short <= 2.5:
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


def analyze_broad(data):
    bi = data["broad_index"]
    bk = data["broad_kline_day"]
    pts = bk["points"]
    closes = [p["close"] for p in pts]
    highs = [p["high"] for p in pts]
    lows = [p["low"] for p in pts]
    now = bi["broadMarketIndex"]

    ma5 = sma(closes, 5)
    ma10 = sma(closes, 10)
    ma20 = sma(closes, 20)
    hi_20 = max(highs)
    lo_20 = min(lows)

    hist_24h = bi["historyMarketIndexList"]
    vals_24h = [x[1] for x in hist_24h]
    hi_24h = max(vals_24h)
    lo_24h = min(vals_24h)

    return {
        "index_now": now,
        "update_time_cn": ts_to_str(bi["updateTime"]),
        "diff_yesterday": bi["diffYesterday"],
        "diff_yesterday_ratio_pct": bi["diffYesterdayRatio"],
        "summary_1y": bk["summary"],
        "latest_kline_date": ts_to_date(pts[-1]["timestamp"]),
        "kline_count": len(pts),
        "ma5": round(ma5, 2) if ma5 else None,
        "ma10": round(ma10, 2) if ma10 else None,
        "ma20": round(ma20, 2) if ma20 else None,
        "high_20d": hi_20,
        "low_20d": lo_20,
        "drawdown_from_20d_high_pct": pct_change(now, hi_20),
        "rebound_from_20d_low_pct": pct_change(now, lo_20),
        "chg_3d_pct": pct_change(now, closes[-4]),
        "chg_7d_pct": pct_change(now, closes[-8]),
        "chg_14d_pct": pct_change(now, closes[-15]),
        "chg_19d_pct": pct_change(now, closes[0]),
        "rsi14_approx": calc_rsi(closes, 14),
        "intraday_24h": {
            "start_cn": ts_to_str(hist_24h[0][0]),
            "end_cn": ts_to_str(hist_24h[-1][0]),
            "low": lo_24h,
            "high": hi_24h,
            "low_time_cn": ts_to_str(hist_24h[vals_24h.index(lo_24h)][0]),
            "rebound_from_intraday_low_pct": pct_change(now, lo_24h),
            "chg_24h_pct": pct_change(now, vals_24h[0]),
        },
        "recent_5_bars": [
            {"date": ts_to_date(p["timestamp"]), **p} for p in pts[-5:]
        ],
    }


def analyze_item(item):
    pts = item["kline_day"]["points"]
    closes = [p["close"] for p in pts]
    highs = [p["high"] for p in pts]
    lows = [p["low"] for p in pts]
    n = len(pts)

    pmap = {p["platform"]: p for p in item["prices"]["platforms"]}
    buff = pmap.get("BUFF", {})
    youpin = pmap.get("YOUPIN", {})
    c5 = pmap.get("C5", {})
    steam = pmap.get("STEAM", {})

    buff_sell = buff.get("sellPrice") or 0
    buff_bid = buff.get("biddingPrice") or 0
    spread_buff = round((buff_sell - buff_bid) / buff_sell * 100.0, 2) if buff_sell > 0 and buff_bid > 0 else None
    youpin_sell = youpin.get("sellPrice") or 0
    youpin_bid = youpin.get("biddingPrice") or 0
    spread_youpin = round((youpin_sell - youpin_bid) / youpin_sell * 100.0, 2) if youpin_sell > 0 and youpin_bid > 0 else None

    now = closes[-1]
    ma5 = sma(closes, 5)
    ma10 = sma(closes, 10)
    ma20 = sma(closes, 20)
    ma60 = sma(closes, 60)

    hi_60 = max(highs[-60:])
    lo_60 = min(lows[-60:])
    hi_30 = max(highs[-30:])
    lo_30 = min(lows[-30:])
    hi_20 = max(highs[-20:])
    lo_20 = min(lows[-20:])

    # 箱体振幅（近 20 日 / 近 30 日高低差 / 最低价）
    range_20d_pct = round((hi_20 - lo_20) / lo_20 * 100.0, 2)
    range_30d_pct = round((hi_30 - lo_30) / lo_30 * 100.0, 2)

    macd = calc_macd(closes)
    rsi14 = calc_rsi(closes, 14)
    boll = calc_boll_series(closes, 20, 2.0)

    # 与笔记参考价对比
    note_ref = item.get("note_ref_price")
    vs_note_pct = pct_change(buff_sell, note_ref) if note_ref else None

    # 一致性/横盘特征：近 10 日内收盘价变化小于 0.5 元的天数
    flat_days_10 = sum(1 for p in pts[-10:] if abs(p["close"] - p["open"]) < 0.5)

    # 相对近 100 日高/低点位置
    summary_1y = item["kline_day"]["summary"]
    pos_1y_pct = round((now - summary_1y["lowestPrice"]) / (summary_1y["highestPrice"] - summary_1y["lowestPrice"]) * 100.0, 1)

    return {
        "label": item["label"],
        "group": item["group"],
        "marketHashName": item["marketHashName"],
        "note_ref_price": note_ref,
        "vs_note_pct": vs_note_pct,
        "latest_kline_ts_cn": ts_to_str(pts[-1]["timestamp"]),
        "kline_count": n,
        "close_buff": now,
        "platforms": {
            "buff_sell": buff_sell,
            "buff_sell_cnt": buff.get("sellCount", 0),
            "buff_bid": buff_bid,
            "buff_bid_cnt": buff.get("biddingCount", 0),
            "buff_spread_pct": spread_buff,
            "youpin_sell": youpin_sell,
            "youpin_sell_cnt": youpin.get("sellCount", 0),
            "youpin_bid": youpin_bid,
            "youpin_bid_cnt": youpin.get("biddingCount", 0),
            "youpin_spread_pct": spread_youpin,
            "c5_sell": c5.get("sellPrice", 0),
            "c5_sell_cnt": c5.get("sellCount", 0),
            "steam_sell": steam.get("sellPrice", 0),
            "steam_sell_cnt": steam.get("sellCount", 0),
        },
        "total_cn_sell_cnt": buff.get("sellCount", 0) + youpin.get("sellCount", 0) + c5.get("sellCount", 0),
        "returns_pct": {
            "1d": pct_change(now, closes[-2]),
            "3d": pct_change(now, closes[-4]),
            "7d": pct_change(now, closes[-8]),
            "14d": pct_change(now, closes[-15]),
            "30d": pct_change(now, closes[-31]),
            "60d": pct_change(now, closes[-61]),
        },
        "range": {
            "high_20d": hi_20,
            "low_20d": lo_20,
            "range_20d_pct": range_20d_pct,
            "high_30d": hi_30,
            "low_30d": lo_30,
            "range_30d_pct": range_30d_pct,
            "high_60d": hi_60,
            "low_60d": lo_60,
            "drawdown_60d_pct": pct_change(now, hi_60),
            "rebound_60d_pct": pct_change(now, lo_60),
            "high_1y": summary_1y["highestPrice"],
            "low_1y": summary_1y["lowestPrice"],
            "avg_1y": summary_1y["averageClosePrice"],
            "pos_1y_pct": pos_1y_pct,
            "drawdown_1y_pct": pct_change(now, summary_1y["highestPrice"]),
            "rebound_1y_pct": pct_change(now, summary_1y["lowestPrice"]),
        },
        "ma": {
            "ma5": round(ma5, 2),
            "ma10": round(ma10, 2),
            "ma20": round(ma20, 2),
            "ma60": round(ma60, 2),
            "bias_ma20_pct": pct_change(now, ma20),
            "bias_ma60_pct": pct_change(now, ma60),
            "alignment": ma_alignment(ma5, ma10, ma20, ma60),
        },
        "macd": macd,
        "rsi14": rsi14,
        "rsi_state": rsi_label(rsi14),
        "boll": boll,
        "flat_days_in_last_10": flat_days_10,
        "recent_7_closes": [
            {"date": ts_to_date(p["timestamp"]), "o": p["open"], "c": p["close"], "h": p["high"], "l": p["low"]}
            for p in pts[-7:]
        ],
    }


def main():
    raw = json.loads(RAW_PATH.read_text(encoding="utf-8"))
    broad = analyze_broad(raw)
    items = [analyze_item(it) for it in raw["items"]]

    # 校验全部数字无 NaN/None 核心字段
    for it in items:
        assert it["close_buff"] > 0
        assert it["ma"]["ma20"] is not None
        assert it["macd"] is not None
        assert it["rsi14"] is not None
        assert it["boll"] is not None

    # 计算相对大盘超额收益（近 7D / 14D）
    for it in items:
        it["alpha_vs_broad_7d_pct"] = round(it["returns_pct"]["7d"] - broad["chg_7d_pct"], 2)
        it["alpha_vs_broad_14d_pct"] = round(it["returns_pct"]["14d"] - broad["chg_14d_pct"], 2)

    out = {
        "collected_at": raw["collected_at"],
        "broad": broad,
        "items": items,
    }
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=== CS2 大盘核验 ===")
    print(f"指数: {broad['index_now']} (更新时间: {broad['update_time_cn']}), 较昨日: {broad['diff_yesterday']} ({broad['diff_yesterday_ratio_pct']}%)")
    print(f"3D: {broad['chg_3d_pct']}% | 7D: {broad['chg_7d_pct']}% | 14D: {broad['chg_14d_pct']}% | 19D: {broad['chg_19d_pct']}%")
    print(f"MA5={broad['ma5']} MA10={broad['ma10']} MA20={broad['ma20']} | 20D高低: {broad['low_20d']}~{broad['high_20d']} (距高点 {broad['drawdown_from_20d_high_pct']}%)")
    print(f"24H分时: {broad['intraday_24h']['low']}({broad['intraday_24h']['low_time_cn']}) -> {broad['index_now']} (+{broad['intraday_24h']['rebound_from_intraday_low_pct']}%)")
    print(f"RSI(14,基于20日): {broad['rsi14_approx']}")
    print()

    header = f"{'名称':<26} {'BUFF价':>7} {'悠悠价':>7} {'参考偏离':>8} {'7D%':>6} {'30D%':>6} {'60D回撤':>7} {'MA20乖离':>8} {'RSI14':>5} {'BOLL带宽/%B':>12} {'BUFF/总在售':>11} {'MACD状态'}"
    print(header)
    print("-" * len(header) + "-" * 18)
    for it in items:
        p = it["platforms"]
        ref_s = f"{it['vs_note_pct']:+.1f}%" if it["vs_note_pct"] is not None else "-"
        print(
            f"{it['label']:<22} {p['buff_sell']:>7.2f} {p['youpin_sell']:>7.2f} {ref_s:>8} "
            f"{it['returns_pct']['7d']:>+6.1f} {it['returns_pct']['30d']:>+6.1f} {it['range']['drawdown_60d_pct']:>+7.1f} "
            f"{it['ma']['bias_ma20_pct']:>+7.1f}% {it['rsi14']:>5.1f} "
            f"{it['boll']['bandwidth_pct']:>5.1f}%/{it['boll']['pct_b']:>4.0f}% "
            f"{p['buff_sell_cnt']:>4}/{it['total_cn_sell_cnt']:<5} {it['macd']['cross_state']}({it['macd']['hist']:+.2f})"
        )


if __name__ == "__main__":
    main()
