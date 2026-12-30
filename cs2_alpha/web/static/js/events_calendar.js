/**
 * F7：CS2 赛事/促销/版本事件日历标注与 K 线旗标映射模块
 */

import { CHART_THEME, state } from "./state.js";
import { $, escapeHtml, openModal } from "./utils.js";
import { apiFetch, showToast } from "./api.js";

const CATEGORY_META = {
  major: { label: "Major 赛事", color: "#d97706" },
  sale: { label: "Steam 促销", color: "#0284c7" },
  update: { label: "版本/武器箱", color: "#7c3aed" },
  custom: { label: "自定义标注", color: "#ea580c" },
};

function toBeijingYmd(rawTs) {
  let ts = Number(rawTs || 0);
  if (!Number.isFinite(ts) || ts <= 0) return "";
  if (ts > 1e11) ts = Math.floor(ts / 1000);
  const d = new Date((ts + 8 * 3600) * 1000);
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  const day = String(d.getUTCDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

/**
 * 将市场事件按 K 线实际 timestamp 转成北京时间 YYYY-MM-DD 后精确映射至索引 xAxis，
 * 若某事件落在区间中间的非交易日，则就近贴合到不早于该日期的第一个 K 线点。
 */
export function buildEventMarkLines(points, events) {
  if (!Array.isArray(points) || !points.length || !Array.isArray(events) || !events.length) {
    return [];
  }
  const dayList = points.map((p) => toBeijingYmd(p && (p.timestamp ?? p.t)));
  const validDays = dayList.filter(Boolean);
  if (!validDays.length) return [];
  const minDay = validDays[0];
  const maxDay = validDays[validDays.length - 1];

  const markLines = [];
  const usedIdx = new Set();

  events.forEach((ev) => {
    const dStr = String((ev && ev.event_date) || "").trim();
    if (!dStr || dStr < minDay || dStr > maxDay) return;

    let targetIdx = dayList.indexOf(dStr);
    if (targetIdx < 0) {
      targetIdx = dayList.findIndex((d) => d && d >= dStr);
    }
    if (targetIdx < 0) return;

    const cat = CATEGORY_META[ev.category] || CATEGORY_META.custom;
    const isTopSlot = !usedIdx.has(targetIdx);
    usedIdx.add(targetIdx);

    markLines.push({
      xAxis: targetIdx,
      name: ev.title,
      lineStyle: { color: cat.color, width: 1.2, type: "dotted" },
      label: {
        show: true,
        position: isTopSlot ? "insideStartTop" : "insideEndTop",
        color: cat.color,
        fontSize: 10,
        fontWeight: 600,
        backgroundColor: CHART_THEME.labelBg,
        borderColor: cat.color,
        borderWidth: 1,
        padding: [1, 4],
        borderRadius: 3,
        formatter: `⚑ ${ev.title}`,
      },
    });
  });
  return markLines;
}

export async function loadMarketEvents() {
  try {
    const res = await apiFetch("/api/events/calendar");
    state.marketEvents = Array.isArray(res.events) ? res.events : [];
    renderEventsTable();
  } catch (err) {
    showToast(`加载事件日历失败：${err.message}`, "error");
  }
}

export function renderEventsTable() {
  const tbody = $("events-calendar-tbody");
  if (!tbody) return;
  const rows = state.marketEvents || [];
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#64748b;">暂无事件日历数据</td></tr>';
    return;
  }
  tbody.innerHTML = rows
    .slice()
    .reverse()
    .map((ev) => {
      const cat = CATEGORY_META[ev.category] || CATEGORY_META.custom;
      const srcTag = ev.is_builtin ? "内置" : "自定义";
      return `
        <tr>
          <td class="mono">${escapeHtml(ev.event_date)}</td>
          <td><span class="event-cat-pill" style="color:${cat.color};border-color:${cat.color};">${escapeHtml(cat.label)}</span></td>
          <td><strong>${escapeHtml(ev.title)}</strong> <span class="hint-text">(${srcTag})</span></td>
          <td>${escapeHtml(ev.impact_note || "-")}</td>
          <td><button type="button" class="btn-tiny danger" data-del-event="${ev.id}">删除</button></td>
        </tr>`;
    })
    .join("");
}

export async function openEventsModal() {
  openModal("modal-events");
  await loadMarketEvents();
}

export async function handleAddMarketEvent({ onReloadCharts } = {}) {
  const dateVal = ($("event-add-date")?.value || "").trim();
  const catVal = ($("event-add-category")?.value || "custom").trim();
  const titleVal = ($("event-add-title")?.value || "").trim();
  const noteVal = ($("event-add-note")?.value || "").trim();
  const errEl = $("events-error-msg");
  errEl?.classList.add("hidden");

  if (!dateVal || !titleVal) {
    if (errEl) {
      errEl.textContent = "请填写事件日期和事件标题。";
      errEl.classList.remove("hidden");
    }
    return;
  }

  try {
    await apiFetch("/api/events/calendar", {
      method: "POST",
      body: {
        event_date: dateVal,
        category: catVal,
        title: titleVal,
        impact_note: noteVal,
      },
    });
    if ($("event-add-title")) $("event-add-title").value = "";
    if ($("event-add-note")) $("event-add-note").value = "";
    showToast("已添加市场事件标注。", "success");
    await loadMarketEvents();
    if (typeof onReloadCharts === "function") onReloadCharts();
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }
}

export async function handleDeleteMarketEvent(eventId, { onReloadCharts } = {}) {
  try {
    await apiFetch(`/api/events/calendar/${eventId}`, { method: "DELETE" });
    showToast("已删除该事件标注。", "success");
    await loadMarketEvents();
    if (typeof onReloadCharts === "function") onReloadCharts();
  } catch (err) {
    showToast(`删除事件失败：${err.message}`, "error");
  }
}
