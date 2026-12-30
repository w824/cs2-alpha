/**
 * F2：组合级资金管理与相关性风控（Portfolio Guard）弹窗模块
 */

import { CHART_THEME, state } from "./state.js";
import { $, ensureChart, escapeHtml, fmtNum, fmtPct, fmtPrice, openModal, safeResizeChart } from "./utils.js";
import { apiFetch, showToast } from "./api.js";

export async function openPortfolioModal() {
  openModal("modal-portfolio");
  const initCap = Number(state.dashboard?.settings?.initial_capital || 0);
  const capInput = $("pf-total-capital");
  if (capInput && !capInput.value && initCap > 0) {
    capInput.value = String(initCap);
  }
  await loadPortfolioData();
}

export async function loadPortfolioData(customCapital = null) {
  const capRaw = customCapital !== null ? customCapital : $("pf-total-capital")?.value;
  const params = new URLSearchParams();
  if (state.horizon) params.set("horizon", state.horizon);
  if (capRaw !== undefined && capRaw !== null && String(capRaw).trim() !== "" && Number(capRaw) > 0) {
    params.set("total_capital", String(Number(capRaw)));
  }
  try {
    const data = await apiFetch(`/api/portfolio?${params.toString()}`);
    state.portfolioData = data;
    renderPortfolioModal(data);
  } catch (err) {
    showToast(`加载组合风控看板失败：${err.message}`, "error");
  }
}

export function renderPortfolioConcentrationChart(data) {
  const chart = ensureChart("portfolioConc", "chart-portfolio-conc");
  if (!chart || !data) return;
  const concs = data.concentrations || {};
  const dim = state.portfolioDim || "by_collection";
  const rows = (concs[dim] || []).slice(0, 10).reverse();

  if (!rows.length) {
    chart.clear();
    chart.setOption({
      title: {
        text: "暂无持仓集中度数据（持仓录入后自动统计）",
        left: "center",
        top: "center",
        textStyle: { color: CHART_THEME.textMuted, fontSize: 12 },
      },
    });
    safeResizeChart("portfolioConc");
    return;
  }

  chart.setOption(
    {
      animation: false,
      backgroundColor: "transparent",
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        backgroundColor: CHART_THEME.tooltipBg,
        borderColor: CHART_THEME.tooltipBorder,
        textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
        formatter: (params) => {
          const p = params && params[0];
          if (!p) return "";
          const r = rows[p.dataIndex];
          return `<b>${escapeHtml(r.name)}</b><br/>占总资金：${r.weight_pct}%（风控上限 ${r.limit_pct}%）<br/>持仓成本：¥${fmtNum(r.cost_cny, 2)}（${r.items_count} 款）`;
        },
      },
      grid: { left: 135, right: 26, top: 14, bottom: 24 },
      xAxis: {
        type: "value",
        axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
        splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
        axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10, formatter: (v) => `${v}%` },
      },
      yAxis: {
        type: "category",
        data: rows.map((r) => (r.name.length > 16 ? `${r.name.slice(0, 15)}…` : r.name)),
        axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
        axisLabel: { color: CHART_THEME.textPrimary, fontSize: 11 },
      },
      series: [
        {
          type: "bar",
          barMaxWidth: 20,
          data: rows.map((r) => ({
            value: r.weight_pct,
            itemStyle: {
              color: r.exceeded ? CHART_THEME.red : CHART_THEME.accent,
              borderRadius: [0, 4, 4, 0],
            },
          })),
        },
      ],
    },
    true
  );
  safeResizeChart("portfolioConc");
}

export function renderPortfolioModal(data) {
  if (!data) return;
  const estTag = data.capital_estimated ? " (估算)" : "";
  if ($("pf-kpi-capital")) $("pf-kpi-capital").textContent = `${fmtPrice(data.total_capital_cny)}${estTag}`;
  if ($("pf-kpi-occupied")) $("pf-kpi-occupied").textContent = `${fmtPrice(data.occupied_cost_cny)} (${fmtNum(data.utilization_pct, 1)}%)`;
  if ($("pf-kpi-cash")) $("pf-kpi-cash").textContent = fmtPrice(data.available_cash_cny);
  if ($("pf-kpi-var90")) $("pf-kpi-var90").textContent = `${fmtPct(data.portfolio_t7_var90_pct)} (${fmtPrice(data.portfolio_t7_var90_cny)})`;
  if ($("pf-kpi-corr")) {
    $("pf-kpi-corr").textContent =
      data.avg_pairwise_corr !== null && data.avg_pairwise_corr !== undefined
        ? `${fmtNum(data.avg_pairwise_corr, 2)} (${data.var_method || ""})`
        : "--";
  }

  const warnBox = $("pf-warnings-list");
  if (warnBox) {
    const warns = data.warnings || [];
    if (!warns.length) {
      warnBox.innerHTML = '<div class="pf-ok-box">当前持仓结构未触发单品/收藏品/武器箱/高相关性风控红线。</div>';
    } else {
      warnBox.innerHTML = warns
        .map(
          (w) => `
          <div class="pf-warn-item pf-warn-${escapeHtml(w.level)}">
            <strong>[${escapeHtml(w.dimension)}]</strong> ${escapeHtml(w.message)}
          </div>`
        )
        .join("");
    }
  }

  renderPortfolioConcentrationChart(data);

  const planSummary = $("pf-plan-summary");
  if (planSummary) {
    planSummary.textContent = `拟配置 ${(data.allocation_plan || []).length} 款 · 总投入 ${fmtPrice(
      data.planned_total_cny
    )} · 预计 T1 净利 ${fmtPrice(data.planned_expected_t1_profit_cny)} · 配置后仓位 ${fmtNum(
      data.post_plan_utilization_pct,
      1
    )}%`;
  }

  const tbody = $("pf-plan-tbody");
  if (tbody) {
    const rows = data.allocation_plan || [];
    if (!rows.length) {
      tbody.innerHTML =
        '<tr><td colspan="7" style="text-align:center;color:#64748b;">当前可用现金或风险约束下暂无可配置观察标的（要求未否决且低吸盈亏比 ≥ 1.0）</td></tr>';
    } else {
      tbody.innerHTML = rows
        .map(
          (r) => `
          <tr>
            <td><strong>${escapeHtml(r.label_cn)}</strong><br/><span class="hint-text">${escapeHtml(r.collection)}</span></td>
            <td>${fmtNum(r.total_score, 1)}</td>
            <td class="mono">${fmtPrice(r.buy_low)}~${fmtPrice(r.buy_high)}</td>
            <td class="mono"><b>${escapeHtml(r.allocated_qty)} 件</b> (@${fmtPrice(r.entry_anchor)})</td>
            <td class="mono">${fmtPrice(r.allocated_amount_cny)} (${fmtNum(r.weight_of_capital_pct, 1)}%)</td>
            <td class="mono up">+${fmtPrice(r.expected_t1_net_profit_cny)}</td>
            <td class="mono">${fmtNum(r.net_rr_ratio, 2)}</td>
          </tr>`
        )
        .join("");
    }
  }
}
