"""Offline acceptance checks for v2 policy and scheduling."""
import json
import threading
import time
from unittest.mock import patch

import auto_compact as ac
import compact_policy as policy
import monitor_health
from test_regressions import OTHER, TID, USAGE, encode
from test_reliability import IsolatedMonitor, header
from test_resume import BEGIN_COMPACT, event, goal_events
from test_state import complete, msg, rec, started


class V2Tests(IsolatedMonitor):
    def test_capacity_discards_cumulative_and_count_protection_remains(self):
        cfg = ac.parse_args([])
        st = self.read()
        info = {"model_context_window": 10000, "total_token_usage": {"total_tokens": 850000}}
        policy.usage(st, {"info": info}, event=True)
        self.assertIsNone(policy.ratio(st))
        for used, due, urgent in ((7999, False, False), (8000, True, False), (9200, True, True)):
            policy.usage(st, {"info": dict(info, last_token_usage={"total_tokens": used})}, event=True)
            self.assertEqual((policy.reached(st, cfg), policy.reached(st, cfg, urgent=True)), (due, urgent))
        policy.usage(st, {"usage": {"input_tokens": 2000, "output_tokens": 30, "cached_input_tokens": 1800}})
        self.assertEqual(st["context_tokens"], 2030)
        st["resp"] = 90
        self.assertTrue(policy.reached(st, cfg))
        self.assertFalse(policy.reached(st, ac.parse_args(["--threshold-mode", "tokens"])))

    def test_new_turn_then_in_flight_tool_and_approval(self):
        cfg = ac.parse_args(["--resume-after-compact", "--tool-grace", "0"])
        self.add(*([USAGE] * 79), started(), msg("user", "new"))
        st = self.read()
        self.assertIsNone(ac.cycle_action(st, cfg))
        ac.apply(st, USAGE)
        self.assertIsNone(ac.cycle_action(st, cfg))
        ac.apply(st, rec("response_item", type="function_call", call_id="1", name="write_file", arguments="hidden"))
        ac.apply(st, USAGE)
        ac.apply(st, rec("response_item", type="function_call_output", call_id="2", output="ok"))
        self.assertEqual(policy.stop_guard(st, cfg), "TOOL-PENDING")
        ac.apply(st, rec("response_item", type="function_call_output", call_id="1", output="ok"))
        self.assertEqual(ac.cycle_action(st, cfg), "Stop")
        ac.apply(st, event("exec_approval_request"))
        self.assertIsNone(ac.cycle_action(st, cfg))
        self.assertNotIn("hidden", json.dumps(st))

    def test_workspace_history_and_resolved_quotes_never_recover(self):
        cfg = ac.parse_args(["--resume-after-compact", "--workspace-recovery", "strict-text"])
        st = self.read()
        st.update(cwd=str(self.root), resp=59, workspace_ended_ns=time.time_ns())
        policy.note_assistant(st, '“无法访问工作区”的问题已经解决，无需继续操作。')
        self.assertFalse(policy.workspace_ok(st, cfg, time.time()))
        self.path.write_bytes(header(TID, cwd=str(self.root)) + encode(started(), *([USAGE] * 90),
                              event("error", code="workspace_unavailable"), complete()))
        states, failed = ac.scan_once({}, cfg, self.names, persist=True)
        self.assertFalse(failed)
        self.assertTrue(states[str(self.path)]["skip_history"])
        self.ui.assert_not_called()

    def test_resume_delivery_does_not_confirm_execution_or_plan(self):
        st = self.read()
        st.update(busy=True, turn_id="turn")
        policy.plan(st, [{"step": "verify result", "status": "in_progress"}])
        policy.capture(st)
        policy.delivered(st)
        self.assertFalse(st["resume_confirmed"])
        policy.progress(st, 10, result=True)
        self.assertTrue(st["resume_confirmed"])
        policy.finish_verification(st)
        self.assertEqual(st["verify_reason"], "PLAN-INCOMPLETE")
        self.assertNotIn("verify result", json.dumps(st))

    def test_abort_cannot_rearm_on_goal_notice(self):
        st = self.read()
        st.update(phase="fired", attempts=3)
        for row in [BEGIN_COMPACT, event("turn_aborted", "compaction", reason="interrupted"), *goal_events("paused")]:
            ac.apply(st, row)
        self.assertEqual(st["resume_stage"], "manual")
        self.assertEqual(st["last_failure"], "COMPACT-ABORTED")
        ac.apply(st, started())
        self.assertFalse(st["resume_stage"])

    def test_read_failure_does_not_starve_healthy_session(self):
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        advance = ac.advance

        def read(st, stopping=None):
            if st["path"] == str(self.other):
                raise PermissionError("fixture")
            return advance(st, stopping)

        with patch.object(ac, "advance", side_effect=read), patch.object(ac, "ui_trigger", return_value=("SELECTED", "")) as ui:
            states, failed = ac.scan_once({}, self.cfg, self.names, persist=True)
        self.assertTrue(failed)
        self.assertEqual(states[str(self.other)]["read_error"], "PermissionError")
        self.assertEqual(states[str(self.path)]["phase"], "fired")
        ui.assert_called_once()

    def test_native_workers_reserve_before_two_concurrent_requests(self):
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        barrier = threading.Barrier(2, timeout=4)
        cfg = ac.parse_args(["--trigger", "native", "--threshold", "1", "--idle-seconds", "0", "--native-workers", "2"])

        def submit(home, st, action, *args, **kwargs):
            self.assertEqual(action, "Compact")
            reserved = ac.load_states()
            self.assertEqual(len(reserved), 2)
            self.assertTrue(all(row["resume_stage"] == "manual" for row in reserved.values()))
            barrier.wait()
            return ac.app_server.Result("SELECTED")

        with patch.object(ac.app_server, "execute", side_effect=submit) as worker:
            states, failed = ac.scan_once({}, cfg, self.names, persist=True)
        self.assertFalse(failed)
        self.assertEqual(worker.call_count, 2)
        self.assertTrue(all(st["phase"] == "fired" for st in states.values()))
        self.ui.assert_not_called()

    def test_metrics_separate_blocked_rechecks_and_executed_turns(self):
        ac.log("START version=2.0.0")
        for line in ("BLOCKED", "BLOCKED", "FIRED", "COMPACTED", "RESUME-DELIVERED"):
            ac.log(f"{line} thread={TID} CDP-UNAVAILABLE")
        report = monitor_health.summary(ac.LOG_FILE, since_version="2.0.0")
        self.assertEqual(report["success_percent"], 100)
        self.assertEqual(report["blocked_records"], 2)
        self.assertEqual(report["blocked_episodes"]["CDP-UNAVAILABLE"], 1)
        self.assertEqual((report["delivered"], report["execution_observed"]), (1, 0))
