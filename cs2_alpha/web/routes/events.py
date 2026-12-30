"""市场事件日历路由。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from cs2_alpha.web.routes._helpers import _json_error, _parse_int, _read_json_body


def build_events_routes(ctx: Any) -> List[Route]:
    async def list_market_events_api(request: Request) -> JSONResponse:
        start_d = request.query_params.get("start_date")
        end_d = request.query_params.get("end_date")
        cat = request.query_params.get("category")

        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            events = db.list_market_events(start_date=start_d, end_date=end_d, category=cat)
            return {"ok": True, "events": events}

        return JSONResponse(await asyncio.to_thread(_run))

    async def add_market_event_api(request: Request) -> JSONResponse:
        body, err_resp = await _read_json_body(request)
        if err_resp or body is None:
            return err_resp  # type: ignore[return-value]

        event_date = str(body.get("event_date") or "").strip()
        title = str(body.get("title") or "").strip()
        category = str(body.get("category") or "custom").strip().lower()
        impact_note = str(body.get("impact_note") or "").strip()

        def _run() -> tuple[int, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            try:
                ev = db.add_market_event(event_date, title, category=category, impact_note=impact_note)
            except ValueError as exc:
                return 400, str(exc)
            ctx.broadcast_event("event_added")
            return 200, {"ok": True, "event": ev}

        sc, payload = await asyncio.to_thread(_run)
        return _json_error(sc, str(payload)) if sc != 200 else JSONResponse(payload)

    async def delete_market_event_api(request: Request) -> JSONResponse:
        raw_id = request.path_params.get("event_id")
        event_id, err = _parse_int(raw_id, "event_id")
        if err or event_id is None or event_id <= 0:
            return _json_error(404, f"未找到 ID={raw_id} 的市场事件。")

        def _run() -> bool:
            db, _client, _alerts = ctx.ensure_initialized()
            deleted = db.delete_market_event(event_id)
            if deleted:
                ctx.broadcast_event("event_deleted")
            return deleted

        if not await asyncio.to_thread(_run):
            return _json_error(404, f"未找到 ID={event_id} 的市场事件。")
        return JSONResponse({"ok": True, "deleted_id": event_id})

    return [
        Route("/api/events/calendar", endpoint=list_market_events_api, methods=["GET"]),
        Route("/api/events/calendar", endpoint=add_market_event_api, methods=["POST"]),
        Route("/api/events/calendar/{event_id:int}", endpoint=delete_market_event_api, methods=["DELETE"]),
    ]
