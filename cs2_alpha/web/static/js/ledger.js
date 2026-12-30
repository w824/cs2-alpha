/**
 * CS2 Alpha Half-Kelly 仓位计算器、平仓结算与复盘账本模块
 */

import { CHART_THEME, state } from "./state.js";
import {
  $,
  closeModal,
  ensureChart,
  escapeHtml,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtTs,
  openModal,
  safeResizeChart,
} from "./utils.js";
import { apiFetch, showToast } from "./api.js";

export function openPositionModal() {
  if (!state.currentDetail || !state.currentDetail.id) {
    showToast("请先选择一款饰品。", "warn");
    return;
  }
  $("pos-item-caption").textContent = `${state.currentDetail.label_cn} (${state.currentDetail.market_hash_name})`;
  $("pos-error-msg").classList.add("hidden");
  openModal("modal-position");
  handleCalculatePosition();
}

export async function handleCalculatePosition() {
  if (!state.currentDetail || !state.currentDetail.id) return;
  const errEl = $("pos-error-msg");
  errEl.classList.add("hidden");

  const budget = Number($("pos-budget").value);
  const maxRiskPct = Number($("pos-max-risk").value);
  if (!budget || budget <= 0) {
    errEl.textContent = "总可用预算必须大于 0。";
    errEl.classList.remove("hidden");
    return;
  }
  if (!maxRiskPct || maxRiskPct <= 0 || maxRiskPct > 100) {
    errEl.textContent = "单笔最大止损风险比例必须在 (0, 100] 区间内。";
    errEl.classList.remove("hidden");
    return;
  }

  try {
    const res = await apiFetch("/api/position-size", {
      method: "POST",
      body: {
        item_id: state.currentDetail.id,
        budget,
        max_risk_pct: maxRiskPct,
        horizon: state.horizon || "swing",
      },
    });
    $("pos-prob-odds").textContent = `${fmtNum(res.win_prob_pct, 1)}% / ${fmtNum(res.net_odds, 2)}`;
    $("pos-half-kelly").textContent = `${fmtNum(res.half_kelly_pct, 1)}% (全 ${fmtNum(res.kelly_fraction_pct, 1)}%)`;
    $("pos-qty").textContent = `${res.recommended_qty ?? 0} 件`;
    $("pos-amount").textContent = fmtPrice(res.recommended_amount);
    $("pos-t1-profit").textContent = fmtPrice(res.expected_t1_net_profit_cny);
    $("pos-t2-profit").textContent = fmtPrice(res.expected_t2_net_profit_cny);
    $("pos-worst-dd").textContent = fmtPrice(res.t7_worst_drawdown_cny);

    const tbody = $("pos-tranches-tbody");
    const tranches = res.tranches || [];
    if (!tranches.length) {
      tbody.innerHTML = '<tr><td colspan="4" style="text-align:center;color:#64748b;">当前条件下建议观望（0 件挂单）</td></tr>';
    } else {
      tbody.innerHTML = tranches
        .map(
          (t) => `
        <tr>
          <td>${escapeHtml(t.batch)}</td>
          <td>${fmtPrice(t.bid_price)}</td>
          <td>${escapeHtml(t.qty)} 件</td>
          <td>${fmtPrice(t.amount)}</td>
        </tr>`
        )
        .join("");
    }
    $("pos-note-box").textContent = res.note || "--";
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
}

export function updateCloseTradePreview() {
  const mode = ($("close-mode")?.value || "fifo").trim();
  const lotSel = $("close-lot-select");
  let cost = Number($("close-cost-price").value || 0);
  if (mode === "lot" && lotSel && lotSel.selectedOptions && lotSel.selectedOptions[0]) {
    const opt = lotSel.selectedOptions[0];
    const lotCost = Number(opt.dataset.cost || 0);
    if (lotCost > 0) cost = lotCost;
  }
  const fee = Number($("close-fee-rate").value || 0.02);
  const feeCap = Number((state.dashboard && state.dashboard.settings && state.dashboard.settings.fee_cap_cny) || 0);
  const sell = Number($("close-sell-price").value || 0);
  const qty = Number($("close-quantity").value || 0);
  const previewEl = $("close-preview");
  if (!previewEl) return;

  if (cost <= 0 || sell <= 0 || qty < 1) {
    previewEl.textContent = "请输入大于 0 的卖出单价与平仓数量。";
    return;
  }
  const rawFee = sell * fee;
  const effFeeCny = feeCap > 0 ? Math.min(rawFee, feeCap) : rawFee;
  const netUnit = sell - effFeeCny;
  const pnlUnit = netUnit - cost;
  const pnlTotal = pnlUnit * qty;
  const retPct = ((netUnit - cost) / cost) * 100;
  const cls = pnlTotal >= 0 ? "up" : "down";
  const capHint = feeCap > 0 && rawFee > feeCap ? `，已触发单件封顶 ¥${feeCap.toFixed(2)}` : "";
  const modeTxt = mode === "lot" ? "指定批次" : mode === "avg" ? "加权均价" : "FIFO先进先出";
  previewEl.innerHTML = `[${modeTxt}] 预估扣费净回收：<b>${fmtPrice(netUnit)}/件</b> ｜ 预估净盈亏：<b class="${cls}">${
    pnlTotal >= 0 ? "+" : ""
  }¥${pnlTotal.toFixed(2)} (${fmtPct(retPct)})</b>（按费率 ${(fee * 100).toFixed(2)}%${capHint}估算）`;
}

export function syncCloseLotSelection() {
  const mode = ($("close-mode")?.value || "fifo").trim();
  const lotWrap = $("close-lot-group");
  const lotSel = $("close-lot-select");
  const qtyInput = $("close-quantity");
  const maxHidden = $("close-max-qty");
  const totalMax = Number($("close-total-max-qty")?.value || 1);

  if (lotWrap) {
    lotWrap.classList.toggle("hidden", mode !== "lot");
  }
  if (mode === "lot" && lotSel && lotSel.selectedOptions && lotSel.selectedOptions[0]) {
    const opt = lotSel.selectedOptions[0];
    const lotRem = Math.max(1, Number(opt.dataset.rem || totalMax));
    if (maxHidden) maxHidden.value = String(lotRem);
    if (qtyInput) {
      qtyInput.max = String(lotRem);
      if (Number(qtyInput.value || 1) > lotRem) {
        qtyInput.value = String(lotRem);
      }
    }
  } else {
    if (maxHidden) maxHidden.value = String(totalMax);
    if (qtyInput) qtyInput.max = String(totalMax);
  }
  updateCloseTradePreview();
}

export function openCloseTradeModal(item) {
  if (!item || item.pool !== "holding") return;
  const h = item.holding || {};
  const qtyMax = Number(h.quantity || item.quantity || 1);
  const suggestedQty = Number(h.suggested_sell_qty || 0);
  const defaultSellQty = suggestedQty > 0 ? Math.min(qtyMax, suggestedQty) : qtyMax;
  const cost = Number(h.cost_price || item.cost_price || 0);
  const feeRate = Number((state.dashboard && state.dashboard.fee_rate) ?? 0.02);
  const lots = Array.isArray(h.lots) ? h.lots : [];

  $("close-item-id").value = String(item.id);
  $("close-max-qty").value = String(qtyMax);
  if ($("close-total-max-qty")) $("close-total-max-qty").value = String(qtyMax);
  $("close-cost-price").value = String(cost);
  $("close-fee-rate").value = String(feeRate);
  if ($("close-mode")) $("close-mode").value = "fifo";

  const lotSel = $("close-lot-select");
  if (lotSel) {
    lotSel.innerHTML = lots.length
      ? lots
          .map(
            (lt, idx) =>
              `<option value="${escapeHtml(lt.id || "")}" data-cost="${escapeHtml(lt.cost_price)}" data-rem="${escapeHtml(
                lt.remaining_qty
              )}">批次#${idx + 1} · ¥${fmtNum(lt.cost_price, 2)} · 剩${lt.remaining_qty}件 (${escapeHtml(
                lt.lock_status_text || ""
              )})</option>`
          )
          .join("")
      : '<option value="">单批次默认</option>';
  }
  $("close-lot-group")?.classList.add("hidden");

  const planHint = h.sell_plan_summary ? ` ｜ 建议：${h.sell_plan_summary}` : "";
  $("close-item-caption").textContent = `${item.label_cn} · 加权成本 ${fmtPrice(cost)} · 当前持仓 ${qtyMax} 件${planHint}`;
  $("close-sell-price").value = item.current_price ? Number(item.current_price).toFixed(2) : "";
  $("close-quantity").value = String(defaultSellQty);
  $("close-quantity").max = String(qtyMax);
  $("close-note").value = "";
  $("close-error-msg").classList.add("hidden");
  updateCloseTradePreview();
  openModal("modal-close-trade");
}

export async function handleConfirmCloseTrade({ onReloadDashboard } = {}) {
  const itemId = Number($("close-item-id").value);
  const maxQty = Number($("close-max-qty").value || 1);
  const sellPrice = Number($("close-sell-price").value);
  const qty = Number($("close-quantity").value);
  const note = $("close-note").value.trim();
  const mode = ($("close-mode")?.value || "fifo").trim();
  const lotIdRaw = $("close-lot-select")?.value;
  const errEl = $("close-error-msg");
  errEl.classList.add("hidden");

  if (!sellPrice || sellPrice <= 0) {
    errEl.textContent = "卖出单价必须大于 0。";
    errEl.classList.remove("hidden");
    return;
  }
  if (!Number.isInteger(qty) || qty < 1 || qty > maxQty) {
    errEl.textContent = `平仓数量必须为 1 ~ ${maxQty} 之间的整数。`;
    errEl.classList.remove("hidden");
    return;
  }

  const reqBody = {
    sell_price: sellPrice,
    quantity: qty,
    note,
    close_mode: mode,
  };
  if (mode === "lot" && lotIdRaw) {
    reqBody.lot_id = Number(lotIdRaw);
  }

  try {
    const res = await apiFetch(`/api/holdings/${itemId}/close`, {
      method: "POST",
      body: reqBody,
    });
    const sum = res.summary || {};
    const tr = res.trade || {};
    const totalPnl = sum.total_net_pnl !== undefined ? Number(sum.total_net_pnl) : Number(tr.net_pnl_total || 0);
    closeModal("modal-close-trade");
    showToast(
      `平仓结算成功！合计净盈亏 ${totalPnl >= 0 ? "+" : ""}¥${fmtNum(totalPnl, 2)}（共生成 ${
        sum.trades_count || 1
      } 笔账本记录）。`,
      "success",
      4500
    );
    if (Number(res.remaining_quantity || 0) === 0 && state.selectedItemId === itemId) {
      state.selectedItemId = null;
    }
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard(state.selectedItemId);
    }
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
}

export function openAddLotModal(item) {
  if (!item || item.pool !== "holding") return;
  if ($("lot-add-item-id")) $("lot-add-item-id").value = String(item.id);
  if ($("lot-add-caption")) {
    $("lot-add-caption").textContent = `为「${item.label_cn}」追加新买入批次（系统将自动计算加权成本并独立追踪该批 T+7 解锁时间）`;
  }
  if ($("lot-add-cost")) {
    $("lot-add-cost").value = item.current_price ? Number(item.current_price).toFixed(2) : "";
  }
  if ($("lot-add-qty")) $("lot-add-qty").value = "1";
  if ($("lot-add-purchased-at")) {
    const d = new Date();
    d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
    $("lot-add-purchased-at").value = d.toISOString().slice(0, 16);
  }
  if ($("lot-add-note")) $("lot-add-note").value = "";
  $("lot-add-error-msg")?.classList.add("hidden");
  openModal("modal-add-lot");
}

export async function handleConfirmAddLot({ onReloadDashboard } = {}) {
  const itemId = Number($("lot-add-item-id")?.value);
  const cost = Number($("lot-add-cost")?.value || 0);
  const qty = Number($("lot-add-qty")?.value || 1);
  const patStr = $("lot-add-purchased-at")?.value || "";
  const note = ($("lot-add-note")?.value || "").trim();
  const errEl = $("lot-add-error-msg");
  errEl?.classList.add("hidden");

  if (!cost || cost <= 0) {
    if (errEl) {
      errEl.textContent = "买入成本单价必须大于 0。";
      errEl.classList.remove("hidden");
    }
    return;
  }
  if (!Number.isInteger(qty) || qty < 1) {
    if (errEl) {
      errEl.textContent = "买入数量必须为 >= 1 的整数。";
      errEl.classList.remove("hidden");
    }
    return;
  }

  const body = { cost_price: cost, quantity: qty, note };
  if (patStr) {
    body.purchased_at = Math.floor(new Date(patStr).getTime() / 1000);
  }
  try {
    await apiFetch(`/api/holdings/${itemId}/lots`, { method: "POST", body });
    closeModal("modal-add-lot");
    showToast("已成功追加补仓批次并重算加权成本。", "success");
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard(itemId);
    }
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }
}

export async function openLedgerModal() {
  openModal("modal-ledger");
  try {
    const data = await apiFetch("/api/ledger");
    renderLedgerModal(data);
  } catch (err) {
    showToast(`加载复盘账本失败：${err.message}`, "error");
  }
}

export function renderLedgerModal(data) {
  const sum = (data && data.summary) || {};
  const pnl = Number(sum.realized_net_pnl || 0);
  const pnlEl = $("lg-total-pnl");
  if (pnlEl) {
    pnlEl.textContent = `${pnl >= 0 ? "+" : ""}¥${pnl.toFixed(2)}`;
    pnlEl.className = `mono ${pnl > 0 ? "up" : pnl < 0 ? "down" : ""}`;
  }
  $("lg-win-rate").textContent = `${fmtNum(sum.win_rate_pct, 1)}% (${sum.win_count ?? 0}胜/${sum.loss_count ?? 0}负 · 共${
    sum.total_trades ?? 0
  }笔)`;
  $("lg-profit-factor").textContent =
    sum.profit_factor === null || sum.profit_factor === undefined ? "∞ (零亏损)" : fmtNum(sum.profit_factor, 2);
  const annSuffix = sum.annualized ? " (年化)" : sum.sharpe_ratio !== null && sum.sharpe_ratio !== undefined ? " (单笔)" : "";
  $("lg-sharpe-sortino").textContent = `${
    sum.sharpe_ratio !== null && sum.sharpe_ratio !== undefined ? fmtNum(sum.sharpe_ratio, 2) : "--"
  } / ${sum.sortino_ratio !== null && sum.sortino_ratio !== undefined ? fmtNum(sum.sortino_ratio, 2) : "--"}${annSuffix}`;
  $("lg-max-dd").textContent = `${fmtPrice(sum.max_drawdown_cny)} (${fmtPct(sum.max_drawdown_pct)})`;

  const curve = (data && data.equity_curve) || [];
  const eqChart = ensureChart("ledgerEquity", "chart-ledger-equity");
  if (eqChart) {
    if (!curve.length) {
      eqChart.clear();
      eqChart.setOption({
        title: {
          text: "暂无平仓交易记录，持仓平仓结算后自动绘制累计净值曲线",
          left: "center",
          top: "center",
          textStyle: { color: CHART_THEME.textMuted, fontSize: 12 },
        },
      });
    } else {
      eqChart.setOption(
        {
          animation: false,
          backgroundColor: "transparent",
          tooltip: {
            trigger: "axis",
            backgroundColor: CHART_THEME.tooltipBg,
            borderColor: CHART_THEME.tooltipBorder,
            textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
            formatter: (params) => {
              const p = params && params[0];
              if (!p) return "";
              const pt = curve[p.dataIndex];
              return `${fmtTs(pt.closed_at, true)}<br/>${escapeHtml(pt.label_cn)}<br/>单笔净利: ¥${fmtNum(
                pt.net_pnl_total,
                2
              )}<br/><b>累计净盈亏: ¥${fmtNum(pt.cum_pnl, 2)}</b>`;
            },
          },
          grid: { left: 54, right: 18, top: 18, bottom: 24 },
          xAxis: {
            type: "category",
            data: curve.map((c) => fmtTs(c.closed_at)),
            axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
            axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
          },
          yAxis: {
            type: "value",
            scale: true,
            splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
            axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10, formatter: (v) => `¥${Number(v).toFixed(0)}` },
          },
          series: [
            {
              name: "累计净盈亏",
              type: "line",
              data: curve.map((c) => c.cum_pnl),
              smooth: true,
              lineStyle: { width: 2, color: CHART_THEME.accent },
              itemStyle: { color: CHART_THEME.accent },
              areaStyle: { color: CHART_THEME.accentSoft },
            },
          ],
        },
        true
      );
    }
    safeResizeChart("ledgerEquity");
  }

  const trades = (data && data.closed_trades) || [];
  const tradesTbody = $("ledger-trades-tbody");
  if (tradesTbody) {
    if (!trades.length) {
      tradesTbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:#64748b;">暂无平仓交易明细</td></tr>';
    } else {
      tradesTbody.innerHTML = trades
        .map((t) => {
          const pCls = Number(t.net_pnl_total || 0) >= 0 ? "up" : "down";
          return `
            <tr>
              <td>${fmtTs(t.closed_at, true)}</td>
              <td>${escapeHtml(t.label_cn)}</td>
              <td>${escapeHtml(t.quantity)}</td>
              <td>${fmtPrice(t.cost_price)}</td>
              <td>${fmtPrice(t.sell_price)}</td>
              <td>${fmtNum(t.hold_days, 1)}天</td>
              <td class="${pCls}">${Number(t.net_pnl_total) >= 0 ? "+" : ""}¥${fmtNum(t.net_pnl_total, 2)}</td>
              <td class="${pCls}">${fmtPct(t.net_return_pct)}</td>
              <td>${escapeHtml(t.note || "-")}</td>
            </tr>`;
        })
        .join("");
    }
  }

  const sigVal = (data && data.signal_validation) || {};
  const bzTouchCnt = sigVal.touched_buy_zone_count;
  const bzHint =
    bzTouchCnt !== null && bzTouchCnt !== undefined ? ` ｜ 7D回踩触低吸 ${bzTouchCnt} 条` : "";
  $("ledger-sig-summary").textContent = `总记录 ${sigVal.total_signals ?? 0} 条 ｜ 7D已回填 ${
    sigVal.evaluated_7d_count ?? 0
  } 条 ｜ 14D已回填 ${sigVal.evaluated_14d_count ?? 0} 条${bzHint}`;

  const tierStats = sigVal.stats_by_tier || {};
  const tierTbody = $("ledger-tier-stats-tbody");
  if (tierTbody) {
    const tierRows = Object.values(tierStats);
    if (!tierRows.length) {
      tierTbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:#64748b;">暂无信号分档统计</td></tr>';
    } else {
      tierTbody.innerHTML = tierRows
        .map(
          (st) => `
          <tr>
            <td><span class="signal-pill sig-${escapeHtml(st.tier)}">${escapeHtml(st.tier_label || st.tier)}</span></td>
            <td>${escapeHtml(st.count)}</td>
            <td>${escapeHtml(st.evaluated_7d_count)}</td>
            <td>${
              st.win_rate_7d_pct !== null && st.win_rate_7d_pct !== undefined
                ? `${fmtNum(st.win_rate_7d_pct, 1)}%`
                : "--"
            }</td>
            <td>${
              st.avg_ret_7d_pct !== null && st.avg_ret_7d_pct !== undefined ? fmtPct(st.avg_ret_7d_pct) : "--"
            }</td>
            <td>${escapeHtml(st.evaluated_14d_count)}</td>
            <td>${
              st.win_rate_14d_pct !== null && st.win_rate_14d_pct !== undefined
                ? `${fmtNum(st.win_rate_14d_pct, 1)}%`
                : "--"
            }</td>
            <td>${
              st.avg_ret_14d_pct !== null && st.avg_ret_14d_pct !== undefined ? fmtPct(st.avg_ret_14d_pct) : "--"
            }</td>
          </tr>`
        )
        .join("");
    }
  }

  const sigRecords = sigVal.records || [];
  const sigTbody = $("ledger-signals-tbody");
  if (sigTbody) {
    if (!sigRecords.length) {
      sigTbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:#64748b;">暂无历史信号记录</td></tr>';
    } else {
      sigTbody.innerHTML = sigRecords
        .slice(0, 60)
        .map((s) => {
          const r7Cls =
            s.ret_7d_net_pct !== null && s.ret_7d_net_pct !== undefined
              ? Number(s.ret_7d_net_pct) >= 0
                ? "up"
                : "down"
              : "";
          const r14Cls =
            s.ret_14d_net_pct !== null && s.ret_14d_net_pct !== undefined
              ? Number(s.ret_14d_net_pct) >= 0
                ? "up"
                : "down"
              : "";
          const sim7Note =
            s.sim_buy_zone_ret_7d_pct !== null && s.sim_buy_zone_ret_7d_pct !== undefined
              ? ` (低吸${fmtPct(s.sim_buy_zone_ret_7d_pct)})`
              : "";
          const sim14Note =
            s.sim_buy_zone_ret_14d_pct !== null && s.sim_buy_zone_ret_14d_pct !== undefined
              ? ` (低吸${fmtPct(s.sim_buy_zone_ret_14d_pct)})`
              : "";
          return `
            <tr>
              <td>${escapeHtml(s.signal_date)}</td>
              <td>${escapeHtml(s.label_cn)}</td>
              <td>${escapeHtml(s.horizon)}</td>
              <td><span class="signal-pill sig-${escapeHtml(s.signal_tier)}">${escapeHtml(s.signal_label)}</span></td>
              <td>${fmtNum(s.total_score, 1)}</td>
              <td>${fmtPrice(s.entry_price)}</td>
              <td class="${r7Cls}">${
            s.ret_7d_net_pct !== null && s.ret_7d_net_pct !== undefined ? `${fmtPct(s.ret_7d_net_pct)}${sim7Note}` : "待满7天"
          }</td>
              <td class="${r14Cls}">${
            s.ret_14d_net_pct !== null && s.ret_14d_net_pct !== undefined
              ? `${fmtPct(s.ret_14d_net_pct)}${sim14Note}`
              : "待满14天"
          }</td>
            </tr>`;
        })
        .join("");
    }
  }
}
