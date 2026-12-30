"""F8：CS2 Alpha Windows 零依赖系统托盘启动器（优先 pystray，否则内联 PowerShell NotifyIcon）。"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

from cs2_alpha.launcher import (
    DEFAULT_HOST,
    get_running_health,
    resolve_default_port,
    run_launcher,
)


def _post_local_action(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return False, str(exc)


def _run_powershell_tray(host: str, port: int) -> int:
    """在未安装 pystray 时使用 Windows 原生 System.Windows.Forms.NotifyIcon 常驻托盘。"""
    base_url = f"http://{host}:{port}"
    ps_script = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$notifyIcon = New-Object System.Windows.Forms.NotifyIcon
$notifyIcon.Icon = [System.Drawing.SystemIcons]::Application
$notifyIcon.Text = "CS2 Alpha 量化看板 ({base_url})"
$notifyIcon.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

$itemOpen = $menu.Items.Add("打开量化看板 (浏览器)")
$itemOpen.Add_Click({{ Start-Process "{base_url}" }})

$itemRefresh = $menu.Items.Add("快速刷新盘口 (prices_only)")
$itemRefresh.Add_Click({{
    try {{
        Invoke-RestMethod -Uri "{base_url}/api/refresh" -Method Post -ContentType "application/json" -Body '{{"mode":"prices_only"}}' -TimeoutSec 20 | Out-Null
        $notifyIcon.ShowBalloonTip(2500, "CS2 Alpha", "已完成盘口快速刷新", [System.Windows.Forms.ToolTipIcon]::Info)
    }} catch {{
        $notifyIcon.ShowBalloonTip(2500, "CS2 Alpha", "刷新失败：" + $_.Exception.Message, [System.Windows.Forms.ToolTipIcon]::Warning)
    }}
}})

$itemBackup = $menu.Items.Add("导出脱敏安全备份 (ZIP)")
$itemBackup.Add_Click({{ Start-Process "{base_url}/api/admin/backup?format=zip" }})

$menu.Items.Add("-") | Out-Null

$itemExit = $menu.Items.Add("停止看板服务并退出托盘")
$itemExit.Add_Click({{
    try {{
        Invoke-RestMethod -Uri "{base_url}/api/admin/shutdown" -Method Post -ContentType "application/json" -Body '{{}}' -TimeoutSec 5 | Out-Null
    }} catch {{}}
    $notifyIcon.Visible = $false
    $notifyIcon.Dispose()
    [System.Windows.Forms.Application]::Exit()
}})

$notifyIcon.ContextMenuStrip = $menu
$notifyIcon.Add_DoubleClick({{ Start-Process "{base_url}" }})
$notifyIcon.ShowBalloonTip(2000, "CS2 Alpha 托盘已就绪", "右键托盘图标可快速刷新盘口、导出备份或退出服务。", [System.Windows.Forms.ToolTipIcon]::Info)

[System.Windows.Forms.Application]::Run()
"""
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=False,
    )
    return int(proc.returncode or 0)


def run_tray(host: str = DEFAULT_HOST, port: Optional[int] = None) -> int:
    eff_port = resolve_default_port(port)
    # 1. 若后台尚未运行，先拉起或复用服务（使用后台守护线程调用 run_launcher(mode="none")）
    if get_running_health(host, eff_port) is None:
        t = threading.Thread(target=run_launcher, kwargs={"host": host, "port": eff_port, "mode": "none"}, daemon=True)
        t.start()
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if get_running_health(host, eff_port) is not None:
                break
            time.sleep(0.3)

    base_url = f"http://{host}:{eff_port}"

    # 2. 尝试使用 pystray；不可用时在 Windows 上无缝降级原生 PowerShell NotifyIcon
    try:
        import pystray  # type: ignore
        from PIL import Image, ImageDraw  # type: ignore

        img = Image.new("RGB", (64, 64), color=(15, 23, 42))
        draw = ImageDraw.Draw(img)
        draw.ellipse((8, 8, 56, 56), fill=(14, 165, 233))

        def _on_open(icon, _item):
            webbrowser.open(base_url)

        def _on_refresh(icon, _item):
            _post_local_action(f"{base_url}/api/refresh", timeout=20.0)

        def _on_backup(icon, _item):
            webbrowser.open(f"{base_url}/api/admin/backup?format=zip")

        def _on_quit(icon, _item):
            _post_local_action(f"{base_url}/api/admin/shutdown", timeout=5.0)
            icon.stop()

        menu = pystray.Menu(
            pystray.MenuItem("打开量化看板", _on_open, default=True),
            pystray.MenuItem("快速刷新盘口", _on_refresh),
            pystray.MenuItem("导出脱敏备份 (ZIP)", _on_backup),
            pystray.MenuItem("停止服务并退出", _on_quit),
        )
        icon = pystray.Icon("cs2_alpha", img, f"CS2 Alpha ({base_url})", menu)
        icon.run()
        return 0
    except ImportError:
        if sys.platform == "win32":
            return _run_powershell_tray(host, eff_port)
        print(f"当前环境未安装 pystray，看板已在 {base_url} 运行。")
        return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="CS2 Alpha 系统托盘驻留启动器")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    return run_tray(host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
