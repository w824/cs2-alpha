/**
 * CS2 Alpha SSE 实时同步模块（EventSource + 指数退避重连 + 60s /api/health 版本戳降级轮询 + 可选桌面通知）
 */

import { saveDesktopNotifyPref, state } from "./state.js";
import { $ } from "./utils.js";
import { apiFetch, showToast } from "./api.js";

const POLL_INTERVAL_MS = 60000;
const BASE_BACKOFF_MS = 1500;
const MAX_BACKOFF_MS = 30000;
const MAX_SSE_FAILURES_BEFORE_POLL = 3;
const SSE_SYNC_DEBOUNCE_MS = 120;

let _eventSource = null;
let _reconnectTimer = null;
let _pollTimer = null;
let _syncDebounceTimer = null;
let _sseFailureCount = 0;
let _refreshInFlight = false;
let _pendingRefreshPayload = null;
let _onDataUpdatedCb = null;
let _stopped = false;

export function updateSseStatusIndicator(status = state.sseStatus) {
  state.sseStatus = status;
  const pill = $("sse-status-pill");
  if (!pill) return;

  pill.classList.remove("sse-live", "sse-polling", "sse-offline");
  if (status === "live") {
    pill.textContent = "实时同步";
    pill.title = "SSE 实时通道已连接（后台巡检或数据变更将自动无感同步）";
    pill.classList.add("sse-live");
  } else if (status === "polling") {
    pill.textContent = "60s轮询";
    pill.title = "SSE 重连失败，已降级为每 60 秒轮询 /api/health 版本戳；点击尝试重连 SSE";
    pill.classList.add("sse-polling");
  } else if (status === "connecting") {
    pill.textContent = "连接中...";
    pill.title = "正在连接 /api/events 实时推送通道";
  } else {
    pill.textContent = "离线";
    pill.title = "实时同步未连接，点击重连";
    pill.classList.add("sse-offline");
  }
}

export function syncDesktopNotifyUi() {
  const chk = $("settings-desktop-notify");
  if (chk) {
    chk.checked = Boolean(state.desktopNotifyEnabled);
  }
  const btn = $("btn-desktop-notify-toggle");
  if (btn) {
    const labelEl = $("desktop-notify-label");
    if (labelEl) {
      labelEl.textContent = state.desktopNotifyEnabled ? "已开启" : "已关闭";
    }
    btn.classList.toggle("is-active", Boolean(state.desktopNotifyEnabled));
  }
}

export async function toggleDesktopNotify(forceState = null) {
  const next = forceState === null ? !state.desktopNotifyEnabled : Boolean(forceState);
  if (!next) {
    state.desktopNotifyEnabled = false;
    saveDesktopNotifyPref(false);
    syncDesktopNotifyUi();
    return false;
  }

  if (typeof window === "undefined" || typeof window.Notification === "undefined") {
    state.desktopNotifyEnabled = false;
    saveDesktopNotifyPref(false);
    syncDesktopNotifyUi();
    showToast("当前浏览器环境不支持桌面通知（Notification API 不可用）。", "warn");
    return false;
  }

  try {
    let perm = window.Notification.permission;
    if (perm === "default" && typeof window.Notification.requestPermission === "function") {
      perm = await window.Notification.requestPermission();
    }
    if (perm === "granted") {
      state.desktopNotifyEnabled = true;
      saveDesktopNotifyPref(true);
      syncDesktopNotifyUi();
      showToast("已开启浏览器桌面通知（后台数据更新或新提醒时将弹窗提示）。", "success");
      return true;
    }
    state.desktopNotifyEnabled = false;
    saveDesktopNotifyPref(false);
    syncDesktopNotifyUi();
    showToast("浏览器未授予桌面通知权限，仅保留页内 Toast 提示。", "warn");
    return false;
  } catch (_err) {
    state.desktopNotifyEnabled = false;
    saveDesktopNotifyPref(false);
    syncDesktopNotifyUi();
    return false;
  }
}

export function playAlertChime(severity = "normal") {
  if (!state.alertSoundEnabled) return;
  if (typeof window === "undefined") return;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  if (!AudioCtx) return;
  try {
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const freqs = severity === "urgent" ? [440, 349.23] : [587.33, 880];
    freqs.forEach((f, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = severity === "urgent" ? "triangle" : "sine";
      osc.frequency.setValueAtTime(f, now + idx * 0.14);
      gain.gain.setValueAtTime(0.08, now + idx * 0.14);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * 0.14 + 0.16);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.14);
      osc.stop(now + idx * 0.14 + 0.17);
    });
    window.setTimeout(() => {
      ctx.close().catch(() => {});
    }, 600);
  } catch (_err) {
    // 忽略浏览器自动播放限制或无音频硬件异常
  }
}

function sendDesktopNotification(title, body) {
  if (!state.desktopNotifyEnabled) return;
  if (typeof window === "undefined" || typeof window.Notification === "undefined") return;
  if (window.Notification.permission !== "granted") return;
  try {
    new window.Notification(title, {
      body,
      tag: "cs2-alpha-sync",
    });
  } catch (_err) {
    // 忽略浏览器桌面通知弹窗异常，绝不阻断主流程
  }
}

async function triggerSyncRefresh(payload = {}) {
  const incomingVer =
    payload && payload.db_write_version !== undefined && payload.db_write_version !== null
      ? Number(payload.db_write_version)
      : null;
  const alertCnt = Number(payload?.new_alerts_count || 0);
  const alreadySynced =
    incomingVer !== null &&
    Number.isFinite(incomingVer) &&
    state.lastWriteVersion !== null &&
    Number.isFinite(Number(state.lastWriteVersion)) &&
    incomingVer <= Number(state.lastWriteVersion);

  // 本标签页主动发起写操作并已完成 loadDashboard 刷新时，跳过重复拉取与重复提示
  if (alreadySynced && alertCnt <= 0) {
    return;
  }
  if (incomingVer !== null && Number.isFinite(incomingVer)) {
    state.lastWriteVersion = Math.max(Number(state.lastWriteVersion ?? -1), incomingVer);
  }
  if (_refreshInFlight) {
    _pendingRefreshPayload = payload;
    return;
  }

  _refreshInFlight = true;
  try {
    if (!alreadySynced && typeof _onDataUpdatedCb === "function") {
      await _onDataUpdatedCb(payload);
    }
    const reasonMap = {
      market_refreshed: "行情刷新完成",
      refresh: "行情刷新完成",
      scheduler_refresh: "后台巡检完成",
      scheduler: "后台巡检完成",
      items_imported: "导入完成",
      import: "导入完成",
      settings_updated: "系统设置已同步",
      settings: "系统设置已同步",
      holding_closed: "平仓账本已更新",
      close_trade: "平仓账本已更新",
      lot_added: "持仓批次已追加",
      lot_deleted: "持仓批次已更新",
      event_added: "事件日历已更新",
      event_deleted: "事件日历已更新",
      backup_restored: "脱敏备份恢复完成",
      batch_deleted: "批量删除已同步",
      batch_delete: "批量删除已同步",
      batch_grouped: "批量改分组已同步",
      batch_group: "批量改分组已同步",
      converted_to_holding: "已转为持仓",
      item_updated: "条目参数已更新",
      item_deleted: "条目已删除",
      metadata_synced: "元数据已同步",
      alerts_read: "提醒状态已同步",
    };
    const reasonTxt = reasonMap[payload?.reason] || "行情数据已更新";
    let toastMsg =
      alertCnt > 0
        ? `${reasonTxt}，触发 ${alertCnt} 条新提醒，看板已自动同步。`
        : `${reasonTxt}，看板已自动无感同步。`;
    let notifyTitle = "CS2 Alpha 量化看板更新";
    let notifyBody = toastMsg;
    let severity = "normal";

    if (alertCnt > 0) {
      try {
        const res = await apiFetch("/api/alerts?limit=5");
        const unread = (res.items || []).find((a) => !a.is_read) || (res.items || [])[0];
        if (unread) {
          notifyTitle = unread.title || notifyTitle;
          notifyBody = unread.detail || notifyBody;
          if (String(unread.alert_type || "").includes("stop")) {
            severity = "urgent";
          }
          toastMsg = `${notifyTitle}：${notifyBody}`;
        }
      } catch (_err) {
        // 拉取详情失败时保留通用提示
      }
      playAlertChime(severity);
    }

    showToast(toastMsg, alertCnt > 0 ? "warn" : "info", 3500);
    if (alertCnt > 0 || payload?.reason === "scheduler_refresh" || payload?.reason === "scheduler") {
      sendDesktopNotification(notifyTitle, notifyBody);
    }
  } finally {
    _refreshInFlight = false;
    if (_pendingRefreshPayload) {
      const nextPayload = _pendingRefreshPayload;
      _pendingRefreshPayload = null;
      await triggerSyncRefresh(nextPayload);
    }
  }
}

function stopFallbackPolling() {
  if (_pollTimer !== null) {
    window.clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

function startFallbackPolling() {
  if (_pollTimer !== null || _stopped) return;
  updateSseStatusIndicator("polling");

  _pollTimer = window.setInterval(async () => {
    if (_stopped) return;
    try {
      const health = await apiFetch("/api/health");
      const nextVer = health && health.db_write_version !== undefined ? Number(health.db_write_version) : null;
      if (nextVer !== null) {
        if (state.lastWriteVersion !== null && nextVer !== state.lastWriteVersion) {
          await triggerSyncRefresh({ db_write_version: nextVer, reason: "poll" });
        } else {
          state.lastWriteVersion = nextVer;
        }
      }
    } catch (_err) {
      // 轮询失败静默等待下一轮
    }
  }, POLL_INTERVAL_MS);
}

function scheduleSseReconnect() {
  if (_stopped) return;
  if (_reconnectTimer !== null) {
    window.clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }

  _sseFailureCount += 1;
  if (_sseFailureCount >= MAX_SSE_FAILURES_BEFORE_POLL) {
    startFallbackPolling();
  }

  const exp = Math.min(_sseFailureCount - 1, 5);
  const delay = Math.min(BASE_BACKOFF_MS * Math.pow(2, exp), MAX_BACKOFF_MS);
  _reconnectTimer = window.setTimeout(() => {
    _reconnectTimer = null;
    if (!_stopped) connectEventSource();
  }, delay);
}

function closeEventSource() {
  if (_eventSource) {
    try {
      _eventSource.close();
    } catch (_err) {
      // 忽略关闭异常
    }
    _eventSource = null;
  }
}

function connectEventSource() {
  if (_stopped) return;
  closeEventSource();

  if (typeof window === "undefined" || typeof window.EventSource === "undefined") {
    startFallbackPolling();
    return;
  }

  if (_sseFailureCount === 0) {
    updateSseStatusIndicator("connecting");
  }

  try {
    const es = new window.EventSource("/api/events");
    _eventSource = es;

    es.addEventListener("connected", (ev) => {
      _sseFailureCount = 0;
      stopFallbackPolling();
      updateSseStatusIndicator("live");
      try {
        const info = ev.data ? JSON.parse(ev.data) : null;
        if (info && info.db_write_version !== undefined && info.db_write_version !== null) {
          const ver = Number(info.db_write_version);
          if (state.lastWriteVersion !== null && ver !== state.lastWriteVersion) {
            triggerSyncRefresh({ db_write_version: ver, reason: "reconnect" });
          } else {
            state.lastWriteVersion = ver;
          }
        }
      } catch (_err) {
        // 忽略握手数据解析异常
      }
    });

    es.addEventListener("data_updated", (ev) => {
      let payload = {};
      try {
        payload = ev.data ? JSON.parse(ev.data) : {};
      } catch (_err) {
        payload = {};
      }
      if (_syncDebounceTimer !== null) {
        window.clearTimeout(_syncDebounceTimer);
      }
      _syncDebounceTimer = window.setTimeout(() => {
        _syncDebounceTimer = null;
        if (!_stopped) {
          triggerSyncRefresh(payload);
        }
      }, SSE_SYNC_DEBOUNCE_MS);
    });

    es.onopen = () => {
      _sseFailureCount = 0;
      stopFallbackPolling();
      updateSseStatusIndicator("live");
    };

    es.onerror = () => {
      closeEventSource();
      if (!_stopped) {
        scheduleSseReconnect();
      }
    };
  } catch (_err) {
    scheduleSseReconnect();
  }
}

export function initSseSync({ onDataUpdated } = {}) {
  _stopped = false;
  _onDataUpdatedCb = onDataUpdated || null;
  _sseFailureCount = 0;
  syncDesktopNotifyUi();
  connectEventSource();
}

export function reconnectSseNow() {
  if (_reconnectTimer !== null) {
    window.clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }
  _sseFailureCount = 0;
  stopFallbackPolling();
  connectEventSource();
}

export function stopSseSync() {
  _stopped = true;
  if (_reconnectTimer !== null) {
    window.clearTimeout(_reconnectTimer);
    _reconnectTimer = null;
  }
  stopFallbackPolling();
  closeEventSource();
  updateSseStatusIndicator("offline");
}
