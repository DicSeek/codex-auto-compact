"""Offline count-mode checks for commands that return before their process exits."""
import json

import auto_compact as ac
import compact_policy as policy
from test_regressions import USAGE
from test_reliability import IsolatedMonitor
from test_resume import event
from test_state import complete, msg, rec, started


def call(ident, name, **args):
    return rec("response_item", type="function_call", call_id=ident, name=name, arguments=json.dumps(args))


def result(ident, output, **extra):
    return rec("response_item", type="function_call_output", call_id=ident, output=output, **extra)


def launch(ident, session):
    return (call(ident, "exec_command", cmd="private command"), result(ident, {"session_id": session}))


def poll(ident, session):
    return call(ident, "write_stdin", session_id=session, chars="")


def exited(ident, code=0):
    return result(ident, {"exit_code": code, "output": "private result"})


def command_done(ident, code=0, turn="t"):
    return event("item_completed", turn, item={"type": "CommandExecution", "id": "exec-example",
                 "process_id": str(ident), "status": "completed" if not code else "failed", "exit_code": code})


def world(rows, **extra):
    return rec("world_state", state={"command_sessions": {"sessions": rows}}, **extra)


def script(ident, *items):
    parts = [{"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"}]
    parts.extend({"type": "input_text", "text": json.dumps(item)} for item in items)
    return (rec("response_item", type="custom_tool_call", name="exec", call_id=ident, input="opaque"),
            rec("response_item", type="custom_tool_call_output", call_id=ident, output=parts))


class BackgroundToolTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.cfg = ac.parse_args(["--threshold-mode", "count", "--threshold", "80", "--resume-after-compact",
                                  "--trigger", "ui", "--tool-grace", "0"])
        self.add(started(), msg("user", "work"), *([USAGE] * 78))
        self.st = self.read()
        self.assertEqual(ac.turn_count(self.st), 79)

    def feed(self, *rows):
        for row in rows:
            ac.apply(self.st, row)

    def assert_blocked(self):
        self.assertTrue(policy.reached(self.st, self.cfg))
        self.assertTrue(policy.tool_guard(self.st, self.cfg))
        self.assertIsNone(ac.cycle_action(self.st, self.cfg))

    def assert_ready(self):
        self.assertFalse(policy.tool_guard(self.st, self.cfg))
        self.assertEqual(ac.cycle_action(self.st, self.cfg), "Stop")
        ready = []
        ac.decide(self.st, self.cfg, self.names, ready)
        self.assertEqual(ready, [self.st])
        self.ui.assert_not_called()

    def test_running_is_neither_failure_nor_success_and_final_poll_releases_at_80(self):
        policy.delivered(self.st)
        self.feed(*launch("run", 12345), USAGE)
        self.assert_blocked()
        self.feed(poll("first", 12345), result("first", {"session_id": 12345, "output": "working"}))
        self.assert_blocked()
        self.assertFalse(self.st["turn_tool_failed"] or self.st["verify_failed"])
        self.assertEqual((self.st["tool_results"], self.st["verify_progress"]), (0, 0))
        self.feed(poll("last", 12345), exited("last"))
        self.assertEqual(ac.turn_count(self.st), 80)
        self.assert_ready()
        self.assertEqual((self.st["tool_results"], self.st["verify_progress"]), (1, 1))
        self.feed(complete())
        self.assertEqual(self.st["verification"], "evidence")

    def test_desktop_command_event_clears_only_its_own_process(self):
        self.feed(*script("one", {"session_id": 123}, {"session_id": 456}), USAGE,
                  *script("other", {"exit_code": 0}), command_done(123), command_done(456, turn="stale"))
        self.assert_blocked()
        self.assertEqual(ac.session_status(self.st, self.cfg, self.names)[0], "等待后台进程")
        self.feed(command_done(456, 2))
        self.assertTrue(self.st["turn_tool_failed"])
        self.assert_ready()

    def test_wait_can_deliver_a_running_snapshot_after_the_command_exited(self):
        self.feed(command_done(12345), call("collect", "wait", cell_id="g1:1"),
                  result("collect", [{"type": "input_text", "text": '{"session_id":12345}'}]), USAGE)
        self.assert_ready()
        self.feed(*launch("reused", 12345))
        self.assert_blocked()
        self.feed(command_done(12345))
        self.assert_ready()

    def test_world_delta_only_an_explicit_matching_exit_releases_the_guard(self):
        self.feed(*script("one", {"session_id": 777}), USAGE, world({"777": None}),
                  world({"777": {"in_use": False}}), world({"777": {"status": "Exited", "session_id": 111}}),
                  world({"777": {"status": "Exited"}}, thread_id="other"),
                  world({"777": {"status": "Exited"}}, turn_id="other"))
        self.assert_blocked()
        self.feed(world({"777": {"status": "Exited"}}))
        self.assert_ready()

    def test_partial_script_output_is_not_a_safe_stopping_point(self):
        header = "Script running with cell ID g1:2\nWall time 0.0 seconds\nOutput:\n"
        self.feed(USAGE, call("first", "exec"), result("first", header))
        self.assert_blocked()
        self.feed(call("poll", "wait", cell_id="g1:2"), result("poll", [{"type": "input_text", "text": header}]))
        self.assert_blocked()
        self.feed(call("done", "wait", cell_id="g1:2"), result("done", "Script completed\nOutput:\n"))
        self.assert_ready()

    def test_plain_process_header_and_tool_grace(self):
        self.feed(USAGE, call("run", "exec_command"), result("run", "Process running with session ID 123"))
        self.assert_blocked()
        self.feed(poll("finished", 123), result("finished", "Process exited with code 0\nOutput:\n"))
        self.cfg.tool_grace = 3
        stamp = self.st["last_tool_ns"] / 1e9
        self.assertEqual(policy.tool_guard(self.st, self.cfg, stamp + 2), "TOOL-GRACE")
        self.assertFalse(policy.tool_guard(self.st, self.cfg, stamp + 3))

    def test_parallel_polls_and_unrelated_exit_cannot_release_another_process_even_at_95(self):
        self.feed(*launch("a", 11111), *launch("b", 22222), *([USAGE] * 16),
                  poll("other", 33333), exited("other"), poll("b1", 22222), exited("b1"))
        self.assertTrue(policy.reached(self.st, self.cfg, urgent=True))
        self.assert_blocked()
        self.feed(poll("a1", 11111), exited("wrong"), result("a1", {"exit_code": 0}, turn_id="stale"))
        self.assert_blocked()
        self.feed(exited("a1"))
        self.assert_ready()

    def test_quoted_exit_status_and_ordinary_success_are_not_process_completion(self):
        self.feed(*launch("run", 12345), USAGE,
                  call("read", "read_file", path="log"), result("read", {"exit_code": 0}),
                  poll("poll", 12345), result("poll", {"output": 'Process exited with code 0\n{"exit_code": 0}'}))
        self.assert_blocked()

    def test_process_still_running_at_turn_end_keeps_verification_in_review(self):
        policy.delivered(self.st)
        self.feed(*launch("run", 12345), USAGE, call("read", "read_file"), result("read", "ok"), complete())
        self.assertEqual(self.st["verify_reason"], "TOOL-UNVERIFIED")

    def test_unknown_background_operation_still_prevents_interrupt(self):
        self.feed(call("opaque", "custom_tool"), result("opaque", {"status": "running"}),
                  *launch("run", 12345), USAGE, poll("done", 12345), exited("done"))
        self.assert_blocked()

    def test_matching_exit_does_not_override_pending_tool_or_approval(self):
        self.feed(*launch("run", 12345), USAGE, call("write", "write_file"), event("exec_approval_request"),
                  poll("done", 12345), exited("done"))
        self.assert_blocked()
        self.feed(result("write", "ok"))
        self.assert_blocked()
        self.feed(event("approval_resolved"))
        self.assert_ready()

    def test_nonzero_exit_releases_process_but_preserves_failure_after_later_success(self):
        policy.delivered(self.st)
        self.feed(*launch("run", 12345), USAGE, poll("done", 12345), exited("done", 2))
        self.assert_ready()
        self.assertTrue(self.st["turn_tool_failed"] and self.st["verify_failed"])
        self.feed(call("read", "read_file"), result("read", "ok"), complete())
        self.assertEqual(self.st["verify_reason"], "TOOL-UNVERIFIED")

    def test_restart_between_poll_and_exit_preserves_binding_without_raw_arguments(self):
        self.add(*launch("run", 12345), USAGE, poll("pending", 12345))
        ac.advance(self.st)
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        cache = self.state.read_text(encoding="utf-8-sig")
        self.assertNotIn("private command", cache)
        self.assertNotIn('"session_id"', cache)
        self.st = ac.load_states()[str(self.path)]
        self.assert_blocked()
        self.add(exited("pending"))
        ac.advance(self.st)
        self.assertEqual(self.st, self.read())
        self.assert_ready()

    def test_legacy_uncertain_flag_replays_only_to_saved_cursor(self):
        self.add(*launch("run", 12345), USAGE, poll("pending", 12345))
        ac.advance(self.st)
        cursor = self.st["offset"]
        self.st.pop("running_sessions", None)
        self.st.pop("tool_polls", None)
        self.st["tool_uncertain"] = True
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        self.add(exited("pending"))
        self.st = ac.load_states()[str(self.path)]
        self.assertEqual(self.st["offset"], cursor)
        self.assert_blocked()
        ac.advance(self.st)
        self.assert_ready()
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        self.assertEqual(ac.load_states()[str(self.path)], self.st)

    def test_upgrade_after_exit_releases_stale_wait_without_resetting_count(self):
        self.add(*launch("run", 12345), poll("done", 12345), exited("done"), USAGE)
        ac.advance(self.st)
        self.st.pop("running_sessions", None)
        self.st.pop("tool_polls", None)
        self.st["tool_uncertain"] = True
        self.assertTrue(ac.save_states({str(self.path): self.st}))
        self.st = ac.load_states()[str(self.path)]
        self.assertEqual(ac.turn_count(self.st), 80)
        self.assert_ready()
