# Codex Auto Compact · Codex 自动压缩

[English](README.en.md) · [下载 Windows ZIP](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip) · [版本与校验值](https://github.com/DicSeek/codex-auto-compact/releases/latest) · [完整使用说明](README_双击启动.txt) · [MIT](LICENSE)

在 Windows 上监控 Codex 长会话，到达设定阈值后选择 `/compact`。需要接续时，程序会等会话记录确认压缩完成，再向原会话发送一次继续指令。**后台直连时，Codex 可以保持最小化，你可以在其他程序里继续打字。**

这是独立的社区工具，与 OpenAI 没有官方隶属关系。使用 Python 标准库和 Windows 自带组件，无需安装第三方 pip 包。桌面界面和继续指令目前使用中文。

![面板示例，当前会话计数为 64/80，另一个会话正在等待压缩](docs/panel.png)

*图中会话均为虚构示例。计数取上次压缩以来助手消息数和模型响应数中的较大值。一次用户提问可能产生多次响应。*

## 第一次使用

准备好 Windows 版 Codex、带 tkinter 的 Python 3.9 或更高版本，以及 Windows PowerShell 5.1。先在 Codex 中打开过一个本地会话。

> [!IMPORTANT]
> 从桌面快捷方式启动监控时，默认允许切换会话、中断运行中的任务并在压缩后继续。停止可能打断工具，已经完成的写入或外部操作会保留。建议先用「仅计数」熟悉面板，重要任务执行期间尤其如此。

1. [下载 Windows 包](https://github.com/DicSeek/codex-auto-compact/releases/latest/download/Codex-Auto-Compact-Windows.zip)，将全部文件解压到一个固定、可写的目录。
2. **先看计数**。在该目录打开 PowerShell，运行 `python -X utf8 control_panel.py`。面板首次以只读预览打开。在「设置」中勾选「仅计数」，保存后点击「启动监控」。已有面板时请直接查看其当前状态。
3. **开启后台直连**。等 Codex 空闲后手动退出，再双击 `Start_Codex_CDP.bat`。启动器使用本机端口 `19222`，遇到已有实例或端口冲突会提示，不会结束进程。
4. **启用自动压缩**。在设置里取消「仅计数」，按需选择中断接续和自动切换，保存并确认显示「正在监控」和「后台直连已就绪」。按 F5 可刷新。需要限定范围时，选中一行并点击「只监控选中项」。
5. **以后双击使用**。运行一次 `Install_Desktop_Shortcut.bat` 创建「Codex 自动压缩」桌面图标。以后先运行 `Start_Codex_CDP.bat`，再双击桌面图标。关闭面板会停止由该面板启动的监控，最小化则会继续运行。

**升级已有安装**。等当前压缩与接续完成后，停止监控并退出面板。保留原目录内的 `state.json` 和 `panel_settings.json`，解压新版覆盖程序文件，重新打开面板并核对标题栏版本。只在旧面板里按「停止监控」再按「启动监控」仍会运行旧代码。英文 Windows 也可以在带有中文、空格或表情的桌面目录创建快捷方式。

## 什么时候会执行操作

| 情况 | 默认面板行为 |
| --- | --- |
| 任务仍在运行，计数达到 80 | 核对目标会话、记录和输入框。请求停止后，只有确认原任务中断才会尝试压缩。每两条真实压缩记录之间最多主动中断一次。 |
| 正常结束，计数达到 80 | 等待 20 秒无新记录后尝试压缩。正常完成的任务不会因此收到继续指令。 |
| 长会话直接回复「无法访问工作区」 | 开启接续时，若刚结束的主会话本轮未调用工具、计数达到 `max(40, 阈值整除 2)` 且符合其他保护条件，可提前尝试压缩和接续。每个压缩周期最多尝试一次。此功能无法修复真实的访问权限。 |
| 存在草稿、附件或目标有歧义 | 暂缓操作。用户接手后会重新核对会话和任务，遇到结果不明的操作会暂停并提示检查。 |
| 子代理会话 | 只计数。默认监控最近 48 小时有更新的主会话。 |

## 选择连接方式

面板默认使用 `auto`。CDP 直连核对当前可见输入框所属的会话 ID，并检查活动侧栏与页面路由是否一致。即使空闲或中断后输入框上方的空区域被隐藏，仍可核对会话。启动参数里可能过期的 ID 不参与判断。

自动切换会改变 Codex 内显示的会话。每次达标只尝试一次侧栏切换，不主动刷新窗口。需要继续任务时，监控会等当前会话完成压缩和接续后再处理排队的普通会话。如果期间你切到了别处，压缩完成后可以为接续切回原会话一次。若显示「等待手动打开」，请打开对应会话。

**如果端口未开启，`auto` 会退回 Windows 窗口自动化，可能将窗口带到前台。** 已经通过 CDP 绑定的接续操作会等待原端口恢复。

如果始终不希望唤起窗口，在监控停止后用以下命令单独运行。命令行参数和面板设置相互独立。

```powershell
.\Start_Auto_Compact.bat --trigger cdp --cdp-port 19222 --switch-threads --resume-after-compact
```

| 用途 | PowerShell 命令 |
| --- | --- |
| 查询状态 | `.\Start_Auto_Compact.bat --status` |
| 持续计数 | `.\Start_Auto_Compact.bat --trigger none` |
| 仅压缩已打开且空闲的会话 | `.\Start_Auto_Compact.bat --trigger cdp` |
| 查看所有参数 | `.\Start_Auto_Compact.bat --help` |
| 停止本目录监控 | `.\Stop_Auto_Compact.bat` |

双账号请分开程序目录、`CODEX_HOME`、用户数据目录和端口，例如主账号用 `19222`、副账号用 `19223`。切换端口本身不会切换账号。详见[双开配置和故障排查](README_双击启动.txt)。

## 隐私与限制

- 仅在可信电脑上开启 CDP。本机其他进程可能通过调试端口控制页面。请勿转发或向局域网、互联网开放端口。停止监控不会关闭 Codex 的调试端口，空闲时退出并用普通入口重启 Codex 即可关闭。
- 监控读取本地会话记录和会话数据库。`state.json` 可能保存最近助手回复的前 500 个字符。日志、状态文件、设置和会话文件都应留在本机。反馈问题时仅提供脱敏后的错误码、版本和复现步骤。
- 工具会操作桌面端已有的压缩菜单和发送按钮。Codex 更新后页面结构可能变化。若显示「需手动确认」，先检查原会话，避免重复发送。

## 开发与验证

在 Windows 源码目录运行以下命令。测试使用合成记录、模拟界面和本机回环服务器，无需登录 Codex。页面识别测试使用独立临时目录运行无头 Chrome 或 Edge。两者都未安装时本地会跳过此项，GitHub 自动测试要求此项通过。

```powershell
python -X utf8 -m unittest discover -v
python -X utf8 test_state.py
python -X utf8 tools/build_release.py
```

[Windows 自动测试](https://github.com/DicSeek/codex-auto-compact/actions/workflows/windows.yml)会检查离线用例、状态机和打包流程。打包脚本按固定清单生成 `dist/Codex-Auto-Compact-Windows.zip` 和 `dist/SHA256SUMS.txt`。用 `Get-FileHash .\Codex-Auto-Compact-Windows.zip -Algorithm SHA256` 可核对下载文件。

[MIT License](LICENSE) © 2026 DicSeek
