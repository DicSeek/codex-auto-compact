"""Native approval, profile settings migration and predicate/display consistency."""
import json
from pathlib import Path
from queue import Queue
from unittest.mock import Mock, patch

import app_server
import auto_compact as ac
import compact_policy as policy
import control_panel as panel
from test_regressions import TID
from test_reliability import IsolatedMonitor
from test_resume import BEGIN_COMPACT, event


class NativeRetryTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.cfg = ac.parse_args(["--trigger", "auto", "--resume-after-compact", "--threshold", "1",
                                  "--idle-seconds", "0"])
        self.clients = patch.object(app_server, "Client")
        self.client = self.clients.start().return_value.__enter__.return_value
        self.addCleanup(self.clients.stop)
        self.client.key = "instance"
        self.client.changed = set()
        self.client.loaded.return_value = {TID}
        instance = patch.object(app_server, "instance_key", return_value="instance")
        instance.start()
        self.addCleanup(instance.stop)
        self.commands = []
        self.session = "session-1"

        def rpc(method, params):
            if method == "thread/read":
                return {"thread": {"id": TID, "path": str(self.path), "sessionId": self.session,
                                   "status": {"type": "idle"}, "ephemeral": False}}
            if method == "thread/turns/list":
                return {"data": [{"id": "compaction", "status": "interrupted"}]}
            self.commands.append(method)
            return {}

        self.client.rpc = Mock(side_effect=rpc)
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)

    def aborted(self, idle=False):
        st = self.read()
        st.update(last_turn_id="compaction", turn_id=None)
        binding = app_server.check_target(self.client, st, "Compact", False).binding
        if idle:
            with patch.object(app_server, "execute", return_value=app_server.Result("SELECTED", binding)):
                self.assertFalse(ac.run_native_batch({str(self.path): st}, [st], self.cfg, {TID: 1}, lambda: False))
        else:
            st.update(resume_stage="confirming", resume_title=binding, stop_used=True, resume_turn="original",
                      phase="fired", fired_via="native", checkpoint_results=5)
        self.add(BEGIN_COMPACT, event("turn_aborted", "compaction", reason="interrupted"))
        ac.advance(st)
        self.assertEqual(st["last_failure"], "COMPACT-ABORTED")
        self.assertTrue(ac.save_states({str(self.path): st}))
        return ac.load_states()[str(self.path)]

    def retry(self, st, label):
        rows = {str(self.path): st}
        queue = Queue()
        resolved, _ = ac.channel_status(self.cfg)
        for cfg in (self.cfg, resolved):
            row = panel.rows_for(rows, {}, cfg)[TID]
            self.assertEqual(row["retry_label"], label)
            self.assertIsNotNone(row["retry_key"])
        queue.put(row["retry_key"])
        _, failed = ac.scan_once(rows, self.cfg, {}, persist=True, retry_requests=queue)
        self.ui.assert_not_called()
        return failed

    def test_auto_and_explicit_native_retry_without_a_window_title(self):
        st = self.aborted()
        self.assertTrue(ac.binding_matches(st, self.cfg, {}))
        self.assertFalse(self.retry(st, "重试压缩并继续"))
        self.assertEqual(self.commands, ["thread/compact/start"])
        self.assertEqual((st["resume_stage"], st["checkpoint_results"]), ("confirming", 5))

    def test_native_goal_retry_never_skips_compaction(self):
        self.cfg.trigger = "native"
        st = self.aborted()
        st["goal_pause"] = "paused"
        self.assertFalse(self.retry(st, "重试压缩并恢复目标"))
        self.assertEqual(self.commands, ["thread/compact/start"])

    def test_idle_native_retry_never_sends_a_resume(self):
        st = self.aborted(idle=True)
        self.assertFalse(self.retry(st, "重试压缩"))
        self.assertEqual(self.commands, ["thread/compact/start"])
        self.assertEqual(st["resume_stage"], "")

    def test_changed_session_fails_closed_before_rpc_mutation(self):
        for idle in (True, False):
            with self.subTest(idle=idle):
                self.session = "session-1"
                st = self.aborted(idle=idle)
                self.session = "replacement"
                self.assertTrue(self.retry(st, "重试压缩" if idle else "重试压缩并继续"))
                self.assertFalse(self.commands)
                self.assertEqual(st["last_failure"], "NATIVE-INSTANCE-CHANGED")

    def test_stale_approval_and_forced_desktop_must_not_redirect_native_retry(self):
        st = self.aborted()
        for channel in ("ui", "cdp", "none"):
            cfg = ac.parse_args(["--trigger", channel, "--resume-after-compact"] if channel != "none" else
                                ["--trigger", "none"])
            self.assertIsNone(panel.rows_for({"a": st}, self.names, cfg)[TID]["retry_key"])
        key = ac.menu_retry_key(st, self.cfg, {})
        self.add(event("task_started", "replacement"))
        self.assertFalse(ac.approve_menu_retry(st, self.cfg, key, {}))
        self.assertFalse(self.commands)


class SettingsTests(IsolatedMonitor):
    def test_legacy_65_keeps_count_new_and_explicit_modes_unaffected(self):
        settings = self.root / "panel_settings.json"
        with patch.object(panel, "SETTINGS", settings):
            self.assertEqual(panel.load_settings()["threshold_mode"], "auto")
            old = {"threshold": 65, "idle": 20, "thread": TID, "count_only": False}
            settings.write_text(json.dumps(old), encoding="utf8")
            cfg = ac.parse_args(panel.options(panel.load_settings()))
            self.assertEqual(cfg.threshold_mode, "count")
            self.assertEqual(cfg.threads, [TID])
            st = self.read()
            st.update(resp=65, context_tokens=350, context_window=1000)
            self.assertTrue(policy.reached(st, cfg))
            st.update(resp=20, context_tokens=820)
            self.assertFalse(policy.reached(st, cfg))
            self.assertEqual(json.loads(settings.read_text(encoding="utf8")), old)
            for mode in ("auto", "tokens", "count"):
                settings.write_text(json.dumps(dict(old, threshold_mode=mode)), encoding="utf8")
                self.assertEqual(panel.load_settings()["threshold_mode"], mode)

    def test_external_legacy_monitor_uses_its_original_count_threshold(self):
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        cfg = ac.parse_args(["--threshold", "65"])
        del cfg.threshold_mode
        ac.publish_config(cfg)
        self.assertEqual(ac.running_config().threshold_mode, "count")
        self.assertTrue(Path(ac.LOCK_FILE).exists())

    def test_guard_at_twenty_percent_explains_ninety_count_and_both_urgent_lines(self):
        cfg = ac.parse_args(["--resume-after-compact", "--trigger", "ui"])
        st = self.read()
        st.update(context_tokens=200, context_window=1000, resp=90, busy=True, turn_user=True,
                  turn_id="active", turn_responses=3)
        row = panel.rows_for({"test": st}, self.names, cfg)[TID]
        self.assertEqual(row["status"], "准备中断")
        self.assertEqual(row["hits"], ("protection",))
        self.assertIn("保护线 90 次", row["hint"])
        for part in ("20.0% / 80%", "紧急 92%", "响应 90 次", "紧急 95 次"):
            self.assertIn(part, row["thresholds"])
        ac.print_status({"test": st}, self.names, cfg)
        self.assertIn(row["thresholds"], str(ac.say.call_args_list))
        self.assertIn(row["reason"], str(ac.say.call_args_list))

    def test_display_and_scheduler_use_identical_rules(self):
        st = self.read()
        cfg = ac.parse_args(["--threshold", "65", "--response-headroom", "7", "--reserve-tokens", "50"])
        for mode, used, resp, hits, urgent in [
                ("auto", 799, 87, (), False), ("auto", 100, 88, ("protection",), False),
                ("auto", 800, 88, ("protection", "context"), False),
                ("auto", 810, 95, ("protection", "context"), True),
                ("auto", 0, 65, ("count",), False), ("tokens", 0, 95, (), False),
                ("tokens", 100, 99, (), False), ("tokens", 920, 20, ("context",), True),
                ("tokens", 950, 0, ("context", "reserve"), True), ("count", 990, 1, (), False),
                ("count", 10, 95, ("count",), True)]:
            with self.subTest(mode=mode, used=used, resp=resp):
                st.update(context_window=1000, context_tokens=used, resp=resp)
                cfg.threshold_mode = mode
                self.assertEqual(policy.threshold_hits(st, cfg), hits)
                self.assertEqual(policy.reached(st, cfg, urgent=True), urgent)
                self.assertEqual(bool(policy.trigger_reason(st, cfg)), bool(hits))
                self.assertEqual(policy.reached(st, cfg), bool(hits))
        st.update(asst=70, resp=10)
        self.assertIn("助手消息 70", policy.trigger_reason(st, cfg))
        st.update(limit_hit=True)
        self.assertIn("会话上限", policy.trigger_reason(st, cfg))
