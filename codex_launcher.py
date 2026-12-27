"""面板和 Start_Codex_CDP.bat 共用的安全启动入口，不会结束已有进程。"""
import os
import socket
import subprocess
import time
from pathlib import Path

import auto_compact as ac
import cdp_compact as cdp


def _windows_query(script):
    result = subprocess.run(
        [ac.powershell(), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script],
        check=True, timeout=8, capture_output=True, text=True, encoding="utf-8-sig",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.stdout.strip()


def find_codex():
    """优先使用当前 Windows 用户已注册的商店包，不从工作目录查找可执行文件。"""
    try:
        location = _windows_query(
            "Get-AppxPackage -Name OpenAI.Codex | Sort-Object Version -Descending | "
            "Select-Object -First 1 -ExpandProperty InstallLocation")
    except (OSError, subprocess.SubprocessError, ValueError):
        location = ""
    if location and Path(location).is_absolute():
        for filename in ("ChatGPT.exe", "chatgpt-desktop.exe"):
            exe = Path(location) / "app" / filename
            if exe.is_file():
                return exe
    local = os.environ.get("LOCALAPPDATA")
    if local and Path(local).is_absolute():
        alias = Path(local) / "Microsoft" / "WindowsApps" / "chatgpt-desktop.exe"
        if alias.is_file():
            return alias
    raise FileNotFoundError("没有找到 Codex 桌面端。请检查 Windows 商店版安装。")


def conflict():
    # 无法可靠区分哪个运行中的实例属于默认配置时，拒绝启动。无需查询进程命令行。
    answer = _windows_query(
        "[bool](Get-Process | Where-Object { $_.ProcessName -in @('ChatGPT','chatgpt-desktop','Codex') } "
        "| Select-Object -First 1)")
    if answer not in ("True", "False"):
        raise OSError("无法确认 Codex 的运行状态")
    return answer == "True"


def port_free(port):
    if cdp.port_open(port):
        return False
    # 拒绝启动到已占用、尚未 listen 或拒绝连接的端口。
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((cdp.HOST, port))
        return True
    except OSError:
        return False


def start_codex(port=cdp.DEFAULT_PORT):
    if not cdp.valid_port(port):
        return False, "CDP 调试端口请输入 1 到 65535 的整数。"
    if os.name != "nt":
        return False, "此启动入口仅适用于 Windows 桌面端。"
    try:
        lock = ac.try_lock(os.path.join(ac.HERE, "codex_launch.lock"))
        if lock is None:
            return False, "正在检查或启动 Codex，请稍后查看连接状态。"
        with lock:
            if not port_free(port):
                if cdp.cdp_status(port)["pages"]:
                    return True, f"后台直连已就绪（CDP :{port}），无需重复启动。"
                return False, f"本机端口 {port} 已占用或不可用，未启动 Codex。请确认端口和账号。"
            if conflict():
                return False, (f"Codex 已在运行，未检测到调试端口 {port}。请在空闲时手动退出 Codex，"
                               "再用后台模式启动。正在运行的任务和窗口未被关闭。")
            exe = find_codex()
            if not port_free(port) or conflict():
                return False, "检测到端口或实例状态已变化，已取消启动。请检查 Codex 和端口。"
            subprocess.Popen([str(exe), f"--remote-debugging-address={cdp.HOST}", f"--remote-debugging-port={port}"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if cdp.cdp_status(port)["pages"]:
                    return True, f"后台直连已就绪（CDP :{port}）。请确认监控设置使用同一端口。"
                time.sleep(0.25)
            return False, f"已请求启动 Codex，尚未确认 CDP :{port}。请等待窗口加载完成，再按 F5 检查。"
    except FileNotFoundError:
        return False, "未找到 Codex 或 Windows PowerShell，请检查安装。"
    except (OSError, subprocess.SubprocessError, ValueError):
        return False, "未能安全确认或启动 Codex。请检查 Windows PowerShell、安装路径及目录权限。"


if __name__ == "__main__":
    success, message = start_codex()
    print(message)
    raise SystemExit(0 if success else 1)
