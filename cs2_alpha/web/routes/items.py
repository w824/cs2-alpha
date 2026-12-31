"""自选池解析、导入、编辑、删除与行情刷新路由。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from cs2_alpha.ai_analyst import get_ai_api_key, run_item_ai_review, sanitize_ai_text
from cs2_alpha.data.resolver import ItemResolver
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTQuotaError
from cs2_alpha.strategy.signal_engine import (
    analyze_market_snapshot,
    analyze_single_item,
    normalize_horizon,
    sync_and_archive_signal_report,
)
from cs2_alpha.web.routes._helpers import (
    _json_error,
    _parse_float,
    _parse_int,
    _parse_item_ids_list,
    _parse_ts_seconds,
    _read_json_body,
    _sanitize_secret_text,
)


def build_items_routes(ctx: Any) -> List[Route]:
    async def resolve_items(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_text = body.get("raw_text")
        if raw_text is None or not isinstance(raw_text, str):
            return _json_error(400, "字段 raw_text 必须是字符串。")
        default_group = str(body.get("default_group") or "").strip()

        def _run() -> Dict[str, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            resolver = ItemResolver(db, client)
            try:
                results = resolver.resolve_batch(raw_text, default_group=default_group)
            except SteamDTQuotaError:
                resolver.quota_exceeded = True
                results = []
            return {"results": results, "quota_exceeded": resolver.quota_exceeded}

        return JSONResponse(await asyncio.to_thread(_run))

    async def import_items(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        items = body.get("items")
        if not isinstance(items, list) or not items:
            return _json_error(400, "items 必须是非空饰品列表。")

        auto_fetch = bool(body.get("auto_fetch", False))
        validated_rows: List[Dict[str, Any]] = []
        now_ts = int(time.time())

        for idx, raw_it in enumerate(items):
            if not isinstance(raw_it, dict):
                return _json_error(400, f"第 {idx + 1} 条饰品格式无效。")

            mhn = str(raw_it.get("market_hash_name") or raw_it.get("marketHashName") or "").strip()
            if not mhn:
                return _json_error(400, f"第 {idx + 1} 条缺少 market_hash_name。")

            pool = str(raw_it.get("pool") or "watch").strip().lower()
            if pool not in ("watch", "holding"):
                return _json_error(400, f"第 {idx + 1} 条 pool 参数非法：{pool}。")

            label_cn = str(raw_it.get("label_cn") or raw_it.get("name") or mhn).strip()
            group_name = str(raw_it.get("group_name") or "").strip()
            special_style = str(raw_it.get("special_style") or raw_it.get("specialStyle") or "").strip()
            user_note = str(raw_it.get("user_note") or "").strip()

            note_ref, err = _parse_float(raw_it.get("note_ref_price"), "note_ref_price", allow_none=True)
            if err:
                return _json_error(400, f"第 {idx + 1} 条：{err}")

            alert_low, err = _parse_float(raw_it.get("alert_low"), "alert_low", allow_none=True)
            if err:
                return _json_error(400, f"第 {idx + 1} 条：{err}")
            if alert_low is not None and alert_low <= 0:
                return _json_error(400, f"第 {idx + 1} 条：提醒下轨 alert_low 必须大于 0。")

            alert_high, err = _parse_float(raw_it.get("alert_high"), "alert_high", allow_none=True)
            if err:
                return _json_error(400, f"第 {idx + 1} 条：{err}")
            if alert_high is not None and alert_high <= 0:
                return _json_error(400, f"第 {idx + 1} 条：提醒上轨 alert_high 必须大于 0。")

            if alert_low is not None and alert_high is not None and alert_low >= alert_high:
                return _json_error(400, f"第 {idx + 1} 条：alert_low 必须小于 alert_high。")

            cost_price: Optional[float] = None
            quantity = 1
            purchased_at: Optional[int] = None

            if pool == "holding":
                cost_price, err = _parse_float(raw_it.get("cost_price"), "cost_price", allow_none=False)
                if err or cost_price is None or cost_price <= 0:
                    return _json_error(400, f"第 {idx + 1} 条：导入持仓池时 cost_price 必须大于 0。")

                qty_raw = raw_it.get("quantity", 1)
                qty_val, err = _parse_int(qty_raw, "quantity", allow_none=False)
                if err or qty_val is None or qty_val < 1:
                    return _json_error(400, f"第 {idx + 1} 条：导入持仓池时 quantity 必须 >= 1。")
                quantity = qty_val

                pat_val, err = _parse_int(raw_it.get("purchased_at"), "purchased_at", allow_none=True)
                if err:
                    return _json_error(400, f"第 {idx + 1} 条：{err}")
                if pat_val is not None and pat_val <= 0:
                    return _json_error(400, f"第 {idx + 1} 条：purchased_at 必须为正整数时间戳。")
                purchased_at = pat_val if pat_val is not None else now_ts
            else:
                if raw_it.get("cost_price") is not None:
                    cost_price, err = _parse_float(raw_it.get("cost_price"), "cost_price", allow_none=True)
                    if err or (cost_price is not None and cost_price <= 0):
                        return _json_error(400, f"第 {idx + 1} 条：cost_price 必须大于 0。")
                if raw_it.get("quantity") is not None:
                    qty_val, err = _parse_int(raw_it.get("quantity"), "quantity", allow_none=True)
                    if err or (qty_val is not None and qty_val < 1):
                        return _json_error(400, f"第 {idx + 1} 条：quantity 必须 >= 1。")
                    if qty_val is not None:
                        quantity = qty_val

            validated_rows.append(
                {
                    "pool": pool,
                    "group_name": group_name or ("我的持仓" if pool == "holding" else "默认观察"),
                    "label_cn": label_cn,
                    "market_hash_name": mhn,
                    "special_style": special_style,
                    "note_ref_price": note_ref,
                    "cost_price": cost_price,
                    "purchased_at": purchased_at,
                    "quantity": quantity,
                    "user_note": user_note,
                    "alert_low": alert_low,
                    "alert_high": alert_high,
                }
            )

        def _run() -> Dict[str, Any]:
            db, client, alerts = ctx.ensure_initialized()
            imported_ids: List[int] = []
            catalog_entries: List[Dict[str, str]] = []
            for row in validated_rows:
                catalog_entries.append({"marketHashName": row["market_hash_name"], "name": row["label_cn"]})
                item_id = db.upsert_watchlist_item(**row)
                imported_ids.append(item_id)
            db.upsert_catalog_items(catalog_entries)

            quota_exceeded = False
            fetch_note = "已完成本地入库。"
            new_alerts_count = 0

            if auto_fetch:
                if client.has_api_key():
                    acquired = ctx.refresh_lock.acquire(blocking=False)
                    if not acquired:
                        fetch_note = f"已本地入库 {len(imported_ids)} 项（当前已有刷新任务执行中，跳过并发拉取）。"
                    else:
                        try:
                            refresh_res = client.refresh_watchlist_items(item_ids=imported_ids, refresh_mode="full")
                            quota_exceeded = bool(refresh_res.get("quota_exceeded"))
                            if quota_exceeded:
                                fetch_note = f"已导入 {len(imported_ids)} 项，但刷新时触发 SteamDT 配额上限，已保留已获取数据。"
                            else:
                                fetch_note = f"已导入 {len(imported_ids)} 项并刷新最新行情（成功 {refresh_res.get('refreshed', 0)} 项）。"
                            analysis = analyze_market_snapshot(db, persist_signals=True)
                            new_alerts = alerts.evaluate_alerts(analysis)
                            new_alerts_count = len(new_alerts or [])
                        except SteamDTQuotaError:
                            quota_exceeded = True
                            fetch_note = f"已导入 {len(imported_ids)} 项，但刷新触发 SteamDT 配额上限，已立即中止后续拉取。"
                        except Exception as exc:
                            fetch_note = (
                                f"已导入 {len(imported_ids)} 项，但自动拉取行情失败：{_sanitize_secret_text(str(exc), client)}"
                            )
                        finally:
                            ctx.refresh_lock.release()
                else:
                    fetch_note = f"已导入 {len(imported_ids)} 项（未配置 STEAMDT_API_KEY，跳过自动行情刷新）。"

            ctx.broadcast_event("items_imported", new_alerts_count=new_alerts_count)
            return {
                "imported_ids": imported_ids,
                "count": len(imported_ids),
                "fetch_note": fetch_note,
                "quota_exceeded": quota_exceeded,
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def batch_delete_items(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        item_ids, ids_err = _parse_item_ids_list(body.get("item_ids"), "item_ids")
        if ids_err or item_ids is None:
            return _json_error(400, ids_err or "item_ids 参数无效。")

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            deleted_count = db.batch_delete_watchlist_items(item_ids)
            ctx.broadcast_event("batch_deleted")
            return {"ok": True, "deleted_count": deleted_count}

        return JSONResponse(await asyncio.to_thread(_run))

    async def batch_group_items(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        item_ids, ids_err = _parse_item_ids_list(body.get("item_ids"), "item_ids")
        if ids_err or item_ids is None:
            return _json_error(400, ids_err or "item_ids 参数无效。")

        raw_group = body.get("group_name")
        if not isinstance(raw_group, str) or not raw_group.strip():
            return _json_error(400, "字段 group_name 必须是非空字符串。")
        group_name = raw_group.strip()

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            updated_count = db.batch_update_watchlist_group(item_ids, group_name)
            ctx.broadcast_event("batch_grouped")
            return {"ok": True, "updated_count": updated_count, "group_name": group_name}

        return JSONResponse(await asyncio.to_thread(_run))

    async def patch_item(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        def _run() -> tuple[int, Any]:
            db, _client, alerts = ctx.ensure_initialized()
            existing = db.get_watchlist_item(item_id)
            if not existing:
                return 404, f"未找到 ID={item_id} 的饰品条目。"

            fields: Dict[str, Any] = {}

            if "pool" in body:
                pool_val = str(body["pool"] or "").strip().lower()
                if pool_val not in ("watch", "holding"):
                    return 400, f"非法的池子类型：{pool_val}"
                fields["pool"] = pool_val

            eff_pool = fields.get("pool", existing["pool"])

            for str_field in ("group_name", "label_cn", "special_style", "user_note"):
                if str_field in body and body[str_field] is not None:
                    fields[str_field] = str(body[str_field]).strip()

            if "label_cn" in fields and not fields["label_cn"]:
                return 400, "饰品展示名称 label_cn 不能为空。"

            if "note_ref_price" in body:
                ref_val, r_err = _parse_float(body["note_ref_price"], "note_ref_price", allow_none=True)
                if r_err:
                    return 400, r_err
                if ref_val is not None and ref_val < 0:
                    return 400, "参考价 note_ref_price 不能为负数。"
                fields["note_ref_price"] = ref_val

            if "cost_price" in body:
                cost_val, c_err = _parse_float(body["cost_price"], "cost_price", allow_none=True)
                if c_err:
                    return 400, c_err
                if cost_val is None or cost_val <= 0:
                    return 400, "买入成本 cost_price 必须大于 0。"
                fields["cost_price"] = cost_val
            elif eff_pool == "holding":
                cur_cost = existing.get("cost_price")
                if cur_cost is None or float(cur_cost) <= 0:
                    return 400, "持仓池条目的买入成本 cost_price 必须大于 0。"

            if "quantity" in body:
                qty_val, q_err = _parse_int(body["quantity"], "quantity", allow_none=True)
                if q_err or qty_val is None or qty_val < 1:
                    return 400, "持仓数量 quantity 必须 >= 1。"
                fields["quantity"] = qty_val
            else:
                cur_qty = existing.get("quantity")
                if cur_qty is not None and int(cur_qty) < 1:
                    return 400, "持仓数量 quantity 必须 >= 1。"

            if "purchased_at" in body:
                pat_val, p_err = _parse_int(body["purchased_at"], "purchased_at", allow_none=True)
                if p_err:
                    return 400, p_err
                if pat_val is not None and pat_val <= 0:
                    return 400, "purchased_at 必须为正整数时间戳。"
                if pat_val is None:
                    if eff_pool == "holding":
                        fields["purchased_at"] = int(time.time())
                else:
                    fields["purchased_at"] = pat_val
            elif eff_pool == "holding":
                cur_pat = existing.get("purchased_at")
                if cur_pat is None or int(cur_pat) <= 0:
                    fields["purchased_at"] = int(time.time())

            if "alert_low" in body:
                low_val, l_err = _parse_float(body["alert_low"], "alert_low", allow_none=True)
                if l_err:
                    return 400, l_err
                if low_val is not None and low_val <= 0:
                    return 400, "低吸提醒下轨 alert_low 必须大于 0。"
                fields["alert_low"] = low_val

            if "alert_high" in body:
                high_val, h_err = _parse_float(body["alert_high"], "alert_high", allow_none=True)
                if h_err:
                    return 400, h_err
                if high_val is not None and high_val <= 0:
                    return 400, "止盈提醒上轨 alert_high 必须大于 0。"
                fields["alert_high"] = high_val

            eff_low = fields["alert_low"] if "alert_low" in fields else existing.get("alert_low")
            eff_high = fields["alert_high"] if "alert_high" in fields else existing.get("alert_high")
            if eff_low is not None and eff_high is not None and float(eff_low) >= float(eff_high):
                return 400, "低吸提醒下轨 alert_low 必须小于止盈提醒上轨 alert_high。"

            try:
                updated = db.update_watchlist_item(item_id, fields)
            except sqlite3.IntegrityError:
                return 409, "目标池中已存在相同饰品与特殊款式，无法重复保存（409 冲突）。"

            if not updated:
                return 404, f"未找到 ID={item_id} 的饰品条目。"

            new_alerts_cnt = 0
            try:
                new_alerts = alerts.evaluate_alerts(analyze_market_snapshot(db, persist_signals=False))
                new_alerts_cnt = len(new_alerts or [])
            except Exception:
                pass
            ctx.broadcast_event("item_updated", new_alerts_count=new_alerts_cnt)
            return 200, {"ok": True, "item": updated}

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def delete_item(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        def _run() -> bool:
            db, _client, _alerts = ctx.ensure_initialized()
            deleted = db.delete_watchlist_item(item_id)
            if deleted:
                ctx.broadcast_event("item_deleted")
            return deleted

        if not await asyncio.to_thread(_run):
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")
        return JSONResponse({"ok": True, "deleted_id": item_id})

    async def refresh_market(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_ids = body.get("item_ids")
        item_ids: Optional[List[int]] = None
        if raw_ids is not None:
            if not isinstance(raw_ids, list):
                return _json_error(400, "item_ids 必须是整数数组。")
            item_ids = []
            for v in raw_ids:
                iv, i_err = _parse_int(v, "item_ids[]")
                if i_err or iv is None or iv <= 0:
                    return _json_error(400, f"item_ids 包含非法条目：{v}")
                item_ids.append(iv)

        raw_mode = body.get("mode") or body.get("refresh_mode") or "full"
        if not isinstance(raw_mode, str) or raw_mode.strip().lower() not in ("prices", "prices_only", "incremental", "full"):
            return _json_error(400, f"不支持的刷新模式：{raw_mode}")
        eff_mode = raw_mode.strip().lower()

        def _run() -> tuple[int, Any]:
            db, client, alerts = ctx.ensure_initialized()
            if not client.has_api_key():
                return 400, "未配置 STEAMDT_API_KEY，请先在系统设置中填写并保存 API Key 后再刷新。"

            if not ctx.refresh_lock.acquire(blocking=False):
                return 409, "已有行情刷新任务正在执行中，请勿重复并发刷新。"

            try:
                try:
                    res = client.refresh_watchlist_items(item_ids=item_ids, refresh_mode=eff_mode)
                except SteamDTAuthError as exc:
                    return 401, f"SteamDT 鉴权失败：{_sanitize_secret_text(str(exc), client)}"
                except SteamDTQuotaError as exc:
                    res = {
                        "refreshed": 0,
                        "total_targets": len(item_ids) if item_ids is not None else len(db.list_watchlist()),
                        "errors": [_sanitize_secret_text(str(exc), client)],
                        "quota_exceeded": True,
                        "refresh_mode": eff_mode,
                    }

                analysis = analyze_market_snapshot(db, persist_signals=True)
                new_alerts = alerts.evaluate_alerts(analysis)
                report_paths: Dict[str, str] = {}
                try:
                    report_paths = sync_and_archive_signal_report(
                        db,
                        analysis,
                        client=client,
                        reports_dir=ctx.reports_dir,
                    )
                except Exception:
                    report_paths = {}

                quota_exceeded = bool(res.get("quota_exceeded", False))
                network_error = bool(res.get("network_error", False))
                clean_errors = [_sanitize_secret_text(str(e), client) for e in (res.get("errors") or [])]
                ctx.broadcast_event("market_refreshed", new_alerts_count=len(new_alerts))

                return 200, {
                    "ok": (not quota_exceeded) and (not network_error or int(res.get("refreshed", 0)) > 0),
                    "refresh_mode": str(res.get("refresh_mode") or eff_mode),
                    "refreshed": int(res.get("refreshed", 0)),
                    "total_targets": int(res.get("total_targets", 0)),
                    "errors": clean_errors,
                    "quota_exceeded": quota_exceeded,
                    "network_error": network_error,
                    "skipped_kline": int(res.get("skipped_kline", 0)),
                    "skipped_avg": int(res.get("skipped_avg", 0)),
                    "new_alerts_count": len(new_alerts),
                    "report_paths": report_paths,
                }
            finally:
                ctx.refresh_lock.release()

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def get_item_ai_review(request: Request) -> JSONResponse:
        """获取指定饰品最近一次持久化的 AI 深度研判结果。"""
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        def _run() -> Optional[Dict[str, Any]]:
            db, _client, _alerts = ctx.ensure_initialized()
            if not db.get_watchlist_item(item_id):
                return None
            latest = db.get_latest_ai_review(item_id)
            if latest is None:
                return {"has_review": False, "item_id": item_id, "review": None}
            return {"has_review": True, **latest}

        payload = await asyncio.to_thread(_run)
        if payload is None:
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")
        return JSONResponse(payload)

    async def post_item_ai_review(request: Request) -> JSONResponse:
        """触发单品 AI 深度研判（支持 auto 实时大模型 / offline 本地规则深度研判，不消耗 SteamDT 配额）。"""
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_mode = str(body.get("mode") or "auto").strip().lower()
        if raw_mode not in ("auto", "offline"):
            return _json_error(400, f"不支持的研判模式 mode：{raw_mode}")

        raw_horizon = body.get("horizon")
        horizon_arg: Optional[str] = None
        if raw_horizon is not None and str(raw_horizon).strip() != "":
            h_str = str(raw_horizon).strip().lower()
            if h_str not in ("short", "swing", "mid", "medium"):
                return _json_error(400, f"不支持的评估周期 horizon：{h_str}")
            horizon_arg = normalize_horizon(h_str)

        raw_intel = body.get("external_intel")
        external_intel = str(raw_intel or "").strip()[:300]

        def _run() -> tuple[int, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = horizon_arg or normalize_horizon(settings.get("horizon"))
            detail = analyze_single_item(
                db,
                item_id,
                horizon=eff_horizon,
                granularity="day",
                platform="YOUPIN",
                include_sim_returns=False,
            )
            if detail is None:
                return 404, f"未找到 ID={item_id} 的饰品条目。"
            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            res = run_item_ai_review(
                db,
                detail,
                analysis,
                env_path=client.env_path,
                force_offline=(raw_mode == "offline"),
                external_intel=external_intel,
            )
            ai_key = get_ai_api_key(client.env_path)
            if res.get("error"):
                res["error"] = _sanitize_secret_text(sanitize_ai_text(str(res["error"]), ai_key), client)
            return 200, res

        sc, payload = await asyncio.to_thread(_run)
        if sc != 200:
            return _json_error(sc, str(payload))
        return JSONResponse(payload)

    return [
        Route("/api/items/resolve", endpoint=resolve_items, methods=["POST"]),
        Route("/api/items/import", endpoint=import_items, methods=["POST"]),
        Route("/api/items/batch-delete", endpoint=batch_delete_items, methods=["POST"]),
        Route("/api/items/batch-group", endpoint=batch_group_items, methods=["POST"]),
        Route("/api/items/{item_id:int}/ai-review", endpoint=get_item_ai_review, methods=["GET"]),
        Route("/api/items/{item_id:int}/ai-review", endpoint=post_item_ai_review, methods=["POST"]),
        Route("/api/items/{item_id:int}", endpoint=patch_item, methods=["PATCH"]),
        Route("/api/items/{item_id:int}", endpoint=delete_item, methods=["DELETE"]),
        Route("/api/refresh", endpoint=refresh_market, methods=["POST"]),
    ]
