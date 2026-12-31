"""Incremental Codex rollout state transitions. No filesystem, transport or UI operations."""
import os
import re
import time
from datetime import datetime

import compact_policy as policy

LIMIT_MARK = "session_turn_limit_exceeded"
THREAD_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
THREAD_SUFFIX = re.compile(r"(" + THREAD_ID.pattern + r")\.jsonl$", re.IGNORECASE)
COMPACT_TRIGGERS = {"", "compact", "compaction"}
RESUME_TEXT = policy.RESUME_TEXT


def new_state(path):
    return {
        **policy.fields(), "state_version": 2, "fired_via": "", "fired_binding": "",
        "path": path, "thread_id": None, "parent_thread_id": None, "agent_path": None,
        "cwd": None, "model": None, "session_meta_seen": False, "busy": False, "turn_id": None,
        "source_subagent": False, "identity_conflict": False, "invalid_lines": 0,
        "offset": 0, "file_id": 0, "mtime_ns": 0, "last_event_ns": 0, "tail_hash": "", "snapshot_size": 0,
        "asst": 0, "resp": 0, "compacted": 0, "limit_hit": False,
        "limit_logged": False, "over_logged": False, "dry_logged": False,
        "cap_logged": False, "gave_up_logged": False, "no_effect_logged": False,
        "blocked_note": "", "blocked_log_at": 0.0, "disarmed": False,
        "pending_compact": False, "text_only": 0, "fired_text_only": 0, "text_only_at": 0.0,
        "phase": "armed", "fired_at": 0.0, "fired_compacted": 0, "fired_offset": 0, "aborted_compact": "",
        "attempts": 0, "next_try_at": 0.0, "last_failure": "",
        "turn_user": False, "turn_responses": 0, "turn_trigger": "", "switch_at": 0.0,
        "cdp_switched": False,
        "turn_tools": 0, "turn_tools_known": True,
        "workspace_recovered": False, "workspace_turn": "",
        "resume_stage": "", "resume_turn": "", "resume_at": 0.0, "resume_window": 0, "resume_title": "",
        "resume_confirmed": False, "stop_used": False, "menu_retried": False, "goal_pause": "",
    }


def file_thread_id(path):
    match = THREAD_SUFFIX.search(os.path.basename(path))
    return match.group(1).lower() if match else None


def clear_cycle(st):
    # 即使有人提前接手，当前压缩窗口已经发出的停止操作也不能再执行一次。
    # 确认压缩后，切回原会话只为完成上一次接续，不占用下一次达标时的切换机会。
    if (st["resume_stage"] in ("resuming", "sent") or st["receipt_pending"]) and st["compacted"] == st["resume_window"] + 1:
        st["cdp_switched"] = False
    if awaiting_receipt(st) and not st["verify_user_seen"] and not st["delivery_issue"]:
        st["delivery_issue"] = "NO-MATCH"
    st.update(resume_stage="", resume_turn="", resume_at=0.0, resume_window=0, resume_title="", goal_pause="",
              receipt_pending=False,
              aborted_compact="",
              next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)


def hold_cycle(st, reason):
    if st["resume_stage"] == "sent" and reason == "CYCLE-TIMEOUT":
        st["receipt_pending"] = True
    st.update(resume_stage="manual", last_failure=reason, blocked_note="", next_try_at=0.0, switch_at=0.0)


def awaiting_receipt(st):
    """A reserved send may have succeeded even when the caller never got its reply."""
    return st["resume_stage"] == "sent" or (
        st["resume_stage"] == "manual" and st["receipt_pending"] and st["resume_turn"] and st["resume_title"]
        and st["compacted"] == st["resume_window"] + 1 and not st["invalid_lines"] and not st["identity_conflict"])


def reset_window_wait(st):
    """换任务后清除界面等待。已发出的操作和崩溃保护保留自己的退避时间。"""
    if st["phase"] == "armed" and not st["resume_stage"]:
        st["switch_at"] = 0.0
        if st["blocked_note"]:
            st.update(next_try_at=0.0, blocked_note="")


def task_trigger(payload):
    attribution = payload.get("turn_attribution")
    trigger = attribution.get("turn_trigger") if isinstance(attribution, dict) else None
    return trigger if isinstance(trigger, str) else ""


def goal_notice(payload, status):
    meta = payload.get("internal_chat_message_metadata_passthrough")
    if not isinstance(meta, dict) or meta.get("content_item_kinds") != ["user.goal"]:
        return False
    expected = f'<codex_internal_context source="user_goal">\nUser set goal status: "{status}".\n</codex_internal_context>'
    return message_text(payload.get("content")) == expected


def harness_notice(st, p):
    """Ignore explicitly attributed Codex bookkeeping, never a look-alike user message."""
    meta = p.get("internal_chat_message_metadata_passthrough")
    if not isinstance(meta, dict) or not st["turn_id"] or meta.get("turn_id") != st["turn_id"]:
        return False
    kinds = meta.get("content_item_kinds")
    items = meta.get("content_item_metadata")
    if not isinstance(kinds, list) or not kinds or not isinstance(items, list) or len(kinds) != len(items):
        return False
    for kind, item in zip(kinds, items):
        provenance = item.get("provenance") if isinstance(item, dict) else None
        if not isinstance(provenance, dict) or provenance.get("hook"):
            return False
        if kind == "agents_md.instructions" and provenance.get("type") == "agents_md":
            continue
        if provenance.get("type") != "harness" or kind not in ("generic.turn_aborted", "environments.environment_context",
                                                                 "goal.internal_context", "additional_content.goal_objective"):
            return False
    return True


def observe_user(st, content):
    st["workspace_turn"] = ""
    # A goal notification can arrive after the operator cancelled compaction.
    # Only a new task, confirmed compaction or approved retry may release that hold.
    if st["resume_stage"] == "manual" and st["aborted_compact"] and not st["busy"]:
        return
    text = content.strip() if isinstance(content, str) else ""
    matched = policy.matches_resume(st, RESUME_TEXT, text)
    if (matched and st["verify_user_seen"] and policy.tracking(st)
            and (not st["verify_started"] or st["turn_id"] == st["verify_turn"])):
        return  # The same delivery may appear as both user_message and response_item.
    if st["verification"]:
        st.update(verification="", verify_reason="", verify_turn="", verify_started=False)
    if st["resume_stage"] == "confirming" and text.lower() == "/compact":
        return
    if awaiting_receipt(st) and matched and not st["goal_pause"]:
        if st["busy"] and st["verify_turn"] and st["verify_turn"] != st["turn_id"]:
            st["delivery_issue"] = "TURN-MISMATCH"
        else:
            policy.delivered(st)
    else:
        if awaiting_receipt(st):
            st["delivery_issue"] = "OTHER-INPUT"
        policy.note_user(st, text)
    if st["resume_stage"]:
        clear_cycle(st)


def observe_cycle(st, kind, payload):
    """只根据会话增量推进。自然结束、手动压缩和新任务都不能产生继续指令。"""
    stage = "sent" if awaiting_receipt(st) else st["resume_stage"]
    if kind == "compacted":
        if stage == "confirming" and st["compacted"] == st["resume_window"]:
            st["resume_stage"] = "resuming"
        else:
            clear_cycle(st)
        return
    if kind != "event_msg":
        return
    event, turn = payload.get("type"), payload.get("turn_id")
    if event == "thread_goal_updated":
        if stage == "manual" and st["aborted_compact"]:
            return
        goal = payload.get("goal")
        if (not isinstance(goal, dict) or payload.get("threadId") != st["thread_id"]
                or goal.get("threadId") != st["thread_id"]):
            clear_cycle(st)
        elif stage == "stopping" and st["goal_pause"] == "notice" and goal.get("status") == "paused":
            st["goal_pause"] = "paused"
            created = goal.get("createdAt")
            st["goal_created"] = created if type(created) is int and created > 0 else 0
        else:
            if (stage == "sent" and st["goal_pause"] == "paused" and goal.get("status") == "active"
                    and (not st["goal_created"] or goal.get("createdAt") == st["goal_created"])):
                policy.delivered(st)
            clear_cycle(st)
        return
    if event == "task_started":
        # 桌面端恢复任务时可能只有开始记录，没有用户消息。不能把它认作独立压缩。
        if stage == "confirming" and not st["busy"] and task_trigger(payload) in COMPACT_TRIGGERS:
            return
        if stage != "sent" or (st["verify_turn"] and st["verify_turn"] != turn) or st["busy"]:
            if stage == "sent":
                st["delivery_issue"] = "TURN-MISMATCH"
            clear_cycle(st)
        return
    if event not in ("turn_aborted", "task_complete"):
        return
    if turn and st["turn_id"] and turn != st["turn_id"]:
        return
    if stage == "stopping":
        if (event == "turn_aborted" and turn and turn == st["turn_id"] == st["resume_turn"]
                and payload.get("reason") in (None, "interrupted")):
            if st["goal_pause"] == "notice":
                hold_cycle(st, "NO-MATCH")
                return
            st.update(resume_stage="compacting", next_try_at=0.0, blocked_note="", last_failure="")
        else:
            clear_cycle(st)
    elif stage in ("confirming", "resuming") and (event == "turn_aborted" or payload.get("error")):
        hold_cycle(st, "NO-MATCH")
    elif stage == "sent":
        st["delivery_issue"] = "TURN-ENDED"
        clear_cycle(st)


def activity_ns(st):
    # Windows 正在写入的文件有时只更新长度。mtime 仍单独用于校验点击前的文件快照。
    return max(st["mtime_ns"], st["last_event_ns"])


def event_ns(value):
    if not isinstance(value, str) or len(value) > 40:
        return 0
    try:
        # Python 3.9 和 3.10 的 fromisoformat 要求使用显式时区偏移。
        iso = value[:-1] + "+00:00" if value.endswith("Z") else value
        date = datetime.fromisoformat(iso)
        if date.tzinfo is not None:
            stamp = date.timestamp()
            if 0 < stamp <= time.time() + 5:
                return int(stamp * 1e9)
    except (ValueError, OverflowError, OSError):
        pass
    return 0


def message_text(content):
    if isinstance(content, list):
        return "".join(x["text"] for x in content if isinstance(x, dict) and isinstance(x.get("text"), str))
    return content if isinstance(content, str) else ""


def apply(st, rec):
    """按写入顺序重放。只认第一条 session_meta，后续可能是父会话的副本。"""
    if not isinstance(rec, dict):
        return
    t = rec.get("type")
    p = rec.get("payload")
    if not isinstance(p, dict):
        return
    stamp = event_ns(rec.get("timestamp"))
    st["last_event_ns"] = max(st["last_event_ns"], stamp)
    if not isinstance(p.get("type", ""), str):
        st["invalid_lines"] += 1
        return
    if (t in ("event_msg", "response_item", "token_usage_record", "world_state") and st["thread_id"]
            and p.get("thread_id") and p["thread_id"] != st["thread_id"]):
        return
    if (t in ("event_msg", "response_item", "world_state") and p.get("type") not in ("task_started", "thread_goal_updated")
            and st["turn_id"] and p.get("turn_id") and p["turn_id"] != st["turn_id"]):
        return
    stage = st["resume_stage"]
    if stage:
        observe_cycle(st, t, p)
    if t == "session_meta" and not st["session_meta_seen"]:
        st["session_meta_seen"] = True
        st["thread_id"] = file_thread_id(st["path"])
        if isinstance(p.get("id"), str) and p["id"]:
            ident = p["id"].lower()
            if st["thread_id"] and st["thread_id"] != ident:
                st["identity_conflict"] = True
            elif THREAD_ID.fullmatch(ident):
                st["thread_id"] = ident
        for field in ("parent_thread_id", "agent_path", "cwd"):
            if isinstance(p.get(field), str):
                st[field] = p[field]
        policy.set_window(st, p.get("model_context_window"))
        # 较早的日志把派生关系放在 source.subagent.thread_spawn 内。
        source = p.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        st["source_subagent"] = subagent is not None or source == "subagent"
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if isinstance(spawn, dict) and not st["parent_thread_id"]:
            parent = spawn.get("parent_thread_id")
            if isinstance(parent, str):
                st["parent_thread_id"] = parent
    elif t == "world_state" and st["busy"]:
        policy.command_sessions(st, p, stamp)
    elif t == "turn_context":
        policy.set_model(st, p.get("model"))
        policy.set_window(st, p.get("model_context_window"))
    elif t == "token_usage_record":
        st["resp"] += 1
        if (st["busy"] and (not p.get("turn_id") or p["turn_id"] == st["turn_id"])
                and (not p.get("thread_id") or p["thread_id"] == st["thread_id"])):
            st["turn_responses"] += 1
            policy.progress(st, stamp)
        if not st["model"] and isinstance(p.get("model"), str):
            st["model"] = p["model"]
        policy.usage(st, p)
    elif t == "compacted":
        # 包括手动压缩。上一次窗口的冷却、失败和停用标记都在此结束。
        policy.clear_usage(st)
        st.update(turn_start_count=0, turn_responses=0, turn_messages=0, turn_limit=False,
                  alert_code="", alert_at=0.0, blocked_since=0.0, wait_since=0.0, skip_history=False,
                  workspace_signal="", workspace_ended_ns=0, fired_via="", fired_binding="")
        st.update(compacted=st["compacted"] + 1, asst=0, resp=0, limit_hit=False,
                  limit_logged=False, over_logged=False, dry_logged=False, pending_compact=False,
                  cap_logged=False, gave_up_logged=False, no_effect_logged=False, disarmed=False,
                  phase="armed", attempts=0, next_try_at=0.0, text_only_at=0.0, switch_at=0.0, resume_confirmed=False,
                  stop_used=False, menu_retried=False, workspace_recovered=False, workspace_turn="", cdp_switched=False,
                  turn_tools=st["turn_tools"] if st["busy"] else 0,
                  blocked_note="", blocked_log_at=0.0, last_failure="", text_only=0,
                  fired_at=0.0, fired_offset=0, fired_compacted=0, fired_text_only=0, aborted_compact="")
    elif t == "response_item" and p.get("type", "").endswith("_call"):
        before = st["tool_results"]
        policy.tool_call(st, p, stamp)
        policy.progress(st, stamp, result=st["tool_results"] > before, failed=policy.failed_result(p))
    elif t == "response_item" and p.get("type", "").endswith("_call_output"):
        success = policy.tool_output(st, p, stamp)
        policy.progress(st, stamp, result=success is True, failed=success is False)
    elif t == "response_item" and p.get("type") == "message":
        role = p.get("role")
        if role == "assistant":
            st["asst"] += 1
            if st["busy"]:
                st["turn_messages"] += 1
                policy.progress(st, stamp)
            policy.note_assistant(st, message_text(p.get("content")))
            st["workspace_turn"] = ""
        elif role == "user":
            if harness_notice(st, p):
                return
            # 停止目标时依次写入内部通知、目标状态和中断事件。
            if (stage == "stopping" and st["turn_id"] == st["resume_turn"] and not st["goal_pause"]
                    and goal_notice(p, "paused")):
                st["goal_pause"] = "notice"
                return
            if awaiting_receipt(st) and st["goal_pause"] == "paused" and goal_notice(p, "active"):
                return
            content = p.get("content")
            if isinstance(content, list):
                content = " ".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
            if isinstance(content, str) and content.strip().lower() == "/compact":
                st["pending_compact"] = True
            if st["busy"]:
                st["turn_user"] = True
            observe_user(st, content)
    elif t == "event_msg":
        pt = p.get("type")
        if pt == "task_started":
            turn = p.get("turn_id") if isinstance(p.get("turn_id"), str) else None
            if policy.tracking(st):
                if not turn or st["verify_started"] or (st["verify_turn"] and st["verify_turn"] != turn):
                    policy.review(st, "NO-MATCH")
                else:
                    st.update(verify_turn=turn, verify_started=True)
            elif st["verification"]:
                st.update(verification="", verify_reason="", verify_turn="")
            policy.start_turn(st)
            policy.set_window(st, p.get("model_context_window"))
            st.update(busy=True, turn_user=False, turn_responses=0, turn_trigger=task_trigger(p),
                      turn_tools=0, turn_tools_known=True, workspace_turn="")
            reset_window_wait(st)
            st["turn_id"] = turn
        elif pt == "token_count":
            policy.usage(st, p, event=True)
        elif pt == "agent_message" and st["busy"]:
            policy.note_assistant(st, message_text(p.get("message")))
            st["turn_messages"] = max(1, st["turn_messages"])
            policy.progress(st, stamp)
        elif pt in ("plan_update", "plan_updated"):
            policy.plan(st, p.get("plan"))
        elif pt in ("request_user_input", "exec_approval_request", "apply_patch_approval_request"):
            st["waiting_user"] = True
        elif pt in ("user_input_received", "approval_resolved"):
            st["waiting_user"] = False
        elif pt in ("task_complete", "turn_aborted"):
            # 迟到的上一轮完成通知不能让新一轮变为空闲。
            if st["turn_id"] and p.get("turn_id") and p["turn_id"] != st["turn_id"]:
                return
            # 用户取消了已启动的独立压缩。等待下一次任务或显式重试，避免再次抢回页面。
            if (pt == "turn_aborted" and p.get("reason") == "interrupted" and st["busy"]
                    and st["turn_id"] and p.get("turn_id") == st["turn_id"] and st["phase"] == "fired"
                    and stage in ("", "confirming") and st["turn_trigger"] in COMPACT_TRIGGERS
                    and not st["turn_user"] and not st["turn_tools"] and not st["pending_compact"]):
                st.update(aborted_compact=st["turn_id"], phase="armed")
                hold_cycle(st, "COMPACT-ABORTED")
            if st["busy"]:
                reset_window_wait(st)
            # 只为当前正常完成的回合留下候选。整批增量读完再判断，避免压缩已被接手的任务。
            st["workspace_turn"] = ""
            if isinstance(p.get("last_agent_message"), str) and p["last_agent_message"]:
                policy.note_assistant(st, p["last_agent_message"])
            if st["busy"] and st["turn_id"] == st["verify_turn"]:
                policy.finish_verification(st, pt == "turn_aborted" or bool(p.get("error")))
            if (pt == "task_complete" and st["busy"] and not stage and not p.get("error")
                    and not st["pending_compact"] and st["turn_tools_known"] and not st["turn_tools"]
                    and not st["last_tool_offset"] and not st["verification"] and not st["workspace_recovered"]
                    and st["workspace_signal"] and st["turn_id"] and p.get("turn_id") == st["turn_id"]):
                st.update(workspace_turn=st["turn_id"], workspace_ended_ns=stamp)
            st["last_turn_id"] = st["turn_id"] or ""
            st.update(busy=False, turn_user=False, turn_responses=0, turn_trigger="")
            st["turn_id"] = None
            if st["pending_compact"] and pt == "task_complete":
                st["text_only"] += 1
            st["pending_compact"] = False
            if LIMIT_MARK in str(p.get("error") or ""):
                st["limit_hit"] = True
        elif pt == "user_message":
            if st["busy"]:
                st["turn_user"] = True
            observe_user(st, p.get("message"))
        elif pt == "error":
            policy.note_error(st, p)
            if LIMIT_MARK in str(p):
                st.update(limit_hit=True, turn_limit=st["busy"])
        elif pt == "thread_settings_applied":
            settings = p.get("thread_settings")
            if isinstance(settings, dict) and isinstance(settings.get("model"), str) and settings["model"]:
                policy.set_model(st, settings["model"])
        elif st["busy"]:
            policy.tool_event(st, p, stamp)
