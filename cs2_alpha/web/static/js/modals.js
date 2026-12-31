/**
 * CS2 Alpha 业务弹窗模块（大盘 K 线诊断、批量导入、参数编辑、系统设置 Gap-5 适配）
 */

import { CHART_THEME, applyColorScheme, getColors, saveChartPrefs, state } from "./state.js";
import {
  $,
  calcRsi14Arr,
  calcSmaArr,
  closeAllGroupComboboxes,
  closeModal,
  ensureChart,
  escapeHtml,
  fmtDateLabel,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtTs,
  openModal,
  safeResizeChart,
  toDatetimeLocalValue,
} from "./utils.js";
import { apiFetch, cancelPendingChartSettingSync, showToast } from "./api.js";
import { buildEventMarkLines } from "./events_calendar.js";

export const AI_PROVIDER_PRESETS = {
  agy_cli: { base_url: "", model: "gemini-4-hydrogen-medium" },
  deepseek: { base_url: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  qwen: { base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus" },
  siliconflow: { base_url: "https://api.siliconflow.cn/v1", model: "deepseek-ai/DeepSeek-V3" },
  gemini: { base_url: "https://generativelanguage.googleapis.com/v1beta", model: "gemini-2.5-flash" },
  openai: { base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  ollama: { base_url: "http://127.0.0.1:11434/v1", model: "qwen2.5:14b" },
  custom: { base_url: "", model: "" },
};

export function renderAiReviewEmpty(msg = null) {
  const bodyEl = $("ai-review-body");
  const badgeEl = $("ai-review-model-badge");
  state.lastAiPromptText = "";
  if (badgeEl) badgeEl.textContent = "待研判";
  if (!bodyEl) return;
  const text =
    msg ||
    "点击「AI 研判」，结合近 15 根 K 线实体/上下影、大盘、求购趋势与持仓锁仓状态给出实盘判定（支持无 Key 离线深度版与大模型实时版）。";
  bodyEl.innerHTML = `<div class="ai-review-empty">${escapeHtml(text)}</div>`;
}

export function renderAiReviewCard(data) {
  const bodyEl = $("ai-review-body");
  const badgeEl = $("ai-review-model-badge");
  if (!bodyEl) return;
  if (!data || !data.review) {
    renderAiReviewEmpty();
    return;
  }

  state.lastAiPromptText = String(data.prompt_text || "");
  const r = data.review || {};
  const bias = ["bullish", "wait", "bearish", "neutral"].includes(r.action_bias) ? r.action_bias : "wait";
  const conf = Number.isFinite(Number(r.confidence)) ? Number(r.confidence) : 60;
  const isOffline = data.mode === "offline_rules" || data.provider === "local_rules";
  if (badgeEl) {
    badgeEl.textContent = isOffline ? "离线规则深度版" : `${data.provider || "LLM"} · ${data.model || ""}`;
  }

  const timeTxt = data.created_at ? fmtTs(data.created_at) : "刚刚";
  const riskItems = Array.isArray(r.trap_or_risk_points) ? r.trap_or_risk_points : [];
  const waitItems = Array.isArray(r.wait_for_conditions) ? r.wait_for_conditions : [];
  const needKeyTip = data.needs_api_key
    ? '<div class="ai-review-tip">当前未配置外部 AI Key，已自动输出离线深度研判；也可点「复制Prompt」或到设置填写 Key 启用大模型。</div>'
    : "";
  const perspectivesHtml =
    r.maker_perspective || r.retail_perspective
      ? `<div class="ai-perspectives-grid">
          <div class="ai-perspective-col ai-perspective-maker">
            <div class="ai-review-block-title">庄家视角推演</div>
            <p>${escapeHtml(r.maker_perspective || "--")}</p>
          </div>
          <div class="ai-perspective-col ai-perspective-retail">
            <div class="ai-review-block-title">散户视角推演</div>
            <p>${escapeHtml(r.retail_perspective || "--")}</p>
          </div>
        </div>`
      : "";
  const intelCheckHtml = r.intel_crosscheck
    ? `<div class="ai-intel-check-box"><b>盘外情报交叉核验：</b>${escapeHtml(r.intel_crosscheck)}</div>`
    : "";

  bodyEl.innerHTML = `
    <div class="ai-review-verdict-row">
      <span class="ai-verdict-pill ai-bias-${escapeHtml(bias)}">${escapeHtml(r.verdict_tag || "待观察")}</span>
      <span class="ai-review-meta mono">置信度 ${conf}% · ${escapeHtml(timeTxt)}</span>
    </div>
    <div class="ai-review-summary">${escapeHtml(r.summary || "")}</div>
    ${perspectivesHtml}
    ${intelCheckHtml}
    <div class="ai-review-block">
      <div class="ai-review-block-title">K 线与供需诊断</div>
      <p>${escapeHtml(r.kline_diagnosis || "")}</p>
      <p style="margin-top:3px;color:var(--text-secondary);">${escapeHtml(r.supply_demand_diagnosis || "")}</p>
    </div>
    <div class="ai-review-block">
      <div class="ai-review-block-title">陷阱与风险排查</div>
      <ul>${riskItems.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
    </div>
    <div class="ai-review-block">
      <div class="ai-review-block-title">执行剧本与右侧企稳条件</div>
      <p>${escapeHtml(r.execution_plan || "")}</p>
      ${waitItems.length ? `<ul style="margin-top:4px;">${waitItems.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>` : ""}
    </div>
    ${r.holding_advice ? `<div class="ai-review-holding-box"><b>持仓/建仓应对：</b>${escapeHtml(r.holding_advice)}</div>` : ""}
    ${needKeyTip}
  `;
}

export async function loadCachedAiReview(itemId) {
  if (!itemId) {
    renderAiReviewEmpty();
    return;
  }
  try {
    const res = await apiFetch(`/api/items/${itemId}/ai-review`);
    if (state.selectedItemId !== itemId) return;
    if (res && res.has_review && res.review) {
      renderAiReviewCard(res);
    } else {
      renderAiReviewEmpty();
    }
  } catch (_err) {
    if (state.selectedItemId === itemId) renderAiReviewEmpty();
  }
}

export async function handleRunAiReview({ scrollToCard = false } = {}) {
  const itemId = state.selectedItemId;
  if (!itemId) {
    showToast("请先选择一款饰品后再发起 AI 研判。", "warn");
    return;
  }
  const heroBtn = $("btn-ai-analyze");
  const cardBtn = $("btn-ai-run-card");
  if (heroBtn) {
    heroBtn.disabled = true;
    heroBtn.textContent = "研判中...";
  }
  if (cardBtn) {
    cardBtn.disabled = true;
    cardBtn.textContent = "研判中...";
  }
  if (scrollToCard) {
    $("ai-review-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  const extIntel = ($("ai-external-intel")?.value || "").trim();
  const reqBody = { mode: "auto", horizon: state.horizon || "swing" };
  if (extIntel) reqBody.external_intel = extIntel;
  try {
    const res = await apiFetch(`/api/items/${itemId}/ai-review`, {
      method: "POST",
      body: reqBody,
      timeoutMs: 95000,
    });
    if (!res.ok) {
      if (res.prompt_text) state.lastAiPromptText = String(res.prompt_text);
      showToast(res.error || "AI 研判失败，请检查设置或重试。", "error", 5000);
      return;
    }
    renderAiReviewCard(res);
    showToast(
      res.mode === "offline_rules" ? "已生成多维离线深度研判（支持配置 AI Key 启用大模型）" : "AI 深度研判已完成！",
      "success"
    );
  } catch (err) {
    showToast(`AI 研判失败：${err.message}`, "error");
  } finally {
    if (heroBtn) {
      heroBtn.disabled = !state.selectedItemId;
      heroBtn.textContent = "AI 研判";
    }
    if (cardBtn) {
      cardBtn.disabled = !state.selectedItemId;
      cardBtn.textContent = "立即研判";
    }
  }
}

export async function handleCopyAiPrompt() {
  const extIntel = ($("ai-external-intel")?.value || "").trim();
  let promptText = extIntel ? "" : state.lastAiPromptText || "";
  if (!promptText && state.selectedItemId) {
    try {
      const reqBody = { mode: "offline", horizon: state.horizon || "swing" };
      if (extIntel) reqBody.external_intel = extIntel;
      const res = await apiFetch(`/api/items/${state.selectedItemId}/ai-review`, {
        method: "POST",
        body: reqBody,
      });
      if (res && res.ok) {
        renderAiReviewCard(res);
        promptText = String(res.prompt_text || "");
      }
    } catch (_err) {
      promptText = "";
    }
  }
  if (!promptText) {
    showToast("请先选择饰品后再复制分析 Prompt。", "warn");
    return;
  }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(promptText);
    } else {
      const ta = document.createElement("textarea");
      ta.value = promptText;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    showToast("已复制完整 K 线/盘口/持仓上下文 Prompt 到剪贴板！", "success");
  } catch (err) {
    showToast(`复制失败：${err.message}`, "warn");
  }
}

export function applyAiProviderPreset(provider) {
  const preset = AI_PROVIDER_PRESETS[String(provider || "").toLowerCase()];
  if (!preset) return;
  if ($("settings-ai-base-url") && preset.base_url !== undefined && provider !== "custom") {
    $("settings-ai-base-url").value = preset.base_url;
  }
  if ($("settings-ai-model") && preset.model !== undefined && provider !== "custom") {
    $("settings-ai-model").value = preset.model;
  }
}

function updateAiKeyStatusDisplay(hasAiKey, maskedAiKey) {
  const statusEl = $("settings-ai-key-status");
  const inputEl = $("settings-ai-api-key");
  const clearBtn = $("btn-clear-ai-key");
  state.settingsHasAiKey = Boolean(hasAiKey);
  state.settingsMaskedAiKey = maskedAiKey || "";
  state.settingsClearAiKeyRequested = false;

  if (statusEl) {
    if (hasAiKey) {
      statusEl.textContent = `当前状态：已配置 (${maskedAiKey || "****"}) · 留空保存将保留原密钥`;
      statusEl.className = "key-status-line mono";
    } else {
      statusEl.textContent = "当前状态：未配置 AI Key（默认走本地多维规则研判，可随时填入启用大模型）";
      statusEl.className = "hint-text mono";
    }
  }
  if (inputEl) {
    inputEl.value = "";
    inputEl.placeholder = hasAiKey
      ? `已配置 (${maskedAiKey || "****"})，留空保留原密钥`
      : "输入 AI API Key（本地 Ollama 可留空）";
  }
  if (clearBtn) {
    clearBtn.classList.toggle("hidden", !hasAiKey);
  }
}

export async function handleTestAiConnection() {
  const btn = $("btn-test-ai");
  const resEl = $("settings-ai-test-result");
  if (!btn || !resEl) return;

  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "检测中...";
  resEl.classList.add("hidden");

  try {
    const body = {
      ai_provider: $("settings-ai-provider")?.value || "deepseek",
      ai_base_url: $("settings-ai-base-url")?.value.trim() || "",
      ai_model: $("settings-ai-model")?.value.trim() || "",
    };
    const rawKey = $("settings-ai-api-key")?.value.trim() || "";
    if (rawKey && !rawKey.includes("****")) {
      body.ai_api_key = rawKey;
    }
    const res = await apiFetch("/api/ai/test", { method: "POST", body, timeoutMs: 45000 });
    resEl.classList.remove("hidden");
    resEl.className = res.ok ? "webhook-test-result ok" : "webhook-test-result fail";
    resEl.textContent = res.message || (res.ok ? "连接成功" : "连接失败");
  } catch (err) {
    resEl.classList.remove("hidden");
    resEl.className = "webhook-test-result fail";
    resEl.textContent = `检测异常：${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

export function syncToolbarFromSettings() {
  const bollChk = $("chk-show-boll");
  const coneChk = $("chk-show-cone");
  const evChk = $("chk-show-events");
  if (bollChk) bollChk.checked = Boolean(state.showBoll);
  if (coneChk) coneChk.checked = Boolean(state.showCone);
  if (evChk) evChk.checked = Boolean(state.showMarketEvents);
}

// ---------- 大盘 K 线分析弹窗 (#modal-broad-detail) ----------
export async function openBroadDetailModal() {
  let payload = null;
  try {
    payload = await apiFetch("/api/broad");
  } catch (_err) {
    if (state.dashboard && state.dashboard.broad) {
      payload = { broad: state.dashboard.broad };
    }
  }
  const broadData = payload && payload.broad ? payload.broad : payload;
  if (!broadData) {
    showToast("暂未获取到 CS2 大盘行情数据。", "warn");
    return;
  }

  openModal("modal-broad-detail");
  renderBroadDetailModal(broadData, payload && payload.kline_day, payload && payload.intraday_24h);
}

export function renderBroadDetailModal(broad, klineDay = null, intradayOverride = null) {
  const badge = $("broad-modal-regime");
  if (badge) {
    badge.className = `regime-badge regime-${broad.regime_code || "sideways_range"}`;
    badge.textContent = `${broad.regime_cn || "评估中"} · 得分 ${fmtNum(broad.base_market_score, 1)}/20`;
  }

  const intra = intradayOverride || broad.intraday_24h || {};
  const kpisEl = $("broad-detail-kpis");
  if (kpisEl) {
    const chg7 = Number(broad.chg_7d_pct || 0);
    const dd20 = Number(broad.drawdown_from_20d_high_pct || 0);
    kpisEl.innerHTML = `
      <div class="kpi-tile"><span>大盘现值</span><strong class="mono">${fmtNum(broad.index_now, 2)}</strong></div>
      <div class="kpi-tile"><span>MA5 / MA10 / MA20</span><strong class="mono">${fmtNum(broad.ma5, 1)} / ${fmtNum(
      broad.ma10,
      1
    )} / ${fmtNum(broad.ma20, 1)}</strong></div>
      <div class="kpi-tile"><span>20D高点回撤 / 24H反弹</span><strong class="mono">${fmtPct(dd20)} / ${fmtPct(
      intra.rebound_from_intraday_low_pct
    )}</strong></div>
      <div class="kpi-tile"><span>3D / 7D / 14D 涨跌</span><strong class="mono ${
        chg7 >= 0 ? "up" : "down"
      }">${fmtPct(broad.chg_3d_pct)} / ${fmtPct(chg7)} / ${fmtPct(broad.chg_14d_pct)}</strong></div>
      <div class="kpi-tile"><span>RSI14 / 更新时间</span><strong class="mono">${fmtNum(
        broad.rsi14,
        1
      )} · ${escapeHtml(broad.update_time_cn || "--")}</strong></div>
    `;
  }

  const hintEl = $("broad-detail-hint");
  if (hintEl) {
    hintEl.textContent = `大盘五态研判：${broad.regime_hint || "暂无研判说明"}`;
  }

  const breadthEl = $("broad-breadth-card");
  if (breadthEl) {
    const br = broad.breadth || {};
    breadthEl.innerHTML = `
      <div class="subchart-title">池内技术广度诊断（有效样本 ${escapeHtml(br.total ?? 0)} 款）</div>
      <div class="mono">站上 MA20 占比：<b>${fmtNum(br.above_ma20_pct, 1)}%</b>（${br.above_ma20_count ?? 0}/${
      br.total ?? 0
    }）</div>
      <div class="mono">均线多头排列占比：<b>${fmtNum(br.bull_ma_pct, 1)}%</b>（${br.bull_ma_count ?? 0}/${
      br.total ?? 0
    }）</div>
      <div class="mono">RSI 超买警示占比：<b>${fmtNum(br.overbought_pct, 1)}%</b>（${br.overbought_count ?? 0}/${
      br.total ?? 0
    }）</div>
    `;
  }

  const { up, down } = getColors();
  const kd = klineDay || {};
  const pts =
    Array.isArray(kd.points) && kd.points.length
      ? kd.points
      : Array.isArray(broad.kline_points)
      ? broad.kline_points
      : [];
  const kChart = ensureChart("broadKline", "chart-broad-kline");
  const rChart = ensureChart("broadRsi", "chart-broad-rsi");
  if (kChart && rChart) {
    if (!pts.length) {
      kChart.clear();
      rChart.clear();
    } else {
      const dates = pts.map((p) => fmtDateLabel(p.timestamp, "day"));
      const ohlc = pts.map((p) => [Number(p.open), Number(p.close), Number(p.low), Number(p.high)]);
      const closes = pts.map((p) => Number(p.close));
      const kdInd = kd.indicators || {};
      const ma5 = Array.isArray(kd.ma5) ? kd.ma5 : Array.isArray(kdInd.ma5) ? kdInd.ma5 : calcSmaArr(closes, 5);
      const ma10 = Array.isArray(kd.ma10) ? kd.ma10 : Array.isArray(kdInd.ma10) ? kdInd.ma10 : calcSmaArr(closes, 10);
      const ma20 = Array.isArray(kd.ma20) ? kd.ma20 : Array.isArray(kdInd.ma20) ? kdInd.ma20 : calcSmaArr(closes, 20);
      const rsiArr = Array.isArray(kd.rsi14)
        ? kd.rsi14
        : Array.isArray(kdInd.rsi14)
        ? kdInd.rsi14
        : calcRsi14Arr(closes);

      const broadEventLines =
        state.showMarketEvents && Array.isArray(state.marketEvents) && state.marketEvents.length
          ? buildEventMarkLines(pts, state.marketEvents)
          : [];

      kChart.setOption(
        {
          animation: false,
          backgroundColor: "transparent",
          legend: {
            type: "scroll",
            top: 2,
            left: 8,
            right: 16,
            itemWidth: 14,
            itemHeight: 10,
            textStyle: { color: CHART_THEME.textSecondary, fontSize: 11 },
            data: ["大盘日K", "MA5", "MA10", "MA20"],
          },
          tooltip: {
            trigger: "axis",
            axisPointer: {
              type: "cross",
              lineStyle: { color: CHART_THEME.pointerLine, width: 1, type: "dashed" },
              label: { backgroundColor: CHART_THEME.pointerLabelBg, color: CHART_THEME.pointerLabelText },
            },
            backgroundColor: CHART_THEME.tooltipBg,
            borderColor: CHART_THEME.tooltipBorder,
            textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
          },
          axisPointer: { link: [{ xAxisIndex: "all" }] },
          grid: { left: 54, right: 18, top: 34, bottom: 20 },
          xAxis: {
            type: "category",
            data: dates,
            axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
            axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
          },
          yAxis: {
            type: "value",
            scale: true,
            splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
            axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10 },
          },
          series: [
            {
              name: "大盘日K",
              type: "candlestick",
              data: ohlc,
              itemStyle: { color: up, color0: down, borderColor: up, borderColor0: down },
              markLine: broadEventLines.length
                ? { symbol: ["none", "none"], silent: true, data: broadEventLines }
                : undefined,
            },
            {
              name: "MA5",
              type: "line",
              data: ma5,
              showSymbol: false,
              smooth: true,
              lineStyle: { width: 1.4, color: CHART_THEME.ma5 },
            },
            {
              name: "MA10",
              type: "line",
              data: ma10,
              showSymbol: false,
              smooth: true,
              lineStyle: { width: 1.4, color: CHART_THEME.ma10 },
            },
            {
              name: "MA20",
              type: "line",
              data: ma20,
              showSymbol: false,
              smooth: true,
              lineStyle: { width: 1.5, color: CHART_THEME.ma20 },
            },
          ],
        },
        true
      );

      rChart.setOption(
        {
          animation: false,
          backgroundColor: "transparent",
          tooltip: {
            trigger: "axis",
            backgroundColor: CHART_THEME.tooltipBg,
            borderColor: CHART_THEME.tooltipBorder,
            textStyle: { color: CHART_THEME.textPrimary, fontSize: 11 },
          },
          grid: { left: 54, right: 18, top: 14, bottom: 20 },
          xAxis: {
            type: "category",
            data: dates,
            axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
            axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
          },
          yAxis: {
            type: "value",
            min: 0,
            max: 100,
            interval: 35,
            splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
            axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10 },
          },
          series: [
            {
              name: "RSI14",
              type: "line",
              data: rsiArr,
              showSymbol: false,
              lineStyle: { width: 1.6, color: CHART_THEME.purple },
              markLine: {
                symbol: ["none", "none"],
                silent: true,
                data: [
                  {
                    yAxis: 73,
                    lineStyle: { color: CHART_THEME.red, type: "dashed", width: 1 },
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
                    lineStyle: { color: CHART_THEME.green, type: "dashed", width: 1 },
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
          ],
        },
        true
      );

      if (typeof window.echarts !== "undefined") {
        window.echarts.connect([kChart, rChart]);
      }
    }
  }

  const iChart = ensureChart("broadIntraday", "chart-broad-intraday");
  const intraPts = intra.points || [];
  if (iChart) {
    if (!intraPts.length) {
      iChart.clear();
    } else {
      const chg24 = Number(intra.chg_24h_pct || 0);
      const lineColor = chg24 >= 0 ? up : down;
      const { upArea, downArea } = getColors();
      iChart.setOption(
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
              const raw = intraPts[p.dataIndex];
              return `${fmtTs(raw[0])}<br/>指数: <b>${Number(raw[1]).toFixed(2)}</b>`;
            },
          },
          grid: { left: 50, right: 16, top: 18, bottom: 24 },
          xAxis: {
            type: "category",
            data: intraPts.map((x) => {
              const d = new Date(Number(x[0]) * 1000);
              return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
            }),
            axisLine: { lineStyle: { color: CHART_THEME.axisLine } },
            axisLabel: { color: CHART_THEME.textMuted, fontSize: 10 },
          },
          yAxis: {
            type: "value",
            scale: true,
            splitLine: { lineStyle: { color: CHART_THEME.gridLine } },
            axisLabel: { color: CHART_THEME.textSecondary, fontSize: 10 },
          },
          series: [
            {
              name: "24H分时",
              type: "line",
              data: intraPts.map((x) => x[1]),
              showSymbol: false,
              smooth: true,
              lineStyle: { width: 1.8, color: lineColor },
              areaStyle: {
                color: chg24 >= 0 ? upArea : downArea,
              },
            },
          ],
        },
        true
      );
    }
  }

  safeResizeChart("broadKline");
  safeResizeChart("broadRsi");
  safeResizeChart("broadIntraday");
}

// ---------- 批量粘贴导入弹窗 (#modal-import) ----------
export function openImportModal() {
  closeAllGroupComboboxes();
  $("resolve-results-wrap").classList.add("hidden");
  $("resolve-list").innerHTML = "";
  $("btn-confirm-import").disabled = true;
  state.resolveResults = [];
  openModal("modal-import");
}

export async function handleRunResolve() {
  const rawText = $("import-raw-text").value.trim();
  if (!rawText) {
    showToast("请先粘贴至少一条饰品名称。", "warn");
    return;
  }
  const defaultGroup = $("import-default-group").value.trim();
  try {
    const data = await apiFetch("/api/items/resolve", {
      method: "POST",
      body: { raw_text: rawText, default_group: defaultGroup },
    });
    if (data.quota_exceeded) {
      showToast("触发远程检索配额上限，已中止后续远程查询并仅保留本地词典匹配。", "warn", 5000);
    }
    state.resolveResults = data.results || [];
    renderResolveResults();
  } catch (err) {
    showToast(`解析失败：${err.message}`, "error");
  }
}

export function renderResolveResults() {
  const wrap = $("resolve-results-wrap");
  const listEl = $("resolve-list");
  const summaryEl = $("resolve-summary");
  const pool = $("import-pool").value;
  const results = state.resolveResults || [];

  if (!results.length) {
    wrap.classList.add("hidden");
    $("btn-confirm-import").disabled = true;
    return;
  }

  let matchedCnt = 0;
  let ambigCnt = 0;
  let notFoundCnt = 0;
  results.forEach((r) => {
    if (r.status === "matched") matchedCnt += 1;
    else if (r.status === "ambiguous") ambigCnt += 1;
    else notFoundCnt += 1;
  });

  summaryEl.textContent = `共解析 ${results.length} 条：精准匹配 ${matchedCnt} 条 ｜ 多候选待选 ${ambigCnt} 条 ｜ 未命中 ${notFoundCnt} 条`;

  listEl.innerHTML = results
    .map((res, idx) => {
      const parsed = res.parsed || {};
      const status = res.status;
      const statusText =
        status === "matched" ? "精准匹配" : status === "ambiguous" ? "多候选待确认(请单选)" : "未命中(可手填)";
      const isChecked = status === "matched";
      const refTxt =
        parsed.note_ref_price !== null && parsed.note_ref_price !== undefined
          ? ` · 参考价 ¥${parsed.note_ref_price}`
          : "";
      const styleTxt = parsed.special_style ? ` · 款式 ${parsed.special_style.toUpperCase()}` : "";

      let bodyHtml = "";
      if (status === "matched" && res.match) {
        bodyHtml = `<div class="hint-text mono">${escapeHtml(res.match.name || "")} (${escapeHtml(
          res.match.marketHashName
        )})</div>`;
      } else if (status === "ambiguous") {
        const cands = res.candidates || [];
        bodyHtml = `<div class="cand-radios">
          ${cands
            .map(
              (c, cIdx) => `
            <label class="cand-radio-item">
              <input type="radio" name="cand-pick-${idx}" value="${cIdx}" data-row-idx="${idx}" />
              <span>${escapeHtml(c.name || c.marketHashName)}</span>
              <span class="mono" style="color:#64748b;">(${escapeHtml(c.marketHashName)})</span>
            </label>`
            )
            .join("")}
        </div>`;
      } else {
        bodyHtml = `<div class="notfound-edit-row">
          <input type="text" data-nf-mhn="${idx}" placeholder="手动输入精确 marketHashName（如 AK-47 | Redline (Field-Tested)）" />
          <input type="text" data-nf-label="${idx}" value="${escapeHtml(
          parsed.core_query || parsed.raw || ""
        )}" placeholder="中文展示名" />
        </div>`;
      }

      const holdingHtml =
        pool === "holding"
          ? `<div class="holding-inline-inputs">
               <span>买入成本(元): <input type="number" step="0.01" min="0.01" data-imp-cost="${idx}" value="${
              parsed.note_ref_price || ""
            }" placeholder=">0必填" /></span>
               <span>数量: <input type="number" step="1" min="1" data-imp-qty="${idx}" value="1" /></span>
             </div>`
          : "";

      return `
        <div class="res-row status-${status}" data-res-idx="${idx}">
          <div class="res-head">
            <label class="res-check">
              <input type="checkbox" class="res-row-chk" data-row-idx="${idx}" ${isChecked ? "checked" : ""} />
              <span>${escapeHtml(parsed.raw || "")}</span>
              <span class="hint-text">${escapeHtml(parsed.group_name || "")}${escapeHtml(styleTxt)}${escapeHtml(
        refTxt
      )}</span>
            </label>
            <span class="res-status-tag ${status}">${statusText}</span>
          </div>
          ${bodyHtml}
          ${holdingHtml}
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll('input[type="radio"][data-row-idx]').forEach((radio) => {
    radio.addEventListener("change", () => {
      const idx = radio.dataset.rowIdx;
      const chk = listEl.querySelector(`.res-row-chk[data-row-idx="${idx}"]`);
      if (chk) chk.checked = true;
      updateConfirmImportBtn();
    });
  });

  listEl.querySelectorAll(".res-row-chk").forEach((chk) => {
    chk.addEventListener("change", updateConfirmImportBtn);
  });

  wrap.classList.remove("hidden");
  updateConfirmImportBtn();
}

export function updateConfirmImportBtn() {
  const chks = Array.from(document.querySelectorAll("#resolve-list .res-row-chk"));
  const anyChecked = chks.some((c) => c.checked);
  $("btn-confirm-import").disabled = !anyChecked;
}

export async function handleConfirmImport({ onReloadDashboard } = {}) {
  const pool = $("import-pool").value;
  const defaultGroup = $("import-default-group").value.trim();
  const autoFetch = $("import-auto-fetch").checked;
  const rows = Array.from(document.querySelectorAll("#resolve-list .res-row"));

  const payloadItems = [];
  for (const rowEl of rows) {
    const idx = Number(rowEl.dataset.resIdx);
    const chk = rowEl.querySelector(".res-row-chk");
    if (!chk || !chk.checked) continue;

    const res = state.resolveResults[idx];
    const parsed = res.parsed || {};
    let mhn = "";
    let labelCn = "";

    if (res.status === "matched" && res.match) {
      mhn = res.match.marketHashName;
      labelCn = res.match.name || mhn;
    } else if (res.status === "ambiguous") {
      const picked = rowEl.querySelector(`input[name="cand-pick-${idx}"]:checked`);
      if (!picked) {
        showToast(`第 ${idx + 1} 条存在多个候选，请先单选具体磨损/款式后再导入。`, "warn");
        return;
      }
      const cand = (res.candidates || [])[Number(picked.value)];
      if (!cand) continue;
      mhn = cand.marketHashName;
      labelCn = cand.name || mhn;
    } else {
      const nfMhn = rowEl.querySelector(`[data-nf-mhn="${idx}"]`)?.value.trim() || "";
      const nfLabel = rowEl.querySelector(`[data-nf-label="${idx}"]`)?.value.trim() || "";
      if (!nfMhn) {
        showToast(`第 ${idx + 1} 条未命中，请手填 marketHashName 或取消勾选。`, "warn");
        return;
      }
      mhn = nfMhn;
      labelCn = nfLabel || nfMhn;
    }

    const itemObj = {
      pool,
      group_name: parsed.group_name || defaultGroup || (pool === "holding" ? "我的持仓" : "默认观察"),
      label_cn: labelCn,
      market_hash_name: mhn,
      special_style: parsed.special_style || "",
      note_ref_price: parsed.note_ref_price ?? null,
    };

    if (pool === "holding") {
      const costRaw = Number(rowEl.querySelector(`[data-imp-cost="${idx}"]`)?.value);
      const qtyRaw = Number(rowEl.querySelector(`[data-imp-qty="${idx}"]`)?.value || 1);
      if (!costRaw || costRaw <= 0) {
        showToast(`持仓项「${labelCn}」的买入成本必须大于 0。`, "warn");
        return;
      }
      if (!Number.isInteger(qtyRaw) || qtyRaw < 1) {
        showToast(`持仓项「${labelCn}」的数量必须为 >= 1 的整数。`, "warn");
        return;
      }
      itemObj.cost_price = costRaw;
      itemObj.quantity = qtyRaw;
      itemObj.purchased_at = Math.floor(Date.now() / 1000);
    }

    payloadItems.push(itemObj);
  }

  if (!payloadItems.length) {
    showToast("请至少勾选一条待导入饰品。", "warn");
    return;
  }

  const btn = $("btn-confirm-import");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/items/import", {
      method: "POST",
      body: { items: payloadItems, auto_fetch: autoFetch },
    });
    showToast(res.fetch_note || `成功导入 ${res.count} 条饰品`, res.quota_exceeded ? "warn" : "success", 4500);
    closeModal("modal-import");
    if (pool === "holding") state.activePool = "holding";
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard((res.imported_ids && res.imported_ids[0]) || state.selectedItemId);
    }
  } catch (err) {
    showToast(`导入失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

// ---------- 转持仓 / 编辑弹窗 (#modal-item-edit) ----------
export function openItemEditModal(item, mode) {
  closeAllGroupComboboxes();
  $("edit-item-id").value = String(item.id);
  $("edit-mode").value = mode;
  $("edit-error-msg").classList.add("hidden");
  $("edit-item-caption").textContent = `${item.label_cn} (${item.market_hash_name})`;

  const isHolding = mode === "to-holding" || item.pool === "holding";
  $("item-edit-title").textContent = mode === "to-holding" ? "转入持仓池 (T+7 跟踪)" : "编辑饰品参数与提醒价";
  $("edit-holding-fields").classList.toggle("hidden", !isHolding);
  $("edit-purchased-group").classList.toggle("hidden", !isHolding);

  $("edit-group-name").value = item.group_name || "";
  $("edit-ref-price").value = item.note_ref_price ?? "";
  $("edit-cost-price").value = item.cost_price ?? (mode === "to-holding" ? item.current_price ?? "" : "");
  $("edit-quantity").value = item.quantity || 1;
  $("edit-purchased-at").value = toDatetimeLocalValue(item.purchased_at || Math.floor(Date.now() / 1000));
  $("edit-alert-low").value = item.alert_low ?? "";
  $("edit-alert-high").value = item.alert_high ?? "";
  $("edit-user-note").value = item.user_note || "";

  openModal("modal-item-edit");
}

export async function handleSaveItemEdit({ onReloadDashboard } = {}) {
  const itemId = Number($("edit-item-id").value);
  const mode = $("edit-mode").value;
  const errEl = $("edit-error-msg");
  errEl.classList.add("hidden");

  const showErr = (msg) => {
    errEl.textContent = msg;
    errEl.classList.remove("hidden");
  };

  const alertLowRaw = $("edit-alert-low").value.trim();
  const alertHighRaw = $("edit-alert-high").value.trim();
  const alertLow = alertLowRaw ? Number(alertLowRaw) : null;
  const alertHigh = alertHighRaw ? Number(alertHighRaw) : null;
  if (alertLow !== null && alertLow <= 0) return showErr("低吸提醒下轨必须大于 0。");
  if (alertHigh !== null && alertHigh <= 0) return showErr("止盈提醒上轨必须大于 0。");
  if (alertLow !== null && alertHigh !== null && alertLow >= alertHigh) {
    return showErr("低吸提醒下轨必须小于止盈提醒上轨。");
  }

  const groupName = $("edit-group-name").value.trim();
  const refRaw = $("edit-ref-price").value.trim();
  const noteRef = refRaw ? Number(refRaw) : null;
  const userNote = $("edit-user-note").value.trim();

  try {
    if (mode === "to-holding") {
      const costVal = Number($("edit-cost-price").value);
      const qtyVal = Number($("edit-quantity").value || 1);
      if (!costVal || costVal <= 0) return showErr("买入成本单价必须大于 0。");
      if (!Number.isInteger(qtyVal) || qtyVal < 1) return showErr("持仓数量必须为 >= 1 的整数。");

      const patStr = $("edit-purchased-at").value;
      const purchasedAt = patStr ? Math.floor(new Date(patStr).getTime() / 1000) : Math.floor(Date.now() / 1000);

      const res = await apiFetch(`/api/items/${itemId}/to-holding`, {
        method: "POST",
        body: {
          cost_price: costVal,
          quantity: qtyVal,
          purchased_at: purchasedAt,
          user_note: userNote,
        },
      });
      const newId = res.item && res.item.id;
      if (newId && (alertLow !== null || alertHigh !== null || groupName)) {
        const extra = { alert_low: alertLow, alert_high: alertHigh };
        if (groupName) extra.group_name = groupName;
        await apiFetch(`/api/items/${newId}`, { method: "PATCH", body: extra });
      }
      closeModal("modal-item-edit");
      state.activePool = "holding";
      showToast("已成功转入持仓池并开启 T+7 锁定计算。", "success");
      if (typeof onReloadDashboard === "function") await onReloadDashboard(newId || itemId);
      return;
    }

    const isHoldingVisible = !$("edit-holding-fields").classList.contains("hidden");
    const patchBody = {
      group_name: groupName,
      note_ref_price: noteRef,
      alert_low: alertLow,
      alert_high: alertHigh,
      user_note: userNote,
    };
    if (isHoldingVisible) {
      const costVal = Number($("edit-cost-price").value);
      const qtyVal = Number($("edit-quantity").value || 1);
      if (!costVal || costVal <= 0) return showErr("持仓成本单价必须大于 0。");
      if (!Number.isInteger(qtyVal) || qtyVal < 1) return showErr("持仓数量必须为 >= 1 的整数。");
      const patStr = $("edit-purchased-at").value;
      patchBody.cost_price = costVal;
      patchBody.quantity = qtyVal;
      if (patStr) {
        patchBody.purchased_at = Math.floor(new Date(patStr).getTime() / 1000);
      }
    }

    await apiFetch(`/api/items/${itemId}`, { method: "PATCH", body: patchBody });
    closeModal("modal-item-edit");
    showToast("参数与提醒设置已更新。", "success");
    if (typeof onReloadDashboard === "function") await onReloadDashboard(itemId);
  } catch (err) {
    showErr(err.message);
  }
}

// ---------- 系统设置弹窗 (#modal-settings，含 Gap-5 新字段与 Webhook 脱敏适配) ----------
export function renderSchedulerStatus(st) {
  const box = $("settings-scheduler-status");
  if (!box) return;
  if (!st) {
    box.className = "scheduler-status-box mono";
    box.textContent = "巡检状态：暂未获取到后台调度器信息。";
    return;
  }

  const lines = [];
  const statusTag = st.paused_due_to_quota
    ? "⚠ 已触发配额/鉴权熔断暂停"
    : st.enabled
    ? st.running
      ? "运行中（按周期自动巡检）"
      : "已开启（待调度）"
    : "已关闭（手动刷新模式）";

  lines.push(
    `巡检状态：${statusTag} ｜ 间隔：${st.interval_min || 60} 分钟 ｜ API Key：${
      st.has_api_key ? "已配置" : "未配置（将跳过远程请求）"
    }`
  );
  lines.push(
    `上次执行：${st.last_run_at ? fmtTs(st.last_run_at, true) : "--"} ｜ 下次预计：${
      st.next_run_at ? fmtTs(st.next_run_at, true) : "--"
    }`
  );
  if (st.last_error) {
    lines.push(`最近异常/熔断原因：${st.last_error}`);
  }

  box.className = `scheduler-status-box mono ${st.paused_due_to_quota || st.last_error ? "scheduler-warn" : ""}`;
  box.innerHTML = lines.map((l) => escapeHtml(l)).join("<br/>");
}

function updateWebhookStatusDisplay(hasWebhook, maskedWebhook) {
  const statusEl = $("settings-webhook-status");
  const inputEl = $("settings-webhook-url");
  const clearBtn = $("btn-clear-webhook");

  state.settingsHasWebhook = Boolean(hasWebhook);
  state.settingsMaskedWebhook = maskedWebhook || "";
  state.settingsClearWebhookRequested = false;

  if (statusEl) {
    if (hasWebhook) {
      statusEl.textContent = `当前状态：已配置 (${maskedWebhook || "****"}) · 留空保存将保留原配置`;
      statusEl.className = "key-status-line mono";
    } else {
      statusEl.textContent = "当前状态：未配置推送 Webhook";
      statusEl.className = "hint-text mono";
    }
  }
  if (inputEl) {
    inputEl.value = "";
    inputEl.placeholder = hasWebhook
      ? `已配置 (${maskedWebhook || "****"})，留空保留原地址，输入新 URL 则更新`
      : "https://open.feishu.cn/open-apis/bot/v2/hook/... 或 feishu://token 或 dingtalk://token?secret=SEC...";
  }
  if (clearBtn) {
    clearBtn.classList.toggle("hidden", !hasWebhook);
  }
}

export function renderQuotaDashboardInSettings(q) {
  const sumEl = $("settings-quota-summary");
  const epEl = $("settings-quota-endpoints");
  if (!sumEl || !epEl) return;
  if (!q) {
    sumEl.textContent = "暂未获取到今日配额日志统计。";
    epEl.innerHTML = "";
    return;
  }
  const used = Number(q.today_quota_cost || 0);
  const budget = Number(q.daily_quota_budget || 200);
  const pct = budget > 0 ? Math.min(100, (used / budget) * 100) : 0;
  const cd = Number(q.batch_cooldown_remaining_sec || 0);
  sumEl.innerHTML = `今日 (${escapeHtml(q.today_date || "--")})：已耗 <b>${used}/${budget}</b> (${pct.toFixed(
    1
  )}%) ｜ 总调用 ${q.today_total_calls ?? 0} 次 ｜ 错误 ${q.today_errors ?? 0}（429/配额 ${
    q.today_quota_errors ?? 0
  }） ｜ Batch 冷却：${cd > 0 ? `${cd}s` : "已就绪"}`;

  const eps = Array.isArray(q.by_endpoint) ? q.by_endpoint : [];
  if (!eps.length) {
    epEl.innerHTML = '<span class="hint-text">今日暂无远程 API 调用记录</span>';
    return;
  }
  epEl.innerHTML = eps
    .slice(0, 6)
    .map(
      (e) =>
        `<span class="quota-ep-pill">${escapeHtml(e.endpoint)} · ${e.calls}次 (${e.quota_cost}配额)</span>`
    )
    .join("");
}

export async function openSettingsModal({ onSyncDesktopNotifyUi } = {}) {
  $("settings-error-msg").classList.add("hidden");
  $("settings-webhook-test-result")?.classList.add("hidden");
  $("settings-ai-test-result")?.classList.add("hidden");
  if ($("settings-meta-sync-result")) $("settings-meta-sync-result").textContent = "";
  if ($("settings-restore-result")) $("settings-restore-result").textContent = "";

  try {
    const [cfg, sched, quota] = await Promise.all([
      apiFetch("/api/settings"),
      apiFetch("/api/scheduler/status").catch(() => null),
      apiFetch("/api/quota?days=7").catch(() => null),
    ]);
    $("settings-key-status").textContent = cfg.has_api_key
      ? `当前状态：已配置 (${cfg.masked_api_key})`
      : "当前状态：未配置（当前仅使用本地种子与离线缓存）";
    $("settings-api-key").value = "";
    $("settings-fee-rate").value = cfg.fee_rate ?? 0.02;
    if ($("settings-fee-cap")) {
      $("settings-fee-cap").value = cfg.fee_cap_cny ?? 0;
    }
    if ($("settings-t7-rule")) {
      const rule = cfg.t7_rule === "exact_168h" ? "exact_168h" : "steam_midnight";
      $("settings-t7-rule").value = rule;
    }
    if ($("settings-initial-capital")) {
      $("settings-initial-capital").value = cfg.initial_capital ?? 0;
    }
    $("settings-horizon").value = cfg.horizon || "swing";

    // 适配脱敏 Webhook 返回：优先读取 has_webhook + masked_webhook_url
    const hasHook = cfg.has_webhook !== undefined ? Boolean(cfg.has_webhook) : Boolean(cfg.webhook_url);
    const maskedHook = cfg.masked_webhook_url || (cfg.webhook_url ? "****" : "");
    updateWebhookStatusDisplay(hasHook, maskedHook);

    $("settings-auto-refresh-enabled").checked = Boolean(cfg.auto_refresh_enabled);
    if ($("settings-auto-signal-alerts")) {
      $("settings-auto-signal-alerts").checked = Boolean(cfg.auto_signal_alerts_enabled);
    }
    if ($("settings-scheduler-digest")) {
      $("settings-scheduler-digest").checked = Boolean(cfg.scheduler_digest_enabled);
    }
    const iv = String(cfg.auto_refresh_interval_min || 60);
    $("settings-auto-refresh-interval").value = ["30", "60", "120"].includes(iv) ? iv : "60";
    $("settings-proxy-url").value = cfg.proxy_url ?? "http://127.0.0.1:7897";
    $("settings-color-scheme").value = cfg.color_scheme || "cn_red_up";
    $("settings-show-boll").checked = Boolean(cfg.show_boll);
    $("settings-show-cone").checked = Boolean(cfg.show_cone);

    if ($("settings-daily-quota-budget")) $("settings-daily-quota-budget").value = cfg.daily_quota_budget ?? 200;
    if ($("settings-priority-groups")) {
      $("settings-priority-groups").value = cfg.refresh_priority_groups ?? "核心观察,我的持仓";
    }
    if ($("settings-quota-auto-downgrade")) {
      $("settings-quota-auto-downgrade").checked = cfg.quota_auto_downgrade !== false;
    }
    if ($("settings-show-events")) {
      $("settings-show-events").checked = cfg.show_market_events !== false;
    }
    if ($("settings-alert-sound")) {
      $("settings-alert-sound").checked = cfg.alert_sound_enabled !== false;
    }

    if ($("settings-ai-provider")) {
      $("settings-ai-provider").value = cfg.ai_provider || "deepseek";
    }
    if ($("settings-ai-base-url")) {
      $("settings-ai-base-url").value = cfg.ai_base_url || "";
    }
    if ($("settings-ai-model")) {
      $("settings-ai-model").value = cfg.ai_model || "";
    }
    updateAiKeyStatusDisplay(Boolean(cfg.has_ai_api_key), cfg.masked_ai_api_key || "");

    if (typeof onSyncDesktopNotifyUi === "function") {
      onSyncDesktopNotifyUi();
    } else if ($("settings-desktop-notify")) {
      $("settings-desktop-notify").checked = Boolean(state.desktopNotifyEnabled);
    }

    renderSchedulerStatus(sched);
    renderQuotaDashboardInSettings(quota);
    openModal("modal-settings");
  } catch (err) {
    showToast(`读取设置失败：${err.message}`, "error");
  }
}

export function handleDownloadBackup(format = "zip") {
  const fmt = format === "json" ? "json" : "zip";
  const a = document.createElement("a");
  a.href = `/api/admin/backup?format=${fmt}`;
  a.download = `cs2_alpha_backup.${fmt}`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  showToast(`正在下载脱敏 ${fmt.toUpperCase()} 备份文件（绝不含密钥）...`, "info");
}

export async function handleRestoreBackup({ onReloadDashboard } = {}) {
  const fileInput = $("settings-restore-file");
  const statusEl = $("settings-restore-result");
  const file = fileInput && fileInput.files && fileInput.files[0];
  if (!file) {
    showToast("请先选择要恢复的 .zip 或 .json 备份文件。", "warn");
    return;
  }
  if (
    !window.confirm(
      `确认从备份文件「${file.name}」恢复数据吗？系统会先自动热备当前数据库，并保留本机原有 Webhook 与代理设置。`
    )
  ) {
    return;
  }

  try {
    const buf = await file.arrayBuffer();
    const isZip = file.name.toLowerCase().endsWith(".zip");
    const resp = await fetch("/api/admin/restore", {
      method: "POST",
      headers: { "Content-Type": isZip ? "application/zip" : "application/json" },
      body: buf,
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    const counts = data.restored_counts || {};
    const msg = `恢复完成：自选/持仓 ${counts.watchlist ?? 0}、批次 ${counts.holding_lots ?? 0}、平仓 ${counts.closed_trades ?? 0}、事件 ${counts.market_events ?? 0}`;
    if (statusEl) statusEl.textContent = msg;
    if (fileInput) fileInput.value = "";
    showToast(msg, "success", 4500);
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard(null);
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `恢复失败：${err.message}`;
    showToast(`备份恢复失败：${err.message}`, "error");
  }
}

export async function handleTestWebhook() {
  const btn = $("btn-test-webhook");
  const resEl = $("settings-webhook-test-result");
  const hookUrl = $("settings-webhook-url").value.trim();
  if (!resEl) return;

  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "发送中...";
  resEl.classList.add("hidden");

  try {
    // 留空时传 {}，由后端自动使用已持久化保存的 Webhook 地址进行探测
    const body = hookUrl && !hookUrl.includes("****") ? { webhook_url: hookUrl } : {};
    const res = await apiFetch("/api/alerts/test_webhook", {
      method: "POST",
      body,
    });
    resEl.classList.remove("hidden");
    if (res.ok) {
      resEl.className = "webhook-test-result ok";
      resEl.textContent = `测试通知发送成功 [${res.channel || "webhook"}]（HTTP ${res.status_code ?? 200}）：${
        res.message || "已送达"
      }`;
    } else {
      resEl.className = "webhook-test-result fail";
      resEl.textContent = `测试通知发送失败 [${res.channel || "webhook"}]（HTTP ${
        res.status_code ?? "--"
      }）：${res.message || "请检查 Webhook 地址或网络连通性"}`;
    }
  } catch (err) {
    resEl.classList.remove("hidden");
    resEl.className = "webhook-test-result fail";
    resEl.textContent = `测试通知未发出：${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

export async function handleSendDigestNow() {
  const btn = $("btn-send-digest-now");
  const resEl = $("settings-webhook-test-result");
  if (!btn) return;

  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "发送中...";

  try {
    const res = await apiFetch("/api/alerts/send-digest", { method: "POST", body: {} });
    if (resEl) {
      resEl.classList.remove("hidden");
      if (res.ok) {
        resEl.className = "webhook-test-result ok";
        resEl.textContent = `行情简报推送成功 [${res.channel || "webhook"}]（HTTP ${res.status_code ?? 200}）：${
          res.title || "已送达"
        }`;
      } else {
        resEl.className = "webhook-test-result fail";
        resEl.textContent = `行情简报发送失败 [${res.channel || "webhook"}]（HTTP ${res.status_code ?? "--"}）：${
          res.message || "请检查 Webhook 地址或网络连通性"
        }`;
      }
    }
    showToast(res.ok ? "巡检简报已推送至你的多渠道 Webhook！" : `简报发送失败：${res.message || "未知错误"}`, res.ok ? "success" : "error");
  } catch (err) {
    if (resEl) {
      resEl.classList.remove("hidden");
      resEl.className = "webhook-test-result fail";
      resEl.textContent = `简报未发出：${err.message}`;
    }
    showToast(`简报未发出：${err.message}`, "warn");
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

export async function handleSyncMetadata({ onReloadDashboard } = {}) {
  const btn = $("btn-sync-metadata");
  const statusEl = $("settings-meta-sync-result");
  const proxyUrl = $("settings-proxy-url").value.trim();
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "同步中...";
  if (statusEl) statusEl.textContent = "正在拉取 ByMykel 图鉴与收藏品库...";

  try {
    const res = await apiFetch("/api/metadata/sync", {
      method: "POST",
      body: { proxy_url: proxyUrl, force_network: true },
    });
    if (statusEl) {
      statusEl.textContent = res.ok
        ? `同步完成：${res.synced_count ?? 0} 款图鉴（来源 ${res.source || "--"}）`
        : `同步降级（${res.source || "offline"}），已保留本地数据`;
    }
    showToast("ByMykel 元数据同步完成，正在刷新看板...", "success");
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard(state.selectedItemId);
    }
  } catch (err) {
    if (statusEl) statusEl.textContent = `同步失败：${err.message}`;
    showToast(`元数据同步失败：${err.message}`, "warn");
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

export async function handleSaveSettings({ onReloadDashboard, onSyncHorizonButtons, onToggleDesktopNotify } = {}) {
  const errEl = $("settings-error-msg");
  errEl.classList.add("hidden");

  const feeVal = Number($("settings-fee-rate").value);
  if (Number.isNaN(feeVal) || feeVal < 0 || feeVal > 0.25) {
    errEl.textContent = "综合卖出费率必须在 0.00 ~ 0.25 之间。";
    errEl.classList.remove("hidden");
    return;
  }

  const feeCapRaw = $("settings-fee-cap") ? $("settings-fee-cap").value.trim() : "0";
  const feeCapVal = feeCapRaw === "" ? 0 : Number(feeCapRaw);
  if (!Number.isFinite(feeCapVal) || feeCapVal < 0) {
    errEl.textContent = "单件手续费封顶上限必须为 >= 0 的有效数字（0 表示不封顶）。";
    errEl.classList.remove("hidden");
    return;
  }

  const initCapRaw = $("settings-initial-capital") ? $("settings-initial-capital").value.trim() : "0";
  const initCapVal = initCapRaw === "" ? 0 : Number(initCapRaw);
  if (!Number.isFinite(initCapVal) || initCapVal < 0) {
    errEl.textContent = "复盘账本初始本金必须为 >= 0 的有效数字（0 表示自动兜底）。";
    errEl.classList.remove("hidden");
    return;
  }

  const t7RuleVal = $("settings-t7-rule") ? $("settings-t7-rule").value : "steam_midnight";
  if (t7RuleVal !== "steam_midnight" && t7RuleVal !== "exact_168h") {
    errEl.textContent = "不支持的 T+7 解锁计算规则。";
    errEl.classList.remove("hidden");
    return;
  }

  const quotaBudgetRaw = $("settings-daily-quota-budget") ? $("settings-daily-quota-budget").value.trim() : "200";
  const quotaBudgetVal = Number(quotaBudgetRaw || 200);
  if (!Number.isInteger(quotaBudgetVal) || quotaBudgetVal < 1 || quotaBudgetVal > 100000) {
    errEl.textContent = "每日配额预算必须为 1 ~ 100000 之间的整数。";
    errEl.classList.remove("hidden");
    return;
  }

  const payload = {
    api_key: $("settings-api-key").value.trim(),
    fee_rate: feeVal,
    fee_cap_cny: feeCapVal,
    t7_rule: t7RuleVal,
    initial_capital: initCapVal,
    horizon: $("settings-horizon").value,
    auto_refresh_enabled: $("settings-auto-refresh-enabled").checked,
    auto_signal_alerts_enabled: Boolean($("settings-auto-signal-alerts")?.checked ?? false),
    scheduler_digest_enabled: Boolean($("settings-scheduler-digest")?.checked ?? false),
    auto_refresh_interval_min: Number($("settings-auto-refresh-interval").value || 60),
    proxy_url: $("settings-proxy-url").value.trim(),
    color_scheme: $("settings-color-scheme").value,
    show_boll: $("settings-show-boll").checked,
    show_cone: $("settings-show-cone").checked,
    daily_quota_budget: quotaBudgetVal,
    refresh_priority_groups: ($("settings-priority-groups")?.value || "核心观察,我的持仓").trim(),
    quota_auto_downgrade: Boolean($("settings-quota-auto-downgrade")?.checked ?? true),
    show_market_events: Boolean($("settings-show-events")?.checked ?? true),
    alert_sound_enabled: Boolean($("settings-alert-sound")?.checked ?? true),
    ai_provider: $("settings-ai-provider")?.value || "deepseek",
    ai_base_url: $("settings-ai-base-url")?.value.trim() || "",
    ai_model: $("settings-ai-model")?.value.trim() || "",
  };

  const rawAiKeyInput = $("settings-ai-api-key")?.value.trim() || "";
  if (state.settingsClearAiKeyRequested) {
    payload.clear_ai_api_key = true;
  } else if (rawAiKeyInput && !rawAiKeyInput.includes("****")) {
    payload.ai_api_key = rawAiKeyInput;
  }

  // 脱敏保护：留空或输入含 **** 掩码时绝不覆盖原 Webhook；仅输入新 URL 或显式点击清除时才提交
  const rawHookInput = $("settings-webhook-url").value.trim();
  if (state.settingsClearWebhookRequested) {
    payload.webhook_url = "";
  } else if (rawHookInput && !rawHookInput.includes("****")) {
    payload.webhook_url = rawHookInput;
  }

  try {
    cancelPendingChartSettingSync();
    const saved = await apiFetch("/api/settings", { method: "POST", body: payload });
    state.horizon = saved.horizon || state.horizon;
    state.showBoll = Boolean(saved.show_boll);
    state.showCone = Boolean(saved.show_cone);
    state.showMarketEvents = saved.show_market_events !== false;
    state.alertSoundEnabled = saved.alert_sound_enabled !== false;
    saveChartPrefs();
    syncToolbarFromSettings();
    applyColorScheme(saved.color_scheme);
    if (typeof onSyncHorizonButtons === "function") onSyncHorizonButtons();

    if ($("settings-desktop-notify") && typeof onToggleDesktopNotify === "function") {
      const wantDesktop = Boolean($("settings-desktop-notify").checked);
      if (wantDesktop !== state.desktopNotifyEnabled) {
        await onToggleDesktopNotify(wantDesktop);
      }
    }

    closeModal("modal-settings");
    showToast("系统设置已保存（含 T+7 规则、手续费封顶与推送配置）。", "success");
    if (typeof onReloadDashboard === "function") {
      await onReloadDashboard(state.selectedItemId);
    }
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
}
