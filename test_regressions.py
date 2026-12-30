"""离线回归测试。只读写临时目录，所有压缩操作均使用模拟界面。"""
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import auto_compact as ac
import rollout_stats
import verify_count
from codex_profile import Profile
from test_state import compacted, complete, msg, rec, started

TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER = "11111111-2222-3333-4444-555555555555"
USAGE = rec("token_usage_record")


def encode(*records):
    return b"".join((json.dumps(row) + "\n").encode() for row in records)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="自动压缩 test ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.path = self.sessions / f"rollout-{TID}.jsonl"
        self.header = encode(rec("session_meta", id=TID), rec("turn_context", model="example/test"))
        self.path.write_bytes(self.header)
        self.state_file = self.root / "state.json"
        redirect = patch.multiple(ac, CODEX_DIR=str(self.root), SESSIONS=str(self.sessions),
                                  STATE_FILE=str(self.state_file), LOG_FILE=str(self.root / "test.log"),
                                  LOCK_FILE=str(self.root / "daemon.lock"), STOP_FILE=str(self.root / "daemon.stop"))
        redirect.start()
        self.addCleanup(redirect.stop)
        offline = patch.object(ac, "PROFILE", Profile(self.root, self.root / "Codex", "main"))
        offline.start()
        self.addCleanup(offline.stop)
        quiet = patch.object(ac, "say")
        self.output = quiet.start()
        self.addCleanup(quiet.stop)
        self.cfg = ac.parse_args(["--idle-seconds", "0"])
        self.st = ac.new_state(str(self.path))
        ac.advance(self.st)

    def append(self, *records):
        with self.path.open("ab") as stream:
            stream.write(encode(*records))
        ac.advance(self.st)

    @patch.object(ac, "ui_trigger", return_value=("SELECTED-KEYS", "test"))
    def test_overlapping_counts_and_response_only_limit(self, trigger):
        self.st.update(asst=45, resp=79)
        ac.decide(self.st, self.cfg, {})
        trigger.assert_not_called()
        self.append(USAGE)
        ac.decide(self.st, self.cfg, {})
        ac.decide(self.st, self.cfg, {})
        trigger.assert_called_once()
        self.assertEqual(self.st["phase"], "fired")
        self.append(compacted(), complete(error=ac.LIMIT_MARK))
        self.assertEqual(ac.turn_count(self.st), 0)
        ac.decide(self.st, self.cfg, {})
        self.assertEqual(trigger.call_count, 2)

    @patch.object(ac, "ui_trigger")
    def test_dry_run_and_count_only_during_retry(self, trigger):
        self.st.update(asst=80, phase="fired", attempts=1, dry_logged=True)
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        original = self.state_file.read_bytes()
        self.assertEqual(ac.main(["--dry-run", "--once", "--idle-seconds", "0"]), 0)
        self.assertIn("WOULD-COMPACT", Path(ac.LOG_FILE).read_text(encoding="utf8"))
        self.assertEqual(original, self.state_file.read_bytes())
        self.assertEqual(ac.main(["--trigger", "none", "--once", "--idle-seconds", "0"]), 0)
        trigger.assert_not_called()

    @patch.object(ac, "ui_trigger")
    def test_blocked_retry_and_failure_backoff(self, trigger):
        self.st["resp"] = 80
        self.cfg.max_attempts = 2
        trigger.side_effect = [("COMPOSER-BUSY", ""), ("NO-MENU", ""), ("SCRIPT-TIMEOUT", "")]
        now = time.time() + 1
        with patch.object(ac.time, "time", return_value=now) as clock:
            ac.decide(self.st, self.cfg, {})
            ac.decide(self.st, self.cfg, {})
            self.assertEqual(trigger.call_count, 1)
            self.assertEqual(self.st["attempts"], 0)
            self.assertEqual(self.st["next_try_at"], now + self.cfg.blocked_retry)
            clock.return_value = self.st["next_try_at"]
            ac.decide(self.st, self.cfg, {})
            self.assertEqual(self.st["next_try_at"], clock.return_value + self.cfg.retry_after)
            clock.return_value = self.st["next_try_at"]
            ac.decide(self.st, self.cfg, {})
            self.assertEqual(self.st["next_try_at"], clock.return_value + self.cfg.give_up_retry_after)
            self.assertEqual(self.st["attempts"], 2)

    def test_zero_idle_at_identical_windows_file_and_clock_tick(self):
        tick = self.path.stat().st_mtime_ns
        with patch.object(ac.time, 'time_ns', return_value=tick), \
                patch.object(ac.time, 'time', return_value=self.path.stat().st_mtime - 0.00000024):
            self.assertTrue(ac.is_idle(self.st, self.cfg))
            self.cfg.idle_seconds = 1
            self.assertFalse(ac.is_idle(self.st, self.cfg))

    def test_manual_compaction_rearms_and_clears_cooldown(self):
        self.st.update(disarmed=True, next_try_at=time.time() + 900, limit_hit=True, pending_compact=True,
                       attempts=3, asst=99, resp=101, blocked_note="NO-WINDOW", phase="fired")
        self.append(compacted(), complete())
        self.assertEqual(self.st["phase"], "armed")
        self.assertEqual(self.st["compacted"], 1)
        for name in ("disarmed", "next_try_at", "limit_hit", "pending_compact", "attempts", "asst", "resp",
                     "blocked_note", "text_only"):
            self.assertFalse(self.st[name], name)

    @patch.object(ac, "ui_trigger")
    def test_model_subagent_busy_and_new_writes_block_selection(self, trigger):
        self.cfg.model_prefix = "example/"
        self.st["asst"] = 80
        self.st["model"] = None
        ac.decide(self.st, self.cfg, {})
        self.st["model"] = "other/test"
        ac.decide(self.st, self.cfg, {})
        self.st.update(model="EXAMPLE/test", agent_path="/root/child")
        ac.decide(self.st, self.cfg, {})
        self.st["agent_path"] = "/root"
        self.append(started())
        ac.decide(self.st, self.cfg, {})
        self.append(complete())
        with self.path.open("ab") as stream:
            stream.write(encode(started()))
        ac.decide(self.st, self.cfg, {})
        trigger.assert_not_called()

    @patch.object(ac, "ui_trigger", return_value=("SELECTED-KEYS", "test"))
    def test_default_monitors_all_models_and_prefix_can_filter(self, trigger):
        self.st.update(model="other/test", resp=80)
        ac.decide(self.st, self.cfg, {})
        trigger.assert_called_once()
        trigger.reset_mock()
        self.st["phase"] = "armed"
        self.st["next_try_at"] = 0.0
        self.cfg.model_prefix = "example/"
        ac.decide(self.st, self.cfg, {})
        trigger.assert_not_called()
        self.st["model"] = "EXAMPLE/test"
        ac.decide(self.st, self.cfg, {})
        trigger.assert_called_once()

    @patch.object(ac, "ui_trigger")
    def test_nested_parent_in_session_metadata(self, trigger):
        source = {"subagent": {"thread_spawn": {"parent_thread_id": OTHER}}}
        self.path.write_bytes(encode(rec("session_meta", id=TID, source=source),
                                     rec("session_meta", id=OTHER), rec("turn_context", model="example/test"), USAGE))
        self.cfg.threshold = 1
        ac.advance(self.st)
        self.assertEqual(self.st["parent_thread_id"], OTHER)
        self.assertEqual(self.st["thread_id"], TID)
        ac.decide(self.st, self.cfg, {})
        trigger.assert_not_called()

    def test_thread_filter_and_lookback_apply_to_cached_sessions(self):
        other = self.sessions / f"rollout-{OTHER}.jsonl"
        other.write_bytes(encode(rec("session_meta", id=OTHER), rec("turn_context", model="example/test")))
        states = {}
        ac.scan_once(states, self.cfg, act=False)
        self.assertEqual(len(states), 2)
        ac.save_states(states)
        before = self.state_file.read_bytes()
        self.assertEqual(ac.main(["--status", "--thread", TID.upper()]), 0)
        self.assertIn(TID, str(self.output.call_args_list))
        self.assertNotIn(OTHER, str(self.output.call_args_list))
        self.assertEqual(self.state_file.read_bytes(), before)
        self.assertFalse(Path(ac.LOG_FILE).exists())
        self.cfg.threads = [OTHER]
        os.utime(other, (1, 1))
        self.assertEqual(ac.discover(states, self.cfg), {})
        self.assertNotIn(str(other), states)
        self.assertIn(str(self.path), states)
        states[str(self.path)]["disarmed"] = True
        os.utime(self.path, (1, 1))
        ac.discover(states, self.cfg)
        self.assertIn(str(self.path), states)

    def test_incomplete_record_and_malformed_data(self):
        with self.path.open("ab") as stream:
            stream.write(b"invalid\n\xff\n" + encode(None, 9, [], {"type": "compacted", "payload": []}, USAGE))
            stream.write(encode(msg("assistant"))[:-1])
        ac.advance(self.st)
        self.assertEqual((self.st["asst"], self.st["resp"]), (0, 1))
        self.assertFalse(ac.is_idle(self.st, self.cfg))
        with self.path.open("ab") as stream:
            stream.write(b"\n")
        self.assertTrue(ac.advance(self.st))
        self.assertFalse(ac.advance(self.st))
        self.assertEqual((self.st["asst"], self.st["resp"]), (1, 1))

    def test_session_rewritten_then_truncated(self):
        self.append(msg("assistant"))
        self.path.write_bytes(self.header + encode(USAGE, USAGE, USAGE))
        ac.advance(self.st)
        self.assertEqual((self.st["asst"], self.st["resp"]), (0, 3))
        self.path.write_bytes(self.header)
        ac.advance(self.st)
        self.assertEqual(ac.turn_count(self.st), 0)
        self.assertEqual(self.st["offset"], len(self.header))

    def test_corrupt_cache_and_atomic_save(self):
        self.append(USAGE)
        key = str(self.path)
        for raw in ("{", "[]", json.dumps({key: {**self.st, "offset": -1}}),
                    json.dumps({key: {**self.st, "resp": "1"}})):
            self.state_file.write_text(raw, encoding="utf8")
            self.assertEqual(ac.load_states(), {})
        self.assertEqual(ac.main(["--once", "--trigger", "none"]), 0)
        self.assertEqual(ac.load_states(), {key: self.st})
        old = self.state_file.read_bytes()
        self.st["attempts"] = 2
        with patch.object(ac.os, "replace", side_effect=PermissionError):
            self.assertFalse(ac.save_states({key: self.st}))
        self.assertEqual(old, self.state_file.read_bytes())
        self.assertTrue(ac.save_states({key: self.st}))
        self.assertEqual(ac.load_states()[key]["attempts"], 2)

    def test_legacy_cache_reuses_pause_and_offset_with_mixed_separators(self):
        self.append(USAGE)
        legacy = self.st.copy()
        for key in ("file_id", "mtime_ns", "tail_hash"):
            legacy.pop(key)
        legacy.update(path=str(self.sessions) + "/" + self.path.name, disarmed=True)
        self.assertTrue(ac.save_states({legacy["path"]: legacy}))
        states = ac.load_states()
        with self.path.open("ab") as stream:
            stream.write(encode(USAGE))
        ac.scan_once(states, self.cfg, act=False)
        self.assertEqual(list(states), [str(self.path)])
        restored = states[str(self.path)]
        self.assertTrue(restored["disarmed"])
        self.assertEqual(restored["resp"], 2)
        self.assertTrue(restored["tail_hash"])

    @patch.object(ac.subprocess, "run")
    def test_refresh_names_unique_and_unicode_roundtrip(self, run):
        name = '测试 "A" \\ 🐱'
        for version in (9, 10):
            with closing(sqlite3.connect(self.root / f"state_{version}.sqlite")) as db:
                db.execute("create table threads (id, name, title, archived)")
                db.execute("insert into threads values (?, ?, ?, 0)", (TID, name if version == 10 else "old", "test"))
                db.execute("insert into threads values (?, null, ?, 1)", (OTHER, name.lower()))
                db.commit()
        run.return_value = subprocess.CompletedProcess([], 0, "COMPOSER-BUSY doc=" + json.dumps(name)[1:-1] + "\n", "")
        with patch.object(ac, "running_instances", return_value={41: ac.PROFILE.web_dir}):
            self.assertEqual(ac.ui_trigger(self.st, self.cfg, None), ("COMPOSER-BUSY", name))
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-BrowserProcessId") + 1], "41")
        self.assertEqual(json.loads('"' + args[args.index("-ExpectNameEsc") + 1] + '"'), name)
        self.assertNotIn("-AllowKeys", args)
        with closing(sqlite3.connect(self.root / "state_10.sqlite")) as db:
            db.execute("update threads set archived=0")
            db.commit()
        self.assertEqual(ac.ui_trigger(self.st, self.cfg, None)[0], "NAME-NOT-UNIQUE")
        run.assert_called_once()

    @patch.object(ac.subprocess, "run")
    def test_dual_account_ui_only_activates_matching_process(self, run):
        main = ac.PROFILE
        account = Profile(self.root / ".codex-account", self.root / "Codex-Account", "account")
        instances = {41: main.web_dir, 42: account.web_dir}
        run.return_value = subprocess.CompletedProcess([], 0, "NOT-ON-SCREEN doc=同名", "")
        with patch.object(ac, "running_instances", return_value=instances):
            for pid, profile in [(41, main), (42, account)]:
                with patch.object(ac, "PROFILE", profile):
                    ac.run_ui(["-SwitchThread", TID])
                    args = run.call_args.args[0]
                    self.assertEqual(args[args.index("-BrowserProcessId") + 1], str(pid))
                    self.assertIn("-ActivateVisible", args)
                    self.assertNotIn("-SwitchThread", args)
            instances[43] = main.web_dir
            self.assertEqual(ac.run_ui([])[0], "AMBIGUOUS")
            self.assertEqual(run.call_count, 2)

    def test_report_tools_reset_at_each_compaction(self):
        self.append(USAGE, [], {"payload": 2}, USAGE, compacted(), USAGE, USAGE, USAGE)
        with patch.object(rollout_stats, "CODEX_DIR", str(self.root)):
            stats = rollout_stats.rollout_stats(TID)
        self.assertEqual(stats["responses"], 5)
        self.assertEqual(stats["responses_since_last_compaction"], 3)
        output = io.StringIO()
        with redirect_stdout(output):
            verify_count.main([str(self.path), "2"])
        self.assertEqual(output.getvalue().count("first reaches threshold"), 2)

    @patch.object(ac, "ui_trigger", return_value=("SCRIPT-ERROR", ""))
    def test_once_propagates_selection_failure(self, trigger):
        self.append(USAGE)
        self.assertEqual(ac.main(["--once", "--threshold", "1", "--idle-seconds", "0"]), 1)
        trigger.assert_called_once()
        self.assertEqual(ac.load_states()[str(self.path)]["attempts"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell required")
    def test_draft_and_menu_guards_offline(self):
        # 仅载入校验函数。测试进程没有任何操作真实窗口的入口。
        script = Path(ac.UI_SCRIPT).read_text(encoding="ascii")
        guards = (script[script.index("function Test-IdleAlternative"):script.index("function Find-Controls")]
                  + script[script.index("function Test-EmptyComposer"):script.index("function Find-CompactRow")])
        mock_editor = r"""
$ErrorActionPreference = 'Stop'
$script:docName = 'test'
$doc = @{Current = @{Name='test'}}
$send = @{Current = @{IsEnabled=$false}}
$script:draft = ''
$script:changes = 0
function Test-Session { return '' }
function Get-ComposerText($Editor) { return $script:draft }
function Set-ComposerText($Editor, [string]$Text) {
  $script:changes++
  $script:draft = $Text
}
if ((Test-EmptyComposer) -ne '') { throw 'empty editor blocked' }
$send.Current.IsEnabled = $true
if ((Test-EmptyComposer) -ne 'COMPOSER-BUSY') { throw 'attachment at risk' }
$send.Current.IsEnabled = $false
foreach ($draftText in @('my draft', '  ', '/compact edited', '/Compact', '/compact ')) {
  $script:draft = $draftText
  if ((Test-EmptyComposer) -ne 'COMPOSER-BUSY') { throw 'occupied editor' }
  if ((Clear-OwnCommand) -ne 'COMPOSER-BUSY') { throw 'cleanup changed draft' }
}
$script:draft = '/compact'
$doc.Current.Name = 'other'
if ((Clear-OwnCommand) -ne 'SESSION-CHANGED' -or $script:changes) { throw 'thread switch' }
$doc.Current.Name = 'test'
if ((Clear-OwnCommand) -ne '' -or $script:changes -ne 1 -or $script:draft) { throw 'cleanup' }
if (-not (Test-CompactItem ([regex]::Unescape('\u538b\u7f29 \u538b\u7f29')))) { throw 'Chinese menu' }
if (-not (Test-CompactItem 'Compact Compact this chat')) { throw 'English menu' }
if (Test-CompactItem 'Text mentioning /compact') { throw 'unrelated menu' }
Write-Output 'PASS draft, attachments, navigation, cleanup, menu matches'
"""
        probe = self.root / "test_editor.ps1"
        probe.write_text(guards + mock_editor, encoding="ascii")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                                 "Bypass", "-File", str(probe)], capture_output=True, timeout=15, check=False,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"PASS", result.stdout)

    def test_duplicate_monitor_crash_recovery_and_fast_stop(self):
        shutil.copy2(ac.__file__, self.root / "auto_compact.py")
        shutil.copy2(ac.cdp_compact.__file__, self.root / "cdp_compact.py")
        for name in ("codex_profile.py", "app_version.py", "app_server.py", "compact_policy.py", "rollout_events.py",
                     "monitor_health.py", "native_config.py"):
            shutil.copy2(Path(ac.HERE) / name, self.root / name)
        command = [sys.executable, "-X", "utf8", "auto_compact.py"]
        stop = command + ["--stop"]
        if os.name == "nt":
            for script in ("Start_Auto_Compact.bat", "Stop_Auto_Compact.bat"):
                shutil.copy2(Path(ac.HERE) / script, self.root / script)
            stop = ["cmd.exe", "/d", "/c", "Stop_Auto_Compact.bat"]
        options = {"cwd": self.root, "env": {**os.environ, "CODEX_HOME": str(self.root)},
                   "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "encoding": "utf8",
                   "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        monitor = command + ["--trigger", "none", "--poll", "120"]
        prefix = ac.profile_for(self.root).prefix
        log_path = self.root / (prefix + "auto_compact.log")
        self.state_file = self.root / (prefix + "state.json")
        for run in (1, 2):
            with subprocess.Popen(monitor, **options) as process:
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and process.poll() is None:
                        if (self.state_file.exists() and log_path.exists() and
                                log_path.read_text(encoding="utf8").count("START ") == run):
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("monitor failed to start")
                    if run == 1:
                        second = subprocess.run(monitor + ["--once"], timeout=10, check=False, **options)
                        self.assertEqual(second.returncode, 1)
                        self.assertIn("already running", second.stdout)
                        saved_time = self.state_file.stat().st_mtime_ns
                        process.kill()
                    else:
                        self.assertEqual(subprocess.run(stop, timeout=10, check=False, **options).returncode, 0)
                        self.assertEqual(process.wait(timeout=5), 0)
                        self.assertEqual(self.state_file.stat().st_mtime_ns, saved_time)
                finally:
                    if process.poll() is None:
                        process.kill()
        self.assertFalse((self.root / (prefix + "daemon.stop")).exists())
        idle = subprocess.run(stop, timeout=10, check=False, **options)
        self.assertEqual(idle.returncode, 0)
        self.assertIn("not running", idle.stdout)
        if os.name == "nt":
            self.assertFalse((self.root / (prefix + "daemon.lock")).exists())
            start = ["cmd.exe", "/d", "/c", "Start_Auto_Compact.bat"]
            result = subprocess.run(start + ["--status"], timeout=10, check=False, **options)
            self.assertEqual(result.returncode, 0)
            self.assertIn(TID, result.stdout)
            invalid = subprocess.run(start + ["--poll", "nan"], timeout=10, check=False, **options)
            self.assertEqual(invalid.returncode, 2)


if __name__ == "__main__":
    unittest.main()
