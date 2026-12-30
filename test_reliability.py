"""故障注入和跨进程回归。测试只使用临时目录，禁止向真实窗口发送输入。"""
import io
import json
import os
import random
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from threading import Event
from unittest.mock import patch

import auto_compact as ac
from codex_profile import Profile
from test_regressions import OTHER, TID, USAGE, encode
from test_state import compacted, complete, msg, rec, started


def header(tid, **meta):
    return encode(rec("session_meta", id=tid, **meta), rec("turn_context", model="local"))


class IsolatedMonitor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="自动压缩 & tests ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.path = self.sessions / f"rollout-{TID}.jsonl"
        self.path.write_bytes(header(TID) + encode(USAGE))
        self.other = self.sessions / f"rollout-{OTHER}.jsonl"
        self.state = self.root / "state.json"
        self.cfg = ac.parse_args(["--threshold", "1", "--idle-seconds", "0"])
        self.names = {TID: ("主会话", 1), OTHER: ("测试 🧭", 1)}
        for context in [
            patch.multiple(ac, CODEX_DIR=str(self.root), SESSIONS=str(self.sessions), STATE_FILE=str(self.state),
                           LOCK_FILE=str(self.root / "daemon.lock"), STOP_FILE=str(self.root / "daemon.stop"),
                           LOG_FILE=str(self.root / "test.log"), UI_SCRIPT=str(self.root / "stub.ps1")),
            patch.object(ac, "say"),
            patch.object(ac, "PROFILE", Profile(self.root, self.root / "Codex", "main")),
        ]:
            context.start()
            self.addCleanup(context.stop)
        Path(ac.UI_SCRIPT).write_text("throw 'unexpected UI call'", encoding="ascii")
        block = patch.object(ac, "run_ui", side_effect=AssertionError("UI not allowed"))
        self.ui = block.start()
        self.addCleanup(block.stop)

    def read(self, path=None):
        st = ac.new_state(str(path or self.path))
        ac.advance(st)
        return st

    def add(self, *rows):
        with self.path.open("ab") as dst:
            dst.write(encode(*rows))


class RolloutTests(IsolatedMonitor):
    def test_streaming_matches_full_replay_with_partial_utf8_and_restarts(self):
        rng = random.Random(4321)
        records = [started(), msg("assistant", "中文 🌊"), msg("user", "问题"), USAGE, compacted(), complete(),
                   rec("event_msg", type="turn_aborted"), rec("event_msg", type="item_completed"),
                   rec("thread"), rec("token_usage_record", model="other"), msg("user", "/compact")]
        data = b"".join((json.dumps(rng.choice(records), ensure_ascii=False) + "\r\n").encode() for _ in range(400))
        st = self.read()
        total = 0
        while data:
            n = rng.randint(1, 450)
            with self.path.open("ab") as f:
                f.write(data[:n])
            data = data[n:]
            ac.advance(st)
            total += 1
            if total % 11 == 0:
                self.assertTrue(ac.save_states({str(self.path): st}))
                st = ac.load_states()[str(self.path)]
                self.assertEqual(st, self.read())
        self.assertEqual(st, self.read())
        self.assertEqual(st["invalid_lines"], 0)

    def test_late_done_does_not_clear_new_task(self):
        self.add(started(), rec("event_msg", type="task_started", turn_id="new"), complete())
        st = self.read()
        self.assertTrue(st["busy"])
        self.assertFalse(ac.is_idle(st, self.cfg))
        self.add(rec("event_msg", type="turn_aborted", turn_id="new"))
        ac.advance(st)
        self.assertFalse(st["busy"])

    def test_unidentified_subagent_and_metadata_conflict_never_trigger(self):
        self.path.write_bytes(header(TID, source={"subagent": "review"}) + encode(USAGE))
        self.other.write_bytes(header(TID) + encode(USAGE))
        states, failed = ac.scan_once({}, self.cfg, self.names)
        self.assertFalse(failed)
        self.assertTrue(ac.is_subagent(states[str(self.path)]))
        self.assertEqual(states[str(self.other)]["blocked_note"], "ID-MISMATCH")
        self.ui.assert_not_called()

    def test_duplicate_rollout_in_two_folders_is_never_clicked(self):
        nested = self.sessions / "2026" / "01"
        nested.mkdir(parents=True)
        shutil.copyfile(self.path, nested / self.path.name)
        states, failed = ac.scan_once({}, self.cfg, self.names)
        self.assertFalse(failed)
        self.assertEqual(len(states), 2)
        self.assertTrue(all(s["blocked_note"] == "DUPLICATE-ROLLOUT" for s in states.values()))
        self.ui.assert_not_called()

    def test_model_fallback_and_limit_error(self):
        self.path.write_bytes(encode(rec("session_meta", id=TID), rec("token_usage_record", model="local"),
                                     rec("event_msg", type="error", error={"code": ac.LIMIT_MARK})))
        st = self.read()
        self.assertEqual(st["model"], "local")
        self.assertTrue(st["limit_hit"])
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "已达上限")

    def test_partial_line_does_not_trigger_or_get_reread_while_unchanged(self):
        with self.path.open("ab") as dst:
            dst.write(encode(started())[:-1])
        st = self.read()
        with patch("builtins.open", side_effect=AssertionError("unnecessary reread")):
            self.assertFalse(ac.advance(st))
        self.assertFalse(ac.is_idle(st, self.cfg))
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "写入中")
        with self.path.open("ab") as dst:
            dst.write(b"\n")
        ac.advance(st)
        self.assertTrue(st["busy"])

    def test_read_failure_is_transactional(self):
        st = self.read()
        old = st.copy()
        self.add(compacted(), USAGE, USAGE)
        failure = [old["tail_hash"], PermissionError("busy")]
        with patch.object(ac, "tail_hash", side_effect=failure), self.assertRaises(PermissionError):
            ac.advance(st)
        self.assertEqual(st, old)
        ac.advance(st)
        self.assertEqual((st["compacted"], st["resp"]), (1, 2))

    def test_cancelled_scan_keeps_previous_cache_and_does_not_publish_partial_data(self):
        previous = self.read()
        self.assertTrue(ac.save_states({str(self.path): previous}))
        self.add(USAGE)
        self.other.write_bytes(header(OTHER))
        cancel = Event()
        advance = ac.advance

        def stop_mid_scan(st, stopping):
            advance(st, stopping)
            cancel.set()

        with patch.object(ac, "advance", side_effect=stop_mid_scan), patch.object(ac, "save_states") as save:
            self.assertEqual(ac.main(["--trigger", "none"], on_scan=self.fail, cancel=cancel), 0)
            save.assert_not_called()
        self.assertEqual(ac.load_states(), {str(self.path): previous})
        self.assertFalse(ac.monitor_running())
        self.assertEqual(ac.main(["--trigger", "none", "--once"]), 0)
        self.assertEqual(ac.load_states()[str(self.path)]["resp"], 2)

    def test_cancelling_a_large_record_stream_does_not_commit_half_a_file(self):
        st = self.read()
        old = st.copy()
        self.add(msg("assistant", "x" * (1024 * 1024)), compacted(), USAGE)
        self.assertFalse(ac.advance(st, stopping=lambda: True))
        self.assertEqual(st, old)
        self.assertTrue(ac.advance(st))
        self.assertEqual((st["compacted"], st["asst"], st["resp"]), (1, 0, 1))

    def test_touch_preserves_pause_and_same_length_replacement_is_detected(self):
        st = self.read()
        st.update(disarmed=True, attempts=4)
        os.utime(self.path, (time.time() - 30,) * 2)
        ac.advance(st)
        self.assertTrue(st["disarmed"])
        self.assertEqual(st["attempts"], 4)
        replacement = self.sessions / "new"
        replacement.write_bytes(self.path.read_bytes().replace(b"local", b"other"))
        os.utime(replacement, ns=(st["mtime_ns"],) * 2)
        os.replace(replacement, self.path)
        self.assertFalse(ac.is_idle(st, self.cfg))
        ac.advance(st)
        self.assertEqual(st["model"], "other")

    def test_text_only_in_one_batch_adopted_across_restart_and_rearmed(self):
        self.add(started(), msg("user", "/compact"), msg("assistant", "普通回复"), complete())
        states, _ = ac.scan_once({}, self.cfg, self.names)
        st = states[str(self.path)]
        self.assertTrue(st["text_only_at"])
        self.assertTrue(ac.save_states(states))
        restored = ac.load_states()[str(self.path)]
        with patch.object(ac.time, "time", return_value=st["text_only_at"] + 181):
            ac.decide(restored, self.cfg, self.names)
        self.assertTrue(restored["disarmed"])
        self.add(compacted())
        ac.advance(restored)
        for key in ("text_only", "text_only_at", "disarmed", "attempts", "fired_at", "next_try_at"):
            self.assertFalse(restored[key], key)
        self.ui.assert_not_called()

    def test_bad_cache_never_uses_foreign_paths_or_impossible_offsets(self):
        outside = self.root / self.path.name
        shutil.copyfile(self.path, outside)
        self.state.write_text(json.dumps({str(outside): self.read(outside), "bad\0": {},
                                         str(self.path): {**self.read(), "snapshot_size": 1}}), encoding="utf-8")
        self.assertEqual(ac.load_states(), {})
        with patch.object(ac.os, "replace", side_effect=PermissionError):
            self.assertFalse(ac.save_states({}))
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_scan_directory_errors_surface_in_once_mode(self):
        with patch.object(ac.os, "scandir", side_effect=PermissionError("busy")):
            self.assertEqual(ac.main(["--once", "--trigger", "none"]), 1)
        self.assertIn("busy", Path(ac.LOG_FILE).read_text(encoding="utf-8"))


class TriggerTests(IsolatedMonitor):
    def test_failure_to_save_reservation_blocks_real_action(self):
        with patch.object(ac, "save_states", return_value=False):
            states, failed = ac.scan_once({}, self.cfg, self.names, persist=True)
        self.assertTrue(failed)
        self.assertEqual(states[str(self.path)]["last_failure"], "SAVE-FAILED")
        self.ui.assert_not_called()

    def test_interrupted_selection_does_not_repeat_on_restart(self):
        self.ui.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            ac.scan_once({}, self.cfg, self.names, persist=True)
        states = ac.load_states()
        st = states[str(self.path)]
        self.assertGreater(st["next_try_at"], time.time())
        self.assertEqual(st["last_failure"], "INTERRUPTED")
        ac.scan_once(states, self.cfg, self.names)
        self.ui.assert_called_once()
        self.add(compacted())
        ac.scan_once(states, self.cfg, self.names)
        self.assertFalse(st["next_try_at"])

    def test_many_idle_sessions_share_one_screen_check(self):
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        self.ui.side_effect = [("VISIBLE", json.dumps(["测试 🧭"])), ("SELECTED-KEYS", "测试 🧭")]
        os.utime(self.path, (time.time() - 2,) * 2)
        states, failed = ac.scan_once({}, self.cfg, self.names)
        self.assertFalse(failed)
        self.assertEqual(self.ui.call_count, 2)
        self.assertEqual(self.ui.call_args_list[0].args[0], ["-ListTitles"])
        self.assertEqual(states[str(self.other)]["phase"], "fired")
        self.assertNotIn("测试 🧭", Path(ac.LOG_FILE).read_text(encoding="utf-8"))
        self.assertNotIn(str(self.path), self.ui.call_args_list[1].args[0])

    def test_no_window_or_duplicate_titles_no_real_action(self):
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        for reply, note in [(("NO-WINDOW", ""), "NO-WINDOW"),
                            (("VISIBLE", json.dumps(["主会话", "主会话"])), "AMBIGUOUS")]:
            self.ui.reset_mock()
            self.ui.side_effect = [reply]
            states, failed = ac.scan_once({}, self.cfg, self.names)
            self.assertFalse(failed)
            self.assertEqual(states[str(self.path)]["blocked_note"], note)
            self.ui.assert_called_once_with(["-ListTitles"])

    def test_changed_or_unreadable_titles_fail_closed(self):
        self.ui.side_effect = [("SELECTED-KEYS", "不同的会话")]
        self.assertTrue(ac.ui_trigger(self.read(), self.cfg, self.names)[0].startswith("SCRIPT-ERROR"))
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        self.ui.side_effect = [("VISIBLE", "bad JSON")]
        _, failed = ac.scan_once({}, self.cfg, self.names)
        self.assertTrue(failed)
        self.assertEqual(self.ui.call_count, 2)

    def test_stop_during_preflight_prevents_input(self):
        self.other.write_bytes(header(OTHER) + encode(USAGE))

        def stopping(params):
            Path(ac.STOP_FILE).touch()
            return "VISIBLE", json.dumps(["主会话"])

        self.ui.side_effect = stopping
        ac.scan_once({}, self.cfg, self.names)
        self.ui.assert_called_once_with(["-ListTitles"])

    def test_latest_unreadable_database_never_uses_outdated_title(self):
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as db:
            db.execute("create table threads(id, title)")
            db.execute("insert into threads values (?, '旧名称')", (TID,))
            db.commit()
        self.assertEqual(ac.display_names()[TID], ("旧名称", 1))
        (self.root / "state_10.sqlite").write_bytes(b"corrupt")
        self.assertEqual(ac.display_names(), {})
        self.assertEqual(ac.ui_trigger(self.read(), self.cfg, None)[0], "STATE-UNAVAILABLE")

    def test_log_rotation(self):
        with patch.object(ac, "LOG_LIMIT", 100):
            ac.log("A" * 100)
            ac.log("latest")
        self.assertIn("latest", Path(ac.LOG_FILE).read_text(encoding="utf-8"))
        self.assertIn("A" * 100, Path(ac.LOG_FILE + ".1").read_text(encoding="utf-8"))

    def test_invalid_options_are_rejected(self):
        for args in [["--thread", "typo"], ["--stoppe"], ["--st"], ["--threshold", "0"],
                     ["--poll", "inf"], ["--lookback-hours", "1e295"]]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                ac.parse_args(args)
            self.assertEqual(exc.exception.code, 2)

    def test_status_and_dry_run_work_while_monitor_is_active(self):
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        args = ac.parse_args(["--threshold", "33", "--thread", TID, "--trigger", "none"])
        ac.publish_config(args)
        self.assertTrue(ac.monitor_running())
        self.assertEqual(ac.running_config().threshold, 33)
        self.assertEqual(ac.main(["--status"]), 0)
        self.assertIn("threshold 33", str(ac.say.call_args_list))
        self.assertEqual(ac.main(["--once", "--dry-run", "--threshold", "1", "--idle-seconds", "0"]), 0)
        self.assertFalse(self.state.exists())
        self.assertTrue(ac.owns_monitor())
        self.ui.assert_not_called()

    def test_reading_incomplete_or_invalid_running_configuration(self):
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        self.assertIsNone(ac.running_config())
        for key, invalid in [("poll", 0), ("trigger", "invalid"), ("threshold", True), ("hard_cap", 5),
                             ("threads", [None]), ("max_attempts", 0), ("status", True), ("stop", True),
                             ("lookback_hours", 1e13), ("idle_seconds", -1)]:
            with self.subTest(key=key):
                cfg = ac.parse_args([])
                setattr(cfg, key, invalid)
                ac.publish_config(cfg)
                self.assertIsNone(ac.running_config())
        cfg = ac.parse_args(["--threshold", "42", "--idle-seconds", "0", "--thread", TID])
        ac.publish_config(cfg)
        self.assertEqual(ac.running_config(), cfg)


if __name__ == "__main__":
    unittest.main()
