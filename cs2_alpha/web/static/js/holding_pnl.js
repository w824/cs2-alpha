/**
 * 持仓实时收益（涨跌榜）：总市值 / 总涨跌 / 总购入价、30D SVG 迷你走势、多批次展开与双口径切换
 */

import { state } from "./state.js";
import {
  $,
  bindSkinImgFallbacks,
  closeModal,
  escapeHtml,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtTs,
  getRarityColor,
  getSkinImgUrl,
  openModal,
} from "./utils.js";

function _round2(n) {
  return Math.round(Number(n) * 100) / 100;
}

function _signedMoney(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
  const n = Number(v);
  const absStr = fmtNum(Math.abs(n), 2);
  if (n > 0) return `+${absStr}`;
  if (n < 0) return `-${absStr}`;
  return absStr;
}

function _buildLotRows(item, h, cp, feeRate, mode) {
  const lots = Array.isArray(h?.lots) ? h.lots : [];
  if (!lots.length) return [];

  return lots.map((lt, idx) => {
    const qty = Math.max(1, Number(lt.remaining_qty ?? lt.quantity ?? 1));
    const unitCost = Number(lt.cost_price);
    const hasCost = Number.isFinite(unitCost) && unitCost > 0;
    const lotCost = hasCost ? _round2(unitCost * qty) : null;
    const hasCp = cp !== null && cp !== undefined && Number.isFinite(Number(cp)) && Number(cp) > 0;
    const lotMarket = hasCp ? _round2(Number(cp) * qty) : null;

    let lotPnl = null;
    let lotPnlPct = null;
    if (mode === "net") {
      if (lt.net_pnl_total !== null && lt.net_pnl_total !== undefined && Number.isFinite(Number(lt.net_pnl_total))) {
        lotPnl = _round2(Number(lt.net_pnl_total));
      } else if (lotCost !== null && lotMarket !== null) {
        const netProceeds = Number(cp) * (1 - feeRate) * qty;
        lotPnl = _round2(netProceeds - lotCost);
      }
      if (lt.net_pnl_pct !== null && lt.net_pnl_pct !== undefined && Number.isFinite(Number(lt.net_pnl_pct))) {
        lotPnlPct = Number(lt.net_pnl_pct);
      } else if (lotPnl !== null && lotCost > 0) {
        lotPnlPct = _round2((lotPnl / lotCost) * 100);
      }
    } else if (lotCost !== null && lotMarket !== null) {
      lotPnl = _round2(lotMarket - lotCost);
      lotPnlPct = lotCost > 0 ? _round2((lotPnl / lotCost) * 100) : null;
    }

    return {
      index: idx + 1,
      id: lt.id ?? null,
      unitCost: hasCost ? unitCost : null,
      qty,
      initQty: Math.max(qty, Number(lt.quantity ?? qty)),
      purchasedAt: lt.purchased_at || item.purchased_at || null,
      costTotal: lotCost,
      marketTotal: lotMarket,
      pnl: lotPnl,
      pnlPct: lotPnlPct,
      isLocked: Boolean(lt.is_locked),
      lockText: lt.lock_status_text || "--",
      note: lt.note || "",
    };
  });
}

export function computeHoldingPnlSnapshot(holdings, mode = "gross") {
  const list = Array.isArray(holdings) ? holdings : [];
  const feeRate = Number(state.dashboard?.fee_rate ?? 0.02);

  let totalMarket = 0;
  let totalCost = 0;
  let totalPnl = 0;
  let validCostForPct = 0;
  let totalQty = 0;
  let unlockedQty = 0;
  let lockedQty = 0;
  let incompleteCount = 0;

  const rows = list.map((it) => {
    const h = it.holding || {};
    const cpRaw = it.current_price;
    const hasCp = cpRaw !== null && cpRaw !== undefined && Number.isFinite(Number(cpRaw)) && Number(cpRaw) > 0;
    const cp = hasCp ? Number(cpRaw) : null;

    const lotRows = _buildLotRows(it, h, cp, feeRate, mode);
    let qty = 0;
    let costTotal = null;
    let unitCost = null;

    if (lotRows.length > 0) {
      qty = lotRows.reduce((acc, lr) => acc + lr.qty, 0);
      const allLotsHaveCost = lotRows.every((lr) => lr.costTotal !== null);
      if (allLotsHaveCost) {
        costTotal = _round2(lotRows.reduce((acc, lr) => acc + lr.costTotal, 0));
        unitCost = qty > 0 ? _round2(costTotal / qty) : null;
      }
      unlockedQty += lotRows.reduce((acc, lr) => acc + (lr.isLocked ? 0 : lr.qty), 0);
      lockedQty += lotRows.reduce((acc, lr) => acc + (lr.isLocked ? lr.qty : 0), 0);
    } else {
      qty = Math.max(1, Number(h.quantity ?? it.quantity ?? 1));
      const rawCost = h.cost_price ?? it.cost_price;
      const hasCost = rawCost !== null && rawCost !== undefined && Number.isFinite(Number(rawCost)) && Number(rawCost) > 0;
      unitCost = hasCost ? Number(rawCost) : null;
      costTotal = unitCost !== null ? _round2(unitCost * qty) : null;
      if (h.unlocked_qty !== undefined && h.locked_qty !== undefined) {
        unlockedQty += Number(h.unlocked_qty || 0);
        lockedQty += Number(h.locked_qty || 0);
      } else if (h.is_locked) {
        lockedQty += qty;
      } else {
        unlockedQty += qty;
      }
    }

    const marketTotal = cp !== null ? _round2(cp * qty) : null;
    const hasValidPnl = marketTotal !== null && costTotal !== null && costTotal > 0;

    let pnl = null;
    let pnlPct = null;
    if (hasValidPnl) {
      if (mode === "net") {
        if (h.net_pnl_total !== null && h.net_pnl_total !== undefined && Number.isFinite(Number(h.net_pnl_total))) {
          pnl = _round2(Number(h.net_pnl_total));
        } else if (lotRows.length > 0 && lotRows.every((lr) => lr.pnl !== null)) {
          pnl = _round2(lotRows.reduce((acc, lr) => acc + lr.pnl, 0));
        } else {
          pnl = _round2(marketTotal * (1 - feeRate) - costTotal);
        }
        if (h.net_pnl_pct !== null && h.net_pnl_pct !== undefined && Number.isFinite(Number(h.net_pnl_pct))) {
          pnlPct = Number(h.net_pnl_pct);
        } else {
          pnlPct = _round2((pnl / costTotal) * 100);
        }
      } else {
        pnl = _round2(marketTotal - costTotal);
        pnlPct = _round2((pnl / costTotal) * 100);
      }
      totalMarket += marketTotal;
      totalCost += costTotal;
      totalPnl += pnl;
      validCostForPct += costTotal;
    } else {
      incompleteCount += 1;
      if (marketTotal !== null) totalMarket += marketTotal;
      if (costTotal !== null) totalCost += costTotal;
    }

    totalQty += qty;

    const sparkCloses = Array.isArray(it.sparkline_closes)
      ? it.sparkline_closes.map((v) => Number(v)).filter((v) => Number.isFinite(v) && v > 0)
      : [];

    const isLocked = Boolean(h.is_locked);
    const itemUnlocked = lotRows.length
      ? lotRows.reduce((acc, lr) => acc + (lr.isLocked ? 0 : lr.qty), 0)
      : Number(h.unlocked_qty ?? (isLocked ? 0 : qty));
    const itemLocked = lotRows.length
      ? lotRows.reduce((acc, lr) => acc + (lr.isLocked ? lr.qty : 0), 0)
      : Number(h.locked_qty ?? (isLocked ? qty : 0));

    return {
      id: it.id,
      label_cn: it.label_cn || it.market_hash_name || "--",
      market_hash_name: it.market_hash_name || "",
      group_name: it.group_name || "",
      special_style: it.special_style || "",
      skin_meta: it.skin_meta || null,
      qty,
      unitCost,
      currentPrice: cp,
      costTotal,
      marketTotal,
      pnl,
      pnlPct,
      hasValidPnl,
      isLocked,
      unlockedQty: itemUnlocked,
      lockedQty: itemLocked,
      lockText: h.lock_status_text || "--",
      actionLabel: h.holding_action_label || it.signal_label || "--",
      lots: lotRows,
      lotsCount: Math.max(lotRows.length, Number(h.lots_count || 1)),
      sparkCloses,
    };
  });

  const totalPnlPct = validCostForPct > 0 ? _round2((totalPnl / validCostForPct) * 100) : null;

  return {
    mode,
    itemCount: list.length,
    totalQty,
    unlockedQty,
    lockedQty,
    incompleteCount,
    totalMarket: _round2(totalMarket),
    totalCost: _round2(totalCost),
    totalPnl: _round2(totalPnl),
    totalPnlPct,
    rows,
  };
}

export function buildSparklineSvg(closes, uid, isPositive = true) {
  const pts = Array.isArray(closes) ? closes.filter((n) => Number.isFinite(n) && n > 0) : [];
  if (pts.length < 2) {
    return `<svg class="hpnl-spark-svg is-empty" viewBox="0 0 88 30" aria-hidden="true">
      <line x1="2" y1="15" x2="86" y2="15" stroke="#cbd5e1" stroke-width="1.2" stroke-dasharray="3 3" />
    </svg>`;
  }

  const w = 88;
  const h = 30;
  const padX = 2;
  const padY = 3;
  const minVal = Math.min(...pts);
  const maxVal = Math.max(...pts);
  const span = maxVal - minVal;

  const coords = pts.map((val, idx) => {
    const x = padX + (idx / (pts.length - 1)) * (w - padX * 2);
    const y =
      span <= 1e-9
        ? h / 2
        : h - padY - ((val - minVal) / span) * (h - padY * 2);
    return [x.toFixed(1), y.toFixed(1)];
  });

  const linePath = coords.map(([x, y], idx) => `${idx === 0 ? "M" : "L"}${x},${y}`).join(" ");
  const lastX = coords[coords.length - 1][0];
  const firstX = coords[0][0];
  const areaPath = `${linePath} L${lastX},${(h - 1).toFixed(1)} L${firstX},${(h - 1).toFixed(1)} Z`;

  const strokeColor = isPositive ? "#4b79b6" : "#64748b";
  const gradId = `hpnl-g-${String(uid).replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const firstClose = pts[0];
  const lastClose = pts[pts.length - 1];
  const chg30 = firstClose > 0 ? ((lastClose - firstClose) / firstClose) * 100 : 0;
  const titleText = `近 ${pts.length} 日走势：¥${fmtNum(firstClose, 2)} → ¥${fmtNum(lastClose, 2)} (${fmtPct(chg30)})`;

  return `<svg class="hpnl-spark-svg" viewBox="0 0 ${w} ${h}" role="img" aria-label="${escapeHtml(titleText)}">
    <title>${escapeHtml(titleText)}</title>
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${strokeColor}" stop-opacity="0.24" />
        <stop offset="100%" stop-color="${strokeColor}" stop-opacity="0.02" />
      </linearGradient>
    </defs>
    <path d="${areaPath}" fill="url(#${gradId})" />
    <path d="${linePath}" fill="none" stroke="${strokeColor}" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round" />
  </svg>`;
}

export function renderHoldingSidebarSummary() {
  const bar = $("holding-pnl-mini-bar");
  if (!bar) return;

  if (state.activePool !== "holding" || !state.dashboard) {
    bar.classList.add("hidden");
    return;
  }

  const holdings = state.dashboard.holdings || [];
  if (!holdings.length) {
    bar.classList.add("hidden");
    return;
  }

  const mode = state.holdingPnl?.mode || "gross";
  const snap = computeHoldingPnlSnapshot(holdings, mode);
  bar.classList.remove("hidden");
  bar.classList.toggle("is-up", snap.totalPnl >= 0);
  bar.classList.toggle("is-down", snap.totalPnl < 0);

  const mEl = $("mini-hpnl-market");
  const cEl = $("mini-hpnl-cost");
  const pEl = $("mini-hpnl-diff");
  const pctEl = $("mini-hpnl-pct");
  const qtyEl = $("mini-hpnl-qty");

  if (mEl) mEl.textContent = fmtNum(snap.totalMarket, 1);
  if (cEl) cEl.textContent = fmtNum(snap.totalCost, 1);
  if (pEl) {
    pEl.textContent = _signedMoney(snap.totalPnl);
    pEl.className = `mono mini-hpnl-val ${snap.totalPnl >= 0 ? "up" : "down"}`;
  }
  if (pctEl) {
    pctEl.textContent = snap.totalPnlPct !== null ? fmtPct(snap.totalPnlPct) : "--";
    pctEl.className = `mono mini-hpnl-sub ${snap.totalPnl >= 0 ? "up" : "down"}`;
  }
  if (qtyEl) {
    qtyEl.textContent = `${snap.totalQty}件 · ${mode === "net" ? "扣费" : "账面"}`;
  }
}

function _filterAndSortRows(rows, hp) {
  const kw = String(hp.search || "").trim().toLowerCase();
  const filterMode = hp.filter || "all";

  const filtered = rows.filter((r) => {
    if (filterMode === "up" && !(r.hasValidPnl && r.pnl > 0)) return false;
    if (filterMode === "down" && !(r.hasValidPnl && r.pnl < 0)) return false;
    if (filterMode === "unlocked" && r.unlockedQty <= 0) return false;
    if (filterMode === "locked" && r.lockedQty <= 0) return false;
    if (kw) {
      const hay = [r.label_cn, r.market_hash_name, r.group_name, r.special_style]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  const dir = hp.sortDir === "asc" ? 1 : -1;
  const key = hp.sortKey || "pnl";

  filtered.sort((a, b) => {
    if (key === "name") {
      return dir * a.label_cn.localeCompare(b.label_cn, "zh-CN");
    }
    const getNum = (row) => {
      if (key === "cost") return row.costTotal;
      if (key === "market") return row.marketTotal;
      if (key === "pnl_pct") return row.pnlPct;
      return row.pnl;
    };
    const av = getNum(a);
    const bv = getNum(b);
    const aValid = av !== null && av !== undefined && Number.isFinite(av);
    const bValid = bv !== null && bv !== undefined && Number.isFinite(bv);
    if (aValid !== bValid) return aValid ? -1 : 1;
    if (!aValid && !bValid) return a.id - b.id;
    if (av !== bv) return dir * (av - bv);
    return a.id - b.id;
  });

  return filtered;
}

export function renderHoldingPnlModal() {
  const hp = state.holdingPnl || {
    mode: "gross",
    search: "",
    filter: "all",
    sortKey: "pnl",
    sortDir: "desc",
    showSparkline: true,
    expandedIds: [],
  };

  const holdings = state.dashboard?.holdings || [];
  const snap = computeHoldingPnlSnapshot(holdings, hp.mode);
  const filtered = _filterAndSortRows(snap.rows, hp);

  const cardEl = $("hpnl-summary-card");
  if (cardEl) {
    cardEl.classList.toggle("is-up", snap.totalPnl >= 0);
    cardEl.classList.toggle("is-down", snap.totalPnl < 0);
  }

  if ($("hpnl-total-market")) $("hpnl-total-market").textContent = fmtNum(snap.totalMarket, 2);
  if ($("hpnl-total-qty")) {
    const missTip = snap.incompleteCount > 0 ? ` · ${snap.incompleteCount}款待补全` : "";
    $("hpnl-total-qty").textContent = `${snap.totalQty}件 (${snap.itemCount}款${missTip})`;
  }
  const pnlEl = $("hpnl-total-pnl");
  if (pnlEl) {
    pnlEl.textContent = _signedMoney(snap.totalPnl);
    pnlEl.className = `hpnl-sum-val mono ${snap.totalPnl >= 0 ? "up" : "down"}`;
  }
  const pnlPctEl = $("hpnl-total-pnl-pct");
  if (pnlPctEl) {
    pnlPctEl.textContent = snap.totalPnlPct !== null ? fmtPct(snap.totalPnlPct) : "--";
    pnlPctEl.className = `hpnl-sum-sub mono ${snap.totalPnl >= 0 ? "up" : "down"}`;
  }
  if ($("hpnl-total-cost")) $("hpnl-total-cost").textContent = fmtNum(snap.totalCost, 2);
  if ($("hpnl-lock-split")) {
    $("hpnl-lock-split").textContent = `已解锁 ${snap.unlockedQty} / 锁定 ${snap.lockedQty} 件`;
  }
  if ($("hpnl-mode-badge")) {
    $("hpnl-mode-badge").textContent = hp.mode === "net" ? "扣费实得" : "账面涨跌";
  }

  $("hpnl-mode-switch")
    ?.querySelectorAll(".seg-btn[data-mode]")
    .forEach((b) => b.classList.toggle("active", b.dataset.mode === hp.mode));

  $("hpnl-filter-pills")
    ?.querySelectorAll("[data-hfilter]")
    .forEach((b) => b.classList.toggle("active", b.dataset.hfilter === hp.filter));

  $("hpnl-toggle-spark")?.classList.toggle("is-active", Boolean(hp.showSparkline));

  const expandableIds = filtered.filter((r) => r.lotsCount > 1 || r.lots.length > 0).map((r) => r.id);
  const allExpanded = expandableIds.length > 0 && expandableIds.every((id) => hp.expandedIds.includes(id));
  $("hpnl-toggle-all-lots")?.classList.toggle("is-active", allExpanded);

  document.querySelectorAll("#hpnl-table-header [data-sort]").forEach((btn) => {
    const k = btn.dataset.sort;
    const isAct = hp.sortKey === k;
    btn.classList.toggle("is-active", isAct);
    const arrow = btn.querySelector(".sort-arrow");
    if (arrow) {
      arrow.textContent = isAct ? (hp.sortDir === "asc" ? "↑" : "↓") : "⇅";
    }
  });

  const listEl = $("hpnl-list");
  if (!listEl) return;

  if (!snap.rows.length) {
    listEl.innerHTML = `<div class="empty-state">持仓池暂无饰品，可在观察池点击「转持仓」录入成本后自动生成实时收益榜。</div>`;
    return;
  }

  if (!filtered.length) {
    listEl.innerHTML = `<div class="empty-state">暂无符合筛选条件的持仓饰品。</div>`;
    return;
  }

  const expandedSet = new Set(hp.expandedIds || []);

  listEl.innerHTML = filtered
    .map((r) => {
      const rarityColor = getRarityColor(r.skin_meta);
      const imgSrc = getSkinImgUrl(r.skin_meta);
      const isUp = r.hasValidPnl && r.pnl >= 0;
      const pnlCls = !r.hasValidPnl ? "" : r.pnl > 0 ? "up" : r.pnl < 0 ? "down" : "";
      const isExpanded = expandedSet.has(r.id);

      const styleTag = r.special_style
        ? `<span class="tag-style">${escapeHtml(r.special_style.toUpperCase())}</span>`
        : "";
      const lotPill =
        r.qty > 1 || r.lotsCount > 1
          ? `<button type="button" class="hpnl-lot-pill ${isExpanded ? "is-open" : ""}" data-toggle-lots="${r.id}" title="展开或收起各批次购入明细">
              <span>≡ ${r.qty}</span><span class="hpnl-lot-chev">${isExpanded ? "▾" : "›"}</span>
            </button>`
          : "";
      const lockBadge = `<span class="t7-pill ${r.isLocked ? "t7-locked" : "t7-unlocked"}">${escapeHtml(
        r.lotsCount > 1 ? `可卖${r.unlockedQty}/${r.qty}` : r.isLocked ? "锁定" : "可卖"
      )}</span>`;

      const sparkHtml = hp.showSparkline
        ? `<div class="hpnl-spark-box">${buildSparklineSvg(r.sparkCloses, `${r.id}-${hp.mode}`, isUp)}</div>`
        : "";

      const costMain = r.costTotal !== null ? fmtNum(r.costTotal, 2) : "--";
      const costSub = r.qty > 1 && r.unitCost !== null ? `均 ${fmtNum(r.unitCost, 1)} ×${r.qty}` : "";
      const marketMain = r.marketTotal !== null ? fmtNum(r.marketTotal, 2) : "--";
      const marketSub = r.qty > 1 && r.currentPrice !== null ? `现 ${fmtNum(r.currentPrice, 1)}` : "";
      const pnlMain = r.hasValidPnl ? _signedMoney(r.pnl) : "--";
      const pnlSub = r.hasValidPnl && r.pnlPct !== null ? fmtPct(r.pnlPct) : "待补全";

      const lotsHtml =
        isExpanded && r.lots.length > 0
          ? `<div class="hpnl-lots-drawer">
              <div class="hpnl-lots-head">
                <span>批次 / 买入时间</span>
                <span class="num-col">购入价</span>
                <span class="num-col">市场价</span>
                <span class="num-col">涨跌 (${hp.mode === "net" ? "扣费" : "账面"})</span>
              </div>
              ${r.lots
                .map((lt) => {
                  const lCls = lt.pnl === null ? "" : lt.pnl > 0 ? "up" : lt.pnl < 0 ? "down" : "";
                  return `<div class="hpnl-lot-row">
                    <div class="hpnl-lot-meta">
                      <span class="mono">#${lt.index}</span>
                      <span>${lt.qty}件</span>
                      <span class="mono muted">${fmtTs(lt.purchasedAt)}</span>
                      <span class="t7-pill ${lt.isLocked ? "t7-locked" : "t7-unlocked"}">${escapeHtml(lt.lockText)}</span>
                    </div>
                    <div class="hpnl-num-cell mono">${lt.costTotal !== null ? fmtNum(lt.costTotal, 2) : "--"}</div>
                    <div class="hpnl-num-cell mono">${lt.marketTotal !== null ? fmtNum(lt.marketTotal, 2) : "--"}</div>
                    <div class="hpnl-num-cell mono ${lCls}">
                      <span>${lt.pnl !== null ? _signedMoney(lt.pnl) : "--"}</span>
                      <small>${lt.pnlPct !== null ? fmtPct(lt.pnlPct) : ""}</small>
                    </div>
                  </div>`;
                })
                .join("")}
            </div>`
          : "";

      return `<div class="hpnl-item ${isExpanded ? "is-expanded" : ""}" data-item-id="${r.id}">
        <div class="hpnl-row-top">
          <span class="hpnl-name" title="${escapeHtml(r.market_hash_name)}">${escapeHtml(r.label_cn)}</span>
          ${styleTag}
          ${lotPill}
          ${lockBadge}
        </div>
        <div class="hpnl-row-grid ${hp.showSparkline ? "" : "no-spark"}" style="--rarity-color:${escapeHtml(rarityColor)};">
          <div class="hpnl-left-cell">
            <img class="skin-thumb hpnl-thumb" src="${escapeHtml(imgSrc)}" alt="${escapeHtml(r.label_cn)}" loading="lazy" />
            ${sparkHtml}
          </div>
          <div class="hpnl-num-cell mono">
            <strong>${costMain}</strong>
            ${costSub ? `<small>${costSub}</small>` : ""}
          </div>
          <div class="hpnl-num-cell mono">
            <strong>${marketMain}</strong>
            ${marketSub ? `<small>${marketSub}</small>` : ""}
          </div>
          <div class="hpnl-num-cell mono hpnl-pnl-cell ${pnlCls}">
            <strong>${pnlMain}</strong>
            <small>${pnlSub}</small>
          </div>
        </div>
        ${lotsHtml}
      </div>`;
    })
    .join("");

  bindSkinImgFallbacks(listEl);
}

export function openHoldingPnlModal() {
  openModal("modal-holding-pnl");
  const searchInput = $("hpnl-search-input");
  if (searchInput && state.holdingPnl) {
    searchInput.value = state.holdingPnl.search || "";
  }
  renderHoldingPnlModal();
}

export function syncHoldingPnlIfOpen() {
  const modal = $("modal-holding-pnl");
  if (modal && !modal.classList.contains("hidden")) {
    renderHoldingPnlModal();
  }
}

export function bindHoldingPnlEvents({ onRefresh, onSelectItem } = {}) {
  $("hpnl-search-input")?.addEventListener("input", (ev) => {
    state.holdingPnl.search = ev.target.value || "";
    renderHoldingPnlModal();
  });

  $("hpnl-filter-pills")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-hfilter]");
    if (!btn) return;
    state.holdingPnl.filter = btn.dataset.hfilter || "all";
    renderHoldingPnlModal();
  });

  $("hpnl-mode-switch")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn[data-mode]");
    if (!btn || btn.dataset.mode === state.holdingPnl.mode) return;
    state.holdingPnl.mode = btn.dataset.mode;
    renderHoldingSidebarSummary();
    renderHoldingPnlModal();
  });

  $("hpnl-toggle-spark")?.addEventListener("click", () => {
    state.holdingPnl.showSparkline = !state.holdingPnl.showSparkline;
    renderHoldingPnlModal();
  });

  $("hpnl-toggle-all-lots")?.addEventListener("click", () => {
    const holdings = state.dashboard?.holdings || [];
    const snap = computeHoldingPnlSnapshot(holdings, state.holdingPnl.mode);
    const filtered = _filterAndSortRows(snap.rows, state.holdingPnl);
    const ids = filtered.filter((r) => r.lots.length > 0).map((r) => r.id);
    if (!ids.length) return;
    const allOpen = ids.every((id) => state.holdingPnl.expandedIds.includes(id));
    state.holdingPnl.expandedIds = allOpen ? [] : ids;
    renderHoldingPnlModal();
  });

  $("hpnl-btn-refresh")?.addEventListener("click", async () => {
    if (typeof onRefresh === "function") {
      const btn = $("hpnl-btn-refresh");
      if (btn) btn.disabled = true;
      try {
        await onRefresh();
      } finally {
        if (btn) btn.disabled = false;
      }
    }
  });

  $("hpnl-table-header")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-sort]");
    if (!btn) return;
    const key = btn.dataset.sort;
    if (!key) return;
    if (state.holdingPnl.sortKey === key) {
      state.holdingPnl.sortDir = state.holdingPnl.sortDir === "desc" ? "asc" : "desc";
    } else {
      state.holdingPnl.sortKey = key;
      state.holdingPnl.sortDir = key === "name" ? "asc" : "desc";
    }
    renderHoldingPnlModal();
  });

  $("hpnl-list")?.addEventListener("click", async (ev) => {
    const toggleBtn = ev.target.closest("[data-toggle-lots]");
    if (toggleBtn) {
      ev.stopPropagation();
      const id = Number(toggleBtn.dataset.toggleLots);
      if (!id) return;
      const cur = state.holdingPnl.expandedIds || [];
      state.holdingPnl.expandedIds = cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id];
      renderHoldingPnlModal();
      return;
    }

    if (ev.target.closest(".hpnl-lots-drawer")) return;

    const itemCard = ev.target.closest(".hpnl-item[data-item-id]");
    if (!itemCard) return;
    const itemId = Number(itemCard.dataset.itemId);
    if (!itemId) return;
    closeModal("modal-holding-pnl");
    if (typeof onSelectItem === "function") {
      await onSelectItem(itemId);
    }
  });
}
