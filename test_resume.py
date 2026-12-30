"""中断、压缩、接续。仅使用合成日志和明确的模拟界面。"""
import io
import json
import os
import shutil
import time
from contextlib import redirect_stderr
from pathlib import Path
from queue import Queue
from unittest.mock import patch

import auto_compact as ac
import control_panel as panel
from test_regressions import OTHER, TID, USAGE, encode
from test_reliability import IsolatedMonitor, header
from test_state import compacted, complete, msg, rec, started


def event(kind, turn="t", **extra):
    return rec("event_msg", type=kind, turn_id=turn, **extra)


ABORT = event("turn_aborted", reason="interrupted")
BEGIN_COMPACT = event("task_started", "compaction")
END_COMPACT = event("task_complete", "compaction")


def goal_events(status):
    text = f'<codex_internal_context source="user_goal">\nUser set goal status: "{status}".\n</codex_internal_context>'
    notice = msg("user", text)
    notice["payload"]["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": ["user.goal"]}
    return notice, event("thread_goal_updated", threadId=TID, goal={"status": status, "threadId": TID})


class ResumeTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.cfg = ac.parse_args(panel.options(panel.DEFAULTS))
        self.states = {}
        self.add(started(), msg("user", "测试任务"), *([USAGE] * 78))
        self.actions = []
        self.answers = {"Stop": "STOP-REQUESTED-UI", "Compact": "SELECTED-KEYS", "Resume": "RESUME-REQUESTED"}
        self.ui.side_effect = self.action

    def action(self, args):
        self.assertNotIn("-AllowKeys", args)
        action = args[args.index("-Action") + 1]
        self.assertEqual(args[args.index("-Rollout") + 1], str(self.path))
        self.assertEqual(int(args[args.index("-ExpectedSize") + 1]), self.path.stat().st_size)
        self.assertEqual(json.loads('"' + args[args.index("-ExpectNameEsc") + 1] + '"'), self.names[TID][0])
        self.actions.append(action)
        return self.answers[action], self.names[TID][0]

    def scan(self, *events, failed=False):
        if events:
            self.add(*events)
        active, error = ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertEqual(error, failed)
        self.assertTrue(ac.save_states(self.states))
        return active[str(self.path)]

    def restart(self):
        self.states = ac.load_states()

    def test_80_stop_abort_select_compact_complete_continue_once_across_restarts(self):
        self.assertEqual(ac.turn_count(self.scan()), 79)
        self.assertEqual(self.actions, [])
        st = self.scan(USAGE)
        self.assertEqual(ac.turn_count(st), 80)
        self.assertEqual(st["resume_stage"], "stopping")
        self.assertEqual(self.actions, ["Stop"])
        self.restart()
        self.scan(event("turn_aborted", "older"))
        self.assertEqual(self.actions, ["Stop"])
        self.assertEqual(self.scan(ABORT)["resume_stage"], "confirming")
        self.assertEqual(self.actions, ["Stop", "Compact"])
        self.restart()
        self.scan(BEGIN_COMPACT, msg("assistant", "summary"), USAGE)
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Compact"])
        st = self.scan(compacted())
        self.assertEqual(st["resume_stage"], "resuming")
        self.assertEqual(ac.turn_count(st), 0)
        self.assertEqual(self.actions, ["Stop", "Compact"])
        self.restart()
        self.assertEqual(self.scan(END_COMPACT)["resume_stage"], "sent")
        self.restart()
        self.scan()
        self.scan(event("task_started", "next"))
        st = self.scan(msg("user", ac.RESUME_TEXT), USAGE)
        self.assertTrue(st["busy"])
        self.assertEqual(st["resume_stage"], "")
        self.assertEqual(ac.turn_count(st), 1)
        self.assertEqual(self.actions, ["Stop", "Compact", "Resume"])
        self.assertTrue(st["resume_confirmed"])
        self.assertIn("RESUMED thread=", Path(ac.LOG_FILE).read_text(encoding="utf8"))

    def test_automatic_compaction_during_task_never_sends_continue(self):
        self.scan(USAGE, compacted())
        self.scan(USAGE)
        self.ui.assert_not_called()

    def test_motion_setting_applies_to_switch_stop_compact_and_resume(self):
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        st["next_try_at"] = 0
        self.answers["Stop"] = "STOP-REQUESTED-UI"
        self.scan()
        self.scan(ABORT)
        self.scan(compacted())
        self.assertEqual(self.actions, ["Stop", "Stop", "Compact", "Resume"])
        for call in self.ui.call_args_list:
            self.assertIn("-AllowMouseMove", call.args[0])
        self.cfg.allow_mouse_move = False
        self.scan(event("task_started", "after"), msg("user", ac.RESUME_TEXT), *([USAGE] * 80))
        self.assertNotIn("-AllowMouseMove", self.ui.call_args.args[0])

    def test_switch_recheck_stop_compact_and_resume_back_to_same_thread(self):
        self.assertTrue(self.cfg.switch_threads)
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        args = self.ui.call_args.args[0]
        self.assertEqual(args[args.index("-SwitchThread") + 1], TID)
        self.assertEqual(st["resume_stage"], "")
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "正在切换会话")
        self.restart()
        self.states[str(self.path)]["next_try_at"] = 0
        self.answers["Stop"] = "STOP-REQUESTED-UI"
        self.assertEqual(self.scan(USAGE)["resume_stage"], "stopping")
        self.assertNotIn("-SwitchThread", self.ui.call_args.args[0])
        self.assertEqual(self.scan(ABORT)["resume_stage"], "confirming")
        self.answers["Resume"] = "OPENING-THREAD"
        st = self.scan(BEGIN_COMPACT, compacted(), END_COMPACT)
        self.assertEqual(st["resume_stage"], "resuming")
        self.assertEqual(self.ui.call_args.args[0][-1], TID)
        self.answers["Resume"] = "RESUME-REQUESTED"
        st["next_try_at"] = 0
        self.assertEqual(self.scan()["resume_stage"], "sent")
        self.assertEqual(self.scan(event("task_started", "next"), msg("user", ac.RESUME_TEXT))["resume_stage"], "")
        self.assertEqual(self.actions, ["Stop", "Stop", "Compact", "Resume", "Resume"])

    def test_target_finishes_while_switching_never_stops_replacement_or_resumes_idle_task(self):
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        st["next_try_at"] = 0
        self.cfg.idle_seconds = 0
        self.assertEqual(self.scan(complete())["phase"], "fired")
        self.scan(compacted())
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_busy_80_precedes_idle_104_and_switch_does_not_consume_attempts(self):
        self.cfg.idle_seconds = 0
        self.other.write_bytes(header(OTHER) + encode(*([USAGE] * 104)))
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        self.assertEqual(self.actions, ["Stop"])
        self.assertEqual(st["attempts"], 0)
        self.assertEqual(self.states[str(self.other)]["attempts"], 0)
        self.assertLessEqual(st["next_try_at"], time.time() + 1)

    def test_goal_pause_before_abort_uses_native_resume_once(self):
        self.answers["ResumeGoal"] = "RESUME-REQUESTED"
        self.scan(complete(), event("task_started", "t", turn_attribution={"turn_trigger": "goal"}), USAGE)
        notice, updated = goal_events("paused")
        self.assertEqual(self.scan(notice)["goal_pause"], "notice")
        self.restart()
        self.assertEqual(self.scan(updated, ABORT)["resume_stage"], "confirming")
        self.scan(BEGIN_COMPACT, compacted())
        self.restart()
        self.assertEqual(self.scan(END_COMPACT)["resume_stage"], "sent")
        self.restart()
        self.scan()
        st = self.scan(*goal_events("active"), event("task_started", "next", turn_attribution={"turn_trigger": "goal"}))
        self.assertEqual(st["verification"], "delivered")
        self.assertFalse(st["resume_confirmed"])
        self.assertTrue(self.scan(USAGE)["resume_confirmed"])
        self.assertFalse(st["resume_stage"] or st["goal_pause"])
        self.assertEqual(self.actions, ["Stop", "Compact", "ResumeGoal"])

    def test_manual_goal_change_cancels_resume(self):
        self.scan(USAGE)
        self.scan(*goal_events("paused"), ABORT)
        self.scan(*goal_events("active"), compacted())
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_user_text_matching_goal_notice_cancels_resume(self):
        self.scan(USAGE)
        notice, updated = goal_events("paused")
        del notice["payload"]["internal_chat_message_metadata_passthrough"]
        self.scan(notice, updated, ABORT, compacted())
        self.assertEqual(self.actions, ["Stop"])

    def test_goal_crosses_threshold_from_previous_turn_and_resumes_once(self):
        self.scan(complete(), event("task_started", "goal-1", turn_attribution={"turn_trigger": "goal"}),
                  msg("user", "继续目标"))
        self.assertEqual(self.actions, [])
        self.restart()
        st = self.scan(*([USAGE] * 4))
        self.assertEqual(ac.turn_count(st), 83)
        self.assertEqual(self.actions, ["Stop"])
        self.assertEqual(st["resume_turn"], "goal-1")
        self.scan(event("turn_aborted", "goal-1", reason="interrupted"))
        self.scan(BEGIN_COMPACT, USAGE)
        self.assertEqual(self.actions, ["Stop", "Compact"])
        self.restart()
        self.scan(compacted(), END_COMPACT)
        self.scan(event("task_started", "goal-2", turn_attribution={"turn_trigger": "goal"}),
                  msg("user", ac.RESUME_TEXT))
        self.assertEqual(self.actions, ["Stop", "Compact", "Resume"])

    def test_goal_taking_over_during_confirmation_cancels_old_resume(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.scan(event("task_started", "replacement", turn_attribution={"turn_trigger": "goal"}))
        self.scan(compacted(), event("task_complete", "replacement"))
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_app_created_main_thread_can_cross_threshold_without_new_message(self):
        self.scan(complete(), event("task_started", "created", turn_attribution={"turn_trigger": "app_tool_create_thread"}),
                  USAGE)
        self.assertEqual(self.actions, ["Stop"])

    def test_app_message_can_cross_threshold_but_subagents_are_counted_only(self):
        self.scan(complete(), event("task_started", "tool", turn_attribution={"turn_trigger": "app_tool_send_message"}),
                  USAGE)
        self.assertEqual(self.actions, ["Stop"])
        self.other.write_bytes(header(OTHER, parent_thread_id=TID) + encode(
            event("task_started", "sub", turn_attribution={"turn_trigger": "app_tool_send_message"}), *([USAGE] * 80)))
        self.scan(ABORT, compacted())
        self.scan()
        self.assertEqual(self.actions, ["Stop"])

    def test_unknown_trigger_is_not_interrupted_at_hard_cap(self):
        st = self.scan(complete(), event("task_started", "unknown", turn_attribution={"turn_trigger": "compact"}),
                       *([USAGE] * 16))
        self.assertEqual(ac.turn_count(st), 95)
        self.assertEqual(self.actions, [])

    def test_active_limit_never_interrupts_before_first_response(self):
        st = self.scan(complete(), event("task_started", "next", turn_attribution={"turn_trigger":"resume_interrupted_task"}),
                       rec("event_msg", type="error", message=ac.LIMIT_MARK))
        self.assertTrue(st["limit_hit"])
        self.assertEqual(self.actions, [])
        self.scan(USAGE)
        self.assertEqual(self.actions, ["Stop"])

    def test_ordinary_task_start_resets_old_window_backoff(self):
        self.cfg.idle_seconds = 0
        self.answers["Compact"] = "SWITCH-DRAFT"
        st = self.scan(USAGE, complete())
        self.assertGreater(st["next_try_at"], time.time())
        self.assertIn("草稿", ac.session_status(st, self.cfg, self.names)[0])
        self.scan(event("task_started", "next", turn_attribution={"turn_trigger":"composer"}))
        self.assertEqual(self.actions, ["Compact"])
        self.assertEqual(st["next_try_at"], 0)
        self.scan(USAGE)
        self.assertEqual(self.actions, ["Compact"])
        self.scan(USAGE)
        self.assertEqual(self.actions, ["Compact", "Stop"])

    def test_no_switch_in_disabled_counting_and_preview_modes(self):
        for changes in ({"count_only":True}, {"switch_threads":False}):
            cfg = ac.parse_args(panel.options(dict(panel.DEFAULTS, **changes)))
            self.assertFalse(ac.auto_switch(cfg))
        for args in (["--dry-run"], ["--once"], ["--trigger", "none"]):
            self.assertFalse(ac.auto_switch(ac.parse_args(["--switch-threads", *args])))
        self.add(USAGE)
        ac.scan_once({}, self.cfg, self.names, persist=False)
        self.ui.assert_not_called()

    def test_old_cache_restores_resumed_task_without_losing_checkpoint(self):
        self.add(complete(), event("task_started", "recover", turn_attribution={"turn_trigger": "resume_interrupted_task"}), USAGE)
        st = self.read()
        for key in ("turn_user", "turn_responses", "turn_trigger", "last_event_ns"):
            del st[key]
        st.update(next_try_at=time.time()+17, blocked_note="USER-ACTIVE", attempts=1)
        self.assertTrue(ac.save_states({str(self.path): st}))
        self.restart()
        restored = self.states[str(self.path)]
        self.assertEqual(restored["turn_trigger"], "resume_interrupted_task")
        self.assertEqual(restored["turn_responses"], 1)
        for key in ("next_try_at", "blocked_note", "attempts", "offset", "compacted", "resp"):
            self.assertEqual(st[key], restored[key])
        self.assertEqual(ac.cycle_action(restored, self.cfg), "Stop")
        self.ui.assert_not_called()

    def test_recent_events_take_precedence_over_stale_windows_file_time(self):
        now = int(time.time())
        self.add({**USAGE, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now))},
                 {**USAGE, "timestamp": "9999-12-31T23:59:58Z"}, {**USAGE, "timestamp": "malformed"})
        os.utime(self.path, (now-7200, now-7200))
        st = self.read()
        self.assertEqual(ac.activity_ns(st), now * 10**9)
        self.assertNotEqual(ac.activity_ns(st), st["mtime_ns"])
        self.assertFalse(ac.is_idle(st, self.cfg))
        self.assertTrue(ac.snapshot_current(st))
        st["phase"] = "fired"
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "等待压缩")

    def test_switch_cooldown_prevents_reopening_before_recheck(self):
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        self.answers["Stop"] = "NOT-ON-SCREEN"
        st.update(switch_at=time.time()-8, next_try_at=0)
        st = self.scan()
        self.assertNotIn("-SwitchThread", self.ui.call_args.args[0])
        self.assertEqual(st["blocked_note"], "NOT-ON-SCREEN")
        self.assertIn("重新切换", ac.session_status(st, self.cfg, self.names)[1])
        self.assertLessEqual(st["next_try_at"], time.time() + 5)
        st.update(switch_at=time.time()-ac.SWITCH_COOLDOWN-1, next_try_at=0)
        self.answers["Stop"] = "OPENING-THREAD"
        self.scan()
        self.assertIn("-SwitchThread", self.ui.call_args.args[0])

    def test_interrupted_task_resumed_while_switching_does_not_get_stopped_again(self):
        # 复现 86 次时的顺序。切换到已中断的会话，键鼠忙，随即在桌面端恢复原任务。
        self.scan(*([USAGE] * 7))
        self.answers["Compact"] = "OPENING-THREAD"
        st = self.scan(ABORT)
        self.assertIn("-SwitchThread", self.ui.call_args.args[0])
        self.assertEqual(st["resume_stage"], "compacting")
        st.update(next_try_at=0, switch_at=time.time() - 2)
        self.answers["Compact"] = "USER-ACTIVE"
        st = self.scan()
        self.assertEqual(st["blocked_note"], "USER-ACTIVE")
        st["switch_at"] = time.time() - 7
        self.answers["Stop"] = "NO-FOREGROUND"
        st = self.scan(event("task_started", "again", turn_attribution={"turn_trigger": "resume_interrupted_task"}))
        self.assertEqual(ac.turn_count(st), 86)
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact"])
        self.assertFalse(st["resume_stage"] or st["blocked_note"] or st["switch_at"] or st["next_try_at"])
        self.assertIn("不再中断", ac.session_status(st, self.cfg, self.names)[1])
        self.restart()
        self.scan(*([USAGE] * 12))
        self.assertEqual(self.actions.count("Stop"), 1)
        self.cfg.idle_seconds = 0
        self.answers["Compact"] = "SELECTED-KEYS"
        self.assertEqual(self.scan(event("task_complete", "again"))["phase"], "fired")
        self.scan(compacted())
        self.assertNotIn("Resume", self.actions)
        self.answers["Stop"] = "STOP-REQUESTED-UI"
        self.scan(event("task_started", "next", turn_attribution={"turn_trigger": "composer"}), *([USAGE] * 80))
        self.assertEqual(self.actions.count("Stop"), 2)

    def test_interruption_checkpoint_survives_user_message_and_legacy_manual_state(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-NO-EFFECT"
        st = self.scan(ABORT)
        st["next_try_at"] = 0
        st = self.scan()
        self.assertEqual(st["resume_stage"], "manual")
        st["phase"] = "armed"  # 旧版本在菜单未响应时没有进入等待确认阶段。
        st.pop("stop_used", None)
        st.pop("menu_retried", None)
        self.assertTrue(ac.save_states(self.states))
        self.restart()
        self.scan(msg("user", "接下来由我处理"), event("task_started", "again", turn_attribution={"turn_trigger": "composer"}))
        self.restart()
        self.scan(USAGE)
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_no_second_click_when_menu_closed_or_effect_uncertain(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-NO-EFFECT"
        st = self.scan(ABORT)
        self.assertEqual(st["resume_stage"], "confirming")
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "核对压缩结果")
        self.restart()
        st = self.scan()
        st["next_try_at"] = 0
        self.assertEqual(self.scan()["resume_stage"], "manual")
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def manual_approval(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-NO-EFFECT"
        st = self.scan(ABORT)
        st["next_try_at"] = 0
        st = self.scan()
        self.assertEqual(st["resume_stage"], "manual")
        key = ac.menu_retry_key(st, self.cfg)
        self.assertTrue(key)
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        self.restart()
        self.answers["Compact"] = "SELECTED-KEYS"
        return key

    def test_manual_menu_recovery_checks_abort_and_never_sends_or_stops_twice(self):
        key = self.manual_approval()
        queue = Queue()
        queue.put(key)
        active, failed = ac.scan_once(self.states, self.cfg, self.names, persist=True, retry_requests=queue)
        self.assertFalse(failed)
        self.assertTrue(queue.empty())
        self.assertEqual(active[str(self.path)]["resume_stage"], "confirming")
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact"])
        self.scan(BEGIN_COMPACT)
        self.scan(compacted(), END_COMPACT)
        self.restart()
        self.scan(event("task_started", "continue"), msg("user", ac.RESUME_TEXT))
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact", "Resume"])
        self.assertFalse(ac.approve_menu_retry(self.states[str(self.path)], self.cfg, key, self.names))

    def test_menu_recovery_rejects_wrong_abort_changed_title_counting_or_new_activity(self):
        key = self.manual_approval()
        st = self.states[str(self.path)]
        self.assertFalse(ac.approve_menu_retry(st, self.cfg, key, {TID: ("changed", 1)}))
        self.assertFalse(ac.approve_menu_retry(st, self.cfg, key, {TID: ("主会话", 2)}))
        self.assertFalse(ac.approve_menu_retry(st, ac.parse_args(["--trigger", "none"]), key, self.names))
        other = dict(st, resume_turn="new")
        self.assertFalse(ac.approve_menu_retry(other, self.cfg, ac.menu_retry_key(other, self.cfg), self.names))
        self.add(USAGE)
        self.assertFalse(ac.approve_menu_retry(st, self.cfg, key, self.names))
        self.scan()
        self.assertFalse(ac.approve_menu_retry(st, self.cfg, ac.menu_retry_key(st, self.cfg), self.names))
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_waiting_for_keyboard_does_not_let_another_session_steal_new_window(self):
        self.answers["Stop"] = "OPENING-THREAD"
        st = self.scan(USAGE)
        self.other.write_bytes(header(OTHER) + encode(started(), msg("user", "other"), *([USAGE] * 98)))
        st.update(blocked_note="USER-ACTIVE", next_try_at=time.time()+2)
        self.scan()
        self.assertEqual(self.actions, ["Stop"])
        st["next_try_at"] = 0
        self.answers["Stop"] = "STOP-REQUESTED-UI"
        self.scan()
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Stop"])
        self.answers["Compact"] = "USER-ACTIVE"
        self.scan(ABORT)
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Stop", "Compact"])

    def test_still_open_menu_has_only_one_retry_including_restarts(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-STILL-OPEN"
        st = self.scan(ABORT)
        self.assertGreater(st["next_try_at"], time.time())
        for _ in range(2):
            self.restart()
            self.states[str(self.path)]["next_try_at"] = 0
            st = self.scan()
        self.assertEqual(st["resume_stage"], "manual")
        self.assertEqual(st["last_failure"], "ROW-NO-EFFECT")
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact"])

    def test_late_compaction_wins_over_menu_retry_and_resumes_once(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-STILL-OPEN"
        st = self.scan(ABORT)
        st["next_try_at"] = 0
        st = self.scan(BEGIN_COMPACT)
        self.assertEqual(st["blocked_note"], "")
        self.restart()
        self.scan(compacted())
        self.scan(END_COMPACT)
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Compact", "Resume"])

    def test_missing_menu_retries_once_without_stopping_again(self):
        self.scan(USAGE)
        self.answers["Compact"] = "NO-MENU"
        st = self.scan(ABORT)
        self.assertEqual(st["resume_stage"], "compacting")
        self.assertTrue(st["menu_retried"])
        self.scan()
        st["next_try_at"] = 0
        self.assertEqual(self.scan(failed=True)["resume_stage"], "manual")
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact"])

    def test_menu_retry_does_not_interrupt_or_resume_replacement(self):
        self.scan(USAGE)
        self.answers["Compact"] = "ROW-STILL-OPEN"
        st = self.scan(ABORT)
        st["next_try_at"] = 0
        self.scan(event("task_started", "again", turn_attribution={"turn_trigger": "composer"}), msg("user", "新任务"))
        self.scan(compacted(), event("task_complete", "again"))
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_resumed_task_is_not_a_compaction_even_without_user_message(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.scan(event("task_started", "resume", turn_attribution={"turn_trigger": "resume_interrupted_task"}))
        self.scan(compacted(), event("task_complete", "resume"))
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_actual_open_error_is_reported_but_background_window_is_not_an_error(self):
        self.answers["Stop"] = "OPEN-FAILED"
        st = self.scan(USAGE)
        self.assertEqual(st["blocked_note"], "OPEN-FAILED")
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "切换未成功")
        self.answers["Stop"] = "NO-FOREGROUND"
        st.update(next_try_at=0, switch_at=time.time() - 7)
        st = self.scan()
        self.assertEqual(st["blocked_note"], "NO-FOREGROUND")
        self.assertNotIn("-SwitchThread", self.ui.call_args.args[0])
        self.assertNotIn("未成功", ac.session_status(st, self.cfg, self.names)[0])

    def test_end_of_turn_does_not_inherit_switch_from_stop(self):
        self.cfg.idle_seconds = 0
        self.answers["Stop"] = "OPENING-THREAD"
        self.scan(USAGE)
        self.answers["Compact"] = "OPENING-THREAD"
        self.scan(complete())
        self.assertEqual(self.actions, ["Stop", "Compact"])
        self.assertIn("-SwitchThread", self.ui.call_args.args[0])

    def test_idle_sessions_open_one_at_a_time_and_wait_for_real_compaction(self):
        self.cfg.idle_seconds = 0
        self.other.write_bytes(header(OTHER) + encode(*([USAGE] * 100)))
        self.answers["Compact"] = "OPENING-THREAD"
        st = self.scan(*([USAGE] * 25), complete())
        self.assertEqual(self.actions, ["Compact"])
        self.assertEqual(st["phase"], "armed")
        st["next_try_at"] = 0
        self.answers["Compact"] = "SELECTED-KEYS"
        st = self.scan()
        self.assertEqual(self.actions, ["Compact", "Compact"])
        self.assertEqual(st["phase"], "fired")
        self.assertEqual(st["resp"], 104)
        self.states[str(self.other)]["next_try_at"] = time.time()+60
        self.scan(BEGIN_COMPACT, USAGE)
        self.assertEqual(ac.turn_count(self.scan(compacted(), END_COMPACT)), 0)
        self.assertEqual(self.actions, ["Compact", "Compact"])

    def test_no_stop_of_a_dedicated_compaction_turn(self):
        self.scan(complete(), BEGIN_COMPACT, USAGE)
        self.scan(compacted(), END_COMPACT)
        self.ui.assert_not_called()

    def test_natural_completion_after_stop_click_does_not_request_resume(self):
        self.scan(USAGE)
        st = self.scan(complete())
        self.assertEqual(st["resume_stage"], "")
        self.scan(compacted())
        self.assertEqual(self.actions, ["Stop"])

    def test_abort_without_matching_identity_is_not_permission_to_resume(self):
        self.scan(USAGE)
        self.scan(rec("event_msg", type="turn_aborted", reason="interrupted"))
        self.scan(compacted())
        self.assertEqual(self.actions, ["Stop"])

    def test_compaction_itself_is_never_interrupted_or_retried_on_timeout(self):
        self.scan(USAGE)
        st = self.scan(ABORT)
        st["next_try_at"] = 0
        self.scan(BEGIN_COMPACT, *([USAGE] * 4))
        st["resume_at"] -= ac.CYCLE_TIMEOUT + 1
        self.assertEqual(self.scan()["resume_stage"], "manual")
        self.scan(compacted(), END_COMPACT)
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_cancelled_idle_compaction_survives_upgrade_and_retries_without_resume(self):
        self.cfg.idle_seconds = 0
        self.cfg.resume_after_compact = False
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        self.scan(USAGE, complete())
        st = self.scan(BEGIN_COMPACT, event("turn_aborted", "compaction", reason="interrupted"))
        self.assertEqual(ac.session_status(st, self.cfg, self.names)[0], "压缩已中断")
        self.assertEqual(ac.turn_count(st), 80)
        # 旧版把被取消的请求缓存为 fired，且已经用过一次切换机会。
        st.pop("aborted_compact")
        st.update(phase="fired", resume_stage="", last_failure="", cdp_switched=True, blocked_note="CDP-SWITCH-WAIT")
        self.assertTrue(ac.save_states(self.states))
        self.restart()
        st = self.scan()
        self.assertEqual(st["aborted_compact"], "compaction")
        self.assertEqual(self.actions, ["Compact"])
        self.assertIsNone(ac.menu_retry_key(st, self.cfg, self.names))
        st["cdp_switched"] = False
        row = panel.rows_for(self.states, self.names, self.cfg)[TID]
        self.assertEqual(row["retry_label"], "重试压缩")
        self.assertTrue(row["retry_key"])
        queue = Queue()
        queue.put(row["retry_key"])
        _, failed = ac.scan_once(self.states, self.cfg, self.names, persist=True, retry_requests=queue)
        self.assertFalse(failed)
        self.assertEqual(ac.turn_count(self.scan(BEGIN_COMPACT, compacted(), END_COMPACT)), 0)
        self.assertEqual(self.actions, ["Compact", "Compact"])

    def test_cancelled_goal_compaction_manual_retry_requires_same_abort_and_goal(self):
        self.answers["ResumeGoal"] = "RESUME-REQUESTED"
        self.scan(USAGE)
        self.scan(*goal_events("paused"), ABORT)
        st = self.scan(BEGIN_COMPACT, event("turn_aborted", "compaction", reason="interrupted"))
        row = panel.rows_for(self.states, self.names, self.cfg)[TID]
        self.assertEqual(row["retry_label"], "重试压缩并恢复目标")
        self.assertTrue(ac.approve_menu_retry(st, self.cfg, row["retry_key"], self.names))
        self.scan()
        self.scan(BEGIN_COMPACT, compacted(), END_COMPACT)
        self.assertEqual(self.actions, ["Stop", "Compact", "Compact", "ResumeGoal"])

    def test_compaction_error_never_sends_continue(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.scan(BEGIN_COMPACT, event("task_complete", "compaction", error="failed"))
        self.scan(compacted())
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_replaced_task_or_user_message_wins_over_pending_continue(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.scan(BEGIN_COMPACT, compacted(), END_COMPACT, event("task_started", "next"), msg("user", "新需求"))
        self.scan(event("task_complete", "next"))
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_no_duplicate_resume_on_uncertain_result_or_crash(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.answers["Resume"] = "SCRIPT-TIMEOUT"
        self.assertEqual(self.scan(compacted(), failed=True)["resume_stage"], "manual")
        self.restart()
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Compact", "Resume"])

    def test_checkpoint_before_resume_survives_interruption(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.ui.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.scan(compacted())
        self.restart()
        self.assertEqual(self.scan()["resume_stage"], "manual")
        self.assertEqual(self.ui.call_count, 3)

    def test_background_window_and_drafts_rechecked_then_continue_once(self):
        self.cfg.allow_keys = True
        self.answers["Stop"] = "NO-FOREGROUND"
        st = self.scan(USAGE)
        self.assertEqual(st["resume_stage"], "")
        self.scan()
        self.assertEqual(self.actions, ["Stop"])
        self.answers["Stop"] = "STOP-REQUESTED-UI"
        st["next_try_at"] = 0.0
        self.scan()
        self.scan(ABORT)
        self.answers["Resume"] = "COMPOSER-BUSY"
        st = self.scan(compacted())
        self.assertEqual(st["resume_stage"], "resuming")
        self.assertIn("草稿", ac.session_status(st, self.cfg, self.names)[1])
        self.scan()
        self.assertEqual(self.actions.count("Resume"), 1)
        self.answers["Resume"] = "RESUME-REQUESTED"
        st["next_try_at"] = 0.0
        self.assertEqual(self.scan()["resume_stage"], "sent")
        self.scan()
        self.assertEqual(self.actions.count("Resume"), 2)

    def test_switch_to_counting_disables_in_progress_automation(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.cfg.trigger = "none"
        self.scan(compacted())
        self.cfg.trigger = "ui"
        self.scan()
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_manual_stop_untouched_and_status_read_only(self):
        self.add(USAGE)
        for cfg in (self.cfg, ac.parse_args(["--resume-after-compact", "--dry-run"]), ac.parse_args([])):
            active, _ = ac.scan_once({}, cfg, self.names, act=False)
            st = active[str(self.path)]
            original = st.copy()
            ac.session_status(st, cfg, self.names)
            self.assertEqual(original, st)
        self.scan(ABORT, compacted())
        self.ui.assert_not_called()

    def test_subagents_bad_cache_identity_partial_file_and_dry_run(self):
        for cfg in [ac.parse_args([]), ac.parse_args(["--resume-after-compact", "--dry-run"]),
                    ac.parse_args(["--resume-after-compact", "--trigger", "none"])]:
            self.add(USAGE)
            ac.scan_once({}, cfg, self.names, persist=True)
        for meta in (header(TID, parent_thread_id=OTHER), header(OTHER), header(TID, source="subagent")):
            self.path.write_bytes(meta + encode(started(), msg("user", "test"), *([USAGE] * 80)))
            ac.scan_once({}, self.cfg, self.names, persist=True)
        self.path.write_bytes(header(TID) + encode(started(), *([USAGE] * 80)) + b'{')
        ac.scan_once({}, self.cfg, self.names, persist=True)
        self.ui.assert_not_called()

    def test_ambiguous_title_or_duplicate_rollout_blocks_interruption(self):
        self.names[TID] = ("重名", 2)
        st = self.scan(USAGE)
        self.assertEqual(st["blocked_note"], "NAME-NOT-UNIQUE")
        self.names[TID] = ("唯一", 1)
        duplicate = self.sessions / "copy"
        duplicate.mkdir()
        shutil.copyfile(self.path, duplicate / self.path.name)
        st["next_try_at"] = 0
        self.scan()
        self.assertEqual(st["blocked_note"], "DUPLICATE-ROLLOUT")
        self.ui.assert_not_called()

    def test_renamed_target_is_not_resumed(self):
        self.scan(USAGE)
        self.scan(ABORT)
        self.names[TID] = ("更名", 1)
        self.assertEqual(self.scan(compacted(), failed=True)["last_failure"], "TITLE-CHANGED")
        self.assertEqual(self.actions, ["Stop", "Compact"])

    def test_stop_signal_or_failed_checkpoint_blocks_interruption(self):
        self.add(USAGE)
        with patch.object(ac, "save_states", return_value=False):
            _, failed = ac.scan_once({}, self.cfg, self.names, persist=True)
        self.assertTrue(failed)
        Path(ac.STOP_FILE).touch()
        ac.scan_once({}, self.cfg, self.names, persist=True)
        self.ui.assert_not_called()

    def test_disabled_old_and_invalid_configs(self):
        old = {k: v for k, v in panel.DEFAULTS.items() if k != "resume_after_compact"}
        old.update(thread=TID, threshold=65)
        with patch.object(panel, "SETTINGS", self.root / "panel_settings.json"):
            ac.write_json(str(panel.SETTINGS), old)
            values = panel.load_settings()
        self.assertTrue(values["resume_after_compact"])
        self.assertEqual(values["thread"], TID)
        self.assertEqual(values["threshold"], 65)
        for changes in ({"resume_after_compact": False}, {"count_only": True}):
            self.assertFalse(ac.parse_args(panel.options(dict(values, **changes))).resume_after_compact)
        with self.assertRaises(ValueError):
            panel.options(dict(values, resume_after_compact="false"))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ac.parse_args(["--resume-after-compact", "--once"])
