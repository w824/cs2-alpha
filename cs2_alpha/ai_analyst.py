"""CS2 饰品多维 AI 深度研判模块（支持 OpenAI 兼容 / Gemini / 本地 Ollama 与零 Key 离线规则引擎）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from dotenv import dotenv_values, set_key

from cs2_alpha.data.db import BASE_DIR, TZ_CN, Database
from cs2_alpha.strategy.scoring_core import ENTRY_TRAP_CODES

AI_TIMEOUT_SEC: float = 45.0
AGY_CLI_TIMEOUT_SEC: float = 90.0

AI_PROVIDER_PRESETS: Dict[str, Dict[str, Any]] = {
    "agy_cli": {
        "label": "Antigravity CLI (本机 agy · 免Key)",
        "base_url": "",
        "model": "gemini-4-hydrogen-medium",
        "protocol": "agy_cli",
        "requires_key": False,
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "protocol": "openai",
        "requires_key": True,
    },
    "qwen": {
        "label": "通义千问 (DashScope)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "protocol": "openai",
        "requires_key": True,
    },
    "siliconflow": {
        "label": "硅基流动 (SiliconFlow)",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "deepseek-ai/DeepSeek-V3",
        "protocol": "openai",
        "requires_key": True,
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-flash",
        "protocol": "gemini",
        "requires_key": True,
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "protocol": "openai",
        "requires_key": True,
    },
    "ollama": {
        "label": "本地 Ollama (免Key)",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:14b",
        "protocol": "openai",
        "requires_key": False,
    },
    "custom": {
        "label": "自定义 OpenAI 兼容接口",
        "base_url": "",
        "model": "",
        "protocol": "openai",
        "requires_key": True,
    },
}

_DOMESTIC_AI_HOSTS: Tuple[str, ...] = (
    "api.deepseek.com",
    "dashscope.aliyuncs.com",
    "api.siliconflow.cn",
    "127.0.0.1",
    "localhost",
    "::1",
)

_ALLOWED_ACTION_BIAS = {"bullish", "wait", "bearish", "neutral"}


def _is_root_env(ep: Path) -> bool:
    try:
        return ep.resolve() == (BASE_DIR / ".env").resolve()
    except OSError:
        return False


def get_ai_api_key(env_path: Optional[Path | str] = None) -> str:
    """读取本地 .env 或环境变量中的 AI_API_KEY（测试传入临时 env_path 时严格隔离）。"""
    ep = Path(env_path) if env_path is not None else (BASE_DIR / ".env")
    if ep.exists():
        vals = dotenv_values(ep)
        val = str(vals.get("AI_API_KEY") or "").strip()
        if val:
            return val
    if env_path is None or _is_root_env(ep):
        return str(os.getenv("AI_API_KEY") or "").strip()
    return ""


def has_ai_api_key(env_path: Optional[Path | str] = None) -> bool:
    return bool(get_ai_api_key(env_path))


def mask_ai_api_key(raw_key: str) -> str:
    k = str(raw_key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}****{k[-4:]}"


def masked_ai_api_key(env_path: Optional[Path | str] = None) -> str:
    return mask_ai_api_key(get_ai_api_key(env_path))


def save_ai_api_key_to_env(env_path: Optional[Path | str], api_key: str) -> str:
    """安全保存 AI_API_KEY 至指定 .env 文件，返回脱敏掩码。"""
    ep = Path(env_path) if env_path is not None else (BASE_DIR / ".env")
    clean = str(api_key or "").strip()
    ep.parent.mkdir(parents=True, exist_ok=True)
    if not ep.exists():
        ep.write_text("", encoding="utf-8")
    set_key(str(ep), "AI_API_KEY", clean)
    if _is_root_env(ep):
        os.environ["AI_API_KEY"] = clean
    return mask_ai_api_key(clean)


def clear_ai_api_key_in_env(env_path: Optional[Path | str]) -> None:
    """清除指定 .env 文件中的 AI_API_KEY。"""
    ep = Path(env_path) if env_path is not None else (BASE_DIR / ".env")
    if ep.exists():
        set_key(str(ep), "AI_API_KEY", "")
    if _is_root_env(ep):
        os.environ.pop("AI_API_KEY", None)


def sanitize_ai_text(text: Any, api_key: str = "") -> str:
    """脱敏文本中可能残留的 AI_API_KEY。"""
    msg = str(text or "")
    k = str(api_key or "").strip()
    if k and len(k) >= 4 and k in msg:
        msg = msg.replace(k, mask_ai_api_key(k) or "****")
    return msg


def _resolve_ai_proxies(base_url: str, proxy_url: str = "") -> Optional[Dict[str, Optional[str]]]:
    """国内模型端点与本地 Ollama 绕过代理直连；海外端点按配置使用本地代理。"""
    host = ""
    try:
        host = (urlparse(str(base_url or "")).hostname or "").strip().lower()
    except Exception:
        host = ""

    if host:
        for dh in _DOMESTIC_AI_HOSTS:
            if host == dh or host.endswith("." + dh):
                return {"http": None, "https": None}

    p = str(proxy_url or "").strip()
    if p and p.lower() != "none":
        return {"http": p, "https": p}
    return None


def _f(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    try:
        num = float(val)
        return num if num == num else default
    except (TypeError, ValueError):
        return default


def build_item_ai_context(
    db: Database,
    detail: Dict[str, Any],
    analysis: Dict[str, Any],
    *,
    external_intel: str = "",
) -> Dict[str, Any]:
    """聚合大盘、近 15 根日K、技术指标、CRO 陷阱、盘口快照趋势、筹码博弈定性及同款持仓信息。"""
    mhn = str(detail.get("market_hash_name") or "")
    style = str(detail.get("special_style") or "").strip()
    broad = analysis.get("broad") or detail.get("broad") or {}

    kline_pts = list(detail.get("kline") or [])
    if not kline_pts:
        for plat in ("YOUPIN", "BUFF", "ALL"):
            kl = db.get_kline(mhn, platform=plat, granularity="day", special_style=style)
            if kl and kl.get("points"):
                kline_pts = list(kl["points"])
                break

    recent_bars: List[Dict[str, Any]] = []
    tail_pts = kline_pts[-16:]
    for idx, bar in enumerate(tail_pts):
        o = _f(bar.get("open"), 0.0) or 0.0
        c = _f(bar.get("close"), 0.0) or 0.0
        hi = _f(bar.get("high"), 0.0) or 0.0
        lo = _f(bar.get("low"), 0.0) or 0.0
        ts_val = int(_f(bar.get("timestamp"), 0.0) or 0)
        if ts_val > 10**11:
            ts_val //= 1000
        if idx == 0 and len(tail_pts) == 16:
            continue
        prev_c = _f(tail_pts[idx - 1].get("close"), 0.0) if idx > 0 else None
        chg_pct = round((c - prev_c) / prev_c * 100.0, 2) if (prev_c and prev_c > 0 and c > 0) else None
        rng = max(hi - lo, 1e-6)
        upper_pct = round(max(0.0, hi - max(o, c)) / rng * 100.0, 1) if hi > lo else 0.0
        lower_pct = round(max(0.0, min(o, c) - lo) / rng * 100.0, 1) if hi > lo else 0.0
        recent_bars.append(
            {
                "date": datetime.fromtimestamp(ts_val, tz=TZ_CN).strftime("%m-%d") if ts_val > 0 else "--",
                "open": round(o, 2),
                "high": round(hi, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "chg_pct": chg_pct,
                "upper_shadow_pct": upper_pct,
                "lower_shadow_pct": lower_pct,
            }
        )

    raw_snaps = db.get_price_snapshots(mhn, limit=6, special_style=style)
    snap_trend = [
        {
            "time": datetime.fromtimestamp(int(s["captured_at"]), tz=TZ_CN).strftime("%m-%d %H:%M")
            if s.get("captured_at")
            else "--",
            "youpin_sell": s.get("youpin_sell"),
            "youpin_sell_cnt": s.get("youpin_sell_cnt"),
            "youpin_bid": s.get("youpin_bid"),
            "youpin_bid_cnt": s.get("youpin_bid_cnt"),
        }
        for s in reversed(raw_snaps)
    ]

    # 关联同款持仓（哪怕当前查看的是观察池条目，也能提醒玩家不要在同款锁仓期盲目加仓）
    linked_holding: Optional[Dict[str, Any]] = None
    if detail.get("pool") == "holding" and isinstance(detail.get("holding"), dict):
        linked_holding = dict(detail["holding"])
    else:
        for h in analysis.get("holdings") or []:
            if str(h.get("market_hash_name") or "") == mhn and str(h.get("special_style") or "").strip() == style:
                if isinstance(h.get("holding"), dict):
                    linked_holding = dict(h["holding"])
                break

    if linked_holding and linked_holding.get("unlock_ts"):
        try:
            linked_holding["unlock_time_cn"] = datetime.fromtimestamp(
                int(linked_holding["unlock_ts"]), tz=TZ_CN
            ).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass

    return {
        "item_id": detail.get("id"),
        "pool": detail.get("pool"),
        "label_cn": detail.get("label_cn") or mhn,
        "market_hash_name": mhn,
        "special_style": style,
        "current_price": detail.get("current_price"),
        "total_score": detail.get("total_score"),
        "raw_score": detail.get("raw_score"),
        "signal_tier": detail.get("signal_tier"),
        "signal_label": detail.get("signal_label"),
        "action_status": detail.get("action_status"),
        "dist_to_buy_high_pct": detail.get("dist_to_buy_high_pct"),
        "levels": detail.get("levels") or {},
        "dimensions": detail.get("dimensions") or {},
        "indicators": detail.get("indicators_summary") or {},
        "risk_veto": detail.get("risk_veto") or {},
        "market_snapshot": detail.get("market_snapshot") or {},
        "snapshot_delta": detail.get("snapshot_delta") or {},
        "snapshot_dynamics": detail.get("snapshot_dynamics") or {},
        "chip_behavior": detail.get("chip_behavior") or {},
        "external_intel": str(external_intel or "").strip()[:300],
        "snapshot_trend": snap_trend,
        "prob_cone": detail.get("prob_cone") or {},
        "backtest_t7": detail.get("backtest_t7") or {},
        "broad": {
            "regime_cn": broad.get("regime_cn"),
            "index_now": broad.get("index_now"),
            "diff_yesterday_ratio_pct": broad.get("diff_yesterday_ratio_pct"),
            "ma5": broad.get("ma5"),
            "ma10": broad.get("ma10"),
            "ma20": broad.get("ma20"),
            "rsi14": broad.get("rsi14"),
        },
        "recent_bars": recent_bars,
        "linked_holding": linked_holding,
    }


def build_ai_prompts(ctx: Dict[str, Any]) -> Tuple[str, str]:
    """生成可直接发给大模型或一键复制投喂外部 AI 的系统提示词与实盘数据提示词。"""
    ext_intel = str(ctx.get("external_intel") or "").strip()
    intel_schema_line = (
        '  "intel_crosscheck": "用盘口/K线/同组硬数据核验盘外情报真伪（1~2句，≤80字）",\n'
        if ext_intel
        else ""
    )
    system_prompt = (
        "你是拥有 8 年实战经验的 CS2 饰品量化投研总监兼风控官。"
        "你深知 CS2 饰品存在 T+7（Steam 第8天冷却解锁）锁仓风险、悠悠有品约 2% 卖出费率以及流动性退潮风险。"
        "你的职责是从真实 K 线形态、大盘共振、筹码供需变化、扣费净盈亏比、T+7 历史回测、庄家出货可行性与散户情绪角度，"
        "刺穿滞后指标带来的『高分假低吸/接飞刀陷阱』，同时避免把一轮中途的散户砸盘/洗盘误判为庄家跑路。\n"
        "请严格返回合法 JSON 对象（不要输出额外 Markdown 标题），各字段务必言简意赅、不重复复述：\n"
        "{\n"
        '  "verdict_tag": "一句话鲜明定性（6~14字，例如：急跌光脚阴·暂缓接刀）",\n'
        '  "action_bias": "bullish | wait | bearish | neutral 之一",\n'
        '  "confidence": 0到100整数,\n'
        '  "summary": "1~2句核心研判总结（先讲结论与主要矛盾，≤70字）",\n'
        '  "maker_perspective": "庄家视角推演（1~2句，≤60字，判断成本/高度够不够出货及洗盘/派发意图）",\n'
        '  "retail_perspective": "散户视角推演（1~2句，≤60字，判断获利盘/恐慌盘抛压与自然承接意愿）",\n'
        f"{intel_schema_line}"
        '  "kline_diagnosis": "K线形态与均线/MACD/RSI量价诊断（1~2句，≤75字）",\n'
        '  "supply_demand_diagnosis": "大盘共振与悠悠在售/求购筹码变化诊断（1~2句，≤75字）",\n'
        '  "trap_or_risk_points": ["具体风险点1", "具体风险点2", "具体风险点3"],\n'
        '  "execution_plan": "具体的分档挂单价位/仓位/观察执行方案（1~2句）",\n'
        '  "wait_for_conditions": ["右侧企稳放行条件1", "条件2"],\n'
        '  "holding_advice": "针对玩家已有同款持仓的应对建议（若无持仓写空仓建仓纪律，1~2句）"\n'
        "}"
    )

    lines: List[str] = [
        f"请深度研判 CS2 饰品：**{ctx.get('label_cn')}** ({ctx.get('market_hash_name')})",
        f"- 当前所在池：{ctx.get('pool')} ｜ 主口径现价：¥{ctx.get('current_price')} ｜ 量化评分：{ctx.get('total_score')}/100（原分 {ctx.get('raw_score')}）",
        f"- 当前量化状态：{ctx.get('signal_label')} / {ctx.get('action_status')}（距低吸上沿：{ctx.get('dist_to_buy_high_pct')}%）",
    ]

    b = ctx.get("broad") or {}
    lines.append(
        f"- CS2 大盘环境：{b.get('regime_cn')} ｜ 指数 {b.get('index_now')}（较昨日 {b.get('diff_yesterday_ratio_pct')}%）｜ MA5={b.get('ma5')} / MA10={b.get('ma10')} / MA20={b.get('ma20')} ｜ RSI14={b.get('rsi14')}"
    )

    lvl = ctx.get("levels") or {}
    lines.append(
        f"- 量化点位：低吸区 ¥{lvl.get('buy_low')}~¥{lvl.get('buy_high')} ｜ T1 ¥{lvl.get('t1_price')}（低吸净+{lvl.get('t1_net_pct')}% / 现价净+{lvl.get('t1_from_spot_net_pct')}%）"
        f"｜ 止损 ¥{lvl.get('stop_loss')} ｜ 盈亏比(低吸/现价)={lvl.get('net_rr_ratio')} / {lvl.get('spot_net_rr_ratio')}"
    )

    ind = ctx.get("indicators") or {}
    ma = ind.get("ma") or {}
    macd = ind.get("macd") or {}
    boll = ind.get("boll") or {}
    piv = ind.get("pivots") or {}
    lines.append(
        f"- 技术指标：MA5={ma.get('ma5')} MA10={ma.get('ma10')} MA20={ma.get('ma20')} ({ind.get('ma_alignment')}) ｜ "
        f"RSI14={ind.get('rsi14')} ｜ MACD hist={macd.get('hist')}(prev={macd.get('prev_hist')}, {macd.get('momentum')}) ｜ "
        f"BOLL带宽={boll.get('bandwidth_pct')}% ｜ 近14D={piv.get('ret_14d_pct')}% 近30D={piv.get('ret_30d_pct')}%"
    )

    bt = ctx.get("backtest_t7") or {}
    cone = ctx.get("prob_cone") or {}
    lines.append(
        f"- 概率与回测：T+7 回测 {bt.get('trades_count', 0)} 笔，胜率 {bt.get('win_rate_pct')}%，均收益 {bt.get('avg_net_return_pct')}%，"
        f"最坏MAE {bt.get('worst_t7_mae_pct')}% ｜ 14D锥Day+7净盈概率={cone.get('prob_t7_net_profit_pct')}%"
    )

    rv = ctx.get("risk_veto") or {}
    lines.append(f"- CRO风控裁决：{rv.get('verdict')}")
    if rv.get("warnings"):
        lines.append("- 风控警示：" + "；".join(str(w) for w in rv["warnings"]))

    if ctx.get("linked_holding"):
        lh = ctx["linked_holding"]
        lines.append(
            f"- 玩家当前同款持仓：持有 {lh.get('quantity')} 件，加权成本 ¥{lh.get('cost_price')}，保本 ¥{lh.get('breakeven_price')}，"
            f"当前扣费净浮盈 {lh.get('net_pnl_pct')}%，状态={lh.get('holding_action_label')}，解锁={lh.get('unlock_time_cn') or '--'}"
        )

    cb = ctx.get("chip_behavior") or {}
    if cb.get("available"):
        anc = cb.get("historical_anchor") or {}
        lines.append(
            f"- 筹码博弈定性：{cb.get('behavior_label')}（出货可行性={cb.get('maker_exit_label')}，自然承接={cb.get('support_absorption_label')}，"
            f"置信度={cb.get('confidence')}%）｜ 波段涨幅 +{anc.get('wave_gain_pct')}%（{anc.get('rally_waves_count')}轮台阶），"
            f"1年分位 {anc.get('pos_1y_pct')}%（距1年高点 {anc.get('drawdown_from_1y_high_pct')}%）"
        )
        dyn = ctx.get("snapshot_dynamics") or {}
        w6 = dyn.get("short_6h") or {}
        w24 = dyn.get("day_24h") or {}
        w7d = dyn.get("swing_7d") or {}
        lines.append(
            f"- 多窗筹码动态：6h(在售{w6.get('sell_cnt_pct')}%/求购{w6.get('bid_cnt_pct')}%) ｜ "
            f"24h(在售{w24.get('sell_cnt_pct')}%/求购{w24.get('bid_cnt_pct')}%) ｜ "
            f"7d(在售{w7d.get('sell_cnt_pct')}%/求购{w7d.get('bid_cnt_pct')}%) ｜ 跨平台共振抛压={dyn.get('cross_platform_dump')}"
        )
        gr = cb.get("group_resonance") or {}
        evs = cb.get("nearby_events") or []
        ev_txt = "、".join(f"{e.get('event_date','')}{e.get('title','')}" for e in evs[:2]) or "近期无重大日历事件"
        lines.append(
            f"- 同组共振与近期事件：同组下跌占比 {gr.get('group_down_pct', 0)}%（{gr.get('group_down_count', 0)}/{gr.get('group_total', 0)}），"
            f"全池下跌 {gr.get('pool_down_pct', 0)}% ｜ 事件={ev_txt}"
        )

    if ext_intel:
        lines.append(f"- 用户补充盘外情报/传闻：{ext_intel}")

    lines.append("- 近 15 根日 K 线（时间 / 开-高-低-收 / 涨跌幅 / 上下影占比）：")
    for bar in ctx.get("recent_bars") or []:
        lines.append(
            f"  {bar['date']}: O={bar['open']} H={bar['high']} L={bar['low']} C={bar['close']} "
            f"({bar['chg_pct'] if bar['chg_pct'] is not None else '--'}%, 上影{bar['upper_shadow_pct']}%, 下影{bar['lower_shadow_pct']}%)"
        )

    lines.append("- 近期盘口快照（时间 / 悠悠在售价 / 在售量 / 求购价 / 求购单数）：")
    for sn in ctx.get("snapshot_trend") or []:
        lines.append(
            f"  {sn['time']}: 售¥{sn['youpin_sell']} ({sn['youpin_sell_cnt']}件) / 求¥{sn['youpin_bid']} ({sn['youpin_bid_cnt']}单)"
        )

    user_prompt = "\n".join(lines)
    return system_prompt, user_prompt


def build_local_offline_review(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """无需外部 AI API Key 的本地多维投研诊断，可直接展示并给出右侧企稳剧本。"""
    rv = ctx.get("risk_veto") or {}
    rules = rv.get("rules_hit") or []
    hit_codes = {r.get("code") for r in rules}
    trap_hits = [r for r in rules if r.get("code") in ENTRY_TRAP_CODES]
    warnings = list(rv.get("warnings") or [])

    cp = _f(ctx.get("current_price"), 0.0) or 0.0
    lvl = ctx.get("levels") or {}
    buy_low = _f(lvl.get("buy_low"), 0.0) or 0.0
    buy_high = _f(lvl.get("buy_high"), 0.0) or 0.0
    t1 = _f(lvl.get("t1_price"), 0.0) or 0.0
    sl = _f(lvl.get("stop_loss"), 0.0) or 0.0
    net_rr = _f(lvl.get("net_rr_ratio"))
    spot_rr = _f(lvl.get("spot_net_rr_ratio"))

    ind = ctx.get("indicators") or {}
    ma = ind.get("ma") or {}
    ma5 = _f(ma.get("ma5"), 0.0) or 0.0
    ma20 = _f(ma.get("ma20"), 0.0) or 0.0
    macd = ind.get("macd") or {}
    piv = ind.get("pivots") or {}
    ret_1d = _f(piv.get("ret_1d_pct"), 0.0) or 0.0
    ret_30d = _f(piv.get("ret_30d_pct"), 0.0) or 0.0

    bars = ctx.get("recent_bars") or []
    last_bar = bars[-1] if bars else {}
    snaps = ctx.get("snapshot_trend") or []
    snap_msg = "暂无足够盘口连续快照。"
    if len(snaps) >= 2:
        s0, s1 = snaps[0], snaps[-1]
        d_sell = (s1.get("youpin_sell_cnt") or 0) - (s0.get("youpin_sell_cnt") or 0)
        d_bid = (s1.get("youpin_bid_cnt") or 0) - (s0.get("youpin_bid_cnt") or 0)
        snap_msg = f"近期快照区间悠悠在售量变化 {d_sell:+d} 件，求购单数变化 {d_bid:+d} 单。"

    b = ctx.get("broad") or {}
    broad_msg = (
        f"CS2 大盘当前处于「{b.get('regime_cn') or '未知'}」（指数 {b.get('index_now') or '--'}，"
        f"日变化 {b.get('diff_yesterday_ratio_pct') or '--'}%）。"
    )

    risk_points: List[str] = [f"{r['title']}：{r['detail']}" for r in rules]
    for w in warnings[:4]:
        if w not in risk_points:
            risk_points.append(str(w))

    bt = ctx.get("backtest_t7") or {}
    bt_cnt = int(bt.get("trades_count") or 0)
    bt_wr = _f(bt.get("win_rate_pct"))
    if bt_cnt >= 5 and bt_wr is not None and bt_wr < 45.0:
        risk_points.append(f"T+7 历史回测 {bt_cnt} 笔胜率仅 {bt_wr:.1f}%，买入后 7 天内承压概率偏高。")

    if spot_rr is not None and spot_rr < 0.6:
        risk_points.append(f"现价扣费净盈亏比仅 {spot_rr:.2f}（< 0.6），当前直接挂扫货单性价比偏低。")

    lh = ctx.get("linked_holding")
    if trap_hits:
        verdict_tag = "急跌/异动未稳·防接飞刀"
        action_bias = "wait"
        confidence = 78
        summary = (
            f"虽均线长周期仍偏多，但短期已触发「{trap_hits[0]['title']}」，"
            "属于典型的“指标滞后高分 + 实盘无承接急跌”形态。在 T+7 锁仓规则下切忌第一天伸手接飞刀。"
        )
        fish_low = round(max(sl * 1.03, buy_low), 2) if buy_low > 0 else cp
        fish_mid = round((buy_low + buy_high) * 0.5, 2) if (buy_low > 0 and buy_high > 0) else cp
        execution_plan = (
            f"当前暂不追入或急补；若后续企稳，仅建议在低吸区中下沿挂钓鱼求购（参考 ¥{fish_low:.2f} ~ ¥{fish_mid:.2f}），"
            f"跌破结构止损 ¥{sl:.2f} 则彻底放弃等待。"
        )
        wait_conditions = [
            f"日K连续 1~2 天不再创新低，收出缩量十字星/长下影企稳阳线并守住 MA20 (¥{ma20:.2f})",
            "大盘不再加速跌破均线，且悠悠求购单数停止撤单、重新拐头回升",
            "挂单锚定低吸区间中下沿，避免在刚破 MA5 时市价吃单",
        ]
    elif hit_codes:
        verdict_tag = "风控拦截·观望等确认"
        action_bias = "bearish" if ("low_supply_manipulation" in hit_codes and "thin_bid_or_wide_spread" in hit_codes) else "wait"
        confidence = 74
        summary = f"CRO 风控已命中 {len(rules)} 项限制条件，当前不宜按普通低吸信号重仓追入，需等风险因子消退或挂低位防御单。"
        execution_plan = f"建议保留观察；若要博弈反弹，严格控制轻量试探仓位并挂在 ¥{buy_low:.2f}~¥{buy_high:.2f}，止损 ¥{sl:.2f}。"
        wait_conditions = [
            "CRO 一票否决触发项解除且买卖价差收窄",
            "现价扣费净盈亏比恢复至 >= 0.8 且大盘企稳",
        ]
    elif net_rr is not None and net_rr >= 1.0 and buy_high > 0 and cp <= buy_high * 1.01 and ret_1d > -3.0:
        verdict_tag = "企稳入区·可分批挂单"
        action_bias = "bullish"
        confidence = 76
        summary = (
            f"未触发接飞刀或控盘否决，且现价 ¥{cp:.2f} 位于低吸区间（¥{buy_low:.2f}~¥{buy_high:.2f}）附近，"
            f"低吸盈亏比 {net_rr:.2f}，具备分批挂求购博弈 T1(¥{t1:.2f}) 的盈亏优势。"
        )
        execution_plan = f"建议分 2 批在 ¥{buy_low:.2f} 和 ¥{buy_high:.2f} 挂求购吸筹，T+7 解锁后围绕 ¥{t1:.2f} 落袋一半。"
        wait_conditions = [f"若跌破 MA20 (¥{ma20:.2f}) 且放量阴跌则暂停第二批补单"]
    else:
        verdict_tag = "中性偏稳·等更好折扣"
        action_bias = "neutral"
        confidence = 65
        summary = "当前无明显接飞刀破位风险，但现价折扣与波段盈亏比尚未到达理想击球区，耐心挂低吸单比直接追买更安全。"
        execution_plan = f"可在低吸区间 ¥{buy_low:.2f}~¥{buy_high:.2f} 挂条件求购单，触发 T1 参考 ¥{t1:.2f}。"
        wait_conditions = [f"回踩进入 ¥{buy_high:.2f} 以下区间或大盘强势放量转强"]

    if lh:
        lh_state = str(lh.get("holding_state") or "")
        lh_pnl = _f(lh.get("net_pnl_pct"), 0.0) or 0.0
        lh_unlock = lh.get("unlock_time_cn") or "--"
        if lh_state == "locked_hold":
            holding_advice = (
                f"你当前已持有 {lh.get('quantity')} 件（成本 ¥{lh.get('cost_price')}，浮盈 {lh_pnl:+.2f}%），"
                f"将于 {lh_unlock} 解锁。{'当前处于急跌/承压阶段，切忌在第一天下跌时急着补仓摊薄成本，否则新老仓位一起被锁 7 天；先等企稳后再评估。' if (trap_hits or lh_pnl < -2.0) else '锁仓期按兵不动，耐心等解锁后看 MA5 与 T1 执行分批止盈。'}"
            )
        else:
            holding_advice = (
                f"你当前已持有 {lh.get('quantity')} 件（浮盈 {lh_pnl:+.2f}%，状态：{lh.get('holding_action_label')}）。"
                f"{lh.get('sell_plan_summary') or lh.get('holding_advice') or ''}"
            )
    else:
        holding_advice = "当前未持有该款饰品；建议严格按右侧企稳条件 + 分批挂求购进场，建仓前预留 T+7 波动缓冲。"

    kline_diag = (
        f"最新日K {last_bar.get('date', '--')} 涨跌 {ret_1d:+.2f}%（下影占比 {last_bar.get('lower_shadow_pct', '--')}%，"
        f"上影占比 {last_bar.get('upper_shadow_pct', '--')}%），30日涨幅 {ret_30d:+.1f}%；"
        f"现价 ¥{cp:.2f} vs MA5(¥{ma5:.2f}) / MA20(¥{ma20:.2f})，MACD 柱体 {macd.get('hist')}（前值 {macd.get('prev_hist')}）。"
    )

    cb = ctx.get("chip_behavior") or {}
    cb_code = str(cb.get("behavior_code") or "")
    anc = cb.get("historical_anchor") or {}
    gr = cb.get("group_resonance") or {}
    wave_g = anc.get("wave_gain_pct")
    pos_1y = anc.get("pos_1y_pct")
    exit_lbl = cb.get("maker_exit_label") or "低"
    abs_lbl = cb.get("support_absorption_label") or "待确认"

    if cb_code == "suspected_distribution":
        maker_perspective = (
            f"出货可行性【{exit_lbl}】：波段累计 +{wave_g}% 且处 1 年 {pos_1y}% 分位，主力具备派发条件，高位放量/长上影需防借反抽出货。"
        )
        retail_perspective = "高位追涨接盘意愿衰减，求购承接不足且抛压向多平台扩散，散户易在破位后被动接最后一棒。"
    elif cb_code == "retail_dump":
        maker_perspective = (
            f"出货可行性【{exit_lbl}】：本轮仅 +{wave_g}%（1年分位 {pos_1y}%），高度与盘口容量不够大资金全身而退，更偏借砸盘洗出浮筹。"
        )
        retail_perspective = f"短线获利盘与恐慌散户集中挂售、求购撤单，自然承接处于「{abs_lbl}」，需等次日买单回流。"
    elif cb_code == "healthy_washout":
        maker_perspective = (
            f"出货可行性【{exit_lbl}】：未现连续派发证据，回踩均线属中途车重洗盘，资金更倾向稳住支撑后再开空间。"
        )
        retail_perspective = f"浮筹分歧换手但底部承接有效（{abs_lbl}），场内低吸买盘在支撑位附近主动承接。"
    elif cb_code == "stair_rally":
        maker_perspective = f"多头台阶推进中（1年分位 {pos_1y}%，出货可行性【{exit_lbl}】），仍处良性推升阶段，需靠持续赚钱效应吸引接力。"
        retail_perspective = "持筹心态稳健、求购跟进顺畅，但现价溢价升高后直接追高容错率下降。"
    elif cb_code == "weak_bleeding":
        maker_perspective = "空头格局下主力无护盘意愿，缺乏主动做多信号，不急于在左侧接飞刀。"
        retail_perspective = f"求购退潮且抛压持续压低重心（{abs_lbl}），套牢盘与观望情绪占主导。"
    else:
        maker_perspective = f"处 1 年 {pos_1y}% 分位整固蓄势（出货可行性【{exit_lbl}】），资金更偏低位沉淀筹码而非派发。"
        retail_perspective = f"交投相对平静、分歧有限（{abs_lbl}），缺乏爆量催化前散户跟风度一般。"

    ext_intel = str(ctx.get("external_intel") or "").strip()
    out_obj: Dict[str, Any] = {
        "verdict_tag": verdict_tag,
        "action_bias": action_bias,
        "confidence": confidence,
        "summary": summary,
        "maker_perspective": maker_perspective,
        "retail_perspective": retail_perspective,
        "kline_diagnosis": kline_diag,
        "supply_demand_diagnosis": f"{broad_msg} {snap_msg}",
        "trap_or_risk_points": risk_points[:5] if risk_points else ["暂无显著结构风险，仍需防范 T+7 流动性波动。"],
        "execution_plan": execution_plan,
        "wait_for_conditions": wait_conditions,
        "holding_advice": holding_advice,
    }
    if ext_intel:
        sys_txt = "同组/大盘共振同步偏弱" if gr.get("is_systemic_pullback") else "属个品独立波动"
        out_obj["intel_crosscheck"] = (
            f"结合情报「{ext_intel[:45]}」核验：当前{sys_txt}，盘面定性为「{cb.get('behavior_label') or verdict_tag}」"
            f"（出货可行性={exit_lbl}，承接={abs_lbl}），建议以盘口求购回流与 MA20 守稳为准。"
        )
    return out_obj


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    text = str(raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    else:
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace >= 0 and last_brace > first_brace:
            text = text[first_brace : last_brace + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _normalize_llm_review(parsed: Optional[Dict[str, Any]], raw_text: str, fallback: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(parsed, dict):
        clean_raw = str(raw_text or "").strip()[:800]
        out = dict(fallback)
        if clean_raw:
            out["summary"] = clean_raw
        return out

    bias = str(parsed.get("action_bias") or fallback.get("action_bias") or "wait").strip().lower()
    if bias not in _ALLOWED_ACTION_BIAS:
        bias = "wait"
    try:
        conf = max(0, min(100, int(float(parsed.get("confidence", fallback.get("confidence", 65))))))
    except (TypeError, ValueError):
        conf = int(fallback.get("confidence", 65))

    def _str_list(v: Any, default_list: List[str]) -> List[str]:
        if isinstance(v, list):
            items = [str(x).strip() for x in v if str(x).strip()]
            if items:
                return items[:6]
        return list(default_list)

    out = {
        "verdict_tag": str(parsed.get("verdict_tag") or fallback["verdict_tag"]).strip()[:40],
        "action_bias": bias,
        "confidence": conf,
        "summary": str(parsed.get("summary") or fallback["summary"]).strip(),
        "maker_perspective": str(parsed.get("maker_perspective") or fallback.get("maker_perspective") or "").strip(),
        "retail_perspective": str(parsed.get("retail_perspective") or fallback.get("retail_perspective") or "").strip(),
        "kline_diagnosis": str(parsed.get("kline_diagnosis") or fallback["kline_diagnosis"]).strip(),
        "supply_demand_diagnosis": str(
            parsed.get("supply_demand_diagnosis") or fallback["supply_demand_diagnosis"]
        ).strip(),
        "trap_or_risk_points": _str_list(parsed.get("trap_or_risk_points"), fallback["trap_or_risk_points"]),
        "execution_plan": str(parsed.get("execution_plan") or fallback["execution_plan"]).strip(),
        "wait_for_conditions": _str_list(parsed.get("wait_for_conditions"), fallback["wait_for_conditions"]),
        "holding_advice": str(parsed.get("holding_advice") or fallback["holding_advice"]).strip(),
    }
    intel_val = str(parsed.get("intel_crosscheck") or fallback.get("intel_crosscheck") or "").strip()
    if intel_val:
        out["intel_crosscheck"] = intel_val
    return out


def _resolve_provider_config(
    provider: str,
    base_url: str,
    model: str,
) -> Tuple[str, str, str, str, bool]:
    prov = str(provider or "deepseek").strip().lower()
    if prov not in AI_PROVIDER_PRESETS:
        prov = "custom"
    preset = AI_PROVIDER_PRESETS[prov]
    eff_url = (str(base_url or "").strip() or str(preset["base_url"])).rstrip("/")
    eff_model = str(model or "").strip() or str(preset["model"])
    protocol = str(preset.get("protocol") or "openai")
    if prov == "custom" and "generativelanguage.googleapis.com" in eff_url.lower():
        protocol = "gemini"
    requires_key = bool(preset.get("requires_key", True))
    return prov, eff_url, eff_model, protocol, requires_key


def _post_llm_raw(
    *,
    protocol: str,
    base_url: str,
    model: str,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
    proxy_url: str = "",
    max_tokens: int = 1400,
    timeout: float = AI_TIMEOUT_SEC,
) -> Tuple[int, str]:
    proxies = _resolve_ai_proxies(base_url, proxy_url=proxy_url)

    if protocol == "gemini":
        endpoint = f"{base_url}/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }
        kwargs: Dict[str, Any] = {"headers": headers, "json": payload, "timeout": timeout}
        if proxies is not None:
            kwargs["proxies"] = proxies
        resp = requests.post(endpoint, **kwargs)
        sc = int(resp.status_code)
        if not (200 <= sc < 300):
            raise RuntimeError(f"HTTP {sc}：{resp.text[:200]}")
        data = resp.json()
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
        return sc, text

    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    kwargs = {"headers": headers, "json": payload, "timeout": timeout}
    if proxies is not None:
        kwargs["proxies"] = proxies
    resp = requests.post(endpoint, **kwargs)
    sc = int(resp.status_code)
    if not (200 <= sc < 300):
        raise RuntimeError(f"HTTP {sc}：{resp.text[:200]}")
    data = resp.json()
    choices = data.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    content = str(msg.get("content") or "").strip()
    return sc, content


def find_agy_cli_executable(override_path: str = "") -> Optional[str]:
    """探测本机安装的 Antigravity CLI (agy / agy.exe) 可执行文件路径。"""
    cand = str(override_path or "").strip()
    if cand and Path(cand).is_file():
        return cand

    for name in ("agy", "agy.exe"):
        found = shutil.which(name)
        if found:
            return found

    local_appdata = os.getenv("LOCALAPPDATA", "").strip()
    search_paths: List[Path] = []
    if local_appdata:
        search_paths.append(Path(local_appdata) / "agy" / "bin" / "agy.exe")
    home = Path.home()
    search_paths.extend(
        [
            home / "AppData" / "Local" / "agy" / "bin" / "agy.exe",
            home / ".local" / "bin" / "agy",
            home / ".local" / "bin" / "agy.exe",
        ]
    )
    for p in search_paths:
        if p.is_file():
            return str(p)
    return None


def _run_agy_cli_raw(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    exe_path: str = "",
    timeout: float = AGY_CLI_TIMEOUT_SEC,
) -> Tuple[int, str]:
    """通过本机 `agy --print=<prompt>` 非交互执行单轮只读研判，返回 (200, stdout)。"""
    exe = find_agy_cli_executable(exe_path)
    if not exe:
        raise RuntimeError("未在本机找到 agy CLI 可执行文件，请确认已安装 Antigravity CLI 并完成登录。")

    combined_prompt = (
        f"{system_prompt.strip()}\n\n"
        "注意：只根据下方提供的完整实盘数据直接回答，不要调用任何工具，也不要读写任何本地文件。\n\n"
        f"{user_prompt.strip()}"
    )
    timeout_sec = max(15, int(round(float(timeout))))
    cmd: List[str] = [
        exe,
        "--disable-slash-commands",
        "--mode",
        "plan",
        "--output-format",
        "text",
        "--print-timeout",
        f"{timeout_sec}s",
    ]
    clean_model = str(model or "").strip()
    if clean_model:
        cmd.extend(["--model", clean_model])
    cmd.append(f"--print={combined_prompt}")

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=float(timeout_sec) + 15.0,
        cwd=tempfile.gettempdir(),
        creationflags=creation_flags,
    )
    stdout_txt = str(res.stdout or "").strip()
    stderr_txt = str(res.stderr or "").strip()
    if res.returncode != 0 or not stdout_txt:
        err_snip = (stderr_txt or stdout_txt or f"exit_code={res.returncode}")[:240]
        raise RuntimeError(f"agy CLI 执行失败（code={res.returncode}）：{err_snip}")
    return 200, stdout_txt


def run_item_ai_review(
    db: Database,
    detail: Dict[str, Any],
    analysis: Dict[str, Any],
    *,
    env_path: Optional[Path | str] = None,
    force_offline: bool = False,
    external_intel: str = "",
) -> Dict[str, Any]:
    """执行单品 AI 深度研判并落库；未配 API Key 或指定 force_offline 时自动使用离线规则深度版。"""
    settings = db.get_settings() or {}
    ctx = build_item_ai_context(db, detail, analysis, external_intel=external_intel)
    sys_prompt, user_prompt = build_ai_prompts(ctx)
    full_prompt = f"[System]\n{sys_prompt}\n\n[User]\n{user_prompt}"
    offline_review = build_local_offline_review(ctx)

    prov, base_url, model, protocol, requires_key = _resolve_provider_config(
        str(settings.get("ai_provider") or "deepseek"),
        str(settings.get("ai_base_url") or ""),
        str(settings.get("ai_model") or ""),
    )
    api_key = get_ai_api_key(env_path)
    proxy_url = str(settings.get("proxy_url") or "")
    now = int(time.time())

    if force_offline or (requires_key and not api_key):
        review_id = db.save_ai_review(
            item_id=int(detail["id"]),
            market_hash_name=str(detail.get("market_hash_name") or ""),
            provider="local_rules",
            model="quant-rules-v5",
            mode="offline_rules",
            verdict_tag=offline_review["verdict_tag"],
            action_bias=offline_review["action_bias"],
            confidence=int(offline_review["confidence"]),
            result_obj=offline_review,
            prompt_text=full_prompt,
            created_at=now,
        )
        return {
            "ok": True,
            "id": review_id,
            "item_id": int(detail["id"]),
            "provider": "local_rules",
            "model": "quant-rules-v5",
            "mode": "offline_rules",
            "needs_api_key": bool(requires_key and not api_key and not force_offline),
            "verdict_tag": offline_review["verdict_tag"],
            "action_bias": offline_review["action_bias"],
            "confidence": int(offline_review["confidence"]),
            "created_at": now,
            "prompt_text": full_prompt,
            "review": offline_review,
        }

    if protocol != "agy_cli" and (not base_url or not model):
        return {
            "ok": False,
            "error": "AI 接口 Base URL 或模型名不能为空，请先在设置面板完善。",
            "mode": "error",
            "prompt_text": full_prompt,
        }

    try:
        if protocol == "agy_cli":
            _sc, raw_reply = _run_agy_cli_raw(
                model=model,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
            )
        else:
            _sc, raw_reply = _post_llm_raw(
                protocol=protocol,
                base_url=base_url,
                model=model,
                api_key=api_key,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                proxy_url=proxy_url,
            )
    except Exception as exc:
        err_msg = sanitize_ai_text(f"AI 接口请求失败：{exc}", api_key)
        return {
            "ok": False,
            "error": err_msg,
            "provider": prov,
            "model": model,
            "mode": "error",
            "prompt_text": full_prompt,
        }

    parsed = _extract_json_object(raw_reply)
    normalized = _normalize_llm_review(parsed, raw_reply, offline_review)
    review_id = db.save_ai_review(
        item_id=int(detail["id"]),
        market_hash_name=str(detail.get("market_hash_name") or ""),
        provider=prov,
        model=model,
        mode="llm",
        verdict_tag=normalized["verdict_tag"],
        action_bias=normalized["action_bias"],
        confidence=int(normalized["confidence"]),
        result_obj=normalized,
        prompt_text=full_prompt,
        created_at=now,
    )
    return {
        "ok": True,
        "id": review_id,
        "item_id": int(detail["id"]),
        "provider": prov,
        "model": model,
        "mode": "llm",
        "needs_api_key": False,
        "verdict_tag": normalized["verdict_tag"],
        "action_bias": normalized["action_bias"],
        "confidence": int(normalized["confidence"]),
        "created_at": now,
        "prompt_text": full_prompt,
        "review": normalized,
    }


def test_ai_connection(
    settings: Dict[str, Any],
    env_path: Optional[Path | str] = None,
    *,
    override_api_key: Optional[str] = None,
    override_provider: Optional[str] = None,
    override_base_url: Optional[str] = None,
    override_model: Optional[str] = None,
) -> Dict[str, Any]:
    """测试当前或待保存的大模型接口连通性（绝不泄露明文 API Key）。"""
    prov, base_url, model, protocol, requires_key = _resolve_provider_config(
        override_provider if override_provider is not None else str(settings.get("ai_provider") or "deepseek"),
        override_base_url if override_base_url is not None else str(settings.get("ai_base_url") or ""),
        override_model if override_model is not None else str(settings.get("ai_model") or ""),
    )
    api_key = str(override_api_key or "").strip() if override_api_key else get_ai_api_key(env_path)
    proxy_url = str(settings.get("proxy_url") or "")

    if requires_key and not api_key:
        return {
            "ok": False,
            "provider": prov,
            "model": model,
            "status_code": None,
            "message": "尚未填写 AI API Key，请先输入密钥（本地 Ollama 无需密钥）。",
        }
    if protocol != "agy_cli" and (not base_url or not model):
        return {
            "ok": False,
            "provider": prov,
            "model": model,
            "status_code": None,
            "message": "Base URL 或模型名不能为空。",
        }

    try:
        if protocol == "agy_cli":
            sc, reply = _run_agy_cli_raw(
                model=model,
                system_prompt="你是接口连通性检测助手，请仅简短回复两个字母 OK，不要调用任何工具。",
                user_prompt="ping",
                timeout=35.0,
            )
        else:
            sc, reply = _post_llm_raw(
                protocol=protocol,
                base_url=base_url,
                model=model,
                api_key=api_key,
                system_prompt="你是接口连通性检测助手，请仅简短回复 OK。",
                user_prompt="ping",
                proxy_url=proxy_url,
                max_tokens=32,
                timeout=15.0,
            )
        return {
            "ok": True,
            "provider": prov,
            "model": model or "agy-default",
            "status_code": sc,
            "message": f"连接成功（{prov} / {model or 'agy-default'}，HTTP {sc}）",
            "reply_preview": sanitize_ai_text(reply[:80], api_key),
        }
    except Exception as exc:
        return {
            "ok": False,
            "provider": prov,
            "model": model,
            "status_code": None,
            "message": sanitize_ai_text(f"连接失败：{exc}", api_key),
        }
