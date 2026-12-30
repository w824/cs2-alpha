"""Walk-Forward 样本外回测与报告导出路由。"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from cs2_alpha.strategy.signal_engine import normalize_horizon
from cs2_alpha.strategy.walkforward import (
    render_walkforward_report_md,
    run_parameter_grid_sandbox,
    run_walkforward_backtest,
)
from cs2_alpha.web.routes._helpers import (
    TZ_CN,
    _json_error,
    _parse_float,
    _parse_int,
    _parse_item_ids_list,
    _sanitize_secret_text,
    _read_json_body,
)


def build_backtest_routes(ctx: Any) -> List[Route]:
    def _parse_walkforward_params(body: Dict[str, Any], settings: Dict[str, Any]) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        init_cap, e1 = _parse_float(body.get("initial_capital", 10000.0), "initial_capital", allow_none=False)
        if e1 or init_cap is None or init_cap < 100.0:
            return None, "initial_capital 必须 >= 100。"
        lock_days, e2 = _parse_int(body.get("lock_days", 8), "lock_days", allow_none=False)
        if e2 or lock_days is None or not (7 <= lock_days <= 15):
            return None, "lock_days 必须位于 7 ~ 15 之间。"
        min_score, e3 = _parse_float(body.get("min_score_threshold", 68.0), "min_score_threshold", allow_none=False)
        if e3 or min_score is None or not (0.0 <= min_score <= 100.0):
            return None, "min_score_threshold 必须位于 0 ~ 100 之间。"
        rsi_veto, e4 = _parse_float(body.get("rsi_veto_threshold", 73.0), "rsi_veto_threshold", allow_none=False)
        if e4 or rsi_veto is None or not (50.0 <= rsi_veto <= 95.0):
            return None, "rsi_veto_threshold 必须位于 50 ~ 95 之间。"
        tp1_pct: Optional[float] = None
        if body.get("tp1_pct") is not None:
            tp1_pct, e5 = _parse_float(body.get("tp1_pct"), "tp1_pct", allow_none=False)
            if e5 or tp1_pct is None or not (2.0 <= tp1_pct <= 100.0):
                return None, "tp1_pct 必须位于 2 ~ 100 之间。"
        sl_pct: Optional[float] = None
        if body.get("stop_loss_pct") is not None:
            sl_pct, e6 = _parse_float(body.get("stop_loss_pct"), "stop_loss_pct", allow_none=False)
            if e6 or sl_pct is None or not (2.0 <= sl_pct <= 60.0):
                return None, "stop_loss_pct 必须位于 2 ~ 60 之间。"
        max_pos, e7 = _parse_int(body.get("max_positions", 3), "max_positions", allow_none=False)
        if e7 or max_pos is None or not (1 <= max_pos <= 10):
            return None, "max_positions 必须位于 1 ~ 10 之间。"
        max_hold: Optional[int] = None
        if body.get("max_hold_days") is not None:
            max_hold, e8 = _parse_int(body.get("max_hold_days"), "max_hold_days", allow_none=False)
            if e8 or max_hold is None or not (lock_days + 1 <= max_hold <= 120):
                return None, f"max_hold_days 必须位于 {lock_days + 1} ~ 120 之间。"
        spread_pct, e9 = _parse_float(body.get("spread_pct", 1.5), "spread_pct", allow_none=False)
        if e9 or spread_pct is None or not (0.0 <= spread_pct <= 15.0):
            return None, "spread_pct 必须位于 0 ~ 15 之间。"
        slippage_pct, e10 = _parse_float(body.get("slippage_pct", 0.5), "slippage_pct", allow_none=False)
        if e10 or slippage_pct is None or not (0.0 <= slippage_pct <= 10.0):
            return None, "slippage_pct 必须位于 0 ~ 10 之间。"
        use_atr_levels: Optional[bool] = None
        if body.get("use_atr_levels") is not None:
            use_atr_levels = bool(body.get("use_atr_levels"))

        item_ids: Optional[List[int]] = None
        if body.get("item_ids") is not None:
            item_ids, ids_err = _parse_item_ids_list(body.get("item_ids"), "item_ids")
            if ids_err:
                return None, ids_err

        return {
            "item_ids": item_ids,
            "initial_capital": init_cap,
            "horizon": normalize_horizon(body.get("horizon") or settings.get("horizon")),
            "fee_rate": float(settings.get("fee_rate", 0.02)),
            "fee_cap_cny": float(settings.get("fee_cap_cny", 0.0)),
            "lock_days": lock_days,
            "min_score_threshold": min_score,
            "rsi_veto_threshold": rsi_veto,
            "tp1_pct": tp1_pct,
            "stop_loss_pct": sl_pct,
            "max_positions": max_pos,
            "max_hold_days": max_hold,
            "use_broad_filter": bool(body.get("use_broad_filter", True)),
            "spread_pct": spread_pct,
            "slippage_pct": slippage_pct,
            "use_atr_levels": use_atr_levels,
        }, None

    async def run_walkforward_api(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            params, p_err = _parse_walkforward_params(body, settings)
            if p_err or params is None:
                return 400, p_err or "回测参数非法。"

            raw_grid = body.get("grid")
            if raw_grid is True:
                return 200, run_parameter_grid_sandbox(db, base_params=params)
            if isinstance(raw_grid, list) and len(raw_grid) > 0:
                return 200, run_parameter_grid_sandbox(db, base_params=params, grid=raw_grid)
            return 200, run_walkforward_backtest(db, **params)

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    async def export_walkforward_api(request: Request) -> Response:
        body, err_resp = await _read_json_body(request, allow_empty=True)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        def _run() -> tuple[int, Any]:
            db, client, _alerts = ctx.ensure_initialized()
            settings = db.get_settings()
            params, p_err = _parse_walkforward_params(body, settings)
            if p_err or params is None:
                return 400, p_err or "回测参数非法。"
            res = run_walkforward_backtest(db, **params)
            return 200, _sanitize_secret_text(render_walkforward_report_md(res), client)

        sc, payload = await asyncio.to_thread(_run)
        if sc != 200:
            return _json_error(sc, str(payload))
        return Response(
            content=str(payload),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="walkforward_backtest_report.md"'},
        )

    return [
        Route("/api/backtest/walkforward", endpoint=run_walkforward_api, methods=["POST"]),
        Route("/api/backtest/export", endpoint=export_walkforward_api, methods=["POST"]),
    ]
