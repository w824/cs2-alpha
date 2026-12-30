"""CS2 饰品量化分析引擎 Web 服务入口（Starlette + Uvicorn + SSE + 本地安全防线）。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from dotenv import load_dotenv
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from cs2_alpha.alerts import AlertManager
from cs2_alpha.data.csgo_api_metadata import (
    DEFAULT_META_CACHE_PATH,
    load_meta_cache_into_db,
)
from cs2_alpha.data.db import DEFAULT_DB_PATH, Database
from cs2_alpha.data.resolver import ItemResolver
from cs2_alpha.data.steamdt_client import SteamDTClient
from cs2_alpha.scheduler import AutoRefreshScheduler
from cs2_alpha.strategy.signal_engine import (
    analyze_market_snapshot,
    normalize_horizon,
)
from cs2_alpha.web.routes import (
    build_admin_routes,
    build_backtest_routes,
    build_dashboard_routes,
    build_events_routes,
    build_holdings_routes,
    build_items_routes,
)
from cs2_alpha.web.routes._helpers import (  # noqa: F401 - 保持对外兼容导出
    TZ_CN,
    _DASHBOARD_SETTINGS_WHITELIST,
    _build_dashboard_settings,
    _build_settings_response,
    _clean_zero,
    _compute_broad_breadth,
    _extract_bj_date_close_map,
    _is_masked_api_key,
    _is_masked_placeholder,
    _json_error,
    _load_daily_kline_for_item,
    _parse_float,
    _parse_int,
    _parse_item_ids_list,
    _parse_ts_seconds,
    _read_json_body,
    _sanitize_proxy_display,
    _sanitize_secret_text,
)


def _safe_load_dotenv(dotenv_path: Optional[Path | str] = None, *, override: bool = False) -> None:
    """容错加载 .env 文件，避免受限环境或只读沙箱下因权限错误导致模块导入失败。"""
    try:
        if dotenv_path is not None:
            load_dotenv(dotenv_path=dotenv_path, override=override)
        else:
            load_dotenv(override=override)
    except OSError:
        pass


_safe_load_dotenv(override=False)

WEB_DIR = Path(__file__).resolve().parent / "web"
STATIC_DIR = WEB_DIR / "static"
INDEX_HTML = STATIC_DIR / "index.html"
APP_NAME = "cs2_alpha"
APP_VERSION = "4.0.0"

_ALLOWED_LOCAL_HOSTS: Tuple[str, ...] = ("127.0.0.1", "localhost", "::1", "testserver", "testclient")
_ANALYSIS_CACHE_MAX_SIZE = 16
_ANALYSIS_CACHE_TTL_SEC = 60.0


def compute_code_mtime_ns() -> int:
    """扫描 cs2_alpha 包内所有 .py 文件的最新修改时间（ns），用于识别旧后台进程是否需要热更新重启。"""
    pkg_dir = Path(__file__).resolve().parent
    latest = 0
    try:
        for py_file in pkg_dir.rglob("*.py"):
            try:
                mt = py_file.stat().st_mtime_ns
                if mt > latest:
                    latest = mt
            except OSError:
                continue
    except OSError:
        return 0
    return latest


SERVER_CODE_MTIME_NS: int = compute_code_mtime_ns()


def _extract_hostname_from_header(raw_host: str) -> str:
    """从 Host 请求头中提取纯主机名（兼容 IPv6 方括号与端口号）。"""
    s = str(raw_host or "").strip().lower()
    if not s:
        return ""
    if s.startswith("["):
        end_idx = s.find("]")
        if end_idx > 0:
            return s[1:end_idx].strip()
    if s.count(":") == 1:
        return s.split(":", 1)[0].strip()
    return s

def _extract_hostname_from_url(raw_url: str) -> str:
    """从 Origin 或 Referer URL 提取纯主机名，非法或 'null' 返回空字符串。"""
    s = str(raw_url or "").strip()
    if not s or s.lower() == "null":
        return ""
    try:
        parsed = urlparse(s)
        return (parsed.hostname or "").strip().lower()
    except Exception:
        return ""

class LocalOriginGuardMiddleware(BaseHTTPMiddleware):
    """本地安全防线：拦截非 GET/HEAD/OPTIONS 写请求的非本机 Host 或外部 Origin/Referer。"""

    async def dispatch(self, request: Request, call_next):
        method = str(request.method or "GET").upper()
        if method not in ("GET", "HEAD", "OPTIONS"):
            host_hdr = request.headers.get("host", "")
            host_name = _extract_hostname_from_header(host_hdr)
            if host_name not in _ALLOWED_LOCAL_HOSTS:
                return JSONResponse(
                    {
                        "detail": f"安全拦截：禁止非本机 Host（{host_hdr or '空'}）执行写操作。",
                        "error": f"安全拦截：禁止非本机 Host（{host_hdr or '空'}）执行写操作。",
                    },
                    status_code=403,
                )

            origin_hdr = request.headers.get("origin")
            if origin_hdr is not None and origin_hdr.strip() != "":
                origin_host = _extract_hostname_from_url(origin_hdr)
                if origin_host not in _ALLOWED_LOCAL_HOSTS:
                    return JSONResponse(
                        {
                            "detail": f"安全拦截：禁止来自外部 Origin（{origin_hdr}）的写操作请求。",
                            "error": f"安全拦截：禁止来自外部 Origin（{origin_hdr}）的写操作请求。",
                        },
                        status_code=403,
                    )

            referer_hdr = request.headers.get("referer")
            if referer_hdr is not None and referer_hdr.strip() != "":
                referer_host = _extract_hostname_from_url(referer_hdr)
                if referer_host not in _ALLOWED_LOCAL_HOSTS:
                    return JSONResponse(
                        {
                            "detail": f"安全拦截：禁止来自外部 Referer（{referer_hdr}）的写操作请求。",
                            "error": f"安全拦截：禁止来自外部 Referer（{referer_hdr}）的写操作请求。",
                        },
                        status_code=403,
                    )

        return await call_next(request)

class _ServerContext:
    """隔离每个 Starlette 应用实例的 DB / Client / AlertManager / Scheduler / SSE / 分析缓存状态。"""

    def __init__(
        self,
        db_path: Optional[Path | str] = None,
        env_path: Optional[Path | str] = None,
        reports_dir: Optional[Path | str] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else None
        self.env_path = Path(env_path) if env_path else None
        if reports_dir is not None:
            self.reports_dir: Optional[Path] = Path(reports_dir)
        elif self.db_path is not None and self.db_path.resolve() != DEFAULT_DB_PATH.resolve():
            self.reports_dir = self.db_path.resolve().parent / "reports"
        else:
            self.reports_dir = None

        self._lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self._initialized = False
        self.db: Optional[Database] = None
        self.client: Optional[SteamDTClient] = None
        self.alerts: Optional[AlertManager] = None
        self.scheduler: Optional[AutoRefreshScheduler] = None

        # 短期分析内存缓存：key=(db_write_version, horizon, fee_rate, fee_cap_cny, t7_rule)
        self._cache_lock = threading.Lock()
        self._analysis_cache: OrderedDict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = OrderedDict()

        # SSE 订阅者队列集合
        self._sse_lock = threading.Lock()
        self._sse_subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue[Optional[Dict[str, Any]]]]] = set()

    def ensure_initialized(self) -> tuple[Database, SteamDTClient, AlertManager]:
        """懒加载并初始化服务端上下文；严格禁止发起任何阻塞外网 HTTP 请求或隐式写入业务表。"""
        if (
            self._initialized
            and self.db is not None
            and self.client is not None
            and self.alerts is not None
            and self.scheduler is not None
        ):
            return self.db, self.client, self.alerts

        with self._lock:
            if not self._initialized:
                if self.env_path and self.env_path.exists():
                    _safe_load_dotenv(dotenv_path=self.env_path, override=False)

                db = Database(db_path=self.db_path)
                client = SteamDTClient(db, env_path=self.env_path)
                client.seed_local_bundles()

                # 仅当本地元数据表为空且轻量缓存文件存在时，静默导入本地缓存（绝不联网）
                if db.get_skin_metadata_count() == 0 and DEFAULT_META_CACHE_PATH.exists():
                    try:
                        load_meta_cache_into_db(db, cache_path=DEFAULT_META_CACHE_PATH)
                    except Exception:
                        pass

                alert_mgr = AlertManager(db)
                scheduler = AutoRefreshScheduler(
                    db,
                    client,
                    refresh_lock=self.refresh_lock,
                    reports_dir=self.reports_dir,
                    on_data_updated=lambda info: self.broadcast_event(
                        str((info or {}).get("reason") or "scheduler_refresh"),
                        new_alerts_count=int((info or {}).get("new_alerts_count") or 0),
                    ),
                )

                self.db = db
                self.client = client
                self.alerts = alert_mgr
                self.scheduler = scheduler
                self._initialized = True

        assert self.db is not None and self.client is not None and self.alerts is not None
        return self.db, self.client, self.alerts

    def invalidate_analysis_cache(self) -> None:
        with self._cache_lock:
            self._analysis_cache.clear()

    def get_or_compute_analysis(
        self,
        *,
        horizon: Optional[str] = None,
        fee_rate: Optional[float] = None,
        fee_cap_cny: Optional[float] = None,
        t7_rule: Optional[str] = None,
    ) -> Dict[str, Any]:
        """基于 (db_write_version, horizon, fee_rate, fee_cap_cny, t7_rule) 缓存只读分析快照。"""
        db, _client, _alerts = self.ensure_initialized()
        settings = db.get_settings()
        eff_horizon = normalize_horizon(horizon if horizon is not None else settings.get("horizon"))
        eff_fee = round(float(fee_rate if fee_rate is not None else settings.get("fee_rate", 0.02)), 4)
        eff_cap = round(max(0.0, float(fee_cap_cny if fee_cap_cny is not None else settings.get("fee_cap_cny", 0.0))), 2)
        eff_t7 = str(t7_rule if t7_rule is not None else settings.get("t7_rule", "steam_midnight")).strip()
        if eff_t7 not in ("steam_midnight", "exact_168h"):
            eff_t7 = "steam_midnight"

        write_ver = db.get_write_version()
        cache_key = (write_ver, eff_horizon, eff_fee, eff_cap, eff_t7)
        now_mono = time.monotonic()

        with self._cache_lock:
            hit = self._analysis_cache.get(cache_key)
            if hit is not None:
                ts_mono, cached_val = hit
                if (now_mono - ts_mono) <= _ANALYSIS_CACHE_TTL_SEC:
                    self._analysis_cache.move_to_end(cache_key)
                    return cached_val
                self._analysis_cache.pop(cache_key, None)

        computed = analyze_market_snapshot(
            db,
            horizon=eff_horizon,
            fee_rate=eff_fee,
            fee_cap_cny=eff_cap,
            t7_rule=eff_t7,
            persist_signals=False,
        )

        with self._cache_lock:
            if db.get_write_version() == write_ver:
                # 所有调用方均为只读消费，直接缓存快照避免热路径整树 deepcopy 开销
                self._analysis_cache[cache_key] = (time.monotonic(), computed)
                self._analysis_cache.move_to_end(cache_key)
                while len(self._analysis_cache) > _ANALYSIS_CACHE_MAX_SIZE:
                    self._analysis_cache.popitem(last=False)

        return computed

    def register_sse_subscriber(
        self,
    ) -> Tuple[asyncio.AbstractEventLoop, asyncio.Queue[Optional[Dict[str, Any]]]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue(maxsize=64)
        entry = (loop, q)
        with self._sse_lock:
            self._sse_subscribers.add(entry)
        return entry

    def unregister_sse_subscriber(
        self,
        entry: Tuple[asyncio.AbstractEventLoop, asyncio.Queue[Optional[Dict[str, Any]]]],
    ) -> None:
        with self._sse_lock:
            self._sse_subscribers.discard(entry)

    @staticmethod
    def _push_queue_nowait(q: asyncio.Queue[Optional[Dict[str, Any]]], item: Optional[Dict[str, Any]]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def broadcast_event(self, reason: str, *, new_alerts_count: int = 0) -> None:
        """向所有已连接 SSE 客户端广播 data_updated 事件，同时清空短期分析缓存。"""
        self.invalidate_analysis_cache()
        write_ver = self.db.get_write_version() if self.db is not None else 0
        payload = {
            "event": "data_updated",
            "data": {
                "db_write_version": write_ver,
                "reason": str(reason or "updated"),
                "new_alerts_count": int(new_alerts_count),
                "ts": int(time.time()),
            },
        }
        with self._sse_lock:
            subs = list(self._sse_subscribers)

        for loop, q in subs:
            if loop.is_closed():
                self.unregister_sse_subscriber((loop, q))
                continue
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is loop:
                self._push_queue_nowait(q, payload)
            else:
                try:
                    loop.call_soon_threadsafe(self._push_queue_nowait, q, payload)
                except RuntimeError:
                    self.unregister_sse_subscriber((loop, q))

    def close_sse_subscribers(self) -> None:
        """停机前向全部 SSE 订阅队列投递 None 终止哨兵，防止客户端阻塞挂起。"""
        with self._sse_lock:
            subs = list(self._sse_subscribers)
        for loop, q in subs:
            if loop.is_closed():
                continue
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                self._push_queue_nowait(q, None)
            else:
                try:
                    loop.call_soon_threadsafe(self._push_queue_nowait, q, None)
                except RuntimeError:
                    pass


def create_app(
    db_path: Optional[Path | str] = None,
    env_path: Optional[Path | str] = None,
    reports_dir: Optional[Path | str] = None,
) -> Starlette:
    """创建并配置 Starlette 应用实例（支持注入独立 db_path、env_path 与 reports_dir）。"""
    ctx = _ServerContext(db_path=db_path, env_path=env_path, reports_dir=reports_dir)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        ctx.ensure_initialized()
        if ctx.scheduler is not None:
            await ctx.scheduler.start()
        try:
            yield
        finally:
            if ctx.scheduler is not None:
                await ctx.scheduler.stop()
            ctx.close_sse_subscribers()
            if ctx.db is not None:
                ctx.db.close()

    async def index_page(_request: Request) -> Response:
        if not INDEX_HTML.exists():
            return _json_error(404, "前端首页 index.html 不存在。")
        return FileResponse(
            str(INDEX_HTML),
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
            },
        )

    async def favicon(_request: Request) -> Response:
        return Response(status_code=204)

    async def health(_request: Request) -> JSONResponse:
        def _run() -> Dict[str, Any]:
            db, _client, _alerts = ctx.ensure_initialized()
            return {
                "ok": True,
                "app": APP_NAME,
                "version": APP_VERSION,
                "item_count": len(db.list_watchlist()),
                "db_write_version": db.get_write_version(),
                "pid": os.getpid(),
                "code_mtime_ns": SERVER_CODE_MTIME_NS,
            }

        return JSONResponse(await asyncio.to_thread(_run))

    async def admin_shutdown(request: Request) -> JSONResponse:
        """优雅停机端点：仅限本机请求，通过 app.state.shutdown_callback 安全触发退出。"""
        client_host = (request.client.host if request.client else "") or ""
        if client_host and client_host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            return _json_error(403, "仅允许本机回环请求触发优雅停机。")

        cb = getattr(request.app.state, "shutdown_callback", None)
        triggered = False
        if callable(cb):
            res = cb()
            if inspect.isawaitable(res):
                await res
            triggered = True
        return JSONResponse({"ok": True, "shutting_down": triggered})

    async def sse_events(request: Request) -> StreamingResponse:
        """轻量 SSE 实时同步流：建连即推送 connected 帧，写操作推送 data_updated，停机立即退出。"""
        db, _client, _alerts = await asyncio.to_thread(ctx.ensure_initialized)
        entry = ctx.register_sse_subscriber()
        _loop, queue = entry

        async def _event_stream() -> AsyncIterator[str]:
            try:
                init_payload = {
                    "ok": True,
                    "db_write_version": db.get_write_version(),
                    "ts": int(time.time()),
                }
                yield f"event: connected\ndata: {json.dumps(init_payload, ensure_ascii=False)}\n\n"

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=25.0)
                    except asyncio.TimeoutError:
                        yield f"event: keepalive\ndata: {json.dumps({'ts': int(time.time())})}\n\n"
                        continue

                    if msg is None:
                        break
                    evt_name = str(msg.get("event") or "data_updated")
                    evt_data = msg.get("data") or {}
                    yield f"event: {evt_name}\ndata: {json.dumps(evt_data, ensure_ascii=False)}\n\n"
            finally:
                ctx.unregister_sse_subscriber(entry)

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    routes: List[Any] = [
        Route("/", endpoint=index_page, methods=["GET"]),
        Route("/favicon.ico", endpoint=favicon, methods=["GET"]),
        Route("/api/health", endpoint=health, methods=["GET"]),
        Route("/api/admin/shutdown", endpoint=admin_shutdown, methods=["POST"]),
        Route("/api/events", endpoint=sse_events, methods=["GET"]),
        *build_items_routes(ctx),
        *build_dashboard_routes(ctx),
        *build_holdings_routes(ctx),
        *build_backtest_routes(ctx),
        *build_events_routes(ctx),
        *build_admin_routes(ctx),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    class _NoCacheFrontendMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            response = await call_next(request)
            path = request.url.path or ""
            if (
                path in ("/", "/static/app.js", "/static/styles.css")
                or path.startswith("/static/js/")
            ):
                response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
                response.headers["Pragma"] = "no-cache"
            return response

    app = Starlette(debug=False, routes=routes, lifespan=lifespan)
    # 挂载服务端上下文与资源清理回调，便于测试及优雅停机释放 SSE 与 SQLite 连接句柄
    app.state.server_ctx = ctx
    app.state.close_resources = lambda: (ctx.close_sse_subscribers(), ctx.db.close() if ctx.db is not None else None)
    # Starlette add_middleware 后添加的在外层：LocalOriginGuardMiddleware 在最外层先行拦截跨站写请求
    app.add_middleware(_NoCacheFrontendMiddleware)
    app.add_middleware(LocalOriginGuardMiddleware)
    return app


app = create_app()


def _resolve_port(explicit_port: Optional[int]) -> int:
    if explicit_port is not None:
        return int(explicit_port)
    _safe_load_dotenv(override=False)
    env_port = str(os.getenv("CS2_ALPHA_PORT") or "").strip()
    if env_port:
        try:
            p = int(env_port)
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
    return 8765


def main() -> None:
    import uvicorn

    _safe_load_dotenv(override=False)
    parser = argparse.ArgumentParser(description="CS2 饰品量化分析看板服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机（默认 127.0.0.1）")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="监听端口（优先级：--port > .env CS2_ALPHA_PORT > 8765）",
    )
    args = parser.parse_args()
    eff_port = _resolve_port(args.port)
    config = uvicorn.Config(app, host=args.host, port=eff_port)
    server = uvicorn.Server(config)
    app.state.shutdown_callback = lambda: setattr(server, "should_exit", True)
    server.run()


if __name__ == "__main__":
    main()
