# Codex Auto Compact for Windows

[简体中文](https://github.com/DicSeek/codex-auto-compact/blob/main/README.md) · [Download ZIP](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip) · [Releases and checksums](https://github.com/DicSeek/codex-auto-compact/releases/latest) · [MIT](LICENSE)

Monitor long local Codex threads, select `/compact` at a configurable threshold and optionally resume interrupted work. The direct connection uses the Chrome DevTools Protocol (CDP) on loopback. It can operate while the Codex window is minimized. This is an independent community project unaffiliated with OpenAI. The panel, the continuation prompt and the workspace-error pattern are currently in Chinese.

## Try it without interrupting work

You need the Windows Codex desktop app, Python 3.9+ with tkinter and Windows PowerShell 5.1. There are no third-party pip dependencies. Open a local Codex conversation before starting.

1. Extract the whole ZIP to a writable folder. Open PowerShell there and run `python -X utf8 control_panel.py`. A fresh panel starts in read-only preview mode.
2. Open **设置** (Settings), check **仅计数** (Count only), save and click **启动监控** (Start). To limit monitoring to one thread, select it and click **只监控选中项** (Monitor selected only).
3. When Codex is idle, exit it manually and run `Start_Codex_CDP.bat`. This launcher starts Codex with local debugging on `127.0.0.1:19222`. It will not kill an existing instance.
4. To enable actions, turn off count-only mode. Review the options for interruption and thread switching, then save. Look for **正在监控** (Monitoring) and **后台直连已就绪** (Direct connection ready). Press F5 to refresh.
5. Run `Install_Desktop_Shortcut.bat` once to create the monitor shortcut. In future, run the CDP launcher first, then open the monitor shortcut. Minimizing the panel keeps it running. Closing it stops the monitor it started.

**The shortcut starts monitoring with the saved settings. On a fresh installation the panel enables interruption, automatic continuation and thread switching by default.** A stop can interrupt a tool without undoing changes it already made. Use count-only mode for sensitive work.

**Upgrading an existing installation** — Wait for any compaction and continuation to finish, stop monitoring and exit the panel. Keep `state.json` and `panel_settings.json` when extracting the new files. Reopen the panel and check its version in the title bar. Toggling monitoring inside an old panel keeps the old code loaded. The shortcut installer supports Unicode desktop and installation paths on English Windows.

## What triggers compaction?

The count is the larger of the assistant-message and model-response counts since the last recorded compaction. It can increase more than once per user request. The panel considers recently updated threads (48 hours by default). Subagents are counted only.

- At 80, a running task can be stopped once per compaction window. The monitor checks the original task's interruption record first. It waits for a confirmed compaction and completion before sending a single continuation prompt in the original thread.
- A normally completed thread at the threshold is compacted after 20 idle seconds, without a continuation prompt.
- With automatic continuation enabled, a Chinese workspace-access error in a completed turn with zero tool calls can trigger an earlier recovery attempt. The minimum count is `max(40, threshold // 2)`. Additional safety checks apply. This heuristic cannot grant file or deployment access.
- Drafts and attachments block actions. If a result is uncertain, check the original conversation before trying again.

## Command line

Use one monitor per directory. Stop a running panel monitor before starting a separate command-line monitor. CLI settings are independent of panel preferences.

```powershell
# Inspect status without changing conversations
.\Start_Auto_Compact.bat --status

# Count only, with no UI actions
.\Start_Auto_Compact.bat --trigger none

# Direct connection only. No UI Automation fallback, no interruption or switching
.\Start_Auto_Compact.bat --trigger cdp

# Allow direct switching and interrupted-task continuation
.\Start_Auto_Compact.bat --trigger cdp --cdp-port 19222 --switch-threads --resume-after-compact

# Stop the monitor in this folder
.\Stop_Auto_Compact.bat
```

The default `auto` mode can fall back to Windows UI Automation when the port is closed. That fallback may bring the window to the foreground. Use `--trigger cdp` if foreground activity is unacceptable. For multiple accounts use distinct monitor folders, `CODEX_HOME` values, user data directories and ports. A port alone does not select an account.

Direct switching can change the thread displayed inside Codex. The monitor checks the visible composer’s thread ID even when Codex hides the empty area above it. It ignores stale startup routes and makes one sidebar switch attempt at the threshold without requesting a page reload. If you switch away while compaction runs, the monitor may return once to continue the interrupted task. If switching stalls, open the target manually.

## Privacy and troubleshooting

Keep debugging ports local to a trusted machine. Other local programs may be able to control the app through them. Never forward or expose the port. To disable it, exit Codex when idle and restart through the regular shortcut. Stopping the monitor alone leaves the port open.

The monitor reads local session files and the thread database. The local `state.json` can contain the first 500 characters of an assistant reply. Keep logs, settings, session files and state private. Report only sanitized error codes and steps to reproduce. Desktop updates may change the UI this tool depends on.

For detailed diagnostics see [the Chinese guide](README_双击启动.txt). To verify a download, compare `Get-FileHash .\Codex-Auto-Compact-Windows.zip -Algorithm SHA256` with `SHA256SUMS.txt` from the same release.

[MIT License](LICENSE) © 2026 DicSeek
