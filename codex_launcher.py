"""面板和 Start_Codex_CDP.bat 共用的安全启动入口，不会结束已有进程。"""
import os
import subprocess
import time
from pathlib import Path

import auto_compact as ac
import cdp_compact as cdp
from codex_profile import running_instances, same_dir, windows_query


def find_codex():
    """优先使用当前 Windows 用户已注册的商店包，不从工作目录查找可执行文件。"""
    try:
        location = windows_query(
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


def matching_instances(web_dir):
    return [pid for pid, path in running_instances().items() if same_dir(path, web_dir)]


def _existing_status(profile, pids):
    if len(pids) == 1 and cdp.cdp_status(cdp.discover(profile.web_dir))["pages"]:
        return True, f"{profile.label}后台直连已就绪，无需重复启动。"
    if len(pids) > 1:
        return False, f"发现多个 Codex 进程使用{profile.label}的数据目录。请核对实例，未关闭任何窗口。"
    return False, (f"{profile.label}的 Codex 已在运行，后台直连尚未就绪。若它是普通启动，"
                   "请等任务空闲后手动退出该实例，再用后台模式打开。")


def start_codex():
    if os.name != "nt":
        return False, "此启动入口仅适用于 Windows 桌面端。"
    try:
        profile = ac.PROFILE
        web_dir = profile.web_dir
        if web_dir is None:
            return False, "无法从当前 CODEX_HOME 确定桌面数据目录，请检查账号环境。"
        web_dir.mkdir(parents=True, exist_ok=True)
        lock = ac.try_lock(web_dir / "auto-compact-launch.lock")
        if lock is None:
            return False, f"正在检查或启动{profile.label}的 Codex，请稍后查看连接状态。"
        with lock:
            if pids := matching_instances(web_dir):
                return _existing_status(profile, pids)
            exe = find_codex()
            if pids := matching_instances(web_dir):
                return _existing_status(profile, pids)
            previous = cdp.discover(web_dir)
            env = dict(os.environ, CODEX_HOME=str(profile.home), CODEX_ELECTRON_USER_DATA_PATH=str(profile.electron_dir))
            subprocess.Popen([str(exe), f"--user-data-dir={web_dir}", f"--remote-debugging-address={cdp.HOST}",
                              "--remote-debugging-port=0"], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                endpoint = cdp.discover(web_dir)
                if endpoint is not None and endpoint != previous and cdp.cdp_status(endpoint)["pages"]:
                    return True, f"{profile.label}后台直连已就绪。"
                time.sleep(0.25)
            return False, f"已请求启动{profile.label}的 Codex。请等待窗口加载完成，再按 F5 检查后台直连。"
    except FileNotFoundError:
        return False, "未找到 Codex 或 Windows PowerShell，请检查安装。"
    except (OSError, subprocess.SubprocessError, ValueError):
        return False, "未能安全确认或启动 Codex。请检查 Windows PowerShell、安装路径及目录权限。"


if __name__ == "__main__":
    success, message = start_codex()
    print(message)
    raise SystemExit(0 if success else 1)
