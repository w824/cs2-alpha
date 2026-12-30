/**
 * F5：真实 Walk-Forward 策略回测与参数网格对比沙盒模块
 */

import { CHART_THEME, state } from "./state.js";
import { $, ensureChart, escapeHtml, fmtNum, fmtPct, fmtPrice, openModal, safeResizeChart } from "./utils.js";
import { apiFetch, showToast } from "./api.js";

function collectBacktestParams() {
  return {
    initial_capital: Number($("bt-initial-capital")?.value || 10000),
    lock_days: Number($("bt-lock-days")?.value || 8),
    min_score_threshold: Number($("bt-min-score")?.value || 68),
    rsi_veto_threshold: Number($("bt-rsi-veto")?.value || 73),
    tp1_pct: Number($("bt-tp-pct")?.value || 12),
    stop_loss_pct: Number($("bt-sl-pct")?.value || 12),
    max_positions: Number($("bt-max-pos")?.value || 3),
    max_hold_days: Number($("bt-max-hold")?.value || 21),
    use_broad_filter: Boolean($("bt-use-broad")?.checked ?? true),
    horizon: state.horizon || "swing",
  };
}

export async function openBacktestModal() {
  openModal("modal-backtest");
  await runWalkforwardFromUi(false);
}

export async function runWalkforwardFromUi(isGrid = false) {
  const errEl = $("bt-error-msg");
  errEl?.classList.add("hidden");
  const body = collectBacktestParams();
  if (isGrid) body.grid = true;

  try {
    const res = await apiFetch("/api/backtest/walkforward", { method: "POST", body });
    state.backtestResult = res;
    if (isGrid) {
      renderWalkforwardGrid(res);
    } else {
      $("bt-grid-section")?.classList.add("hidden");
      renderWalkforwardResult(res);
    }
  } catch (err) {
    if (errEl) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  }
}

export function renderWalkforwardGrid(gridData) {
  const wrap = $("bt-grid-section");
  const tbody = $("bt-grid-tbody");
  if (!gridData || !gridData.available) {
    wrap?.classList.add("hidden");
    renderWalkforwardResult({ available: false, reason: "多组参数网格回测样本不足，无法运行对比。" });
    return;
  }
  wrap?.classList.remove("hidden");
  if (tbody) {
    tbody.innerHTML = (gridData.comparisons || [])
      .map((row) => {
        if (!row.available) {
          return `<tr><td>${escapeHtml(row.name)}</td><td colspan="6" style="color:#64748b;">${escapeHtml(row.reason || "不可用")}</td></tr>`;
        }
        return `
          <tr>
            <td><strong>${escapeHtml(row.name)}</strong></td>
            <td class="mono ${row.total_return_pct >= 0 ? "up" : "down"}">${fmtPct(row.total_return_pct)}</td>
            <td class="mono ${row.alpha_pct >= 0 ? "up" : "down"}">${fmtPct(row.alpha_pct)}</td>
            <td class="mono down">${fmtNum(row.max_drawdown_pct, 2)}%</td>
            <td class="mono">${row.sharpe_ratio !== null && row.sharpe_ratio !== undefined ? fmtNum(row.sharpe_ratio, 2) : "--"}</td>
            <td class="mono">${fmtNum(row.win_rate_pct, 1)}% (${row.trades_count}笔)</td>
            <td class="mono">${fmtNum(row.profit_factor, 2)}</td>
          </tr>`;
      })
      .join("");
  }
  if (gridData.best_result) {
    renderWalkforwardResult(gridData.best_result);
  }
}

export function renderWalkforwardResult(res) {
  const msgEl = $("bt-status-hint");
  if (!res || !res.available) {
    if (msgEl) msgEl.textContent = res?.reason || "暂无可用回测数据";
    ["bt-kpi-equity", "bt-kpi-return", "bt-kpi-alpha", "bt-kpi-dd", "bt-kpi-sharpe", "bt-kpi-winrate"].forEach((id) => {
      if ($(id)) $(id).textContent = "--";
    });
    const chart = ensureChart("backtestEquity", "chart-bt-equity");
    if (chart) {
      chart.clear();
      chart.setOption({
        title: {
          text: res?.reason || "有效日K不足，暂无法生成净值曲线",
          left: "center",
          top: "center",
          textStyle: { color: CHART_THEME.textMuted, fontSize: 12 },
        },
      });
      safeResizeChart("backtestEquity");
    }
    if ($("bt-trades-tbody")) $("bt-trades-tbody").innerHTML = "";
    return;
  }

  if (msgEl) {
    msgEl.textContent = `区间 ${res.start_date} ~ ${res.end_date}（${res.trading_days} 个交易日，入池 ${res.universe_count} 款标的，当前未平仓 ${res.open_positions_count} 笔）`;
  }
  if ($("bt-kpi-equity")) $("bt-kpi-equity").textContent = fmtPrice(res.final_equity);
  if ($("bt-kpi-return")) {
    $("bt-kpi-return").textContent = fmtPct(res.total_return_pct);
    $("bt-kpi-return").className = `mono ${res.total_return_pct >= 0 ? "up" : "down"}`;
  }
  if ($("bt-kpi-alpha")) {
    $("bt-kpi-alpha").textContent = `${fmtPct(res.alpha_pct)} (大盘 ${fmtPct(res.benchmark_return_pct)})`;
    $("bt-kpi-alpha").className = `mono ${res.alpha_pct >= 0 ? "up" : "down"}`;
  }
  if ($("bt-kpi-dd")) $("bt-kpi-dd").textContent = `${fmtNum(res.max_drawdown_pct, 2)}%`;
  if ($("bt-kpi-sharpe")) $("bt-kpi-sharpe").textContent = res.sharpe_ratio !== null ? fmtNum(res.sharpe_ratio, 2) : "--";
  if ($("bt-kpi-winrate")) $("bt-kpi-winrate").textContent = `${fmtNum(res.win_rate_pct, 1)}% (${res.trades_count}笔 · PF ${fmtNum(res.profit_factor, 2)})`;

  const curve = res.equity_curve || [];
  const chart = ensureChart("backtestEquity", "chart-bt-equity");
  if (chart) {
    chart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        legend: {
          top: 2,
          left: 8,
          textStyle: { color: CHART_THEME.textSecondary, fontSize: 11 },
          data: ["策略净值", "CS2大盘基准"],
        },
        tooltip: {
          trigger: "axis",
          backgroundColor: CHART_THEME.tooltipBg,
          borderColor: CHART_THEME.tooltipBorder,
          textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
        },
        grid: { left: 58, right: 20, top: 32, bottom: 24 },
        xAxis: {
          type: "category",
          data: curve.map((c) => c.date),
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
            name: "策略净值",
            type: "line",
            data: curve.map((c) => c.equity),
            showSymbol: false,
            smooth: true,
            lineStyle: { width: 2, color: CHART_THEME.accent },
            areaStyle: { color: CHART_THEME.accentSoft },
          },
          {
            name: "CS2大盘基准",
            type: "line",
            data: curve.map((c) => c.benchmark_equity),
            showSymbol: false,
            smooth: true,
            lineStyle: { width: 1.4, type: "dashed", color: CHART_THEME.slate },
          },
        ],
      },
      true
    );
    safeResizeChart("backtestEquity");
  }

  const tbody = $("bt-trades-tbody");
  if (tbody) {
    const trades = (res.trades || []).slice().reverse();
    if (!trades.length) {
      tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:#64748b;">当前参数区间未触发完整买卖闭环</td></tr>';
    } else {
      const reasonCn = { stop_loss: "触发止损", take_profit: "触发止盈", time_exit: "到期离场" };
      tbody.innerHTML = trades
        .map((t) => {
          const cls = t.net_pnl_cny >= 0 ? "up" : "down";
          return `
            <tr>
              <td>${escapeHtml(t.label_cn)}</td>
              <td class="mono">${escapeHtml(t.buy_date)}</td>
              <td class="mono">${escapeHtml(t.sell_date)}</td>
              <td class="mono">${escapeHtml(t.hold_days)}天</td>
              <td class="mono">${escapeHtml(t.qty)}</td>
              <td class="mono">${fmtPrice(t.buy_price)}</td>
              <td class="mono">${fmtPrice(t.sell_price)}</td>
              <td class="mono ${cls}">${t.net_pnl_cny >= 0 ? "+" : ""}¥${fmtNum(t.net_pnl_cny, 2)} (${fmtPct(t.net_return_pct)})</td>
              <td>${escapeHtml(reasonCn[t.exit_reason] || t.exit_reason)}</td>
            </tr>`;
        })
        .join("");
    }
  }
}

export async function exportBacktestReport() {
  try {
    const body = collectBacktestParams();
    const resp = await fetch("/api/backtest/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      throw new Error(`导出失败 (HTTP ${resp.status})`);
    }
    const text = await resp.text();
    const blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "walkforward_backtest_report.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast("已导出 Walk-Forward 回测报告。", "success");
  } catch (err) {
    showToast(`导出回测报告失败：${err.message}`, "error");
  }
}
