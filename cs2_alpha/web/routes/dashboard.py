"""看板、大盘、单品分析、对比、雷达与报告导出路由。"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from cs2_alpha.strategy.indicators import calc_ma_system, calc_rsi_full
from cs2_alpha.strategy.signal_engine import (
    analyze_single_item,
    evaluate_broad_regime,
    normalize_horizon,
    render_signal_report_md,
)
from cs2_alpha.web.routes._helpers import (
    TZ_CN,
    _build_dashboard_settings,
    _clean_zero,
    _compute_broad_breadth,
    _extract_bj_date_close_map,
    _json_error,
    _load_daily_kline_for_item,
    _parse_int,
    _parse_item_ids_list,
    _sanitize_secret_text,
)


def build_dashboard_routes(ctx: Any) -> List[Route]:
    async def dashboard(request: Request) -> JSONResponse:
        horizon_q = request.query_params.get("horizon")
        pool_q = (request.query_params.get("pool") or "all").strip().lower()
        if pool_q not in ("all", "watch", "holding"):
            return _json_error(400, f"不支持的 pool 参数：{pool_q}")

        def _run() -> Dict[str, Any]:
            db, client, alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = normalize_horizon(horizon_q if horizon_q else settings.get("horizon"))
            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            alerts_summary = alerts.get_alerts_summary(limit=30)
            quota_sum = db.get_quota_summary(days=1)
            market_events = db.list_market_events()

            watchlist = analysis["watchlist"] if pool_q in ("all", "watch") else []
            holdings = analysis["holdings"] if pool_q in ("all", "holding") else []

            return {
                "horizon": analysis["horizon"],
                "horizon_label": analysis["horizon_label"],
                "fee_rate": analysis["fee_rate"],
                "fee_cap_cny": analysis.get("fee_cap_cny", 0.0),
                "t7_rule": analysis.get("t7_rule", "steam_midnight"),
                "analyzed_at": analysis["analyzed_at"],
                "db_write_version": db.get_write_version(),
                "settings": _build_dashboard_settings(db, client),
                "broad": analysis["broad"],
                "watchlist": watchlist,
                "holdings": holdings,
                "alerts": alerts_summary,
                "summary": analysis["summary"],
                "market_events": market_events,
                "quota_badge": {
                    "today_quota_cost": int(quota_sum.get("today_quota_cost") or 0),
                    "daily_quota_budget": int(settings.get("daily_quota_budget") or 200),
                    "batch_cooldown_remaining_sec": client.get_batch_cooldown_remaining_sec(),
                },
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def get_broad_detail(_request: Request) -> JSONResponse:
        """返回 CS2 大盘五态诊断、带 MA5/MA10/MA20 与 RSI14 序列的日 K 以及 24H 分时数据。"""

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            broad_index = db.get_broad("index")
            broad_kline_day = db.get_broad("kline_day")
            breadth = _compute_broad_breadth(db)
            broad = evaluate_broad_regime(broad_index, broad_kline_day, items_breadth=breadth)

            raw_pts = (broad_kline_day or {}).get("points") or []
            valid_pts = [p for p in raw_pts if isinstance(p, dict) and p.get("close") is not None]
            closes = [float(p["close"]) for p in valid_pts]
            ma_info = calc_ma_system(closes)
            rsi_info = calc_rsi_full(closes, 14)
            ma_series = ma_info.get("series") or {}

            ma5_series = ma_series.get("ma5") or []
            ma10_series = ma_series.get("ma10") or []
            ma20_series = ma_series.get("ma20") or []
            rsi14_series = rsi_info.get("series") or []

            return {
                "broad": broad,
                "kline_day": {
                    "granularity": (broad_kline_day or {}).get("granularity") or "day",
                    "points": valid_pts,
                    "summary": (broad_kline_day or {}).get("summary") or {},
                    "fetched_at": (broad_kline_day or {}).get("_fetched_at"),
                    "ma5": ma5_series,
                    "ma10": ma10_series,
                    "ma20": ma20_series,
                    "rsi14": rsi14_series,
                    "indicators": {
                        "ma5": ma5_series,
                        "ma10": ma10_series,
                        "ma20": ma20_series,
                        "rsi14": rsi14_series,
                    },
                },
                "intraday_24h": broad.get("intraday_24h")
                or {
                    "low": None,
                    "high": None,
                    "rebound_from_intraday_low_pct": 0.0,
                    "chg_24h_pct": 0.0,
                    "points": [],
                },
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def get_item_detail(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        horizon_q = request.query_params.get("horizon")
        granularity = (request.query_params.get("granularity") or "day").strip().lower()
        if granularity not in ("day", "hour", "week"):
            granularity = "day"

        platform = (request.query_params.get("platform") or "YOUPIN").strip().upper()
        if platform not in ("YOUPIN", "BUFF", "ALL"):
            platform = "YOUPIN"

        def _run() -> Optional[Dict[str, Any]]:
            db, _client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = normalize_horizon(horizon_q if horizon_q else settings.get("horizon"))
            return analyze_single_item(
                db,
                item_id,
                horizon=eff_horizon,
                granularity=granularity,
                platform=platform,
                include_sim_returns=False,
            )

        detail = await asyncio.to_thread(_run)
        if detail is None:
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")
        return JSONResponse(detail)

    async def get_item_snapshots(request: Request) -> JSONResponse:
        """返回指定饰品的历史盘口快照序列（按 special_style 隔离，captured_at 升序）。"""
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        raw_limit = request.query_params.get("limit")
        limit = 60
        if raw_limit is not None:
            parsed_limit, lim_err = _parse_int(raw_limit, "limit", allow_none=False)
            if lim_err or parsed_limit is None or parsed_limit < 1 or parsed_limit > 365:
                return _json_error(400, "参数 limit 必须是 1 ~ 365 之间的整数。")
            limit = parsed_limit

        def _run() -> Optional[Dict[str, Any]]:
            db, _client, _alerts = ctx.ensure_initialized()
            item = db.get_watchlist_item(item_id)
            if not item:
                return None

            style = str(item.get("special_style") or "").strip()
            raw_snaps = db.get_price_snapshots(item["market_hash_name"], limit=limit, special_style=style)
            dynamics = db.get_snapshot_dynamics(item["market_hash_name"], special_style=style)
            snapshots: List[Dict[str, Any]] = []
            for s in raw_snaps:
                yp_sell = s.get("youpin_sell")
                yp_bid = s.get("youpin_bid")
                if yp_bid is not None and (yp_bid <= 0 or (yp_sell is not None and yp_sell > 0 and yp_bid > yp_sell)):
                    yp_bid = None
                snapshots.append(
                    {
                        "captured_at": s.get("captured_at"),
                        "youpin_sell": yp_sell,
                        "youpin_sell_cnt": s.get("youpin_sell_cnt"),
                        "youpin_bid": yp_bid,
                        "youpin_bid_cnt": s.get("youpin_bid_cnt"),
                        "buff_sell": s.get("buff_sell"),
                        "buff_sell_cnt": s.get("buff_sell_cnt"),
                        "total_cn_sell_cnt": s.get("total_cn_sell_cnt"),
                    }
                )

            count = len(snapshots)
            if count == 0:
                hint = "暂无盘口快照记录，请先刷新行情后即可展示在售量 vs 求购量趋势。"
            elif count == 1:
                hint = "当前仅有 1 条盘口快照，开启后台定时巡检或多次刷新后即可展示在售量 vs 求购量趋势。"
            else:
                hint = f"已采集 {count} 条盘口快照，可对比悠悠在售量与求购量变化趋势。"

            return {
                "item_id": item_id,
                "market_hash_name": item["market_hash_name"],
                "special_style": style,
                "label_cn": item["label_cn"],
                "count": count,
                "has_trend": count >= 2,
                "hint": hint,
                "dynamics": dynamics,
                "snapshots": snapshots,
            }

        payload = await asyncio.to_thread(_run)
        if payload is None:
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")
        return JSONResponse(payload)

    async def compare_items(request: Request) -> JSONResponse:
        """同屏横向 PK 对比（只读）：北京时间日历日对齐归一化收益曲线、大盘叠加与五因子指标。"""
        raw_ids = (request.query_params.get("ids") or "").strip()
        if not raw_ids:
            return _json_error(400, "参数 ids 不能为空，需提供 2~4 个饰品 ID（逗号分隔）。")

        unique_ids: List[int] = []
        seen_ids: set[int] = set()
        for token in raw_ids.split(","):
            s = token.strip()
            if not s:
                return _json_error(400, "参数 ids 格式无效，不能包含空条目。")
            iv, i_err = _parse_int(s, "ids")
            if i_err or iv is None or iv <= 0:
                return _json_error(400, f"参数 ids 包含非法 ID：{s}")
            if iv not in seen_ids:
                seen_ids.add(iv)
                unique_ids.append(iv)

        if not (2 <= len(unique_ids) <= 4):
            return _json_error(400, f"去重后的对比标的数必须为 2~4 个，当前为 {len(unique_ids)} 个。")

        raw_days = request.query_params.get("days")
        days = 30
        if raw_days is not None:
            parsed_days, d_err = _parse_int(raw_days, "days", allow_none=False)
            if d_err or parsed_days not in (30, 60):
                return _json_error(400, "参数 days 仅支持 30 或 60。")
            days = parsed_days

        raw_horizon = request.query_params.get("horizon")
        horizon_arg: Optional[str] = None
        if raw_horizon is not None and raw_horizon.strip() != "":
            h_str = raw_horizon.strip().lower()
            if h_str not in ("short", "swing", "mid", "medium"):
                return _json_error(400, f"不支持的周期参数 horizon：{h_str}")
            horizon_arg = normalize_horizon(h_str)

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = horizon_arg or normalize_horizon(settings.get("horizon"))

            for iid in unique_ids:
                if db.get_watchlist_item(iid) is None:
                    return 404, f"未找到 ID={iid} 的饰品条目。"

            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            analyzed_by_id: Dict[int, Dict[str, Any]] = {
                int(it["id"]): it for it in (analysis["watchlist"] + analysis["holdings"])
            }

            item_date_maps: Dict[int, Dict[str, float]] = {}
            item_raw_counts: Dict[int, int] = {}
            all_dates_set: set[str] = set()

            for iid in unique_ids:
                it = analyzed_by_id.get(iid)
                if it is None:
                    return 404, f"未找到 ID={iid} 的饰品条目。"
                kline = _load_daily_kline_for_item(db, it["market_hash_name"], it.get("special_style") or "")
                pts = (kline or {}).get("points") or []
                dmap = _extract_bj_date_close_map(pts, max_points=days)
                item_date_maps[iid] = dmap
                item_raw_counts[iid] = len(dmap)
                all_dates_set.update(dmap.keys())

            dates = sorted(all_dates_set)

            broad_kline_day = db.get_broad("kline_day")
            broad_pts = (broad_kline_day or {}).get("points") or []
            broad_date_map = _extract_bj_date_close_map(broad_pts, max_points=None)
            first_broad_date = next((d for d in dates if d in broad_date_map), None)
            if first_broad_date is None:
                broad_series: List[Optional[float]] = [None] * len(dates)
            else:
                broad_base = broad_date_map[first_broad_date]
                broad_series = []
                for d in dates:
                    c = broad_date_map.get(d)
                    if c is None:
                        broad_series.append(None)
                    else:
                        broad_series.append(_clean_zero((c / broad_base - 1.0) * 100.0, 2))

            compare_items_out: List[Dict[str, Any]] = []
            for iid in unique_ids:
                it = analyzed_by_id[iid]
                dmap = item_date_maps[iid]
                insufficient = bool(it.get("data_insufficient")) or item_raw_counts[iid] < 2

                if insufficient:
                    returns: List[Optional[float]] = [None] * len(dates)
                    period_return_pct: Optional[float] = None
                else:
                    first_item_date = next((d for d in dates if d in dmap), None)
                    if first_item_date is None:
                        returns = [None] * len(dates)
                        period_return_pct = None
                        insufficient = True
                    else:
                        base_close = dmap[first_item_date]
                        returns = []
                        last_valid_ret: Optional[float] = None
                        for d in dates:
                            c = dmap.get(d)
                            if c is None:
                                returns.append(None)
                            else:
                                val = _clean_zero((c / base_close - 1.0) * 100.0, 2)
                                returns.append(val)
                                last_valid_ret = val
                        period_return_pct = last_valid_ret

                factors_obj = it.get("factors") or {}
                final_factors = factors_obj.get("final_scores") or factors_obj.get("raw_scores") or {}
                lv = it.get("levels") or {}
                ms = it.get("market_snapshot") or {}

                yp_sell = ms.get("youpin_sell")
                bf_sell = ms.get("buff_sell")
                if yp_sell and bf_sell and float(bf_sell) > 0:
                    yp_vs_buff_pct: Optional[float] = _clean_zero(
                        (float(yp_sell) - float(bf_sell)) / float(bf_sell) * 100.0, 2
                    )
                else:
                    yp_vs_buff_pct = (factors_obj.get("metrics") or {}).get("yp_vs_buff_pct")

                boll_bw = ((it.get("indicators_summary") or {}).get("boll") or {}).get("bandwidth_pct")
                cp_phase = (it.get("changepoints") or {}).get("current_phase")

                compare_items_out.append(
                    {
                        "id": iid,
                        "pool": it.get("pool"),
                        "label_cn": it.get("label_cn"),
                        "market_hash_name": it.get("market_hash_name"),
                        "data_insufficient": insufficient,
                        "returns": returns,
                        "period_return_pct": period_return_pct,
                        "current_price": it.get("current_price"),
                        "total_score": it.get("total_score"),
                        "qlib_composite": factors_obj.get("qlib_composite", 0.0),
                        "factors": final_factors,
                        "levels": {
                            "buy_low": lv.get("buy_low"),
                            "buy_high": lv.get("buy_high"),
                            "t1_price": lv.get("t1_price"),
                            "t1_net_pct": lv.get("t1_net_pct"),
                            "stop_loss": lv.get("stop_loss"),
                            "stop_loss_net_pct": lv.get("stop_loss_net_pct"),
                            "net_rr_ratio": lv.get("net_rr_ratio"),
                            "spot_net_rr_ratio": lv.get("spot_net_rr_ratio"),
                        },
                        "market_snapshot": {
                            "youpin_sell_cnt": ms.get("youpin_sell_cnt"),
                            "youpin_bid_cnt": ms.get("youpin_bid_cnt"),
                            "youpin_spread_pct": ms.get("youpin_spread_pct"),
                            "yp_vs_buff_pct": yp_vs_buff_pct,
                        },
                        "boll_bandwidth_pct": boll_bw,
                        "risk_veto_triggered": bool((it.get("risk_veto") or {}).get("triggered")),
                        "current_phase": cp_phase,
                        "skin_meta": it.get("skin_meta"),
                    }
                )

            return 200, {
                "days": days,
                "horizon": eff_horizon,
                "dates": dates,
                "broad_series": broad_series,
                "items": compare_items_out,
            }

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def get_radar(request: Request) -> JSONResponse:
        """全观察池异动与跨平台折溢价雷达（只读）：聚合四大排行榜。"""
        raw_horizon = request.query_params.get("horizon")
        horizon_arg: Optional[str] = None
        if raw_horizon is not None and raw_horizon.strip() != "":
            h_str = raw_horizon.strip().lower()
            if h_str not in ("short", "swing", "mid", "medium"):
                return _json_error(400, f"不支持的周期参数 horizon：{h_str}")
            horizon_arg = normalize_horizon(h_str)

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = horizon_arg or normalize_horizon(settings.get("horizon"))
            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            watchlist = analysis["watchlist"]

            youpin_vs_buff_discount: List[Dict[str, Any]] = []
            boll_squeeze: List[Dict[str, Any]] = []
            nearest_buy_zone: List[Dict[str, Any]] = []
            avg7_deviation: List[Dict[str, Any]] = []

            for it in watchlist:
                if it.get("data_insufficient"):
                    continue

                base_entry = {
                    "id": it["id"],
                    "label_cn": it["label_cn"],
                    "market_hash_name": it["market_hash_name"],
                    "skin_meta": it.get("skin_meta"),
                    "current_price": it.get("current_price"),
                    "total_score": it.get("total_score"),
                    "signal_tier": it.get("signal_tier"),
                    "signal_label": it.get("signal_label"),
                    "risk_veto_triggered": bool((it.get("risk_veto") or {}).get("triggered")),
                }

                ms = it.get("market_snapshot") or {}
                factors_metrics = (it.get("factors") or {}).get("metrics") or {}
                lv = it.get("levels") or {}
                ind_sum = it.get("indicators_summary") or {}
                boll_latest = ind_sum.get("boll") or {}
                cp = it.get("current_price")

                yp_sell = ms.get("youpin_sell")
                bf_sell = ms.get("buff_sell")
                yp_vs_buff_pct = factors_metrics.get("yp_vs_buff_pct")
                if yp_vs_buff_pct is None and yp_sell and bf_sell and float(bf_sell) > 0:
                    yp_vs_buff_pct = _clean_zero((float(yp_sell) - float(bf_sell)) / float(bf_sell) * 100.0, 2)
                if yp_vs_buff_pct is not None:
                    youpin_vs_buff_discount.append(
                        {
                            **base_entry,
                            "youpin_sell": yp_sell,
                            "buff_sell": bf_sell,
                            "yp_vs_buff_pct": float(yp_vs_buff_pct),
                            "youpin_sell_cnt": ms.get("youpin_sell_cnt"),
                            "buff_sell_cnt": ms.get("buff_sell_cnt"),
                        }
                    )

                bw_pct = boll_latest.get("bandwidth_pct")
                if bw_pct is not None:
                    boll_squeeze.append(
                        {
                            **base_entry,
                            "boll_bandwidth_pct": float(bw_pct),
                            "bw_percentile_30d": boll_latest.get("bw_percentile_30d"),
                            "squeeze_hint": boll_latest.get("squeeze_hint"),
                            "boll_mid": boll_latest.get("mid"),
                            "boll_upper": boll_latest.get("upper"),
                            "boll_lower": boll_latest.get("lower"),
                        }
                    )

                buy_low = lv.get("buy_low")
                buy_high = lv.get("buy_high")
                if cp is not None and float(cp) > 0 and buy_high is not None and float(buy_high) > 0:
                    dist_pct = _clean_zero((float(cp) - float(buy_high)) / float(buy_high) * 100.0, 2)
                    abs_dist_pct = _clean_zero(abs(dist_pct), 2)
                    in_buy_zone = bool(buy_low is not None and float(buy_low) <= float(cp) <= float(buy_high))
                    nearest_buy_zone.append(
                        {
                            **base_entry,
                            "buy_low": buy_low,
                            "buy_high": buy_high,
                            "dist_to_buy_high_pct": dist_pct,
                            "abs_dist_to_buy_high_pct": abs_dist_pct,
                            "in_buy_zone": in_buy_zone,
                            "net_rr_ratio": lv.get("net_rr_ratio"),
                        }
                    )

                avg7_price = ms.get("avg_7d_youpin") or ms.get("avg_7d_all")
                vs_avg7_pct = factors_metrics.get("vs_avg7_pct")
                if vs_avg7_pct is None and cp is not None and float(cp) > 0 and avg7_price and float(avg7_price) > 0:
                    vs_avg7_pct = _clean_zero((float(cp) - float(avg7_price)) / float(avg7_price) * 100.0, 2)
                if vs_avg7_pct is not None:
                    avg7_deviation.append(
                        {
                            **base_entry,
                            "avg_7d_price": avg7_price,
                            "vs_avg7_pct": float(vs_avg7_pct),
                            "abs_vs_avg7_pct": _clean_zero(abs(float(vs_avg7_pct)), 2),
                        }
                    )

            youpin_vs_buff_discount.sort(key=lambda x: (x["yp_vs_buff_pct"], x["id"]))
            boll_squeeze.sort(key=lambda x: (x["boll_bandwidth_pct"], x["id"]))
            nearest_buy_zone.sort(key=lambda x: (x["abs_dist_to_buy_high_pct"], x["id"]))
            avg7_deviation.sort(key=lambda x: (-x["abs_vs_avg7_pct"], x["id"]))

            return {
                "horizon": eff_horizon,
                "horizon_label": analysis["horizon_label"],
                "analyzed_at": analysis["analyzed_at"],
                "watch_count": len(watchlist),
                "youpin_vs_buff_discount": youpin_vs_buff_discount,
                "boll_squeeze": boll_squeeze,
                "nearest_buy_zone": nearest_buy_zone,
                "avg7_deviation": avg7_deviation,
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def export_report(request: Request) -> Response:
        horizon_q = request.query_params.get("horizon")

        def _run() -> str:
            db, client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = normalize_horizon(horizon_q if horizon_q else settings.get("horizon"))
            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            return _sanitize_secret_text(render_signal_report_md(analysis), client)

        md_text = await asyncio.to_thread(_run)
        return Response(
            content=md_text,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="latest_signal_report.md"'},
        )

    return [
        Route("/api/dashboard", endpoint=dashboard, methods=["GET"]),
        Route("/api/broad", endpoint=get_broad_detail, methods=["GET"]),
        Route("/api/item/{item_id:int}/snapshots", endpoint=get_item_snapshots, methods=["GET"]),
        Route("/api/items/{item_id:int}/snapshots", endpoint=get_item_snapshots, methods=["GET"]),
        Route("/api/items/{item_id:int}", endpoint=get_item_detail, methods=["GET"]),
        Route("/api/compare", endpoint=compare_items, methods=["GET"]),
        Route("/api/radar", endpoint=get_radar, methods=["GET"]),
        Route("/api/export/report", endpoint=export_report, methods=["GET"]),
    ]
