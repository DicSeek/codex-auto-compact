# Codex Auto Compact · Codex 自动压缩

[English](README.en.md) · [下载 Windows ZIP](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip) · [版本与校验值](https://github.com/DicSeek/codex-auto-compact/releases/latest) · [完整使用说明](README_双击启动.txt) · [MIT](LICENSE)

在 Windows 上监控 Codex 长会话，到达设定阈值后选择 `/compact`。需要接续时，程序会等会话记录确认压缩完成，再向原会话发送一次继续指令。**后台直连时，Codex 可以保持最小化，你可以在其他程序里继续打字。**

这是独立的社区工具，与 OpenAI 没有官方隶属关系。使用 Python 标准库和 Windows 自带组件，无需安装第三方 pip 包。桌面界面和继续指令目前使用中文。

![面板示例，虚构会话展示当前压缩条件](docs/panel.png)

*图中会话均为虚构示例。仅次数模式取上次压缩以来助手消息数和模型响应数中的较大值。一次用户提问可能产生多次响应。*

## v2.0.3 免安装版

次数模式达到 80 次后会检查能否安全中断。后台进程按编号分别跟踪，收到对应退出记录后，默认再等 3 秒就复查。工具仍在运行、脚本只返回部分结果或等待审批时会暂缓。95 次紧急提醒也保留这些保护。新建会话的侧栏临时编号与实际会话编号不同时，使用同一行的归档编号核对目标，切换后再核对可见输入框。

完整解压 Windows x64 便携包，在可写目录双击 `CodexAutoCompact.exe`，核对账号和设置后点击「启动监控」。加 `--start` 可直接开始。请保留整个 `_internal` 目录。首次启用前无需重启 Codex 或更改全局配置。

自动模式使用最近一次上报的上下文用量，默认达到 80% 触发，92% 紧急提醒。独立响应次数保护默认为 90 和 95 次。无可靠用量时回退至计数阈值。工具未返回、处于审批或初始响应阶段时会暂缓中断。面板区分指令送达、实际执行和结果证据，仍需复核外部操作。

旧设置缺少 `threshold_mode` 时继续按原来的次数判断。新安装默认选择自动模式。自动模式下，即使上下文只用到 20%，模型已经响应 90 次也会触发次数保护。面板同时显示两项用量、保护线、紧急线和实际命中的条件。

接续检查点现在使用单行文本。旧版窗口写入的换行形式也能核对。回执超时后只观察原会话，匹配后可继续跟踪，不会自动重发。接续中任一工具失败都会保留到回合结束，稍后的成功不会消除失败。升级时会按原有读取位置复核仍在执行的接续回合。原生压缩中断后，面板可按原任务类型重试，提交前还会核对服务实例、会话和回合。

运行统计将提交时结果不明的请求单独列出。同一条请求之后仍可能得到送达、执行和结果证据。模拟扫描保留 WOULD-COMPACT 提示，不会将模拟启停、告警或接续确认混入真实统计。

新版按 `CODEX_HOME` 使用跨目录锁 `.codex-auto-compact.lock`。其他目录的新版面板仅预览，停止命令只针对本目录。锁在进程退出后由系统释放，空文件可以保留。旧版没有此保护，升级前请关闭旧监控。运行 `--dry-run --stop` 只显示模拟提示。

## 源码版第一次使用

准备好 Windows 版 Codex、带 tkinter 的 Python 3.9 或更高版本，以及 Windows PowerShell 5.1。先在 Codex 中打开过一个本地会话。

> [!IMPORTANT]
> 从桌面快捷方式启动监控时，默认允许切换会话、中断运行中的任务并在压缩后继续。停止可能打断工具，已经完成的写入或外部操作会保留。建议先用「仅计数」熟悉面板，重要任务执行期间尤其如此。

1. [下载 Windows 包](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip)，将全部文件解压到一个固定、可写的目录。
2. **先看计数**。在该目录打开 PowerShell，运行 `python -X utf8 control_panel.py`。面板首次以只读预览打开。在「设置」中勾选「仅计数」，保存后点击「启动监控」。已有面板时请直接查看其当前状态。
3. **可选的后台直连**。等 Codex 空闲后手动退出，再双击 `Start_Codex_CDP.bat`。启动器按当前账号的数据目录识别已有实例，自动选择本机空闲端口。
4. **启用自动压缩**。在设置里取消「仅计数」，按需选择中断接续和自动切换，保存并确认显示「正在监控」和「后台直连已就绪」。按 F5 可刷新。需要限定范围时，选中一行并点击「只监控选中项」。
5. **以后双击使用**。运行一次 `Install_Desktop_Shortcut.bat` 创建「Codex 自动压缩」桌面图标。以后先运行 `Start_Codex_CDP.bat`，再双击桌面图标。关闭面板会停止由该面板启动的监控，最小化则会继续运行。

**升级已有安装**。等当前压缩与接续完成后，停止监控并退出面板。保留原目录内的 `state.json` 和 `panel_settings.json`，解压新版覆盖程序文件，重新打开面板并核对标题栏版本。只在旧面板里按「停止监控」再按「启动监控」仍会运行旧代码。英文 Windows 也可以在带有中文、空格或表情的桌面目录创建快捷方式。

## 什么时候会执行操作

| 情况 | 默认面板行为 |
| --- | --- |
| 任务仍在运行，达到阈值 | 核对目标会话、记录和输入框。请求停止后，只有确认原任务中断才会尝试压缩。每两条真实压缩记录之间最多主动中断一次。 |
| 监控停止任务时同步暂停了目标 | 核对内部暂停通知、原会话目标状态和中断回合。压缩成功并结束后，点击一次「恢复目标」，再核对目标运行记录。 |
| 压缩本身被中断 | 保留计数，等待新任务或人工重试。空闲压缩只重试压缩，接续流程按原任务类型恢复。 |
| 正常结束，达到阈值 | 等待 20 秒无新记录后尝试压缩。正常完成的任务不会因此收到继续指令。 |
| 工作区访问失败 | 默认仅检查近期结构化错误。首次扫描历史记录、已有工具调用或工作目录不可读时不自动恢复。每个压缩周期最多尝试一次。 |
| 存在草稿、附件或目标有歧义 | 暂缓操作。用户接手后会重新核对会话和任务，遇到结果不明的操作会暂停并提示检查。 |
| 子代理会话 | 只计数。默认监控最近 48 小时有更新的主会话。 |

## 选择连接方式

面板自动模式优先使用已有本机服务实际托管的会话，默认最多并行 3 个，其他会话使用串行桌面操作。主账号可在确认旧端口失效和普通实例身份后使用窗口自动化。面板默认使用 `auto`。CDP 直连核对当前可见输入框所属的会话 ID，并检查活动侧栏与页面路由是否一致。即使空闲或中断后输入框上方的空区域被隐藏，仍可核对会话。启动参数里可能过期的 ID 不参与判断。

自动切换会改变 Codex 内显示的会话。每次达标只尝试一次侧栏切换，不主动刷新窗口。需要继续任务时，监控会等当前会话完成压缩和接续后再处理排队的普通会话。如果期间你切到了别处，压缩完成后可以为接续切回原会话一次。若显示「等待手动打开」，请打开对应会话。

**主账号缺少握手文件时，`auto` 会使用 Windows 窗口自动化，可能将窗口带到前台。** 副账号或握手异常时等待直连。接续期间若浏览器实例发生变化，请按面板提示手动核对原会话。

如果始终不希望唤起窗口，在监控停止后用以下命令单独运行。命令行参数和面板设置相互独立。

```powershell
.\Start_Auto_Compact.bat --trigger cdp --switch-threads --resume-after-compact
```

| 用途 | PowerShell 命令 |
| --- | --- |
| 查询状态 | `.\Start_Auto_Compact.bat --status` |
| 持续计数 | `.\Start_Auto_Compact.bat --trigger none` |
| 仅压缩已打开且空闲的会话 | `.\Start_Auto_Compact.bat --trigger cdp` |
| 查看所有参数 | `.\Start_Auto_Compact.bat --help` |
| 停止当前账号监控 | `.\Stop_Auto_Compact.bat` |

### 同时使用两个账号

主账号默认使用 `%USERPROFILE%\.codex`。在程序目录另开 PowerShell，运行以下命令打开副账号和对应面板。

```powershell
$env:CODEX_HOME = "$env:USERPROFILE\.codex-account"
.\Start_Codex_CDP.bat
python -X utf8 control_panel.py
```

核对标题栏显示「副账号」后，按需启动监控。两个账号可共用程序目录。副账号的设置、状态、日志、锁和停止信号使用 `account-` 前缀。旧配置中的端口字段会被忽略。详见[双开配置和故障排查](README_双击启动.txt)。

## 隐私与限制

- 仅在可信电脑上开启 CDP。客户端直接读取 `DevToolsActivePort` 并连接浏览器 WebSocket。Chromium 仍可能提供 `/json/list` 和 `/json/version`，本机其他进程可能发现随机路径并控制页面。请勿转发或向局域网、互联网开放端口。停止监控不会关闭 Codex 的调试端口，空闲时退出并用普通入口重启 Codex 即可关闭。
- 监控读取本地会话记录和会话数据库。`state.json` 保存计数、路径和检查点指纹，升级时清除旧回复摘录。日志、状态文件、设置和会话文件都应留在本机。反馈问题时仅提供脱敏后的错误码、版本和复现步骤。
- 工具会操作桌面端已有的压缩菜单和发送按钮。Codex 更新后页面结构可能变化。若显示「需手动确认」，先检查原会话，避免重复发送。

## 开发与验证

在 Windows 源码目录运行以下命令。测试使用合成记录、模拟界面和本机回环服务器，无需登录 Codex。页面识别测试使用独立临时目录运行无头 Chrome 或 Edge。两者都未安装时本地会跳过此项，GitHub 自动测试要求此项通过。

```powershell
python -X utf8 -m unittest discover -v
python -X utf8 test_state.py
python -X utf8 tools/build_release.py
# Windows x64 便携包和源码包，使用装有 PyInstaller 6.22.3 的 Python 3.13 构建环境
python -X utf8 tools/build_portable.py
python -X utf8 tools/verify_release.py
# 需要同步本机交付目录时，指定目录会收到版本包、校验清单和中文名源码包
python -X utf8 tools/verify_release.py --mirror D:\YourReleaseDirectory
# 切换后核对已安装的便携文件。混合安装还会核对解压的源码文件
python -X utf8 tools/verify_release.py --installed D:\YourReleaseDirectory
```

[Windows 自动测试](https://github.com/DicSeek/codex-auto-compact/actions/workflows/windows.yml)会检查离线用例、状态机和源码包。发布时先提交改动，构建脚本从 `app_version.py` 读取版本并检查说明文件。便携构建在 `dist/v版本号/` 生成两个 ZIP、`SHA256SUMS.txt` 和含本地提交号的 `RELEASE.json`，同时更新 `dist/` 的固定名称源码包。可用 `Get-FileHash .\Codex-Auto-Compact-Windows.zip -Algorithm SHA256` 核对下载文件。旧版子目录仅供回退。

### 隔离稳定性测试

以下命令使用临时目录和合成会话。第一项按真实时间持续扫描，第二项推进 30 天模拟时间，覆盖断连、回执丢失、分段写入、读盘恢复和工具失败。需要单独验证真实本机服务与模拟模型时，可设置 `$env:AUTO_COMPACT_NATIVE_TEST='1'` 后运行 `python -X utf8 -m unittest test_native_integration -v`。请使用较短的临时目录，以便创建本地控制套接字。

```powershell
$env:CAC_SOAK_SECONDS='1800'
$env:CAC_STRESS_THREADS='128'
$env:CAC_STRESS_WAVES='12'
python -X utf8 -m unittest test_endurance -v
```

[MIT License](LICENSE) © 2026 DicSeek
