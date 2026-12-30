/**
 * CS2 Alpha API 请求、Toast 提示与图表开关（show_boll/show_cone）防抖同步模块
 */

import { state } from "./state.js";
import { $ } from "./utils.js";

export function showToast(message, type = "info", durationMs = 3600) {
  const container = $("toast-container");
  if (!container) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, durationMs);
}

export async function apiFetch(url, options = {}) {
  const opts = { ...options };
  const timeoutMs = opts.timeoutMs !== undefined ? Number(opts.timeoutMs) : 30000;
  delete opts.timeoutMs;

  const headers = { ...(opts.headers || {}) };
  if (opts.body !== undefined && typeof opts.body !== "string") {
    opts.body = JSON.stringify(opts.body);
    headers["Content-Type"] = "application/json";
  }
  opts.headers = headers;

  let controller = null;
  let timer = null;
  if (Number.isFinite(timeoutMs) && timeoutMs > 0 && !opts.signal && typeof AbortController !== "undefined") {
    controller = new AbortController();
    opts.signal = controller.signal;
    timer = window.setTimeout(() => controller.abort(), timeoutMs);
  }

  let resp;
  try {
    resp = await fetch(url, opts);
  } catch (fetchErr) {
    if (fetchErr && fetchErr.name === "AbortError") {
      const err = new Error(`请求超时（>${Math.round(timeoutMs / 1000)}s），请检查网络连接或后端服务状态。`);
      err.isTimeout = true;
      throw err;
    }
    throw fetchErr;
  } finally {
    if (timer !== null) {
      window.clearTimeout(timer);
    }
  }

  let data = null;
  const text = await resp.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (_err) {
      data = { detail: text };
    }
  }
  if (!resp.ok) {
    const msg = (data && (data.detail || data.error || data.message)) || `请求失败 (HTTP ${resp.status})`;
    const err = new Error(msg);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

// show_boll / show_cone 工具栏与后端设置 300ms 防抖双向同步
let _chartSyncTimer = null;
let _pendingChartSettings = {};

export function cancelPendingChartSettingSync() {
  if (_chartSyncTimer !== null) {
    window.clearTimeout(_chartSyncTimer);
    _chartSyncTimer = null;
  }
  _pendingChartSettings = {};
}

export function scheduleChartSettingSync(partialSettings = {}, delayMs = 300) {
  if (partialSettings && typeof partialSettings === "object") {
    if ("show_boll" in partialSettings) {
      _pendingChartSettings.show_boll = Boolean(partialSettings.show_boll);
    }
    if ("show_cone" in partialSettings) {
      _pendingChartSettings.show_cone = Boolean(partialSettings.show_cone);
    }
  }

  if (_chartSyncTimer !== null) {
    window.clearTimeout(_chartSyncTimer);
  }

  _chartSyncTimer = window.setTimeout(async () => {
    _chartSyncTimer = null;
    const payload = { ..._pendingChartSettings };
    _pendingChartSettings = {};
    if (!Object.keys(payload).length) return;

    try {
      const saved = await apiFetch("/api/settings", {
        method: "POST",
        body: payload,
      });
      if (state.dashboard && state.dashboard.settings && saved) {
        if ("show_boll" in saved) state.dashboard.settings.show_boll = Boolean(saved.show_boll);
        if ("show_cone" in saved) state.dashboard.settings.show_cone = Boolean(saved.show_cone);
      }
    } catch (_err) {
      // 工具栏重绘已在本地即时生效，网络异常静默提示不打断看盘
      showToast("图表默认显示偏好同步至后端失败，将在下次保存设置时重试。", "warn", 2600);
    }
  }, delayMs);
}
