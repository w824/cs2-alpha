/**
 * CS2 Alpha 同屏横向 PK 对比与行情异动雷达模块
 */

import { CHART_THEME, state } from "./state.js";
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
  getRarityColor,
  getSkinImgUrl,
  openModal,
  safeResizeChart,
} from "./utils.js";
import { apiFetch, showToast } from "./api.js";

export function updatePkSelectionBar() {
  const bar = $("pk-selection-bar");
  const batchBar = $("batch-action-bar");
  const isWatch = state.activePool === "watch";
  if (bar) {
    bar.classList.toggle("hidden", !isWatch);
  }
  if (batchBar) {
    batchBar.classList.toggle("hidden", !isWatch);
  }

  const cnt = state.pkSelectedIds.length;
  const hintEl = $("pk-selected-count");
  if (hintEl) {
    hintEl.textContent = cnt > 4 ? `已选 ${cnt} 款（PK仅限2~4款）` : `已选 ${cnt}/4 款`;
  }
  const clearBtn = $("btn-pk-clear");
  if (clearBtn) clearBtn.disabled = cnt === 0;

  const openBtn = $("btn-open-pk");
  if (openBtn) {
    openBtn.textContent = `同屏 PK 对比 (${cnt})`;
    openBtn.disabled = cnt < 2 || cnt > 4;
    openBtn.title = cnt > 4 ? "同屏 PK 对比最多支持 4 款，请取消多余勾选项" : "对比勾选的 2~4 款观察池饰品";
  }

  const batchDelBtn = $("btn-batch-delete");
  if (batchDelBtn) {
    batchDelBtn.disabled = cnt === 0;
    batchDelBtn.textContent = cnt > 0 ? `批量删除 (${cnt})` : "批量删除";
  }
  const batchGroupBtn = $("btn-batch-group");
  if (batchGroupBtn) {
    batchGroupBtn.disabled = cnt === 0;
    batchGroupBtn.textContent = cnt > 0 ? `改分组 (${cnt})` : "改分组";
  }
}

export async function openPkCompareModal() {
  if (state.pkSelectedIds.length < 2 || state.pkSelectedIds.length > 4) {
    showToast("请先勾选 2~4 款观察池饰品后再开启同屏 PK 对比。", "warn");
    return;
  }
  openModal("modal-pk-compare");
  await loadPkCompareData();
}

export async function loadPkCompareData() {
  const idsParam = state.pkSelectedIds.join(",");
  const horizon = state.horizon || "swing";
  $("pk-days-switch")
    ?.querySelectorAll(".seg-btn")
    .forEach((b) => b.classList.toggle("active", Number(b.dataset.days) === state.pkDays));

  try {
    const data = await apiFetch(
      `/api/compare?ids=${encodeURIComponent(idsParam)}&days=${state.pkDays}&horizon=${encodeURIComponent(horizon)}`
    );
    renderPkCompareModal(data);
  } catch (err) {
    showToast(`加载 PK 对比失败：${err.message}`, "error");
  }
}

export function renderPkCompareModal(data) {
  const items = (data && data.items) || [];
  const dates = (data && data.dates) || [];
  const broadSeries = (data && data.broad_series) || [];
  $("pk-compare-subtitle").textContent = `对比周期：近 ${data.days || state.pkDays}D ｜ 评估口径：${
    data.horizon || state.horizon || "swing"
  } ｜ 共 ${items.length} 款标的`;

  const palette = [CHART_THEME.accent, CHART_THEME.amber, CHART_THEME.purple, CHART_THEME.green];

  const retChart = ensureChart("pkReturn", "chart-pk-returns");
  if (retChart) {
    const series = items.map((it, idx) => ({
      name: it.label_cn,
      type: "line",
      data: it.returns || [],
      showSymbol: false,
      connectNulls: true,
      lineStyle: { width: 2, color: palette[idx % palette.length] },
      itemStyle: { color: palette[idx % palette.length] },
    }));

    if (broadSeries.some((v) => v !== null && v !== undefined)) {
      series.push({
        name: "CS2大盘基准",
        type: "line",
        data: broadSeries,
        showSymbol: false,
        connectNulls: true,
        lineStyle: { width: 1.6, type: "dashed", color: CHART_THEME.slate },
        itemStyle: { color: CHART_THEME.slate },
      });
    }

    retChart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        legend: {
          type: "scroll",
          top: 0,
          left: 8,
          right: 8,
          textStyle: { color: CHART_THEME.textSecondary, fontSize: 11 },
        },
        tooltip: {
          trigger: "axis",
          backgroundColor: CHART_THEME.tooltipBg,
          borderColor: CHART_THEME.tooltipBorder,
          textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
          valueFormatter: (v) =>
            v === null || v === undefined ? "--" : `${Number(v) >= 0 ? "+" : ""}${Number(v).toFixed(2)}%`,
        },
        grid: { left: 48, right: 16, top: 34, bottom: 24 },
        xAxis: {
          type: "category",
          data: dates,
          axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
          axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
        },
        yAxis: {
          type: "value",
          splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
          axisLabel: {
            color: CHART_THEME.textSecondary,
            fontSize: 10,
            formatter: (v) => `${Number(v) >= 0 ? "+" : ""}${Number(v).toFixed(0)}%`,
          },
        },
        series,
      },
      true
    );
  }

  const radarChart = ensureChart("pkRadar", "chart-pk-radar");
  if (radarChart) {
    radarChart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        legend: {
          type: "scroll",
          top: 0,
          left: 4,
          right: 4,
          textStyle: { color: CHART_THEME.textSecondary, fontSize: 10.5 },
        },
        tooltip: {
          backgroundColor: CHART_THEME.tooltipBg,
          borderColor: CHART_THEME.tooltipBorder,
          textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
        },
        radar: {
          radius: "58%",
          center: ["50%", "56%"],
          indicator: [
            { name: "超额动量", max: 100 },
            { name: "布林收口", max: 100 },
            { name: "估值低位", max: 100 },
            { name: "盘口深度", max: 100 },
            { name: "跨平台折价", max: 100 },
          ],
          axisName: { color: CHART_THEME.textSecondary, fontSize: 10.5 },
          splitLine: { lineStyle: { color: CHART_THEME.radarSplitLine } },
          axisLine: { lineStyle: { color: CHART_THEME.radarSplitLine } },
          splitArea: { areaStyle: { color: CHART_THEME.radarSplitAreas } },
        },
        series: [
          {
            type: "radar",
            data: items.map((it, idx) => {
              const f = it.factors || {};
              const color = palette[idx % palette.length];
              return {
                name: it.label_cn,
                value: [
                  Number(f.alpha_momentum || 0),
                  Number(f.squeeze_breakout || 0),
                  Number(f.value_position || 0),
                  Number(f.micro_liquidity || 0),
                  Number(f.cross_discount || 0),
                ],
                lineStyle: { width: 2, color },
                itemStyle: { color },
                areaStyle: { color, opacity: 0.12 },
              };
            }),
          },
        ],
      },
      true
    );
  }

  const wrap = $("pk-compare-table-wrap");
  if (wrap) {
    const rowDefs = [
      {
        label: "主口径现价",
        getNum: (it) => it.current_price,
        fmt: (it) => fmtPrice(it.current_price),
        mode: "none",
      },
      {
        label: `近 ${data.days || state.pkDays}D 累计涨跌`,
        getNum: (it) => it.period_return_pct,
        fmt: (it) => fmtPct(it.period_return_pct),
        mode: "max",
      },
      {
        label: "综合总分",
        getNum: (it) => it.total_score,
        fmt: (it) => fmtNum(it.total_score, 1),
        mode: "max",
      },
      {
        label: "Qlib 五因子合成分",
        getNum: (it) => it.qlib_composite,
        fmt: (it) => fmtNum(it.qlib_composite, 1),
        mode: "max",
      },
      {
        label: "稳健低吸区间",
        getNum: () => null,
        fmt: (it) => {
          const lv = it.levels || {};
          return lv.buy_low && lv.buy_high ? `¥${fmtNum(lv.buy_low, 2)}~${fmtNum(lv.buy_high, 2)}` : "--";
        },
        mode: "none",
      },
      {
        label: "T1 扣费净收益",
        getNum: (it) => it.levels && it.levels.t1_net_pct,
        fmt: (it) => fmtPct(it.levels && it.levels.t1_net_pct),
        mode: "max",
      },
      {
        label: "结构止损净跌幅",
        getNum: (it) => it.levels && it.levels.stop_loss_net_pct,
        fmt: (it) => fmtPct(it.levels && it.levels.stop_loss_net_pct),
        mode: "max",
      },
      {
        label: "低吸净盈亏比",
        getNum: (it) => it.levels && it.levels.net_rr_ratio,
        fmt: (it) => fmtNum(it.levels && it.levels.net_rr_ratio, 2),
        mode: "max",
      },
      {
        label: "现价净盈亏比",
        getNum: (it) => it.levels && it.levels.spot_net_rr_ratio,
        fmt: (it) => fmtNum(it.levels && it.levels.spot_net_rr_ratio, 2),
        mode: "max",
      },
      {
        label: "悠悠在售量",
        getNum: (it) => it.market_snapshot && it.market_snapshot.youpin_sell_cnt,
        fmt: (it) =>
          it.market_snapshot &&
          it.market_snapshot.youpin_sell_cnt !== null &&
          it.market_snapshot.youpin_sell_cnt !== undefined
            ? `${it.market_snapshot.youpin_sell_cnt} 件`
            : "--",
        mode: "max",
      },
      {
        label: "悠悠求购量",
        getNum: (it) => it.market_snapshot && it.market_snapshot.youpin_bid_cnt,
        fmt: (it) =>
          it.market_snapshot &&
          it.market_snapshot.youpin_bid_cnt !== null &&
          it.market_snapshot.youpin_bid_cnt !== undefined
            ? `${it.market_snapshot.youpin_bid_cnt} 单`
            : "--",
        mode: "max",
      },
      {
        label: "悠悠买卖价差%",
        getNum: (it) => it.market_snapshot && it.market_snapshot.youpin_spread_pct,
        fmt: (it) =>
          it.market_snapshot &&
          it.market_snapshot.youpin_spread_pct !== null &&
          it.market_snapshot.youpin_spread_pct !== undefined
            ? `${fmtNum(it.market_snapshot.youpin_spread_pct, 2)}%`
            : "--",
        mode: "min",
      },
      {
        label: "悠悠 vs BUFF 折价",
        getNum: (it) => it.market_snapshot && it.market_snapshot.yp_vs_buff_pct,
        fmt: (it) => fmtPct(it.market_snapshot && it.market_snapshot.yp_vs_buff_pct),
        mode: "min",
      },
      {
        label: "布林带宽%",
        getNum: (it) => it.boll_bandwidth_pct,
        fmt: (it) =>
          it.boll_bandwidth_pct !== null && it.boll_bandwidth_pct !== undefined
            ? `${fmtNum(it.boll_bandwidth_pct, 2)}%`
            : "--",
        mode: "min",
      },
      {
        label: "结构变点阶段",
        getNum: () => null,
        fmt: (it) => {
          const ph = it.current_phase;
          return ph && ph.phase ? `${ph.phase} (${ph.duration_days || 0}天)` : "--";
        },
        mode: "none",
      },
      {
        label: "CRO 风控裁决",
        getNum: () => null,
        fmt: (it) =>
          it.risk_veto_triggered
            ? '<span class="tag-cro">CRO否决</span>'
            : '<span style="color:#047857;font-weight:600;">风控通过</span>',
        isHtml: true,
        mode: "none",
      },
    ];

    const headerCols = items
      .map((it, idx) => {
        const rColor = getRarityColor(it.skin_meta);
        const badge = buildContainerBadgeHtml(it.skin_meta);
        return `<th style="border-top:3px solid ${escapeHtml(rColor)};min-width:145px;">
          <div style="display:flex;align-items:center;gap:6px;">
            <span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:${
              palette[idx % palette.length]
            };"></span>
            <span>${escapeHtml(it.label_cn)}</span>
          </div>
          <div style="margin-top:3px;">${badge}</div>
        </th>`;
      })
      .join("");

    const bodyRows = rowDefs
      .map((r) => {
        const vals = items.map((it) => {
          const v = r.getNum(it);
          return v === null || v === undefined || Number.isNaN(Number(v)) ? null : Number(v);
        });
        const finiteVals = vals.filter((v) => v !== null);
        let bestVal = null;
        if (finiteVals.length >= 2 && r.mode !== "none") {
          bestVal = r.mode === "max" ? Math.max(...finiteVals) : Math.min(...finiteVals);
        }

        const tds = items
          .map((it, i) => {
            const isBest = bestVal !== null && vals[i] !== null && Math.abs(vals[i] - bestVal) < 1e-9;
            const cellContent = r.isHtml ? r.fmt(it) : escapeHtml(r.fmt(it));
            return `<td class="${isBest ? "pk-best" : ""}">${cellContent}</td>`;
          })
          .join("");
        return `<tr><td>${escapeHtml(r.label)}</td>${tds}</tr>`;
      })
      .join("");

    wrap.innerHTML = `
      <table class="market-table pk-table">
        <thead>
          <tr>
            <th style="width:140px;">对比维度</th>
            ${headerCols}
          </tr>
        </thead>
        <tbody>${bodyRows}</tbody>
      </table>
    `;
  }

  safeResizeChart("pkReturn");
  safeResizeChart("pkRadar");
}

export async function openAnomalyRadarModal({ onSelectItem } = {}) {
  openModal("modal-anomaly-radar");
  const horizon = state.horizon || "swing";
  try {
    const data = await apiFetch(`/api/radar?horizon=${encodeURIComponent(horizon)}`);
    renderAnomalyRadarModal(data, { onSelectItem });
  } catch (err) {
    showToast(`加载异动雷达失败：${err.message}`, "error");
  }
}

function renderRadarBoardList(domId, items, formatterFn, { onSelectItem } = {}) {
  const el = $(domId);
  if (!el) return;
  if (!Array.isArray(items) || !items.length) {
    el.innerHTML = '<div class="empty-state">暂无符合异动条件的标的</div>';
    return;
  }

  el.innerHTML = items
    .map((it) => {
      const sm = it.skin_meta || null;
      const rarityColor = getRarityColor(sm);
      const imgSrc = getSkinImgUrl(sm);
      const meta = formatterFn(it);
      return `
        <div class="radar-row" data-radar-item-id="${it.id}" data-radar-pool="${escapeHtml(
        it.pool || "watch"
      )}" style="--rarity-color:${escapeHtml(rarityColor)};">
          <div class="radar-row-left">
            <img class="skin-thumb skin-thumb-sm" src="${escapeHtml(imgSrc)}" alt="${escapeHtml(
        it.label_cn
      )}" loading="lazy" />
            <div class="radar-row-info">
              <span class="radar-row-name">${escapeHtml(it.label_cn)}</span>
              <span class="radar-row-sub mono">现价 ${fmtPrice(it.current_price)} · 总分 ${fmtNum(it.total_score, 1)}</span>
            </div>
          </div>
          <div class="radar-row-right mono">
            <span class="radar-metric-val ${escapeHtml(meta.cls || "")}">${escapeHtml(meta.primary)}</span>
            <span class="radar-metric-sub">${escapeHtml(meta.secondary || "")}</span>
          </div>
        </div>
      `;
    })
    .join("");

  bindSkinImgFallbacks(el);

  el.querySelectorAll(".radar-row").forEach((row) => {
    row.addEventListener("click", async () => {
      const itemId = Number(row.dataset.radarItemId);
      const pool = row.dataset.radarPool || "watch";
      closeModal("modal-anomaly-radar");
      if (itemId && typeof onSelectItem === "function") {
        await onSelectItem(itemId, pool);
      }
    });
  });
}

export function renderAnomalyRadarModal(data, { onSelectItem } = {}) {
  const boards = (data && data.boards) || data || {};
  const discountList = boards.youpin_vs_buff_discount || [];
  const squeezeList = boards.boll_squeeze || [];
  const nearestList = boards.nearest_buy_zone || [];
  const avg7List = boards.avg7_deviation || [];

  renderRadarBoardList(
    "radar-list-discount",
    discountList,
    (it) => {
      const val = it.yp_vs_buff_pct ?? it.metric_value;
      return {
        primary: `折溢价 ${fmtPct(val)}`,
        secondary: it.buff_sell ? `BUFF ¥${fmtNum(it.buff_sell, 2)}` : it.signal_label || "",
        cls: Number(val) <= 0 ? "down" : "up",
      };
    },
    { onSelectItem }
  );

  renderRadarBoardList(
    "radar-list-squeeze",
    squeezeList,
    (it) => {
      const bw = it.boll_bandwidth_pct ?? it.bandwidth_pct ?? it.metric_value;
      const rank = it.bw_percentile_30d;
      const hint = it.squeeze_hint ? ` · ${it.squeeze_hint}` : "";
      return {
        primary: `带宽 ${fmtNum(bw, 2)}%`,
        secondary:
          rank !== null && rank !== undefined ? `30D分位 ${fmtNum(rank, 0)}%${hint}` : it.squeeze_hint || it.signal_label || "",
        cls: "",
      };
    },
    { onSelectItem }
  );

  renderRadarBoardList(
    "radar-list-nearest",
    nearestList,
    (it) => {
      const dist = it.dist_to_buy_high_pct ?? it.distance_to_buy_pct ?? it.dist_pct ?? it.metric_value;
      const zone = it.buy_low && it.buy_high ? `${fmtNum(it.buy_low, 1)}~${fmtNum(it.buy_high, 1)}` : it.signal_label || "";
      return {
        primary: it.in_buy_zone ? `已入低吸区 (${fmtPct(dist)})` : `距低吸 ${fmtPct(dist)}`,
        secondary: `区间 ${zone}`,
        cls: it.in_buy_zone || Math.abs(Number(dist || 0)) <= 2 ? "down" : "",
      };
    },
    { onSelectItem }
  );

  renderRadarBoardList(
    "radar-list-avg7",
    avg7List,
    (it) => {
      const dev = it.vs_avg7_pct ?? it.deviation_pct ?? it.metric_value;
      const avg7Px = it.avg_7d_price ?? it.avg_7d_youpin;
      return {
        primary: `偏离7日均 ${fmtPct(dev)}`,
        secondary: avg7Px ? `7D均 ¥${fmtNum(avg7Px, 2)}` : it.signal_label || "",
        cls: Number(dev) >= 0 ? "up" : "down",
      };
    },
    { onSelectItem }
  );
}
