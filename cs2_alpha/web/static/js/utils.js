/**
 * CS2 Alpha 通用工具、格式化、图表实例管理与弹窗 Combobox 辅助模块
 */

import {
  CHART_THEME,
  RARITY_COLOR_FALLBACK,
  SKIN_PLACEHOLDER_SVG,
  state,
} from "./state.js";

export const $ = (id) => document.getElementById(id);

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
  return Number(v).toFixed(digits);
}

export function fmtPrice(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
  return `¥${Number(v).toFixed(2)}`;
}

export function fmtPct(v, signed = true) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
  const n = Number(v);
  return `${signed && n > 0 ? "+" : ""}${n.toFixed(2)}%`;
}

export function fmtTs(ts, withYear = false) {
  if (!ts) return "--";
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  const base = `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return withYear ? `${d.getFullYear()}-${base}` : base;
}

export function fmtDateLabel(ts, granularity) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  if (granularity === "hour") {
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:00`;
  }
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function toDatetimeLocalValue(ts) {
  const d = ts ? new Date(Number(ts) * 1000) : new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function ensureChart(key, domId) {
  if (typeof window.echarts === "undefined") return null;
  const dom = $(domId);
  if (!dom) return null;
  if (!state.charts[key]) {
    state.charts[key] = window.echarts.init(dom);
  }
  return state.charts[key];
}

export function safeResizeChart(key) {
  const ch = state.charts[key];
  if (ch && typeof ch.resize === "function") {
    try {
      ch.resize();
    } catch (_err) {
      // 忽略隐藏容器 resize 异常
    }
  }
}

export function getRarityColor(skinMeta) {
  if (!skinMeta) return CHART_THEME.axisLine;
  const c = String(skinMeta.rarity_color || "").trim();
  if (/^#[0-9a-fA-F]{3,8}$/.test(c)) return c;
  const rn = String(skinMeta.rarity_name || "").trim();
  return RARITY_COLOR_FALLBACK[rn] || CHART_THEME.axisLine;
}

export function getSkinImgUrl(skinMeta) {
  const u = skinMeta && typeof skinMeta.image_url === "string" ? skinMeta.image_url.trim() : "";
  return u || SKIN_PLACEHOLDER_SVG;
}

export function attachImgFallback(imgEl) {
  if (!imgEl || imgEl.dataset.fallbackBound === "1") return;
  imgEl.dataset.fallbackBound = "1";
  imgEl.addEventListener("error", () => {
    if (imgEl.dataset.fallbackApplied === "1") return;
    imgEl.dataset.fallbackApplied = "1";
    imgEl.src = SKIN_PLACEHOLDER_SVG;
  });
}

export function bindSkinImgFallbacks(container) {
  if (!container) return;
  container.querySelectorAll("img.skin-thumb").forEach((imgEl) => {
    attachImgFallback(imgEl);
  });
}

export function buildContainerBadgeHtml(skinMeta) {
  if (!skinMeta || !skinMeta.container_badge) return "";
  const isCol = Boolean(skinMeta.is_collection_only);
  const cls = isCol ? "badge-collection-only" : "badge-crate";
  return `<span class="container-badge ${cls}" title="${escapeHtml(skinMeta.container_badge)}">${escapeHtml(
    skinMeta.container_badge
  )}</span>`;
}

export function getPhaseClass(phaseName) {
  if (phaseName === "主升拉盘") return "phase-up";
  if (phaseName === "回调洗盘") return "phase-pullback";
  if (phaseName === "横盘吸筹") return "phase-accum";
  return "phase-chop";
}

export function calcSmaArr(values, period) {
  return values.map((_, i) => {
    if (i + 1 < period) return null;
    let sum = 0;
    for (let j = i - period + 1; j <= i; j += 1) sum += values[j];
    return Number((sum / period).toFixed(2));
  });
}

export function calcRsi14Arr(closes) {
  if (!closes || closes.length < 2) return [];
  const period = 14;
  const out = new Array(closes.length).fill(null);
  let avgGain = 0;
  let avgLoss = 0;
  for (let i = 1; i < closes.length; i += 1) {
    const diff = closes[i] - closes[i - 1];
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? -diff : 0;
    if (i <= period) {
      avgGain += gain / period;
      avgLoss += loss / period;
      if (i === period) {
        const rs = avgLoss === 0 ? 100 : avgGain / avgLoss;
        out[i] = Number((100 - 100 / (1 + rs)).toFixed(2));
      }
    } else {
      avgGain = (avgGain * (period - 1) + gain) / period;
      avgLoss = (avgLoss * (period - 1) + loss) / period;
      const rs = avgLoss === 0 ? 100 : avgGain / avgLoss;
      out[i] = Number((100 - 100 / (1 + rs)).toFixed(2));
    }
  }
  return out;
}

const groupComboboxes = [];

export function closeAllGroupComboboxes() {
  groupComboboxes.forEach((cb) => {
    if (cb && typeof cb.closeMenu === "function") cb.closeMenu();
  });
}

export function openModal(id) {
  const el = $(id);
  if (el) el.classList.remove("hidden");
}

export function closeModal(id) {
  closeAllGroupComboboxes();
  const el = $(id);
  if (el) el.classList.add("hidden");
}

export function getExistingGroupOptions(preferredPool = "watch") {
  const groupMap = new Map();
  const addRows = (rows, pool) => {
    (rows || []).forEach((it) => {
      const name = String(it?.group_name || "").trim();
      if (!name) return;
      let entry = groupMap.get(name);
      if (!entry) {
        entry = { name, watchCount: 0, holdingCount: 0, preset: false };
        groupMap.set(name, entry);
      }
      if (pool === "holding") entry.holdingCount += 1;
      else entry.watchCount += 1;
    });
  };

  addRows(state.dashboard?.watchlist, "watch");
  addRows(state.dashboard?.holdings, "holding");

  const list = Array.from(groupMap.values());
  list.sort((a, b) => {
    const aPref = preferredPool === "holding" ? a.holdingCount : a.watchCount;
    const bPref = preferredPool === "holding" ? b.holdingCount : b.watchCount;
    if ((aPref > 0) !== (bPref > 0)) return aPref > 0 ? -1 : 1;
    if (bPref !== aPref) return bPref - aPref;
    const totalDiff = b.watchCount + b.holdingCount - (a.watchCount + a.holdingCount);
    if (totalDiff !== 0) return totalDiff;
    return a.name.localeCompare(b.name, "zh-CN");
  });

  const formatted = list.map((g) => {
    let meta = "";
    if (g.watchCount > 0 && g.holdingCount > 0) {
      meta = `观察 ${g.watchCount} · 持仓 ${g.holdingCount}`;
    } else if (g.holdingCount > 0) {
      meta = `持仓池 · ${g.holdingCount}件`;
    } else {
      meta = `观察池 · ${g.watchCount}件`;
    }
    return { name: g.name, meta };
  });

  const presets = preferredPool === "holding" ? ["我的持仓"] : ["自选候选", "默认观察"];
  presets.forEach((pName) => {
    if (!groupMap.has(pName)) {
      formatted.push({ name: pName, meta: "默认推荐" });
    }
  });
  return formatted;
}

export function setupGroupCombobox({ wrapId, inputId, toggleId, dropdownId, getPreferredPool }) {
  const wrap = $(wrapId);
  const input = $(inputId);
  const toggle = $(toggleId);
  const dropdown = $(dropdownId);
  if (!wrap || !input || !toggle || !dropdown) return null;

  let isOpen = false;

  const renderOptions = (filterText = "") => {
    const preferredPool = typeof getPreferredPool === "function" ? getPreferredPool() : "watch";
    const currentVal = input.value.trim();
    const q = String(filterText || "").trim().toLowerCase();
    const allOpts = getExistingGroupOptions(preferredPool);
    const matched = q ? allOpts.filter((opt) => opt.name.toLowerCase().includes(q)) : allOpts;

    let html = '<div class="combo-dropdown-head">已有分组（点击直接选用）</div>';
    if (!matched.length) {
      const tip = filterText.trim()
        ? `将新建分组「${escapeHtml(filterText.trim())}」（直接确认即可）`
        : "暂无已有分组，请直接输入名称";
      html += `<div class="combo-empty">${tip}</div>`;
    } else {
      html += matched
        .map((opt) => {
          const activeCls = currentVal === opt.name ? " active" : "";
          return `
            <button type="button" class="combo-option${activeCls}" role="option" data-group-val="${escapeHtml(opt.name)}">
              <span class="combo-option-name">${escapeHtml(opt.name)}</span>
              <span class="combo-option-meta mono">${escapeHtml(opt.meta)}</span>
            </button>`;
        })
        .join("");
    }
    dropdown.innerHTML = html;
    dropdown.querySelectorAll(".combo-option[data-group-val]").forEach((btn) => {
      btn.addEventListener("mousedown", (ev) => {
        ev.preventDefault();
        input.value = btn.dataset.groupVal || "";
        closeMenu();
        input.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
  };

  const openMenu = (showAll = true) => {
    closeAllGroupComboboxes();
    isOpen = true;
    renderOptions(showAll ? "" : input.value);
    dropdown.classList.remove("hidden");
    toggle.setAttribute("aria-expanded", "true");
  };

  const closeMenu = () => {
    if (!isOpen && dropdown.classList.contains("hidden")) return;
    isOpen = false;
    dropdown.classList.add("hidden");
    toggle.setAttribute("aria-expanded", "false");
  };

  const refresh = () => {
    if (isOpen) renderOptions("");
  };

  toggle.addEventListener("mousedown", (ev) => {
    ev.preventDefault();
    if (isOpen) {
      closeMenu();
    } else {
      input.focus();
      openMenu(true);
    }
  });

  input.addEventListener("focus", () => {
    openMenu(true);
  });

  input.addEventListener("input", () => {
    if (!isOpen) isOpen = true;
    renderOptions(input.value);
    dropdown.classList.remove("hidden");
    toggle.setAttribute("aria-expanded", "true");
  });

  wrap.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && isOpen) {
      ev.stopPropagation();
      closeMenu();
    }
  });

  document.addEventListener("mousedown", (ev) => {
    if (isOpen && !wrap.contains(ev.target)) {
      closeMenu();
    }
  });

  const handle = { openMenu, closeMenu, refresh };
  groupComboboxes.push(handle);
  return handle;
}
