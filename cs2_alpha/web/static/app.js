/**
 * CS2 Alpha 本地量化投研终端 · 零构建原生 ES Module 入口文件
 *
 * 架构说明：
 * - index.html 通过 <script type="module" src="/static/app.js?v=4.0"></script> 加载本入口；
 * - 所有前端逻辑拆分为无构建、无循环依赖的浏览器原生 ES Modules（./js/*.js）：
 *   1. ./js/state.js    —— 全局状态、图表主题常量与 localStorage 偏好持久化
 *   2. ./js/utils.js    —— 格式化、HTML 转义、图鉴占位图与通用弹窗/Combobox 辅助
 *   3. ./js/api.js      —— fetch 封装、Toast 通知与 show_boll/show_cone 300ms 防抖同步
 *   4. ./js/charts.js   —— ECharts 主图、BOLL、概率锥、MACD/RSI/筹码供需与 HUD 联动
 *   5. ./js/pk_radar.js —— 同屏横向 PK 对比工作台与跨平台异动雷达弹窗
 *   6. ./js/ledger.js   —— Half-Kelly 动态仓位计算、平仓结算与复盘账本弹窗
 *   7. ./js/modals.js   —— 大盘 K 线诊断、批量导入、参数编辑与系统设置（含脱敏/T+7/封顶费）
 *   8. ./js/sse.js      —— /api/events SSE 实时同步、指数退避重连与 60s 降级轮询
 *   9. ./js/main.js     —— 观察池多维筛选/批量操作、主控加载流与 DOM 事件总装配
 */

import { initApp } from "./js/main.js";

function bootstrapTerminal() {
  initApp();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bootstrapTerminal, { once: true });
} else {
  bootstrapTerminal();
}

export { initApp };
