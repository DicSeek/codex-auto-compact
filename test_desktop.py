"""面板及快捷方式的离线测试。不会访问桌面或操作任何真实会话。"""
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from unittest.mock import Mock, patch

import auto_compact as ac
import control_panel as ui
from test_regressions import OTHER, TID
from test_reliability import IsolatedMonitor, header


class PanelTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        settings = patch.multiple(ui, SETTINGS=self.root / "panel_settings.json", PANEL_LOCK=self.root / "panel.lock",
                                  SHOW=self.root / "panel.show")
        settings.start()
        self.addCleanup(settings.stop)

    def test_defaults_can_be_saved_for_one_thread(self):
        self.assertEqual(ui.load_settings(), ui.DEFAULTS)
        values = dict(ui.DEFAULTS, thread=TID, threshold=135, idle=45, count_only=True)
        ac.write_json(str(ui.SETTINGS), values)
        self.assertEqual(ui.load_settings(), values)
        config = ac.parse_args(ui.options(ui.load_settings()))
        self.assertEqual(config.threshold, 135)
        self.assertEqual(config.hard_cap, 135)
        self.assertEqual(config.idle_seconds, 45)
        self.assertEqual(config.trigger, "none")
        self.assertEqual(config.threads, [TID])

    def test_mouse_motion_migration_round_trip_and_counting(self):
        old = dict(ui.DEFAULTS, thread=TID)
        del old["allow_mouse_move"]
        ac.write_json(str(ui.SETTINGS), old)
        values = ui.load_settings()
        self.assertEqual(values["thread"], TID)
        self.assertTrue(ac.parse_args(ui.options(values)).allow_mouse_move)
        self.assertFalse(ac.parse_args(ui.options(dict(values, count_only=True))).allow_mouse_move)
        ac.write_json(str(ui.SETTINGS), dict(values, allow_mouse_move=False))
        self.assertFalse(ac.parse_args(ui.options(ui.load_settings())).allow_mouse_move)
        self.assertFalse(ac.parse_args([]).allow_mouse_move)
        with self.assertRaises(ValueError):
            ui.options(dict(values, allow_mouse_move=1))

    def test_invalid_values_or_partial_settings_do_not_silently_start_all(self):
        for data in [[], {}, {"thread": TID}, dict(ui.DEFAULTS, count_only=0), dict(ui.DEFAULTS, count_only="false"),
                     dict(ui.DEFAULTS, threshold=True), dict(ui.DEFAULTS, threshold=-1), dict(ui.DEFAULTS, idle=1e40),
                     dict(ui.DEFAULTS, thread="bad")]:
            ui.SETTINGS.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(data=data), self.assertRaises(ValueError):
                ui.load_settings()

    def test_title_truncation_and_progress(self):
        self.assertEqual(ui.shorten("测试abcdef", 5, len), "测试ab…")
        self.assertEqual(ui.shorten("hello", 5, len), "hello")
        self.assertEqual(ui.describe_age(50_000_000_000, 49), "刚刚")
        self.assertEqual(ui.describe_age(0, 120), "2 分钟前")
        self.assertEqual(ui.describe_age(0, 3600), "1 小时前")
        st = self.read()
        st.update(asst=55, resp=70, compacted=3)
        rows = ui.rows_for({"x": st}, self.names, ac.parse_args([]))
        self.assertEqual(rows[TID]["count"], 70)
        self.assertEqual(rows[TID]["comp"], 3)
        self.assertIn("10", rows[TID]["hint"])
        self.assertEqual(ui.rows_for({"x": st, "y": st}, self.names, self.cfg)[TID]["status"], "记录重复")

    def test_panel_flags_goal_at_threshold_and_clears_after_compaction(self):
        cfg = ac.parse_args(ui.options(ui.DEFAULTS))
        st = self.read()
        st.update(busy=True, turn_trigger="goal", turn_id="goal-1", turn_responses=1, resp=79)
        self.assertFalse(ui.rows_for({"x": st}, self.names, cfg)[TID]["urgent"])
        st["resp"] = 80
        row = ui.rows_for({"x": st}, self.names, cfg)[TID]
        self.assertTrue(row["urgent"])
        self.assertEqual(row["status"], "准备中断")
        ac.apply(st, {"type": "compacted", "payload": {}})
        self.assertFalse(ui.rows_for({"x": st}, self.names, cfg)[TID]["urgent"])

    def test_same_title_shows_distinct_identifiers_even_when_clipped(self):
        self.other.write_bytes(header(OTHER))
        title = "同一个很长的标题" * 7
        names = {tid: (title, 2) for tid in (TID, OTHER)}
        rows = ui.rows_for({"x": self.read(), "y": self.read(self.other)}, names, self.cfg)
        for tid, row in rows.items():
            self.assertEqual(row["status"], "标题重复")
            short = ui.shorten(row["name"], 18, len, row["suffix"])
            self.assertTrue(short.endswith("… · " + tid[-6:]))
            self.assertLessEqual(len(short), 18)
        unnamed = ui.rows_for({"x": self.read()}, {}, self.cfg)[TID]
        self.assertIn(TID[-6:], unnamed["name"])

    def test_invalid_worker_config_always_finishes_and_does_not_start(self):
        for cancel in (None, Event()):
            with self.subTest(cancel=cancel):
                messages = Queue()
                ui.worker(messages, {"threshold": 80}, cancel)
                kind, rows, error = messages.get_nowait()
                self.assertEqual(kind, "preview" if cancel is None else "done")
                self.assertIsNone(rows)
                self.assertIn("设置不完整", error)
                self.assertFalse(ac.monitor_running())
        self.ui.assert_not_called()

    def test_existing_dialog_restores_parent_and_queues_restart_only_during_stop(self):
        panel = Mock()
        panel.root.state.return_value = "iconic"
        panel.closing = True
        panel.restart = False
        panel.stopping.return_value = True
        ui.Panel.show_existing(panel, True)
        self.assertTrue(panel.restart)
        self.assertFalse(panel.closing)
        panel.root.deiconify.assert_called_once()
        panel.dialog.lift.assert_called_once()
        panel.start.assert_not_called()
        panel.request_refresh.assert_called_once()
        panel.cancel = Event()
        panel.restart = False
        panel.stopping.return_value = False
        panel.root.state.return_value = "normal"
        ui.Panel.show_existing(panel, True)
        self.assertFalse(panel.restart)
        panel.root.deiconify.assert_called_once()
        panel.start.assert_not_called()
        panel.cancel = None
        ui.Panel.show_existing(panel, True)
        panel.refresh_external.assert_called_once()
        panel.start.assert_called_once()

    def test_hidden_panel_skips_title_reads_and_refreshes_once_on_demand(self):
        messages, cancel, visible, refresh = Queue(), Event(), Mock(), Event()
        skipped = Event()

        def is_visible():
            if skipped.is_set():
                return True
            skipped.set()
            return False

        visible.is_set.side_effect = is_visible
        args = (messages, dict(ui.DEFAULTS, count_only=True), cancel, visible)
        t = Thread(target=ui.worker, args=args, kwargs={"refresh": refresh}, daemon=True)
        with patch.object(ac, "display_names", return_value=self.names) as names:
            t.start()
            try:
                self.assertTrue(skipped.wait(timeout=3))
                self.assertTrue(self.state.exists())
                self.assertTrue(messages.empty())
                names.assert_not_called()
                refresh.set()
                self.assertEqual(messages.get(timeout=2)[0], "rows")
                self.assertFalse(refresh.is_set())
                names.assert_called_once()
            finally:
                cancel.set()
                t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertEqual(messages.get_nowait(), ("done", None, ""))
        self.ui.assert_not_called()

    def test_preview_is_read_only_even_when_eligible(self):
        self.other.write_bytes(header(OTHER, parent_thread_id=TID))
        messages = Queue()
        with patch.object(ac, "display_names", return_value=self.names):
            ui.worker(messages, dict(ui.DEFAULTS, threshold=1, idle=0))
        kind, rows, warning = messages.get_nowait()
        self.assertEqual((kind, warning), ("snapshot", ""))
        self.assertEqual(rows[TID]["status"], "已达阈值")
        self.assertTrue(rows[OTHER]["sub"])
        self.assertEqual(messages.get_nowait(), ("preview", None, ""))
        self.assertFalse(self.state.exists())
        self.assertFalse(Path(ac.LOG_FILE).exists())
        self.ui.assert_not_called()

    def test_manual_retry_requires_monitor_same_visible_task_and_confirmation(self):
        st = self.read()
        st.update(resume_stage="manual", resume_turn="old", last_failure="ROW-NO-EFFECT", stop_used=True,
                  resume_title=ac.title_hash(self.names[TID][0]), resume_at=time.time())
        cfg = ac.parse_args(ui.options(ui.DEFAULTS))
        rows = ui.rows_for({"a": st}, self.names, cfg)
        key = rows[TID]["retry_key"]
        self.assertTrue(key)
        self.assertIsNone(ui.rows_for({"a": st}, {TID: ("changed", 1)}, cfg)[TID]["retry_key"])
        self.assertIsNone(ui.rows_for({"a": st, "b": st}, self.names, cfg)[TID]["retry_key"])
        self.assertIsNone(ui.rows_for({"a": st}, self.names, self.cfg)[TID]["retry_key"])
        panel = Mock(rows=rows, cancel=Event(), external=False, retry_requests=Queue())
        panel.selected.return_value = TID
        panel.stopping.return_value = False
        with patch.object(ui, "messagebox", create=True) as dialog:
            dialog.askyesno.return_value = False
            ui.Panel.retry_menu(panel)
            self.assertTrue(panel.retry_requests.empty())
            dialog.askyesno.return_value = True
            panel.selected.side_effect = [TID, OTHER]
            ui.Panel.retry_menu(panel)
            self.assertTrue(panel.retry_requests.empty())
            panel.selected.side_effect = None
            ui.Panel.retry_menu(panel)
            ui.Panel.retry_menu(panel)
            self.assertEqual(panel.retry_requests.get_nowait(), key)
            self.assertTrue(panel.retry_requests.empty())
            panel.request_refresh.assert_called_once()
        self.ui.assert_not_called()

    def test_cancellation_interrupts_poll_and_releases_files(self):
        messages, cancel = Queue(), Event()
        values = dict(ui.DEFAULTS, count_only=True, threshold=1, idle=0)
        t = Thread(target=ui.worker, args=(messages, values, cancel), daemon=True)
        t.start()
        try:
            kind, rows, error = messages.get(timeout=4)
            self.assertEqual((kind, error), ("rows", ""))
            self.assertEqual(rows[TID]["status"], "仅计数")
            self.assertTrue(ac.monitor_running())
            self.assertTrue(self.state.exists())
        finally:
            cancel.set()
            t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertFalse(ac.monitor_running())
        self.assertEqual(messages.get_nowait(), ("done", None, ""))
        self.ui.assert_not_called()

    def test_invalid_environment_reports_a_useful_error(self):
        messages = Queue()
        with patch.object(ac, "SESSIONS", str(self.root / "missing")):
            ui.worker(messages, ui.DEFAULTS, Event())
        kind, _, error = messages.get_nowait()
        self.assertEqual(kind, "done")
        self.assertIn("找不到会话目录", error)
        self.assertFalse(ac.monitor_running())

    def test_second_panel_only_signals_existing_instance(self):
        with ac.try_lock(ui.PANEL_LOCK):
            ui.main(autostart=True)
            self.assertEqual(ui.SHOW.read_text(encoding="ascii"), "start")
            ui.main(autostart=False)
            self.assertEqual(ui.SHOW.read_text(encoding="ascii"), "show")
        self.assertFalse(ac.monitor_running())


@unittest.skipUnless(os.name == "nt", "Windows desktop only")
class WindowsTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        for filename in ("auto_compact.py", "cdp_compact.py", "control_panel.py", "auto_compact.ico", "Start_Auto_Compact.bat",
                         "app_version.py", "app_server.py", "compact_policy.py", "rollout_events.py", "monitor_health.py",
                         "native_config.py",
                         "codex_profile.py", "codex_launcher.py", "Stop_Auto_Compact.bat", "install_shortcut.ps1"):
            shutil.copyfile(Path(ac.HERE) / filename, self.root / filename)
        (self.root / "uia_compact.ps1").write_text("throw 'No desktop access permitted'", encoding="ascii")
        self.options = {"cwd": self.root, "env": {**os.environ, "CODEX_HOME": str(self.root)},
                        "capture_output": True, "encoding": "utf-8", "errors": "replace", "timeout": 15,
                        "creationflags": subprocess.CREATE_NO_WINDOW}
        self.ps = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]

    def run_cmd(self, args, rc=0):
        result = subprocess.run(args, check=False, **self.options)
        self.assertEqual(result.returncode, rc, (result.stdout, result.stderr))
        return result.stdout

    def test_install_in_redirected_folder_is_idempotent_and_preserves_an_unrelated_link(self):
        desktop = self.root / "我的桌面 & test [links] 🧭"
        desktop.mkdir()
        command = self.ps + ["-File", "install_shortcut.ps1", "-Desktop", str(desktop)]
        self.run_cmd(command + ["-ConsoleOnly"])
        self.run_cmd(command)
        self.run_cmd(command)
        self.assertEqual([p.name for p in desktop.iterdir()], [ui.TITLE + ".lnk"])
        verify = r"""
$ErrorActionPreference='Stop'
$path=Get-ChildItem -Path . -Filter *.lnk -Recurse
$s=(New-Object -ComObject Shell.Application).Namespace($path.DirectoryName).ParseName($path.Name).GetLink
if ($s.WorkingDirectory -ne $PWD.Path) { throw 'directory' }
if ($s.Path -notlike '*pythonw.exe' -or -not [IO.File]::Exists($s.Path)) { throw 'interpreter' }
if ($s.Arguments -ne ('-X utf8 "' + (Join-Path $PWD 'control_panel.py') + '" --start')) { throw 'arguments' }
$icon=''
if ($s.GetIconLocation([ref]$icon) -ne 0 -or $icon -ne (Join-Path $PWD 'auto_compact.ico')) { throw 'icon' }
if ($s.ShowCommand -ne 1 -or $s.Description -notlike 'Codex Auto Compact | *') { throw 'description' }
$s.Description = 'Unrelated link'
$s.Save($path.FullName)
"""
        self.run_cmd(self.ps + ["-Command", verify])
        link = desktop / (ui.TITLE + ".lnk")
        before = link.read_bytes()
        self.run_cmd(command, rc=1)
        self.assertEqual(before, link.read_bytes())
        self.assertEqual(list(desktop.iterdir()), [link])

    def test_installer_preserves_existing_shortcut_when_project_copy_is_incomplete(self):
        command = self.ps + ["-File", "install_shortcut.ps1", "-Desktop", str(self.root)]
        self.run_cmd(command + ["-ConsoleOnly"])
        link = self.root / (ui.TITLE + ".lnk")
        before = link.read_bytes()
        (self.root / "auto_compact.py").unlink()
        self.run_cmd(command, rc=1)
        self.assertEqual(link.read_bytes(), before)

    def test_console_fallback_without_graphical_python(self):
        command = self.ps + ["-Command", r"""
$ErrorActionPreference='Stop'
# Hosted Windows images can also install the Python launcher in %SystemRoot%.
$env:PATH=$PWD.Path
$env:LOCALAPPDATA=$PWD.Path
if (Get-Command py.exe,pythonw.exe -ErrorAction SilentlyContinue) { throw 'test PATH contains Python' }
& .\install_shortcut.ps1 -Desktop $PWD.Path
$path=Get-ChildItem -Path . -Filter *.lnk
$s=(New-Object -ComObject Shell.Application).Namespace($path.DirectoryName).ParseName($path.Name).GetLink
if ($s.Path -ne (Join-Path $PWD 'Start_Auto_Compact.bat') -or $s.Arguments) { throw 'fallback' }
if ($s.WorkingDirectory -ne $PWD.Path) { throw 'directory' }
Write-Output 'PASS'
"""]
        self.assertIn("PASS", self.run_cmd(command))

    def test_lock_probe_during_windows_deletion_and_recreation(self):
        with patch("builtins.open", side_effect=[PermissionError(), FileNotFoundError()]):
            self.assertFalse(ac.monitor_running())
        real_open = open
        with patch("builtins.open", side_effect=[PermissionError(), real_open(ac.LOCK_FILE, "a+b"),
                                                real_open(ac.profile_lock_path(), "a+b")]):
            self.assertTrue(ac.acquire_lock())
        try:
            self.assertTrue(ac.monitor_running())
        finally:
            ac.release_lock()
        self.assertFalse(ac.monitor_running())
        with patch("builtins.open", side_effect=PermissionError()), self.assertRaises(PermissionError):
            ac.monitor_running()

    def test_tk_panel_flow_without_interacting_with_the_desktop(self):
        # 使用真实控件，在隐藏的测试窗口里验证设置、筛选、停止、重新启动和退出。
        script = r'''
import json, os, time, tkinter as tk
from tkinter import font, messagebox, ttk
from pathlib import Path
import control_panel as ui
import auto_compact as ac
assert os.path.samefile(ac.CODEX_DIR,ac.HERE)
ui.tk,ui.font,ui.messagebox,ui.ttk = tk,font,messagebox,ttk
st=dict(ui.DEFAULTS,count_only=True)
ac.write_json(str(ui.SETTINGS),st)
root=tk.Tk()
root.withdraw()
app=ui.Panel(root,True)
assert ac.VERSION in root.title()
def wait_until(condition,label):
    deadline=time.monotonic()+4
    while time.monotonic()<deadline:
        root.update()
        if condition():return
        time.sleep(0.01)
    raise AssertionError((label,app.error,app.warning))
try:
    wait_until(lambda:app.rows and app.selected(),'initial rows')
    assert '仅计数' in app.badge['text'] and ac.monitor_running()
    assert not app.error
    original = dict(app.rows)
    first = app.selected()
    sample = app.rows[first]
    app.rows[first] = dict(sample, ratio=20, basis='tokens', hits=('protection',), protection=90,
                           resp=90, thresholds='20% / 80%   紧急 92%   响应 90 次   紧急 95 次', hint='保护线 90 次')
    app.show_detail()
    assert '90 / 90' in app.count['text'] and '保护线' in app.hint['text']
    assert '紧急 95 次' in app.thresholds['text'] and int(app.progress['value']) == 100
    app.rows[first] = sample
    app.rows = {**{str(n):sample for n in range(3,8)}, **original}
    app.render()
    app.rows = {**{str(n):sample for n in range(3)}, **app.rows}
    app.render()
    assert app.table.get_children() == tuple(app.rows), 'new rows should keep scan order'
    assert app.selected() == first, 'refresh changed selection'
    app.rows = original
    app.render()
    app.scope_btn.invoke()
    wait_until(lambda:not app.restart and ac.monitor_running() and ac.running_config().threads,'scope')
    assert ui.load_settings()['thread'] == app.selected()
    app.save_settings(dict(app.values,threshold=55))
    wait_until(lambda:not app.restart and ac.monitor_running() and ac.running_config().threshold==55,'save')
    assert ui.load_settings()['threshold']==55
    app.toggle_btn.invoke()
    wait_until(lambda:app.cancel is None and not ac.monitor_running(),'stop')
    assert '未启动' in app.badge['text']
    ui.SHOW.write_text('start', encoding='ascii')
    wait_until(lambda: not ui.SHOW.exists() and ac.monitor_running(),'restart through desktop')
    previous=app.cancel
    app.toggle_btn.invoke()
    ui.SHOW.write_text('start', encoding='ascii')
    wait_until(lambda: app.cancel is not None and app.cancel is not previous and ac.monitor_running(),'quick restart')
    assert not app.restart and not app.closing
    assert not app.error
    print('PASS')
finally:
    app.close()
    if app.cancel is not None:
        wait_until(lambda: not ac.monitor_running(),'exit')
'''
        self.assertIn("PASS", self.run_cmd([sys.executable, "-X", "utf8", "-c", script]))

    def test_hidden_settings_small_display_automatic_launch_and_save(self):
        script = r'''
import os, time, tkinter as tk
from tkinter import font, messagebox, ttk
from unittest.mock import patch
import control_panel as ui
import auto_compact as ac
assert os.path.samefile(ac.CODEX_DIR, ac.HERE)
ui.tk, ui.font, ui.messagebox, ui.ttk = tk, font, messagebox, ttk
ac.write_json(str(ui.SETTINGS), dict(ui.DEFAULTS, count_only=True))
root = tk.Tk()
root.withdraw()
root.tk.call('tk', 'scaling', 2.0)
panel = ui.Panel(root, False)
try:
    with patch.object(root, 'winfo_screenheight', return_value=720), \
         patch.object(ui.codex_launcher, 'start_codex', return_value=(False, '手动退出')) as launch, \
         patch.object(messagebox, 'showwarning') as warning:
        panel.settings()
        dialog = panel.dialog
        assert dialog.state() == 'withdrawn'
        assert dialog.winfo_reqheight() <= 720 - panel.px(90), dialog.winfo_reqheight()
        widgets = dialog.winfo_children()
        assert any(isinstance(w, ttk.Scrollbar) for w in widgets)
        viewport = next(w for w in widgets if isinstance(w, tk.Canvas))
        content = viewport.winfo_children()[0]
        assert content.winfo_reqheight() > viewport.winfo_reqheight()
        assert len([w for w in content.winfo_children() if isinstance(w, ttk.Entry)]) == 2
        assert ac.PROFILE.label in root.title()
        assert '端口' not in ''.join(w['text'] for w in content.winfo_children() if isinstance(w, tk.Label))
        panel.launch_button.invoke()
        assert panel.launching
        deadline = time.monotonic() + 3
        while panel.launching and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        assert not panel.launching and warning.call_count == 1
        launch.assert_called_once_with()
        assert 'disabled' not in panel.launch_button.state()
        actions = next(w for w in widgets if isinstance(w, tk.Frame))
        next(w for w in actions.winfo_children() if w['text']=='保存设置').invoke()
        assert 'cdp_port' not in ui.load_settings() and panel.dialog is None
        assert not ac.monitor_running() and not panel.error
        print('PASS')
finally:
    root.destroy()
'''
        self.assertIn('PASS', self.run_cmd([sys.executable, '-X', 'utf8', '-c', script]))

    def test_external_batch_monitor_reflects_actual_settings(self):
        self.state = self.root / (ac.profile_for(self.root).prefix + "state.json")
        config = [sys.executable, "-X", "utf8", "auto_compact.py", "--trigger", "none", "--threshold", "31",
                  "--model-prefix", "lo", "--thread", TID]
        with subprocess.Popen(config, cwd=self.root, env=self.options["env"], stdout=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline and not self.state.exists():
                    time.sleep(0.02)
                status = self.run_cmd(["cmd.exe", "/d", "/c", "Start_Auto_Compact.bat", "--status"])
                self.assertIn("正在监控", status)
                self.assertIn("threshold 31", status)
                self.assertIn("仅计数", status)
                self.assertIn(TID, status)
                self.run_cmd(["cmd.exe", "/d", "/c", "Stop_Auto_Compact.bat"])
                self.assertEqual(proc.wait(timeout=3), 0)
            finally:
                if proc.poll() is None:
                    proc.terminate()


if __name__ == "__main__":
    unittest.main()
