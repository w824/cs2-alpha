"""CS2 Alpha 一键智能启动器（免输网址、防端口冲突、优雅停机热更新、就绪自动弹窗）。"""

from __future__ import annotations

import argparse
import base64
import ctypes
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import requests
import uvicorn
from dotenv import dotenv_values, load_dotenv

APP_VERSION_KEY = "ok"
EXPECTED_APP_ID = "cs2_alpha"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def _ensure_utf8_stdio(log_path: Optional[Path] = None) -> None:
    """确保标准输出/错误流可用且使用 UTF-8；若以 pyw.exe 无控制台静默启动，则自动重定向至日志文件。"""
    if sys.stdout is None or sys.stderr is None:
        target_log = log_path or (Path(__file__).resolve().parents[1] / "data" / "launcher_silent.log")
        try:
            target_log.parent.mkdir(parents=True, exist_ok=True)
            log_stream = open(target_log, "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = log_stream
            if sys.stderr is None:
                sys.stderr = log_stream
        except Exception:
            pass

    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def resolve_default_port(
    explicit_port: Optional[int] = None,
    *,
    env_path: Optional[Path | str] = None,
) -> int:
    """
    统一解析监听端口，优先级：显式参数 `--port` > `.env` / 环境变量 `CS2_ALPHA_PORT` > `8765`。
    """
    if explicit_port is not None:
        port_i = int(explicit_port)
        if not (1 <= port_i <= 65535):
            raise ValueError(f"端口 {port_i} 超出合法范围 (1~65535)。")
        return port_i

    if env_path is not None:
        ep = Path(env_path)
        if ep.exists():
            try:
                load_dotenv(dotenv_path=ep, override=False)
                env_val = str(dotenv_values(ep).get("CS2_ALPHA_PORT") or "").strip()
            except OSError:
                env_val = ""
            if env_val:
                try:
                    p = int(env_val)
                    if 1 <= p <= 65535:
                        return p
                except ValueError:
                    pass
    else:
        default_env = Path(__file__).resolve().parents[1] / ".env"
        try:
            if default_env.exists():
                load_dotenv(dotenv_path=default_env, override=False)
            else:
                load_dotenv(override=False)
        except OSError:
            pass

    raw_env = str(os.getenv("CS2_ALPHA_PORT") or "").strip()
    if raw_env:
        try:
            env_port = int(raw_env)
            if 1 <= env_port <= 65535:
                return env_port
        except ValueError:
            pass
    return DEFAULT_PORT


def compute_local_code_mtime_ns() -> int:
    """扫描当前磁盘 cs2_alpha 包内所有 .py 文件最新修改时间（ns）。"""
    pkg_dir = Path(__file__).resolve().parent
    latest = 0
    try:
        for py_file in pkg_dir.rglob("*.py"):
            try:
                mt = py_file.stat().st_mtime_ns
                if mt > latest:
                    latest = mt
            except OSError:
                continue
    except OSError:
        return 0
    return latest


def get_running_health(host: str, port: int, timeout: float = 1.2) -> Optional[Dict[str, Any]]:
    """
    获取目标端口上正在运行的 CS2 Alpha 健康信息字典；未运行或非本服务返回 None。
    强制禁用系统代理并校验 ok==True 与 app=='cs2_alpha'。
    """
    url = f"http://{host}:{port}/api/health"
    try:
        resp = requests.get(
            url,
            timeout=timeout,
            proxies={"http": None, "https": None},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if (
            isinstance(data, dict)
            and data.get(APP_VERSION_KEY) is True
            and data.get("app") == EXPECTED_APP_ID
        ):
            return data
        return None
    except Exception:
        return None


def is_cs2_alpha_running(host: str, port: int, timeout: float = 1.2) -> bool:
    """检查指定端口是否已运行 CS2 Alpha 服务。"""
    return get_running_health(host, port, timeout=timeout) is not None


def _find_listening_pid_on_port(port: int) -> Optional[int]:
    """通过 netstat 查找正在本地监听指定 TCP 端口的进程 PID。"""
    try:
        res = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode != 0:
            return None
        port_suffix = f":{int(port)}"
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            local_addr = parts[1].strip()
            state = parts[3].strip().upper()
            pid_str = parts[4].strip()
            if state == "LISTENING" and local_addr.endswith(port_suffix) and pid_str.isdigit():
                pid_val = int(pid_str)
                if pid_val > 0:
                    return pid_val
    except Exception:
        return None
    return None


def _get_windows_process_image_name(handle: int) -> Optional[str]:
    """读取 Windows 进程句柄的完整可执行文件路径。"""
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf_len = ctypes.c_uint32(1024)
        buf = ctypes.create_unicode_buffer(1024)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
        if ok:
            return buf.value
    except Exception:
        return None
    return None


def _terminate_stale_python_pid(pid: int) -> bool:
    """仅当目标 PID 确认为 Python 进程时，才安全结束该旧后台服务进程（Windows 下退出码为 0）。"""
    try:
        target_pid = int(pid)
    except (TypeError, ValueError):
        return False
    if target_pid <= 0 or target_pid == os.getpid():
        return False

    if sys.platform.startswith("win"):
        PROCESS_TERMINATE = 0x0001
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(
                PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                target_pid,
            )
            if not handle:
                return False
            try:
                img_path = _get_windows_process_image_name(handle)
                if not img_path or "python" not in Path(img_path).name.lower():
                    return False
                ok = bool(kernel32.TerminateProcess(handle, 0))
                if ok:
                    kernel32.WaitForSingleObject(handle, 2000)
                return ok
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    try:
        os.kill(target_pid, signal.SIGTERM)
        return True
    except Exception:
        return False


def _request_graceful_shutdown(host: str, port: int, timeout: float = 1.5) -> bool:
    """向运行中的 CS2 Alpha 发送 /api/admin/shutdown 优雅停机请求。"""
    url = f"http://{host}:{port}/api/admin/shutdown"
    try:
        resp = requests.post(
            url,
            timeout=timeout,
            proxies={"http": None, "https": None},
        )
        if resp.status_code != 200:
            return False
        data = resp.json()
        return isinstance(data, dict) and bool(data.get("ok")) and bool(data.get("shutting_down", True))
    except Exception:
        return False


def _is_port_bindable(host: str, port: int) -> bool:
    """检测本地 TCP 端口是否空闲可绑定。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


def restart_if_stale_or_requested(
    host: str,
    port: int,
    *,
    force_restart: bool = False,
    wait_sec: float = 4.0,
) -> bool:
    """
    若端口上运行的 CS2 Alpha 属于代码更新前的旧版本（或指定 force_restart=True）：
    1) 优先请求 `/api/admin/shutdown` 优雅停机并等待端口释放（最多 2.5s）；
    2) 若仍未释放，再兜底安全结束旧 Python 进程并等待端口释放。
    """
    health = get_running_health(host, port)
    if health is None:
        return False

    local_mtime = compute_local_code_mtime_ns()
    remote_mtime = health.get("code_mtime_ns")
    is_stale = False
    if remote_mtime is None:
        is_stale = True
    else:
        try:
            is_stale = int(remote_mtime) < int(local_mtime)
        except (TypeError, ValueError):
            is_stale = True

    if not force_restart and not is_stale:
        return False

    # 1) 先尝试优雅停机
    graceful_accepted = _request_graceful_shutdown(host, port)
    if graceful_accepted:
        graceful_deadline = time.monotonic() + min(2.5, max(0.3, float(wait_sec)))
        while time.monotonic() < graceful_deadline:
            if _is_port_bindable(host, port):
                print("[CS2 Alpha] 已通过优雅停机接口停止旧版服务，准备热更新重启...", flush=True)
                return True
            time.sleep(0.12)

    # 2) 优雅停机未响应或超时，兜底定位 PID 强杀
    target_pid: Optional[int] = None
    raw_pid = health.get("pid")
    if raw_pid is not None:
        try:
            cand = int(raw_pid)
            if cand > 0:
                target_pid = cand
        except (TypeError, ValueError):
            target_pid = None
    if target_pid is None:
        target_pid = _find_listening_pid_on_port(port)

    if target_pid is None or not _terminate_stale_python_pid(target_pid):
        return _is_port_bindable(host, port)

    deadline = time.monotonic() + max(0.5, float(wait_sec))
    while time.monotonic() < deadline:
        if _is_port_bindable(host, port):
            print("[CS2 Alpha] 检测到旧版后台服务，已自动热更新重启...", flush=True)
            return True
        time.sleep(0.15)
    return _is_port_bindable(host, port)


def pick_available_port(host: str, preferred_port: int = DEFAULT_PORT, max_scan: int = 20) -> int:
    """
    优先选择 preferred_port；若已被其他程序占用，则向后扫描最多 max_scan 个端口并返回首个可用端口。
    """
    base = int(preferred_port)
    for offset in range(max_scan + 1):
        cand = base + offset
        if cand > 65535:
            break
        if _is_port_bindable(host, cand):
            return cand
    raise RuntimeError(f"端口 {base}~{min(base + max_scan, 65535)} 均已被占用，请释放端口后重试。")


def find_app_browser_candidates(extra_paths: Optional[Iterable[str | Path]] = None) -> List[Path]:
    """按优先级探测本机支持 --app 无地址栏窗口模式的 Chromium 浏览器可执行文件。"""
    candidates: List[Path] = []
    if extra_paths:
        for p in extra_paths:
            if p:
                candidates.append(Path(p))

    local_app = os.environ.get("LOCALAPPDATA", "")
    prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    prog_64 = os.environ.get("ProgramFiles", r"C:\Program Files")

    default_list = [
        Path(prog_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(prog_64) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(prog_64) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(prog_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    if local_app:
        default_list.append(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe")

    for p in default_list:
        if p not in candidates:
            candidates.append(p)
    return [p for p in candidates if p.is_file()]


def open_ui(
    url: str,
    mode: str = "browser",
    *,
    browser_paths: Optional[Iterable[str | Path]] = None,
) -> str:
    """
    自动打开本地看板 UI，无需用户手输网址。
    返回实际生效的模式：'app' | 'browser' | 'none'。
    """
    norm_mode = (mode or "browser").strip().lower()
    if norm_mode == "none":
        return "none"

    if norm_mode == "app":
        exes = find_app_browser_candidates(extra_paths=browser_paths)
        if exes:
            try:
                subprocess.Popen(
                    [str(exes[0]), f"--app={url}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return "app"
            except Exception:
                pass
        norm_mode = "browser"

    if norm_mode == "browser":
        if sys.platform.startswith("win") and hasattr(os, "startfile"):
            try:
                os.startfile(url)  # type: ignore[attr-defined]
                return "browser"
            except Exception:
                pass
        webbrowser.open(url)
        return "browser"

    return "none"


def wait_and_open(
    host: str,
    port: int,
    mode: str = "browser",
    *,
    max_wait_sec: float = 25.0,
    poll_interval_sec: float = 0.15,
    stop_event: Optional[threading.Event] = None,
    open_fn: Callable[[str, str], str] = open_ui,
) -> bool:
    """后台轮询服务健康接口，一旦就绪立即打开看板界面。"""
    if (mode or "browser").strip().lower() == "none":
        return False

    deadline = time.monotonic() + max_wait_sec
    url = f"http://{host}:{port}"
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if is_cs2_alpha_running(host, port, timeout=0.8):
            actual = open_fn(url, mode)
            mode_label = "独立桌面窗口模式" if actual == "app" else "默认浏览器"
            print(f"[CS2 Alpha] 服务已就绪，已通过{mode_label}自动打开：{url}", flush=True)
            return True
        time.sleep(poll_interval_sec)
    return False


def _resolve_windows_desktop_dir() -> Path:
    """获取当前用户的真实 Windows 桌面目录（兼容迁移到其他盘符如 F:\\Desktop 或 OneDrive 桌面）。"""
    if sys.platform == "win32":
        try:
            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            hr = ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)
            if hr == 0 and buf.value:
                p = Path(buf.value)
                if p.exists():
                    return p
        except Exception:
            pass

        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "Desktop")
                if val:
                    p = Path(os.path.expandvars(str(val)))
                    if p.exists():
                        return p
        except Exception:
            pass

    desktop_dir = Path.home() / "Desktop"
    if not desktop_dir.exists():
        desktop_dir = Path(os.path.expanduser("~/Desktop"))
    return desktop_dir


def _resolve_silent_pythonw() -> Optional[str]:
    """查找 Windows 静默无黑框 Python 启动器（pyw.exe / pythonw.exe）。"""
    if sys.platform != "win32":
        return None
    for candidate in ("pyw", "pythonw"):
        found = shutil.which(candidate)
        if found:
            return found
    exe_dir = Path(sys.executable).resolve().parent
    pw = exe_dir / "pythonw.exe"
    if pw.exists():
        return str(pw)
    return None


def create_desktop_shortcut(app_mode: bool = True, silent: bool = True) -> Path:
    """在用户桌面创建快捷方式；silent=True 时优先直连 pyw.exe 实现零黑窗静默启动。"""
    root_dir = Path(__file__).resolve().parents[1]
    target_name = "一键启动CS2看板(独立窗口).bat" if app_mode else "一键启动CS2看板.bat"
    target_bat = root_dir / target_name
    if not target_bat.exists():
        raise FileNotFoundError(f"未找到启动脚本：{target_bat}")

    desktop_dir = _resolve_windows_desktop_dir()
    desktop_dir.mkdir(parents=True, exist_ok=True)
    shortcut_path = desktop_dir / "CS2 Alpha 饰品量化看板.lnk"

    pyw_path = _resolve_silent_pythonw() if silent else None
    launch_mode = "app" if app_mode else "browser"

    if pyw_path:
        target_exec = pyw_path
        args_str = f"-m cs2_alpha.launcher --mode {launch_mode}"
        win_style = 7
    else:
        target_exec = str(target_bat)
        args_str = ""
        win_style = 1

    ps_lines = [
        "$WshShell = New-Object -ComObject WScript.Shell",
        f"$Shortcut = $WshShell.CreateShortcut('{str(shortcut_path).replace(chr(39), chr(39)*2)}')",
        f"$Shortcut.TargetPath = '{str(target_exec).replace(chr(39), chr(39)*2)}'",
        f"$Shortcut.Arguments = '{args_str.replace(chr(39), chr(39)*2)}'",
        f"$Shortcut.WorkingDirectory = '{str(root_dir).replace(chr(39), chr(39)*2)}'",
        f"$Shortcut.WindowStyle = {win_style}",
        "$Shortcut.Description = 'CS2 Alpha 饰品量化投研与 T+7 信号终端（后台静默启动）'",
        "$Shortcut.Save()",
    ]
    ps_script = "; ".join(ps_lines)
    encoded_cmd = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or "创建桌面快捷方式失败")
    return shortcut_path


def stop_running_server(host: str = DEFAULT_HOST, port: Optional[int] = None, max_scan: int = 10) -> int:
    """扫描并优雅停止运行中的 CS2 Alpha 后台服务实例。"""
    _ensure_utf8_stdio()
    base_port = resolve_default_port(port)
    stopped = 0
    for p in range(base_port, min(base_port + max_scan, 65535) + 1):
        if not is_cs2_alpha_running(host, p):
            continue
        try:
            resp = requests.post(
                f"http://{host}:{p}/api/admin/shutdown",
                json={},
                timeout=3.0,
                proxies={"http": None, "https": None},
            )
            if resp.status_code == 200:
                print(f"[CS2 Alpha] 已向 http://{host}:{p} 发送优雅停机指令。")
                stopped += 1
        except requests.RequestException as exc:
            print(f"[CS2 Alpha] 停止 http://{host}:{p} 时发生异常：{exc}")
    if stopped == 0:
        print(f"[CS2 Alpha] 未检测到运行中的看板服务（已扫描 {base_port}~{min(base_port + max_scan, 65535)}）。")
    return 0


def _default_uvicorn_runner(_target: str, *, host: str, port: int) -> None:
    """使用 uvicorn.Server 运行默认应用，并注入 shutdown_callback 以支持优雅停机。"""
    from cs2_alpha.server import app as server_app

    has_tty = bool(sys.stdout is not None and hasattr(sys.stdout, "isatty") and sys.stdout.isatty())
    config = uvicorn.Config(server_app, host=host, port=port, use_colors=has_tty)
    server = uvicorn.Server(config)
    server_app.state.shutdown_callback = lambda: setattr(server, "should_exit", True)
    server.run()


def run_launcher(
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    mode: str = "browser",
    dry_run: bool = False,
    restart: bool = False,
    server_runner: Optional[Callable[..., None]] = None,
    open_fn: Callable[[str, str], str] = open_ui,
) -> int:
    """智能启动主流程：解析端口 -> 旧代码热更新 -> 检测已有实例 -> 自动避让占用端口 -> 异步就绪开窗 -> 启动服务。"""
    _ensure_utf8_stdio()
    eff_port = resolve_default_port(port)
    norm_mode = (mode or "browser").strip().lower()
    if norm_mode not in ("browser", "app", "none"):
        norm_mode = "browser"

    if not dry_run and (restart or server_runner is None):
        restart_if_stale_or_requested(host, eff_port, force_restart=restart)

    if is_cs2_alpha_running(host, eff_port):
        url = f"http://{host}:{eff_port}"
        print(f"[CS2 Alpha] 检测到本地看板已在运行：{url}")
        if not dry_run and norm_mode != "none":
            actual = open_fn(url, norm_mode)
            mode_label = "独立桌面窗口" if actual == "app" else "默认浏览器"
            print(f"[CS2 Alpha] 已复用现有服务并通过{mode_label}为你打开界面（无需重复启动）。")
        else:
            print(f"[CS2 Alpha] (dry-run) 将复用现有服务打开 {url} (mode={norm_mode})")
        return 0

    chosen_port = pick_available_port(host, eff_port)
    url = f"http://{host}:{chosen_port}"

    print("=" * 60)
    print("  CS2 Alpha · 饰品量化投研与 T+7 信号终端（KunJun · 造物）")
    if chosen_port != int(eff_port):
        print(f"  [提示] 默认端口 {eff_port} 已被其他程序占用，已自动切换至 {chosen_port}")
    print(f"  [地址] {url}")
    print(f"  [模式] {'独立桌面窗口 (App)' if norm_mode == 'app' else ('默认浏览器' if norm_mode == 'browser' else '仅后台服务')}")
    print("  [说明] 服务就绪后将自动弹出界面，无需手动输入网址；按 Ctrl+C 可停止服务。")
    print("=" * 60, flush=True)

    if dry_run:
        return 0

    stop_event = threading.Event()
    opener_thread: Optional[threading.Thread] = None
    if norm_mode != "none":
        opener_thread = threading.Thread(
            target=wait_and_open,
            kwargs={
                "host": host,
                "port": chosen_port,
                "mode": norm_mode,
                "stop_event": stop_event,
                "open_fn": open_fn,
            },
            daemon=True,
        )
        opener_thread.start()

    runner = server_runner or _default_uvicorn_runner
    try:
        runner("cs2_alpha.server:app", host=host, port=chosen_port)
    finally:
        stop_event.set()
        if opener_thread is not None and opener_thread.is_alive():
            opener_thread.join(timeout=1.0)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CS2 Alpha 一键智能启动器")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="首选端口（优先级：--port > .env CS2_ALPHA_PORT > 8765）",
    )
    parser.add_argument(
        "--mode",
        choices=["browser", "app", "none"],
        default="browser",
        help="界面打开模式：browser(默认浏览器) / app(无地址栏独立窗口) / none(仅启动服务)",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅检测状态与端口，不启动服务也不弹窗")
    parser.add_argument("--restart", action="store_true", help="强制结束并重启已运行的服务实例")
    parser.add_argument("--stop", action="store_true", help="优雅停止正在运行的后台看板服务")
    parser.add_argument("--create-shortcut", action="store_true", help="在当前用户桌面创建一键静默启动快捷方式")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    args = build_parser().parse_args(argv)
    if args.stop:
        return stop_running_server(host=args.host, port=args.port)
    if args.create_shortcut:
        lnk = create_desktop_shortcut(app_mode=True, silent=True)
        print(f"[CS2 Alpha] 已在桌面创建静默启动快捷方式：{lnk}")
        return 0
    return run_launcher(
        host=args.host,
        port=args.port,
        mode=args.mode,
        dry_run=args.dry_run,
        restart=args.restart,
    )


if __name__ == "__main__":
    raise SystemExit(main())
