"""V3.0 M4 回归测试：前端零构建 ES Modules、静态路由与 UI 交互契约校验。"""

from __future__ import annotations

import gc
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Set
from unittest import mock

from starlette.testclient import TestClient

from cs2_alpha.data.db import Database
from cs2_alpha.server import STATIC_DIR, create_app

_JS_FILES = (
    "state.js",
    "utils.js",
    "api.js",
    "events_calendar.js",
    "charts.js",
    "pk_radar.js",
    "ledger.js",
    "holding_pnl.js",
    "portfolio.js",
    "backtest.js",
    "modals.js",
    "sse.js",
    "main.js",
)


def _extract_exported_names(js_text: str) -> Set[str]:
    """提取 ES Module 中所有显式 export 的符号名（function/const/let/var/class 与 export { ... }）。"""
    names: Set[str] = set()
    for m in re.finditer(
        r"^\s*export\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
        js_text,
        re.MULTILINE,
    ):
        names.add(m.group(1))
    for m in re.finditer(r"export\s*\{([^}]+)\}(?!\s*from)", js_text, re.DOTALL):
        block = m.group(1)
        for item in block.split(","):
            tok = item.strip()
            if not tok:
                continue
            if " as " in tok:
                names.add(tok.split(" as ", 1)[1].strip())
            else:
                names.add(tok)
    return names


class TestV3FrontendStatic(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.env_patch = mock.patch.dict(os.environ, {"STEAMDT_API_KEY": ""}, clear=False)
        self.env_patch.start()
        self.app = create_app(
            db_path=self.tmp_dir / "fe.db",
            env_path=self.tmp_dir / ".env",
            reports_dir=self.tmp_dir / "reports",
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        if self.app is not None:
            getattr(self.app.state, "close_resources", lambda: None)()
        if self.client is not None:
            self.client.close()
        self.client = None
        self.app = None
        gc.collect()
        self.env_patch.stop()
        self._tmp.cleanup()

    # 27. ES Modules 静态路由服务、type="module" 与导入导出符号完整性检查
    def test_frontend_es_modules_served_and_html_module_tag(self) -> None:
        r_html = self.client.get("/")
        self.assertEqual(r_html.status_code, 200)
        html_text = r_html.text
        self.assertRegex(
            html_text,
            r'<script\s+type="module"\s+src="/static/app\.js(?:\?v=[^"]*)?"\s*>\s*</script>',
        )

        # /static/app.js 必须存在且 >= 500B，并作为 ES Module 引入 ./js/main.js
        r_appjs = self.client.get("/static/app.js")
        self.assertEqual(r_appjs.status_code, 200)
        self.assertGreaterEqual(len(r_appjs.content), 500)
        self.assertIn("./js/main.js", r_appjs.text)

        # 全部拆分模块均需可经 /static/js/*.js HTTP 200 获取，并收集导出符号表
        module_exports: dict[Path, Set[str]] = {}
        for fname in _JS_FILES:
            r_mod = self.client.get(f"/static/js/{fname}")
            self.assertEqual(r_mod.status_code, 200, f"模块 /static/js/{fname} 不可访问")
            self.assertGreater(len(r_mod.content), 100)
            mod_path = (STATIC_DIR / "js" / fname).resolve()
            self.assertTrue(mod_path.exists())
            module_exports[mod_path] = _extract_exported_names(r_mod.text)

        # 校验 app.js 与 js/*.js 所有相对 import { ... } from "./..." 均无断链
        all_files = [STATIC_DIR / "app.js"] + [STATIC_DIR / "js" / f for f in _JS_FILES]
        import_re = re.compile(
            r'import\s*\{([^}]+)\}\s*from\s*["\'](\.[^"\']+)["\']',
            re.DOTALL,
        )
        for src_file in all_files:
            src_text = src_file.read_text(encoding="utf-8")
            for m in import_re.finditer(src_text):
                names_raw, rel_path = m.group(1), m.group(2)
                target = (src_file.parent / rel_path).resolve()
                self.assertIn(target, module_exports, f"{src_file.name} 导入不存在的模块 {rel_path}")
                exported = module_exports[target]
                for item in names_raw.split(","):
                    tok = item.strip()
                    if not tok:
                        continue
                    orig_name = tok.split(" as ", 1)[0].strip() if " as " in tok else tok
                    self.assertIn(
                        orig_name,
                        exported,
                        f"{src_file.name} 从 {rel_path} 导入了未导出的符号 '{orig_name}'",
                    )

    # 28. 前端 UI 契约：SSE 实时同步、show_boll/show_cone 防抖同步、多维筛选与批量操作、脱敏设置项
    def test_frontend_ui_contracts_sse_filters_batch_and_sync(self) -> None:
        html_text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        api_js = (STATIC_DIR / "js" / "api.js").read_text(encoding="utf-8")
        sse_js = (STATIC_DIR / "js" / "sse.js").read_text(encoding="utf-8")
        modals_js = (STATIC_DIR / "js" / "modals.js").read_text(encoding="utf-8")
        pk_radar_js = (STATIC_DIR / "js" / "pk_radar.js").read_text(encoding="utf-8")
        main_js = (STATIC_DIR / "js" / "main.js").read_text(encoding="utf-8")

        # 1) index.html 必须存在 SSE 状态徽标、多维筛选、批量操作栏及 V3 新增设置 DOM ID
        required_ids = (
            "sse-status-pill",
            "watch-group-filter",
            "watch-filter-pills",
            "batch-action-bar",
            "batch-group-input",
            "btn-batch-select-all",
            "btn-batch-group",
            "btn-batch-delete",
            "chk-show-boll",
            "chk-show-cone",
            "settings-fee-cap",
            "settings-t7-rule",
            "settings-initial-capital",
            "settings-webhook-status",
            "btn-clear-webhook",
        )
        for dom_id in required_ids:
            self.assertIn(f'id="{dom_id}"', html_text, f"index.html 缺少 DOM ID: {dom_id}")

        for filter_mode in ("all", "not_vetoed", "in_buy_zone", "collection_only"):
            self.assertIn(f'data-wfilter="{filter_mode}"', html_text)
        self.assertIn('value="steam_midnight"', html_text)
        self.assertIn('value="exact_168h"', html_text)

        # 2) SSE 实时流、断线退避重连与 60s /api/health 降级轮询（对齐后端广播 reason）
        self.assertIn('EventSource("/api/events")', sse_js)
        self.assertIn("data_updated", sse_js)
        self.assertIn("scheduler_refresh", sse_js)
        self.assertIn("market_refreshed", sse_js)
        self.assertIn("/api/health", sse_js)
        self.assertIn("60000", sse_js)
        self.assertIn("db_write_version", sse_js)

        # 3) show_boll / show_cone 300ms 防抖双向同步
        self.assertIn("scheduleChartSettingSync", api_js)
        self.assertIn("show_boll", api_js)
        self.assertIn("show_cone", api_js)
        self.assertIn("scheduleChartSettingSync({ show_boll: state.showBoll }, 300)", main_js)
        self.assertIn("scheduleChartSettingSync({ show_cone: state.showCone }, 300)", main_js)

        # 4) 多维筛选与批量删除/改分组接口绑定
        self.assertIn("/api/items/batch-delete", main_js)
        self.assertIn("/api/items/batch-group", main_js)
        self.assertIn("watch-group-filter", main_js)
        self.assertIn("watch-filter-pills", main_js)
        self.assertIn("btn-batch-delete", pk_radar_js)
        self.assertIn("btn-batch-group", pk_radar_js)

        # 5) 设置弹窗适配 has_webhook / masked_webhook_url 掩码保护与 V3 规则字段
        self.assertIn("has_webhook", modals_js)
        self.assertIn("masked_webhook_url", modals_js)
        self.assertIn('!rawHookInput.includes("****")', modals_js)
        self.assertIn("fee_cap_cny", modals_js)
        self.assertIn("t7_rule", modals_js)
        self.assertIn("initial_capital", modals_js)

        # 6) 持仓实时收益（涨跌榜）模块、DOM ID 与 main.js 绑定契约
        for dom_id in (
            "btn-open-holding-pnl",
            "holding-pnl-mini-bar",
            "modal-holding-pnl",
            "hpnl-summary-card",
            "hpnl-list",
        ):
            self.assertIn(f'id="{dom_id}"', html_text, f"index.html 缺少持仓收益 DOM ID: {dom_id}")
        self.assertIn("./holding_pnl.js", main_js)
        self.assertIn("openHoldingPnlModal", main_js)
        self.assertIn("renderHoldingSidebarSummary", main_js)

    # 29. 持仓条目 /api/dashboard 携带轻量 30 日 sparkline_closes 走势字段（最多 30 点，零额外配额）
    def test_dashboard_holdings_include_sparkline_closes(self) -> None:
        db = Database(self.tmp_dir / "fe.db")
        try:
            mhn = "Desert Eagle | Light Rail (Factory New)"
            db.upsert_watchlist_item(
                pool="holding",
                label_cn="沙漠之鹰 | 轻轨 (崭新出厂)",
                market_hash_name=mhn,
                cost_price=92.0,
                quantity=2,
                purchased_at=1760000000,
            )
            pts = [
                {
                    "timestamp": 1760000000 + i * 86400,
                    "open": 90.0 + i * 0.3,
                    "close": 90.0 + i * 0.35,
                    "high": 91.0 + i * 0.35,
                    "low": 89.5 + i * 0.3,
                }
                for i in range(40)
            ]
            db.save_kline(mhn, "YOUPIN", "day", pts)
            db.save_price_snapshot(
                mhn,
                [
                    {
                        "platform": "YOUPIN",
                        "sellPrice": 103.4,
                        "sellCount": 320,
                        "biddingPrice": 99.5,
                        "biddingCount": 140,
                    }
                ],
                captured_at=1760000000 + 40 * 86400,
            )
        finally:
            db.close()

        resp = self.client.get("/api/dashboard?pool=holding")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        holdings = data.get("holdings") or []
        self.assertEqual(len(holdings), 1)
        spark = holdings[0].get("sparkline_closes")
        self.assertIsInstance(spark, list)
        self.assertGreater(len(spark), 1)
        self.assertLessEqual(len(spark), 30)
        self.assertTrue(all(isinstance(x, (int, float)) and x > 0 for x in spark))


if __name__ == "__main__":
    unittest.main()
