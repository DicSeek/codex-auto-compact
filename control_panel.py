"""Codex 自动压缩的 Windows 桌面入口。监控和只读预览均在工作线程运行。"""
import ctypes
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from queue import Empty, Queue

import auto_compact as ac
import codex_launcher

HERE = Path(ac.HERE)
SETTINGS = HERE / (ac.PROFILE.prefix + "panel_settings.json")
PANEL_LOCK = HERE / (ac.PROFILE.prefix + "panel.lock")
SHOW = HERE / (ac.PROFILE.prefix + "panel.show")
TITLE = "Codex 自动压缩"
DEFAULTS = {"threshold": 80, "idle": 20, "thread": "", "count_only": False, "resume_after_compact": True,
            "switch_threads": True, "allow_mouse_move": True, "context_percent": 80, "urgent_percent": 92,
            "threshold_mode": "auto", "trigger": "auto", "native_workers": 3, "workspace_recovery": "structured",
            "compact_subagents": False, "notify": False}
CHANNELS = {"auto": "自动选择", "native": "仅原生服务", "cdp": "仅后台直连", "ui": "仅窗口自动化"}
MODES = {"auto": "占用率与次数保护", "tokens": "仅上下文占用率", "count": "仅响应次数"}
RECOVERY = {"structured": "仅结构化错误", "off": "关闭", "strict-text": "兼容直接报错"}
GREEN = "#08675d"
INK = "#142e30"
MUTED = "#526869"
PAPER = "#ffffff"
LINE = "#dce6e4"
TINT = "#eaf7f3"
AMBER = "#935116"
FONT = "Microsoft YaHei UI"


def options(values):
    """面板和命令行共用同一套监控参数。不接受损坏设置中的隐式真值。"""
    if not isinstance(values, dict) or values.keys() != DEFAULTS.keys():
        raise ValueError("设置不完整。")
    threshold, idle, thread = values["threshold"], values["idle"], values["thread"]
    if type(threshold) is not int or not 1 <= threshold <= 9999:
        raise ValueError("压缩阈值请输入 1 到 9999 的整数。")
    if type(idle) is not int or not 0 <= idle <= 86400:
        raise ValueError("空闲秒数请输入 0 到 86400 的整数。")
    if not isinstance(thread, str) or (thread and not ac.THREAD_ID.fullmatch(thread)):
        raise ValueError("会话 ID 不正确，请重新选择。")
    if any(type(values[k]) is not bool for k, default in DEFAULTS.items() if type(default) is bool):
        raise ValueError("监控模式无效。")
    if (any(type(values[k]) is not int for k in ("context_percent", "urgent_percent", "native_workers"))
            or not 1 <= values["context_percent"] <= values["urgent_percent"] <= 100
            or not 1 <= values["native_workers"] <= 8):
        raise ValueError("占用率须在 1 到 100 之间，紧急线不得低于触发线，并行数须在 1 到 8 之间。")
    if any(not isinstance(values[k], str) or values[k] not in choices for k, choices in (
            ("trigger", CHANNELS), ("threshold_mode", MODES), ("workspace_recovery", RECOVERY))):
        raise ValueError("连接方式、阈值方式或工作区恢复设置无效。")
    args = ["--threshold", str(threshold), "--hard-cap", str(max(95, threshold)), "--idle-seconds", str(idle),
            "--context-percent", str(values["context_percent"]), "--urgent-percent", str(values["urgent_percent"]),
            "--threshold-mode", values["threshold_mode"], "--native-workers", str(values["native_workers"]),
            "--workspace-recovery", values["workspace_recovery"]]
    if thread:
        args += ["--thread", thread]
    args += ["--trigger", "none" if values["count_only"] else values["trigger"]]
    if values["notify"]:
        args.append("--notify")
    if values["compact_subagents"] and not values["count_only"]:
        args.append("--compact-subagents")
    if not values["count_only"] and values["resume_after_compact"]:
        args.append("--resume-after-compact")
    if values["switch_threads"] and not values["count_only"]:
        args.append("--switch-threads")
    if values["allow_mouse_move"] and not values["count_only"]:
        args.append("--allow-mouse-move")
    return args


def load_settings():
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return DEFAULTS.copy()
    if isinstance(data, dict):
        data.pop("cdp_port", None)
        # New installs use DEFAULTS. Old panels had only a response threshold.
        data.setdefault("threshold_mode", "count")
        for key in ("resume_after_compact", "switch_threads", "allow_mouse_move", "context_percent", "urgent_percent",
                    "trigger", "native_workers", "workspace_recovery", "compact_subagents", "notify"):
            data.setdefault(key, DEFAULTS[key])
    options(data)
    return data


def describe_age(mtime_ns, now):
    seconds = max(0, now - mtime_ns / 1e9)
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    return f"{int(seconds // 3600)} 小时前"


def shorten(text, width, measure, suffix=""):
    """按实际字体宽度截断，避免中英文混排时挤掉计数或只显示半个字。"""
    if measure(text) <= width:
        return text
    if suffix and text.endswith(suffix) and measure("…" + suffix) <= width:
        text = text[:-len(suffix)]
    else:
        suffix = ""
    left, right = 0, len(text)
    while left < right:
        mid = (left + right + 1) // 2
        if measure(text[:mid] + "…" + suffix) <= width:
            left = mid
        else:
            right = mid - 1
    return text[:left].rstrip() + "…" + suffix


def rows_for(active, names, cfg):
    """同一会话的重复记录只显示一次，决策层会阻止对它进行操作。"""
    cfg = ac.channel_config(cfg)
    rows = {}
    for st in sorted(active.values(), key=ac.activity_ns, reverse=True):
        tid = st["thread_id"] or ac.file_thread_id(st["path"])
        if not tid:
            continue
        if tid in rows:
            rows[tid]["status"] = "记录重复"
            rows[tid]["hint"] = ac.HINTS["DUPLICATE-ROLLOUT"]
            rows[tid]["retry_key"] = None
            continue
        name, same = names.get(tid, ("", 0))
        suffix = f" · {tid[-6:]}" if not name or same > 1 else ""
        status, hint = ac.session_status(st, cfg, names)
        retry_key = ac.menu_retry_key(st, cfg, names)
        if retry_key and st["resume_turn"] and not ac.binding_matches(st, cfg, names):
            retry_key = None
        rows[tid] = {
            "name": (name or "未命名") + suffix, "suffix": suffix, "status": status,
            "hint": hint, "count": ac.turn_count(st), "retry_key": retry_key,
            "retry_label": ("重试压缩" if not st["resume_turn"] else
                            "重试压缩并恢复目标" if st["goal_pause"] == "paused" else "重试压缩并继续"),
            "urgent": bool(st["read_error"] or st["verification"] == "review" or st["resume_stage"] == "manual"
                           or not ac.is_subagent(st) and ac.policy.reached(st, cfg) and not st["skip_history"]),
            "ratio": ac.policy.ratio(st), "capacity": ac.policy.capacity(st, cfg), "basis": ac.policy.basis(st, cfg),
            "thresholds": ac.policy.threshold_summary(st, cfg), "reason": ac.policy.trigger_reason(st, cfg),
            "hits": ac.policy.threshold_hits(st, cfg), "protection": ac.policy.protection_line(cfg),
            "threshold": cfg.threshold, "urgent_percent": cfg.urgent_percent, "hard_cap": cfg.hard_cap,
            "target": cfg.context_percent, "pending": len(st["pending_calls"]) + len(st["pending_events"]),
            "results": st["verify_progress"], "verification": st["verification"],
            "todo": len(set(st["checkpoint_todo"]) - set(st["plan_done"])),
            "model": st["model"] or "模型待识别", "comp": st["compacted"], "sub": ac.is_subagent(st),
            "mtime": ac.activity_ns(st), "asst": st["asst"], "resp": st["resp"], "invalid": st["invalid_lines"],
        }
    return rows


def worker(events, values, cancel=None, visible=None, external_config=None, refresh=None, preview_states=None,
           retry_requests=None, report_channel=False):
    """只通过队列返回纯数据，工作线程不持有任何 Tk 对象。"""
    def publish(active, failed, dirty=False):
        if visible is not None and not visible.is_set() and not (failed or dirty):
            return
        warning = "无法保存状态，请检查文件夹写入权限。" if dirty else ""
        if failed:
            warning = warning or "部分会话读取或触发失败，请查看日志。"
        names = ac.display_names()
        resolved, channel = ac.channel_status(cfg)
        if report_channel:
            events.put(("preview-channel" if cancel is None else "channel", None, channel))
        if not names and active and resolved.trigger == "ui" and not cfg.dry_run:
            warning = warning or "未读到会话标题，暂时只计数。请检查 Codex 数据目录。"
        events.put(("snapshot" if cancel is None else "rows", rows_for(active, names, resolved), warning))

    error = ""
    try:
        args = options(values)
        cfg = external_config or ac.parse_args(args)
        if not os.path.isdir(ac.SESSIONS):
            raise OSError(f"找不到会话目录，请先在 Codex 中打开会话。\n{ac.SESSIONS}")
        if cancel is None:
            states = preview_states if preview_states is not None else {}
            if not states or external_config:
                states.clear()
                states.update(ac.load_states())
            publish(*ac.scan_once(states, cfg, act=False))
        else:
            if cfg.trigger == "ui" and not ac.ui_available():
                raise OSError("缺少 uia_compact.ps1 或 Windows PowerShell，请检查安装或选用仅计数。")
            result = ac.main(args, on_scan=publish, cancel=cancel, refresh=refresh, retry_requests=retry_requests)
            if result and not ac.monitor_running():
                error = ("当前账号已由其他目录监控，本面板仅预览。" if ac.monitor_elsewhere()
                         else "监控已退出，请检查日志和文件夹写入权限。")
    except Exception as exc:  # noqa: BLE001 - 线程出口要把异常交还给面板
        error = str(exc)
        if cancel is not None:
            ac.log(f"PANEL-ERROR {exc!r}")
    finally:
        events.put(("done" if cancel is not None else "preview", None, error))


def stop_external(events):
    try:
        error = "未能确认停止，请检查日志。" if ac.request_stop() else ""
    except OSError as exc:
        error = str(exc)
    events.put(("stopped", None, error))


def launch_background(events):
    try:
        ok, message = codex_launcher.start_codex()
    except Exception:  # noqa: BLE001 - 确保工作线程退出时按钮恢复可用
        ok, message = False, "启动 Codex 时发生错误，请检查安装与账号目录。"
    events.put(("launched", ok, message))


class Panel:
    def __init__(self, root, autostart):
        self.root = root
        self.events = Queue()
        self.visible = threading.Event()
        self.visible.set()
        self.request_scan = threading.Event()
        self.retry_requests = Queue()
        self.preview_states = {}
        self.cancel = None
        self.external_config = None
        self.elsewhere = False
        self.stopping_external = False
        self.previewing = self.external = self.closing = self.restart = False
        self.error = self.warning = ""
        self.next_preview = self.last_refresh = 0
        self.rows = {}
        self.dialog = None
        self.launching = False
        self.launch_button = None
        self.settings_invalid = False
        try:
            self.values = load_settings()
        except (OSError, ValueError, RecursionError):
            self.values = DEFAULTS.copy()
            self.settings_invalid = True
            self.error = "设置文件无法读取。请打开设置，确认并保存后再启动。"
            autostart = False
        root.title(f"{TITLE} · {ac.PROFILE.label}  v{ac.VERSION}")
        root.configure(bg=PAPER)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.callback_error
        if (HERE / "auto_compact.ico").is_file() and os.name == "nt":
            root.iconbitmap(default=str(HERE / "auto_compact.ico"))
        self.scale = max(1, root.winfo_fpixels("1i") / 96)
        p = self.px
        w = min(p(800), root.winfo_screenwidth() - p(32))
        h = min(p(630), root.winfo_screenheight() - p(90))
        root.minsize(min(w, p(650)), min(h, p(440)))
        root.geometry(f"{w}x{h}+{(root.winfo_screenwidth()-w)//2}+{max(0,(root.winfo_screenheight()-h)//2-30)}")
        self.draw()
        self.refresh_external()
        self.render_controls()
        if autostart:
            self.start()
        self.tick()

    def px(self, n):
        return round(n * self.scale)

    def label(self, parent, text="", size=10, color=INK, bold=False, **kw):
        return tk.Label(parent, text=text, fg=color, bg=parent["bg"], anchor="w", padx=0, pady=0,
                        font=(FONT, size, "bold" if bold else "normal"), **kw)

    def button(self, parent, text, cmd, primary=False):
        return ttk.Button(parent, text=text, command=cmd, cursor="hand2",
                          style="Primary.TButton" if primary else "TButton")

    def draw(self):
        p, root = self.px, self.root
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", font=(FONT, 10), background=PAPER, foreground=INK)
        for key, background, fg, border, hover in (
            ("TButton", PAPER, INK, "#c9d8d5", "#f0f6f5"),
            ("Primary.TButton", GREEN, PAPER, GREEN, "#07554d"),
        ):
            style.configure(key, background=background, foreground=fg, bordercolor=border,
                            lightcolor=background, darkcolor=background, padding=(p(14), p(7)), width=0)
            style.map(key, background=[("disabled", LINE), ("active", hover)],
                      foreground=[("disabled", MUTED)], bordercolor=[("active", GREEN)])
        style.configure("TCheckbutton", background=PAPER, foreground=MUTED)
        style.map("TCheckbutton", background=[("active", PAPER)])
        style.configure("Treeview", rowheight=p(39), fieldbackground=PAPER, background=PAPER,
                        bordercolor=LINE, foreground=INK, borderwidth=0)
        style.map("Treeview", background=[("selected", "#e0f3ee")], foreground=[("selected", GREEN)])
        style.configure("Treeview.Heading", background="#f3f7f6", relief="flat", foreground=MUTED,
                        font=(FONT, 9, "bold"), padding=(p(8), p(7)), borderwidth=0)
        style.configure("Horizontal.TProgressbar", background=GREEN, troughcolor="#cce5df",
                        bordercolor=TINT, lightcolor=GREEN, darkcolor=GREEN, thickness=p(7))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)
        top = tk.Frame(root, bg=PAPER)
        top.grid(row=0, sticky="ew", padx=p(25), pady=(p(21), p(17)))
        header = tk.Frame(top, bg=PAPER)
        header.pack(side="left", fill="x", expand=True)
        self.badge = self.label(header, "监控未启动", 16, INK, True)
        self.badge.pack(anchor="w")
        self.channel = self.label(header, "正在检查连接通道…", 9, MUTED, justify="left", wraplength=p(370))
        self.channel.pack(anchor="w", pady=(p(3), 0))
        header.bind("<Configure>", lambda e: self.channel.configure(wraplength=max(p(155), e.width - p(6))))
        self.toggle_btn = self.button(top, "启动监控", self.toggle, True)
        self.toggle_btn.pack(side="right")
        self.settings_btn = self.button(top, "设置", self.settings)
        self.settings_btn.pack(side="right", padx=(0, p(10)))

        hero = tk.Frame(root, bg=TINT, padx=p(19), pady=p(14))
        hero.grid(row=1, sticky="ew", padx=p(25))
        hero.columnconfigure(0, weight=1)
        self.focus_name = self.label(hero, "正在读取会话…", 11, GREEN, True)
        self.focus_name.configure(width=1)
        self.title_font = font.Font(root=root, font=self.focus_name["font"])
        self.focus_name.bind("<Configure>", self.fit_title)
        self.focus_name.grid(row=0, column=0, sticky="ew")
        self.count = self.label(hero, "", 12, GREEN, True)
        self.count.grid(row=0, column=1, sticky="e", padx=(p(12), 0))
        self.progress = ttk.Progressbar(hero, maximum=100)
        self.progress.grid(row=1, column=0, columnspan=2, sticky="ew", pady=p(10))
        self.thresholds = self.label(hero, "", 9, MUTED, justify="left", wraplength=p(560))
        self.thresholds.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, p(4)))
        self.hint = self.label(hero, "", 10, INK, justify="left", wraplength=p(560))
        self.hint.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.retry_btn = self.button(hero, "重试压缩并继续", self.retry_menu)
        self.retry_btn.grid(row=4, column=0, columnspan=2, sticky="w", pady=(p(8), 0))
        self.retry_btn.grid_remove()
        def wrap_summary(event):
            for label in (self.hint, self.thresholds):
                label.configure(wraplength=max(p(160), event.width - p(44)))

        hero.bind("<Configure>", wrap_summary)

        tools = tk.Frame(root, bg=PAPER)
        tools.grid(row=2, sticky="ew", padx=p(25), pady=(p(19), p(9)))
        self.summary = self.label(tools, "最近会话", 11, INK, True)
        self.summary.pack(side="left")
        self.show_sub = tk.BooleanVar(value=False)
        ttk.Checkbutton(tools, text="显示子代理", variable=self.show_sub, command=self.render).pack(side="right")

        area = tk.Frame(root, bg=PAPER, highlightthickness=1, highlightbackground=LINE)
        area.grid(row=3, sticky="nsew", padx=p(25))
        self.table = ttk.Treeview(area, columns=("name", "progress", "comp", "status", "age"),
                                  show="headings", height=4, selectmode="browse")
        for key, title, width, anchor in [("name", "会话", 205, "w"), ("progress", "占用 / 次数", 114, "center"),
                                           ("comp", "已压缩", 80, "center"), ("status", "状态", 125, "center"),
                                           ("age", "最近更新", 111, "center")]:
            self.table.heading(key, text=title, anchor=anchor)
            self.table.column(key, width=p(width), minwidth=p(75), stretch=key == "name", anchor=anchor)
        bar = ttk.Scrollbar(area, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        self.table.tag_configure("sub", foreground=MUTED)
        self.table.tag_configure("warn", foreground=AMBER)
        self.table.tag_configure("urgent", foreground="#a62a1d", background="#fff1ed")
        self.table.bind("<<TreeviewSelect>>", self.show_detail)
        self.table.bind("<Double-1>", self.details)
        self.table.bind("<Return>", self.details)
        self.table.bind("<Configure>", self.fit_table)
        self.row_font = font.Font(root=root, font=(FONT, 10))
        self.table.bind("<ButtonRelease-1>", self.fit_table, add="+")
        self.empty = self.label(area, "", 10, MUTED)
        bottom = tk.Frame(root, bg=PAPER)
        bottom.grid(row=4, sticky="ew", padx=p(25), pady=(p(12), p(17)))
        self.foot = self.label(bottom, "", 9, MUTED, justify="left", wraplength=p(480))
        self.foot.pack(side="left", fill="x", expand=True)
        self.button(bottom, "运行日志", self.open_log).pack(side="right")
        self.button(bottom, "运行统计", self.metrics).pack(side="right", padx=(0, p(8)))
        self.scope_btn = self.button(bottom, "只监控选中项", self.set_scope)
        self.scope_btn.pack(side="right", padx=(0, p(8)))
        bottom.bind("<Configure>", lambda e: self.foot.configure(wraplength=max(p(145), e.width - p(350))))
        root.bind("<F5>", lambda _: self.request_refresh())
        root.bind("<Control-comma>", lambda _: self.settings())

    def selected(self):
        selection = self.table.selection()
        return selection[0] if selection and selection[0] in self.rows else ""

    def render(self):
        now = time.time()
        selected = self.selected()
        shown = {k: row for k, row in self.rows.items() if self.show_sub.get() or not row["sub"]}
        # 保持选择和滚动位置。后台刷新时不要打断用户浏览。
        old_order = self.table.get_children()
        reordered = old_order != tuple(shown)
        scroll = self.table.yview()[0]
        was_visible = bool(selected and self.table.bbox(selected))
        for tid in old_order:
            if tid not in shown:
                self.table.delete(tid)
        for pos, (tid, row) in enumerate(shown.items()):
            tag = "sub" if row["sub"] else ("warn" if row["status"] in (
                "已暂停", "标题重复", "标题不可用", "记录重复", "标识不符", "稍后重试", "需手动确认") else "main")
            if row["urgent"]:
                tag = "urgent"
            usage = f"{row['ratio']:.0f}%" if row["ratio"] is not None else "—"
            values = ("  " + row["name"], f"{usage} / {row['count']}", row["comp"], row["status"], describe_age(row["mtime"], now))
            if self.table.exists(tid):
                self.table.item(tid, values=values, tags=(tag,))
                if reordered:
                    self.table.move(tid, "", pos)
            else:
                self.table.insert("", pos, iid=tid, values=values, tags=(tag,))
        scoped = self.external_config.threads if self.external_config else self.values["thread"]
        if shown:
            self.empty.place_forget()
            if selected not in shown:
                selected = next(iter(shown))
                self.table.selection_set(selected)
                self.table.focus(selected)
                self.table.see(selected)
            elif reordered:
                self.table.yview_moveto(scroll)
                if was_visible:
                    self.table.see(selected)
        else:
            hours = self.external_config.lookback_hours if self.external_config else 48
            empty = f"最近 {hours:g} 小时内没有会话"
            if scoped:
                empty = "指定会话近期没有更新" if self.external else "所选会话近期没有更新，可切回全部会话"
            elif self.rows:
                empty = "只有子代理记录，勾选右上方即可查看"
            self.empty.configure(text=empty)
            self.empty.place(relx=0.5, rely=0.57, anchor="center")
        scope = "指定会话" if scoped else "最近会话"
        urgent = sum(row["urgent"] for row in shown.values())
        notice = f"    {urgent} 个会话需要关注" if urgent else ""
        self.summary.configure(text=f"{scope}  ·  {len(shown)}{notice}", fg=AMBER if urgent else INK)
        self.fit_table()
        self.render_controls()

    def fit_title(self, event=None):
        row = self.rows.get(self.selected())
        if row:
            width = self.focus_name.winfo_width() - self.px(5)
            self.focus_name.configure(text=shorten(row["name"], width, self.title_font.measure, row["suffix"]))

    def fit_table(self, event=None):
        width = self.table.column("name", "width") - self.px(16)
        for tid in self.table.get_children():
            if tid in self.rows:
                row = self.rows[tid]
                name = shorten(row["name"], width, self.row_font.measure, row["suffix"])
                self.table.set(tid, "name", "  " + name)

    def details(self, event=None):
        if event is not None and event.keysym != "Return" and not self.table.identify_row(event.y):
            return
        tid = self.selected()
        row = self.rows.get(tid)
        if not row:
            return
        messagebox.showinfo("会话详情", f"{row['name']}\n\n{row['status']} · {row['hint']}\n\n"
                            f"{row['thresholds']}\n助手消息 {row['asst']} 次    模型响应 {row['resp']} 次\n"
                            f"当前计数 {row['count']} 次    已压缩 {row['comp']} 次\n"
                            f"{row['capacity']}\n等待工具事件 {row['pending']}    接续结果 {row['results']}    待核计划 {row['todo']}\n"
                            f"模型    {row['model']}\n会话 ID    {tid}", parent=self.root)

    def show_detail(self, event=None):
        row = self.rows.get(self.selected())
        if row and row.get("retry_key") and self.cancel is not None and not self.stopping() and not self.external:
            self.retry_btn.configure(text=row["retry_label"])
            self.retry_btn.grid()
        else:
            self.retry_btn.grid_remove()
        threshold = self.external_config.threshold if self.external_config else self.values["threshold"]
        if row:
            hint = row["hint"]
            if row["invalid"]:
                hint = f"已跳过 {row['invalid']} 行损坏记录。" + hint
            self.fit_title()
            self.thresholds.configure(text=row["thresholds"])
            if "limit" in row["hits"]:
                label, value = "会话已达上限", 100
            elif "protection" in row["hits"]:
                label, value = f"响应 {row['resp']} / {row['protection']} 次", 100
            elif row["basis"] == "tokens":
                label = f"上下文 {row['ratio']:.1f}% / {row['target']}%"
                value = 100 if row["hits"] else row["ratio"] * 100 / row["target"]
            elif row["basis"] == "missing":
                label, value = "等待用量", 0
            else:
                label = f"计数 {row['count']} / {row['threshold']} 次"
                value = row["count"] * 100 / row["threshold"]
            self.count.configure(text=label, fg=AMBER if row["urgent"] else GREEN)
            self.progress.configure(value=min(100, value))
            self.hint.configure(text=hint)
        else:
            self.thresholds.configure(text="")
            self.focus_name.configure(text="等待会话记录" if self.last_refresh else "正在读取会话…")
            self.count.configure(text=f"阈值 {threshold}", fg=GREEN)
            self.progress.configure(value=0)
            self.hint.configure(text="在 Codex 桌面端打开会话，出现新记录后会在这里显示。")
        scoped = bool(self.external_config.threads if self.external_config else self.values["thread"])
        enabled = (scoped or (row and not row["sub"])) and not self.external and not self.stopping() and not self.settings_invalid
        self.scope_btn.configure(text="恢复全部会话" if scoped else "只监控选中项",
                                 state="normal" if enabled else "disabled")

    def retry_menu(self):
        tid = self.selected()
        row = self.rows.get(tid)
        queue = self.retry_requests
        if not row or not row.get("retry_key") or self.cancel is None or self.stopping() or self.external:
            return
        label = row["retry_label"]
        if not messagebox.askyesno(label, f"{row['name']}\n\n请确认这条会话仍然中断，且没有手动发起压缩。"
                                   f"监控将再次核对原会话。确定{label}吗？",
                                   parent=self.root, default="no"):
            return
        # 对话框打开期间可能已经切换了选中项、任务或监控实例。
        if (self.cancel is None or self.stopping() or self.external or queue is not self.retry_requests
                or self.selected() != tid or self.rows.get(tid, {}).get("retry_key") != row["retry_key"]):
            return
        queue.put(row["retry_key"])
        self.rows[tid]["retry_key"] = None
        self.retry_btn.grid_remove()
        self.request_refresh()

    def stopping(self):
        return self.stopping_external or (self.cancel is not None and self.cancel.is_set())

    def render_controls(self):
        owned = self.cancel is not None
        running = owned or self.external
        if self.stopping():
            status = "正在重启监控…" if self.restart else "正在停止…"
        elif self.external:
            cfg = self.external_config
            status = "外部监控 · 仅计数" if cfg and (cfg.dry_run or cfg.trigger == "none") else "已有监控在运行"
        elif self.elsewhere:
            status = "其他目录正在监控"
        elif owned:
            status = "仅计数中" if self.values["count_only"] else "正在监控"
        else:
            status = "监控未启动"
        self.badge.configure(text="●  " + status, fg=GREEN if running else MUTED)
        self.toggle_btn.configure(text="停止监控" if running else "启动监控",
                                  state="disabled" if self.stopping() or self.elsewhere else "normal")
        self.settings_btn.configure(state="disabled" if self.stopping() or self.external else "normal")
        if self.external:
            tip = ("外部监控按其启动参数运行。关闭此面板不影响它。" if self.external_config
                   else "暂时无法读取外部监控参数，当前按面板设置预览。")
        elif self.elsewhere:
            tip = "当前账号已在其他目录运行。此处仅预览，请到原面板停止监控。"
        elif owned:
            tip = "最小化可继续监控，关闭面板会停止监控。"
            if self.values["resume_after_compact"] and not self.values["count_only"]:
                mode = "自动切换会话" if self.values["switch_threads"] else "仅已打开的会话"
                tip = f"{mode} · 中断、压缩后继续。最小化可保持监控，关闭即停止。"
        else:
            tip = "当前只读预览会话，点击「启动监控」开始。"
        if self.last_refresh:
            tip += "  " + time.strftime("%H:%M:%S", time.localtime(self.last_refresh)) + " 更新"
        self.foot.configure(text=self.error or self.warning or tip, fg=AMBER if self.error or self.warning else MUTED)
        self.show_detail()

    def callback_error(self, *exc):
        ac.log("PANEL-ERROR " + "".join(traceback.format_exception(*exc)))
        self.error = "操作未完成，请查看运行日志。"
        self.render_controls()

    def metrics(self):
        report = ac.monitor_health.summary(ac.LOG_FILE)
        messagebox.showinfo("本机运行统计", ac.monitor_health.describe(report), parent=self.root)

    def open_log(self):
        if os.path.isfile(ac.LOG_FILE):
            if os.name == "nt":
                os.startfile(ac.LOG_FILE)
            else:
                win = tk.Toplevel(self.root)
                win.title("本机运行日志")
                body = tk.Text(win, wrap="word")
                body.pack(fill="both", expand=True)
                body.insert("1.0", Path(ac.LOG_FILE).read_text(encoding="utf8", errors="replace")[-50000:])
                body.see("end")
                body.configure(state="disabled")
        else:
            messagebox.showinfo(TITLE, "暂无运行日志。首次启动监控后会自动生成。", parent=self.root)

    def settings(self):
        if self.external or self.stopping():
            return
        if self.dialog:
            self.dialog.lift()
            return
        p = self.px
        win = self.dialog = tk.Toplevel(self.root, bg=PAPER)
        win.withdraw()
        win.title("监控设置")
        win.transient(self.root)
        win.resizable(False, False)
        # 高 DPI 时让设置内容滚动，保存和取消始终留在可见范围。
        actions = tk.Frame(win, bg=PAPER, padx=p(24), pady=p(12))
        actions.pack(side="bottom", fill="x")
        viewport = tk.Canvas(win, bg=PAPER, highlightthickness=0, borderwidth=0, yscrollincrement=p(16))
        body = tk.Frame(viewport, bg=PAPER, padx=p(24), pady=p(12))
        viewport.create_window(0, 0, window=body, anchor="nw")
        threshold = tk.StringVar(value=str(self.values["threshold"]))
        idle = tk.StringVar(value=str(self.values["idle"]))
        count_only = tk.BooleanVar(value=self.values["count_only"])
        resume = tk.BooleanVar(value=self.values["resume_after_compact"])
        switch = tk.BooleanVar(value=self.values["switch_threads"])
        move = tk.BooleanVar(value=self.values["allow_mouse_move"])
        self.label(body, "监控设置", 13, INK, True).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0,p(12)))
        for idx, (name, var) in enumerate((("响应次数阈值", threshold), ("会话空闲时间（秒）", idle)), 1):
            self.label(body, name).grid(row=idx, column=0, sticky="w", pady=p(7))
            ttk.Entry(body, textvariable=var, font=(FONT, 10), width=10, justify="right").grid(row=idx, column=1, sticky="e")

        advanced = tk.Frame(body, bg=PAPER)
        advanced.grid(row=3, column=0, columnspan=2, sticky="ew")
        advanced.columnconfigure(0, weight=1)
        numbers = {}
        choices = {}
        for index, (key, title, low, high) in enumerate((
                ("context_percent", "上下文触发线（%）", 1, 100), ("urgent_percent", "紧急提醒（%）", 1, 100),
                ("native_workers", "原生并行会话数", 1, 8))):
            self.label(advanced, title).grid(row=index, column=0, sticky="w", pady=p(5))
            numbers[key] = tk.StringVar(value=str(self.values[key]))
            ttk.Spinbox(advanced, from_=low, to=high, textvariable=numbers[key], font=(FONT, 10),
                        width=9, justify="right").grid(row=index, column=1, sticky="e")
        for index, (key, title, mapping) in enumerate((("threshold_mode", "阈值方式", MODES),
                ("trigger", "连接方式", CHANNELS), ("workspace_recovery", "工作区恢复", RECOVERY)), 3):
            self.label(advanced, title).grid(row=index, column=0, sticky="w", pady=p(5))
            box = ttk.Combobox(advanced, values=list(mapping.values()), state="readonly", width=18, font=(FONT, 10))
            box.current(list(mapping).index(self.values[key]))
            box.grid(row=index, column=1, sticky="e")
            choices[key] = (box, list(mapping))
        self.label(advanced, "自动模式按占用率判断，并保留响应次数保护。\n原生服务只操作当前账号已加载的会话。", 9, MUTED,
                   justify="left").grid(row=6, column=0, columnspan=2, sticky="w", pady=p(6))

        def launch():
            if self.launching:
                return
            self.launching = True
            self.launch_button.configure(state="disabled", text="正在检查 Codex…")
            threading.Thread(target=launch_background, args=(self.events,), name="launch-codex", daemon=True).start()

        self.label(body, f"当前实例 · {ac.PROFILE.label}", 10, INK, True).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(p(10), p(3)))
        self.launch_button = self.button(body, "用后台模式启动 Codex", launch)
        if os.name != "nt":
            self.launch_button.configure(state="disabled")
        if self.launching:
            self.launch_button.configure(state="disabled", text="正在检查 Codex…")
        self.launch_button.grid(row=5, column=0, columnspan=2, sticky="w", pady=(p(4), p(6)))
        self.label(body, "仅 Windows 后台直连需要特殊启动方式。原生服务无需\n调试连接。只在可信电脑上启用后台直连。",
                   9, MUTED, justify="left").grid(row=6, column=0, columnspan=2, sticky="w")
        resume_box = ttk.Checkbutton(body, text="达到阈值时中断运行中的任务，压缩后自动继续", variable=resume)
        resume_box.grid(row=7, column=0, columnspan=2, sticky="w", pady=(p(10), p(5)))
        self.label(body, "等待本轮响应和工具结果，压缩后只发一次继续指令。\n出现重复操作或缺少结果时提醒核对。",
                   9, MUTED, justify="left").grid(row=8, column=0, columnspan=2, sticky="w")
        switch_box = ttk.Checkbutton(body, text="自动切到达标会话", variable=switch)
        switch_box.grid(row=9, column=0, columnspan=2, sticky="w", pady=(p(10), p(5)))
        self.label(body, "后台直连仅在页面内切换。兼容模式可能将 Codex 带到\n前台。关闭此项后请自行打开目标会话。", 9, MUTED,
                   justify="left").grid(row=10, column=0, columnspan=2, sticky="w")

        move_box = ttk.Checkbutton(body, text="兼容模式允许移动鼠标，点击、拖拽或打字时暂缓", variable=move)
        move_box.grid(row=11, column=0, columnspan=2, sticky="w", pady=(p(10), p(5)))
        subagents = tk.BooleanVar(value=self.values["compact_subagents"])
        notify = tk.BooleanVar(value=self.values["notify"])
        child_box = ttk.Checkbutton(body, text="允许原生服务压缩已空闲的子代理", variable=subagents)
        child_box.grid(row=13, column=0, columnspan=2, sticky="w", pady=p(5))
        ttk.Checkbutton(body, text="异常时播放本地提示音", variable=notify).grid(
            row=14, column=0, columnspan=2, sticky="w", pady=p(5))

        def update_mode():
            child_box.configure(state="disabled" if count_only.get() else "normal")
            resume_box.configure(state="disabled" if count_only.get() else "normal")
            switch_box.configure(state="disabled" if count_only.get() else "normal")
            move_box.configure(state="disabled" if count_only.get() else "normal")

        ttk.Checkbutton(body, text="仅计数，不操作 Codex 窗口", variable=count_only, command=update_mode).grid(
            row=12, column=0, columnspan=2, sticky="w", pady=(p(10), p(14)))
        update_mode()

        def dismiss():
            self.dialog = None
            self.launch_button = None
            win.destroy()

        def restore():
            for key, var in numbers.items():
                var.set(str(DEFAULTS[key]))
            for key, (box, keys) in choices.items():
                box.current(keys.index(DEFAULTS[key]))
            subagents.set(DEFAULTS["compact_subagents"])
            notify.set(DEFAULTS["notify"])
            threshold.set(str(DEFAULTS["threshold"]))
            idle.set(str(DEFAULTS["idle"]))
            count_only.set(False)
            resume.set(DEFAULTS["resume_after_compact"])
            switch.set(DEFAULTS["switch_threads"])
            move.set(DEFAULTS["allow_mouse_move"])
            update_mode()

        def save():
            try:
                values = dict(self.values, threshold=int(threshold.get()), idle=int(idle.get()),
                              count_only=count_only.get(), resume_after_compact=resume.get(), switch_threads=switch.get(),
                              allow_mouse_move=move.get(), compact_subagents=subagents.get(), notify=notify.get())
                values.update({key: int(var.get()) for key, var in numbers.items()})
                values.update({key: keys[box.current()] for key, (box, keys) in choices.items()})
            except ValueError:
                messagebox.showwarning(TITLE, "阈值和空闲秒数需要填写整数。", parent=win)
                return
            if self.save_settings(values):
                dismiss()

        self.button(actions, "恢复默认", restore).pack(side="left")
        self.button(actions, "保存设置", save, True).pack(side="right")
        self.button(actions, "取消", dismiss).pack(side="right", padx=p(8))
        win.protocol("WM_DELETE_WINDOW", dismiss)
        win.bind("<Return>", lambda _: save())
        win.bind("<Escape>", lambda _: dismiss())
        win.update_idletasks()
        width, content_height = body.winfo_reqwidth(), body.winfo_reqheight()
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        available = max(p(120), screen_h - p(96) - actions.winfo_reqheight())
        viewport.configure(width=width, height=min(available, content_height), scrollregion=(0, 0, width, content_height))
        if content_height > available:
            scroll = ttk.Scrollbar(win, orient="vertical", command=viewport.yview)
            scroll.pack(side="right", fill="y")
            viewport.configure(yscrollcommand=scroll.set)
            win.bind("<MouseWheel>", lambda e: viewport.yview_scroll(-3 if e.delta > 0 else 3, "units"))

            def reveal(event):
                widget = event.widget
                if widget.master is not body:
                    return
                top = widget.winfo_y()
                bottom = top + widget.winfo_height()
                if top < viewport.canvasy(0):
                    viewport.yview_moveto(max(0, top - p(16)) / content_height)
                elif bottom > viewport.canvasy(available):
                    viewport.yview_moveto((bottom - available + p(16)) / content_height)

            win.bind("<FocusIn>", reveal)
        viewport.pack(side="left", fill="both", expand=True)
        win.update_idletasks()
        width, height = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2
        win.geometry(f"+{max(0, min(x, screen_w - width - p(12)))}+{max(0, min(y, screen_h - height - p(80)))}")
        if self.root.state() != "withdrawn":
            win.deiconify()
            win.grab_set()

    def set_scope(self):
        thread = "" if self.values["thread"] else self.selected()
        self.save_settings(dict(self.values, thread=thread))

    def save_settings(self, values):
        try:
            options(values)
            ac.write_json(str(SETTINGS), values)
        except (ValueError, OSError) as exc:
            messagebox.showwarning("设置未保存", str(exc), parent=self.dialog or self.root)
            return False
        changed = self.values != values
        self.values = values
        self.settings_invalid = False
        self.error = ""
        if changed and self.cancel is not None:
            self.restart = True
            self.stop()
        self.next_preview = 0
        self.render_controls()
        return True

    def start(self):
        if self.cancel is not None or self.external or self.elsewhere or self.closing or self.stopping_external:
            return
        if self.settings_invalid:
            self.settings()
            return
        self.error = self.warning = ""
        self.cancel = threading.Event()
        self.request_scan.clear()
        self.retry_requests = Queue()
        self.preview_states = {}
        threading.Thread(target=worker, args=(self.events, self.values, self.cancel, self.visible),
                         kwargs={"refresh": self.request_scan, "retry_requests": self.retry_requests, "report_channel": True},
                         name="monitor", daemon=False).start()
        self.render_controls()

    def stop(self):
        if self.cancel is not None:
            self.cancel.set()
            self.request_scan.set()
            if ac.owns_monitor():
                try:
                    Path(ac.STOP_FILE).touch()
                except OSError as exc:
                    # 仍通过内存事件停止 Python 循环，等本轮 PowerShell 检查退出。
                    ac.log(f"WARN stop signal: {exc}")
        elif self.external and not self.stopping_external:
            self.stopping_external = True
            threading.Thread(target=stop_external, args=(self.events,), name="stop-external", daemon=False).start()
        self.render_controls()

    def toggle(self):
        if self.cancel is not None or self.external:
            self.stop()
        else:
            self.start()

    def close(self):
        self.closing = True
        self.restart = False
        if self.cancel is not None:
            self.stop()
        else:
            self.root.destroy()

    def refresh_external(self):
        previous = self.external
        self.external = self.cancel is None and ac.monitor_running()
        self.elsewhere = self.cancel is None and not self.external and ac.monitor_elsewhere()
        self.external_config = ac.running_config() if self.external else None
        if previous != self.external:
            self.preview_states = {}

    def show_existing(self, autostart):
        """重复双击时先还原主窗口，停机过程中收到的启动请求等旧进程退出后执行。"""
        self.closing = False
        if self.root.state() == "iconic":
            self.root.deiconify()
        window = self.dialog or self.root
        window.lift()
        window.focus_force()
        if autostart:
            if self.stopping():
                self.restart = True
                self.render_controls()
            elif self.cancel is None:
                self.refresh_external()
                self.start()
        self.request_refresh()

    def request_refresh(self):
        if self.cancel is not None:
            self.request_scan.set()
        else:
            self.next_preview = 0

    def refresh(self):
        if self.previewing or self.cancel is not None:
            return
        self.refresh_external()
        self.previewing = True
        self.next_preview = time.monotonic() + 5
        kwargs = {"external_config": self.external_config, "preview_states": self.preview_states, "report_channel": True}
        threading.Thread(target=worker, args=(self.events, self.values), kwargs=kwargs,
                         name="preview", daemon=True).start()

    def tick(self):
        self.root.after(250, self.tick)
        if SHOW.exists():
            try:
                command = SHOW.read_text(encoding="ascii")
                SHOW.unlink()
            except (OSError, ValueError):
                pass
            else:
                self.show_existing(command == "start")
        if self.root.state() == "iconic":
            self.visible.clear()
        elif not self.visible.is_set():
            self.visible.set()
            self.request_refresh()
        while True:
            try:
                kind, rows, error = self.events.get_nowait()
            except Empty:
                break
            if kind == "launched":
                self.launching = False
                if self.launch_button:
                    self.launch_button.configure(state="normal", text="用后台模式启动 Codex")
                if not self.closing:
                    (messagebox.showinfo if rows else messagebox.showwarning)(TITLE, error, parent=self.dialog or self.root)
                    self.request_refresh()
            elif kind == "channel" or (kind == "preview-channel" and self.cancel is None):
                self.channel.configure(text=error, fg=GREEN if "已就绪" in error else MUTED)
            elif kind in ("done", "stopped"):
                if kind == "done":
                    self.cancel = None
                else:
                    self.stopping_external = False
                self.refresh_external()
                self.error = error
                self.next_preview = 0
                if self.closing:
                    self.root.destroy()
                    return
                if self.restart:
                    self.restart = False
                    if not error:
                        self.start()
                self.render_controls()
            elif kind == "preview":
                self.previewing = False
                if error and self.cancel is None:
                    self.warning = error
                self.render_controls()
            elif kind == "rows" or (kind == "snapshot" and self.cancel is None):
                self.last_refresh = time.time()
                self.rows, self.warning = rows, error
                self.render()
        if self.visible.is_set() and self.cancel is None and time.monotonic() >= self.next_preview and not self.closing:
            self.refresh()


def main(autostart=False):
    global tk, ttk, messagebox, font
    lock = ac.try_lock(PANEL_LOCK)
    if lock is None:
        SHOW.write_text("start" if autostart else "show", encoding="ascii")
        return
    try:
        if os.name == "nt":
            ctypes.windll.user32.SetProcessDPIAware()
        import tkinter as tk
        from tkinter import font, messagebox, ttk
        root = tk.Tk()
        panel = Panel(root, autostart)
        try:
            root.mainloop()
        finally:
            if panel.cancel is not None:
                panel.cancel.set()
                panel.request_scan.set()
    finally:
        lock.close()


if __name__ == "__main__":
    try:
        main("--start" in sys.argv[1:])
    except Exception as exc:
        ac.log("PANEL-FATAL " + traceback.format_exc())
        if os.name == "nt":
            ctypes.windll.user32.MessageBoxW(None, f"无法打开控制面板。\n{exc}\n可改用 Start_Auto_Compact.bat。", TITLE, 16)
        raise
