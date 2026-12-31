/**
 * CS2 Alpha 量化终端主控制流模块（观察池多维筛选/批量操作、图表双向同步、事件总线与初始化）
 */

import { MODAL_IDS, applyColorScheme, saveChartPrefs, state } from "./state.js";
import {
  $,
  bindSkinImgFallbacks,
  buildContainerBadgeHtml,
  closeModal,
  ensureChart,
  escapeHtml,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtTs,
  getRarityColor,
  getSkinImgUrl,
  openModal,
  safeResizeChart,
  setupGroupCombobox,
  attachImgFallback,
} from "./utils.js";
import { apiFetch, scheduleChartSettingSync, showToast } from "./api.js";
import {
  applySubTabLayout,
  loadItemSnapshots,
  renderBroad,
  renderBroadSparkline,
  renderEmptyCenter,
  renderItemHero,
  renderMainAndSubCharts,
  renderRightPanel,
} from "./charts.js";
import {
  loadPkCompareData,
  openAnomalyRadarModal,
  openPkCompareModal,
  updatePkSelectionBar,
} from "./pk_radar.js";
import {
  handleCalculatePosition,
  handleConfirmAddLot,
  handleConfirmCloseTrade,
  openAddLotModal,
  openCloseTradeModal,
  openLedgerModal,
  openPositionModal,
  syncCloseLotSelection,
  updateCloseTradePreview,
} from "./ledger.js";
import {
  applyAiProviderPreset,
  handleConfirmImport,
  handleCopyAiPrompt,
  handleDownloadBackup,
  handleRestoreBackup,
  handleRunAiReview,
  handleRunResolve,
  handleSaveItemEdit,
  handleSaveSettings,
  handleSendDigestNow,
  handleSyncMetadata,
  handleTestAiConnection,
  handleTestWebhook,
  loadCachedAiReview,
  openBroadDetailModal,
  openImportModal,
  openItemEditModal,
  openSettingsModal,
  renderAiReviewEmpty,
  renderResolveResults,
  syncToolbarFromSettings,
} from "./modals.js";
import {
  loadPortfolioData,
  openPortfolioModal,
  renderPortfolioConcentrationChart,
} from "./portfolio.js";
import {
  exportBacktestReport,
  openBacktestModal,
  runWalkforwardFromUi,
} from "./backtest.js";
import {
  handleAddMarketEvent,
  handleDeleteMarketEvent,
  openEventsModal,
} from "./events_calendar.js";
import {
  initSseSync,
  reconnectSseNow,
  syncDesktopNotifyUi,
  toggleDesktopNotify,
} from "./sse.js";
import {
  bindHoldingPnlEvents,
  openHoldingPnlModal,
  renderHoldingSidebarSummary,
  syncHoldingPnlIfOpen,
} from "./holding_pnl.js";

export function syncHorizonButtons() {
  const wrap = $("horizon-switch");
  if (!wrap) return;
  wrap.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.horizon === state.horizon);
  });
}

export function renderAlerts(alertsSummary) {
  state.alerts = alertsSummary || { unread_count: 0, items: [] };
  const unread = Number(state.alerts.unread_count || 0);
  const badge = $("alert-unread-badge");
  if (badge) {
    badge.textContent = String(unread);
    badge.classList.toggle("hidden", unread <= 0);
  }

  const banner = $("alert-banner");
  const bannerText = $("alert-banner-text");
  const items = state.alerts.items || [];
  const latestUnread = items.find((x) => !x.is_read);
  if (banner && bannerText) {
    if (unread > 0 && latestUnread && latestUnread.id !== state.dismissedBannerAlertId) {
      bannerText.textContent = `${latestUnread.title}：${latestUnread.detail}`;
      banner.dataset.latestId = String(latestUnread.id);
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
    }
  }

  const listEl = $("alerts-drawer-list");
  if (listEl) {
    if (!items.length) {
      listEl.innerHTML = '<div class="empty-state">暂无到价或 T+7 解锁提醒记录</div>';
    } else {
      listEl.innerHTML = items
        .map(
          (al) => `
        <div class="alert-item ${al.is_read ? "" : "unread"}">
          <div class="alert-item-head">
            <span>${escapeHtml(al.title || al.alert_type)}</span>
            <span class="alert-item-time mono">${fmtTs(al.created_at, true)}</span>
          </div>
          <div class="alert-item-detail">${escapeHtml(al.detail || "")}</div>
        </div>`
        )
        .join("");
    }
  }
}

function isInBuyZone(it) {
  if (!it) return false;
  if (typeof it.action_status === "string" && it.action_status.includes("已入低吸区")) {
    return true;
  }
  const lv = it.levels || {};
  const cp = it.current_price;
  if (cp !== null && cp !== undefined && lv.buy_high !== null && lv.buy_high !== undefined) {
    return Number(cp) <= Number(lv.buy_high) * 1.02;
  }
  return false;
}

function syncWatchGroupFilterOptions() {
  const selectEl = $("watch-group-filter");
  if (!selectEl || !state.dashboard) return;

  const sourceList =
    state.activePool === "holding" ? state.dashboard.holdings || [] : state.dashboard.watchlist || [];
  const groups = Array.from(
    new Set(sourceList.map((it) => String(it.group_name || "").trim()).filter(Boolean))
  ).sort((a, b) => a.localeCompare(b, "zh-CN"));

  if (state.watchFilterGroup && !groups.includes(state.watchFilterGroup)) {
    state.watchFilterGroup = "";
  }

  selectEl.innerHTML = [
    '<option value="">全部分组</option>',
    ...groups.map((g) => `<option value="${escapeHtml(g)}">${escapeHtml(g)}</option>`),
  ].join("");
  selectEl.value = state.watchFilterGroup || "";
}

function syncWatchFilterPills() {
  const wrap = $("watch-filter-pills");
  if (!wrap) return;
  wrap.classList.toggle("hidden", state.activePool !== "watch");
  wrap.querySelectorAll("[data-wfilter]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.wfilter === state.watchFilterMode);
  });
}

function getFilteredPoolItems(sourceList) {
  const kw = state.filterText.trim().toLowerCase();
  return sourceList.filter((it) => {
    if (state.watchFilterGroup && String(it.group_name || "").trim() !== state.watchFilterGroup) {
      return false;
    }
    if (state.activePool === "watch") {
      if (state.watchFilterMode === "not_vetoed" && it.risk_veto && it.risk_veto.triggered) {
        return false;
      }
      if (state.watchFilterMode === "in_buy_zone" && !isInBuyZone(it)) {
        return false;
      }
      if (state.watchFilterMode === "collection_only" && !(it.skin_meta && it.skin_meta.is_collection_only)) {
        return false;
      }
    }
    if (kw) {
      const hay = [
        it.label_cn,
        it.market_hash_name,
        it.group_name,
        it.signal_label,
        it.action_status,
        it.special_style,
        it.skin_meta && it.skin_meta.container_badge,
        it.skin_meta && it.skin_meta.rarity_name,
        it.holding && it.holding.holding_action_label,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
}

export function renderPoolList() {
  if (!state.dashboard) return;
  const watchItems = state.dashboard.watchlist || [];
  const holdingItems = state.dashboard.holdings || [];
  $("watch-count").textContent = String(watchItems.length);
  $("holding-count").textContent = String(holdingItems.length);

  const validWatchIds = new Set(watchItems.map((x) => x.id));
  state.pkSelectedIds = state.pkSelectedIds.filter((id) => validWatchIds.has(id));
  updatePkSelectionBar();
  syncWatchFilterPills();
  renderHoldingSidebarSummary();

  document.querySelectorAll(".pool-tab").forEach((tab) => {
    tab.classList.toggle("active", tab.dataset.pool === state.activePool);
  });

  const sourceList = state.activePool === "holding" ? holdingItems : watchItems;
  const filtered = getFilteredPoolItems(sourceList);

  const selectAllBtn = $("btn-batch-select-all");
  if (selectAllBtn && state.activePool === "watch") {
    const allFilteredSelected =
      filtered.length > 0 && filtered.every((it) => state.pkSelectedIds.includes(it.id));
    selectAllBtn.textContent = allFilteredSelected ? "取消全选" : "全选当前";
    selectAllBtn.disabled = filtered.length === 0;
  }

  const listEl = $("pool-list");
  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state">${
      state.activePool === "holding"
        ? "持仓池暂无匹配条目，可在观察池点击「转持仓」或批量导入"
        : "观察池暂无符合当前筛选条件的饰品"
    }</div>`;
    return;
  }

  listEl.innerHTML = filtered
    .map((it) => {
      const activeClass = it.id === state.selectedItemId ? "active" : "";
      const sm = it.skin_meta || null;
      const rarityColor = getRarityColor(sm);
      const imgSrc = getSkinImgUrl(sm);
      const containerBadgeHtml = buildContainerBadgeHtml(sm);
      const styleTag = it.special_style
        ? `<span class="tag-style">${escapeHtml(it.special_style.toUpperCase())}</span>`
        : "";
      const groupTag = `<span class="tag-group">${escapeHtml(it.group_name || "默认")}</span>`;
      const cb = it.chip_behavior || null;
      const chipTagHtml =
        cb && cb.available && cb.behavior_label
          ? `<span class="tag-chip chip-${escapeHtml(cb.behavior_code || "accumulating")}" title="庄家出货可行性：${escapeHtml(
              cb.maker_exit_label || "低"
            )}｜${escapeHtml(cb.one_line_verdict || "")}">${escapeHtml(cb.behavior_label)}</span>`
          : "";

      if (state.activePool === "holding") {
        const h = it.holding || {};
        const lockCls = h.is_locked ? "t7-locked" : "t7-unlocked";
        const pnlPct = h.net_pnl_pct;
        const pnlCls = pnlPct === null || pnlPct === undefined ? "" : Number(pnlPct) >= 0 ? "up" : "down";
        const pnlStr =
          pnlPct !== null && pnlPct !== undefined
            ? `${fmtPct(pnlPct)} (${Number(h.net_pnl_total || 0) >= 0 ? "+" : ""}${fmtNum(h.net_pnl_total, 1)})`
            : "--";
        const hState = h.holding_state || "";
        const holdPillTier =
          hState === "stop_triggered"
            ? "sell_urgent"
            : hState === "take_profit_t1" || hState === "take_profit_t2"
            ? "sell_tp"
            : hState === "overheat_trim" || hState === "trailing_stop_ma5"
            ? "sell_warn"
            : it.signal_tier || "watch";
        const sellQty = Number(h.suggested_sell_qty || 0);
        const keepQty = Number(h.suggested_keep_qty ?? (h.quantity || it.quantity || 1));
        const sellColHtml =
          sellQty > 0
            ? `<span style="color:#b45309;">建议操作<strong style="color:#b45309;">卖${sellQty}件 / 留${keepQty}件</strong></span>`
            : `<span>T1/止损<strong>${fmtNum(h.holding_t1, 1)} / ${fmtNum(h.holding_stop, 1)}</strong></span>`;
        const lotsCount = Number(h.lots_count || 1);
        const lotBadgeHtml =
          lotsCount > 1
            ? `<span class="tag-lots" title="共 ${lotsCount} 批买入">${lotsCount}批·可卖${h.unlocked_qty ?? 0}/${
                h.quantity || it.quantity || 1
              }</span>`
            : "";
        return `
          <div class="item-card ${activeClass}" data-item-id="${it.id}" style="--rarity-color:${escapeHtml(rarityColor)};">
            <div class="ic-row1">
              <div class="ic-title-wrap">
                <img class="skin-thumb" src="${escapeHtml(imgSrc)}" alt="${escapeHtml(it.label_cn)}" loading="lazy" />
                <span class="rank-num mono">×${escapeHtml(h.quantity || it.quantity || 1)}</span>
                <span class="ic-name" title="${escapeHtml(it.market_hash_name)}">${escapeHtml(it.label_cn)}</span>
              </div>
              <span class="ic-price mono">${fmtPrice(it.current_price)}</span>
            </div>
            <div class="ic-row2">
              <div class="ic-tags">
                ${groupTag}
                ${styleTag}
                ${lotBadgeHtml}
                ${containerBadgeHtml}
                ${chipTagHtml}
                <span class="t7-pill ${lockCls}">${escapeHtml(h.lock_status_text || "--")}</span>
              </div>
              <span class="signal-pill sig-${escapeHtml(holdPillTier)}">${escapeHtml(
          h.holding_action_label || it.signal_label
        )}</span>
            </div>
            <div class="ic-levels mono">
              <span>成本/保本<strong>${fmtPrice(h.cost_price)} / ${fmtPrice(h.breakeven_price)}</strong></span>
              <span>扣费净浮盈<strong class="${pnlCls}">${pnlStr}</strong></span>
              ${sellColHtml}
            </div>
            <div class="ic-actions">
              <button type="button" class="btn-tiny amber" data-action="close-trade" data-id="${it.id}">平仓结算</button>
              <button type="button" class="btn-tiny" data-action="add-lot" data-id="${it.id}">+补仓</button>
              <button type="button" class="btn-tiny" data-action="edit" data-id="${it.id}">编辑/提醒</button>
              <button type="button" class="btn-tiny danger" data-action="delete" data-id="${it.id}">删除</button>
            </div>
          </div>
        `;
      }

      const lv = it.levels || {};
      const croTag = it.risk_veto && it.risk_veto.triggered ? '<span class="tag-cro">CRO否决</span>' : "";
      const buyZoneTag = isInBuyZone(it) ? '<span class="tag-buyzone">已入低吸区</span>' : "";
      const buyZone =
        lv.buy_low !== null && lv.buy_high !== null ? `${fmtNum(lv.buy_low, 1)}~${fmtNum(lv.buy_high, 1)}` : "--";
      const t1Str =
        lv.t1_price !== null && lv.t1_price !== undefined
          ? `${fmtNum(lv.t1_price, 1)} (${fmtPct(lv.t1_net_pct)})`
          : "--";
      const rrEntry = lv.net_rr_ratio !== null && lv.net_rr_ratio !== undefined ? fmtNum(lv.net_rr_ratio, 2) : "--";
      const rrSpot =
        lv.spot_net_rr_ratio !== null && lv.spot_net_rr_ratio !== undefined ? fmtNum(lv.spot_net_rr_ratio, 2) : "--";
      const isPkChecked = state.pkSelectedIds.includes(it.id);

      return `
        <div class="item-card ${activeClass}" data-item-id="${it.id}" style="--rarity-color:${escapeHtml(rarityColor)};">
          <div class="ic-row1">
            <div class="ic-title-wrap">
              <label class="pk-check-label" title="勾选用于批量操作或同屏 PK 对比（2~4款）">
                <input type="checkbox" class="pk-select-chk" data-pk-id="${it.id}" ${isPkChecked ? "checked" : ""} />
              </label>
              <img class="skin-thumb" src="${escapeHtml(imgSrc)}" alt="${escapeHtml(it.label_cn)}" loading="lazy" />
              <span class="rank-num mono">#${escapeHtml(it.pk_rank || "-")}</span>
              <span class="ic-name" title="${escapeHtml(it.market_hash_name)}">${escapeHtml(it.label_cn)}</span>
            </div>
            <span class="ic-price mono">${fmtPrice(it.current_price)}</span>
          </div>
          <div class="ic-row2">
            <div class="ic-tags">
              ${groupTag}
              ${styleTag}
              ${containerBadgeHtml}
              ${chipTagHtml}
              ${buyZoneTag}
              ${croTag}
            </div>
            <div style="display:flex;align-items:center;gap:6px;">
              <span class="signal-pill sig-${escapeHtml(it.signal_tier || "watch")}">${escapeHtml(it.signal_label)}</span>
              <span class="ic-score mono">${fmtNum(it.total_score, 1)}</span>
            </div>
          </div>
          <div class="ic-levels mono">
            <span>低吸区<strong>${buyZone}</strong></span>
            <span>T1扣费净<strong>${t1Str}</strong></span>
            <span>低吸/现价盈亏<strong>${rrEntry} / ${rrSpot}</strong></span>
          </div>
          <div class="ic-actions">
            <button type="button" class="btn-tiny" data-action="to-holding" data-id="${it.id}">转持仓</button>
            <button type="button" class="btn-tiny" data-action="edit" data-id="${it.id}">提醒/编辑</button>
            <button type="button" class="btn-tiny danger" data-action="delete" data-id="${it.id}">删除</button>
          </div>
        </div>
      `;
    })
    .join("");

  bindSkinImgFallbacks(listEl);

  listEl.querySelectorAll(".pk-select-chk").forEach((chk) => {
    chk.addEventListener("click", (ev) => ev.stopPropagation());
    chk.addEventListener("change", () => {
      const id = Number(chk.dataset.pkId);
      if (!id) return;
      if (chk.checked) {
        if (!state.pkSelectedIds.includes(id)) {
          state.pkSelectedIds.push(id);
        }
      } else {
        state.pkSelectedIds = state.pkSelectedIds.filter((x) => x !== id);
      }
      updatePkSelectionBar();
    });
  });

  listEl.querySelectorAll(".item-card").forEach((card) => {
    card.addEventListener("click", (ev) => {
      if (ev.target.closest(".pk-check-label")) return;
      const actionBtn = ev.target.closest("[data-action]");
      if (actionBtn) {
        ev.stopPropagation();
        const itemId = Number(actionBtn.dataset.id);
        const item = sourceList.find((x) => x.id === itemId);
        if (!item) return;
        const act = actionBtn.dataset.action;
        if (act === "to-holding") {
          openItemEditModal(item, "to-holding");
        } else if (act === "edit") {
          openItemEditModal(item, "patch");
        } else if (act === "delete") {
          deleteWatchlistItem(item);
        } else if (act === "close-trade") {
          openCloseTradeModal(item);
        } else if (act === "add-lot") {
          openAddLotModal(item);
        }
        return;
      }
      const itemId = Number(card.dataset.itemId);
      if (itemId && itemId !== state.selectedItemId) {
        selectItem(itemId);
      }
    });
  });
}

let _dashboardLoadPromise = null;
let _dashboardLoadPreferredId = null;

async function _loadDashboardOnce(preferredItemId = null) {
  try {
    const hParam = state.horizon ? `horizon=${encodeURIComponent(state.horizon)}&` : "";
    const dash = await apiFetch(`/api/dashboard?${hParam}pool=all`);
    state.dashboard = dash;
    if (dash && dash.db_write_version !== undefined && dash.db_write_version !== null) {
      const ver = Number(dash.db_write_version);
      if (Number.isFinite(ver)) {
        state.lastWriteVersion = Math.max(Number(state.lastWriteVersion ?? -1), ver);
      }
    }

    if (dash.horizon) {
      state.horizon = dash.horizon;
      syncHorizonButtons();
    }
    if (dash.settings) {
      applyColorScheme(dash.settings.color_scheme);
      if (typeof dash.settings.show_boll === "boolean") {
        state.showBoll = dash.settings.show_boll;
      }
      if (typeof dash.settings.show_cone === "boolean") {
        state.showCone = dash.settings.show_cone;
      }
      if (typeof dash.settings.show_market_events === "boolean") {
        state.showMarketEvents = dash.settings.show_market_events;
      }
      if (typeof dash.settings.alert_sound_enabled === "boolean") {
        state.alertSoundEnabled = dash.settings.alert_sound_enabled;
      }
      saveChartPrefs();
      syncToolbarFromSettings();
    }

    if (Array.isArray(dash.market_events)) {
      state.marketEvents = dash.market_events;
    }
    if (dash.quota_badge) {
      state.quotaBadge = dash.quota_badge;
      const qEl = $("quota-badge-pill");
      if (qEl) {
        const used = Number(dash.quota_badge.today_quota_cost || 0);
        const budget = Number(dash.quota_badge.daily_quota_budget || 200);
        qEl.textContent = `配额 ${used}/${budget}`;
        qEl.classList.toggle("quota-warn", budget > 0 && used >= budget * 0.8);
      }
    }
    const soundLbl = $("alert-sound-label");
    if (soundLbl) {
      soundLbl.textContent = state.alertSoundEnabled ? "已开启" : "已静音";
    }

    renderBroad(dash.broad);
    renderAlerts(dash.alerts);
    syncWatchGroupFilterOptions();

    const activeList = state.activePool === "holding" ? dash.holdings || [] : dash.watchlist || [];
    let nextId = preferredItemId ?? state.selectedItemId;
    if (!activeList.some((it) => it.id === nextId)) {
      nextId = activeList.length ? activeList[0].id : null;
    }
    state.selectedItemId = nextId;
    renderPoolList();
    syncHoldingPnlIfOpen();

    if (nextId) {
      await selectItem(nextId);
    } else {
      state.currentDetail = null;
      renderEmptyCenter();
      renderAiReviewEmpty();
    }
  } catch (err) {
    showToast(`看板数据加载失败：${err.message}`, "error");
  }
}

export async function loadDashboard(preferredItemId = null) {
  if (_dashboardLoadPromise) {
    if (preferredItemId !== null && preferredItemId !== undefined) {
      _dashboardLoadPreferredId = preferredItemId;
    }
    return _dashboardLoadPromise;
  }

  _dashboardLoadPreferredId = preferredItemId;
  _dashboardLoadPromise = _loadDashboardOnce(preferredItemId).finally(() => {
    const nextPref = _dashboardLoadPreferredId;
    _dashboardLoadPromise = null;
    _dashboardLoadPreferredId = null;
    if (nextPref !== null && nextPref !== undefined && nextPref !== preferredItemId && nextPref !== state.selectedItemId) {
      selectItem(nextPref);
    }
  });
  return _dashboardLoadPromise;
}

export async function selectItem(itemId) {
  state.selectedItemId = itemId;
  renderPoolList();
  try {
    const hParam = state.horizon ? `horizon=${encodeURIComponent(state.horizon)}&` : "";
    const url = `/api/items/${itemId}?${hParam}granularity=${encodeURIComponent(
      state.granularity
    )}&platform=${encodeURIComponent(state.platform)}`;
    const detail = await apiFetch(url);
    if (state.selectedItemId !== itemId) return;
    state.currentDetail = detail;
    renderItemHero(detail);
    renderMainAndSubCharts(detail);
    renderRightPanel(detail);
    loadItemSnapshots(itemId);
    loadCachedAiReview(itemId);
  } catch (err) {
    showToast(`加载饰品详情失败：${err.message}`, "error");
  }
}

async function handleRefreshMarket() {
  const btn = $("btn-refresh");
  btn.disabled = true;
  const origText = btn.textContent;
  btn.textContent = "刷新中...";
  try {
    const res = await apiFetch("/api/refresh", {
      method: "POST",
      body: { mode: "incremental" },
      timeoutMs: 65000,
    });
    if (res.network_error) {
      showToast(
        `SteamDT 网络/TLS 连接异常，已触发熔断中止后续拉取（已完成 ${res.refreshed}/${res.total_targets}），请检查本机网络或代理设置。`,
        "error",
        6500
      );
    } else if (res.quota_exceeded) {
      showToast(
        `触发 SteamDT 配额上限，已立即中止后续拉取（已完成 ${res.refreshed}/${res.total_targets}）。`,
        "warn",
        5500
      );
    } else {
      const skipHint = res.skipped_kline > 0 ? `（增量复用 ${res.skipped_kline} 款新鲜 K 线）` : "";
      showToast(`行情刷新完成：成功 ${res.refreshed}/${res.total_targets} 款饰品${skipHint}。`, "success");
    }
    await loadDashboard(state.selectedItemId);
  } catch (err) {
    if (err.status === 400 && String(err.message).includes("API_KEY")) {
      showToast(err.message, "warn");
      await openSettingsModal({ onSyncDesktopNotifyUi: syncDesktopNotifyUi });
    } else {
      showToast(`刷新失败：${err.message}`, "error", 5500);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

async function deleteWatchlistItem(item) {
  if (!window.confirm(`确认从当前列表删除「${item.label_cn}」吗？`)) return;
  try {
    await apiFetch(`/api/items/${item.id}`, { method: "DELETE" });
    showToast(`已删除「${item.label_cn}」`, "success");
    state.pkSelectedIds = state.pkSelectedIds.filter((id) => id !== item.id);
    if (state.selectedItemId === item.id) state.selectedItemId = null;
    await loadDashboard();
  } catch (err) {
    showToast(`删除失败：${err.message}`, "error");
  }
}

async function handleBatchDelete() {
  const ids = [...state.pkSelectedIds];
  if (!ids.length) {
    showToast("请先勾选要批量删除的观察池饰品。", "warn");
    return;
  }
  if (!window.confirm(`确认批量删除已勾选的 ${ids.length} 款饰品吗？此操作不可撤销。`)) return;

  try {
    const res = await apiFetch("/api/items/batch-delete", {
      method: "POST",
      body: { item_ids: ids },
    });
    state.pkSelectedIds = [];
    if (ids.includes(state.selectedItemId)) {
      state.selectedItemId = null;
    }
    showToast(`已批量删除 ${res.deleted_count ?? ids.length} 款饰品。`, "success");
    await loadDashboard();
  } catch (err) {
    showToast(`批量删除失败：${err.message}`, "error");
  }
}

async function handleBatchGroup() {
  const ids = [...state.pkSelectedIds];
  if (!ids.length) {
    showToast("请先勾选要修改分组的观察池饰品。", "warn");
    return;
  }
  const inputEl = $("batch-group-input");
  const groupName = inputEl ? inputEl.value.trim() : "";
  if (!groupName) {
    showToast("请输入目标分组名后再点击「改分组」。", "warn");
    inputEl?.focus();
    return;
  }

  try {
    const res = await apiFetch("/api/items/batch-group", {
      method: "POST",
      body: { item_ids: ids, group_name: groupName },
    });
    state.pkSelectedIds = [];
    if (inputEl) inputEl.value = "";
    showToast(`已将 ${res.updated_count ?? ids.length} 款饰品移动至分组「${groupName}」。`, "success");
    await loadDashboard(state.selectedItemId);
  } catch (err) {
    showToast(`批量改分组失败：${err.message}`, "error");
  }
}

function bindEvents() {
  attachImgFallback($("hero-skin-img"));

  const broadStrip = $("broad-strip");
  if (broadStrip) {
    broadStrip.addEventListener("click", openBroadDetailModal);
    broadStrip.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        openBroadDetailModal();
      }
    });
  }

  $("sse-status-pill")?.addEventListener("click", () => {
    reconnectSseNow();
    showToast("正在重新建立实时推送连接...", "info", 2000);
  });

  $("horizon-switch")?.addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".seg-btn[data-horizon]");
    if (!btn || btn.dataset.horizon === state.horizon) return;
    state.horizon = btn.dataset.horizon;
    syncHorizonButtons();
    await loadDashboard(state.selectedItemId);
  });

  const moreBtn = $("btn-topbar-more");
  const moreMenu = $("topbar-more-menu");
  const closeMoreMenu = () => {
    if (moreMenu && !moreMenu.classList.contains("hidden")) {
      moreMenu.classList.add("hidden");
      moreBtn?.setAttribute("aria-expanded", "false");
    }
  };
  moreBtn?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    const willOpen = moreMenu?.classList.contains("hidden");
    if (willOpen) {
      moreMenu?.classList.remove("hidden");
      moreBtn.setAttribute("aria-expanded", "true");
    } else {
      closeMoreMenu();
    }
  });
  moreMenu?.addEventListener("click", () => {
    closeMoreMenu();
  });
  document.addEventListener("click", (ev) => {
    const wrap = $("topbar-more-wrap");
    if (wrap && !wrap.contains(ev.target)) {
      closeMoreMenu();
    }
  });

  $("btn-desktop-notify-toggle")?.addEventListener("click", () => {
    toggleDesktopNotify();
  });

  $("btn-color-toggle")?.addEventListener("click", async () => {
    const next = state.colorScheme === "cn_red_up" ? "intl_green_up" : "cn_red_up";
    applyColorScheme(next);
    if (state.dashboard && state.dashboard.broad) {
      renderBroadSparkline(state.dashboard.broad);
    }
    if (state.currentDetail) {
      renderMainAndSubCharts(state.currentDetail);
    }
    renderHoldingSidebarSummary();
    syncHoldingPnlIfOpen();
    try {
      await apiFetch("/api/settings", { method: "POST", body: { color_scheme: next } });
    } catch (_err) {
      // 颜色切换已在前端即时生效，静默容错
    }
  });

  document.querySelectorAll(".pool-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      const pool = tab.dataset.pool;
      if (!pool || pool === state.activePool) return;
      state.activePool = pool;
      syncWatchGroupFilterOptions();
      const list = pool === "holding" ? state.dashboard?.holdings || [] : state.dashboard?.watchlist || [];
      const nextId = list.length ? list[0].id : null;
      state.selectedItemId = nextId;
      renderPoolList();
      if (nextId) {
        selectItem(nextId);
      } else {
        state.currentDetail = null;
        renderEmptyCenter();
        renderAiReviewEmpty();
      }
    });
  });

  $("pool-filter-input")?.addEventListener("input", (ev) => {
    state.filterText = ev.target.value || "";
    renderPoolList();
  });

  $("watch-filter-pills")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-wfilter]");
    if (!btn) return;
    state.watchFilterMode = btn.dataset.wfilter || "all";
    renderPoolList();
  });

  $("watch-group-filter")?.addEventListener("change", (ev) => {
    state.watchFilterGroup = ev.target.value || "";
    renderPoolList();
  });

  $("btn-batch-select-all")?.addEventListener("click", () => {
    const sourceList = state.dashboard?.watchlist || [];
    const filtered = getFilteredPoolItems(sourceList);
    if (!filtered.length) return;
    const allSelected = filtered.every((it) => state.pkSelectedIds.includes(it.id));
    if (allSelected) {
      const filteredSet = new Set(filtered.map((it) => it.id));
      state.pkSelectedIds = state.pkSelectedIds.filter((id) => !filteredSet.has(id));
    } else {
      filtered.forEach((it) => {
        if (!state.pkSelectedIds.includes(it.id)) state.pkSelectedIds.push(it.id);
      });
    }
    renderPoolList();
  });

  $("btn-batch-delete")?.addEventListener("click", handleBatchDelete);
  $("btn-batch-group")?.addEventListener("click", handleBatchGroup);
  $("batch-group-input")?.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      handleBatchGroup();
    }
  });

  $("btn-pk-clear")?.addEventListener("click", () => {
    state.pkSelectedIds = [];
    renderPoolList();
  });
  $("btn-open-pk")?.addEventListener("click", openPkCompareModal);
  $("pk-days-switch")?.addEventListener("click", async (ev) => {
    const btn = ev.target.closest(".seg-btn[data-days]");
    if (!btn) return;
    const d = Number(btn.dataset.days);
    if (d !== 30 && d !== 60) return;
    if (d === state.pkDays) return;
    state.pkDays = d;
    await loadPkCompareData();
  });

  $("granularity-switch")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn[data-gran]");
    if (!btn || btn.dataset.gran === state.granularity) return;
    state.granularity = btn.dataset.gran;
    if (state.selectedItemId) selectItem(state.selectedItemId);
  });

  $("platform-switch")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn[data-plat]");
    if (!btn || btn.dataset.plat === state.platform) return;
    state.platform = btn.dataset.plat;
    if (state.selectedItemId) selectItem(state.selectedItemId);
  });

  $("chk-show-ma")?.addEventListener("change", (ev) => {
    state.showMaBasic = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
  });

  $("chk-show-levels")?.addEventListener("change", (ev) => {
    state.showLevels = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
  });

  $("chk-show-ma-extra")?.addEventListener("change", (ev) => {
    state.showMaExtra = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
  });

  // show_boll / show_cone 即时重绘 + 300ms 防抖持久化同步至 /api/settings
  $("chk-show-boll")?.addEventListener("change", (ev) => {
    state.showBoll = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
    scheduleChartSettingSync({ show_boll: state.showBoll }, 300);
  });

  $("chk-show-cone")?.addEventListener("change", (ev) => {
    state.showCone = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
    scheduleChartSettingSync({ show_cone: state.showCone }, 300);
  });

  $("chk-show-changepoints")?.addEventListener("change", (ev) => {
    state.showChangepoints = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
  });

  $("chk-show-events")?.addEventListener("change", (ev) => {
    state.showMarketEvents = Boolean(ev.target.checked);
    saveChartPrefs();
    if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
    scheduleChartSettingSync({ show_market_events: state.showMarketEvents }, 300);
  });

  $("subchart-tabs")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn[data-subtab]");
    if (!btn || btn.dataset.subtab === state.subTab) return;
    state.subTab = btn.dataset.subtab;
    saveChartPrefs();
    if (state.currentDetail) {
      renderMainAndSubCharts(state.currentDetail);
    } else {
      applySubTabLayout();
    }
  });

  const toggleFocusMode = (forceState = null) => {
    const shell = document.querySelector(".terminal-shell");
    const btn = $("btn-chart-focus");
    if (!shell) return;
    state.chartFocusMode = forceState === null ? !state.chartFocusMode : Boolean(forceState);
    shell.classList.toggle("chart-focus-mode", state.chartFocusMode);
    if (btn) {
      btn.classList.toggle("is-active", state.chartFocusMode);
      const span = btn.querySelector("span");
      if (span) span.textContent = state.chartFocusMode ? "退出专注" : "专注放大";
    }
    window.requestAnimationFrame(() => {
      safeResizeChart("main");
      safeResizeChart("sub");
      safeResizeChart("supply");
    });
  };
  $("btn-chart-focus")?.addEventListener("click", () => toggleFocusMode());

  $("btn-open-radar")?.addEventListener("click", () =>
    openAnomalyRadarModal({
      onSelectItem: async (itemId, pool) => {
        if (pool !== state.activePool) {
          state.activePool = pool === "holding" ? "holding" : "watch";
        }
        await selectItem(itemId);
      },
    })
  );
  $("btn-open-ledger")?.addEventListener("click", openLedgerModal);
  $("btn-open-holding-pnl")?.addEventListener("click", openHoldingPnlModal);
  $("holding-pnl-mini-bar")?.addEventListener("click", openHoldingPnlModal);
  bindHoldingPnlEvents({
    onRefresh: handleRefreshMarket,
    onSelectItem: async (itemId) => {
      if (state.activePool !== "holding") {
        state.activePool = "holding";
        syncWatchGroupFilterOptions();
        renderPoolList();
      }
      await selectItem(itemId);
    },
  });
  $("btn-open-portfolio")?.addEventListener("click", openPortfolioModal);
  $("pf-btn-recalc")?.addEventListener("click", () => loadPortfolioData());
  $("pf-dim-switch")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn[data-pfdim]");
    if (!btn) return;
    state.portfolioDim = btn.dataset.pfdim || "by_collection";
    $("pf-dim-switch")
      ?.querySelectorAll(".seg-btn")
      .forEach((b) => b.classList.toggle("active", b.dataset.pfdim === state.portfolioDim));
    if (state.portfolioData) renderPortfolioConcentrationChart(state.portfolioData);
  });

  $("btn-open-backtest")?.addEventListener("click", openBacktestModal);
  $("bt-btn-run")?.addEventListener("click", () => runWalkforwardFromUi(false));
  $("bt-btn-grid")?.addEventListener("click", () => runWalkforwardFromUi(true));
  $("bt-btn-export")?.addEventListener("click", exportBacktestReport);

  $("btn-open-events")?.addEventListener("click", openEventsModal);
  $("btn-add-market-event")?.addEventListener("click", () =>
    handleAddMarketEvent({
      onReloadCharts: () => {
        if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
      },
    })
  );
  $("events-calendar-tbody")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-del-event]");
    if (!btn) return;
    const eid = Number(btn.dataset.delEvent);
    if (eid) {
      handleDeleteMarketEvent(eid, {
        onReloadCharts: () => {
          if (state.currentDetail) renderMainAndSubCharts(state.currentDetail);
        },
      });
    }
  });

  $("btn-alert-sound-toggle")?.addEventListener("click", async () => {
    state.alertSoundEnabled = !state.alertSoundEnabled;
    const lbl = $("alert-sound-label");
    if (lbl) lbl.textContent = state.alertSoundEnabled ? "已开启" : "已静音";
    showToast(`桌面/页面告警提示音已${state.alertSoundEnabled ? "开启" : "静音"}。`, "info", 2000);
    try {
      await apiFetch("/api/settings", { method: "POST", body: { alert_sound_enabled: state.alertSoundEnabled } });
    } catch (_err) {
      // 忽略
    }
  });

  $("quota-badge-pill")?.addEventListener("click", () =>
    openSettingsModal({ onSyncDesktopNotifyUi: syncDesktopNotifyUi })
  );

  $("btn-open-position")?.addEventListener("click", openPositionModal);
  $("btn-ai-analyze")?.addEventListener("click", () => handleRunAiReview({ scrollToCard: true }));
  $("btn-ai-run-card")?.addEventListener("click", () => handleRunAiReview({ scrollToCard: false }));
  $("btn-ai-copy-prompt")?.addEventListener("click", handleCopyAiPrompt);
  $("btn-calc-position")?.addEventListener("click", handleCalculatePosition);
  $("btn-hero-close-trade")?.addEventListener("click", () => {
    if (state.currentDetail && state.currentDetail.pool === "holding") {
      openCloseTradeModal(state.currentDetail);
    }
  });
  $("btn-hero-add-lot")?.addEventListener("click", () => {
    if (state.currentDetail && state.currentDetail.pool === "holding") {
      openAddLotModal(state.currentDetail);
    }
  });
  $("hero-lots-tbody")?.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-del-lot-id]");
    if (!btn) return;
    const lotId = Number(btn.dataset.delLotId);
    const itemId = Number(btn.dataset.itemId);
    if (!lotId || !itemId) return;
    if (!window.confirm("确认删除该笔持仓批次吗？删除后将自动重算加权成本。")) return;
    try {
      await apiFetch(`/api/holdings/${itemId}/lots/${lotId}`, { method: "DELETE" });
      showToast("已删除该持仓批次。", "success");
      await loadDashboard(itemId);
    } catch (err) {
      showToast(`删除批次失败：${err.message}`, "error");
    }
  });

  $("close-mode")?.addEventListener("change", syncCloseLotSelection);
  $("close-lot-select")?.addEventListener("change", syncCloseLotSelection);
  $("close-sell-price")?.addEventListener("input", updateCloseTradePreview);
  $("close-quantity")?.addEventListener("input", updateCloseTradePreview);
  $("btn-confirm-close-trade")?.addEventListener("click", () =>
    handleConfirmCloseTrade({ onReloadDashboard: loadDashboard })
  );
  $("btn-confirm-add-lot")?.addEventListener("click", () =>
    handleConfirmAddLot({ onReloadDashboard: loadDashboard })
  );
  $("btn-backup-zip")?.addEventListener("click", () => handleDownloadBackup("zip"));
  $("btn-backup-json")?.addEventListener("click", () => handleDownloadBackup("json"));
  $("btn-restore-backup")?.addEventListener("click", () =>
    handleRestoreBackup({ onReloadDashboard: loadDashboard })
  );

  $("btn-refresh")?.addEventListener("click", handleRefreshMarket);
  $("btn-open-import")?.addEventListener("click", openImportModal);
  $("btn-export-report")?.addEventListener("click", () => {
    const a = document.createElement("a");
    const hParam = state.horizon ? `?horizon=${encodeURIComponent(state.horizon)}` : "";
    a.href = `/api/export/report${hParam}`;
    a.download = "latest_signal_report.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    showToast("正在导出中文量化信号报告 (latest_signal_report.md)...", "info");
  });

  $("btn-open-settings")?.addEventListener("click", () =>
    openSettingsModal({ onSyncDesktopNotifyUi: syncDesktopNotifyUi })
  );
  $("btn-save-settings")?.addEventListener("click", () =>
    handleSaveSettings({
      onReloadDashboard: loadDashboard,
      onSyncHorizonButtons: syncHorizonButtons,
      onToggleDesktopNotify: toggleDesktopNotify,
    })
  );
  $("btn-test-webhook")?.addEventListener("click", handleTestWebhook);
  $("btn-send-digest-now")?.addEventListener("click", handleSendDigestNow);
  $("settings-ai-provider")?.addEventListener("change", (ev) => {
    applyAiProviderPreset(ev.target.value);
  });
  $("btn-test-ai")?.addEventListener("click", handleTestAiConnection);
  $("btn-clear-ai-key")?.addEventListener("click", () => {
    state.settingsClearAiKeyRequested = true;
    const statusEl = $("settings-ai-key-status");
    if (statusEl) {
      statusEl.textContent = "已标记清除原 AI Key，点击「保存设置」后生效";
      statusEl.className = "hint-text mono";
    }
    const inputEl = $("settings-ai-api-key");
    if (inputEl) {
      inputEl.value = "";
      inputEl.placeholder = "已清空（保存后将移除当前 AI Key）";
    }
  });
  $("btn-clear-webhook")?.addEventListener("click", () => {
    state.settingsClearWebhookRequested = true;
    const statusEl = $("settings-webhook-status");
    if (statusEl) {
      statusEl.textContent = "已标记清除原 Webhook，点击「保存设置」后生效";
      statusEl.className = "hint-text mono";
    }
    const inputEl = $("settings-webhook-url");
    if (inputEl) {
      inputEl.value = "";
      inputEl.placeholder = "已清空（保存后将移除当前 Webhook）";
    }
  });
  $("btn-sync-metadata")?.addEventListener("click", () =>
    handleSyncMetadata({ onReloadDashboard: loadDashboard })
  );

  const openAlertsDrawer = async () => {
    openModal("drawer-alerts");
    try {
      const summary = await apiFetch("/api/alerts");
      renderAlerts(summary);
    } catch (_err) {
      // 保留已有 alerts 渲染
    }
  };
  $("btn-open-alerts")?.addEventListener("click", openAlertsDrawer);
  $("btn-banner-view")?.addEventListener("click", openAlertsDrawer);
  $("btn-banner-dismiss")?.addEventListener("click", () => {
    const banner = $("alert-banner");
    if (banner && banner.dataset.latestId) {
      state.dismissedBannerAlertId = Number(banner.dataset.latestId);
    }
    banner?.classList.add("hidden");
  });
  $("btn-mark-alerts-read")?.addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/alerts/read", { method: "POST", body: {} });
      renderAlerts(res);
      showToast("已将全部未读提醒标为已读。", "success");
    } catch (err) {
      showToast(`操作失败：${err.message}`, "error");
    }
  });

  const importGroupCombo = setupGroupCombobox({
    wrapId: "import-group-combo",
    inputId: "import-default-group",
    toggleId: "btn-import-group-toggle",
    dropdownId: "import-group-dropdown",
    getPreferredPool: () => $("import-pool")?.value || "watch",
  });
  const editGroupCombo = setupGroupCombobox({
    wrapId: "edit-group-combo",
    inputId: "edit-group-name",
    toggleId: "btn-edit-group-toggle",
    dropdownId: "edit-group-dropdown",
    getPreferredPool: () => ($("edit-mode")?.value === "to-holding" ? "holding" : state.activePool),
  });

  $("btn-run-resolve")?.addEventListener("click", handleRunResolve);
  $("btn-confirm-import")?.addEventListener("click", () =>
    handleConfirmImport({ onReloadDashboard: loadDashboard })
  );
  $("import-pool")?.addEventListener("change", () => {
    importGroupCombo?.refresh();
    if (state.resolveResults.length) renderResolveResults();
  });
  void editGroupCombo;

  $("btn-save-item-edit")?.addEventListener("click", () =>
    handleSaveItemEdit({ onReloadDashboard: loadDashboard })
  );

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });
  MODAL_IDS.forEach((backdropId) => {
    $(backdropId)?.addEventListener("click", (ev) => {
      if (ev.target && ev.target.id === backdropId) {
        closeModal(backdropId);
      }
    });
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closeMoreMenu();
      const openAnyModal = MODAL_IDS.some((id) => {
        const el = $(id);
        return el && !el.classList.contains("hidden");
      });
      MODAL_IDS.forEach((id) => closeModal(id));
      if (!openAnyModal && state.chartFocusMode) {
        toggleFocusMode(false);
      }
    }
  });

  const resizeAllCharts = () => {
    window.requestAnimationFrame(() => {
      Object.values(state.charts).forEach((ch) => {
        if (ch && typeof ch.resize === "function") {
          try {
            ch.resize();
          } catch (_err) {
            // 忽略不可见图表容器尺寸计算异常
          }
        }
      });
    });
  };

  const toggleAdviceExpanded = () => {
    const adviceEl = $("hb-advice");
    const toggleBtn = $("btn-hb-advice-toggle");
    if (!adviceEl) return;
    const expanded = adviceEl.classList.toggle("is-expanded");
    if (toggleBtn) {
      toggleBtn.textContent = expanded ? "收起" : "展开";
    }
    resizeAllCharts();
  };

  $("hb-advice")?.addEventListener("click", toggleAdviceExpanded);
  $("btn-hb-advice-toggle")?.addEventListener("click", toggleAdviceExpanded);
  $("hero-lots-details")?.addEventListener("toggle", resizeAllCharts);

  window.addEventListener("resize", resizeAllCharts);
}

export function initApp() {
  bindEvents();
  loadDashboard();
  initSseSync({
    onDataUpdated: async () => {
      await loadDashboard(state.selectedItemId);
    },
  });
}
