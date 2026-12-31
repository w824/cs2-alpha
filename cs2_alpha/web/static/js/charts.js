/**
 * CS2 Alpha ECharts 渲染模块（大盘分时/主图/BOLL/概率锥/MACD/RSI/筹码供需/五因子雷达与十字光标 HUD）
 */

import { CHART_THEME, SKIN_PLACEHOLDER_SVG, getColors, state } from "./state.js";
import {
  $,
  buildContainerBadgeHtml,
  ensureChart,
  escapeHtml,
  fmtDateLabel,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtTs,
  getPhaseClass,
  getRarityColor,
  getSkinImgUrl,
  safeResizeChart,
} from "./utils.js";
import { apiFetch } from "./api.js";
import { buildEventMarkLines } from "./events_calendar.js";

export function renderBroad(broad) {
  if (!broad) return;
  const badge = $("broad-regime-badge");
  const code = broad.regime_code || "sideways_range";
  if (badge) {
    badge.className = `regime-badge regime-${code}`;
    badge.textContent = broad.regime_cn || "评估中";
    badge.title = broad.regime_hint || "";
  }

  const indexNow = $("broad-index-now");
  if (indexNow) indexNow.textContent = fmtNum(broad.index_now, 2);

  const diffEl = $("broad-index-diff");
  const diff = broad.diff_yesterday;
  const ratio = broad.diff_yesterday_ratio_pct;
  if (diffEl) {
    if (diff !== null && diff !== undefined) {
      const sign = Number(diff) > 0 ? "+" : "";
      const ratioStr = ratio !== null && ratio !== undefined ? ` (${sign}${Number(ratio).toFixed(2)}%)` : "";
      diffEl.textContent = `${sign}${Number(diff).toFixed(2)}${ratioStr}`;
      diffEl.className = `broad-diff mono ${Number(diff) >= 0 ? "up" : "down"}`;
    } else {
      diffEl.textContent = "--";
      diffEl.className = "broad-diff mono";
    }
  }

  const maStrip = $("broad-ma-strip");
  if (maStrip) {
    maStrip.innerHTML = [
      `<span>MA5 ${fmtNum(broad.ma5, 1)}</span>`,
      `<span>MA10 ${fmtNum(broad.ma10, 1)}</span>`,
      `<span>MA20 ${fmtNum(broad.ma20, 1)}</span>`,
      `<span>RSI ${fmtNum(broad.rsi14, 1)}</span>`,
    ].join("");
  }

  renderBroadSparkline(broad);
}

export function renderBroadSparkline(broad) {
  const chart = ensureChart("spark", "broad-sparkline");
  if (!chart) return;
  const pts = (broad.intraday_24h && broad.intraday_24h.points) || [];
  if (!pts.length) {
    chart.clear();
    return;
  }
  const { up, down, upArea, downArea } = getColors();
  const chg24 = Number((broad.intraday_24h && broad.intraday_24h.chg_24h_pct) || 0);
  const lineColor = chg24 >= 0 ? up : down;

  chart.setOption({
    animation: false,
    grid: { left: 2, right: 2, top: 3, bottom: 3 },
    tooltip: {
      trigger: "axis",
      confine: true,
      backgroundColor: CHART_THEME.tooltipBg,
      borderColor: CHART_THEME.tooltipBorder,
      textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
      formatter: (params) => {
        const p = params && params[0];
        if (!p) return "";
        const raw = pts[p.dataIndex];
        return `${fmtTs(raw[0])}<br/>指数: <b>${Number(raw[1]).toFixed(2)}</b>`;
      },
    },
    xAxis: {
      type: "category",
      show: false,
      data: pts.map((x) => x[0]),
    },
    yAxis: {
      type: "value",
      show: false,
      scale: true,
    },
    series: [
      {
        type: "line",
        data: pts.map((x) => x[1]),
        showSymbol: false,
        smooth: true,
        lineStyle: { color: lineColor, width: 1.6 },
        areaStyle: {
          color: chg24 >= 0 ? upArea : downArea,
        },
      },
    ],
  });
}

export function syncSubchartTabButtons() {
  $("subchart-tabs")
    ?.querySelectorAll(".seg-btn[data-subtab]")
    .forEach((b) => b.classList.toggle("active", b.dataset.subtab === state.subTab));
}

export function applySubTabLayout() {
  syncSubchartTabButtons();
  const stageEl = $("subchart-stage");
  const subDom = $("chart-sub");
  const sdPanel = $("supply-demand-panel");
  if (!stageEl || !subDom || !sdPanel) return;

  if (state.subTab === "none") {
    stageEl.classList.add("subchart-hidden");
    subDom.classList.add("hidden");
    sdPanel.classList.add("hidden");
  } else if (state.subTab === "supply") {
    stageEl.classList.remove("subchart-hidden");
    subDom.classList.add("hidden");
    sdPanel.classList.remove("hidden");
    if (state.lastSnapshotsData) {
      renderSupplyDemandPanel(state.lastSnapshotsData);
    }
  } else {
    stageEl.classList.remove("subchart-hidden");
    subDom.classList.remove("hidden");
    sdPanel.classList.add("hidden");
  }

  window.requestAnimationFrame(() => {
    safeResizeChart("main");
    if (state.subTab === "macd" || state.subTab === "rsi") {
      safeResizeChart("sub");
    } else if (state.subTab === "supply") {
      safeResizeChart("supply");
    }
  });
}

export function renderItemHero(detail) {
  $("hero-label").textContent = detail.label_cn || detail.market_hash_name || "--";

  const sm = detail.skin_meta || null;
  const rarityColor = getRarityColor(sm);
  $("item-hero").style.setProperty("--rarity-color", rarityColor);

  const heroImg = $("hero-skin-img");
  if (heroImg) {
    heroImg.dataset.fallbackApplied = "";
    heroImg.src = getSkinImgUrl(sm);
  }

  const rarityEl = $("hero-rarity-badge");
  if (rarityEl) {
    if (sm && sm.rarity_name) {
      rarityEl.textContent = sm.rarity_name;
      rarityEl.classList.remove("hidden");
    } else {
      rarityEl.classList.add("hidden");
    }
  }

  const containerEl = $("hero-container-badge");
  if (containerEl) {
    if (sm && sm.container_badge) {
      containerEl.textContent = sm.container_badge;
      containerEl.className = `container-badge ${sm.is_collection_only ? "badge-collection-only" : "badge-crate"}`;
      containerEl.title = sm.container_badge;
    } else {
      containerEl.className = "container-badge hidden";
    }
  }

  const cpPhase = detail.changepoints && detail.changepoints.available ? detail.changepoints.current_phase : null;
  const phaseEl = $("hero-phase-badge");
  if (phaseEl) {
    if (cpPhase && cpPhase.phase) {
      const retVal = Number(cpPhase.cum_ret_pct || 0);
      const retStr = `${retVal >= 0 ? "+" : ""}${retVal.toFixed(1)}%`;
      phaseEl.textContent = `阶段：${cpPhase.phase} · ${cpPhase.duration_days || 0}天 (${retStr})`;
      phaseEl.className = `phase-badge ${getPhaseClass(cpPhase.phase)}`;
    } else {
      phaseEl.className = "phase-badge hidden";
    }
  }

  const cb = detail.chip_behavior || null;
  const chipEl = $("hero-chip-badge");
  if (chipEl) {
    if (cb && cb.available && cb.behavior_label) {
      const exitLbl = cb.maker_exit_label || "低";
      chipEl.textContent = `博弈：${cb.behavior_label} · 出货:${exitLbl}`;
      chipEl.className = `chip-badge chip-${cb.behavior_code || "accumulating"}`;
      const evLines = Array.isArray(cb.evidence) ? cb.evidence.join("\n") : "";
      chipEl.title = `${cb.one_line_verdict || ""}${evLines ? `\n${evLines}` : ""}`;
    } else {
      chipEl.className = "chip-badge hidden";
      chipEl.title = "";
    }
  }

  const styleEl = $("hero-style");
  if (detail.special_style) {
    styleEl.textContent = detail.special_style.toUpperCase();
    styleEl.classList.remove("hidden");
  } else {
    styleEl.classList.add("hidden");
  }

  const ds = detail.data_source || {};
  const granMap = { day: "日K", hour: "时K", week: "周K" };
  const srcText = `主口径 ${ds.kline_platform || "--"} · 图表 ${ds.chart_platform || "--"}/${
    granMap[ds.chart_granularity] || ds.chart_granularity || "--"
  }`;
  const srcEl = $("hero-source");
  srcEl.textContent = srcText;
  srcEl.title = ds.degraded_reason || "悠悠有品主口径";

  $("hero-mhn").textContent = detail.market_hash_name || "--";
  const actionNote = detail.action_status ? ` · ${detail.action_status}` : "";
  $("hero-group").textContent = `${detail.group_name || "未分组"}${
    detail.note_ref_price ? ` · 笔记参考 ¥${fmtNum(detail.note_ref_price, 2)} (${fmtPct(detail.vs_note_pct)})` : ""
  }${actionNote}`;

  const linksWrap = $("hero-platform-links");
  if (linksWrap) {
    const links = detail.platform_links || {};
    const linkDefs = [
      { key: "youpin", label: "悠悠" },
      { key: "buff", label: "BUFF" },
      { key: "steam", label: "Steam" },
      { key: "csfloat", label: "CSFloat" },
    ];
    linksWrap.innerHTML = linkDefs
      .filter((d) => Boolean(links[d.key]))
      .map(
        (d) =>
          `<a class="plat-link" href="${escapeHtml(
            links[d.key]
          )}" target="_blank" rel="noopener noreferrer" title="新标签页打开 ${escapeHtml(d.label)} 交易页">${escapeHtml(
            d.label
          )} ↗</a>`
      )
      .join("");
  }

  const posBtn = $("btn-open-position");
  if (posBtn) posBtn.disabled = !detail || !detail.id;
  const aiBtn = $("btn-ai-analyze");
  if (aiBtn) aiBtn.disabled = !detail || !detail.id;
  const aiCardBtn = $("btn-ai-run-card");
  if (aiCardBtn) aiCardBtn.disabled = !detail || !detail.id;
  const heroCloseBtn = $("btn-hero-close-trade");
  if (heroCloseBtn) {
    heroCloseBtn.classList.toggle("hidden", detail.pool !== "holding");
  }
  const heroAddLotBtn = $("btn-hero-add-lot");
  if (heroAddLotBtn) {
    heroAddLotBtn.classList.toggle("hidden", detail.pool !== "holding");
  }

  $("hero-spot").textContent = fmtPrice(detail.current_price);
  const rawScore = Number(detail.raw_score || 0);
  const totScore = Number(detail.total_score || 0);
  $("hero-score").textContent =
    Math.abs(rawScore - totScore) > 0.05 ? `${totScore.toFixed(1)} (原${rawScore.toFixed(1)})` : `${totScore.toFixed(1)}`;
  const sigEl = $("hero-signal");
  sigEl.textContent = detail.signal_label || "--";
  sigEl.title = detail.action_status || "";
  sigEl.className = `signal-pill sig-${detail.signal_tier || "watch"}`;

  const dims = detail.dimensions || {};
  $("dim-market").textContent = `${fmtNum(dims.dim_market, 1)}/20`;
  $("dim-kline").textContent = `${fmtNum(dims.dim_kline, 1)}/35`;
  $("dim-liq").textContent = `${fmtNum(dims.dim_liquidity, 1)}/25`;
  $("dim-rr").textContent = `${fmtNum(dims.dim_rr, 1)}/20`;

  const setDimBar = (id, val, maxVal) => {
    const el = $(id);
    if (!el) return;
    const pct =
      val !== null && val !== undefined && maxVal > 0 ? Math.max(0, Math.min(100, (Number(val) / maxVal) * 100)) : 0;
    el.style.width = `${pct.toFixed(1)}%`;
  };
  setDimBar("dim-bar-market", dims.dim_market, 20);
  setDimBar("dim-bar-kline", dims.dim_kline, 35);
  setDimBar("dim-bar-liq", dims.dim_liquidity, 25);
  setDimBar("dim-bar-rr", dims.dim_rr, 20);

  const lv = detail.levels || {};
  $("lvl-buy-zone").textContent =
    lv.buy_low !== null && lv.buy_high !== null ? `¥${fmtNum(lv.buy_low, 2)}~${fmtNum(lv.buy_high, 2)}` : "--";
  $("lvl-breakout").textContent = fmtPrice(lv.breakout_trigger);
  $("lvl-t1").textContent = lv.t1_price ? `¥${fmtNum(lv.t1_price, 2)} (${fmtPct(lv.t1_net_pct)})` : "--";
  $("lvl-t2").textContent = lv.t2_price ? `¥${fmtNum(lv.t2_price, 2)} (${fmtPct(lv.t2_net_pct)})` : "--";
  $("lvl-sl").textContent = lv.stop_loss ? `¥${fmtNum(lv.stop_loss, 2)} (${fmtPct(lv.stop_loss_net_pct)})` : "--";

  const rrEl = $("lvl-rr");
  if (lv.net_rr_ratio !== null && lv.net_rr_ratio !== undefined) {
    const entryTxt = fmtNum(lv.net_rr_ratio, 2);
    const spotVal = lv.spot_net_rr_ratio;
    const spotTxt = spotVal !== null && spotVal !== undefined ? fmtNum(spotVal, 2) : "--";
    const spotCls = spotVal !== null && spotVal !== undefined && Number(spotVal) <= 0 ? "down" : "";
    rrEl.innerHTML = `${entryTxt}<span class="rr-sep">/</span><span class="${spotCls}">${spotTxt}</span>`;
  } else {
    rrEl.textContent = "--";
  }

  const hb = $("hero-holding-banner");
  const adviceEl = $("hb-advice");
  const adviceToggleBtn = $("btn-hb-advice-toggle");
  const curItemKey = String(detail.id || "");
  const itemChanged = hb ? hb.dataset.itemId !== curItemKey : true;
  if (hb) hb.dataset.itemId = curItemKey;

  if (detail.pool === "holding" && detail.holding) {
    const h = detail.holding;
    hb.classList.remove("hidden");
    $("hb-cost").textContent = h.cost_price ? `${fmtPrice(h.cost_price)} ×${h.quantity || 1}` : "--";
    $("hb-breakeven").textContent = fmtPrice(h.breakeven_price);
    const pnlEl = $("hb-pnl");
    if (h.net_pnl_pct !== null && h.net_pnl_pct !== undefined) {
      pnlEl.textContent = `${fmtPct(h.net_pnl_pct)} (¥${Number(h.net_pnl_total) >= 0 ? "+" : ""}${fmtNum(
        h.net_pnl_total,
        2
      )})`;
      pnlEl.className = `mono ${Number(h.net_pnl_pct) >= 0 ? "up" : "down"}`;
    } else {
      pnlEl.textContent = "--";
      pnlEl.className = "mono";
    }
    $("hb-lock").textContent = h.lock_status_text || "--";
    const sellPlanEl = $("hb-sell-plan");
    if (sellPlanEl) {
      const sq = Number(h.suggested_sell_qty || 0);
      const kq = Number(h.suggested_keep_qty ?? (h.quantity || 1));
      sellPlanEl.textContent =
        sq > 0
          ? `卖 ${sq} 件 / 留 ${kq} 件${h.suggested_sell_price ? ` (@¥${fmtNum(h.suggested_sell_price, 2)})` : ""}`
          : h.sell_plan_summary || "持有观察 (0 件)";
      sellPlanEl.className = `mono ${sq > 0 ? (h.holding_state === "stop_triggered" ? "down" : "up") : ""}`;
    }
    const adviceText = h.holding_advice || h.holding_action_label || "--";
    if (adviceEl) {
      adviceEl.textContent = adviceText;
      adviceEl.title = adviceText && adviceText !== "--" ? `${adviceText}\n（点击展开/收起）` : "";
      if (itemChanged) {
        adviceEl.classList.remove("is-expanded");
      }
    }
    if (adviceToggleBtn) {
      const isLongAdvice = adviceText.length > 68;
      adviceToggleBtn.classList.toggle("hidden", !isLongAdvice);
      const expandedNow = Boolean(adviceEl && adviceEl.classList.contains("is-expanded"));
      adviceToggleBtn.textContent = expandedNow ? "收起" : "展开";
    }

    const lotsWrap = $("hero-lots-wrap");
    const lotsDetails = $("hero-lots-details");
    const lotsSummary = $("hero-lots-summary");
    const lotsTbody = $("hero-lots-tbody");
    const lots = Array.isArray(h.lots) ? h.lots : [];
    if (lotsWrap && lotsTbody) {
      if (lots.length > 0) {
        lotsWrap.classList.remove("hidden");
        let unlockedQty = h.unlocked_qty;
        let lockedQty = h.locked_qty;
        if (unlockedQty === undefined || unlockedQty === null || lockedQty === undefined || lockedQty === null) {
          unlockedQty = 0;
          lockedQty = 0;
          lots.forEach((lt) => {
            const rq = Number(lt.remaining_qty ?? lt.quantity ?? 0);
            if (lt.is_locked) {
              lockedQty += rq;
            } else {
              unlockedQty += rq;
            }
          });
        }
        if (lotsSummary) {
          lotsSummary.textContent = `分批持仓与独立 T+7 解锁明细（共 ${lots.length} 批 · 已解锁 ${unlockedQty} / 锁定 ${lockedQty} 件 · 点击展开）`;
        }
        if (lotsDetails && itemChanged) {
          lotsDetails.open = false;
        }
        lotsTbody.innerHTML = lots
          .map((lt, idx) => {
            const pnlCls = Number(lt.net_pnl_total || 0) >= 0 ? "up" : "down";
            const lockCls = lt.is_locked ? "t7-locked" : "t7-unlocked";
            return `
              <tr>
                <td class="mono">#${idx + 1}</td>
                <td class="mono">${fmtPrice(lt.cost_price)}</td>
                <td class="mono">${escapeHtml(lt.remaining_qty)}/${escapeHtml(lt.quantity)}</td>
                <td class="mono">${fmtTs(lt.purchased_at)}</td>
                <td><span class="t7-pill ${lockCls}">${escapeHtml(lt.lock_status_text || "--")}</span></td>
                <td class="mono ${pnlCls}">${Number(lt.net_pnl_total) >= 0 ? "+" : ""}¥${fmtNum(lt.net_pnl_total, 2)} (${fmtPct(lt.net_pnl_pct)})</td>
                <td>${
                  lots.length > 1 && lt.id
                    ? `<button type="button" class="btn-tiny danger" data-del-lot-id="${lt.id}" data-item-id="${detail.id}">删批次</button>`
                    : `<span class="hint-text">${escapeHtml(lt.note || "-")}</span>`
                }</td>
              </tr>`;
          })
          .join("");
      } else {
        lotsWrap.classList.add("hidden");
        if (lotsDetails) lotsDetails.open = false;
      }
    }
  } else {
    hb.classList.add("hidden");
    if (adviceEl) {
      adviceEl.classList.remove("is-expanded");
      adviceEl.title = "";
    }
    if (adviceToggleBtn) {
      adviceToggleBtn.classList.add("hidden");
      adviceToggleBtn.textContent = "展开";
    }
    const lotsDetails = $("hero-lots-details");
    if (lotsDetails) lotsDetails.open = false;
    $("hero-lots-wrap")?.classList.add("hidden");
  }

  const cone = detail.prob_cone || {};
  const bt = detail.backtest_t7 || {};
  $("kpi-t7-prob").textContent = cone.available
    ? `Day+7净盈: ${fmtNum(cone.prob_t7_net_profit_pct, 1)}%`
    : "Day+7净盈: --";
  $("kpi-t1-prob").textContent = cone.available ? `触T1: ${fmtNum(cone.prob_unlock_hit_t1_pct, 1)}%` : "触T1: --";
  $("kpi-bt-stats").textContent =
    bt.trades_count > 0
      ? `胜率: ${fmtNum(bt.win_rate_pct, 1)}% (${bt.trades_count}笔·${fmtPct(bt.avg_net_return_pct)})`
      : `胜率: ${bt.note || "样本不足"}`;

  $("granularity-switch")
    ?.querySelectorAll(".seg-btn")
    .forEach((b) => b.classList.toggle("active", b.dataset.gran === state.granularity));
  $("platform-switch")
    ?.querySelectorAll(".seg-btn")
    .forEach((b) => b.classList.toggle("active", b.dataset.plat === state.platform));
  if ($("chk-show-ma")) $("chk-show-ma").checked = state.showMaBasic;
  if ($("chk-show-levels")) $("chk-show-levels").checked = state.showLevels;
  if ($("chk-show-ma-extra")) $("chk-show-ma-extra").checked = state.showMaExtra;
  if ($("chk-show-boll")) $("chk-show-boll").checked = state.showBoll;
  if ($("chk-show-cone")) $("chk-show-cone").checked = state.showCone;
  if ($("chk-show-changepoints")) $("chk-show-changepoints").checked = state.showChangepoints;
  if ($("chk-show-events")) $("chk-show-events").checked = state.showMarketEvents;
  syncSubchartTabButtons();
}

export function updateChartHud(rawIdx = null) {
  const ohlcHud = $("chart-ohlc-hud");
  const subHud = $("subchart-hud");
  if (!ohlcHud || !subHud) return;

  const ctx = state.chartCtx;
  if (!ctx || !Array.isArray(ctx.points) || !ctx.points.length) {
    ohlcHud.textContent = "请选择左侧饰品查看 K 线行情";
    subHud.textContent = "--";
    return;
  }

  const { points, dates, maSeries, bollSeries, macdSeries, rsiSeries, coneByIdx, spotRef } = ctx;
  let idx = Number.isInteger(rawIdx) ? rawIdx : points.length - 1;
  if (idx < 0 || idx >= ctx.totalLen) idx = points.length - 1;

  const fmtConePct = (val) => {
    if (!spotRef || spotRef <= 0) return "";
    const chg = ((Number(val) - spotRef) / spotRef) * 100;
    return ` (${chg >= 0 ? "+" : ""}${chg.toFixed(2)}%)`;
  };

  if (coneByIdx && coneByIdx[idx]) {
    const d = coneByIdx[idx];
    const unlockTag =
      Number(d.day_offset) === 7
        ? `<span class="hud-item" style="color:${CHART_THEME.amber};font-weight:700;">★ T+7解锁日</span>`
        : "";
    ohlcHud.innerHTML = [
      `<span class="hud-item hud-date">未来第 ${d.day_offset} 天 (${escapeHtml(dates[idx] || "")})</span>`,
      unlockTag,
      `<span class="hud-item" style="color:${CHART_THEME.accent};font-weight:600;">P50中位: ¥${Number(
        d.p50
      ).toFixed(2)}${fmtConePct(d.p50)}</span>`,
      `<span class="hud-item"><span class="hud-label">P25~P75:</span> <span class="hud-val">¥${Number(
        d.p25
      ).toFixed(2)} ~ ¥${Number(d.p75).toFixed(2)}</span></span>`,
      `<span class="hud-item"><span class="hud-label">P10~P90:</span> <span class="hud-val">¥${Number(
        d.p10
      ).toFixed(2)} ~ ¥${Number(d.p90).toFixed(2)}</span></span>`,
    ]
      .filter(Boolean)
      .join("");
    subHud.textContent = "未来预测区间（暂无实盘副图指标）";
    return;
  }

  const pt = points[idx];
  if (!pt) return;
  const prev = idx > 0 ? points[idx - 1] : null;
  const base = prev ? Number(prev.close) : Number(pt.open);
  const chgPct = base > 0 ? ((Number(pt.close) - base) / base) * 100 : 0;
  const chgCls = chgPct >= 0 ? "up" : "down";

  const ohlcParts = [
    `<span class="hud-item hud-date">${escapeHtml(dates[idx] || "")}</span>`,
    `<span class="hud-item"><span class="hud-label">开:</span><span class="hud-val">${fmtPrice(pt.open)}</span></span>`,
    `<span class="hud-item"><span class="hud-label">高:</span><span class="hud-val">${fmtPrice(pt.high)}</span></span>`,
    `<span class="hud-item"><span class="hud-label">低:</span><span class="hud-val">${fmtPrice(pt.low)}</span></span>`,
    `<span class="hud-item"><span class="hud-label">收:</span><span class="hud-val ${chgCls}">${fmtPrice(
      pt.close
    )} (${fmtPct(chgPct)})</span></span>`,
  ];

  const addIndVal = (label, arr, color) => {
    const v = arr && arr[idx];
    if (v === null || v === undefined || Number.isNaN(Number(v))) return;
    ohlcParts.push(
      `<span class="hud-item" style="color:${color};font-weight:600;">${label}: ${Number(v).toFixed(2)}</span>`
    );
  };

  if (state.showMaBasic) {
    addIndVal("MA5", maSeries.ma5, CHART_THEME.ma5);
    addIndVal("MA20", maSeries.ma20, CHART_THEME.ma20);
  }
  if (state.showMaExtra) {
    addIndVal("MA10", maSeries.ma10, CHART_THEME.ma10);
    addIndVal("MA60", maSeries.ma60, CHART_THEME.ma60);
  }
  if (state.showBoll && bollSeries) {
    addIndVal("BOLL上", bollSeries.upper, CHART_THEME.amber);
    addIndVal("BOLL中", bollSeries.mid, CHART_THEME.slate);
    addIndVal("BOLL下", bollSeries.lower, CHART_THEME.cyan);
  }
  ohlcHud.innerHTML = ohlcParts.join("");

  if (state.subTab === "macd") {
    const dif = macdSeries.dif && macdSeries.dif[idx];
    const dea = macdSeries.dea && macdSeries.dea[idx];
    const hist = macdSeries.hist && macdSeries.hist[idx];
    const histCls = hist !== null && hist !== undefined && Number(hist) >= 0 ? "up" : "down";
    subHud.innerHTML = [
      `<span class="hud-item" style="color:${CHART_THEME.ma5};font-weight:600;">DIF: ${fmtNum(dif, 2)}</span>`,
      `<span class="hud-item" style="color:${CHART_THEME.ma20};font-weight:600;">DEA: ${fmtNum(dea, 2)}</span>`,
      `<span class="hud-item ${histCls}" style="font-weight:600;">MACD: ${fmtNum(hist, 2)}</span>`,
    ].join("");
  } else if (state.subTab === "rsi") {
    const rsi = rsiSeries && rsiSeries[idx];
    let tag = "";
    if (rsi !== null && rsi !== undefined) {
      if (Number(rsi) >= 73) tag = ` <span class="up">(偏高)</span>`;
      else if (Number(rsi) <= 30) tag = ` <span class="down">(超卖区)</span>`;
    }
    subHud.innerHTML = `<span class="hud-item" style="color:${CHART_THEME.purple};font-weight:600;">RSI14: ${fmtNum(
      rsi,
      2
    )}${tag}</span>`;
  } else if (state.subTab === "supply") {
    const sd = state.lastSnapshotsData;
    const snaps = Array.isArray(sd && sd.snapshots) ? sd.snapshots : [];
    if (snaps.length) {
      const latest = snaps[snaps.length - 1];
      subHud.innerHTML = `<span class="hud-item">最新快照(${fmtTs(latest.captured_at)}): 在售 <b>${
        latest.youpin_sell_cnt ?? "--"
      }</b> 件 · 求购 <b>${latest.youpin_bid_cnt ?? "--"}</b> 单</span>`;
    } else {
      subHud.textContent = "等待采集多条盘口快照后绘制供需趋势";
    }
  } else {
    subHud.textContent = "副图已隐藏 · 主图全高看盘中";
  }
}

export function layoutMarkLineLabels(lineItems, yMin, yMax, plotHeightPx) {
  if (!Array.isArray(lineItems) || !lineItems.length) return [];
  const span = Math.max(yMax - yMin, 1e-6);
  const height = Math.max(Number(plotHeightPx) || 200, 120);
  const MIN_GAP_PX = 17;
  const STEP_X_PX = 108;

  const sorted = [...lineItems].sort((a, b) => b.yAxis - a.yAxis);
  const placed = [];

  return sorted.map((item) => {
    const ratio = (yMax - item.yAxis) / span;
    const rawY = Math.max(0, Math.min(height, ratio * height));

    const candidates = [
      { position: "insideEndTop", dy: -3, effY: rawY - 8 },
      { position: "insideEndBottom", dy: 3, effY: rawY + 8 },
    ];

    let chosen = null;
    for (let slot = 0; slot < 4 && !chosen; slot += 1) {
      const dx = -4 - slot * STEP_X_PX;
      for (const cand of candidates) {
        const conflict = placed.some((p) => p.slot === slot && Math.abs(p.y - cand.effY) < MIN_GAP_PX);
        if (!conflict) {
          chosen = { slot, dx, dy: cand.dy, position: cand.position, effY: cand.effY };
          break;
        }
      }
    }

    if (!chosen) {
      const fallbackSlot = placed.length % 4;
      chosen = {
        slot: fallbackSlot,
        dx: -4 - fallbackSlot * STEP_X_PX,
        dy: -3,
        position: "insideEndTop",
        effY: rawY,
      };
    }

    placed.push({ y: chosen.effY, slot: chosen.slot });

    return {
      yAxis: item.yAxis,
      name: item.name,
      lineStyle: { color: item.color, width: 1.25, type: item.lineType || "dashed" },
      label: {
        show: true,
        color: item.color,
        fontSize: 10.5,
        fontWeight: 600,
        position: chosen.position,
        offset: [chosen.dx, chosen.dy],
        backgroundColor: CHART_THEME.labelBg,
        borderColor: CHART_THEME.labelBorder,
        borderWidth: 1,
        padding: [1, 5],
        borderRadius: 3,
        formatter: `${item.name} ¥${Number(item.yAxis).toFixed(2)}`,
      },
    };
  });
}

export function renderMainAndSubCharts(detail) {
  if (!detail) return;
  const mainChart = ensureChart("main", "chart-main");
  const subChart = ensureChart("sub", "chart-sub");
  if (!mainChart || !subChart) return;

  const klineMeta = detail.kline_meta || {};
  const points = Array.isArray(detail.kline) ? detail.kline : (detail.kline && detail.kline.points) || [];
  if (!points.length) {
    state.chartCtx = null;
    mainChart.clear();
    subChart.clear();
    mainChart.setOption({
      title: {
        text: "暂无 K 线数据，请先点击顶部「刷新行情」",
        left: "center",
        top: "center",
        textStyle: { color: CHART_THEME.textMuted, fontSize: 13 },
      },
    });
    updateChartHud(null);
    applySubTabLayout();
    return;
  }

  const { up, down } = getColors();
  const chartGran =
    klineMeta.granularity ||
    (detail.data_source && detail.data_source.chart_granularity) ||
    (!Array.isArray(detail.kline) && detail.kline && detail.kline.granularity) ||
    state.granularity;
  const cone = detail.prob_cone || {};
  const showConeActive = Boolean(
    state.showCone && cone.available && Array.isArray(cone.days) && cone.days.length > 0 && chartGran === "day"
  );
  const futureCount = showConeActive ? cone.days.length : 0;

  const dates = points.map((p) => fmtDateLabel(p.timestamp, chartGran));
  if (showConeActive) {
    cone.days.forEach((d) => {
      dates.push(`${fmtDateLabel(d.timestamp, "day")} (+${d.day_offset}D)`);
    });
  }

  const padNulls = (arr) => {
    const base = Array.isArray(arr) ? arr.slice(0, points.length) : new Array(points.length).fill(null);
    while (base.length < points.length) base.push(null);
    for (let i = 0; i < futureCount; i += 1) base.push(null);
    return base;
  };

  const ohlc = points.map((p) => [p.open, p.close, p.low, p.high]);
  const levelsGuideData = points.map((p) => Number(p.close));

  const ind = detail.indicators || {};
  const maSeries = (ind.ma && ind.ma.series) || {};
  const bollSeries = (ind.boll && ind.boll.series) || {};
  const macdSeries = (ind.macd && ind.macd.series) || {};
  const rsiSeries = (ind.rsi && ind.rsi.series) || [];

  const totalLen = dates.length;
  const startPct = totalLen > 75 ? Math.round(((totalLen - 75) / totalLen) * 100) : 0;
  const visStartIdx = Math.max(0, Math.floor((startPct / 100) * totalLen));

  let yMin = Infinity;
  let yMax = -Infinity;
  for (let i = visStartIdx; i < points.length; i += 1) {
    const pt = points[i];
    if (Number(pt.low) < yMin) yMin = Number(pt.low);
    if (Number(pt.high) > yMax) yMax = Number(pt.high);
    if (state.showBoll && bollSeries.lower && bollSeries.upper) {
      const bl = bollSeries.lower[i];
      const bu = bollSeries.upper[i];
      if (bl !== null && bl !== undefined && Number(bl) < yMin) yMin = Number(bl);
      if (bu !== null && bu !== undefined && Number(bu) > yMax) yMax = Number(bu);
    }
  }
  if (showConeActive) {
    cone.days.forEach((d) => {
      if (Number(d.p10) < yMin) yMin = Number(d.p10);
      if (Number(d.p90) > yMax) yMax = Number(d.p90);
    });
  }
  if (!Number.isFinite(yMin) || !Number.isFinite(yMax) || yMax <= yMin) {
    yMin = 0;
    yMax = 100;
  }

  const levels = detail.levels || {};
  const markAreaData = [];
  const rawPriceLines = [];

  if (state.showLevels) {
    if (
      levels.buy_low !== null &&
      levels.buy_low !== undefined &&
      levels.buy_high !== null &&
      levels.buy_high !== undefined
    ) {
      markAreaData.push([
        {
          name: "稳健低吸区",
          yAxis: levels.buy_low,
          itemStyle: {
            color: CHART_THEME.buyZoneBg,
            borderColor: CHART_THEME.buyZoneBorder,
            borderWidth: 1,
            borderType: "dashed",
          },
          label: {
            show: true,
            position: "insideTopLeft",
            color: CHART_THEME.accent,
            fontSize: 10.5,
            fontWeight: 600,
            backgroundColor: CHART_THEME.labelBg,
            padding: [1, 5],
            borderRadius: 3,
            formatter: `低吸区 ${fmtNum(levels.buy_low, 2)}~${fmtNum(levels.buy_high, 2)}`,
          },
        },
        { yAxis: levels.buy_high },
      ]);
    }

    const pushPriceLine = (val, name, color, lineType = "dashed") => {
      if (val !== null && val !== undefined && Number(val) > 0) {
        rawPriceLines.push({ yAxis: Number(val), name, color, lineType });
      }
    };
    pushPriceLine(levels.breakout_trigger, "突破", CHART_THEME.purple);
    pushPriceLine(levels.t1_price, "T1止盈", CHART_THEME.green);
    pushPriceLine(levels.t2_price, "T2目标", "#10b981");
    pushPriceLine(levels.stop_loss, "止损", CHART_THEME.red);
    if (detail.pool === "holding" && detail.holding && Number(detail.holding.cost_price) > 0) {
      pushPriceLine(detail.holding.cost_price, "持仓成本", CHART_THEME.amber, "solid");
    }
  }

  const subPlotActive = state.subTab === "macd" || state.subTab === "rsi";
  const mainDomHeight = ($("chart-main") && $("chart-main").clientHeight) || 320;
  const plotHeightPx = Math.max(mainDomHeight - 36, 180);
  const markLineData = layoutMarkLineLabels(rawPriceLines, yMin, yMax, plotHeightPx);

  if (showConeActive && cone.days.length >= 7 && points.length + 6 < dates.length) {
    markLineData.push({
      xAxis: points.length + 6,
      name: "T+7解锁",
      lineStyle: { color: CHART_THEME.amber, width: 1.5, type: "dashed" },
      label: {
        show: true,
        position: "insideStartTop",
        color: CHART_THEME.amber,
        fontSize: 10.5,
        fontWeight: 600,
        backgroundColor: CHART_THEME.labelBg,
        borderColor: CHART_THEME.labelBorder,
        borderWidth: 1,
        padding: [1, 5],
        borderRadius: 3,
        formatter: "T+7解锁 (Day+7)",
      },
    });
  }

  const cp = detail.changepoints || {};
  if (state.showChangepoints && chartGran === "day" && cp.available && Array.isArray(cp.changepoint_indices)) {
    const segs = Array.isArray(cp.segments) ? cp.segments : [];
    cp.changepoint_indices.forEach((cpIdx, i) => {
      const idxNum = Number(cpIdx);
      if (!Number.isInteger(idxNum) || idxNum <= 0 || idxNum >= points.length) return;
      const seg = segs.find((s) => Number(s.start_idx) === idxNum);
      const phaseTxt = seg && seg.phase ? `变点·${seg.phase}` : "结构变点";
      markLineData.push({
        xAxis: idxNum,
        name: phaseTxt,
        lineStyle: { color: CHART_THEME.purple, width: 1.15, type: "dashed" },
        label: {
          show: true,
          position: i % 2 === 0 ? "insideEndTop" : "insideMiddleTop",
          color: CHART_THEME.purple,
          fontSize: 10,
          backgroundColor: CHART_THEME.labelBg,
          borderColor: CHART_THEME.labelBorder,
          borderWidth: 1,
          padding: [1, 4],
          borderRadius: 2,
          formatter: phaseTxt,
        },
      });
    });
  }

  if (state.showMarketEvents && chartGran === "day" && Array.isArray(state.marketEvents) && state.marketEvents.length) {
    const evLines = buildEventMarkLines(points, state.marketEvents);
    evLines.forEach((ml) => markLineData.push(ml));
  }

  const mainSeries = [
    {
      name: "K线",
      type: "candlestick",
      data: ohlc,
      itemStyle: {
        color: up,
        color0: down,
        borderColor: up,
        borderColor0: down,
      },
    },
    {
      name: "_levels_guide",
      type: "line",
      data: levelsGuideData,
      showSymbol: false,
      symbol: "none",
      silent: true,
      lineStyle: { opacity: 0 },
      tooltip: { show: false },
      markArea: markAreaData.length ? { silent: true, data: markAreaData } : undefined,
      markLine: markLineData.length
        ? {
            symbol: ["none", "none"],
            silent: true,
            data: markLineData,
          }
        : undefined,
    },
  ];

  if (state.showMaBasic) {
    mainSeries.push(
      {
        name: "MA5",
        type: "line",
        data: padNulls(maSeries.ma5),
        showSymbol: false,
        smooth: true,
        lineStyle: { width: 1.4, color: CHART_THEME.ma5 },
      },
      {
        name: "MA20",
        type: "line",
        data: padNulls(maSeries.ma20),
        showSymbol: false,
        smooth: true,
        lineStyle: { width: 1.5, color: CHART_THEME.ma20 },
      }
    );
  }

  if (state.showMaExtra) {
    mainSeries.push(
      {
        name: "MA10",
        type: "line",
        data: padNulls(maSeries.ma10),
        showSymbol: false,
        smooth: true,
        lineStyle: { width: 1.25, color: CHART_THEME.ma10 },
      },
      {
        name: "MA60",
        type: "line",
        data: padNulls(maSeries.ma60),
        showSymbol: false,
        smooth: true,
        lineStyle: { width: 1.25, color: CHART_THEME.ma60 },
      }
    );
  }

  if (state.showBoll && bollSeries.upper) {
    mainSeries.push(
      {
        name: "BOLL上",
        type: "line",
        data: padNulls(bollSeries.upper),
        showSymbol: false,
        lineStyle: { width: 1.1, type: "dotted", color: CHART_THEME.bollUpper },
      },
      {
        name: "BOLL中",
        type: "line",
        data: padNulls(bollSeries.mid),
        showSymbol: false,
        lineStyle: { width: 1.1, type: "dotted", color: CHART_THEME.bollMid },
      },
      {
        name: "BOLL下",
        type: "line",
        data: padNulls(bollSeries.lower),
        showSymbol: false,
        lineStyle: { width: 1.1, type: "dotted", color: CHART_THEME.bollLower },
      }
    );
  }

  const coneByIdx = {};
  const lastClose = Number(points[points.length - 1].close);
  const spotRef = Number(detail.current_price || lastClose || 0);
  if (showConeActive) {
    const anchorIdx = points.length - 1;

    const p10Base = new Array(totalLen).fill(null);
    const p90Band = new Array(totalLen).fill(null);
    const p25Base = new Array(totalLen).fill(null);
    const p75Band = new Array(totalLen).fill(null);
    const p50Line = new Array(totalLen).fill(null);

    p10Base[anchorIdx] = lastClose;
    p90Band[anchorIdx] = 0;
    p25Base[anchorIdx] = lastClose;
    p75Band[anchorIdx] = 0;
    p50Line[anchorIdx] = lastClose;

    cone.days.forEach((d, idx) => {
      const targetIdx = points.length + idx;
      coneByIdx[targetIdx] = d;
      p10Base[targetIdx] = d.p10;
      p90Band[targetIdx] = Number((d.p90 - d.p10).toFixed(2));
      p25Base[targetIdx] = d.p25;
      p75Band[targetIdx] = Number((d.p75 - d.p25).toFixed(2));
      p50Line[targetIdx] = d.p50;
    });

    mainSeries.push(
      {
        name: "_cone90_base",
        type: "line",
        stack: "cone90",
        data: p10Base,
        showSymbol: false,
        silent: true,
        lineStyle: { opacity: 0 },
        tooltip: { show: false },
      },
      {
        name: "P10-P90概率带",
        type: "line",
        stack: "cone90",
        data: p90Band,
        showSymbol: false,
        silent: true,
        lineStyle: { opacity: 0 },
        areaStyle: { color: CHART_THEME.coneOuter },
      },
      {
        name: "_cone75_base",
        type: "line",
        stack: "cone75",
        data: p25Base,
        showSymbol: false,
        silent: true,
        lineStyle: { opacity: 0 },
        tooltip: { show: false },
      },
      {
        name: "P25-P75概率带",
        type: "line",
        stack: "cone75",
        data: p75Band,
        showSymbol: false,
        silent: true,
        lineStyle: { opacity: 0 },
        areaStyle: { color: CHART_THEME.coneInner },
      },
      {
        name: "P50中位路径",
        type: "line",
        data: p50Line,
        showSymbol: false,
        lineStyle: { color: CHART_THEME.coneMid, width: 1.6, type: "dashed" },
      }
    );
  }

  const mainZoom = [{ type: "inside", xAxisIndex: 0, start: startPct, end: 100 }];
  if (!subPlotActive) {
    mainZoom.push({
      type: "slider",
      xAxisIndex: 0,
      bottom: 6,
      height: 15,
      start: startPct,
      end: 100,
      backgroundColor: CHART_THEME.zoomBg,
      borderColor: CHART_THEME.zoomBorder,
      fillerColor: CHART_THEME.zoomFiller,
      handleStyle: { color: CHART_THEME.zoomHandle },
      textStyle: { color: CHART_THEME.textMuted, fontSize: 10 },
    });
  }

  mainChart.setOption(
    {
      animation: false,
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        showContent: false,
        axisPointer: {
          type: "cross",
          snap: true,
          lineStyle: { color: CHART_THEME.pointerLine, width: 1, type: "dashed" },
          crossStyle: { color: CHART_THEME.pointerLine, width: 1, type: "dashed" },
          label: {
            backgroundColor: CHART_THEME.pointerLabelBg,
            color: CHART_THEME.pointerLabelText,
            fontSize: 10.5,
            borderRadius: 3,
          },
        },
      },
      axisPointer: {
        link: [{ xAxisIndex: "all" }],
      },
      grid: {
        left: 14,
        right: 62,
        top: 14,
        bottom: subPlotActive ? 10 : 48,
      },
      xAxis: {
        type: "category",
        data: dates,
        boundaryGap: true,
        axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
        axisTick: { show: !subPlotActive },
        axisLabel: {
          show: !subPlotActive,
          color: CHART_THEME.textMuted,
          fontSize: 10.5,
        },
      },
      yAxis: {
        type: "value",
        position: "right",
        scale: true,
        splitLine: { lineStyle: { color: CHART_THEME.gridLine, type: "dashed" } },
        axisLabel: {
          color: CHART_THEME.textSecondary,
          fontSize: 10.5,
          formatter: (v) => `¥${Number(v).toFixed(0)}`,
        },
      },
      dataZoom: mainZoom,
      series: mainSeries,
    },
    true
  );

  if (subPlotActive) {
    const macdHist = padNulls(macdSeries.hist).map((v) =>
      v === null || v === undefined
        ? null
        : {
            value: v,
            itemStyle: { color: Number(v) >= 0 ? up : down },
          }
    );

    const isRsi = state.subTab === "rsi";
    const subYAxis = isRsi
      ? {
          type: "value",
          position: "right",
          min: 0,
          max: 100,
          interval: 35,
          splitLine: { lineStyle: { color: CHART_THEME.gridLine, type: "dashed" } },
          axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10 },
        }
      : {
          type: "value",
          position: "right",
          scale: true,
          splitNumber: 2,
          splitLine: { lineStyle: { color: CHART_THEME.gridLine, type: "dashed" } },
          axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10 },
        };

    const subSeries = isRsi
      ? [
          {
            name: "RSI14",
            type: "line",
            data: padNulls(rsiSeries),
            showSymbol: false,
            lineStyle: { width: 1.4, color: CHART_THEME.purple },
            markLine: {
              symbol: ["none", "none"],
              silent: true,
              data: [
                {
                  yAxis: 73,
                  lineStyle: { color: CHART_THEME.red, width: 1, type: "dashed" },
                  label: {
                    color: CHART_THEME.red,
                    fontSize: 10,
                    position: "insideEndTop",
                    backgroundColor: CHART_THEME.labelBg,
                    padding: [0, 4],
                    formatter: "73超买",
                  },
                },
                {
                  yAxis: 30,
                  lineStyle: { color: CHART_THEME.green, width: 1, type: "dashed" },
                  label: {
                    color: CHART_THEME.green,
                    fontSize: 10,
                    position: "insideEndBottom",
                    backgroundColor: CHART_THEME.labelBg,
                    padding: [0, 4],
                    formatter: "30超卖",
                  },
                },
              ],
            },
          },
        ]
      : [
          {
            name: "MACD柱",
            type: "bar",
            data: macdHist,
            barMaxWidth: 10,
          },
          {
            name: "DIF",
            type: "line",
            data: padNulls(macdSeries.dif),
            showSymbol: false,
            lineStyle: { width: 1.25, color: CHART_THEME.ma5 },
          },
          {
            name: "DEA",
            type: "line",
            data: padNulls(macdSeries.dea),
            showSymbol: false,
            lineStyle: { width: 1.25, color: CHART_THEME.ma20 },
          },
        ];

    subChart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        tooltip: {
          trigger: "axis",
          showContent: false,
          axisPointer: {
            type: "cross",
            snap: true,
            lineStyle: { color: CHART_THEME.pointerLine, width: 1, type: "dashed" },
            crossStyle: { color: CHART_THEME.pointerLine, width: 1, type: "dashed" },
            label: {
              backgroundColor: CHART_THEME.pointerLabelBg,
              color: CHART_THEME.pointerLabelText,
              fontSize: 10,
              borderRadius: 3,
            },
          },
        },
        axisPointer: {
          link: [{ xAxisIndex: "all" }],
        },
        grid: {
          left: 14,
          right: 62,
          top: 10,
          bottom: 46,
        },
        xAxis: {
          type: "category",
          data: dates,
          axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
          axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
        },
        yAxis: subYAxis,
        dataZoom: [
          { type: "inside", xAxisIndex: 0, start: startPct, end: 100 },
          {
            type: "slider",
            xAxisIndex: 0,
            bottom: 6,
            height: 14,
            start: startPct,
            end: 100,
            backgroundColor: CHART_THEME.zoomBg,
            borderColor: CHART_THEME.zoomBorder,
            fillerColor: CHART_THEME.zoomFiller,
            handleStyle: { color: CHART_THEME.zoomHandle },
            textStyle: { color: CHART_THEME.textMuted, fontSize: 10 },
          },
        ],
        series: subSeries,
      },
      true
    );

    if (typeof window.echarts !== "undefined") {
      mainChart.group = "cs2_main_sub";
      subChart.group = "cs2_main_sub";
      window.echarts.connect("cs2_main_sub");
    }
  } else {
    subChart.clear();
    if (typeof window.echarts !== "undefined" && typeof window.echarts.disconnect === "function") {
      try {
        window.echarts.disconnect("cs2_main_sub");
      } catch (_err) {
        // 忽略未连接时的断开异常
      }
    }
  }

  state.chartCtx = {
    detail,
    points,
    dates,
    chartGran,
    maSeries,
    bollSeries,
    macdSeries,
    rsiSeries,
    coneByIdx,
    spotRef,
    totalLen,
  };

  const onAxisMove = (ev) => {
    const axisInfo = ev && ev.axesInfo && ev.axesInfo[0];
    if (axisInfo && axisInfo.value !== undefined && axisInfo.value !== null) {
      updateChartHud(Number(axisInfo.value));
    }
  };
  const onAxisLeave = () => updateChartHud(null);

  mainChart.off("updateAxisPointer");
  mainChart.on("updateAxisPointer", onAxisMove);
  mainChart.off("globalout");
  mainChart.on("globalout", onAxisLeave);

  subChart.off("updateAxisPointer");
  subChart.on("updateAxisPointer", onAxisMove);
  subChart.off("globalout");
  subChart.on("globalout", onAxisLeave);

  updateChartHud(null);
  applySubTabLayout();
  window.requestAnimationFrame(() => {
    safeResizeChart("main");
    safeResizeChart("sub");
  });
}

export async function loadItemSnapshots(itemId) {
  const badgeEl = $("supply-demand-badge");
  const hintEl = $("supply-demand-hint");
  const chartDom = $("chart-supply-demand");
  if (!badgeEl || !hintEl || !chartDom) return;

  try {
    const data = await apiFetch(`/api/item/${itemId}/snapshots?limit=60`);
    if (state.selectedItemId !== itemId) return;
    state.lastSnapshotsData = data;
    renderSupplyDemandPanel(data);
  } catch (_err) {
    if (state.selectedItemId !== itemId) return;
    const fallback = {
      count: 0,
      hint: "暂未获取到盘口快照序列，可点击「刷新行情」或开启后台定时巡检采集。",
      snapshots: [],
    };
    state.lastSnapshotsData = fallback;
    renderSupplyDemandPanel(fallback);
  }
}

export function renderSupplyDemandPanel(data) {
  const badgeEl = $("supply-demand-badge");
  const dynEl = $("supply-demand-dynamics");
  const hintEl = $("supply-demand-hint");
  const chartDom = $("chart-supply-demand");
  if (!badgeEl || !hintEl || !chartDom) return;

  const snapshots = Array.isArray(data && data.snapshots) ? data.snapshots : [];
  const count = Number((data && data.count) !== undefined ? data.count : snapshots.length);
  badgeEl.textContent = `${count} 条快照`;
  if (state.subTab === "supply") {
    updateChartHud(null);
  }

  if (dynEl) {
    const dyn = (data && data.dynamics) || (state.currentDetail && state.currentDetail.snapshot_dynamics) || null;
    const cb = (state.currentDetail && state.currentDetail.chip_behavior) || null;
    const parts = [];
    if (dyn) {
      const fmtWin = (label, w) => {
        if (!w || !w.available) return null;
        const sc = w.sell_cnt_pct !== null && w.sell_cnt_pct !== undefined ? `${w.sell_cnt_pct >= 0 ? "+" : ""}${w.sell_cnt_pct}%` : "--";
        const bc = w.bid_cnt_pct !== null && w.bid_cnt_pct !== undefined ? `${w.bid_cnt_pct >= 0 ? "+" : ""}${w.bid_cnt_pct}%` : "--";
        return `${label} 售${sc}/求${bc}`;
      };
      const wTxt = [fmtWin("短窗", dyn.short_6h), fmtWin("24h", dyn.day_24h), fmtWin("7d", dyn.swing_7d)]
        .filter(Boolean)
        .join(" ｜ ");
      if (wTxt) parts.push(wTxt);
      if (dyn.cross_platform_dump) parts.push("跨平台增供");
      if (dyn.bid_rebounding) parts.push("求购止跌回流");
      if (dyn.bid_price_resilient) parts.push("买一价抗跌");
    }
    if (cb && cb.available) {
      parts.push(`承接：${cb.support_absorption_label || "--"}（${cb.confirmation_label || ""}）`);
    }
    if (parts.length) {
      dynEl.textContent = parts.join(" · ");
      dynEl.classList.remove("hidden");
    } else {
      dynEl.classList.add("hidden");
      dynEl.textContent = "";
    }
  }

  if (count <= 1 || snapshots.length <= 1) {
    chartDom.classList.add("hidden");
    hintEl.classList.remove("hidden");
    hintEl.textContent =
      (data && data.hint) ||
      "当前盘口快照不足 2 条，开启后台定时巡检或多次刷新行情后即可绘制「悠悠在售量 vs 求购量」双轴筹码供需趋势。";
    if (state.charts.supply) {
      state.charts.supply.clear();
    }
    return;
  }

  hintEl.classList.add("hidden");
  chartDom.classList.remove("hidden");

  const chart = ensureChart("supply", "chart-supply-demand");
  if (!chart) return;

  const xLabels = snapshots.map((s) => fmtTs(s.captured_at));
  const sellCnts = snapshots.map((s) =>
    s.youpin_sell_cnt !== null && s.youpin_sell_cnt !== undefined ? Number(s.youpin_sell_cnt) : null
  );
  const bidCnts = snapshots.map((s) =>
    s.youpin_bid_cnt !== null && s.youpin_bid_cnt !== undefined ? Number(s.youpin_bid_cnt) : null
  );

  chart.setOption(
    {
      animation: false,
      backgroundColor: "transparent",
      legend: {
        top: 0,
        right: 12,
        itemWidth: 12,
        itemHeight: 8,
        textStyle: { color: CHART_THEME.textSecondary, fontSize: 10.5 },
        data: ["悠悠在售量", "悠悠求购量"],
      },
      tooltip: {
        trigger: "axis",
        backgroundColor: CHART_THEME.tooltipBg,
        borderColor: CHART_THEME.tooltipBorder,
        textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
      },
      grid: { left: 48, right: 48, top: 22, bottom: 20 },
      xAxis: {
        type: "category",
        data: xLabels,
        axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
        axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
      },
      yAxis: [
        {
          type: "value",
          name: "在售量",
          nameTextStyle: { color: CHART_THEME.accent, fontSize: 10 },
          scale: true,
          splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
          axisLabel: { color: CHART_THEME.accent, fontSize: 10 },
        },
        {
          type: "value",
          name: "求购量",
          nameTextStyle: { color: CHART_THEME.amber, fontSize: 10 },
          scale: true,
          splitLine: { show: false },
          axisLabel: { color: CHART_THEME.amber, fontSize: 10 },
        },
      ],
      series: [
        {
          name: "悠悠在售量",
          type: "line",
          yAxisIndex: 0,
          data: sellCnts,
          smooth: true,
          showSymbol: snapshots.length <= 12,
          lineStyle: { color: CHART_THEME.accent, width: 1.8 },
          itemStyle: { color: CHART_THEME.accent },
          areaStyle: { color: CHART_THEME.accentSoft },
        },
        {
          name: "悠悠求购量",
          type: "line",
          yAxisIndex: 1,
          data: bidCnts,
          smooth: true,
          showSymbol: snapshots.length <= 12,
          lineStyle: { color: CHART_THEME.amber, width: 1.8 },
          itemStyle: { color: CHART_THEME.amber },
        },
      ],
    },
    true
  );
  safeResizeChart("supply");
}

export function renderChipBehaviorCard(detail) {
  const badgeEl = $("chip-card-badge");
  const exitEl = $("chip-m-exit");
  const absEl = $("chip-m-abs");
  const posEl = $("chip-m-pos");
  const verdictEl = $("chip-card-verdict");
  const evListEl = $("chip-card-evidence");
  if (!badgeEl || !exitEl || !absEl || !posEl || !verdictEl || !evListEl) return;

  const cb = detail && detail.chip_behavior ? detail.chip_behavior : null;
  if (!cb || !cb.available) {
    badgeEl.className = "chip-badge hidden";
    badgeEl.textContent = "--";
    exitEl.textContent = "--";
    exitEl.className = "mono";
    absEl.textContent = "--";
    posEl.textContent = "--";
    verdictEl.textContent = (cb && cb.one_line_verdict) || "日K或盘口样本不足，暂无法定性筹码博弈状态。";
    evListEl.innerHTML = "";
    return;
  }

  badgeEl.textContent = `${cb.behavior_label || "--"} · ${cb.confidence ?? 0}%`;
  badgeEl.className = `chip-badge chip-${cb.behavior_code || "accumulating"}`;

  const exitLvl = cb.maker_exit_feasibility || "low";
  exitEl.textContent = cb.maker_exit_label || "低";
  exitEl.className = `mono chip-exit-${exitLvl}`;

  absEl.textContent = cb.support_absorption_label || "--";
  const anc = cb.historical_anchor || {};
  const wg = anc.wave_gain_pct !== null && anc.wave_gain_pct !== undefined ? `+${fmtNum(anc.wave_gain_pct, 1)}%` : "--";
  const p1y = anc.pos_1y_pct !== null && anc.pos_1y_pct !== undefined ? `${fmtNum(anc.pos_1y_pct, 0)}%` : "--";
  posEl.textContent = `${wg} / ${p1y}`;

  verdictEl.textContent = cb.one_line_verdict || "--";
  const evs = Array.isArray(cb.evidence) ? cb.evidence : [];
  evListEl.innerHTML = evs.map((line) => `<li>${escapeHtml(line)}</li>`).join("");
}

export function renderRightPanel(detail) {
  renderChipBehaviorCard(detail);
  const factors = detail.factors || {};
  const finalScores = factors.final_scores || factors.raw_scores || {};
  $("qlib-composite-badge").textContent = `综合 ${fmtNum(factors.qlib_composite, 1)}`;

  const radarChart = ensureChart("radar", "chart-radar");
  if (radarChart) {
    const vals = [
      Number(finalScores.alpha_momentum || 0),
      Number(finalScores.squeeze_breakout || 0),
      Number(finalScores.value_position || 0),
      Number(finalScores.micro_liquidity || 0),
      Number(finalScores.cross_discount || 0),
    ];
    radarChart.setOption({
      animation: false,
      tooltip: {
        backgroundColor: CHART_THEME.tooltipBg,
        borderColor: CHART_THEME.tooltipBorder,
        textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
      },
      radar: {
        radius: "63%",
        indicator: [
          { name: "超额动量", max: 100 },
          { name: "布林收口", max: 100 },
          { name: "估值低位", max: 100 },
          { name: "盘口深度", max: 100 },
          { name: "跨平台折价", max: 100 },
        ],
        axisName: { color: CHART_THEME.textSecondary, fontSize: 11 },
        splitLine: { lineStyle: { color: CHART_THEME.radarSplitLine } },
        axisLine: { lineStyle: { color: CHART_THEME.radarSplitLine } },
        splitArea: { areaStyle: { color: CHART_THEME.radarSplitAreas } },
      },
      series: [
        {
          type: "radar",
          data: [
            {
              value: vals,
              name: "Qlib 五因子评分",
              lineStyle: { color: CHART_THEME.accent, width: 2 },
              itemStyle: { color: CHART_THEME.accent },
              areaStyle: { color: "rgba(37, 99, 235, 0.16)" },
            },
          ],
        },
      ],
    });
  }

  const veto = detail.risk_veto || {};
  const croPill = $("cro-status-pill");
  const vetoBox = $("cro-veto-box");
  const vetoVerdict = $("cro-veto-verdict");
  const vetoRules = $("cro-veto-rules");

  if (veto.triggered) {
    croPill.textContent = "CRO 一票否决";
    croPill.classList.add("vetoed");
  } else {
    croPill.textContent = "风控通过";
    croPill.classList.remove("vetoed");
  }

  const rulesHit = veto.rules_hit || [];
  const warnings = veto.warnings || [];
  if (veto.triggered || warnings.length > 0) {
    vetoBox.classList.remove("hidden");
    vetoVerdict.textContent = veto.verdict || "触发风控关注";
    const rows = [
      ...rulesHit.map((r) => `<li><strong>${escapeHtml(r.title)}</strong>：${escapeHtml(r.detail)}</li>`),
      ...warnings.map((w) => `<li>${escapeHtml(w)}</li>`),
    ];
    vetoRules.innerHTML = rows.join("");
  } else {
    vetoBox.classList.add("hidden");
  }

  const debate = detail.debate || {};
  $("debate-bull-list").innerHTML = (debate.bull_case || []).map((t) => `<li>${escapeHtml(t)}</li>`).join("");
  $("debate-bear-list").innerHTML = (debate.bear_case || []).map((t) => `<li>${escapeHtml(t)}</li>`).join("");

  const delta = detail.snapshot_delta || {};
  const deltaParts = [];
  if (delta.delta_youpin_sell_cnt !== null && delta.delta_youpin_sell_cnt !== undefined) {
    const sign = delta.delta_youpin_sell_cnt > 0 ? "+" : "";
    deltaParts.push(`悠悠在售 ${sign}${delta.delta_youpin_sell_cnt}`);
  }
  if (delta.delta_youpin_bid_cnt !== null && delta.delta_youpin_bid_cnt !== undefined) {
    const sign = delta.delta_youpin_bid_cnt > 0 ? "+" : "";
    deltaParts.push(`求购 ${sign}${delta.delta_youpin_bid_cnt}`);
  }
  $("snapshot-delta-text").textContent = deltaParts.length
    ? `${delta.window_hours || 0}H变动: ${deltaParts.join(" · ")}`
    : "暂无增量对比";

  const platNames = {
    YOUPIN: "悠悠有品",
    BUFF: "网易BUFF",
    C5: "C5GAME",
    IGXE: "IGXE",
    STEAM: "Steam",
  };
  const platforms = detail.platforms || [];
  const tbody = $("platforms-tbody");
  if (!platforms.length) {
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;color:#65748e;">暂无盘口快照</td></tr>';
  } else {
    tbody.innerHTML = platforms
      .map((p) => {
        const pName = platNames[p.platform] || p.platform;
        const sellStr = p.sellPrice !== null && p.sellPrice !== undefined ? fmtPrice(p.sellPrice) : "--";
        const sellCnt = p.sellCount !== null && p.sellCount !== undefined ? String(p.sellCount) : "--";
        let bidCell = "--";
        let spreadCell = "--";
        if (p.bidAnomalous) {
          bidCell = `<span class="anomalous-badge" title="原始求购 ¥${fmtNum(
            p.biddingPrice,
            2
          )} 高于在售价，已严格过滤">异常已过滤</span>`;
          spreadCell = '<span class="anomalous-badge">异常已过滤</span>';
        } else {
          if (p.effectiveBidPrice !== null && p.effectiveBidPrice !== undefined) {
            bidCell = `${fmtPrice(p.effectiveBidPrice)} <span style="color:#65748e;">(×${p.biddingCount ?? 0})</span>`;
          }
          if (p.spreadPct !== null && p.spreadPct !== undefined) {
            spreadCell = `${fmtNum(p.spreadPct, 2)}%`;
          }
        }
        return `
          <tr>
            <td>${escapeHtml(pName)}</td>
            <td>${sellStr}</td>
            <td>${sellCnt}</td>
            <td>${bidCell}</td>
            <td>${spreadCell}</td>
          </tr>
        `;
      })
      .join("");
  }

  const avg7d = detail.avg_7d || {};
  const avgParts = [];
  if (Array.isArray(avg7d.dataList)) {
    avg7d.dataList.forEach((row) => {
      if (row && row.avgPrice) {
        avgParts.push(`${platNames[row.platform] || row.platform || "全网"} 7日均价 ¥${fmtNum(row.avgPrice, 2)}`);
      }
    });
  } else {
    Object.entries(avg7d).forEach(([k, v]) => {
      if (k.startsWith("_")) return;
      if (v !== null && v !== undefined && !Number.isNaN(Number(v)) && Number(v) > 0) {
        avgParts.push(`${platNames[k.toUpperCase()] || k} ¥${fmtNum(v, 2)}`);
      }
    });
  }
  $("avg7d-strip").textContent = avgParts.length ? `7日均价：${avgParts.join(" ｜ ")}` : "暂无 7 日均价记录";
}

export function clearRightPanel() {
  $("qlib-composite-badge").textContent = "综合 --";
  const radarChart = ensureChart("radar", "chart-radar");
  radarChart && radarChart.clear();

  const croPill = $("cro-status-pill");
  croPill.textContent = "--";
  croPill.classList.remove("vetoed");
  $("cro-veto-box").classList.add("hidden");
  $("cro-veto-verdict").textContent = "--";
  $("cro-veto-rules").innerHTML = "";

  $("debate-bull-list").innerHTML = "";
  $("debate-bear-list").innerHTML = "";
  $("snapshot-delta-text").textContent = "--";
  $("platforms-tbody").innerHTML =
    '<tr><td colspan="5" style="text-align:center;color:#64748b;">暂无盘口快照</td></tr>';
  $("avg7d-strip").textContent = "暂无 7 日均价记录";
}

export function renderEmptyCenter() {
  $("item-hero").style.setProperty("--rarity-color", CHART_THEME.axisLine);
  const heroImg = $("hero-skin-img");
  if (heroImg) {
    heroImg.dataset.fallbackApplied = "";
    heroImg.src = SKIN_PLACEHOLDER_SVG;
  }
  $("hero-label").textContent = "当前池子暂无饰品";
  $("hero-style").textContent = "";
  $("hero-style").classList.add("hidden");
  $("hero-rarity-badge")?.classList.add("hidden");
  $("hero-container-badge")?.classList.add("hidden");
  $("hero-phase-badge")?.classList.add("hidden");
  $("hero-chip-badge")?.classList.add("hidden");
  $("hero-source").textContent = "--";
  $("hero-source").title = "";
  $("hero-mhn").textContent = "--";
  $("hero-group").textContent = "可通过「更多 -> 批量粘贴导入」添加条目";
  if ($("hero-platform-links")) $("hero-platform-links").innerHTML = "";
  if ($("btn-open-position")) $("btn-open-position").disabled = true;
  if ($("btn-ai-analyze")) $("btn-ai-analyze").disabled = true;
  if ($("btn-ai-run-card")) $("btn-ai-run-card").disabled = true;
  $("btn-hero-close-trade")?.classList.add("hidden");

  $("hero-spot").textContent = "--";
  $("hero-score").textContent = "--";
  const sigEl = $("hero-signal");
  sigEl.textContent = "--";
  sigEl.title = "";
  sigEl.className = "signal-pill";

  $("dim-market").textContent = "--/20";
  $("dim-kline").textContent = "--/35";
  $("dim-liq").textContent = "--/25";
  $("dim-rr").textContent = "--/20";
  ["dim-bar-market", "dim-bar-kline", "dim-bar-liq", "dim-bar-rr"].forEach((id) => {
    if ($(id)) $(id).style.width = "0%";
  });
  if ($("chip-card-badge")) $("chip-card-badge").className = "chip-badge hidden";
  if ($("chip-m-exit")) {
    $("chip-m-exit").textContent = "--";
    $("chip-m-exit").className = "mono";
  }
  if ($("chip-m-abs")) $("chip-m-abs").textContent = "--";
  if ($("chip-m-pos")) $("chip-m-pos").textContent = "--";
  if ($("chip-card-verdict")) $("chip-card-verdict").textContent = "请选择左侧饰品查看筹码博弈诊断";
  if ($("chip-card-evidence")) $("chip-card-evidence").innerHTML = "";

  $("lvl-buy-zone").textContent = "--";
  $("lvl-breakout").textContent = "--";
  $("lvl-t1").textContent = "--";
  $("lvl-t2").textContent = "--";
  $("lvl-sl").textContent = "--";
  $("lvl-rr").textContent = "--";

  $("hero-holding-banner").classList.add("hidden");
  if ($("hero-holding-banner")) $("hero-holding-banner").dataset.itemId = "";
  $("hb-cost").textContent = "--";
  $("hb-breakeven").textContent = "--";
  $("hb-pnl").textContent = "--";
  $("hb-pnl").className = "mono";
  $("hb-lock").textContent = "--";
  if ($("hb-sell-plan")) {
    $("hb-sell-plan").textContent = "--";
    $("hb-sell-plan").className = "mono";
  }
  $("hb-advice").textContent = "--";
  $("hb-advice").classList.remove("is-expanded");
  $("hb-advice").title = "";
  if ($("btn-hb-advice-toggle")) {
    $("btn-hb-advice-toggle").classList.add("hidden");
    $("btn-hb-advice-toggle").textContent = "展开";
  }
  if ($("hero-lots-details")) $("hero-lots-details").open = false;
  $("hero-lots-wrap")?.classList.add("hidden");

  $("kpi-t7-prob").textContent = "Day+7净盈: --";
  $("kpi-t1-prob").textContent = "触T1: --";
  $("kpi-bt-stats").textContent = "T+7胜率: --";

  state.chartCtx = null;
  state.lastSnapshotsData = null;
  const mainChart = ensureChart("main", "chart-main");
  const subChart = ensureChart("sub", "chart-sub");
  mainChart && mainChart.clear();
  subChart && subChart.clear();
  updateChartHud(null);
  applySubTabLayout();
  renderSupplyDemandPanel({
    count: 0,
    hint: "请选择一款饰品后查看悠悠在售量与求购量趋势。",
    snapshots: [],
  });
  clearRightPanel();
}
