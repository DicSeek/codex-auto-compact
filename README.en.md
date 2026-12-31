# Codex Auto Compact for Windows

[简体中文](https://github.com/DicSeek/codex-auto-compact/blob/main/README.md) · [Download ZIP](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip) · [Releases and checksums](https://github.com/DicSeek/codex-auto-compact/releases/latest) · [MIT](LICENSE)

Monitor long local Codex threads, select `/compact` at a configurable threshold and optionally resume interrupted work. The direct connection uses the Chrome DevTools Protocol (CDP) on loopback. It can operate while the Codex window is minimized. This is an independent community project unaffiliated with OpenAI. The panel, the continuation prompt and the workspace-error pattern are currently in Chinese.

## Portable v2.0.3 for Windows x64

In count mode, the monitor checks for a safe interruption at 80 responses by default. It tracks each reported background process separately. After the matching exit, it checks again following the tool grace period (3 seconds by default). A partial script response or pending approval can still delay interruption, including at the urgent threshold.

Checkpoints use a single line. The monitor accepts the previous hard-break format and tracks delivery, execution and tool results separately. A failed tool remains flagged through the turn. A late matching receipt can restore tracking without a second send. Native retry checks the original instance, thread and turn before submission.

Saved settings without `threshold_mode` keep their previous count policy. New installs use automatic mode. The panel shows capacity, response protection, urgent limits and the condition that was met. The default response guard can trigger at 90 responses even at 20% context usage.

Each new monitor also locks `.codex-auto-compact.lock` in its `CODEX_HOME`. Other copies can preview the same profile. Stop the original monitor in its own installation. A crash releases the lock. Close legacy monitors before upgrading. The `--dry-run --stop` combination leaves the monitor running.

Extract all files together. Double-click CodexAutoCompact.exe to preview, then press 启动监控. Use --start for immediate monitoring. No Python installation or Codex restart is required. Auto mode prefers sessions already hosted by the local service, with up to three concurrent operations. Desktop actions run sequentially.

## Running from source

You need the Windows Codex desktop app, Python 3.9+ with tkinter and Windows PowerShell 5.1. There are no third-party pip dependencies. Open a local Codex conversation before starting.

1. Extract the whole ZIP to a writable folder. Open PowerShell there and run `python -X utf8 control_panel.py`. A fresh panel starts in read-only preview mode.
2. Open **设置** (Settings), check **仅计数** (Count only), save and click **启动监控** (Start). To limit monitoring to one thread, select it and click **只监控选中项** (Monitor selected only).
3. Optional CDP mode. When Codex is idle, exit it manually and run `Start_Codex_CDP.bat`. This launcher starts Codex with an automatically assigned port on `127.0.0.1`. It checks the selected account’s data directory for a running instance.
4. To enable actions, turn off count-only mode. Review the options for interruption and thread switching, then save. Look for **正在监控** (Monitoring) and **后台直连已就绪** (Direct connection ready). Press F5 to refresh.
5. Run `Install_Desktop_Shortcut.bat` once to create the monitor shortcut. In future, run the CDP launcher first, then open the monitor shortcut. Minimizing the panel keeps it running. Closing it stops the monitor it started.

**The shortcut starts monitoring with the saved settings. On a fresh installation the panel enables interruption, automatic continuation and thread switching by default.** A stop can interrupt a tool without undoing changes it already made. Use count-only mode for sensitive work.

**Upgrading an existing installation** — Wait for any compaction and continuation to finish, stop monitoring and exit the panel. Keep `state.json` and `panel_settings.json` when extracting the new files. Reopen the panel and check its version in the title bar. Toggling monitoring inside an old panel keeps the old code loaded. The shortcut installer supports Unicode desktop and installation paths on English Windows.

## What triggers compaction?

The count is the larger of the assistant-message and model-response counts since the last recorded compaction. It can increase more than once per user request. The panel considers recently updated threads (48 hours by default). Subagents are counted only.

- Auto mode checks the latest reported context use (80% trigger, 92% urgent), with independent response protection at 90 and 95. Missing usage falls back to counts (80 and 95). Pending tools, approvals and the start of a new task defer interruptions. At the threshold, a running task can be stopped once per compaction window. The monitor checks the original task's interruption record and waits for confirmed compaction and completion before continuing. When the stop also pauses a goal, the monitor verifies the internal pause notice and matching goal event, invokes Resume goal once and checks for active status. Ordinary tasks receive one continuation prompt.
- A normally completed thread at the threshold is compacted after 20 idle seconds, without a continuation prompt.
- If the compaction itself is interrupted, the panel preserves the count and waits for a new task or an explicit retry. Retry rechecks the thread and the interruption record. An idle retry only compacts the thread.
- Workspace recovery requires a recent structured error by default and ignores historical sessions on initial load. Text matching is opt-in. Delivery, observed execution and evidence of progress are tracked separately. Review incomplete plans and possible duplicate actions.
- Drafts and attachments block actions. If a result is uncertain, check the original conversation before trying again.

## Command line

Use one monitor per account in the installation directory. Stop a running panel monitor before starting a separate command-line monitor. CLI settings are independent of panel preferences.

```powershell
# Inspect status without changing conversations
.\Start_Auto_Compact.bat --status

# Count only, with no UI actions
.\Start_Auto_Compact.bat --trigger none

# Direct connection only. No UI Automation fallback, no interruption or switching
.\Start_Auto_Compact.bat --trigger cdp

# Allow direct switching and interrupted-task continuation
.\Start_Auto_Compact.bat --trigger cdp --switch-threads --resume-after-compact

# Stop the current account’s monitor
.\Stop_Auto_Compact.bat
```

In `auto` mode the main account can use Windows UI Automation if the handshake file is absent. Continuous monitoring also recognizes an older handshake when the old port refuses connections and a single matching browser started later without debugging. The monitor rechecks the process and file before acting. With both accounts open it can select a uniquely named chat in the main account’s sidebar, then verify it again on the next scan. Keep the window visible and the composer empty. This mode can bring Codex to the foreground. Use `--trigger cdp` for background operation only.

The main account defaults to `%USERPROFILE%\.codex`. Open a second PowerShell in the same installation folder to launch the secondary account and its panel.

```powershell
$env:CODEX_HOME = "$env:USERPROFILE\.codex-account"
.\Start_Codex_CDP.bat
python -X utf8 control_panel.py
```

Check for **副账号** in the title bar before starting. Secondary settings, state, logs, locks and stop signals use the `account-` prefix. Remove old port arguments from scripts. The panel ignores legacy port settings.

Direct switching can change the thread displayed inside Codex. The monitor checks the visible composer’s thread ID even when Codex hides the empty area above it. It ignores stale startup routes and makes one sidebar switch attempt at the threshold without requesting a page reload. If you switch away while compaction runs, the monitor may return once to continue the interrupted task. If switching stalls, open the target manually.

## Privacy and troubleshooting

Keep debugging ports local to a trusted machine. The client reads `DevToolsActivePort` and connects directly to the browser WebSocket. Chromium may still serve `/json/list` and `/json/version`. Other local programs may discover the random path and control the app. Never forward or expose the port. To disable it, exit Codex when idle and restart through the regular shortcut. Stopping the monitor alone leaves the port open.

The monitor reads local session files and the thread database. The local `state.json` stores counts, paths and checkpoint fingerprints. Version 2 removes legacy excerpts when saving. Keep logs, settings, session files and state private. Report only sanitized error codes and steps to reproduce. Desktop updates may change the UI this tool depends on.

For detailed diagnostics see [the Chinese guide](README_双击启动.txt). To verify a download, compare `Get-FileHash .\Codex-Auto-Compact-Windows.zip -Algorithm SHA256` with `SHA256SUMS.txt` from the same release.

[MIT License](LICENSE) © 2026 DicSeek
