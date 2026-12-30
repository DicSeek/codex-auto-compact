"""Delivery, execution and outcomes are separate observations, including after restarts."""
from pathlib import Path
from unittest.mock import patch

import auto_compact as ac
import compact_policy as policy
import control_panel as panel
import monitor_health
from test_regressions import TID, USAGE
from test_reliability import IsolatedMonitor
from test_resume import event
from test_state import complete, msg, rec, started


def tool(ident, output, name="write_file"):
    return (rec("response_item", type="function_call", call_id=ident, name=name, arguments="{}"),
            rec("response_item", type="function_call_output", call_id=ident, output=output))


class HandoffTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.cfg = ac.parse_args(["--trigger", "ui", "--resume-after-compact"])
        self.st = self.read()
        self.st.update(compacted=1, resume_window=0, resume_turn="interrupted", resume_title=ac.title_hash("主会话"),
                       checkpoint_results=80, checkpoint_requests=[policy.digest("request")], resume_stage="resuming")
        ac.finish_cycle(self.st, self.cfg, "Resume", "RESUME-REQUESTED", self.st["resume_title"])
        self.message = policy.resume_message(self.st, ac.RESUME_TEXT)

    def scan(self, *rows):
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        self.add(*rows)
        states = ac.load_states()
        active, failed = ac.scan_once(states, self.cfg, self.names, persist=True)
        self.assertFalse(failed)
        self.ui.assert_not_called()
        self.st = active[str(self.path)]
        return self.st

    def test_single_line_checkpoint_and_plain_message(self):
        self.assertIn("=1,0,0,80。", self.message)
        self.assertEqual(self.message.splitlines(), [self.message])
        self.assertEqual(policy.resume_message(ac.new_state(""), ac.RESUME_TEXT), ac.RESUME_TEXT)

    def test_observed_uia_hard_break_and_trailing_newline(self):
        suffix = self.message[self.message.index("接续检查点"):]
        old_ui = ac.RESUME_TEXT + "\\\n" + suffix + "\n"
        self.scan(event("task_started", turn_attribution={"turn_trigger": "composer"}))
        self.scan(msg("user", old_ui))
        self.assertEqual(self.st["verification"], "delivered")
        self.assertFalse(self.st["resume_confirmed"])
        self.scan(msg("assistant", "working"), USAGE)
        self.assertTrue(self.st["resume_confirmed"])
        self.scan(*tool("job", "ok"), complete())
        report = monitor_health.summary(ac.LOG_FILE)
        self.assertEqual([report[k] for k in ("resume_requested", "delivered", "execution_observed", "evidence")],
                         [1, 1, 1, 1])
        self.assertNotIn("RESUME-END", Path(ac.LOG_FILE).read_text(encoding="utf8"))

    def test_late_second_copy_does_not_erase_execution(self):
        self.scan(event("user_message", message=self.message), started(), USAGE)
        self.scan(msg("user", self.message), *tool("1", "ok"), complete())
        self.assertEqual(self.st["verification"], "evidence")
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["delivered"], 1)

    def test_exact_receipt_required_and_unrelated_progress_not_attributed(self):
        self.scan(started(), msg("user", self.message.replace(",80。", ",81。")), USAGE, *tool("r", "ok"), complete())
        self.assertFalse(self.st["resume_confirmed"])
        self.assertFalse(self.st["verify_user_seen"])
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["delivered"], 0)
        self.assertIn("RESUME-UNCONFIRMED", Path(ac.LOG_FILE).read_text(encoding="utf8"))

    def test_wrong_native_turn_cannot_confirm_even_with_matching_text(self):
        self.st["verify_turn"] = "expected"
        self.scan(started(), msg("user", self.message), USAGE)
        self.assertFalse(self.st["resume_confirmed"])
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["delivered"], 0)

    def test_write_failure_then_list_success_survives_restart(self):
        self.scan(started(), msg("user", self.message), *tool("write", {"exit_code": 1}))
        self.scan(*tool("list", "ok", "list_dir"), complete())
        self.assertEqual((self.st["verification"], self.st["verify_reason"]), ("review", "TOOL-UNVERIFIED"))
        self.assertEqual(panel.rows_for({"row": self.st}, self.names, self.cfg)[TID]["status"], "请核对进度")
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["evidence"], 0)

    def test_list_success_then_write_failure_is_also_review(self):
        self.scan(started(), msg("user", self.message), *tool("list", "ok", "list_dir"),
                  *tool("write", "Process exited with code 1"), complete())
        self.assertEqual((self.st["verification"], self.st["verify_reason"]), ("review", "TOOL-UNVERIFIED"))

    def test_failed_tool_variants_never_become_evidence(self):
        for failure in [*[(tool("bad", output)) for output in (
                {"status": "failed"}, {"exitCode": -1}, {"success": False}, '{"isError":true}',
                "Process exited with code -9", {"status": "cancelled"})],
                (rec("response_item", type="web_search_call", id="abc", status="failed"),),
                (event("exec_command_end", call_id="bad", exit_code=3),),
                (event("patch_apply_end", call_id="bad", success=False),),
                (event("item_completed", item={"type": "FileChange", "id": "bad", "status": "failed"}),)]:
            with self.subTest(failure=failure):
                st = self.st.copy()
                for row in (started(), msg("user", self.message), *failure, *tool("read", "ok", "list_dir"), complete()):
                    ac.apply(st, row)
                self.assertEqual(st["verify_reason"], "TOOL-UNVERIFIED")

    def test_no_confirmation_from_stale_thread_or_turn(self):
        self.scan(started(), msg("user", self.message))
        self.scan(rec("response_item", type="message", role="assistant", turn_id="old"),
                  rec("response_item", type="message", role="assistant", thread_id="other"))
        self.assertFalse(self.st["resume_confirmed"])

    def test_late_receipt_after_timeout_only_observes_the_original_send(self):
        self.st["resume_at"] -= 65
        self.assertEqual(self.scan()["resume_stage"], "manual")
        self.scan(started(), msg("user", self.message), *tool("job", "ok"), complete())
        self.assertEqual(self.st["verification"], "evidence")
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["resume_requested"], 1)

    def test_delayed_progress_after_timeout_for_same_turn_only(self):
        self.scan(started(), msg("user", self.message))
        self.st["verify_at"] -= self.cfg.progress_timeout + 1
        self.assertEqual(self.scan()["verify_reason"], "PROGRESS-TIMEOUT")
        self.scan(*tool("job", "ok"), complete())
        self.assertEqual(self.st["verification"], "evidence")
        self.assertEqual(monitor_health.summary(ac.LOG_FILE)["execution_observed"], 1)

    def test_dry_stop_never_enters_stop_or_lock_code(self):
        with patch.object(ac, "request_stop", return_value=0) as stop, patch.object(ac, "acquire_lock") as acquire:
            self.assertEqual(ac.main(["--dry-run", "--stop"]), 0)
        stop.assert_not_called()
        acquire.assert_not_called()
        self.assertFalse(Path(ac.STOP_FILE).exists())
