"""CS2 饰品量化分析引擎命令行工具（CLI）。"""

from __future__ import annotations

import argparse
import math
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

from cs2_alpha.data.db import Database
from cs2_alpha.data.resolver import ItemResolver
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTClient, SteamDTQuotaError

def _safe_load_dotenv(dotenv_path: Optional[Path | str] = None, *, override: bool = False) -> None:
    try:
        if dotenv_path is not None:
            load_dotenv(dotenv_path=dotenv_path, override=override)
        else:
            load_dotenv(override=override)
    except OSError:
        pass


_safe_load_dotenv(override=False)

TZ_CN = timezone(timedelta(hours=8))

HORIZON_LABELS = {
    "short": "短线 (7~15天)",
    "swing": "短中波段 (7~30天)",
    "mid": "中线 (1~3个月)",
    "medium": "中线 (1~3个月)",
}


def _configure_utf8_stdio() -> None:
    """兼容 Windows 终端 UTF-8 输出，避免中文或特殊字符触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _fmt_price(val: Any) -> str:
    if val is None:
        return "—"
    try:
        return f"¥{float(val):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(val: Any, signed: bool = True) -> str:
    if val is None:
        return "—"
    try:
        f = float(val)
        return f"{f:+.2f}%" if signed else f"{f:.2f}%"
    except (TypeError, ValueError):
        return "—"


def _fmt_num(val: Any, digits: int = 1) -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_ts(ts: Any) -> str:
    if not ts:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError):
        return "—"


def _init_context(args: argparse.Namespace) -> tuple[Database, SteamDTClient]:
    db_path = getattr(args, "db_path", None)
    env_path = getattr(args, "env_path", None)
    if env_path and Path(env_path).exists():
        _safe_load_dotenv(dotenv_path=Path(env_path), override=False)
    db = Database(db_path=db_path)
    client = SteamDTClient(db, env_path=Path(env_path) if env_path else None)
    return db, client


def _get_skin_metadata_count(db: Database) -> int:
    """统计本地 skin_metadata 表中已缓存的基础枪皮元数据总量。"""
    try:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='skin_metadata'"
            ).fetchone()
            if not row:
                return 0
            cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM skin_metadata").fetchone()
            return int(cnt_row["cnt"]) if cnt_row else 0
    except Exception:
        return 0


def _sanitize_secret_text(text: str, client: SteamDTClient) -> str:
    """确保终端输出与异常提示中绝不出现明文 STEAMDT_API_KEY。"""
    api_key = client.get_api_key()
    if api_key and len(api_key) >= 4 and api_key in text:
        return text.replace(api_key, client.masked_api_key() or "****")
    return text


def _cmd_sync_meta(args: argparse.Namespace) -> int:
    """同步 ByMykel/CSGO-API 全量中文皮肤、稀有度与收藏品/武器箱元数据。"""
    from cs2_alpha.data.csgo_api_metadata import DEFAULT_META_CACHE_PATH, sync_csgo_api_metadata

    db, client = _init_context(args)
    try:
        client.ensure_builtin_catalog()
        force_network = not bool(getattr(args, "offline", False))
        proxy_url = getattr(args, "proxy", None)

        result = sync_csgo_api_metadata(
            db,
            cache_path=DEFAULT_META_CACHE_PATH,
            proxy_url=proxy_url,
            force_network=force_network,
        )

        ok = bool(result.get("ok"))
        raw_source = str(result.get("source") or "offline_empty")
        source_display = "jsdelivr" if raw_source == "jsdelivr_cdn" else raw_source
        synced_count = int(result.get("synced_count") or 0)
        catalog_synced = int(result.get("catalog_count") or 0)
        meta_total = _get_skin_metadata_count(db)
        catalog_total = db.get_catalog_count()
        mode_label = "离线缓存模式 (--offline)" if not force_network else "在线同步模式"

        print(f"=== ByMykel/CSGO-API 元数据同步结果（{mode_label}）===")
        print(
            f"同步状态: {'成功' if ok else '未同步到新数据（已优雅降级）'} | "
            f"数据来源: {source_display} (raw={raw_source})"
        )
        print(f"本次同步基础枪皮: {synced_count} 款 | 本次增强词典变体: {catalog_synced} 条")
        print(f"本地元数据总量: {meta_total} 款 | 本地词典总量: {catalog_total} 条")
        if result.get("cache_path"):
            print(f"缓存路径: {result['cache_path']}")

        errors = result.get("errors") or []
        if errors:
            print("同步提示:")
            for err in errors:
                print(f"  - {_sanitize_secret_text(str(err), client)}")
        return 0
    finally:
        db.close()


def _cmd_ledger(args: argparse.Namespace) -> int:
    """查看平仓复盘账本摘要与历史信号事后验证统计。"""
    from cs2_alpha.strategy.ledger import build_ledger_payload

    db, _ = _init_context(args)
    try:
        evaluate = not bool(getattr(args, "no_eval", False))
        limit = max(1, int(getattr(args, "limit", 10) or 10))
        payload = build_ledger_payload(db, evaluate=evaluate)

        summary = payload.get("summary") or {}
        closed_trades = payload.get("closed_trades") or []
        sig_val = payload.get("signal_validation") or {}

        pf = summary.get("profit_factor")
        sr = summary.get("sharpe_ratio")
        so = summary.get("sortino_ratio")
        pf_str = _fmt_num(pf, 2) if pf is not None else "∞(无亏损)"
        ann_tag = "年化" if summary.get("annualized") else "单笔"

        print("=== CS2 平仓复盘账本与历史信号验证摘要 ===")
        print(
            f"累计平仓: {summary.get('total_trades', 0)} 笔（胜 {summary.get('win_count', 0)} / "
            f"负 {summary.get('loss_count', 0)} | 胜率 {_fmt_num(summary.get('win_rate_pct'), 2)}%） | "
            f"已实现净盈亏: {_fmt_num(summary.get('realized_net_pnl'), 2)} 元"
        )
        print(
            f"风险收益指标: 盈亏比(PF)={pf_str} | {ann_tag}夏普={_fmt_num(sr, 2)} | "
            f"{ann_tag}索提诺={_fmt_num(so, 2)} | 最大回撤={_fmt_num(summary.get('max_drawdown_cny'), 2)} 元 "
            f"({_fmt_pct(summary.get('max_drawdown_pct'))})"
        )

        if closed_trades:
            print(f"\n最近 {min(limit, len(closed_trades))} 笔平仓明细:")
            for tr in closed_trades[:limit]:
                style = f" [{tr['special_style']}]" if tr.get("special_style") else ""
                print(
                    f"  #{tr.get('id')} {tr.get('label_cn', tr.get('market_hash_name'))}{style} ×{tr.get('quantity', 1)} | "
                    f"成本 {_fmt_price(tr.get('cost_price'))} -> 卖出 {_fmt_price(tr.get('sell_price'))} | "
                    f"净盈亏 {_fmt_num(tr.get('net_pnl_total'), 2)} 元 ({_fmt_pct(tr.get('net_return_pct'))}) | "
                    f"持有 {_fmt_num(tr.get('hold_days'), 1)} 天 | 平仓 {_fmt_ts(tr.get('closed_at'))}"
                )
        else:
            print("\n平仓明细: 暂无已平仓交易记录。")

        print(
            f"\n历史信号双轨验证: 累计记录 {sig_val.get('total_signals', 0)} 条 | "
            f"现价 7D 已验证 {sig_val.get('evaluated_7d_count', 0)} 条 / 14D {sig_val.get('evaluated_14d_count', 0)} 条 | "
            f"7D 回踩低吸区 {sig_val.get('touched_buy_zone_count', 0)} 条"
        )
        stats_by_tier = sig_val.get("stats_by_tier") or {}
        for tier_key in ("strong_buy", "buy", "watch", "caution", "avoid"):
            st = stats_by_tier.get(tier_key)
            if not st or not st.get("count"):
                continue
            print(
                f"  - 【{st.get('tier_label', tier_key)}】样本 {st['count']} 条 | "
                f"现价 7D 胜率 {_fmt_num(st.get('win_rate_7d_pct'), 1)}% / 均收益 {_fmt_pct(st.get('avg_ret_7d_pct'))} | "
                f"低吸模拟 7D 均收益 {_fmt_pct(st.get('avg_ret_bz_7d_pct'))}"
            )
        return 0
    finally:
        db.close()


def _cmd_seed(args: argparse.Namespace) -> int:
    db, client = _init_context(args)
    try:
        seed_fn = getattr(client, "seed_local_bundles", None)
        if callable(seed_fn):
            result = seed_fn(force=bool(getattr(args, "force", False)))
        else:
            result = client.seed_from_1228_json(force=bool(getattr(args, "force", False)))

        total_watch = len(db.list_watchlist(pool="watch"))
        total_holding = len(db.list_watchlist(pool="holding"))
        print("=== CS2 种子数据导入摘要 ===")
        print(f"数据库路径: {db.db_path}")
        print(f"观察池条目: {total_watch} | 持仓池条目: {total_holding} | 词典总量: {db.get_catalog_count()}")

        if isinstance(result, dict):
            base_info = result.get("seed_1228") or result.get("base_1228") or result
            yp_info = result.get("seed_youpin") or result.get("youpin_bundle")
            if isinstance(base_info, dict):
                if base_info.get("seeded"):
                    print(f"1228 基线导入: 成功导入 {base_info.get('imported', 0)} 款饰品与大盘缓存。")
                else:
                    print(f"1228 基线导入: 已幂等跳过（原因: {base_info.get('reason', 'already_initialized')}）。")
            if isinstance(yp_info, dict):
                if yp_info.get("applied") or yp_info.get("ingested_items"):
                    cnt = yp_info.get("ingested_items", yp_info.get("count", 0))
                    print(f"悠悠有品种子补齐: 成功注入 {cnt} 款饰品的 YOUPIN 日 K 与 7 日均价。")
                elif yp_info.get("reason"):
                    print(f"悠悠有品种子补齐: 跳过（原因: {yp_info.get('reason')}）。")
        return 0
    finally:
        db.close()


def _print_broad_section(broad: Dict[str, Any]) -> None:
    print("\n=== 一、CS2 大盘环境五态评估 ===")
    if not broad:
        print("大盘数据暂缺，请先执行 seed 或 refresh。")
        return
    idx = _fmt_num(broad.get("index_now"), 2)
    diff = broad.get("diff_yesterday")
    diff_pct = broad.get("diff_yesterday_ratio_pct")
    diff_str = f"{float(diff):+.2f} ({_fmt_pct(diff_pct)})" if diff is not None else "—"
    print(
        f"大盘指数: {idx} | 较昨日: {diff_str} | 状态: 【{broad.get('regime_cn', '未知')}】"
        f"（基础分 {broad.get('base_market_score', '—')}/20）"
    )
    print(
        f"均线系统: MA5={_fmt_num(broad.get('ma5'), 2)} / MA10={_fmt_num(broad.get('ma10'), 2)} / "
        f"MA20={_fmt_num(broad.get('ma20'), 2)} | 7D={_fmt_pct(broad.get('chg_7d_pct'))} | "
        f"14D={_fmt_pct(broad.get('chg_14d_pct'))} | RSI14={_fmt_num(broad.get('rsi14'), 2)} | "
        f"20D回撤={_fmt_pct(broad.get('drawdown_from_20d_high_pct'))}"
    )
    if broad.get("regime_hint"):
        print(f"环境研判: {broad['regime_hint']}")


def _print_watch_section(watchlist: List[Dict[str, Any]]) -> None:
    print("\n=== 二、观察池 PK 排名与买卖防守节点 ===")
    if not watchlist:
        print("观察池暂无饰品。可使用 `import` 命令添加自选饰品。")
        return

    for item in watchlist:
        rank = item.get("pk_rank", "—")
        label = item.get("label_cn") or item.get("market_hash_name")
        style = f" [{item['special_style']}]" if item.get("special_style") else ""
        group = item.get("group_name") or "未分组"
        spot = _fmt_price(item.get("current_price"))
        score = _fmt_num(item.get("total_score"), 1)
        raw_score = _fmt_num(item.get("raw_score"), 1)
        sig_label = item.get("signal_label") or item.get("signal_tier") or "—"
        action_status = item.get("action_status") or "—"
        dist_pct = _fmt_pct(item.get("dist_to_buy_high_pct"))

        levels = item.get("levels") or {}
        buy_low = _fmt_price(levels.get("buy_low"))
        buy_high = _fmt_price(levels.get("buy_high"))
        brk = _fmt_price(levels.get("breakout_trigger"))
        t1 = _fmt_price(levels.get("t1_price"))
        t1_net = _fmt_pct(levels.get("t1_net_pct"))
        t2 = _fmt_price(levels.get("t2_price"))
        t2_net = _fmt_pct(levels.get("t2_net_pct"))
        sl = _fmt_price(levels.get("stop_loss"))
        sl_net = _fmt_pct(levels.get("stop_loss_net_pct"))
        rr = _fmt_num(levels.get("net_rr_ratio"), 2)
        spot_rr = _fmt_num(levels.get("spot_net_rr_ratio"), 2)

        skin_meta = item.get("skin_meta") or {}
        container_badge = str(skin_meta.get("container_badge") or "").strip()
        rarity_name = str(skin_meta.get("rarity_name") or "").strip()
        if container_badge and rarity_name:
            meta_str = f"{rarity_name} · {container_badge}"
        elif container_badge:
            meta_str = container_badge
        elif rarity_name:
            meta_str = rarity_name
        else:
            meta_str = "暂无收藏品/武器箱元数据"

        cp_info = item.get("changepoints") or {}
        cur_phase = cp_info.get("current_phase") if isinstance(cp_info, dict) else None
        if cp_info.get("available") and isinstance(cur_phase, dict) and cur_phase.get("phase"):
            phase_name = str(cur_phase.get("phase") or "")
            phase_days = int(cur_phase.get("duration_days") or 0)
            phase_ret = _fmt_pct(cur_phase.get("cum_ret_pct"))
            phase_str = f"{phase_name} ({phase_days}天, {phase_ret})"
        else:
            phase_str = "样本不足"

        veto = item.get("risk_veto") or {}
        veto_str = "正常"
        if veto.get("triggered"):
            titles = "、".join(r.get("title", r.get("code", "")) for r in veto.get("rules_hit") or [])
            veto_str = f"CRO否决({titles or '触发风控'})"

        ds = item.get("data_source") or {}
        k_plat = ds.get("kline_platform") or "—"
        bt = item.get("backtest_t7") or {}
        pc = item.get("prob_cone") or {}
        bt_str = (
            f"T+7胜率 {_fmt_num(bt.get('win_rate_pct'), 1)}% ({bt.get('trades_count', 0)}笔)"
            if bt.get("trades_count")
            else "T+7样本不足"
        )
        pc_str = (
            f"Day7净盈概率 {_fmt_num(pc.get('prob_t7_net_profit_pct'), 1)}%"
            if pc.get("available")
            else "概率锥不可用"
        )

        print(
            f"#{rank} {label}{style} (ID:{item.get('id')} | {group}) | 现价 {spot} | "
            f"总分 {score} (原始 {raw_score}) | 【{sig_label}】 | {action_status} (距低吸区 {dist_pct}) | {veto_str}"
        )
        print(f"    供给属性: {meta_str} | 结构变点阶段: {phase_str}")
        if item.get("data_insufficient"):
            print(f"    数据状态: K线或快照不足（口径 {k_plat}），请先执行 refresh 补全行情。")
        else:
            print(
                f"    低吸区间: [{buy_low} ~ {buy_high}] | 右侧突破: {brk} | "
                f"止盈 T1: {t1} ({t1_net}) / T2: {t2} ({t2_net}) | 止损: {sl} ({sl_net}) | "
                f"低吸净盈亏比 / 现价净盈亏比: {rr} / {spot_rr}"
            )
            print(f"    口径与定量: 日K={k_plat} | {bt_str} | {pc_str}")


def _print_holding_section(holdings: List[Dict[str, Any]]) -> None:
    print("\n=== 三、持仓池 T+7 状态与止盈止损 ===")
    if not holdings:
        print("持仓池暂无条目。可使用 `holding add --item-id ID --cost 价格` 录入持仓。")
        return

    for item in holdings:
        label = item.get("label_cn") or item.get("market_hash_name")
        style = f" [{item['special_style']}]" if item.get("special_style") else ""
        h = item.get("holding") or {}
        cost = _fmt_price(h.get("cost_price"))
        qty = h.get("quantity", item.get("quantity", 1))
        spot = _fmt_price(item.get("current_price"))
        be = _fmt_price(h.get("breakeven_price"))
        pnl_u = h.get("net_pnl_unit")
        pnl_t = h.get("net_pnl_total")
        pnl_pct = h.get("net_pnl_pct")
        pnl_str = (
            f"{float(pnl_u):+.2f}/件 (合计 {float(pnl_t):+.2f}, {_fmt_pct(pnl_pct)})"
            if pnl_u is not None and pnl_t is not None
            else "—"
        )
        lock_txt = h.get("lock_status_text") or "状态未知"
        action_label = h.get("holding_action_label") or h.get("holding_state") or "—"
        t1 = _fmt_price(h.get("holding_t1"))
        t2 = _fmt_price(h.get("holding_t2"))
        sl = _fmt_price(h.get("holding_stop"))

        print(
            f"[ID:{item.get('id')}] {label}{style} ×{qty} | 成本 {cost} | 保本价 {be} | "
            f"现价 {spot} | 扣费净浮盈: {pnl_str}"
        )
        print(
            f"    T+7冷却: {lock_txt} | 状态机: 【{action_label}】 | "
            f"持仓防守: T1={t1} / T2={t2} / 止损={sl}"
        )
        if h.get("holding_advice"):
            print(f"    操作建议: {h['holding_advice']}")


def _cmd_analyze(args: argparse.Namespace) -> int:
    from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, render_signal_report_md

    db, client = _init_context(args)
    try:
        client.ensure_builtin_catalog()
        settings = db.get_settings()

        horizon = args.horizon or settings.get("horizon", "swing")
        if horizon == "medium":
            horizon = "mid"
        fee_rate = args.fee_rate if args.fee_rate is not None else float(settings.get("fee_rate", 0.02))
        if fee_rate < 0.0 or fee_rate > 0.25:
            print("错误：--fee-rate 必须在 0.00 ~ 0.25 之间。", file=sys.stderr)
            return 1

        analysis = analyze_market_snapshot(
            db,
            horizon=horizon,
            fee_rate=fee_rate,
            persist_signals=True,
        )
        actual_horizon = analysis.get("horizon", horizon)
        print(
            f"=== CS2 饰品量化分析快照 | 周期: {HORIZON_LABELS.get(actual_horizon, actual_horizon)} | "
            f"卖出费率: {fee_rate * 100:.2f}% ==="
        )

        _print_broad_section(analysis.get("broad") or {})
        if args.pool in ("all", "watch"):
            _print_watch_section(analysis.get("watchlist") or [])
        if args.pool in ("all", "holding"):
            _print_holding_section(analysis.get("holdings") or [])

        if args.export:
            export_path = Path(args.export)
            export_path.parent.mkdir(parents=True, exist_ok=True)
            md_text = _sanitize_secret_text(render_signal_report_md(analysis), client)
            export_path.write_text(md_text, encoding="utf-8")
            print(f"\n[导出成功] 中文投研信号报告已写入: {export_path}")
        return 0
    finally:
        db.close()


def _cmd_import(args: argparse.Namespace) -> int:
    db, client = _init_context(args)
    try:
        if args.file:
            src = Path(args.file)
            if not src.exists():
                print(f"错误：找不到导入文件 {src}", file=sys.stderr)
                return 1
            raw_text = src.read_text(encoding="utf-8")
        else:
            raw_text = args.text or ""

        if not raw_text.strip():
            print("错误：导入文本为空，请通过 --text 或 --file 提供饰品清单。", file=sys.stderr)
            return 1

        resolver = ItemResolver(db, client)
        quota_exceeded = False
        try:
            results = resolver.resolve_batch(raw_text, default_group=args.group or "")
            quota_exceeded = bool(getattr(resolver, "quota_exceeded", False))
        except SteamDTQuotaError as exc:
            quota_exceeded = True
            results = []
            print(
                f"警告：解析过程中触发 SteamDT 配额上限，已立即中止后续远程检索且不重试：{_sanitize_secret_text(str(exc), client)}",
                file=sys.stderr,
            )

        imported_count = 0
        ambiguous_count = 0
        not_found_count = 0
        pool = args.pool
        now_ts = int(time.time())

        print(f"=== 批量饰品解析与导入结果（目标池: {'持仓池' if pool == 'holding' else '观察池'}）===")
        for res in results:
            status = res.get("status")
            parsed = res.get("parsed") or {}
            raw_line = parsed.get("raw", "")
            if status == "matched" and res.get("match"):
                match = res["match"]
                mhn = match["marketHashName"]
                cn_name = match.get("name") or mhn
                item_id = db.upsert_watchlist_item(
                    pool=pool,
                    group_name=parsed.get("group_name") or args.group or ("我的持仓" if pool == "holding" else "默认观察"),
                    label_cn=cn_name,
                    market_hash_name=mhn,
                    special_style=parsed.get("special_style") or "",
                    note_ref_price=parsed.get("note_ref_price"),
                    purchased_at=now_ts if pool == "holding" else None,
                )
                imported_count += 1
                style_tag = f" [款式:{parsed['special_style']}]" if parsed.get("special_style") else ""
                ref_tag = f" | 笔记参考价:{parsed['note_ref_price']}" if parsed.get("note_ref_price") is not None else ""
                print(f"[已入库] ID={item_id} | {cn_name} ({mhn}){style_tag}{ref_tag}")
            elif status == "ambiguous":
                ambiguous_count += 1
                cands = res.get("candidates") or []
                print(
                    f"[待确认·多候选] 原文: \"{raw_line}\" -> 命中 {len(cands)} 个候选，请明确指定完整名称或磨损后重导（严禁盲猜）："
                )
                for idx, cand in enumerate(cands, start=1):
                    print(f"    {idx}. {cand.get('name') or cand['marketHashName']} ({cand['marketHashName']})")
            else:
                not_found_count += 1
                hint = "；当前未配置 STEAMDT_API_KEY，仅匹配了本地词典。" if not client.has_api_key() else ""
                print(f"[未命中] 原文: \"{raw_line}\" -> 未能精确匹配（默认排除暗金/纪念品，如需包含请显式注明）{hint}")

        print(
            f"\n导入汇总: 成功入库 {imported_count} 条 | 多候选待确认 {ambiguous_count} 条 | 未命中 {not_found_count} 条。"
        )
        if quota_exceeded:
            print("警告：解析过程中触发 SteamDT 配额上限，已立即中止后续远程检索且不重试，仅保留本地词典已完成解析的条目结果。")
        if pool == "holding" and imported_count > 0:
            print("提示：新入库持仓项请使用 `py -m cs2_alpha.cli holding update --item-id ID --cost 成本价` 补齐成本与买入时间。")
        if ambiguous_count > 0 and args.auto_unique:
            print("提示：已开启 --auto-unique，仅唯一匹配项已自动入库；多候选条目已全部保留待您明确指定。")
        return 0
    finally:
        db.close()


def _cmd_refresh(args: argparse.Namespace) -> int:
    from cs2_alpha.strategy.signal_engine import (
        analyze_market_snapshot,
        sync_and_archive_signal_report,
    )

    db, client = _init_context(args)
    try:
        item_ids: Optional[List[int]] = None
        if args.ids:
            item_ids = []
            for token in args.ids.split(","):
                s = token.strip()
                if not s:
                    continue
                try:
                    item_ids.append(int(s))
                except ValueError:
                    print(f"错误：--ids 包含无效整数 '{s}'。", file=sys.stderr)
                    return 1

        if not client.has_api_key():
            print("错误：未配置 STEAMDT_API_KEY，请在 .env 或看板设置中保存 API Key 后再执行刷新。", file=sys.stderr)
            return 1

        raw_mode = str(getattr(args, "mode", "full") or "full").strip().lower()
        refresh_mode = "prices_only" if raw_mode in ("prices", "prices_only") else raw_mode

        try:
            res = client.refresh_watchlist_items(item_ids=item_ids, refresh_mode=refresh_mode)
        except SteamDTQuotaError as exc:
            print(f"触发 SteamDT 接口配额上限，已立即停止且不重试：{_sanitize_secret_text(str(exc), client)}", file=sys.stderr)
            return 2
        except SteamDTAuthError as exc:
            print(f"SteamDT 鉴权失败：{_sanitize_secret_text(str(exc), client)}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"刷新行情失败：{_sanitize_secret_text(str(exc), client)}", file=sys.stderr)
            return 1

        refreshed = res.get("refreshed", 0)
        total_targets = res.get("total_targets", 0)
        errors = res.get("errors") or []
        quota_exceeded = bool(res.get("quota_exceeded"))

        print(f"=== 行情与 YOUPIN 日 K 刷新完成（模式: {res.get('refresh_mode', refresh_mode)}）===")
        print(f"成功刷新: {refreshed} / {total_targets} 款饰品")

        try:
            analysis = analyze_market_snapshot(db, persist_signals=True)
            report_paths = sync_and_archive_signal_report(db, analysis, client=client)
            print(
                f"投研报告已同步: {report_paths.get('latest_path')} "
                f"（归档: {report_paths.get('archive_path')}）"
            )
        except Exception as exc:
            print(f"报告同步提示: {_sanitize_secret_text(str(exc), client)}")

        if quota_exceeded:
            print("警告：已触发 SteamDT 配额上限/限流，系统已立即中止后续调用并保留已落库数据，请稍后再试。")
        if errors:
            print("明细提示:")
            for err in errors:
                print(f"  - {_sanitize_secret_text(str(err), client)}")
        return 2 if quota_exceeded else 0
    finally:
        db.close()


def _cmd_holding(args: argparse.Namespace) -> int:
    from cs2_alpha.strategy.signal_engine import compute_t7_unlock_ts

    db, _ = _init_context(args)
    try:
        action = args.holding_action
        settings = db.get_settings()
        t7_rule = str(settings.get("t7_rule") or "steam_midnight")

        if action == "list":
            rows = db.list_watchlist(pool="holding")
            print(f"=== 持仓池列表（共 {len(rows)} 项 | T+7 规则: {t7_rule}）===")
            if not rows:
                print("暂无持仓记录。")
                return 0
            now_ts = int(time.time())
            for r in rows:
                cost = _fmt_price(r.get("cost_price"))
                qty = r.get("quantity", 1)
                pat = r.get("purchased_at")
                lock_str = "未设买入时间"
                if pat:
                    unlock_ts = compute_t7_unlock_ts(int(pat), t7_rule=t7_rule)
                    rem = unlock_ts - now_ts
                    if rem > 0:
                        days = rem // 86400
                        hours = (rem % 86400) // 3600
                        lock_str = f"T+7锁定中(剩{days}天{hours:02d}小时，解锁 {_fmt_ts(unlock_ts)})"
                    else:
                        lock_str = "已解锁可交易"
                al = _fmt_price(r.get("alert_low"))
                ah = _fmt_price(r.get("alert_high"))
                style = f" [{r['special_style']}]" if r.get("special_style") else ""
                print(
                    f"ID={r['id']} | {r['label_cn']}{style} | 成本 {cost} ×{qty} | "
                    f"买入 {_fmt_ts(pat)} | {lock_str} | 提醒线 [{al}, {ah}]"
                )
            return 0

        if action == "add":
            if args.cost <= 0:
                print("错误：--cost 必须大于 0。", file=sys.stderr)
                return 1
            if args.qty < 1:
                print("错误：--qty 必须 >= 1。", file=sys.stderr)
                return 1
            if args.days_ago < 0:
                print("错误：--days-ago 不能小于 0。", file=sys.stderr)
                return 1
            if args.alert_low is not None and args.alert_low <= 0:
                print("错误：--alert-low 必须大于 0。", file=sys.stderr)
                return 1
            if args.alert_high is not None and args.alert_high <= 0:
                print("错误：--alert-high 必须大于 0。", file=sys.stderr)
                return 1
            if (
                args.alert_low is not None
                and args.alert_high is not None
                and args.alert_low >= args.alert_high
            ):
                print("错误：--alert-low 必须小于 --alert-high。", file=sys.stderr)
                return 1

            item = db.get_watchlist_item(args.item_id)
            if not item:
                print(f"错误：未找到 ID={args.item_id} 的饰品条目。", file=sys.stderr)
                return 1

            purchased_at = int(time.time() - args.days_ago * 86400)
            if item["pool"] == "holding":
                fields: Dict[str, Any] = {
                    "cost_price": float(args.cost),
                    "quantity": int(args.qty),
                    "purchased_at": purchased_at,
                }
                if args.note is not None:
                    fields["user_note"] = args.note
                if args.alert_low is not None:
                    fields["alert_low"] = float(args.alert_low)
                if args.alert_high is not None:
                    fields["alert_high"] = float(args.alert_high)
                updated = db.update_watchlist_item(item["id"], fields)
            else:
                updated = db.convert_watch_to_holding(
                    item["id"],
                    cost_price=float(args.cost),
                    purchased_at=purchased_at,
                    quantity=int(args.qty),
                    user_note=args.note,
                )
                if updated and (args.alert_low is not None or args.alert_high is not None):
                    extra: Dict[str, Any] = {}
                    if args.alert_low is not None:
                        extra["alert_low"] = float(args.alert_low)
                    if args.alert_high is not None:
                        extra["alert_high"] = float(args.alert_high)
                    updated = db.update_watchlist_item(updated["id"], extra)

            assert updated is not None
            print(
                f"[持仓已录入] ID={updated['id']} | {updated['label_cn']} | "
                f"成本 {_fmt_price(updated['cost_price'])} ×{updated['quantity']} | "
                f"买入时间 {_fmt_ts(updated['purchased_at'])}"
            )
            return 0

        if action == "update":
            item = db.get_watchlist_item(args.item_id)
            if not item:
                print(f"错误：未找到 ID={args.item_id} 的饰品条目。", file=sys.stderr)
                return 1

            fields: Dict[str, Any] = {}
            if args.cost is not None:
                if args.cost <= 0:
                    print("错误：--cost 必须大于 0。", file=sys.stderr)
                    return 1
                fields["cost_price"] = float(args.cost)
            if args.qty is not None:
                if args.qty < 1:
                    print("错误：--qty 必须 >= 1。", file=sys.stderr)
                    return 1
                fields["quantity"] = int(args.qty)
            if args.days_ago is not None:
                if args.days_ago < 0:
                    print("错误：--days-ago 不能小于 0。", file=sys.stderr)
                    return 1
                fields["purchased_at"] = int(time.time() - args.days_ago * 86400)
            if args.alert_low is not None:
                if args.alert_low <= 0:
                    print("错误：--alert-low 必须大于 0。", file=sys.stderr)
                    return 1
                fields["alert_low"] = float(args.alert_low)
            if args.alert_high is not None:
                if args.alert_high <= 0:
                    print("错误：--alert-high 必须大于 0。", file=sys.stderr)
                    return 1
                fields["alert_high"] = float(args.alert_high)
            if args.note is not None:
                fields["user_note"] = args.note

            eff_low = fields.get("alert_low", item.get("alert_low"))
            eff_high = fields.get("alert_high", item.get("alert_high"))
            if eff_low is not None and eff_high is not None and float(eff_low) >= float(eff_high):
                print("错误：提醒下限 alert_low 必须小于提醒上限 alert_high。", file=sys.stderr)
                return 1

            if not fields:
                print("提示：未提供任何需要更新的字段。")
                return 0

            updated = db.update_watchlist_item(args.item_id, fields)
            assert updated is not None
            print(
                f"[持仓已更新] ID={updated['id']} | {updated['label_cn']} | "
                f"成本 {_fmt_price(updated.get('cost_price'))} ×{updated.get('quantity', 1)} | "
                f"提醒线 [{_fmt_price(updated.get('alert_low'))}, {_fmt_price(updated.get('alert_high'))}]"
            )
            return 0

        if action == "lots":
            item = db.get_watchlist_item(args.item_id)
            if not item or item.get("pool") != "holding":
                print(f"错误：未找到 ID={args.item_id} 的持仓条目。", file=sys.stderr)
                return 1
            lots = db.list_holding_lots(item_id=args.item_id, active_only=True)
            t7_rule = str(settings.get("t7_rule") or "steam_midnight")
            now_ts = int(time.time())
            print(f"=== 持仓分批明细：ID={item['id']} {item['label_cn']} (共 {len(lots)} 批) ===")
            for lt in lots:
                p_at = int(lt["purchased_at"])
                unlock_ts = compute_t7_unlock_ts(p_at, t7_rule=t7_rule)
                rem = unlock_ts - now_ts
                lock_txt = f"锁定中(剩{rem // 86400}天{(rem % 86400) // 3600:02d}小时)" if rem > 0 else "已解锁"
                print(
                    f"  批次 #{lt['id']} | 成本 {_fmt_price(lt['cost_price'])} | 剩余 {lt['remaining_qty']}/{lt['quantity']} 件 | "
                    f"买入 {_fmt_ts(p_at)} | {lock_txt} | {lt.get('note') or '-'}"
                )
            return 0

        if action == "add-lot":
            if args.cost <= 0 or args.qty < 1:
                print("错误：--cost 必须 > 0 且 --qty 必须 >= 1。", file=sys.stderr)
                return 1
            p_at = (
                int(args.purchased_at)
                if getattr(args, "purchased_at", None) is not None
                else int(time.time() - float(getattr(args, "days_ago", 0.0) or 0.0) * 86400)
            )
            try:
                res = db.add_holding_lot(
                    args.item_id,
                    cost_price=float(args.cost),
                    quantity=int(args.qty),
                    purchased_at=p_at,
                    note=str(getattr(args, "note", "") or ""),
                )
            except (LookupError, ValueError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 1
            lt = res["lot"]
            it = res["item"] or {}
            print(
                f"[追加批次成功] 持仓 ID={args.item_id} | 新批次 #{lt['id']} ({_fmt_price(lt['cost_price'])} ×{lt['quantity']}) | "
                f"合并均价 {_fmt_price(it.get('cost_price'))} ×{it.get('quantity', 0)}"
            )
            return 0

        if action == "close":
            if args.sell_price <= 0:
                print("错误：--sell-price 必须大于 0。", file=sys.stderr)
                return 1
            if args.qty is not None and args.qty < 1:
                print("错误：--qty 必须 >= 1。", file=sys.stderr)
                return 1

            fee_rate = float(settings.get("fee_rate", 0.02))
            lot_id = getattr(args, "lot_id", None)
            close_mode = str(getattr(args, "mode", "fifo") or "fifo")
            try:
                res = db.record_closed_trade_and_update_holding(
                    args.item_id,
                    sell_price=float(args.sell_price),
                    quantity=args.qty,
                    fee_rate=fee_rate,
                    note=args.note or "",
                    lot_id=lot_id,
                    close_mode=close_mode,
                )
            except (LookupError, ValueError) as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 1

            trades = res.get("trades") or [res["trade"]]
            rem = int(res["remaining_quantity"])
            for tr in trades:
                print(
                    f"[平仓结算完成({tr.get('close_mode', close_mode)})] {tr.get('label_cn')} ×{tr.get('quantity')} | "
                    f"成本 {_fmt_price(tr.get('cost_price'))} -> 卖出 {_fmt_price(tr.get('sell_price'))} | "
                    f"扣费净回款 {_fmt_price(tr.get('net_proceeds_unit'))}/件 | "
                    f"净盈亏 {_fmt_num(tr.get('net_pnl_total'), 2)} 元 ({_fmt_pct(tr.get('net_return_pct'))}) | "
                    f"剩余持仓 {rem} 件"
                )
            return 0

        return 1
    finally:
        db.close()


def _cmd_position(args: argparse.Namespace) -> int:
    """Half-Kelly + CRO 风险封顶仓位与分批挂单计算。"""
    from cs2_alpha.strategy.position import calculate_position_size
    from cs2_alpha.strategy.signal_engine import analyze_single_item, normalize_horizon

    if args.budget <= 0:
        print("错误：--budget 必须大于 0。", file=sys.stderr)
        return 1
    if args.max_risk <= 0 or args.max_risk > 100:
        print("错误：--max-risk 必须位于 (0, 100] 之间。", file=sys.stderr)
        return 1

    db, _ = _init_context(args)
    try:
        settings = db.get_settings()
        eff_horizon = normalize_horizon(args.horizon or settings.get("horizon"))
        item_analysis = analyze_single_item(
            db,
            args.item_id,
            horizon=eff_horizon,
            include_sim_returns=True,
        )
        if item_analysis is None:
            print(f"错误：未找到 ID={args.item_id} 的饰品条目。", file=sys.stderr)
            return 1

        try:
            pos = calculate_position_size(
                item_analysis,
                budget=float(args.budget),
                max_risk_pct=float(args.max_risk),
                fee_rate=float(settings.get("fee_rate", 0.02)),
                fee_cap_cny=float(settings.get("fee_cap_cny", 0.0)),
                horizon=eff_horizon,
            )
        except ValueError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1

        rec_amt = pos.get("recommended_amount")
        budget_val = float(pos.get("budget") or args.budget or 0.0)
        util_pct = (float(rec_amt) / budget_val * 100.0) if (rec_amt is not None and budget_val > 0) else None
        cap_cny = budget_val * 0.35 if budget_val > 0 else None
        max_risk_cny = budget_val * (float(pos.get("max_risk_pct") or args.max_risk) / 100.0) if budget_val > 0 else None

        print(
            f"=== Half-Kelly + CRO 仓位计算：{item_analysis.get('label_cn')} "
            f"(ID:{args.item_id} | {HORIZON_LABELS.get(eff_horizon, eff_horizon)}) ==="
        )
        print(
            f"推荐买入数量: {pos.get('recommended_qty', 0)} 件 | "
            f"预计投入资金: {_fmt_price(rec_amt)} "
            f"（占预算 {_fmt_num(util_pct, 1)}%）"
        )
        print(
            f"凯利口径: 全凯利={_fmt_num(pos.get('kelly_fraction_pct'), 2)}% | "
            f"半凯利={_fmt_num(pos.get('half_kelly_pct'), 2)}% | "
            f"CRO单品35%上限={_fmt_price(cap_cny)}"
        )
        print(
            f"风险测算: 单笔风险上限={_fmt_price(max_risk_cny)} | "
            f"T+7最坏回撤={_fmt_price(pos.get('t7_worst_drawdown_cny'))} | "
            f"T1预期净利={_fmt_price(pos.get('expected_t1_net_profit_cny'))} | "
            f"T2预期净利={_fmt_price(pos.get('expected_t2_net_profit_cny'))}"
        )
        tranches = pos.get("tranches") or []
        if tranches:
            print("分批挂求购建议:")
            for tr in tranches:
                print(
                    f"  - {tr.get('batch')}: "
                    f"{tr.get('qty')} 件 @ {_fmt_price(tr.get('bid_price'))} （小计 {_fmt_price(tr.get('amount'))}）"
                )
        if pos.get("note"):
            print(f"风控说明: {pos['note']}")
        return 0
    finally:
        db.close()


def _cmd_radar(args: argparse.Namespace) -> int:
    """全观察池异动与跨平台折溢价雷达 CLI 输出。"""
    from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, normalize_horizon

    db, _ = _init_context(args)
    try:
        settings = db.get_settings()
        eff_horizon = normalize_horizon(args.horizon or settings.get("horizon"))
        analysis = analyze_market_snapshot(db, horizon=eff_horizon, persist_signals=False)
        watchlist = [it for it in (analysis.get("watchlist") or []) if not it.get("data_insufficient")]

        yp_buff: List[Dict[str, Any]] = []
        boll_sq: List[Dict[str, Any]] = []
        near_buy: List[Dict[str, Any]] = []
        avg7_dev: List[Dict[str, Any]] = []

        for it in watchlist:
            ms = it.get("market_snapshot") or {}
            fac_m = (it.get("factors") or {}).get("metrics") or {}
            lv = it.get("levels") or {}
            boll = (it.get("indicators_summary") or {}).get("boll") or {}
            cp = it.get("current_price")

            yp_sell = ms.get("youpin_sell")
            bf_sell = ms.get("buff_sell")
            yp_vs_bf = fac_m.get("yp_vs_buff_pct")
            if yp_vs_bf is None and yp_sell and bf_sell and float(bf_sell) > 0:
                yp_vs_bf = round((float(yp_sell) - float(bf_sell)) / float(bf_sell) * 100.0, 2)
            if yp_vs_bf is not None:
                yp_buff.append({"item": it, "val": float(yp_vs_bf)})

            bw = boll.get("bandwidth_pct")
            if bw is not None:
                boll_sq.append({"item": it, "val": float(bw)})

            buy_high = lv.get("buy_high")
            if cp and float(cp) > 0 and buy_high and float(buy_high) > 0:
                dist = round((float(cp) - float(buy_high)) / float(buy_high) * 100.0, 2)
                near_buy.append({"item": it, "dist": dist, "abs_dist": abs(dist)})

            avg7 = ms.get("avg_7d_youpin") or ms.get("avg_7d_all")
            vs_avg7 = fac_m.get("vs_avg7_pct")
            if vs_avg7 is None and cp and float(cp) > 0 and avg7 and float(avg7) > 0:
                vs_avg7 = round((float(cp) - float(avg7)) / float(avg7) * 100.0, 2)
            if vs_avg7 is not None:
                avg7_dev.append({"item": it, "val": float(vs_avg7), "abs_val": abs(float(vs_avg7))})

        yp_buff.sort(key=lambda x: (x["val"], x["item"]["id"]))
        boll_sq.sort(key=lambda x: (x["val"], x["item"]["id"]))
        near_buy.sort(key=lambda x: (x["abs_dist"], x["item"]["id"]))
        avg7_dev.sort(key=lambda x: (-x["abs_val"], x["item"]["id"]))

        print(f"=== CS2 观察池异动雷达（周期: {HORIZON_LABELS.get(eff_horizon, eff_horizon)} | 有效标的: {len(watchlist)} 款）===")
        print("\n[1] 悠悠 vs BUFF 折价榜:")
        for row in yp_buff[:5]:
            it = row["item"]
            print(f"  - ID:{it['id']} {it['label_cn']} | 现价 {_fmt_price(it['current_price'])} | 悠悠vsBUFF {_fmt_pct(row['val'])}")

        print("\n[2] BOLL 极致收口榜:")
        for row in boll_sq[:5]:
            it = row["item"]
            print(f"  - ID:{it['id']} {it['label_cn']} | 带宽 {_fmt_num(row['val'], 2)}% | 评分 {_fmt_num(it['total_score'], 1)}")

        print("\n[3] 最接近低吸上沿榜:")
        for row in near_buy[:5]:
            it = row["item"]
            print(f"  - ID:{it['id']} {it['label_cn']} | 距低吸上沿 {_fmt_pct(row['dist'])} | 【{it['signal_label']}】")

        print("\n[4] 偏离 7 日均价异动榜:")
        for row in avg7_dev[:5]:
            it = row["item"]
            print(f"  - ID:{it['id']} {it['label_cn']} | 偏离7日均价 {_fmt_pct(row['val'])} | 现价 {_fmt_price(it['current_price'])}")
        return 0
    finally:
        db.close()


def _cmd_compare(args: argparse.Namespace) -> int:
    """同屏横向 PK 对比 CLI 输出。"""
    from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, normalize_horizon

    raw_ids = str(args.ids or "").strip()
    unique_ids: List[int] = []
    for token in raw_ids.split(","):
        s = token.strip()
        if not s:
            continue
        try:
            iv = int(s)
        except ValueError:
            print(f"错误：--ids 包含无效整数 '{s}'。", file=sys.stderr)
            return 1
        if iv <= 0:
            print(f"错误：--ids 必须为正整数：{iv}", file=sys.stderr)
            return 1
        if iv not in unique_ids:
            unique_ids.append(iv)

    if not (2 <= len(unique_ids) <= 4):
        print(f"错误：--ids 去重后需提供 2~4 个饰品 ID，当前为 {len(unique_ids)} 个。", file=sys.stderr)
        return 1

    db, _ = _init_context(args)
    try:
        for iid in unique_ids:
            if db.get_watchlist_item(iid) is None:
                print(f"错误：未找到 ID={iid} 的饰品条目。", file=sys.stderr)
                return 1

        settings = db.get_settings()
        eff_horizon = normalize_horizon(args.horizon or settings.get("horizon"))
        analysis = analyze_market_snapshot(db, horizon=eff_horizon, persist_signals=False)
        by_id = {int(it["id"]): it for it in (analysis["watchlist"] + analysis["holdings"])}

        days = int(args.days)
        print(f"=== 同屏横向 PK 对比（窗口: {days} 天 | 周期: {HORIZON_LABELS.get(eff_horizon, eff_horizon)}）===")
        for iid in unique_ids:
            it = by_id[iid]
            mhn = it["market_hash_name"]
            style = it.get("special_style") or ""
            kline = None
            for plat in ("YOUPIN", "BUFF", "ALL"):
                k = db.get_kline(mhn, platform=plat, granularity="day", special_style=style)
                if k and k.get("points"):
                    kline = k
                    break
            pts = (kline or {}).get("points") or []
            closes = [float(p["close"]) for p in pts if isinstance(p, dict) and p.get("close") and float(p["close"]) > 0]
            window_closes = closes[-days:] if len(closes) >= 2 else []
            period_ret = (
                round((window_closes[-1] / window_closes[0] - 1.0) * 100.0, 2)
                if len(window_closes) >= 2 and window_closes[0] > 0
                else None
            )
            lv = it.get("levels") or {}
            fac_obj = it.get("factors") or {}
            print(
                f"ID:{iid} {it['label_cn']} | 现价 {_fmt_price(it.get('current_price'))} | "
                f"{days}D涨跌 {_fmt_pct(period_ret)} | 总分 {_fmt_num(it.get('total_score'), 1)} "
                f"(Qlib {_fmt_num(fac_obj.get('qlib_composite'), 1)}) | 【{it.get('signal_label')}】 | "
                f"低吸 [{_fmt_price(lv.get('buy_low'))}~{_fmt_price(lv.get('buy_high'))}] | "
                f"T1 {_fmt_price(lv.get('t1_price'))} / 止损 {_fmt_price(lv.get('stop_loss'))} | "
                f"净盈亏比 {_fmt_num(lv.get('net_rr_ratio'), 2)}"
            )
        return 0
    finally:
        db.close()


def _cmd_test_webhook(args: argparse.Namespace) -> int:
    """发送测试通知验证多渠道 Webhook（默认 max_retries=0 快速反馈）。"""
    from cs2_alpha.alerts import is_supported_webhook_url, send_webhook_detailed

    db, client = _init_context(args)
    try:
        target_url = str(getattr(args, "url", None) or "").strip()
        if not target_url:
            target_url = str(db.get_settings().get("webhook_url") or "").strip()

        if not target_url or not is_supported_webhook_url(target_url):
            print(
                "错误：Webhook URL 为空或协议不受支持，请通过 --url 传入或在看板设置中保存合法地址。",
                file=sys.stderr,
            )
            return 1

        res = send_webhook_detailed(
            target_url,
            "CS2 Alpha CLI 测试通知",
            "这是一条通过 cs2_alpha CLI 发送的测试通知，说明当前多渠道推送配置可用。",
            extra={
                "alert_type": "webhook_test",
                "created_at": int(datetime.now(tz=TZ_CN).timestamp()),
            },
            max_retries=0,
        )
        msg = _sanitize_secret_text(str(res.get("message") or ""), client)
        print(
            f"=== Webhook 测试结果 ===\n"
            f"状态: {'成功' if res.get('ok') else '失败'} | 渠道: {res.get('channel')} | "
            f"HTTP: {res.get('status_code') or '—'} | 目标: {res.get('target_url') or '—'}\n"
            f"说明: {msg}"
        )
        return 0 if res.get("ok") else 1
    finally:
        db.close()


def _cmd_alerts(args: argparse.Namespace) -> int:
    from cs2_alpha.alerts import AlertManager
    from cs2_alpha.strategy.signal_engine import analyze_market_snapshot

    db, client = _init_context(args)
    try:
        client.ensure_builtin_catalog()
        settings = db.get_settings()
        horizon = settings.get("horizon", "swing")
        fee_rate = float(settings.get("fee_rate", 0.02))

        analysis = analyze_market_snapshot(db, horizon=horizon, fee_rate=fee_rate, persist_signals=False)
        manager = AlertManager(db)
        newly_triggered = manager.evaluate_alerts(analysis)
        summary = manager.get_alerts_summary(limit=args.limit)

        print(
            f"=== 提醒中心（本次新触发 {len(newly_triggered)} 条 | 当前未读 {summary.get('unread_count', 0)} 条）==="
        )
        items = summary.get("items") or []
        if not items:
            print("暂无提醒记录。")
        else:
            for al in items:
                mark = "已读" if al.get("is_read") else "未读"
                print(
                    f"[{mark}] #{al.get('id')} {_fmt_ts(al.get('created_at'))} | "
                    f"{al.get('title', '')} -> {al.get('detail', '')}"
                )

        if args.mark_read:
            db.mark_alerts_read()
            print("\n已将全部未读提醒标记为已读。")
        return 0
    finally:
        db.close()


def _cmd_portfolio(args: argparse.Namespace) -> int:
    """组合级资金管理、集中度风险警告与全观察池最优分配方案。"""
    from cs2_alpha.strategy.portfolio import analyze_portfolio_guard
    from cs2_alpha.strategy.signal_engine import normalize_horizon

    db, _ = _init_context(args)
    try:
        settings = db.get_settings()
        eff_horizon = normalize_horizon(getattr(args, "horizon", None) or settings.get("horizon"))
        analysis = analyze_market_snapshot_safe(db, horizon=eff_horizon)
        cap_arg = getattr(args, "capital", None)
        res = analyze_portfolio_guard(analysis, db, total_capital_cny=cap_arg)

        print(f"=== CS2 组合风控与资金分配看板 ({HORIZON_LABELS.get(eff_horizon, eff_horizon)}) ===")
        est_tag = " (自动估算)" if res.get("capital_estimated") else ""
        print(
            f"总资金池: {_fmt_price(res['total_capital_cny'])}{est_tag} | 已占用成本: {_fmt_price(res['occupied_cost_cny'])} "
            f"({res['utilization_pct']:.1f}%) | 可用现金: {_fmt_price(res['available_cash_cny'])}"
        )
        print(
            f"当前市值: {_fmt_price(res['market_value_cny'])} | 未实现净盈亏: {_fmt_num(res['unrealized_net_pnl_cny'], 2)} 元 | "
            f"组合 T+7 VaR90: {_fmt_pct(res['portfolio_t7_var90_pct'])} ({_fmt_price(res['portfolio_t7_var90_cny'])}) | "
            f"平均相关性: {res['avg_pairwise_corr'] if res['avg_pairwise_corr'] is not None else '--'}"
        )
        warnings = res.get("warnings") or []
        if warnings:
            print(f"\n[风控告警 ({len(warnings)} 项)]")
            for w in warnings:
                print(f"  - [{w['level'].upper()}] {w['message']}")
        else:
            print("\n[风控告警] 当前持仓结构未触发集中度或高相关性红线。")

        plan = res.get("allocation_plan") or []
        print(
            f"\n[全观察池最优配置建议] 共 {len(plan)} 项，拟投入 {_fmt_price(res['planned_total_cny'])}，"
            f"预计 T1 净利 {_fmt_price(res['planned_expected_t1_profit_cny'])}（配置后仓位 {res['post_plan_utilization_pct']:.1f}%）"
        )
        for p in plan:
            print(
                f"  - ID:{p['item_id']} {p['label_cn']} | 建议 {p['allocated_qty']} 件 @ {_fmt_price(p['entry_anchor'])} "
                f"(¥{p['allocated_amount_cny']:.2f}, 占总资金 {p['weight_of_capital_pct']:.1f}%) | T1净利 {_fmt_price(p['expected_t1_net_profit_cny'])}"
            )
        return 0
    finally:
        db.close()


def analyze_market_snapshot_safe(db: Database, *, horizon: str) -> Dict[str, Any]:
    from cs2_alpha.strategy.signal_engine import analyze_market_snapshot

    return analyze_market_snapshot(db, horizon=horizon, persist_signals=False)


def _cmd_quota(args: argparse.Namespace) -> int:
    """查看 SteamDT 配额消耗明细、预算剩余与冷却状态。"""
    db, client = _init_context(args)
    try:
        settings = db.get_settings()
        days = max(1, min(30, int(getattr(args, "days", 7) or 7)))
        summary = db.get_quota_summary(days=days)
        budget = int(settings.get("daily_quota_budget") or 200)
        used = int(summary.get("today_quota_cost") or 0)
        cooldown = client.get_batch_cooldown_remaining_sec()
        print("=== SteamDT 配额消耗与省流引擎状态 ===")
        print(
            f"今日日期: {summary['today_date']} | 今日调用: {summary['today_total_calls']} 次 / 消耗配额: {used}/{budget} "
            f"({(used / budget * 100.0) if budget else 0:.1f}%) | Batch冷却: {cooldown}s"
        )
        print(
            f"今日错误: {summary['today_errors']} 次（配额/429: {summary['today_quota_errors']}） | "
            f"优先刷新分组: {settings.get('refresh_priority_groups') or '--'} | "
            f"80%自动省流降级: {'开启' if settings.get('quota_auto_downgrade') else '关闭'}"
        )
        eps = summary.get("by_endpoint") or []
        if eps:
            print("\n今日接口分布:")
            for ep in eps:
                print(
                    f"  - {ep['endpoint']} | 调用 {ep['calls']} 次 | 配额 {ep['quota_cost']} | "
                    f"错误 {ep['errors']} | 平均耗时 {ep['avg_latency_ms']}ms"
                )
        return 0
    finally:
        db.close()


def _cmd_backtest(args: argparse.Namespace) -> int:
    """运行真实 Walk-Forward 策略回测或参数网格对比沙盒。"""
    from cs2_alpha.strategy.walkforward import (
        render_walkforward_report_md,
        run_parameter_grid_sandbox,
        run_walkforward_backtest,
    )

    db, _ = _init_context(args)
    try:
        settings = db.get_settings()
        base_params = {
            "initial_capital": float(getattr(args, "capital", 10000.0)),
            "horizon": str(getattr(args, "horizon", None) or settings.get("horizon", "swing")),
            "fee_rate": float(settings.get("fee_rate", 0.02)),
            "fee_cap_cny": float(settings.get("fee_cap_cny", 0.0)),
            "lock_days": int(getattr(args, "lock_days", 8)),
            "min_score_threshold": float(getattr(args, "min_score", 68.0)),
            "rsi_veto_threshold": float(getattr(args, "rsi_veto", 73.0)),
            "tp1_pct": getattr(args, "tp", None),
            "stop_loss_pct": getattr(args, "sl", None),
            "max_positions": int(getattr(args, "max_pos", 3)),
            "max_hold_days": getattr(args, "max_hold", None),
            "use_broad_filter": not bool(getattr(args, "no_broad", False)),
            "spread_pct": float(getattr(args, "spread", 1.5)),
            "slippage_pct": float(getattr(args, "slippage", 0.5)),
        }
        if bool(getattr(args, "grid", False)):
            grid_res = run_parameter_grid_sandbox(db, base_params=base_params)
            if not grid_res.get("available"):
                print("回测无法运行：有效历史日K样本不足。")
                return 1
            print("=== Walk-Forward 参数网格对比结果 ===")
            for row in grid_res.get("comparisons") or []:
                if not row.get("available"):
                    print(f"  - {row['name']}: 不可用 ({row.get('reason')})")
                else:
                    print(
                        f"  - {row['name']} | 收益 {row['total_return_pct']:+.2f}% | "
                        f"Alpha {row['alpha_pct']:+.2f}% | 最大回撤 {row['max_drawdown_pct']:.2f}% | "
                        f"胜率 {row['win_rate_pct']:.1f}% ({row['trades_count']}笔)"
                    )
            res = grid_res["best_result"]
        else:
            res = run_walkforward_backtest(db, **base_params)
            if not res.get("available"):
                print(f"回测无法运行：{res.get('reason')}")
                return 1
            print("=== Walk-Forward 策略回测结果 ===")
            print(
                f"区间: {res['start_date']} ~ {res['end_date']} ({res['trading_days']}天, {res['universe_count']}款标的) | "
                f"期末净值: {_fmt_price(res['final_equity'])} ({_fmt_pct(res['total_return_pct'])}) | "
                f"大盘: {_fmt_pct(res['benchmark_return_pct'])} | Alpha: {_fmt_pct(res['alpha_pct'])}"
            )
            print(
                f"最大回撤: {res['max_drawdown_pct']:.2f}% | 夏普: {res['sharpe_ratio']} | "
                f"成交: {res['trades_count']}笔 | 胜率: {res['win_rate_pct']:.1f}% | 盈亏比: {res['profit_factor']:.2f}"
            )

        export_path = getattr(args, "export", None)
        if export_path and res:
            out_p = Path(export_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(render_walkforward_report_md(res), encoding="utf-8")
            print(f"已导出回测报告: {out_p}")
        return 0
    finally:
        db.close()


def _cmd_events(args: argparse.Namespace) -> int:
    """管理 CS2 赛事/促销/版本事件日历标注。"""
    db, _ = _init_context(args)
    try:
        action = args.events_action
        if action == "list":
            events = db.list_market_events(category=getattr(args, "category", None))
            print(f"=== CS2 市场事件日历（共 {len(events)} 条）===")
            for ev in events:
                tag = "内置" if ev.get("is_builtin") else "自定义"
                print(f"  #{ev['id']} [{ev['event_date']}] ({ev['category']}/{tag}) {ev['title']} - {ev.get('impact_note') or ''}")
            return 0
        if action == "add":
            try:
                ev = db.add_market_event(
                    args.date,
                    args.title,
                    category=getattr(args, "category", "custom") or "custom",
                    impact_note=getattr(args, "note", "") or "",
                )
            except ValueError as exc:
                print(f"错误：{exc}", file=sys.stderr)
                return 1
            print(f"[事件已添加] #{ev['id']} [{ev['event_date']}] {ev['title']}")
            return 0
        if action == "delete":
            ok = db.delete_market_event(args.event_id)
            if not ok:
                print(f"错误：未找到 ID={args.event_id} 的市场事件。", file=sys.stderr)
                return 1
            print(f"[事件已删除] ID={args.event_id}")
            return 0
        return 1
    finally:
        db.close()


def _cmd_backup(args: argparse.Namespace) -> int:
    """导出脱敏业务数据备份（ZIP 或 JSON，绝不含密钥）。"""
    import hashlib
    import json
    import zipfile

    db, _ = _init_context(args)
    try:
        fmt = str(getattr(args, "format", "zip") or "zip").lower()
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        backup_obj = db.export_sanitized_backup()
        json_bytes = json.dumps(backup_obj, ensure_ascii=False, indent=2).encode("utf-8")

        if fmt == "json" or out_path.suffix.lower() == ".json":
            out_path.write_bytes(json_bytes)
        else:
            manifest = {
                "app": "cs2_alpha",
                "schema_version": backup_obj.get("schema_version", "v4"),
                "exported_at": backup_obj.get("exported_at"),
                "backup_sha256": hashlib.sha256(json_bytes).hexdigest(),
                "excludes_secrets": True,
            }
            with zipfile.ZipFile(out_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("backup.json", json_bytes)
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        print(
            f"[脱敏备份导出成功] 路径: {out_path} | 自选/持仓: {len(backup_obj['watchlist'])} | "
            f"批次: {len(backup_obj['holding_lots'])} | 平仓记录: {len(backup_obj['closed_trades'])}"
        )
        return 0
    finally:
        db.close()


def _cmd_restore(args: argparse.Namespace) -> int:
    """从脱敏 ZIP 或 JSON 备份文件原子恢复数据（恢复前自动热备原库）。"""
    import json
    import zipfile

    in_path = Path(args.input)
    if not in_path.exists():
        print(f"错误：找不到备份文件 {in_path}", file=sys.stderr)
        return 1

    raw = in_path.read_bytes()
    if raw[:2] == b"PK":
        with zipfile.ZipFile(in_path, mode="r") as zf:
            payload = json.loads(zf.read("backup.json").decode("utf-8"))
    else:
        payload = json.loads(raw.decode("utf-8"))

    db, _ = _init_context(args)
    try:
        res = db.restore_sanitized_backup(payload)
        print(f"[备份恢复成功] 恢复前自动热备: {res.get('pre_restore_backup')} | 恢复统计: {res.get('restored_counts')}")
        return 0
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    finally:
        db.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from cs2_alpha.launcher import pick_available_port, resolve_default_port, run_launcher, wait_and_open

    db_path = getattr(args, "db_path", None)
    env_path = getattr(args, "env_path", None)
    eff_port = resolve_default_port(getattr(args, "port", None), env_path=env_path)
    if not (1 <= eff_port <= 65535):
        print("错误：--port 必须在 1 ~ 65535 之间。", file=sys.stderr)
        return 1

    open_browser = bool(getattr(args, "open", False))
    app_window = bool(getattr(args, "app_window", False))
    mode = "app" if app_window else ("browser" if open_browser else "none")

    # 仅默认数据库/环境变量时走 launcher 统一健康探测、智能复用与热更新重启（含 mode="none"）
    if not db_path and not env_path:
        return run_launcher(host=args.host, port=eff_port, mode=mode)

    # 传入自定义 --db-path 或 --env-path 时，绝不盲目复用默认端口上其他数据库实例，直接独立启动
    from cs2_alpha.server import create_app

    chosen_port = pick_available_port(args.host, eff_port)
    app = create_app(db_path=db_path, env_path=env_path)
    print(f"正在以独立实例启动 CS2 饰品量化分析看板: http://{args.host}:{chosen_port}")

    stop_event = threading.Event()
    opener_thread: Optional[threading.Thread] = None
    if mode != "none":
        opener_thread = threading.Thread(
            target=wait_and_open,
            kwargs={
                "host": args.host,
                "port": chosen_port,
                "mode": mode,
                "stop_event": stop_event,
            },
            daemon=True,
        )
        opener_thread.start()

    config = uvicorn.Config(app, host=args.host, port=chosen_port)
    server = uvicorn.Server(config)
    app.state.shutdown_callback = lambda: setattr(server, "should_exit", True)
    try:
        server.run()
    finally:
        stop_event.set()
        if opener_thread is not None and opener_thread.is_alive():
            opener_thread.join(timeout=1.0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--db-path", help="自定义 SQLite 数据库路径（默认 data/cs2_alpha.db）")
    common.add_argument("--env-path", help="自定义 .env 密钥配置文件路径（默认 .env）")

    parser = argparse.ArgumentParser(
        prog="py -m cs2_alpha.cli",
        description="CS2 饰品量化分析引擎与本地投研命令行工具",
        parents=[common],
    )

    subparsers = parser.add_subparsers(dest="command", required=True, title="可用子命令")

    # 1. seed
    p_seed = subparsers.add_parser("seed", parents=[common], help="幂等导入 1228 与悠悠有品种子数据")
    p_seed.add_argument("--force", action="store_true", help="强制重新导入种子数据（谨慎使用）")
    p_seed.set_defaults(func=_cmd_seed)

    # 2. analyze
    p_analyze = subparsers.add_parser("analyze", parents=[common], help="运行量化引擎并输出中文信号与点位")
    p_analyze.add_argument(
        "--horizon",
        choices=["short", "swing", "mid", "medium"],
        default=None,
        help="持仓周期: short(短线7~15天) / swing(波段7~30天) / mid|medium(中线1~3个月)",
    )
    p_analyze.add_argument("--fee-rate", type=float, default=None, help="悠悠有品卖出综合费率（默认 0.02）")
    p_analyze.add_argument(
        "--pool",
        choices=["all", "watch", "holding"],
        default="all",
        help="展示范围: all(全部) / watch(观察池) / holding(持仓池)",
    )
    p_analyze.add_argument("--export", default=None, help="导出 Markdown 报告路径，例如 reports/latest_signal_report.md")
    p_analyze.set_defaults(func=_cmd_analyze)

    # 3. import
    p_import = subparsers.add_parser("import", parents=[common], help="解析中文俗称/笔记并导入自选池")
    src_group = p_import.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--text", help="批量文本（支持换行/分号/顿号分隔）")
    src_group.add_argument("--file", help="包含自选饰品清单的文本文件路径")
    p_import.add_argument("--group", default="", help="默认分组名称")
    p_import.add_argument("--pool", choices=["watch", "holding"], default="watch", help="导入目标池（默认 watch）")
    p_import.add_argument(
        "--auto-unique",
        action="store_true",
        help="仅自动入库唯一匹配项；多候选条目依然严格列出供确认（绝不盲猜）",
    )
    p_import.set_defaults(func=_cmd_import)

    # 4. refresh
    p_refresh = subparsers.add_parser("refresh", parents=[common], help="刷新大盘、全平台盘口与悠悠日 K 并同步报告")
    p_refresh.add_argument("--ids", default=None, help="指定饰品 ID 列表（逗号分隔，如 1,2），留空刷新全部")
    p_refresh.add_argument(
        "--mode",
        choices=["prices", "incremental", "full"],
        default="full",
        help="刷新深度：prices(仅盘口与大盘指数) / incremental(6h智能跳过日K与7日均价) / full(全量强制刷新，默认)",
    )
    p_refresh.set_defaults(func=_cmd_refresh)

    # 5. holding
    p_holding = subparsers.add_parser("holding", parents=[common], help="管理持仓池、平仓结算与自定义到价提醒")
    h_sub = p_holding.add_subparsers(dest="holding_action", required=True, title="持仓操作")

    p_h_list = h_sub.add_parser("list", parents=[common], help="列出持仓池及 T+7 解锁倒计时")
    p_h_list.set_defaults(func=_cmd_holding)

    p_h_add = h_sub.add_parser("add", parents=[common], help="将指定饰品录入/转入持仓池")
    p_h_add.add_argument("--item-id", type=int, required=True, help="watchlist 条目 ID")
    p_h_add.add_argument("--cost", type=float, required=True, help="买入成本单价（必须 > 0）")
    p_h_add.add_argument("--qty", type=int, default=1, help="持仓数量（默认 1，必须 >= 1）")
    p_h_add.add_argument("--days-ago", type=float, default=0.0, help="几天前买入（用于计算 T+7 解锁，默认 0）")
    p_h_add.add_argument("--note", default=None, help="持仓备注")
    p_h_add.add_argument("--alert-low", type=float, default=None, help="自定义低吸/防守提醒价")
    p_h_add.add_argument("--alert-high", type=float, default=None, help="自定义止盈/突破提醒价")
    p_h_add.set_defaults(func=_cmd_holding)

    p_h_upd = h_sub.add_parser("update", parents=[common], help="更新持仓成本、数量或自定义提醒上下轨")
    p_h_upd.add_argument("--item-id", type=int, required=True, help="持仓条目 ID")
    p_h_upd.add_argument("--cost", type=float, default=None, help="更新买入成本单价（必须 > 0）")
    p_h_upd.add_argument("--qty", type=int, default=None, help="更新持仓数量（必须 >= 1）")
    p_h_upd.add_argument("--days-ago", type=float, default=None, help="重新设定几天前买入")
    p_h_upd.add_argument("--alert-low", type=float, default=None, help="设置低位提醒价")
    p_h_upd.add_argument("--alert-high", type=float, default=None, help="设置高位提醒价")
    p_h_upd.add_argument("--note", default=None, help="更新持仓备注")
    p_h_upd.set_defaults(func=_cmd_holding)

    p_h_close = h_sub.add_parser("close", parents=[common], help="平仓结算持仓饰品并记入复盘账本")
    p_h_close.add_argument("--item-id", type=int, required=True, help="持仓条目 ID")
    p_h_close.add_argument("--sell-price", type=float, required=True, help="实际卖出单价（必须 > 0）")
    p_h_close.add_argument("--qty", type=int, default=None, help="平仓数量（省略表示全部清仓）")
    p_h_close.add_argument("--lot-id", type=int, default=None, help="可选指定平仓批次 ID")
    p_h_close.add_argument("--mode", choices=["fifo", "avg"], default="fifo", help="平仓口径（默认 fifo）")
    p_h_close.add_argument("--note", default="", help="平仓复盘备注")
    p_h_close.set_defaults(func=_cmd_holding)

    p_h_lots = h_sub.add_parser("lots", parents=[common], help="查看指定持仓的多批次明细与独立 T+7 倒计时")
    p_h_lots.add_argument("--item-id", type=int, required=True, help="持仓条目 ID")
    p_h_lots.set_defaults(func=_cmd_holding)

    p_h_add_lot = h_sub.add_parser("add-lot", parents=[common], help="为已有持仓追加补仓批次")
    p_h_add_lot.add_argument("--item-id", type=int, required=True, help="持仓条目 ID")
    p_h_add_lot.add_argument("--cost", type=float, required=True, help="本批买入单价")
    p_h_add_lot.add_argument("--qty", type=int, default=1, help="本批数量（默认 1）")
    p_h_add_lot.add_argument("--days-ago", type=float, default=0.0, help="几天前买入（默认 0）")
    p_h_add_lot.add_argument("--purchased-at", type=int, default=None, help="精确买入秒级时间戳（覆盖 --days-ago）")
    p_h_add_lot.add_argument("--note", default="", help="批次备注")
    p_h_add_lot.set_defaults(func=_cmd_holding)

    # 6. position
    p_pos = subparsers.add_parser("position", parents=[common], help="Half-Kelly + CRO 动态仓位与分批挂单计算")
    p_pos.add_argument("--item-id", type=int, required=True, help="目标饰品 ID")
    p_pos.add_argument("--budget", type=float, required=True, help="计划投入总预算（元）")
    p_pos.add_argument("--max-risk", type=float, default=5.0, help="单笔最大止损风险占比%（默认 5.0）")
    p_pos.add_argument("--horizon", choices=["short", "swing", "mid", "medium"], default=None, help="分析周期")
    p_pos.set_defaults(func=_cmd_position)

    # 7. radar
    p_radar = subparsers.add_parser("radar", parents=[common], help="查看全观察池异动与跨平台折溢价雷达")
    p_radar.add_argument("--horizon", choices=["short", "swing", "mid", "medium"], default=None, help="分析周期")
    p_radar.set_defaults(func=_cmd_radar)

    # 8. compare
    p_cmp = subparsers.add_parser("compare", parents=[common], help="同屏横向 PK 对比 2~4 款饰品")
    p_cmp.add_argument("--ids", required=True, help="逗号分隔的 2~4 个饰品 ID，例如 1,2,3")
    p_cmp.add_argument("--days", type=int, choices=[30, 60], default=30, help="对比窗口天数（30 或 60，默认 30）")
    p_cmp.add_argument("--horizon", choices=["short", "swing", "mid", "medium"], default=None, help="分析周期")
    p_cmp.set_defaults(func=_cmd_compare)

    # 9. test-webhook
    p_hook = subparsers.add_parser("test-webhook", parents=[common], help="发送单次测试通知验证多渠道 Webhook")
    p_hook.add_argument("--url", default=None, help="可选指定测试 Webhook URL/短协议（默认读取设置）")
    p_hook.set_defaults(func=_cmd_test_webhook)

    # 10. alerts
    p_alerts = subparsers.add_parser("alerts", parents=[common], help="扫描到价/T+7解锁/止盈止损提醒")
    p_alerts.add_argument("--mark-read", action="store_true", help="扫描后将全部未读提醒标为已读")
    p_alerts.add_argument("--limit", type=int, default=30, help="最多显示历史提醒条数（默认 30）")
    p_alerts.set_defaults(func=_cmd_alerts)

    # 11. serve
    p_serve = subparsers.add_parser("serve", parents=[common], help="启动本地 Web 可视化看板")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（优先级：--port > .env CS2_ALPHA_PORT > 8765）",
    )
    p_serve.add_argument("--open", action="store_true", help="就绪后自动在默认浏览器打开看板")
    p_serve.add_argument("--app-window", action="store_true", help="就绪后以无地址栏独立桌面窗口打开看板")
    p_serve.set_defaults(func=_cmd_serve)

    # 12. sync-meta
    p_sync_meta = subparsers.add_parser(
        "sync-meta",
        parents=[common],
        help="同步 ByMykel/CSGO-API 全量中文皮肤、图片与收藏品/武器箱元数据（零 SteamDT 配额消耗）",
    )
    p_sync_meta.add_argument(
        "--proxy",
        default=None,
        help="自定义 HTTP/HTTPS 代理地址（如 http://127.0.0.1:7897；传 none 禁用代理）",
    )
    p_sync_meta.add_argument(
        "--offline",
        action="store_true",
        help="仅从本地缓存 data/csgo_api_meta_cache.json 导入 SQLite，不发起外网请求",
    )
    p_sync_meta.set_defaults(func=_cmd_sync_meta)

    # 13. ledger
    p_ledger = subparsers.add_parser(
        "ledger",
        parents=[common],
        help="查看平仓复盘账本指标、近期平仓明细与历史信号 7D/14D 验证摘要",
    )
    p_ledger.add_argument("--limit", type=int, default=10, help="展示最近平仓记录条数（默认 10）")
    p_ledger.add_argument("--no-eval", action="store_true", help="跳过自动回填历史信号事后收益，直接只读汇总")
    p_ledger.set_defaults(func=_cmd_ledger)

    # 14. portfolio (F2)
    p_port = subparsers.add_parser("portfolio", parents=[common], help="组合级资金管理、集中度风控与最优分配方案")
    p_port.add_argument("--capital", type=float, default=None, help="总资金规模（元，默认读取配置或自动估算）")
    p_port.add_argument("--horizon", choices=["short", "swing", "mid", "medium"], default=None, help="分析周期")
    p_port.set_defaults(func=_cmd_portfolio)

    # 15. quota (F4)
    p_quota = subparsers.add_parser("quota", parents=[common], help="查看 SteamDT 配额消耗明细与省流引擎状态")
    p_quota.add_argument("--days", type=int, default=7, help="统计最近天数（默认 7）")
    p_quota.set_defaults(func=_cmd_quota)

    # 16. backtest (F5)
    p_bt = subparsers.add_parser("backtest", parents=[common], help="运行真实 Walk-Forward 策略回测与参数网格沙盒")
    p_bt.add_argument("--capital", type=float, default=10000.0, help="初始模拟资金（默认 10000）")
    p_bt.add_argument("--horizon", choices=["short", "swing", "mid", "medium"], default=None, help="持仓周期模板（默认读取全局配置）")
    p_bt.add_argument("--lock-days", type=int, default=8, help="T+7 锁仓天数（默认 8）")
    p_bt.add_argument("--min-score", type=float, default=68.0, help="入场评分门槛（默认 68）")
    p_bt.add_argument("--rsi-veto", type=float, default=73.0, help="RSI 过热过滤阈值（默认 73）")
    p_bt.add_argument("--tp", type=float, default=None, help="固定止盈百分比%（留空则启用 ATR 动态止盈）")
    p_bt.add_argument("--sl", type=float, default=None, help="固定止损百分比%（留空则启用 ATR 动态止损）")
    p_bt.add_argument("--max-pos", type=int, default=3, help="最大同时持仓标的数（默认 3）")
    p_bt.add_argument("--max-hold", type=int, default=None, help="最长持有天数（留空按周期模板自动设定）")
    p_bt.add_argument("--spread", type=float, default=1.5, help="买卖点差百分比%（默认 1.5）")
    p_bt.add_argument("--slippage", type=float, default=0.5, help="单边成交滑点百分比%（默认 0.5）")
    p_bt.add_argument("--no-broad", action="store_true", help="关闭大盘环境滤网")
    p_bt.add_argument("--grid", action="store_true", help="运行 4 组经典参数网格对比")
    p_bt.add_argument("--export", default=None, help="导出回测 Markdown 报告路径")
    p_bt.set_defaults(func=_cmd_backtest)

    # 17. events (F7)
    p_ev = subparsers.add_parser("events", parents=[common], help="管理 CS2 赛事/促销/版本事件日历标注")
    ev_sub = p_ev.add_subparsers(dest="events_action", required=True, title="事件操作")
    p_ev_list = ev_sub.add_parser("list", parents=[common], help="列出市场事件")
    p_ev_list.add_argument("--category", choices=["major", "sale", "update", "custom"], default=None)
    p_ev_list.set_defaults(func=_cmd_events)
    p_ev_add = ev_sub.add_parser("add", parents=[common], help="新增自定义市场事件")
    p_ev_add.add_argument("--date", required=True, help="日期 YYYY-MM-DD")
    p_ev_add.add_argument("--title", required=True, help="事件标题")
    p_ev_add.add_argument("--category", choices=["major", "sale", "update", "custom"], default="custom")
    p_ev_add.add_argument("--note", default="", help="事件影响说明")
    p_ev_add.set_defaults(func=_cmd_events)
    p_ev_del = ev_sub.add_parser("delete", parents=[common], help="删除指定事件")
    p_ev_del.add_argument("--event-id", type=int, required=True, help="事件 ID")
    p_ev_del.set_defaults(func=_cmd_events)

    # 18. backup / restore (F8)
    p_bk = subparsers.add_parser("backup", parents=[common], help="导出脱敏业务数据备份（ZIP/JSON，绝不含密钥）")
    p_bk.add_argument("--output", required=True, help="导出目标文件路径")
    p_bk.add_argument("--format", choices=["zip", "json"], default="zip", help="备份格式（默认 zip）")
    p_bk.set_defaults(func=_cmd_backup)

    p_rs = subparsers.add_parser("restore", parents=[common], help="从脱敏备份文件恢复数据（自动先热备原库）")
    p_rs.add_argument("--input", required=True, help="备份 ZIP 或 JSON 文件路径")
    p_rs.set_defaults(func=_cmd_restore)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
