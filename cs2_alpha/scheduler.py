"""CS2 市场后台定时巡检调度器模块（支持限流/鉴权熔断、互斥刷新锁、报告同步与 SSE 广播）。"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from cs2_alpha.alerts import AlertManager
from cs2_alpha.data.db import Database
from cs2_alpha.data.steamdt_client import SteamDTAuthError, SteamDTClient, SteamDTQuotaError
from cs2_alpha.strategy.signal_engine import (
    analyze_market_snapshot,
    sync_and_archive_signal_report,
)


class AutoRefreshScheduler:
    """基于 asyncio 的后台定时巡检调度器，具备限流与鉴权熔断保护及跨路由刷新互斥锁。"""

    def __init__(
        self,
        db: Database,
        client: SteamDTClient,
        *,
        interval_override_sec: Optional[float] = None,
        refresh_lock: Optional[threading.Lock] = None,
        reports_dir: Optional[Path | str] = None,
        on_data_updated: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.db = db
        self.client = client
        self._interval_override_sec = (
            float(interval_override_sec)
            if interval_override_sec is not None and float(interval_override_sec) > 0
            else None
        )
        self._refresh_lock: threading.Lock = refresh_lock if refresh_lock is not None else threading.Lock()
        self._reports_dir: Optional[Path] = Path(reports_dir) if reports_dir else None
        self._on_data_updated = on_data_updated

        # 运行与熔断状态（对外通过 get_status 暴露）
        self.paused_due_to_quota: bool = False
        self.last_run_at: Optional[int] = None
        self.next_run_at: Optional[int] = None
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None

        # 异步任务与事件句柄（绑定到 start() 所在事件循环）
        self._task: Optional[asyncio.Task[None]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._wakeup_event: Optional[asyncio.Event] = None
        self._run_lock: Optional[asyncio.Lock] = None
        self._run_lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_run_lock(self) -> asyncio.Lock:
        """获取绑定到当前运行事件循环的执行互斥锁。"""
        loop = asyncio.get_running_loop()
        if self._run_lock is None or self._run_lock_loop is not loop:
            self._run_lock = asyncio.Lock()
            self._run_lock_loop = loop
        return self._run_lock

    def _sanitize_text(self, text: Any) -> str:
        """清理异常文本中的明文 API Key，防止密钥泄露到日志或状态字段。"""
        msg = str(text or "").strip()
        if not msg:
            return ""
        raw_key = self.client.get_api_key()
        if raw_key and len(raw_key) >= 4 and raw_key in msg:
            masked = self.client.masked_api_key() or "****"
            msg = msg.replace(raw_key, masked)
        return msg

    def _effective_interval_sec(self, interval_min: int) -> float:
        """计算实际等待秒数（优先使用测试注入覆盖值，否则按分钟换算）。"""
        if self._interval_override_sec is not None:
            return self._interval_override_sec
        return float(max(1, int(interval_min)) * 60)

    def _trigger_wakeup(self) -> None:
        """唤醒后台等待协程（兼容同线程或跨线程调用）。"""
        ev = self._wakeup_event
        loop = self._loop
        if ev is None or loop is None or loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            ev.set()
        else:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    async def start(self) -> None:
        """启动后台巡检协程（幂等调用，重复启动不会创建多余任务）。"""
        if self._task is not None and not self._task.done():
            return

        loop = asyncio.get_running_loop()
        self._loop = loop
        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._get_run_lock()
        self._task = asyncio.create_task(self._loop_worker(), name="cs2-auto-refresh-scheduler")

    async def stop(self) -> None:
        """停止后台巡检协程，确保干净取消任务并等待完全退出。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wakeup_event is not None:
            self._wakeup_event.set()

        task = self._task
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        self._task = None
        self._loop = None
        self._stop_event = None
        self._wakeup_event = None
        self.next_run_at = None

    def notify_settings_updated(self, new_settings: Optional[Dict[str, Any]] = None) -> None:
        """响应设置更新：当开启自动巡检时自动解除熔断并唤醒后台调度循环。"""
        settings = new_settings if isinstance(new_settings, dict) else self.db.get_settings()
        raw_enabled = settings.get("auto_refresh_enabled")
        if isinstance(raw_enabled, bool):
            enabled = raw_enabled
        else:
            enabled = str(raw_enabled or "").strip().lower() in ("true", "1", "yes")

        if enabled:
            self.paused_due_to_quota = False
            self.last_error = None

        self._trigger_wakeup()

    def _emit_data_updated(self, reason: str, new_alerts_count: int = 0) -> None:
        if callable(self._on_data_updated):
            try:
                self._on_data_updated(
                    {
                        "reason": reason,
                        "new_alerts_count": int(new_alerts_count),
                    }
                )
            except Exception:
                pass

    def _trip_circuit_breaker(
        self,
        *,
        alert_type: str,
        title: str,
        detail: str,
        error_msg: str,
        refresh_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """触发限流/鉴权熔断：暂停调度、关闭自动巡检开关并写入告警及发送通知。"""
        clean_err = self._sanitize_text(error_msg)
        clean_detail = self._sanitize_text(detail)

        self.paused_due_to_quota = True
        self.last_error = clean_err
        self.next_run_at = None

        # 立即将设置中的 auto_refresh_enabled 置回关闭状态，防止重启后继续撞限
        settings = self.db.update_settings({"auto_refresh_enabled": False})
        webhook_url = str(settings.get("webhook_url") or "").strip()

        alert_id = self.db.add_alert(None, alert_type, title, clean_detail)
        webhook_sent = False
        if alert_id is not None and webhook_url:
            try:
                webhook_sent = AlertManager(self.db).send_webhook(
                    webhook_url,
                    {
                        "id": alert_id,
                        "item_id": None,
                        "alert_type": alert_type,
                        "title": title,
                        "detail": clean_detail,
                        "created_at": int(time.time()),
                    },
                )
                self.db.update_alert_webhook_status(
                    alert_id,
                    "sent" if webhook_sent else "failed",
                    attempts=1,
                    error="" if webhook_sent else "熔断通知发送失败",
                )
            except Exception:
                webhook_sent = False
                self.db.update_alert_webhook_status(alert_id, "failed", attempts=1, error="熔断通知异常")
        elif alert_id is not None:
            self.db.update_alert_webhook_status(alert_id, "skipped", attempts=0, error="")

        self._emit_data_updated("scheduler_circuit_breaker", new_alerts_count=1 if alert_id is not None else 0)

        res_payload: Dict[str, Any] = {
            "ok": False,
            "status": "paused",
            "alert_type": alert_type,
            "alert_id": alert_id,
            "webhook_sent": webhook_sent,
            "error": clean_err,
        }
        if isinstance(refresh_result, dict):
            res_payload["refreshed"] = int(refresh_result.get("refreshed") or 0)
            res_payload["total_targets"] = int(refresh_result.get("total_targets") or 0)
            res_payload["quota_exceeded"] = bool(refresh_result.get("quota_exceeded"))

        self.last_result = res_payload
        return copy.deepcopy(res_payload)

    def _run_refresh_pipeline_sync(self) -> Dict[str, Any]:
        """在线程锁保护下执行同步增量刷新、量化落库、提醒评估与报告归档。"""
        with self._refresh_lock:
            refresh_res = self.client.refresh_watchlist_items(refresh_mode="incremental")
            if isinstance(refresh_res, dict) and refresh_res.get("quota_exceeded"):
                return {
                    "kind": "quota_flag",
                    "refresh_res": refresh_res,
                }

            analysis = analyze_market_snapshot(self.db, persist_signals=True)
            alert_mgr = AlertManager(self.db)
            triggered_alerts = alert_mgr.evaluate_alerts(analysis)
            digest_sent = False
            try:
                settings = self.db.get_settings() or {}
                if bool(settings.get("scheduler_digest_enabled", False)) and str(settings.get("webhook_url") or "").strip():
                    digest_res = alert_mgr.send_scheduler_digest(
                        analysis,
                        refresh_res=refresh_res,
                        triggered_alerts=triggered_alerts,
                    )
                    digest_sent = bool(digest_res.get("ok"))
            except Exception:
                digest_sent = False
            try:
                sync_and_archive_signal_report(
                    self.db,
                    analysis,
                    client=self.client,
                    reports_dir=self._reports_dir,
                )
            except Exception:
                pass
            return {
                "kind": "ok",
                "refresh_res": refresh_res,
                "analysis": analysis,
                "triggered_alerts": triggered_alerts,
                "digest_sent": digest_sent,
            }

    async def run_once(self) -> Dict[str, Any]:
        """执行单次后台增量巡检（默认 refresh_mode='incremental'）、量化重算、报告归档与提醒评估。"""
        lock = self._get_run_lock()
        async with lock:
            # 1) 处于熔断暂停态时直接跳过，严禁继续重试远程请求
            if self.paused_due_to_quota:
                res = {
                    "ok": False,
                    "status": "paused",
                    "reason": "paused_due_to_quota",
                    "error": self.last_error,
                }
                self.last_result = res
                return copy.deepcopy(res)

            # 2) 未配置 API Key 时安全跳过并记录状态
            if not self.client.has_api_key():
                self.last_error = None
                res = {
                    "ok": True,
                    "status": "skipped",
                    "reason": "no_api_key",
                    "refreshed": 0,
                    "total_targets": 0,
                }
                self.last_result = res
                return copy.deepcopy(res)

            self.last_run_at = int(time.time())

            # 3) 在工作线程中持 refresh_lock 串行执行刷新、分析、告警与报告归档
            try:
                outcome = await asyncio.to_thread(self._run_refresh_pipeline_sync)
            except SteamDTQuotaError as exc:
                err_txt = self._sanitize_text(exc) or "SteamDT 接口触发配额上限或 429 限流"
                return await asyncio.to_thread(
                    self._trip_circuit_breaker,
                    alert_type="scheduler_quota_paused",
                    title="后台巡检已熔断暂停（配额/限流）",
                    detail=f"后台自动巡检遇到 SteamDT 配额或限流保护（{err_txt}），已自动暂停并将定时开关置为关闭。请稍后检查额度并在设置中手动重新开启。",
                    error_msg=err_txt,
                )
            except SteamDTAuthError as exc:
                err_txt = self._sanitize_text(exc) or "SteamDT API Key 鉴权失败或已失效"
                return await asyncio.to_thread(
                    self._trip_circuit_breaker,
                    alert_type="scheduler_auth_error",
                    title="后台巡检已暂停（API Key 鉴权异常）",
                    detail=f"后台自动巡检遇到鉴权错误（{err_txt}），已自动暂停并将定时开关置为关闭。请检查设置中的 STEAMDT_API_KEY 后重新开启。",
                    error_msg=err_txt,
                )
            except Exception as exc:
                err_txt = self._sanitize_text(exc)
                self.last_error = err_txt
                res = {
                    "ok": False,
                    "status": "error",
                    "error": err_txt,
                }
                self.last_result = res
                return copy.deepcopy(res)

            # 4) 检查返回值中显式携带的配额耗尽标记
            if outcome.get("kind") == "quota_flag":
                refresh_res = outcome.get("refresh_res") or {}
                errs = refresh_res.get("errors") or []
                err_hint = self._sanitize_text(errs[0]) if errs else "SteamDT 增量刷新触发配额上限"
                return await asyncio.to_thread(
                    self._trip_circuit_breaker,
                    alert_type="scheduler_quota_paused",
                    title="后台巡检已熔断暂停（配额耗尽）",
                    detail=f"后台自动巡检在刷新过程中触发配额上限（{err_hint}），已自动熔断暂停并将定时开关置为关闭。请等待配额重置后在设置中手动恢复。",
                    error_msg=err_hint,
                    refresh_result=refresh_res,
                )

            refresh_res = outcome.get("refresh_res") or {}
            analysis = outcome.get("analysis") or {}
            triggered_alerts = outcome.get("triggered_alerts") or []
            digest_sent = bool(outcome.get("digest_sent", False))

            self._emit_data_updated("scheduler_refresh", new_alerts_count=len(triggered_alerts) + (1 if digest_sent else 0))

            self.last_error = None
            res = {
                "ok": True,
                "status": "completed",
                "refresh_mode": str(refresh_res.get("refresh_mode") or "incremental"),
                "refreshed": int(refresh_res.get("refreshed") or 0),
                "total_targets": int(refresh_res.get("total_targets") or 0),
                "errors": [self._sanitize_text(e) for e in (refresh_res.get("errors") or [])],
                "alerts_triggered": len(triggered_alerts),
                "digest_sent": digest_sent,
                "analyzed_at": analysis.get("analyzed_at"),
            }
            self.last_result = res
            return copy.deepcopy(res)

    async def _wait_until_wakeup_or_stop(self, timeout_sec: Optional[float] = None) -> str:
        """等待超时、唤醒事件或停止事件，返回触发原因：'stop' / 'wakeup' / 'timeout'。"""
        stop_ev = self._stop_event
        wake_ev = self._wakeup_event
        if stop_ev is None or wake_ev is None:
            return "stop"
        if stop_ev.is_set():
            return "stop"
        if wake_ev.is_set():
            wake_ev.clear()
            return "wakeup"

        stop_task = asyncio.create_task(stop_ev.wait())
        wake_task = asyncio.create_task(wake_ev.wait())
        pending: set[asyncio.Task[bool]] = {stop_task, wake_task}
        try:
            done, pending = await asyncio.wait(
                pending,
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_ev.is_set() or stop_task in done:
                return "stop"
            if wake_task in done:
                wake_ev.clear()
                return "wakeup"
            return "timeout"
        finally:
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    async def _loop_worker(self) -> None:
        """后台巡检主循环：空闲时挂起等待，开启后按周期倒计时执行。"""
        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                try:
                    settings = await asyncio.to_thread(self.db.get_settings)
                except Exception as exc:
                    self.last_error = self._sanitize_text(exc)
                    self.next_run_at = None
                    reason = await self._wait_until_wakeup_or_stop(timeout_sec=5.0)
                    if reason == "stop":
                        break
                    continue

                enabled = bool(settings.get("auto_refresh_enabled"))
                if not enabled or self.paused_due_to_quota:
                    self.next_run_at = None
                    reason = await self._wait_until_wakeup_or_stop(timeout_sec=None)
                    if reason == "stop":
                        break
                    continue

                interval_min = int(settings.get("auto_refresh_interval_min") or 60)
                wait_sec = self._effective_interval_sec(interval_min)
                self.next_run_at = int(time.time() + wait_sec)

                reason = await self._wait_until_wakeup_or_stop(timeout_sec=wait_sec)
                if reason == "stop":
                    break
                if reason == "wakeup":
                    # 设置被更新或重开，回到循环顶部按最新配置重新进入倒计时/待机
                    continue

                # 倒计时到达且仍处于启用、未熔断态，执行一次巡检
                latest_settings = await asyncio.to_thread(self.db.get_settings)
                if not latest_settings.get("auto_refresh_enabled") or self.paused_due_to_quota:
                    self.next_run_at = None
                    continue

                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = self._sanitize_text(exc)
        except asyncio.CancelledError:
            raise
        finally:
            self.next_run_at = None

    def get_status(self) -> Dict[str, Any]:
        """返回调度器运行状态快照（绝不包含任何明文 API Key）。"""
        settings = self.db.get_settings()
        running = self._task is not None and not self._task.done()
        return {
            "enabled": bool(settings.get("auto_refresh_enabled", False)),
            "interval_min": int(settings.get("auto_refresh_interval_min") or 60),
            "running": running,
            "paused_due_to_quota": bool(self.paused_due_to_quota),
            "has_api_key": bool(self.client.has_api_key()),
            "last_run_at": self.last_run_at,
            "next_run_at": self.next_run_at if running else None,
            "last_result": copy.deepcopy(self.last_result) if self.last_result is not None else None,
            "last_error": self.last_error,
        }
