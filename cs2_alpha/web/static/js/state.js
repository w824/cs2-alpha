/**
 * CS2 Alpha 量化终端状态与常量配置模块（零构建原生 ES Module）
 */

// 离线/无图/断网兜底：金融清透浅色内联 SVG 枪械轮廓占位图
export const SKIN_PLACEHOLDER_SVG =
  "data:image/svg+xml;charset=utf-8," +
  "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 120 72'>" +
  "<rect width='120' height='72' rx='8' fill='%23f1f5f9'/>" +
  "<path d='M16 40 L38 40 L44 33 L76 33 L82 28 L96 28 L96 33 L106 33 L106 37 L88 37 L82 41 L64 41 L61 52 L53 52 L55 41 L37 41 L26 51 L16 51 Z' fill='%23cbd5e1' stroke='%2394a3b8' stroke-width='1.5'/>" +
  "<rect x='50' y='26' width='18' height='4' rx='1' fill='%2394a3b8'/>" +
  "</svg>";

export const CHART_THEME = {
  textPrimary: "#0f172a",
  textSecondary: "#475569",
  textMuted: "#64748b",
  gridLine: "#edf1f7",
  gridLineSoft: "#f1f5f9",
  axisLine: "#cbd5e1",
  tooltipBg: "#ffffff",
  tooltipBorder: "#cbd5e1",
  pointerLine: "#2563eb",
  pointerLabelBg: "#2563eb",
  pointerLabelText: "#ffffff",
  accent: "#2563eb",
  accentSoft: "rgba(37, 99, 235, 0.14)",
  amber: "#d97706",
  purple: "#7c3aed",
  cyan: "#0891b2",
  slate: "#64748b",
  green: "#059669",
  red: "#dc2626",
  ma5: "#f59e0b",
  ma10: "#f43f5e",
  ma20: "#2563eb",
  ma60: "#64748b",
  bollUpper: "rgba(217, 119, 6, 0.72)",
  bollMid: "rgba(100, 116, 139, 0.65)",
  bollLower: "rgba(8, 145, 178, 0.72)",
  coneOuter: "rgba(37, 99, 235, 0.08)",
  coneInner: "rgba(37, 99, 235, 0.16)",
  coneMid: "#2563eb",
  buyZoneBg: "rgba(37, 99, 235, 0.07)",
  buyZoneBorder: "rgba(37, 99, 235, 0.36)",
  labelBg: "rgba(255, 255, 255, 0.92)",
  labelBorder: "#cbd5e1",
  radarSplitLine: "#e2e8f0",
  radarSplitAreas: ["rgba(248, 250, 252, 0.9)", "rgba(255, 255, 255, 0.96)"],
  zoomBg: "#f8fafc",
  zoomFiller: "rgba(37, 99, 235, 0.12)",
  zoomBorder: "#cbd5e1",
  zoomHandle: "#94a3b8",
};

export const CHART_PREFS_STORAGE_KEY = "cs2_alpha_chart_prefs_v3";
export const DESKTOP_NOTIFY_STORAGE_KEY = "cs2_alpha_desktop_notify_v1";

export const RARITY_COLOR_FALLBACK = {
  违禁: "#d97706",
  隐秘: "#dc2626",
  非凡: "#dc2626",
  保密: "#9333ea",
  受限: "#7c3aed",
  军规级: "#2563eb",
  军规: "#2563eb",
  工业级: "#0284c7",
  工业: "#0284c7",
  消费级: "#64748b",
  消费: "#64748b",
};

export const MODAL_IDS = [
  "modal-import",
  "modal-item-edit",
  "modal-settings",
  "modal-broad-detail",
  "modal-pk-compare",
  "modal-anomaly-radar",
  "modal-position",
  "modal-close-trade",
  "modal-add-lot",
  "modal-ledger",
  "modal-holding-pnl",
  "modal-portfolio",
  "modal-backtest",
  "modal-events",
  "drawer-alerts",
];

export function loadChartPrefs() {
  const defaults = {
    showMaBasic: true,
    showLevels: true,
    showMaExtra: false,
    showBoll: false,
    showCone: false,
    showChangepoints: false,
    showMarketEvents: true,
    subTab: "macd",
  };
  try {
    const raw = window.localStorage.getItem(CHART_PREFS_STORAGE_KEY);
    if (!raw) return defaults;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return defaults;
    const allowedTabs = new Set(["macd", "rsi", "supply", "none"]);
    return {
      showMaBasic: parsed.showMaBasic !== undefined ? Boolean(parsed.showMaBasic) : defaults.showMaBasic,
      showLevels: parsed.showLevels !== undefined ? Boolean(parsed.showLevels) : defaults.showLevels,
      showMaExtra: parsed.showMaExtra !== undefined ? Boolean(parsed.showMaExtra) : defaults.showMaExtra,
      showBoll: parsed.showBoll !== undefined ? Boolean(parsed.showBoll) : defaults.showBoll,
      showCone: parsed.showCone !== undefined ? Boolean(parsed.showCone) : defaults.showCone,
      showChangepoints:
        parsed.showChangepoints !== undefined ? Boolean(parsed.showChangepoints) : defaults.showChangepoints,
      showMarketEvents:
        parsed.showMarketEvents !== undefined ? Boolean(parsed.showMarketEvents) : defaults.showMarketEvents,
      subTab: allowedTabs.has(parsed.subTab) ? parsed.subTab : defaults.subTab,
    };
  } catch (_err) {
    return defaults;
  }
}

export function loadDesktopNotifyPref() {
  try {
    return window.localStorage.getItem(DESKTOP_NOTIFY_STORAGE_KEY) === "1";
  } catch (_err) {
    return false;
  }
}

export function saveDesktopNotifyPref(enabled) {
  try {
    window.localStorage.setItem(DESKTOP_NOTIFY_STORAGE_KEY, enabled ? "1" : "0");
  } catch (_err) {
    // 忽略无痕模式或存储受限
  }
}

const initialPrefs = loadChartPrefs();

export const state = {
  horizon: null,
  colorScheme: "cn_red_up",
  activePool: "watch",
  filterText: "",
  watchFilterMode: "all", // all | not_vetoed | in_buy_zone | collection_only
  watchFilterGroup: "",
  selectedItemId: null,
  granularity: "day",
  platform: "YOUPIN",
  showMaBasic: initialPrefs.showMaBasic,
  showLevels: initialPrefs.showLevels,
  showMaExtra: initialPrefs.showMaExtra,
  showBoll: initialPrefs.showBoll,
  showCone: initialPrefs.showCone,
  showChangepoints: initialPrefs.showChangepoints,
  showMarketEvents: initialPrefs.showMarketEvents,
  subTab: initialPrefs.subTab,
  chartFocusMode: false,
  chartCtx: null,
  lastSnapshotsData: null,
  pkSelectedIds: [],
  pkDays: 30,
  dashboard: null,
  currentDetail: null,
  resolveResults: [],
  alerts: { unread_count: 0, items: [] },
  dismissedBannerAlertId: null,
  settingsHasWebhook: false,
  settingsMaskedWebhook: "",
  settingsClearWebhookRequested: false,
  settingsHasAiKey: false,
  settingsMaskedAiKey: "",
  settingsClearAiKeyRequested: false,
  lastAiPromptText: "",
  desktopNotifyEnabled: loadDesktopNotifyPref(),
  alertSoundEnabled: true,
  marketEvents: [],
  quotaBadge: null,
  portfolioData: null,
  portfolioDim: "by_collection",
  backtestResult: null,
  sseStatus: "connecting", // connecting | live | polling | offline
  lastWriteVersion: null,
  holdingPnl: {
    mode: "gross",
    search: "",
    filter: "all",
    sortKey: "pnl",
    sortDir: "desc",
    showSparkline: true,
    expandedIds: [],
  },
  charts: {
    spark: null,
    main: null,
    sub: null,
    supply: null,
    radar: null,
    broadKline: null,
    broadRsi: null,
    broadIntraday: null,
    pkReturn: null,
    pkRadar: null,
    ledgerEquity: null,
    portfolioConc: null,
    backtestEquity: null,
  },
};

export function saveChartPrefs() {
  try {
    window.localStorage.setItem(
      CHART_PREFS_STORAGE_KEY,
      JSON.stringify({
        showMaBasic: state.showMaBasic,
        showLevels: state.showLevels,
        showMaExtra: state.showMaExtra,
        showBoll: state.showBoll,
        showCone: state.showCone,
        showChangepoints: state.showChangepoints,
        showMarketEvents: state.showMarketEvents,
        subTab: state.subTab,
      })
    );
  } catch (_err) {
    // 忽略无痕模式或存储受限
  }
}

export function getColors() {
  if (state.colorScheme === "intl_green_up") {
    return {
      up: CHART_THEME.green,
      down: CHART_THEME.red,
      upArea: "rgba(5, 150, 105, 0.14)",
      downArea: "rgba(220, 38, 38, 0.14)",
    };
  }
  return {
    up: CHART_THEME.red,
    down: CHART_THEME.green,
    upArea: "rgba(220, 38, 38, 0.14)",
    downArea: "rgba(5, 150, 105, 0.14)",
  };
}

export function applyColorScheme(scheme) {
  state.colorScheme = scheme === "intl_green_up" ? "intl_green_up" : "cn_red_up";
  document.documentElement.setAttribute("data-color-scheme", state.colorScheme);
  const lbl = document.getElementById("color-scheme-label");
  if (lbl) {
    lbl.textContent = state.colorScheme === "intl_green_up" ? "绿涨红跌" : "红涨绿跌";
  }
}
