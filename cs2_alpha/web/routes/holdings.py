"""持仓管理、多批次建仓、平仓、台账、仓位计算与组合风控路由。"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from cs2_alpha.strategy.ledger import build_ledger_payload
from cs2_alpha.strategy.portfolio import analyze_portfolio_guard
from cs2_alpha.strategy.position import calculate_position_size
from cs2_alpha.strategy.signal_engine import analyze_market_snapshot, analyze_single_item, normalize_horizon
from cs2_alpha.web.routes._helpers import (
    _json_error,
    _parse_float,
    _parse_int,
    _parse_ts_seconds,
    _read_json_body,
)


def build_holdings_routes(ctx: Any) -> List[Route]:
    async def convert_to_holding(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的饰品条目。")

        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        cost_price, c_err = _parse_float(body.get("cost_price"), "cost_price", allow_none=False)
        if c_err or cost_price is None or cost_price <= 0:
            return _json_error(400, "买入成本 cost_price 必须大于 0。")

        qty_raw = body.get("quantity", 1)
        quantity, q_err = _parse_int(qty_raw, "quantity", allow_none=False)
        if q_err or quantity is None or quantity < 1:
            return _json_error(400, "持仓数量 quantity 必须 >= 1。")

        purchased_at, p_err = _parse_int(body.get("purchased_at"), "purchased_at", allow_none=True)
        if p_err:
            return _json_error(400, p_err)
        if purchased_at is not None and purchased_at <= 0:
            return _json_error(400, "purchased_at 必须为正整数时间戳。")
        eff_purchased_at = purchased_at if purchased_at is not None else int(time.time())

        user_note = body.get("user_note")
        if user_note is not None:
            user_note = str(user_note)
        add_as_lot = bool(body.get("add_as_lot", False))

        def _run() -> Optional[Dict[str, Any]]:
            db, _client, alerts = ctx.ensure_initialized()
            existing = db.get_watchlist_item(item_id)
            if not existing:
                return None

            updated = db.convert_watch_to_holding(
                item_id,
                cost_price=cost_price,
                purchased_at=eff_purchased_at,
                quantity=quantity,
                user_note=user_note,
                add_as_lot=add_as_lot,
            )
            if not updated:
                return None

            new_alerts_cnt = 0
            try:
                analysis = analyze_market_snapshot(db, persist_signals=False)
                new_alerts = alerts.evaluate_alerts(analysis)
                new_alerts_cnt = len(new_alerts or [])
            except Exception:
                pass
            ctx.broadcast_event("converted_to_holding", new_alerts_count=new_alerts_cnt)
            return updated

        updated_item = await asyncio.to_thread(_run)
        if not updated_item:
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")
        return JSONResponse({"ok": True, "item": updated_item})

    async def close_holding(request: Request) -> JSONResponse:
        """执行持仓平仓结算：写入 closed_trades 并在同一事务内扣减或移除持仓记录。"""
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的持仓条目。")

        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        sell_price, sp_err = _parse_float(body.get("sell_price"), "sell_price", allow_none=False)
        if sp_err or sell_price is None or sell_price <= 0:
            return _json_error(400, "卖出价格 sell_price 必须大于 0。")

        quantity: Optional[int] = None
        if "quantity" in body and body["quantity"] is not None:
            qty_val, q_err = _parse_int(body["quantity"], "quantity", allow_none=False)
            if q_err or qty_val is None or qty_val < 1:
                return _json_error(400, "平仓数量 quantity 必须是 >= 1 的整数。")
            quantity = qty_val

        closed_at: Optional[int] = None
        if "closed_at" in body and body["closed_at"] is not None:
            ca_val, ca_err = _parse_int(body["closed_at"], "closed_at", allow_none=False)
            if ca_err or ca_val is None or ca_val <= 0:
                return _json_error(400, "平仓时间 closed_at 必须是正整数时间戳。")
            closed_at = ca_val

        note = ""
        if "note" in body and body["note"] is not None:
            if not isinstance(body["note"], str):
                return _json_error(400, "字段 note 必须是字符串。")
            note = body["note"].strip()

        lot_id: Optional[int] = None
        if "lot_id" in body and body["lot_id"] is not None:
            l_val, l_err = _parse_int(body["lot_id"], "lot_id", allow_none=False)
            if l_err or l_val is None or l_val <= 0:
                return _json_error(400, "lot_id 必须是正整数。")
            lot_id = l_val

        close_mode = str(body.get("close_mode") or "fifo").strip().lower()
        if close_mode not in ("fifo", "avg", "lot"):
            return _json_error(400, f"不支持的平仓模式：{close_mode}")

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            existing = db.get_watchlist_item(item_id)
            if not existing:
                return 404, f"未找到 ID={item_id} 的持仓条目。"
            if existing.get("pool") != "holding":
                return 400, "仅持仓池 (holding) 条目支持平仓结算。"

            settings = db.get_settings()
            fee_rate = float(settings.get("fee_rate", 0.02))
            try:
                res = db.record_closed_trade_and_update_holding(
                    item_id,
                    sell_price=sell_price,
                    quantity=quantity,
                    closed_at=closed_at,
                    fee_rate=fee_rate,
                    note=note,
                    lot_id=lot_id,
                    close_mode=close_mode,
                )
            except LookupError as exc:
                return 404, str(exc)
            except ValueError as exc:
                return 400, str(exc)

            ctx.broadcast_event("holding_closed")
            return 200, {
                "ok": True,
                "trade": res["trade"],
                "trades": res.get("trades") or [res["trade"]],
                "summary": res.get("summary") or {},
                "remaining_quantity": res["remaining_quantity"],
            }

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def compute_position_size(request: Request) -> JSONResponse:
        """Half-Kelly + CRO 风险封顶动态仓位计算器（内部保留 sim_net_returns 供连续凯利使用）。"""
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        raw_item_id = body.get("item_id")
        item_id, id_err = _parse_int(raw_item_id, "item_id", allow_none=False)
        if id_err or item_id is None:
            return _json_error(400, id_err or "item_id 必须是有效整数。")
        if item_id <= 0:
            return _json_error(404, f"未找到 ID={item_id} 的饰品条目。")

        budget, b_err = _parse_float(body.get("budget"), "budget", allow_none=False)
        if b_err or budget is None or budget <= 0:
            return _json_error(400, "资金预算 budget 必须大于 0。")

        max_risk_pct = 5.0
        if "max_risk_pct" in body and body["max_risk_pct"] is not None:
            mr_val, mr_err = _parse_float(body["max_risk_pct"], "max_risk_pct", allow_none=False)
            if mr_err or mr_val is None or mr_val <= 0 or mr_val > 100:
                return _json_error(400, "最大风险比例 max_risk_pct 必须位于 (0, 100] 区间内。")
            max_risk_pct = mr_val

        raw_horizon = body.get("horizon")
        if raw_horizon is not None and str(raw_horizon).strip() != "":
            h_str = str(raw_horizon).strip().lower()
            if h_str not in ("short", "swing", "mid", "medium"):
                return _json_error(400, f"不支持的周期参数 horizon：{h_str}")
            horizon_arg: Optional[str] = normalize_horizon(h_str)
        else:
            horizon_arg = None

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            if db.get_watchlist_item(item_id) is None:
                return 404, f"未找到 ID={item_id} 的饰品条目。"

            settings = db.get_settings()
            eff_horizon = horizon_arg or normalize_horizon(settings.get("horizon"))
            item_analysis = analyze_single_item(
                db,
                item_id,
                horizon=eff_horizon,
                include_sim_returns=True,
            )
            if item_analysis is None:
                return 404, f"未找到 ID={item_id} 的饰品条目。"

            try:
                pos_res = calculate_position_size(
                    item_analysis,
                    budget=budget,
                    max_risk_pct=max_risk_pct,
                    fee_rate=float(settings.get("fee_rate", 0.02)),
                    fee_cap_cny=float(settings.get("fee_cap_cny", 0.0)),
                    horizon=eff_horizon,
                )
            except ValueError as exc:
                return 400, str(exc)
            return 200, pos_res

        status_code, res_payload = await asyncio.to_thread(_run)
        if status_code != 200:
            return _json_error(status_code, str(res_payload))
        return JSONResponse(res_payload)

    async def get_ledger(_request: Request) -> JSONResponse:
        """返回平仓复盘账本汇总、净值曲线、平仓明细与历史信号 7D/14D 事后验证统计。"""

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            return build_ledger_payload(db, evaluate=True)

        return JSONResponse(await asyncio.to_thread(_run))

    async def list_holding_lots_api(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的持仓条目。")

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            item = db.get_watchlist_item(item_id)
            if not item:
                return 404, f"未找到 ID={item_id} 的持仓条目。"
            if item.get("pool") != "holding":
                return 400, "仅持仓池 (holding) 条目包含批次明细。"
            lots = db.list_holding_lots(item_id=item_id, active_only=True)
            return 200, {"ok": True, "item_id": item_id, "lots": lots}

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    async def add_holding_lot_api(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        item_id, err = _parse_int(raw_id, "item_id")
        if err or item_id is None or item_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的持仓条目。")

        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        cost_price, c_err = _parse_float(body.get("cost_price"), "cost_price", allow_none=False)
        if c_err or cost_price is None or cost_price <= 0:
            return _json_error(400, "批次买入成本 cost_price 必须大于 0。")
        qty_val, q_err = _parse_int(body.get("quantity", 1), "quantity", allow_none=False)
        if q_err or qty_val is None or qty_val < 1:
            return _json_error(400, "批次数量 quantity 必须 >= 1。")
        p_at, p_err = _parse_int(body.get("purchased_at"), "purchased_at", allow_none=True)
        if p_err:
            return _json_error(400, p_err)
        if p_at is not None and p_at <= 0:
            return _json_error(400, "purchased_at 必须为正整数时间戳。")
        note = str(body.get("note") or "").strip()

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            try:
                res = db.add_holding_lot(
                    item_id,
                    cost_price=cost_price,
                    quantity=qty_val,
                    purchased_at=p_at,
                    note=note,
                )
            except LookupError as exc:
                return 404, str(exc)
            except ValueError as exc:
                return 400, str(exc)
            ctx.broadcast_event("lot_added")
            return 200, {"ok": True, **res}

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    async def delete_holding_lot_api(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("item_id")
        raw_lot_id = request.path_params.get("lot_id")
        item_id, err1 = _parse_int(raw_id, "item_id")
        lot_id, err2 = _parse_int(raw_lot_id, "lot_id")
        if err1 or item_id is None or item_id <= 0 or err2 or lot_id is None or lot_id <= 0:
            return _json_error(404, "未找到指定的持仓或批次。")

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            try:
                res = db.delete_holding_lot(item_id, lot_id)
            except LookupError as exc:
                return 404, str(exc)
            except ValueError as exc:
                return 400, str(exc)
            ctx.broadcast_event("lot_deleted")
            return 200, {"ok": True, **res}

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    async def get_portfolio_api(request: Request) -> JSONResponse:
        raw_cap = request.query_params.get("total_capital")
        cap_val: Optional[float] = None
        if raw_cap is not None and str(raw_cap).strip() != "":
            cap_val, c_err = _parse_float(raw_cap, "total_capital", allow_none=False)
            if c_err or cap_val is None or cap_val <= 0:
                return _json_error(400, "参数 total_capital 必须大于 0。")
        horizon_q = request.query_params.get("horizon")

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            eff_horizon = normalize_horizon(horizon_q if horizon_q else settings.get("horizon"))
            analysis = ctx.get_or_compute_analysis(horizon=eff_horizon)
            return analyze_portfolio_guard(analysis, db, total_capital_cny=cap_val)

        return JSONResponse(await asyncio.to_thread(_run))

    return [
        Route("/api/items/{item_id:int}/to-holding", endpoint=convert_to_holding, methods=["POST"]),
        Route("/api/holdings/{item_id:int}/lots", endpoint=list_holding_lots_api, methods=["GET"]),
        Route("/api/holdings/{item_id:int}/lots", endpoint=add_holding_lot_api, methods=["POST"]),
        Route("/api/holdings/{item_id:int}/lots/{lot_id:int}", endpoint=delete_holding_lot_api, methods=["DELETE"]),
        Route("/api/holdings/{item_id:int}/close", endpoint=close_holding, methods=["POST"]),
        Route("/api/portfolio", endpoint=get_portfolio_api, methods=["GET"]),
        Route("/api/position-size", endpoint=compute_position_size, methods=["POST"]),
        Route("/api/ledger", endpoint=get_ledger, methods=["GET"]),
    ]
