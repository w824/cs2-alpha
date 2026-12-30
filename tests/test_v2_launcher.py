"""CS2 Alpha 一键智能启动器与批处理脚本测试。"""

from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from cs2_alpha import launcher

ROOT_DIR = Path(__file__).resolve().parents[1]


class TestLauncher(unittest.TestCase):
    def test_is_cs2_alpha_running_bypasses_proxies_and_checks_health(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"ok": True, "app": "cs2_alpha", "version": "2.0.0"}

        with patch("cs2_alpha.launcher.requests.get", return_value=mock_resp) as mock_get:
            ok = launcher.is_cs2_alpha_running("127.0.0.1", 8765)

        self.assertTrue(ok)
        mock_get.assert_called_once()
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs.get("proxies"), {"http": None, "https": None})

        # 非 cs2_alpha 服务或缺少 app 标识必须返回 False
        other_resp = MagicMock()
        other_resp.status_code = 200
        other_resp.json.return_value = {"ok": True, "app": "other_service", "version": "1.0.0"}
        with patch("cs2_alpha.launcher.requests.get", return_value=other_resp):
            self.assertFalse(launcher.is_cs2_alpha_running("127.0.0.1", 8765))

        no_app_resp = MagicMock()
        no_app_resp.status_code = 200
        no_app_resp.json.return_value = {"ok": True, "version": "1.0.0"}
        with patch("cs2_alpha.launcher.requests.get", return_value=no_app_resp):
            self.assertFalse(launcher.is_cs2_alpha_running("127.0.0.1", 8765))

    def test_run_launcher_reuses_existing_instance_without_starting_server(self) -> None:
        opened: list[tuple[str, str]] = []
        server_called = False

        def fake_open(url: str, mode: str) -> str:
            opened.append((url, mode))
            return mode

        def fake_server(*_args, **_kwargs) -> None:
            nonlocal server_called
            server_called = True

        with patch("cs2_alpha.launcher.is_cs2_alpha_running", return_value=True):
            rc = launcher.run_launcher(
                host="127.0.0.1",
                port=8765,
                mode="app",
                dry_run=False,
                server_runner=fake_server,
                open_fn=fake_open,
            )

        self.assertEqual(rc, 0)
        self.assertFalse(server_called)
        self.assertEqual(opened, [("http://127.0.0.1:8765", "app")])

    def test_pick_available_port_skips_occupied_socket(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        occupied_port = sock.getsockname()[1]
        try:
            picked = launcher.pick_available_port("127.0.0.1", occupied_port, max_scan=10)
            self.assertGreater(picked, occupied_port)
            self.assertLessEqual(picked, occupied_port + 10)
        finally:
            sock.close()

    def test_open_ui_app_mode_and_fallback_to_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_edge = Path(tmp) / "msedge.exe"
            fake_edge.write_bytes(b"")
            with patch("cs2_alpha.launcher.subprocess.Popen") as mock_popen:
                actual = launcher.open_ui(
                    "http://127.0.0.1:8765",
                    mode="app",
                    browser_paths=[fake_edge],
                )
            self.assertEqual(actual, "app")
            mock_popen.assert_called_once()
            cmd_arg = mock_popen.call_args[0][0]
            self.assertEqual(cmd_arg[0], str(fake_edge))
            self.assertEqual(cmd_arg[1], "--app=http://127.0.0.1:8765")

        # 当不存在可用 Chromium 可执行文件时，自动回退默认浏览器
        with (
            patch("cs2_alpha.launcher.find_app_browser_candidates", return_value=[]),
            patch("cs2_alpha.launcher.os.startfile", create=True) as mock_startfile,
            patch("cs2_alpha.launcher.webbrowser.open") as mock_wb,
        ):
            actual_fb = launcher.open_ui("http://127.0.0.1:8765", mode="app")
            self.assertEqual(actual_fb, "browser")
            self.assertTrue(mock_startfile.called or mock_wb.called)

    def test_batch_launchers_exist_pure_ascii_and_no_utf8_bom(self) -> None:
        bat_files = [
            "一键启动CS2看板.bat",
            "一键启动CS2看板(独立窗口).bat",
            "start_dashboard.bat",
            "创建桌面快捷方式.bat",
            "停止CS2看板服务.bat",
        ]
        for fname in bat_files:
            path = ROOT_DIR / fname
            self.assertTrue(path.exists(), f"缺少启动脚本: {fname}")
            raw = path.read_bytes()
            self.assertGreater(len(raw), 10, f"启动脚本内容为空: {fname}")
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{fname} 不应包含 UTF-8 BOM")
            # 确保批处理文件为纯 ASCII，避免不同 Windows 代码页解析乱码
            raw.decode("ascii")

    def test_stale_server_detected_and_restarted_when_code_updated(self) -> None:
        # 1) 旧版无 code_mtime_ns（或较小 mtime）且优雅停机未生效时，触发安全结束旧 Python PID 并等待端口释放
        with (
            patch(
                "cs2_alpha.launcher.get_running_health",
                return_value={"ok": True, "version": "1.0.0"},
            ),
            patch("cs2_alpha.launcher._request_graceful_shutdown", return_value=False),
            patch("cs2_alpha.launcher._find_listening_pid_on_port", return_value=98765),
            patch("cs2_alpha.launcher._terminate_stale_python_pid", return_value=True) as mock_term,
            patch("cs2_alpha.launcher._is_port_bindable", return_value=True),
        ):
            restarted = launcher.restart_if_stale_or_requested("127.0.0.1", 8765)
            self.assertTrue(restarted)
            mock_term.assert_called_once_with(98765)

        # 2) 旧版返回了较小的 code_mtime_ns + pid，直接优先使用返回的 pid
        with (
            patch("cs2_alpha.launcher.compute_local_code_mtime_ns", return_value=2000),
            patch(
                "cs2_alpha.launcher.get_running_health",
                return_value={"ok": True, "version": "2.0.0", "pid": 54321, "code_mtime_ns": 1000},
            ),
            patch("cs2_alpha.launcher._request_graceful_shutdown", return_value=False),
            patch("cs2_alpha.launcher._terminate_stale_python_pid", return_value=True) as mock_term2,
            patch("cs2_alpha.launcher._is_port_bindable", return_value=True),
        ):
            restarted2 = launcher.restart_if_stale_or_requested("127.0.0.1", 8765)
            self.assertTrue(restarted2)
            mock_term2.assert_called_once_with(54321)

        # 3) 已是最新代码且 force_restart=False 时不重启，直接复用
        with (
            patch("cs2_alpha.launcher.compute_local_code_mtime_ns", return_value=2000),
            patch(
                "cs2_alpha.launcher.get_running_health",
                return_value={"ok": True, "version": "2.0.0", "pid": 54321, "code_mtime_ns": 2000},
            ),
            patch("cs2_alpha.launcher._terminate_stale_python_pid") as mock_term3,
        ):
            restarted3 = launcher.restart_if_stale_or_requested("127.0.0.1", 8765, force_restart=False)
            self.assertFalse(restarted3)
            mock_term3.assert_not_called()

    def test_create_desktop_shortcut_uses_resolved_desktop_dir(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            redirected_desktop = Path(td) / "CustomDesktop"
            redirected_desktop.mkdir(parents=True, exist_ok=True)
            with (
                patch("cs2_alpha.launcher._resolve_windows_desktop_dir", return_value=redirected_desktop),
                patch("cs2_alpha.launcher._resolve_silent_pythonw", return_value=r"C:\Windows\pyw.exe"),
            ):
                lnk_path = launcher.create_desktop_shortcut(app_mode=True, silent=True)
            self.assertEqual(lnk_path.parent, redirected_desktop)
            self.assertTrue(lnk_path.exists())

    def test_ensure_utf8_stdio_redirects_none_streams_for_pyw(self) -> None:
        import sys
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            log_file = Path(td) / "silent.log"
            orig_out, orig_err = sys.stdout, sys.stderr
            try:
                sys.stdout = None
                sys.stderr = None
                launcher._ensure_utf8_stdio(log_path=log_file)
                self.assertIsNotNone(sys.stdout)
                self.assertIsNotNone(sys.stderr)
                print("silent_hello")
                sys.stdout.flush()
            finally:
                if sys.stdout is not None and sys.stdout is not orig_out:
                    sys.stdout.close()
                sys.stdout, sys.stderr = orig_out, orig_err
            self.assertIn("silent_hello", log_file.read_text(encoding="utf-8"))

    def test_stop_running_server_sends_shutdown_to_active_port(self) -> None:
        ok_resp = MagicMock(status_code=200)
        with (
            patch("cs2_alpha.launcher.resolve_default_port", return_value=8765),
            patch("cs2_alpha.launcher.is_cs2_alpha_running", side_effect=lambda _h, p: p == 8766),
            patch("cs2_alpha.launcher.requests.post", return_value=ok_resp) as mock_post,
        ):
            rc = launcher.stop_running_server("127.0.0.1", None, max_scan=3)
        self.assertEqual(rc, 0)
        mock_post.assert_called_once()
        self.assertIn("http://127.0.0.1:8766/api/admin/shutdown", mock_post.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
