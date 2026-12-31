"""系统设置、定时调度、元数据同步、告警、配额与备份恢复路由。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from cs2_alpha.ai_analyst import (
    AI_PROVIDER_PRESETS,
    clear_ai_api_key_in_env,
    get_ai_api_key,
    mask_ai_api_key,
    save_ai_api_key_to_env,
    sanitize_ai_text,
    test_ai_connection,
)
from cs2_alpha.alerts import is_supported_webhook_url, mask_webhook_url, send_webhook_detailed
from cs2_alpha.data.csgo_api_metadata import (
    DEFAULT_META_CACHE_PATH,
    load_meta_cache_into_db,
    sync_csgo_api_metadata,
)
from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, normalize_horizon
from cs2_alpha.web.routes._helpers import (
    APP_NAME,
    TZ_CN,
    _sanitize_proxy_display,
    _build_settings_response,
    _is_masked_api_key,
    _is_masked_placeholder,
    _json_error,
    _parse_float,
    _parse_int,
    _read_json_body,
    _sanitize_secret_text,
)


def build_admin_routes(ctx: Any) -> List[Route]:
    async def get_settings(_request: Request) -> JSONResponse:
        def _run() -> Dict[str, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            return _build_settings_response(db, client)

        return JSONResponse(await asyncio.to_thread(_run))

    async def post_settings(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        def _run() -> tuple[int, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            current_settings = db.get_settings()
            current_raw_hook = str(current_settings.get("webhook_url") or "").strip()
            current_masked_hook = mask_webhook_url(current_raw_hook) if current_raw_hook else ""
            current_raw_proxy = str(current_settings.get("proxy_url") or "")
            current_masked_proxy = _sanitize_proxy_display(current_raw_proxy)

            db_updates: Dict[str, Any] = {}
            env_updates: Dict[str, str] = {}

            if "fee_rate" in body and body["fee_rate"] is not None:
                fee_val, f_err = _parse_float(body["fee_rate"], "fee_rate")
                if f_err or fee_val is None:
                    return 400, f_err or "fee_rate 非法。"
                if fee_val < 0.0 or fee_val > 0.25:
                    return 400, "综合卖出费率 fee_rate 必须在 0.00 ~ 0.25 之间。"
                db_updates["fee_rate"] = round(fee_val, 4)
                env_updates["YOUPIN_FEE_RATE"] = str(round(fee_val, 4))

            if "fee_cap_cny" in body and body["fee_cap_cny"] is not None:
                cap_val, cap_err = _parse_float(body["fee_cap_cny"], "fee_cap_cny")
                if cap_err or cap_val is None:
                    return 400, cap_err or "fee_cap_cny 非法。"
                if cap_val < 0.0:
                    return 400, "单件手续费封顶 fee_cap_cny 必须大于等于 0。"
                db_updates["fee_cap_cny"] = round(cap_val, 2)

            if "initial_capital" in body and body["initial_capital"] is not None:
                init_cap, ic_err = _parse_float(body["initial_capital"], "initial_capital")
                if ic_err or init_cap is None:
                    return 400, ic_err or "initial_capital 非法。"
                if init_cap < 0.0:
                    return 400, "初始本金 initial_capital 必须大于等于 0。"
                db_updates["initial_capital"] = round(init_cap, 2)

            if "t7_rule" in body and body["t7_rule"] is not None:
                t7_val = str(body["t7_rule"]).strip()
                if t7_val not in ("steam_midnight", "exact_168h"):
                    return 400, f"不支持的 T+7 规则 t7_rule：{t7_val}（仅支持 steam_midnight / exact_168h）。"
                db_updates["t7_rule"] = t7_val

            if "horizon" in body and body["horizon"] is not None:
                h_raw = str(body["horizon"]).strip().lower()
                if h_raw not in ("short", "swing", "mid", "medium"):
                    return 400, f"不支持的默认周期 horizon：{h_raw}"
                db_updates["horizon"] = normalize_horizon(h_raw)

            if "color_scheme" in body and body["color_scheme"] is not None:
                cs_val = str(body["color_scheme"]).strip()
                if cs_val not in ("cn_red_up", "intl_green_up"):
                    return 400, f"不支持的配色方案 color_scheme：{cs_val}"
                db_updates["color_scheme"] = cs_val

            if "show_cone" in body and body["show_cone"] is not None:
                db_updates["show_cone"] = bool(body["show_cone"])

            if "show_boll" in body and body["show_boll"] is not None:
                db_updates["show_boll"] = bool(body["show_boll"])

            if "daily_quota_budget" in body and body["daily_quota_budget"] is not None:
                qb_val, qb_err = _parse_int(body["daily_quota_budget"], "daily_quota_budget")
                if qb_err or qb_val is None or qb_val < 1 or qb_val > 100000:
                    return 400, "daily_quota_budget 必须是 1 ~ 100000 之间的整数。"
                db_updates["daily_quota_budget"] = qb_val

            if "refresh_priority_groups" in body and body["refresh_priority_groups"] is not None:
                if not isinstance(body["refresh_priority_groups"], str):
                    return 400, "字段 refresh_priority_groups 必须是字符串。"
                db_updates["refresh_priority_groups"] = body["refresh_priority_groups"].strip()

            if "quota_auto_downgrade" in body and body["quota_auto_downgrade"] is not None:
                db_updates["quota_auto_downgrade"] = bool(body["quota_auto_downgrade"])

            if "show_market_events" in body and body["show_market_events"] is not None:
                db_updates["show_market_events"] = bool(body["show_market_events"])

            if "alert_sound_enabled" in body and body["alert_sound_enabled"] is not None:
                db_updates["alert_sound_enabled"] = bool(body["alert_sound_enabled"])

            if "webhook_url" in body and body["webhook_url"] is not None:
                if not isinstance(body["webhook_url"], str):
                    return 400, "字段 webhook_url 必须是字符串。"
                hook = body["webhook_url"].strip()
                if _is_masked_placeholder(hook, current_masked_hook):
                    # 掩码回传占位符：保留原值不覆写
                    pass
                else:
                    if hook and not is_supported_webhook_url(hook):
                        return (
                            400,
                            "webhook_url 协议或格式不受支持，请使用 http(s):// 或 feishu://、wecom://、dingtalk://、sct://、pushplus://、bark://、tgram://、json://、jsons:// 等标准渠道地址。",
                        )
                    db_updates["webhook_url"] = hook
                    env_updates["WEBHOOK_URL"] = hook

            for bool_key in ("auto_refresh_enabled", "auto_signal_alerts_enabled", "scheduler_digest_enabled"):
                if bool_key in body and body[bool_key] is not None:
                    raw_bool = body[bool_key]
                    if isinstance(raw_bool, bool):
                        db_updates[bool_key] = raw_bool
                    elif isinstance(raw_bool, str) and raw_bool.strip().lower() in ("true", "false", "1", "0"):
                        db_updates[bool_key] = raw_bool.strip().lower() in ("true", "1")
                    else:
                        return 400, f"字段 {bool_key} 必须是布尔值 (true/false)。"

            if "auto_refresh_interval_min" in body and body["auto_refresh_interval_min"] is not None:
                interval_val, i_err = _parse_int(body["auto_refresh_interval_min"], "auto_refresh_interval_min")
                if i_err or interval_val not in (30, 60, 120):
                    return 400, "auto_refresh_interval_min 仅支持 30、60 或 120 分钟。"
                db_updates["auto_refresh_interval_min"] = interval_val

            if "proxy_url" in body and body["proxy_url"] is not None:
                raw_proxy = body["proxy_url"]
                if not isinstance(raw_proxy, str):
                    return 400, "字段 proxy_url 必须是字符串。"
                clean_proxy = raw_proxy.strip()
                if any(ch in clean_proxy for ch in ("\r", "\n", "\t")):
                    return 400, "字段 proxy_url 包含非法控制字符。"
                if _is_masked_placeholder(clean_proxy, current_masked_proxy):
                    # 含 **** 掩码回传：保留原值不覆写
                    pass
                else:
                    if clean_proxy and clean_proxy.lower() != "none":
                        parsed_proxy = urlparse(clean_proxy)
                        if (
                            parsed_proxy.scheme.lower() not in ("http", "https", "socks5", "socks5h")
                            or not parsed_proxy.netloc
                        ):
                            return 400, "proxy_url 格式无效，需为 http(s)/socks5 代理地址、none 或留空。"
                    db_updates["proxy_url"] = clean_proxy

            if "api_key" in body and isinstance(body["api_key"], str):
                raw_key = body["api_key"].strip()
                if raw_key and not _is_masked_api_key(raw_key, client):
                    client.save_api_key_to_env(raw_key)

            if "ai_provider" in body and body["ai_provider"] is not None:
                prov = str(body["ai_provider"]).strip().lower()
                if prov not in AI_PROVIDER_PRESETS:
                    return 400, f"不支持的 AI 提供方：{prov}"
                db_updates["ai_provider"] = prov

            if "ai_base_url" in body and body["ai_base_url"] is not None:
                if not isinstance(body["ai_base_url"], str):
                    return 400, "字段 ai_base_url 必须是字符串。"
                clean_ai_url = body["ai_base_url"].strip()
                if any(ch in clean_ai_url for ch in ("\r", "\n", "\t")):
                    return 400, "字段 ai_base_url 包含非法控制字符。"
                if clean_ai_url:
                    parsed_ai = urlparse(clean_ai_url)
                    if parsed_ai.scheme.lower() not in ("http", "https") or not parsed_ai.netloc:
                        return 400, "ai_base_url 必须是合法的 http(s):// 接口地址。"
                db_updates["ai_base_url"] = clean_ai_url.rstrip("/")

            if "ai_model" in body and body["ai_model"] is not None:
                if not isinstance(body["ai_model"], str):
                    return 400, "字段 ai_model 必须是字符串。"
                db_updates["ai_model"] = body["ai_model"].strip()

            if body.get("clear_ai_api_key") is True:
                clear_ai_api_key_in_env(client.env_path)
            elif "ai_api_key" in body and isinstance(body["ai_api_key"], str):
                raw_ai_key = body["ai_api_key"].strip()
                saved_ai_mask = mask_ai_api_key(get_ai_api_key(client.env_path))
                if (
                    raw_ai_key
                    and "****" not in raw_ai_key
                    and set(raw_ai_key) != {"*"}
                    and (not saved_ai_mask or raw_ai_key != saved_ai_mask)
                ):
                    save_ai_api_key_to_env(client.env_path, raw_ai_key)

            updated_settings = db.update_settings(db_updates) if db_updates else db.get_settings()
            if env_updates:
                client.save_env_settings(env_updates)

            if ctx.scheduler is not None:
                ctx.scheduler.notify_settings_updated(updated_settings)

            ctx.broadcast_event("settings_updated")
            return 200, _build_settings_response(db, client)

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def get_scheduler_status(_request: Request) -> JSONResponse:
        """返回后台自动巡检调度器状态。"""

        def _run() -> Dict[str, Any]:
            ctx.ensure_initialized()
            assert ctx.scheduler is not None
            return ctx.scheduler.get_status()

        return JSONResponse(await asyncio.to_thread(_run))

    async def sync_metadata(request: Request) -> JSONResponse:
        """手动触发 ByMykel/CSGO-API 枪皮元数据同步（默认仅读本地缓存，force_network=true 才联网）。"""
        db, client, _alerts = await asyncio.to_thread(ctx.ensure_initialized)
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_force = body.get("force_network", False)
        if isinstance(raw_force, bool):
            force_network = raw_force
        elif isinstance(raw_force, str) and raw_force.strip().lower() in ("true", "false", "1", "0"):
            force_network = raw_force.strip().lower() in ("true", "1")
        else:
            return _json_error(400, "字段 force_network 必须是布尔值。")

        proxy_url: Optional[str] = None
        if "proxy_url" in body and body["proxy_url"] is not None:
            if not isinstance(body["proxy_url"], str):
                return _json_error(400, "字段 proxy_url 必须是字符串。")
            proxy_url = body["proxy_url"].strip()
            if any(ch in proxy_url for ch in ("\r", "\n", "\t")):
                return _json_error(400, "字段 proxy_url 包含非法控制字符。")

        res = await asyncio.to_thread(
            sync_csgo_api_metadata,
            db,
            proxy_url=proxy_url,
            force_network=force_network,
        )
        ctx.broadcast_event("metadata_synced")
        clean_errors = [_sanitize_secret_text(str(e), client) for e in (res.get("errors") or [])]
        return JSONResponse(
            {
                "ok": bool(res.get("ok")),
                "synced_count": int(res.get("synced_count") or 0),
                "catalog_count": int(res.get("catalog_count") or 0),
                "source": str(res.get("source") or "offline_empty"),
                "proxy_used": _sanitize_proxy_display(str(res.get("proxy_used") or "")),
                "errors": clean_errors,
            }
        )

    async def get_alerts(request: Request) -> JSONResponse:
        raw_limit = request.query_params.get("limit")
        limit = 30
        if raw_limit is not None:
            parsed_lim, err = _parse_int(raw_limit, "limit")
            if err or parsed_lim is None:
                return _json_error(400, err or "limit 参数非法。")
            limit = max(1, min(200, parsed_lim))

        def _run() -> Dict[str, Any]:
            _db, _client, alerts = ctx.ensure_initialized()
            return alerts.get_alerts_summary(limit=limit)

        return JSONResponse(await asyncio.to_thread(_run))

    async def mark_alerts_read(_request: Request) -> JSONResponse:
        def _run() -> Dict[str, Any]:
            db, _client, alerts = ctx.ensure_initialized()
            db.mark_alerts_read()
            ctx.broadcast_event("alerts_read")
            return {"ok": True, **alerts.get_alerts_summary(limit=30)}

        return JSONResponse(await asyncio.to_thread(_run))

    async def test_webhook(request: Request) -> JSONResponse:
        """测试多渠道 Webhook 连通性（不写入 alerts_log，默认 max_retries=0 快速反馈）。"""
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_hook_arg: Optional[str] = None
        if "webhook_url" in body and body["webhook_url"] is not None:
            if not isinstance(body["webhook_url"], str):
                return _json_error(400, "字段 webhook_url 必须是字符串。")
            raw_hook_arg = body["webhook_url"].strip()

        def _run() -> tuple[int, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            saved_hook = str(db.get_settings().get("webhook_url") or "").strip()
            if raw_hook_arg is not None:
                if _is_masked_placeholder(raw_hook_arg, mask_webhook_url(saved_hook) if saved_hook else ""):
                    target_hook = saved_hook
                else:
                    target_hook = raw_hook_arg
            else:
                target_hook = saved_hook

            if not target_hook or not is_supported_webhook_url(target_hook):
                return 400, "Webhook URL 为空或协议不受支持，请填写有效的 http(s):// 或短协议推送地址。"

            res = send_webhook_detailed(
                target_hook,
                "CS2 Alpha 测试通知",
                "这是一条来自 CS2 饰品量化分析看板的测试推送，说明当前多渠道 Webhook 通道已就绪。",
                extra={
                    "alert_type": "webhook_test",
                    "created_at": int(datetime.now(tz=TZ_CN).timestamp()),
                },
                max_retries=0,
            )
            return 200, {
                "ok": bool(res.get("ok")),
                "channel": str(res.get("channel") or "unknown"),
                "status_code": res.get("status_code"),
                "message": _sanitize_secret_text(str(res.get("message") or ""), client),
            }

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def send_scheduler_digest_now(_request: Request) -> JSONResponse:
        """基于本地缓存立即生成并发送一次行情与持仓简报（零 SteamDT 配额消耗）。"""

        def _run() -> tuple[int, Any]:
            db, client, alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            webhook_url = str(settings.get("webhook_url") or "").strip()
            if not webhook_url or not is_supported_webhook_url(webhook_url):
                return 400, "尚未配置有效的多渠道 Webhook 地址，请先在设置中填写并保存。"

            analysis = analyze_market_snapshot(db, persist_signals=False)
            res = alerts.send_scheduler_digest(
                analysis,
                refresh_res=None,
                triggered_alerts=[],
                force=True,
            )
            if res.get("alert_id") is not None:
                ctx.broadcast_event("alerts_updated", new_alerts_count=1)
            return 200, {
                "ok": bool(res.get("ok")),
                "channel": str(res.get("channel") or "unknown"),
                "target_url": res.get("target_url"),
                "status_code": res.get("status_code"),
                "attempts": int(res.get("attempts") or 0),
                "message": _sanitize_secret_text(str(res.get("message") or ""), client),
                "title": str(res.get("title") or ""),
                "alert_id": res.get("alert_id"),
            }

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def test_ai_api(request: Request) -> JSONResponse:
        """测试 AI 大模型接口连通性（绝不回显明文密钥）。"""
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_key_arg: Optional[str] = None
        if isinstance(body.get("ai_api_key"), str):
            cand = body["ai_api_key"].strip()
            if cand and "****" not in cand and set(cand) != {"*"}:
                raw_key_arg = cand

        def _run() -> Dict[str, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            res = test_ai_connection(
                settings,
                client.env_path,
                override_api_key=raw_key_arg,
                override_provider=str(body["ai_provider"]).strip() if body.get("ai_provider") is not None else None,
                override_base_url=str(body["ai_base_url"]).strip() if body.get("ai_base_url") is not None else None,
                override_model=str(body["ai_model"]).strip() if body.get("ai_model") is not None else None,
            )
            res["message"] = _sanitize_secret_text(
                sanitize_ai_text(str(res.get("message") or ""), raw_key_arg or ""),
                client,
            )
            return res

        return JSONResponse(await asyncio.to_thread(_run))

    async def get_quota_api(request: Request) -> JSONResponse:
        raw_days = request.query_params.get("days")
        days = 7
        if raw_days is not None and str(raw_days).strip() != "":
            d_val, d_err = _parse_int(raw_days, "days", allow_none=False)
            if d_err or d_val is None or d_val < 1 or d_val > 30:
                return _json_error(400, "参数 days 必须位于 1 ~ 30 之间。")
            days = d_val

        def _run() -> Dict[str, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            summary = db.get_quota_summary(days=days)
            budget = int(settings.get("daily_quota_budget") or 200)
            used = int(summary.get("today_quota_cost") or 0)
            return {
                **summary,
                "daily_quota_budget": budget,
                "remaining_budget": max(0, budget - used),
                "budget_used_pct": round(used / budget * 100.0, 1) if budget > 0 else 0.0,
                "batch_cooldown_remaining_sec": client.get_batch_cooldown_remaining_sec(),
                "refresh_priority_groups": str(settings.get("refresh_priority_groups") or ""),
                "quota_auto_downgrade": bool(settings.get("quota_auto_downgrade", True)),
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def export_backup_api(request: Request) -> Response:
        fmt = str(request.query_params.get("format") or "zip").strip().lower()
        if fmt not in ("zip", "json"):
            return _json_error(400, "参数 format 仅支持 zip 或 json。")

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            return db.export_sanitized_backup()

        backup_obj = await asyncio.to_thread(_run)
        json_bytes = json.dumps(backup_obj, ensure_ascii=False, indent=2).encode("utf-8")
        date_tag = datetime.now(tz=TZ_CN).strftime("%Y%m%d_%H%M%S")

        if fmt == "json":
            return Response(
                content=json_bytes,
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="cs2_alpha_backup_{date_tag}.json"'},
            )

        manifest = {
            "app": APP_NAME,
            "schema_version": backup_obj.get("schema_version", "v4"),
            "exported_at": backup_obj.get("exported_at"),
            "backup_sha256": hashlib.sha256(json_bytes).hexdigest(),
            "excludes_secrets": True,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("backup.json", json_bytes)
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="cs2_alpha_backup_{date_tag}.zip"'},
        )

    async def restore_backup_api(request: Request) -> JSONResponse:
        raw_bytes = await request.body()
        if not raw_bytes:
            return _json_error(400, "恢复请求体不能为空，请上传 backup JSON 或 ZIP 文件。")

        payload_obj: Optional[Dict[str, Any]] = None
        if raw_bytes[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
                    if "backup.json" not in zf.namelist():
                        return _json_error(400, "ZIP 备份包缺少 backup.json 文件。")
                    b_bytes = zf.read("backup.json")
                    if "manifest.json" in zf.namelist():
                        man = json.loads(zf.read("manifest.json").decode("utf-8"))
                        exp_hash = str(man.get("backup_sha256") or "").strip()
                        if exp_hash and hashlib.sha256(b_bytes).hexdigest() != exp_hash:
                            return _json_error(400, "ZIP 备份包 SHA-256 校验失败，文件可能已损坏。")
                    payload_obj = json.loads(b_bytes.decode("utf-8"))
            except zipfile.BadZipFile:
                return _json_error(400, "无效的 ZIP 压缩文件。")
            except (UnicodeDecodeError, ValueError) as exc:
                return _json_error(400, f"解析 ZIP 备份包失败：{exc}")
        else:
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return _json_error(400, "请求体必须是合法 JSON 或 ZIP 备份文件。")
            if not isinstance(parsed, dict):
                return _json_error(400, "备份 JSON 顶层必须是对象。")
            if isinstance(parsed.get("zip_base64"), str):
                try:
                    z_raw = base64.b64decode(parsed["zip_base64"].encode("ascii"))
                    with zipfile.ZipFile(io.BytesIO(z_raw), mode="r") as zf:
                        b_bytes = zf.read("backup.json")
                        payload_obj = json.loads(b_bytes.decode("utf-8"))
                except Exception as exc:
                    return _json_error(400, f"解析 zip_base64 备份失败：{exc}")
            elif isinstance(parsed.get("backup"), dict):
                payload_obj = parsed["backup"]
            else:
                payload_obj = parsed

        assert payload_obj is not None

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            try:
                res = db.restore_sanitized_backup(payload_obj)
            except ValueError as exc:
                return 400, str(exc)
            ctx.invalidate_analysis_cache()
            ctx.broadcast_event("backup_restored")
            return 200, res

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    return [
        Route("/api/settings", endpoint=get_settings, methods=["GET"]),
        Route("/api/settings", endpoint=post_settings, methods=["POST"]),
        Route("/api/scheduler/status", endpoint=get_scheduler_status, methods=["GET"]),
        Route("/api/metadata/sync", endpoint=sync_metadata, methods=["POST"]),
        Route("/api/alerts", endpoint=get_alerts, methods=["GET"]),
        Route("/api/alerts/read", endpoint=mark_alerts_read, methods=["POST"]),
        Route("/api/alerts/test_webhook", endpoint=test_webhook, methods=["POST"]),
        Route("/api/alerts/send-digest", endpoint=send_scheduler_digest_now, methods=["POST"]),
        Route("/api/ai/test", endpoint=test_ai_api, methods=["POST"]),
        Route("/api/quota", endpoint=get_quota_api, methods=["GET"]),
        Route("/api/admin/backup", endpoint=export_backup_api, methods=["GET"]),
        Route("/api/admin/restore", endpoint=restore_backup_api, methods=["POST"]),
    ]
