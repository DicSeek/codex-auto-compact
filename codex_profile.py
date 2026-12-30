"""Map Codex session homes and running Windows browser processes to desktop profiles."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


def path_key(path):
    return os.path.normcase(os.path.realpath(path))


def same_dir(left, right):
    return left is not None and right is not None and path_key(left) == path_key(right)


def absolute_dir(value):
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else None


@dataclass(frozen=True)
class Profile:
    home: Path
    electron_dir: Path | None = None
    kind: str = "custom"

    @property
    def label(self):
        return {"main": "主账号", "account": "副账号", "custom": "自定义账号"}[self.kind]

    @property
    def prefix(self):
        if self.kind == "main":
            return ""
        if self.kind == "account":
            return "account-"
        digest = hashlib.blake2s(os.fsencode(path_key(self.home)), digest_size=12).hexdigest()
        return f"profile-{digest}-"

    @property
    def web_dir(self):
        return self.electron_dir / "web" / "Codex" if self.electron_dir is not None else None


def profile_for(codex_home):
    home = Path(codex_home)
    appdata = absolute_dir(os.environ.get("APPDATA"))
    main = appdata / "Codex" if appdata is not None else None
    secondary = appdata / "Codex-Account" if appdata is not None else None
    if same_dir(home, Path.home() / ".codex"):
        return Profile(home, main, "main")
    if same_dir(home, Path.home() / ".codex-account"):
        return Profile(home, secondary, "account")
    override = absolute_dir(os.environ.get("CODEX_ELECTRON_USER_DATA_PATH"))
    if same_dir(override, main) or same_dir(override, secondary):
        override = None
    return Profile(home, override)


def default_web_dir():
    appdata = absolute_dir(os.environ.get("APPDATA"))
    return appdata / "Codex" / "web" / "Codex" if appdata is not None else None


def powershell():
    root = os.environ.get("SystemRoot")
    if root:
        return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return "powershell.exe"


def windows_query(script):
    result = subprocess.run(
        [powershell(), "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script],
        check=True, timeout=8, capture_output=True, text=True, encoding="utf-8-sig",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return result.stdout.strip()


def windows_argv(command_line):
    argv = ctypes.windll.shell32.CommandLineToArgvW
    argv.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    argv.restype = ctypes.POINTER(ctypes.c_wchar_p)
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    count = ctypes.c_int()
    pointer = argv(command_line, ctypes.byref(count))
    if not pointer:
        raise OSError("无法读取 Codex 启动参数")
    try:
        return pointer[:count.value]
    finally:
        free(pointer)


def browser_dir(argv, fallback):
    """Return the GUI process's effective web profile, or None for a Chromium child."""
    args = argv[1:]
    if "--" in args:
        args = args[:args.index("--")]
    switches = [arg.partition("=") for arg in args]
    if any(key.lower() == "--type" for key, _, _ in switches):
        return None
    values = [value if sep else args[i + 1] if i + 1 < len(args) else ""
              for i, (key, sep, value) in enumerate(switches) if key.lower() == "--user-data-dir"]
    if not values and fallback is not None:
        return fallback
    path = absolute_dir(values[0]) if len(values) == 1 else None
    if path is None:
        raise OSError("无法确定正在运行的 Codex 的数据目录")
    return path


def running_instances():
    """Return {pid: web_dir} for Codex GUI processes in this Windows session."""
    return {row["ProcessId"]: path for row, _, path in _browser_processes()}


def _browser_processes():
    # A short-lived Chromium child can exit while CIM collects its executable path.
    # Refresh the complete snapshot once before treating missing metadata as ambiguous.
    rows = _process_snapshot()
    if any(isinstance(row, dict) and (not row.get("ExecutablePath") or not row.get("CommandLine")) for row in rows):
        rows = _process_snapshot()
    for row in rows:
        if not isinstance(row, dict) or type(row.get("ProcessId")) is not int or row["ProcessId"] <= 0:
            raise OSError("无法读取 Codex 进程标识")
        exe = row.get("ExecutablePath")
        command = row.get("CommandLine")
        if not isinstance(exe, str) or not exe:
            raise OSError("无法核对同一 Windows 会话中的 Codex 进程")
        # Skip the Codex CLI and any separate ChatGPT desktop app before parsing command lines.
        if not any(part.lower().startswith("openai.codex_") for part in Path(exe).parts[:-1]):
            continue
        if not isinstance(command, str) or not command.strip():
            raise OSError("无法核对 Codex 进程启动参数")
        argv = windows_argv(command)
        if not argv or not argv[0]:
            raise OSError("无法核对 Codex 进程启动参数")
        path = browser_dir(argv, default_web_dir())
        if path is not None:
            yield row, argv, path


def plain_instance_after(web_dir, mtime_ns) -> int | None:
    """Return a unique ordinary Codex PID only when its startup postdates the port file."""
    if os.name != "nt" or type(mtime_ns) is not int or mtime_ns <= 0:
        return None
    try:
        target = absolute_dir(web_dir)
        if target is None:
            return None
        # Count all matching browsers before checking freshness or debug switches.
        # Never discard a competing debug instance and then claim a unique match.
        matches = []
        for row, argv, path in _browser_processes():
            if any(arg.partition("=")[0].lower() in ("-user-data-dir", "/user-data-dir", "-type", "/type")
                   for arg in argv[1:]):
                return None  # Unrecognized profile or child switches are ambiguous.
            if same_dir(path, target):
                matches.append((row, argv))
        if len(matches) != 1:
            return None
        row, argv = matches[0]
        exe = Path(row["ExecutablePath"])
        if (not exe.is_absolute() or exe.parent.name.lower() != "app"
                or exe.name.lower() not in ("chatgpt.exe", "chatgpt-desktop.exe", "codex.exe")
                or not same_dir(exe, argv[0]) or row["ProcessId"] > 0xFFFFFFFF):
            return None
        if any(arg.lstrip("-/").lower().startswith("remote-debugging") for arg in argv[1:]):
            return None
        started = row.get("CreationFileTime")
        if type(started) is not int:
            return None
        started_ns = (started - 116444736000000000) * 100
        if mtime_ns + 1_000_000_000 < started_ns <= time.time_ns():
            return row["ProcessId"]
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        pass
    return None


def _process_snapshot():
    raw = windows_query(
        "$session = [Diagnostics.Process]::GetCurrentProcess().SessionId; "
        "$rows = Get-CimInstance Win32_Process -Filter "
        "\"SessionId=$session AND (Name='ChatGPT.exe' OR Name='chatgpt-desktop.exe' OR Name='Codex.exe')\"; "
        "ConvertTo-Json -InputObject @($rows | Select-Object ProcessId,ExecutablePath,CommandLine,"
        "@{Name='CreationFileTime';Expression={if ($_.CreationDate) {$_.CreationDate.ToFileTimeUtc()}}}) -Compress")
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise OSError("无法读取 Codex 进程列表")
    return rows
