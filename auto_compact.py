#!/usr/bin/env python
"""监控 Codex 会话，在阈值处压缩，依据实际任务记录决定能否接续。"""
import argparse
import errno
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime
from pathlib import Path
from queue import Empty

import app_server
import cdp_compact
import compact_policy as policy
import monitor_health
import native_config
from codex_profile import (
    plain_instance_after,
    powershell,
    profile_for,
    running_instances,
    same_dir,
)

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
VERSION = "2.0.0"
CODEX_DIR = os.path.abspath(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))
PROFILE = profile_for(CODEX_DIR)
SESSIONS = os.path.join(CODEX_DIR, "sessions")
STATE_FILE = os.path.join(HERE, PROFILE.prefix + "state.json")
LOG_FILE = os.path.join(HERE, PROFILE.prefix + "auto_compact.log")
LOCK_FILE = os.path.join(HERE, PROFILE.prefix + "daemon.lock")
STOP_FILE = os.path.join(HERE, PROFILE.prefix + "daemon.stop")
UI_SCRIPT = os.path.join(HERE, "uia_compact.ps1")
LIMIT_MARK = "session_turn_limit_exceeded"
THREAD_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
THREAD_SUFFIX = re.compile(r"(" + THREAD_ID.pattern + r")\.jsonl$", re.IGNORECASE)
LOG_LIMIT = 2 * 1024 * 1024
TRIGGERS = ("auto", "native", "cdp", "ui", "none")
BLOCKED = {
    "NATIVE-UNAVAILABLE", "NATIVE-NOT-LOADED", "NATIVE-WAITING", "NATIVE-STALE", "NATIVE-INCOMPATIBLE",
    "NO-GOAL-BUTTON",
    "NO-WINDOW", "MINIMIZED", "NO-DOCUMENT", "HOME-SCREEN", "NOT-ON-SCREEN", "NO-COMPOSER",
    "COMPOSER-BUSY", "TURN-RUNNING", "NO-NAME", "NAME-NOT-UNIQUE", "NO-FOREGROUND", "NO-FOCUS",
    "NO-SEND-BUTTON", "SEND-UNKNOWN", "AMBIGUOUS", "SESSION-CHANGED", "STOP-REQUESTED", "USER-ACTIVE",
    "DUPLICATE-ROLLOUT", "ID-MISMATCH", "STATE-UNAVAILABLE", "TURN-NOT-RUNNING", "NO-STOP-BUTTON",
    "OPENING-THREAD", "OPEN-FAILED", "SWITCH-DRAFT", "SWITCH-UNAVAILABLE", "CDP-UNAVAILABLE",
    "CDP-NO-TARGET", "CDP-SWITCH-WAIT", "CDP-IDENTITY",
}

# CLI、控制面板和日志共用同一组可操作的提示。
HINTS = {
    "SLOW-COMPACT": "压缩已等待超过 5 分钟，正在持续核对原请求，不会重发继续指令",
    "NATIVE-UNAVAILABLE": "本机控制服务不可用，请检查 Codex 和当前账号",
    "NATIVE-NOT-LOADED": "控制服务未托管此会话，等待原客户端加载",
    "NATIVE-INCOMPATIBLE": "原生协议或账号未通过核对，请运行 --doctor",
    "NATIVE-INSTANCE-CHANGED": "托管实例或会话已变化，请核对原任务",
    "NATIVE-REJECTED": "原生请求被拒绝，请检查会话状态和客户端版本",
    "NATIVE-WAITING": "原生服务报告任务正在等待审批或用户输入",
    "NATIVE-STALE": "服务端最新回合与日志不一致，等待同步",
    "TOOL-PENDING": "工具仍有未配对的调用或执行事件，等待结果",
    "TOOL-UNKNOWN": "无法确定工具或后台进程已完成，等待回合结束",
    "TOOL-GRACE": "工具刚返回，等待执行记录稳定",
    "TURN-NEW": "新任务或用户补充要求后尚无足够响应，暂不中断",
    "USER-WAIT": "正在等待用户输入或审批，暂不中断",
    "NO-PROGRESS": "接续后缺少可验证的执行结果，请检查原任务",
    "CLAIM-ONLY": "仅观察到完成声明，未核实执行结果",
    "PLAN-INCOMPLETE": "原计划仍有未确认的步骤，请逐项检查",
    "REPEATED-TOOL": "发现与压缩前相同的工具请求，请核对是否重复执行",
    "TOOL-UNVERIFIED": "接续后的工具结果缺失或失败，请检查实际状态",
    "RESUME-ABORTED": "接续任务已中断或失败，请检查原任务",
    "PROGRESS-TIMEOUT": "接续后长时间没有新执行证据，已停止自动操作",
    "COMPACT-TIMEOUT": "压缩请求已受理但未确认，已暂停，避免重复提交",
    "SESSION-ERROR": "本会话解析或执行异常，已单独隔离",
    "COMPACT-ABORTED": "已收到压缩中断记录，计数保留",
    "NO-GOAL-BUTTON": "请在原会话检查已暂停目标的恢复按钮",
    "CDP-NO-TARGET": "侧栏未找到安全的会话入口，请展开项目或手动打开目标会话。不会刷新窗口",
    "CDP-SWITCH-WAIT": "已尝试切换一次，请手动打开目标会话。只复核，不再自动切换或刷新",
    "CDP-IDENTITY": "暂时无法核对当前输入框所属的会话，等待页面就绪或手动打开目标会话",
    "CDP-UNAVAILABLE": "请用后台模式启动当前账号的 Codex，等主窗口加载完成后按 F5",
    "CDP-INSTANCE-CHANGED": "上次接续使用的后台连接已变更，请检查原会话",
    "NO-WINDOW": "请打开 Codex 桌面端", "MINIMIZED": "请还原 Codex 窗口",
    "NO-DOCUMENT": "等会话界面加载完成", "HOME-SCREEN": "请打开目标会话",
    "NOT-ON-SCREEN": "请打开目标会话", "NO-COMPOSER": "等待输入框可用",
    "COMPOSER-BUSY": "保留了草稿或附件，等待输入框清空", "TURN-RUNNING": "等待任务结束",
    "NO-NAME": "请设置简短的唯一标题，或用后台模式启动 Codex 按 ID 匹配",
    "NAME-NOT-UNIQUE": "请给会话换一个唯一标题，或用后台模式启动 Codex 按 ID 匹配",
    "NO-FOREGROUND": "请将此会话切到前台", "NO-FOCUS": "请检查输入框是否可见",
    "NO-SEND-BUTTON": "暂未找到发送按钮", "SEND-UNKNOWN": "无法确认发送按钮状态",
    "AMBIGUOUS": "请只保留一个显示此会话的窗口", "SESSION-CHANGED": "会话内容已变化，稍后复查",
    "STOP-REQUESTED": "正在停止", "USER-ACTIVE": "等待键鼠空闲",
    "DUPLICATE-ROLLOUT": "同一会话有多份记录，已跳过", "ID-MISMATCH": "记录与会话 ID 不符，已跳过",
    "STATE-UNAVAILABLE": "会话数据库暂时不可读", "NO-MENU": "未找到压缩菜单，请检查桌面端版本",
    "CLEAR-FAILED": "请检查输入框中是否有残留的命令或继续指令", "ROW-NO-EFFECT": "压缩菜单未确认响应",
    "ROW-STILL-OPEN": "压缩菜单仍然打开，先等会话记录更新",
    "TYPE-FAILED": "输入压缩命令失败，请检查输入框", "SET-FAILED": "输入框未接受指令，请检查草稿",
    "INTERRUPTED": "上次操作被中断，暂缓再次触发", "SAVE-FAILED": "无法保存进度，已跳过本次操作",
    "SCRIPT-TIMEOUT": "界面检查超时，请检查输入框", "SCRIPT-ERROR": "界面检查失败，请查看日志",
    "TURN-NOT-RUNNING": "任务已结束，等待压缩", "NO-STOP-BUTTON": "未找到当前任务的停止按钮",
    "TITLE-CHANGED": "会话标题变更，已暂停自动操作", "ACTION-UNCERTAIN": "未确认上次操作，请检查会话",
    "CYCLE-TIMEOUT": "等待操作确认超时，请检查会话", "NO-TURN-ID": "未读到任务标识，等待正常结束",
    "INVALID-RECORD": "记录不完整，已暂停自动中断", "NO-MATCH": "无法核对原任务，请手动检查会话",
    "OPENING-THREAD": "正在打开目标会话，下一轮会重新核对会话和任务",
    "OPEN-FAILED": "无法切到目标会话，请在 Codex 里打开它",
    "SWITCH-DRAFT": "当前窗口有未发送的内容，已暂缓切换",
    "SWITCH-UNAVAILABLE": "未找到支持会话链接的 Codex 桌面端，请手动打开目标会话",
}
BLOCKED_LABELS = {
    "NATIVE-UNAVAILABLE": "原生连接不可用", "NATIVE-NOT-LOADED": "原服务未加载",
    "NATIVE-WAITING": "等待用户操作", "NATIVE-STALE": "等待原生同步", "NATIVE-INCOMPATIBLE": "原生校验失败",
    "TOOL-PENDING": "等待工具返回", "TOOL-UNKNOWN": "等待工具结束", "TOOL-GRACE": "工具刚返回",
    "USER-WAIT": "等待用户操作", "TURN-NEW": "保护新任务",
    "NO-GOAL-BUTTON": "等待恢复目标",
    "CDP-UNAVAILABLE": "后台直连不可用", "CDP-IDENTITY": "核对会话中",
    "CDP-NO-TARGET": "请打开会话", "CDP-SWITCH-WAIT": "等待手动打开",
    "NO-WINDOW": "请打开 Codex", "MINIMIZED": "窗口已最小化", "NO-DOCUMENT": "页面加载中",
    "HOME-SCREEN": "未打开会话", "NOT-ON-SCREEN": "会话在后台", "NO-FOREGROUND": "窗口在后台",
    "COMPOSER-BUSY": "有草稿或附件", "USER-ACTIVE": "等待键鼠空闲", "SESSION-CHANGED": "重新核对中",
    "OPENING-THREAD": "正在切换会话", "SWITCH-DRAFT": "切换前有草稿", "OPEN-FAILED": "切换未成功",
    "SWITCH-UNAVAILABLE": "请打开会话", "NO-FOCUS": "输入框未聚焦", "TURN-RUNNING": "等待任务结束",
    "SEND-UNKNOWN": "按钮未识别", "NO-STOP-BUTTON": "未找到停止键", "AMBIGUOUS": "多个匹配窗口",
    "NO-NAME": "标题不可用", "NAME-NOT-UNIQUE": "标题重复", "DUPLICATE-ROLLOUT": "记录重复",
    "STATE-UNAVAILABLE": "等待数据库", "TURN-NOT-RUNNING": "核对结束记录", "NO-COMPOSER": "等待输入框",
    "NO-SEND-BUTTON": "未找到发送键", "STOP-REQUESTED": "正在停止", "ID-MISMATCH": "标识不符",
    "ROW-STILL-OPEN": "核对压缩结果", "ROW-NO-EFFECT": "核对压缩结果", "NO-MENU": "等待压缩菜单",
}
SWITCH_COOLDOWN = 30
SWITCH_GRACE = 6
MENU_RECHECK = 10
WINDOW_WAIT = {"NOT-ON-SCREEN", "MINIMIZED", "HOME-SCREEN", "NO-FOREGROUND", "NO-DOCUMENT"}
# 目标任务和应用创建的任务可以直接开始，没有新的输入框消息。
# 未知来源不能作为主动停止的依据，压缩期间也应让位给新任务。
USER_TRIGGERS = {"composer", "resume_interrupted_task", "goal", "app_tool_create_thread", "app_tool_send_message"}
COMPACT_TRIGGERS = {"", "compact", "compaction"}
RESUME_TEXT = cdp_compact.RESUME_TEXT
CYCLE_STAGES = {"stopping", "compacting", "confirming", "resuming", "sent", "manual"}
CYCLE_TIMEOUT = 900


def say(message):
    if sys.stdout is not None:
        try:
            print(message, flush=True)
        except UnicodeEncodeError:
            print(message.encode(sys.stdout.encoding, "backslashreplace").decode(sys.stdout.encoding), flush=True)
        except OSError:
            pass


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) >= LOG_LIMIT:
            try:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            except OSError:
                pass  # 日志正被查看，先继续写，下一次再轮换。
        with open(LOG_FILE, "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(line + "\n")
    except OSError as exc:
        say(f"WARN cannot write log: {exc}")
    say(line)


def new_state(path):
    return {
        **policy.fields(), "state_version": 2, "fired_via": "",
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
    if st["resume_stage"] in ("resuming", "sent") and st["compacted"] == st["resume_window"] + 1:
        st["cdp_switched"] = False
    st.update(resume_stage="", resume_turn="", resume_at=0.0, resume_window=0, resume_title="", goal_pause="",
              aborted_compact="",
              next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)


def hold_cycle(st, reason):
    st.update(resume_stage="manual", last_failure=reason, blocked_note="", next_try_at=0.0, switch_at=0.0)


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
    matched = text == policy.resume_message(st, RESUME_TEXT)
    if policy.verifying(st) and matched and not st["resume_confirmed"]:
        return  # The same delivery may appear as both user_message and response_item.
    if st["verification"]:
        st.update(verification="", verify_reason="", verify_turn="", verify_started=False)
    if st["resume_stage"] == "confirming" and text.lower() == "/compact":
        return
    if st["resume_stage"] == "sent" and matched and not st["goal_pause"]:
        if st["busy"] and st["verify_turn"] and st["verify_turn"] != st["turn_id"]:
            policy.review(st, "NO-MATCH")
        else:
            policy.delivered(st)
    else:
        policy.note_user(st, text)
    if st["resume_stage"]:
        clear_cycle(st)


def observe_cycle(st, kind, payload):
    """只根据会话增量推进。自然结束、手动压缩和新任务都不能产生继续指令。"""
    stage = st["resume_stage"]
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
            if stage == "sent" and st["goal_pause"] == "paused" and goal.get("status") == "active":
                policy.delivered(st)
            clear_cycle(st)
        return
    if event == "task_started":
        # 桌面端恢复任务时可能只有开始记录，没有用户消息。不能把它认作独立压缩。
        if stage == "confirming" and not st["busy"] and task_trigger(payload) in COMPACT_TRIGGERS:
            return
        if stage != "sent" or (st["verify_turn"] and st["verify_turn"] != turn) or st["busy"]:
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
    if (t == "event_msg" and p.get("type") not in ("task_started", "thread_goal_updated")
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
                  workspace_signal="", workspace_ended_ns=0, fired_via="")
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
        policy.progress(st, stamp, result=st["tool_results"] > before)
    elif t == "response_item" and p.get("type", "").endswith("_call_output"):
        success = policy.tool_output(st, p, stamp)
        policy.progress(st, stamp, result=success, failed=not success)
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
            if stage == "sent" and st["goal_pause"] == "paused" and goal_notice(p, "active"):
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
            if policy.verifying(st):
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


def tail_hash(stream, offset):
    """校验旧读取位置前的少量字节，识别原地截断后又长大的日志。"""
    length = min(offset, 256)
    stream.seek(offset - length)
    return hashlib.blake2s(stream.read(length), digest_size=16).hexdigest()


def read_records(work, stream, end, stopping=None):
    """只读到指定字节位置，缓存升级和正常增量读取共用相同的回放边界。"""
    stream.seek(work["offset"])
    last_check = work["offset"]
    while work["offset"] < end:
        if stopping is not None and work["offset"] - last_check >= 1024 * 1024:
            if stopping():
                return False
            last_check = work["offset"]
        raw = stream.readline(end - work["offset"])
        if not raw.endswith(b"\n"):
            break
        try:
            rec = json.loads(raw)
        except (ValueError, RecursionError):
            # 单条损坏记录不能卡住其后的 task_complete 和 compacted。
            work["invalid_lines"] += 1
            rec = None
        apply(work, rec)
        work["offset"] += len(raw)
    return True


def advance(st, stopping=None):
    """以一次文件快照为界。读完整轮再提交，异常时不留下半更新的游标。"""
    path = st["path"]
    stat = os.stat(path)
    if (st["file_id"] == stat.st_ino and st["mtime_ns"] == stat.st_mtime_ns
            and st["snapshot_size"] == stat.st_size and st["tail_hash"]):
        return False
    work = st.copy()
    with open(path, "rb") as stream:
        stat = os.fstat(stream.fileno())
        offset = st["offset"]
        changed = (stat.st_size < offset or (st["file_id"] and st["file_id"] != stat.st_ino)
                   or (st["tail_hash"] and tail_hash(stream, offset) != st["tail_hash"]))
        replay = not changed and stat.st_size == offset and st["mtime_ns"] and stat.st_mtime_ns != st["mtime_ns"]
        if changed or replay:
            work = new_state(path)
            offset = 0
        if not read_records(work, stream, stat.st_size, stopping):
            return False
        work["tail_hash"] = tail_hash(stream, work["offset"])
        work["file_id"] = stat.st_ino
        work["mtime_ns"] = stat.st_mtime_ns
        work["snapshot_size"] = stat.st_size
    if replay and all(work[k] == st[k] for k in (
            "thread_id", "parent_thread_id", "agent_path", "source_subagent", "identity_conflict", "model", "cwd",
            "compacted", "asst", "resp", "text_only", "busy", "turn_id", "limit_hit", "invalid_lines", "pending_compact")):
        # 复制工具或云同步可能只刷新时间戳，不应解除暂停、清空退避或重复点击。
        st["mtime_ns"] = work["mtime_ns"]
        st["last_event_ns"] = work["last_event_ns"]
        st["snapshot_size"] = work["snapshot_size"]
        return False
    st.update(work)
    return work["offset"] != offset


def valid_field(value, default):
    if default is None:
        return value is None or isinstance(value, str)
    if isinstance(default, float):
        return type(value) in (int, float) and 0 <= value < 1e15
    if type(default) is int:
        return type(value) is int and 0 <= value < 2**128
    return isinstance(value, type(default))


def restore_aborted_compact(st):
    """旧版把中断的独立压缩保留在 fired。只读取上次点击到缓存游标的增量。"""
    if (st["phase"] != "fired" or st["resume_stage"] or st["busy"] or st["invalid_lines"]
            or not 0 < st["fired_offset"] < st["offset"] or not st["tail_hash"]):
        return
    replay = new_state(st["path"])
    replay.update(offset=st["fired_offset"], phase="fired")
    try:
        with open(st["path"], "rb") as stream:
            if st["offset"] > os.fstat(stream.fileno()).st_size or tail_hash(stream, st["offset"]) != st["tail_hash"]:
                return
            read_records(replay, stream, st["offset"])
    except OSError:
        return
    if replay["aborted_compact"] and not replay["invalid_lines"] and replay["offset"] == st["offset"]:
        st.update(aborted_compact=replay["aborted_compact"], phase="armed")
        hold_cycle(st, "COMPACT-ABORTED")


def load_states(migration=None):
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if migration is not None and any(isinstance(v, dict) and ("last_asst_text" in v or v.get("state_version") != 2)
                                     for v in raw.values()):
        migration.append(True)
    out = {}
    for path, saved in raw.items():
        if not isinstance(saved, dict) or not path or "\x00" in path:
            continue
        # 旧版路径混用了 / 和 \，必须与扫描结果的键一致，才能复用暂停和等待状态。
        try:
            path = os.path.abspath(path)
            if os.path.normcase(os.path.commonpath([SESSIONS, path])) != os.path.normcase(SESSIONS):
                continue
            if not os.path.isfile(path):
                continue
        except (OSError, ValueError):
            continue
        st = new_state(path)
        if any(not valid_field(saved.get(k, default), default) for k, default in st.items()):
            continue
        if not policy.valid_cache(saved):
            continue
        if saved.get("phase", "armed") not in ("armed", "fired"):
            continue
        if saved.get("resume_stage") and saved["resume_stage"] not in CYCLE_STAGES:
            continue
        if saved.get("offset") and (not saved.get("thread_id") or "asst" not in saved or "resp" not in saved):
            continue
        if saved.get("snapshot_size", saved.get("offset", 0)) < saved.get("offset", 0):
            continue
        if saved.get("tail_hash") and not re.fullmatch(r"[0-9a-f]{32}", saved["tail_hash"]):
            continue
        if file_thread_id(path) and saved.get("thread_id") != file_thread_id(path):
            continue
        st.update({k: saved[k] for k in st if k in saved and k != "path"})
        if "aborted_compact" not in saved:
            restore_aborted_compact(st)
        if saved.get("cdp_switch_port"):
            st["cdp_switched"] = True  # 旧版已点击过侧栏，升级后也不能重试。
        # 旧缓存可能保留已确认接续的回切标记。只修复新窗口尚无计数或待办的确定情形。
        if (st["resume_confirmed"] and st["compacted"] and not st["resume_stage"] and not turn_count(st)
                and not st["limit_hit"] and not st["switch_at"] and not st["blocked_note"] and not st["last_failure"]):
            st["cdp_switched"] = False
        if "stop_used" not in saved and st["resume_turn"] and st["resume_window"] == st["compacted"]:
            # 旧版已中断或结果待核对，升级后也只允许在下一次真实压缩后再次中断。
            st["stop_used"] = True
        if saved.get("state_version") != 2 or (st["busy"] and any(k not in saved for k in (
                "turn_trigger", "last_event_ns", "turn_tools", "pending_calls", "turn_messages"))):
            # Reconstruct evidence only through the saved cursor. Never consume a later abort or confirmation.
            replay = new_state(path)
            st["turn_tools_known"] = False
            st["state_version"] = 1
            try:
                with open(path, "rb") as stream:
                    read_records(replay, stream, min(st["offset"], os.fstat(stream.fileno()).st_size))
                    replay["tail_hash"] = tail_hash(stream, replay["offset"])
            except (OSError, ValueError, TypeError, RecursionError):
                pass
            else:
                if (replay["busy"] == st["busy"] and replay["turn_id"] == st["turn_id"]
                        and replay["offset"] == st["offset"]
                        and (not st["tail_hash"] or replay["tail_hash"] == st["tail_hash"])
                        and replay["thread_id"] == st["thread_id"] and not replay["identity_conflict"]):
                    for key in ("turn_trigger", "turn_user", "turn_responses", "last_event_ns", "turn_tools",
                                "last_turn_id", "turn_start_count", "turn_messages", "turn_token_events",
                                "context_window", "context_tokens", "token_source", "usage_tag", "token_gap",
                                "pending_calls", "pending_events", "tool_uncertain", "last_tool_ns", "last_tool_offset",
                                "tool_results", "tool_history", "plan_todo", "plan_done", "plan_total", "request_marks",
                                "waiting_user", "workspace_signal", "last_claim"):
                        st[key] = replay[key]
                    st["turn_tools_known"] = not replay["invalid_lines"]
                    st["state_version"] = 2
            st["workspace_turn"] = ""
        if "snapshot_size" not in saved:
            st["snapshot_size"] = st["offset"]
            # 旧版本跨压缩窗口累计普通回复，不能因为升级而暂停已恢复的会话。
            if st["phase"] == "armed":
                st["fired_text_only"] = st["text_only"]
        out[path] = st
    return out


def write_json(path, data):
    """在同目录创建独立临时文件。替换失败时保留原件，清理临时文件。"""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=os.path.dirname(path),
                                         prefix=os.path.basename(path) + ".", suffix=".tmp", delete=False) as f:
            tmp = f.name
            json.dump(data, f, ensure_ascii=True, indent=1, allow_nan=False)
        os.replace(tmp, path)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass


def save_states(states):
    try:
        # Never re-serialize legacy excerpts, unknown plugin data, or in-memory debug fields.
        allowed = set(new_state("")) | {"cdp_switch_port"}
        write_json(STATE_FILE, {path: {k: v for k, v in row.items() if k in allowed}
                               for path, row in states.items()})
        return True
    except (OSError, ValueError) as exc:
        log(f"WARN cannot save state: {exc}")
        return False


def recent_rollouts(root, cutoff, wanted, on_error, stopping=None):
    """优先按目录项的修改时间过滤，避免为所有历史日志逐个打开文件。"""
    pending = [root]
    while pending:
        if stopping and stopping():
            return
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if os.name == "nt" and entry.stat(follow_symlinks=False).st_file_attributes & 0x400:
                                continue  # 跳过目录联接，避免循环扫描。
                            pending.append(entry.path)
                        elif (entry.name.lower().endswith(".jsonl")
                              and (not wanted or file_thread_id(entry.name) in wanted)
                              and entry.is_file(follow_symlinks=False)
                              and entry.stat(follow_symlinks=False).st_mtime >= cutoff):
                            yield entry.path
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        on_error(exc)
        except OSError as exc:
            on_error(exc)


def discover(states, cfg, on_error=None, stopping=None):
    """每轮按文件修改时间和完整 ID 筛选，包括已有缓存的会话。"""
    cutoff = time.time() - cfg.lookback_hours * 3600.0
    wanted = {t.lower() for t in cfg.threads}
    active = {}
    for path in recent_rollouts(SESSIONS, cutoff, wanted, on_error or say, stopping):
        if path not in states:
            states[path] = new_state(path)
        active[path] = states[path]
    if (stopping and stopping()) or not os.path.isdir(SESSIONS):
        return active
    for path, st in list(states.items()):
        if path in active:
            continue
        # 旧会话恢复时可从头计数，但等待确认和暂停状态需要保留。
        try:
            expired = os.path.getmtime(path) < cutoff
        except FileNotFoundError:
            del states[path]
            continue
        except OSError:
            continue
        if (expired and st["phase"] == "armed" and not st["disarmed"] and not st["pending_compact"]
                and not st["resume_stage"] and not st["stop_used"] and not st["workspace_recovered"]):
            del states[path]
    return active


def display_names():
    """按数字版本选择状态库。仅用未归档且显示名唯一的会话匹配窗口。"""
    databases = []
    for db in Path(CODEX_DIR).glob("state_*.sqlite"):
        version = db.stem[6:]
        if version.isdecimal() and len(version) <= 10:
            databases.append((int(version), db))
    # 升级期间若新库暂时不可用，旧库的标题可能已过期，不能用来匹配窗口。
    if databases:
        _, db = max(databases)
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
                columns = {row[1] for row in con.execute("pragma table_info(threads)")}
                query = "select id, name, title from threads" if "name" in columns else "select id, null, title from threads"
                if "archived" in columns:
                    query += " where archived = 0"
                rows = con.execute(query).fetchall()
        except (sqlite3.Error, OSError):
            return {}
        names = {}
        for tid, name, title in rows:
            if not isinstance(tid, str):
                continue
            disp = name.strip() if isinstance(name, str) else ""
            if not disp and isinstance(title, str):
                disp = title.strip()
            if disp and len(disp) <= 512 and disp.isprintable():
                names[tid.lower()] = disp
        counts = Counter(n.casefold() for n in names.values() if n)
        return {tid: (name, counts[name.casefold()]) for tid, name in names.items()}
    return {}


def run_ui(params, *, plain=None):
    # 标题在两个账号中可能完全相同。UIA 只检查该数据目录的进程，禁止跨实例的全局 URI 跳转。
    try:
        instances = running_instances()
        pids = [pid for pid, path in instances.items() if same_dir(path, PROFILE.web_dir)]
    except (OSError, ValueError, subprocess.SubprocessError):
        return "CDP-UNAVAILABLE", ""
    if len(pids) != 1:
        return ("AMBIGUOUS" if pids else "NO-WINDOW"), ""
    if plain and (pids[0] != plain[1] or handshake_key(cdp_compact.discover(PROFILE.web_dir)) != plain[0]):
        return "SESSION-CHANGED", ""
    if "-SwitchThread" in params and (PROFILE.kind != "main" or len(instances) != 1):
        # A bare thread ID cannot identify a sidebar button. Only ui_action's
        # unique, exact display name can authorize profile-local navigation.
        if PROFILE.kind == "main" and "-ExpectNameEsc" in params:
            params = [*params, "-SidebarOnly"]
        else:
            idx = params.index("-SwitchThread")
            params = [*params[:idx], "-ActivateVisible", *params[idx+2:]]
    cmd = [powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", UI_SCRIPT, "-StopFile", STOP_FILE, "-BrowserProcessId", str(pids[0]), *params]
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return "SCRIPT-TIMEOUT", ""
    except OSError as exc:
        return f"SCRIPT-ERROR {exc}", ""
    lines = result.stdout.rstrip("\r\n").splitlines()
    if result.returncode or len(lines) != 1 or " doc=" not in lines[0]:
        return "SCRIPT-ERROR " + " ".join(result.stderr.split())[:160], ""
    code, _, doc = lines[0].partition(" doc=")
    try:
        return code, json.loads('"' + doc + '"')
    except ValueError:
        return "SCRIPT-ERROR invalid result", ""


_refused_endpoint = None
_refused_until = 0.0
_plain_check = None


def handshake_key(endpoint):
    if not endpoint or PROFILE.web_dir is None:
        return None
    try:
        path = PROFILE.web_dir / cdp_compact.DISCOVERY_FILE
        return path, endpoint, path.stat().st_mtime_ns
    except OSError:
        return None


def plain_after_restart(endpoint):
    """Only an older, refused handshake and a newer ordinary browser prove a restart.

    Cache the costly process probe for this particular file. run_ui still rechecks
    the profile's unique PID and handshake immediately before every action.
    """
    global _plain_check
    key = handshake_key(endpoint)
    if not key or os.name != "nt" or PROFILE.kind != "main":
        return None
    if _plain_check and key == _plain_check[0] and time.monotonic() < _plain_check[2]:
        return _plain_check[1]
    pid = plain_instance_after(PROFILE.web_dir, key[2])
    result = None
    if pid and cdp_compact.refused(endpoint) and handshake_key(cdp_compact.discover(PROFILE.web_dir)) == key:
        result = (key, pid)
    _plain_check = (key, result, time.monotonic() + 30)
    return result


def recover_unstarted_idle(st, cfg):
    """Retire a prior browser's idle selection only if no turn ever started.

    A missing response, stale port or elapsed timeout alone proves nothing. Require
    a later ordinary instance, an unchanged cursor and an independent file replay.
    Never release a stop/resume handoff, failed checkpoint or uncertain action.
    """
    plain = getattr(cfg, "plain", None)
    if (not plain or not auto_switch(cfg) or st["phase"] != "fired" or not st["cdp_switched"]
            or st["fired_via"] not in ("", "cdp") or not st["no_effect_logged"] or not st["attempts"]
            or st["last_failure"] or st["busy"] or st["turn_id"] or st["pending_compact"] or st["text_only"]
            or st["resume_stage"] or st["resume_title"] or st["resume_turn"] or st["stop_used"]
            or st["aborted_compact"] or st["workspace_recovered"] or st["verification"] or st["disarmed"]
            or not st["last_turn_id"] or not st["tail_hash"] or not st["session_meta_seen"] or st["invalid_lines"]
            or st["fired_offset"] != st["offset"] or st["fired_compacted"] != st["compacted"]
            or not 0 < st["fired_at"] <= time.time() - max(CYCLE_TIMEOUT, cfg.retry_after)
            or not is_idle(st, cfg)):
        return
    if plain_instance_after(PROFILE.web_dir, int(st["fired_at"] * 1e9)) != plain[1]:
        return
    replay = new_state(st["path"])
    try:
        advance(replay)
    except (OSError, ValueError, TypeError, RecursionError):
        return
    if (any(replay[k] != st[k] for k in ("thread_id", "file_id", "offset", "tail_hash", "last_turn_id", "busy",
                                         "resp", "asst", "compacted", "invalid_lines", "pending_compact", "text_only"))
            or replay["resume_stage"] or replay["identity_conflict"] or is_subagent(replay)
            or policy.tool_guard(replay, cfg) or not snapshot_current(st)):
        return
    st.update(phase="armed", cdp_switched=False, fired_via="", fired_at=0.0, no_effect_logged=False,
              switch_at=0.0, blocked_note="")
    log(f"IDLE-RECHECK thread={st['thread_id']} 已核实旧实例退出且未启动压缩，重新检查空闲会话")


def verified_disconnect(cfg, ready):
    """Enable a foreground-only compatibility check after a positively refused CDP connection."""
    global _refused_endpoint, _refused_until
    if (os.name != "nt" or cfg.trigger != "auto" or cfg.dry_run or cfg.once or PROFILE.kind != "main"
            or not ready or any(st["cdp_switched"] or st["resume_title"].startswith(("cdp:", "native:"))
                                or st["phase"] != "armed" for st in ready)):
        return False
    endpoint = cdp_compact.discover(PROFILE.web_dir)
    if not endpoint:
        return False
    if _refused_endpoint == endpoint and time.monotonic() < _refused_until:
        return True
    if (not any(st["blocked_note"] == "CDP-UNAVAILABLE" for st in ready)
            or not cdp_compact.refused(endpoint) or cdp_compact.discover(PROFILE.web_dir) != endpoint):
        return False
    _refused_endpoint, _refused_until = endpoint, time.monotonic() + 30
    return True


def channel_config(cfg):
    """每轮固定一次握手。已选择直连时，即使失联也不在其他窗口重复操作。"""
    if cfg.trigger not in ("auto", "cdp") or cfg.dry_run or hasattr(cfg, "endpoint"):
        return cfg
    if os.name != "nt" and cfg.trigger == "auto" and PROFILE.web_dir is None:
        return argparse.Namespace(**{**vars(cfg), "trigger": "native"})
    endpoint = cdp_compact.discover(PROFILE.web_dir)
    if cfg.trigger == "auto" and not cfg.once and endpoint:
        plain = plain_after_restart(endpoint)
        if plain:
            return argparse.Namespace(**{**vars(cfg), "trigger": "ui", "endpoint": None, "plain": plain})
    fallback = (cfg.trigger == "auto" and PROFILE.kind == "main" and PROFILE.web_dir is not None
                and endpoint is None and not cdp_compact.discovery_present(PROFILE.web_dir))
    return argparse.Namespace(**{**vars(cfg), "trigger": "ui" if fallback else "cdp", "endpoint": endpoint})


def channel_status(cfg):
    """供状态和面板使用。在工作线程中探测一次，整张表共用同一结果。"""
    resolved = channel_config(cfg)
    if cfg.dry_run or cfg.trigger == "none":
        return resolved, "仅计数 · 不操作 Codex"
    label = PROFILE.label
    if cfg.trigger in ("native", "auto"):
        loaded = app_server.probe(CODEX_DIR)
        if resolved.trigger == "native" or loaded:
            resolved = argparse.Namespace(**{**vars(resolved), "native_loaded": loaded})
            if loaded is None:
                return resolved, f"{label} · 原生服务未连接 · 等待本机控制套接字"
            suffix = " · 其余使用桌面通道" if resolved.trigger != "native" else " · 无需调试端口"
            return resolved, f"{label} · 原生服务已就绪 · 托管 {len(loaded)} 个会话{suffix}"
    if PROFILE.web_dir is None:
        return resolved, f"{label} · 无法确定桌面数据目录，请检查 CODEX_HOME 和账号环境"
    if resolved.trigger == "ui":
        if getattr(resolved, "plain", None):
            return resolved, f"{label} · 兼容模式 · 检测到普通启动，已忽略旧端口。请保持窗口可见"
        if cfg.trigger == "ui":
            return resolved, f"{label} · 兼容模式 · 已指定窗口自动化（UIA）"
        return resolved, f"{label} · 兼容模式 · 未发现后台直连，使用窗口自动化"
    info = cdp_compact.cdp_status(resolved.endpoint)
    if info["ok"] and info["pages"]:
        return resolved, f"{label} · 后台直连已就绪（CDP · 可最小化）"
    if (cfg.trigger == "auto" and resolved.endpoint and resolved.endpoint == _refused_endpoint
            and time.monotonic() < _refused_until):
        return resolved, f"{label} · 直连已断开 · 仅核对前台同账号窗口"
    return resolved, f"{label} · 后台直连未就绪 · 请用后台模式启动 Codex"


def auto_switch(cfg):
    return (getattr(cfg, "switch_threads", False) and cfg.trigger in ("auto", "cdp", "ui")
            and not cfg.dry_run and not cfg.once)


def switch_due(st):
    return not st["switch_at"] or not 0 <= time.time() - st["switch_at"] < SWITCH_COOLDOWN


def track_switch(st, action, code):
    if code == "OPENING-THREAD":
        if switch_due(st):
            st["switch_at"] = time.time()
        log(f"SWITCH thread={st['thread_id']} action={action} 已请求切换，等待重新核对")
    elif code in WINDOW_WAIT and st["switch_at"] and 0 <= time.time() - st["switch_at"] < SWITCH_GRACE:
        return "OPENING-THREAD"
    return code


def cdp_action(st, cfg, action, stopping=None):
    if is_subagent(st) or file_thread_id(st["path"]) != st["thread_id"] or st["identity_conflict"]:
        return "ID-MISMATCH"
    switch = auto_switch(cfg)
    # 同一压缩窗口至多点击一次侧栏。任务完成、冷却到期、重启都不能再次切走用户当前会话。
    issued = st["cdp_switched"]
    endpoint = getattr(channel_config(cfg), "endpoint", None)
    if endpoint is None:
        return "CDP-UNAVAILABLE"
    code = cdp_compact.execute(st, action, endpoint=endpoint, stop_file=STOP_FILE,
                               switch=switch and not issued and switch_due(st), stopping=stopping)
    if code in ("OPENING-THREAD", "CDP-SWITCH-WAIT"):
        st["cdp_switched"] = True
    if switch:
        code = track_switch(st, action, code)
        if issued and code == "NOT-ON-SCREEN":
            return "CDP-SWITCH-WAIT"
    return code


def ui_action(st, cfg, names, action="Compact"):
    """以 UTF-16 转义传递标题和指令，避免引号、反斜杠和表情被命令行解析。"""
    if names is None:
        names = display_names()
    if not names:
        return "STATE-UNAVAILABLE", ""
    disp, same = names.get(st["thread_id"], ("", 0))
    if not disp:
        return "NO-NAME", ""
    if same != 1:
        return "NAME-NOT-UNIQUE", ""
    units = disp.encode("utf-16-be").hex()
    escaped = "".join(r"\u" + units[i:i + 4] for i in range(0, len(units), 4))
    params = ["-Action", action, "-ExpectNameEsc", escaped, "-Rollout", st["path"], "-ExpectedSize", str(st["offset"]),
              "-ExpectedWriteTime", str(st["mtime_ns"] // 100 + 116444736000000000)]
    if action == "Resume" and policy.checkpoint_numbers(st):
        params.extend(["-Checkpoint", policy.checkpoint_numbers(st)])
    switch = auto_switch(cfg)
    if getattr(cfg, "allow_mouse_move", False) and cfg.trigger in ("ui", "auto") and not cfg.dry_run:
        params.append("-AllowMouseMove")
    if switch:
        # 只传日志和数据库都指向的完整本地 ID。切换后须经全新扫描才可操作。
        tid = st["thread_id"]
        if (not THREAD_ID.fullmatch(tid) or file_thread_id(st["path"]) != tid
                or st["identity_conflict"] or is_subagent(st)):
            return "ID-MISMATCH", ""
        if switch_due(st):
            params.extend(["-SwitchThread", tid])
        else:
            # 冷却只约束 URI。标题和快照核对后，允许激活已显示目标的窗口并在下一轮复查。
            params.append("-ActivateVisible")
    elif cfg.allow_keys and action == "Compact" and not st["resume_stage"]:
        params.append("-AllowKeys")
    plain = getattr(cfg, "plain", None)
    code, actual = run_ui(params, plain=plain) if plain else run_ui(params)
    if switch:
        code = track_switch(st, action, code)
    if code in ("SELECTED", "SELECTED-KEYS", "STOP-REQUESTED-UI", "RESUME-REQUESTED") and actual != disp:
        return "SCRIPT-ERROR title mismatch", ""
    return code, actual


def ui_trigger(st, cfg, names):
    return ui_action(st, cfg, names, "Compact")


def offscreen_reasons(ready, names):
    """多会话同时到阈值时只查一次可见标题。快照只能用来排除，不能授权点击。"""
    if len(ready) < 2:
        return {}
    names = display_names() if names is None else names
    targets = {}
    skipped = {}
    for st in ready:
        tid = st["thread_id"]
        title, same = names.get(tid, ("", 0))
        if not names:
            skipped[tid] = "STATE-UNAVAILABLE"
        elif not title:
            skipped[tid] = "NO-NAME"
        elif same != 1:
            skipped[tid] = "NAME-NOT-UNIQUE"
        else:
            targets[tid] = title
    if len(targets) < 2:
        return skipped
    code, payload = run_ui(["-ListTitles"])
    if code != "VISIBLE":
        reason = code if code in BLOCKED or code.startswith("SCRIPT-") else "SCRIPT-ERROR"
        skipped.update(dict.fromkeys(targets, reason))
        return skipped
    try:
        titles = json.loads(payload)
        if not isinstance(titles, list) or not all(isinstance(n, str) for n in titles):
            raise ValueError
    except (ValueError, RecursionError):
        skipped.update(dict.fromkeys(targets, "SCRIPT-ERROR invalid titles"))
        return skipped
    visible = Counter(titles)
    for tid, title in targets.items():
        if not visible[title]:
            skipped[tid] = "NOT-ON-SCREEN"
        elif visible[title] != 1:
            skipped[tid] = "AMBIGUOUS"
    return skipped


def snapshot_current(st):
    try:
        stat = os.stat(st["path"])
    except OSError:
        return False
    if st["file_id"] and st["file_id"] != stat.st_ino:
        return False
    if (st["tail_hash"] or st["mtime_ns"]) and (stat.st_size != st["offset"] or stat.st_mtime_ns != st["mtime_ns"]):
        return False
    return stat


def is_idle(st, cfg):
    if policy.tool_guard(st, cfg) or st["read_error"] or st["skip_history"]:
        return False
    stat = snapshot_current(st)
    if not stat:
        return False
    # Windows 上同一时刻的 st_mtime 和 time.time() 转成浮点数可能差一个舍入单位。
    age_ns = time.time_ns() - max(stat.st_mtime_ns, st["last_event_ns"])
    return age_ns >= cfg.idle_seconds * 1e9 and (not st["busy"] or age_ns >= cfg.stale_busy_seconds * 1e9)


def eligible(st, cfg):
    model = st["model"]
    if not isinstance(model, str) or not model.strip():
        return False
    prefix = cfg.model_prefix.strip()
    return not prefix or prefix.lower() in ("*", "all") or model.lower().startswith(prefix.lower())


def is_subagent(st):
    return bool(st["source_subagent"] or st["parent_thread_id"] or st["agent_path"] not in (None, "", "/root"))


def turn_count(st):
    # 一次响应可能有多条 assistant 消息，也可能只有工具调用。两类记录有重叠。
    return max(st["asst"], st["resp"])


def mark_pending(st, now):
    st.update(phase="fired", fired_at=now, fired_compacted=st["compacted"],
              fired_offset=st["offset"], fired_text_only=st["text_only"],
              text_only_at=0.0, no_effect_logged=False, switch_at=0.0)


def blocked_delay(st, cfg, code, cycle=False):
    if policy.reached(st, cfg, urgent=True):
        return min(2.0, cfg.blocked_retry)
    if code.startswith("NATIVE-"):
        return min(5.0, cfg.blocked_retry)
    if code in ("CDP-UNAVAILABLE", "CDP-NO-TARGET", "CDP-SWITCH-WAIT", "CDP-IDENTITY"):
        return min(5.0, cfg.blocked_retry)
    if auto_switch(cfg):
        if code in WINDOW_WAIT:
            left = SWITCH_COOLDOWN - (time.time() - st["switch_at"])
            return min(5.0, max(1.0, left) if st["switch_at"] else 5.0, cfg.blocked_retry)
        if code in ("OPENING-THREAD", "SESSION-CHANGED", "TURN-NOT-RUNNING"):
            return min(1.0, cfg.blocked_retry)
        if code in ("USER-ACTIVE", "NO-FOCUS", "NO-COMPOSER", "NO-SEND-BUTTON", "SEND-UNKNOWN"):
            return min(2.0 if cycle else 5.0, cfg.blocked_retry)
        if code in ("OPEN-FAILED", "SWITCH-UNAVAILABLE", "NO-WINDOW"):
            return min(10.0 if cycle else 30.0, cfg.blocked_retry)
        if turn_count(st) >= cfg.hard_cap or st["limit_hit"]:
            return min(5.0 if cycle else 10.0, cfg.blocked_retry)
    return min(5.0, cfg.blocked_retry) if cycle else cfg.blocked_retry


def fire(st, cfg, names, blocked=None, stopping=None):
    code = blocked
    if not code:
        cfg = channel_config(cfg)
        if cfg.trigger == "native":
            code = "NATIVE-UNAVAILABLE"  # Native mutations must use the batch reservation.
        elif cfg.trigger == "cdp":
            code = cdp_action(st, cfg, "Compact", stopping)
        else:
            code = ui_trigger(st, cfg, names)[0]
    now = time.time()
    tid = st["thread_id"]
    st["last_failure"] = ""
    if code in BLOCKED:
        delay = blocked_delay(st, cfg, code)
        st["next_try_at"] = now + delay
        if code != st["blocked_note"] or now - st["blocked_log_at"] >= 3600:
            st["blocked_log_at"] = now
            st["blocked_note"] = code
            log(f"BLOCKED thread={tid} {code} {HINTS[code]}，{delay:g} 秒后复查")
        return
    st["blocked_note"] = ""
    st["attempts"] += 1
    if code in ("ACTION-UNCERTAIN", "NATIVE-REJECTED", "NATIVE-INSTANCE-CHANGED"):
        hold_cycle(st, code)
        log(f"RESUME-HOLD thread={tid} action=Compact code={code} 无法核对点击结果，已暂停")
        return False
    delay = cfg.retry_after
    if st["attempts"] >= cfg.max_attempts:
        delay = max(delay, cfg.give_up_retry_after)
        if not st["gave_up_logged"]:
            st["gave_up_logged"] = True
            log(f"SLOW-RETRY thread={tid} attempt={st['attempts']}, waiting {delay:g}s for compacted")
    st["next_try_at"] = now + delay
    if code not in ("SELECTED", "SELECTED-KEYS"):
        st["last_failure"] = code.partition(" ")[0] or "SCRIPT-ERROR"
        log(f"TRIGGER-FAILED thread={tid} code={code} {HINTS.get(st['last_failure'], '')} retry={delay:g}s")
        return False
    mark_pending(st, now)
    st["fired_via"] = cfg.trigger
    log(f"FIRED thread={tid} asst={st['asst']} resp={st['resp']} attempt={st['attempts']} "
        f"code={code} 已选择压缩，等待日志确认")


def interrupt_enabled(cfg):
    return (getattr(cfg, "resume_after_compact", False) and cfg.trigger in ("auto", "native", "cdp", "ui")
            and not cfg.dry_run and not cfg.once)


def cycle_action(st, cfg):
    """仅返回下一步。中断和接续都只能由持有监控锁的持久扫描执行。"""
    if (not interrupt_enabled(cfg) or st["identity_conflict"] or st["invalid_lines"] or st["pending_compact"]
            or is_subagent(st) or policy.tool_guard(st, cfg) or st["verification"] == "review"
            or st["offset"] != st["snapshot_size"]):
        return None
    if st["resume_stage"]:
        if st["busy"]:
            return None
        if st["resume_stage"] == "resuming" and st["goal_pause"] == "paused":
            return "ResumeGoal"
        return {"compacting": "Compact", "resuming": "Resume"}.get(st["resume_stage"])
    ordinary = (st["turn_trigger"] in USER_TRIGGERS
                or (not st["turn_trigger"] and (st["turn_user"] or st["turn_responses"] >= 2)))
    if (not st["stop_used"] and st["busy"] and st["turn_id"] and st["phase"] == "armed" and ordinary
            and policy.reached(st, cfg) and not policy.stop_guard(st, cfg)):
        # 独立压缩也写 task_started，不能只凭窗口累计次数中断它。
        return "Stop"
    return None


def cycle_issue(st, now):
    stage = st["resume_stage"]
    if not stage or stage == "manual":
        return ""
    if (not st["resume_turn"] or not st["resume_title"] or st["invalid_lines"]
            or st["goal_pause"] not in ("", "notice", "paused")
            or (st["goal_pause"] == "notice" and stage != "stopping")
            or st["compacted"] != st["resume_window"] + int(stage in ("resuming", "sent"))):
        return "NO-MATCH"
    timeout = 60 if stage in ("sent", "stopping") else CYCLE_TIMEOUT
    if not 0 <= now - st["resume_at"] < timeout:
        return "CYCLE-TIMEOUT"
    return ""


def recheck_menu(st, now):
    """等候迟到的压缩记录。只有原菜单仍在、日志未变时才允许再试一次。"""
    if st["resume_stage"] != "confirming" or st["blocked_note"] not in ("ROW-STILL-OPEN", "ROW-NO-EFFECT"):
        return
    if st["busy"] or st["offset"] != st["fired_offset"]:
        # 日志已变化，绝不重新点击。继续等候这次操作的结果。
        st.update(blocked_note="", next_try_at=0.0)
        return
    if now < st["next_try_at"]:
        return
    if st["blocked_note"] == "ROW-STILL-OPEN" and not st["menu_retried"]:
        st.update(menu_retried=True, phase="armed", resume_stage="compacting", blocked_note="", next_try_at=0.0)
        log(f"MENU-RETRY thread={st['thread_id']} 菜单未关闭且记录未更新，重新核验后仅再试一次")
    else:
        hold_cycle(st, "ROW-NO-EFFECT")
        log(f"RESUME-HOLD thread={st['thread_id']} action=Compact code=ROW-NO-EFFECT 请核对会话")


def menu_retry_key(st, cfg, names=None):
    """把一次人工确认绑定到界面上看到的那次中断。不会生成新的停止或直接发送。"""
    if (st["resume_stage"] != "manual" or st["last_failure"] not in ("NO-MENU", "ROW-NO-EFFECT", "COMPACT-ABORTED")
            or cfg.dry_run or cfg.once or cfg.trigger == "none"
            or st["busy"] or st["disarmed"] or st["pending_compact"] or st["text_only"] or st["invalid_lines"]
            or st["offset"] != st["snapshot_size"]
            or not st["session_meta_seen"] or st["identity_conflict"] or is_subagent(st) or not eligible(st, cfg)
            or not st["thread_id"] or file_thread_id(st["path"]) != st["thread_id"]
            or (cfg.threads and st["thread_id"] not in cfg.threads)):
        return None
    binding = st["resume_title"]
    if st["aborted_compact"] and not st["resume_turn"]:
        if not policy.reached(st, cfg):
            return None
        cfg = channel_config(cfg)
        if cfg.trigger == "cdp":
            binding = page_binding(st, cfg)
            if binding == "pending":
                return None
        else:
            title, same = (names or {}).get(st["thread_id"], ("", 0))
            if not title or same != 1 or st["cdp_switched"]:
                return None
            binding = title_hash(title)
    elif (not interrupt_enabled(cfg) or not st["stop_used"] or not st["resume_turn"] or not binding
          or st["compacted"] != st["resume_window"]):
        return None
    return (st["thread_id"], st["resume_turn"], binding, st["resume_at"], st["compacted"], st["aborted_compact"],
            st["file_id"], st["mtime_ns"], st["offset"], st["tail_hash"])


def approve_menu_retry(st, cfg, approval, names):
    """只恢复停在菜单步骤的原任务。最后一条记录必须仍是那次明确中断。"""
    if not approval or menu_retry_key(st, cfg, names) != approval or not snapshot_current(st):
        return False
    if st["resume_turn"] and not binding_matches(st, channel_config(cfg), names):
        return False
    try:
        with open(st["path"], "rb") as stream:
            if tail_hash(stream, st["offset"]) != st["tail_hash"]:
                return False
            stream.seek(max(st["offset"] - 8192, 0))
            last = json.loads(stream.read(8192).splitlines()[-1])
    except (OSError, IndexError, ValueError, RecursionError):
        return False
    payload = last.get("payload") if isinstance(last, dict) else None
    if (not isinstance(payload, dict) or last.get("type") != "event_msg" or payload.get("type") != "turn_aborted"
            or payload.get("turn_id") != (st["aborted_compact"] or st["resume_turn"])
            or payload.get("reason") not in (None, "interrupted")
            or not snapshot_current(st)):
        return False
    if st["aborted_compact"]:
        st.update(cdp_switched=False, aborted_compact="")
        if not st["resume_turn"]:
            clear_cycle(st)
            log(f"MENU-APPROVED thread={st['thread_id']} 已核对压缩中断记录，本次只重试空闲压缩")
            return True
    st.update(resume_stage="compacting", resume_at=time.time(), next_try_at=0.0, blocked_note="", last_failure="",
              switch_at=0.0, phase="armed", menu_retried=True)
    log(f"MENU-APPROVED thread={st['thread_id']} 已核对原中断记录，本次只重试压缩菜单")
    return True


def title_hash(title):
    return hashlib.blake2s(title.encode("utf8"), digest_size=16).hexdigest()


def page_binding(st, cfg):
    endpoint = getattr(channel_config(cfg), "endpoint", None)
    return f"cdp:{endpoint.fingerprint}:/local/{st['thread_id']}" if endpoint else "pending"


def title_binding_matches(st, names):
    name, same = names.get(st["thread_id"], ("", 0))
    return bool(name and same == 1 and title_hash(name) == st["resume_title"])


def binding_matches(st, cfg, names):
    if cfg.trigger == "cdp":
        binding = page_binding(st, cfg)
        if binding == "pending" or st["resume_title"].startswith("cdp:"):
            return st["resume_title"].startswith("cdp:") and st["resume_title"] == binding
    return title_binding_matches(st, names)


def recover_workspace(st, cfg, names, now):
    """零工具回合只消费一次。原任务已结束，不请求停止，不跨过压缩确认。"""
    if not st["workspace_turn"] or st["offset"] != st["snapshot_size"]:
        return
    turn, st["workspace_turn"] = st["workspace_turn"], ""
    if (not interrupt_enabled(cfg) or st["busy"] or st["resume_stage"] or st["workspace_recovered"]
            or not st["turn_tools_known"] or st["turn_tools"] or policy.tool_guard(st, cfg)
            or st["phase"] != "armed" or st["disarmed"] or st["verification"] or st["skip_history"]
            or st["pending_compact"] or st["identity_conflict"] or st["invalid_lines"] or is_subagent(st)
            or not policy.workspace_ok(st, cfg, now)):
        return
    binding = "pending"  # Bind to the verified transport before the first mutation.
    policy.capture(st)
    st.update(workspace_recovered=True, resume_stage="compacting", resume_turn=turn, resume_at=now,
              resume_window=st["compacted"], resume_title=binding, resume_confirmed=False,
              next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)
    log(f"WORKSPACE-RECOVERY thread={st['thread_id']} signal={st['workspace_signal']} 已核对目录和本轮记录")


def cycle_step(states, st, cfg, names, action, blocked, stopping):
    """一次扫描最多尝试一个动作。预先保存保守状态，程序崩溃后不重复停止或发消息。"""
    tid = st["thread_id"]
    cfg = channel_config(cfg)
    direct = cfg.trigger == "cdp"
    if direct:
        fingerprint = page_binding(st, cfg)
        if fingerprint == "pending":
            blocked = blocked or "CDP-UNAVAILABLE"
        elif st["resume_title"].startswith("cdp:") and st["resume_title"] != fingerprint:
            hold_cycle(st, "CDP-INSTANCE-CHANGED")
            log(f"RESUME-HOLD thread={tid} CDP-INSTANCE-CHANGED")
            return False
        elif st["resume_stage"] and not st["resume_title"].startswith("cdp:") and st["resume_title"] != "pending":
            # UIA started the handoff. Keep its title binding when using the verified CDP page.
            if names is None:
                names = display_names()
            if not names:
                blocked = blocked or "STATE-UNAVAILABLE"
            elif not title_binding_matches(st, names):
                hold_cycle(st, "TITLE-CHANGED")
                log(f"RESUME-HOLD thread={tid} TITLE-CHANGED")
                return False
    elif st["resume_title"].startswith("cdp:"):
        # A CDP handoff cannot fall back to UIA by title.
        blocked = blocked or "CDP-UNAVAILABLE"
    elif not blocked:
        if names is None:
            names = display_names()
        title, same = names.get(tid, ("", 0))
        fingerprint = title_hash(title)
        if not names:
            blocked = "STATE-UNAVAILABLE"
        elif not title:
            blocked = "NO-NAME"
        elif same != 1:
            blocked = "NAME-NOT-UNIQUE"
        elif st["workspace_recovered"] and st["resume_title"] == "pending":
            st["resume_title"] = fingerprint
        elif st["resume_stage"] and st["resume_title"] != fingerprint:
            hold_cycle(st, "TITLE-CHANGED")
            log(f"RESUME-HOLD thread={tid} TITLE-CHANGED")
            return False
    if not blocked and (not snapshot_current(st) or stopping()):
        return None
    if not blocked:
        reserved = st.copy()
        if action == "Stop":
            policy.capture(reserved)
            reserved.update(resume_turn=st["turn_id"], resume_title=fingerprint, resume_window=st["compacted"],
                            stop_used=True)
        hold_cycle(reserved, "ACTION-UNCERTAIN")
        reserved["resume_at"] = time.time()
        if not save_states({**states, st["path"]: reserved}):
            st.update(last_failure="SAVE-FAILED", next_try_at=time.time() + 5)
            return False
        if stopping() or not snapshot_current(st):
            # 没有操作过界面。将准备阶段的保守快照替换回原状态。
            return None if save_states(states) else False
        if direct:
            code = cdp_action(st, cfg, action, stopping)
        else:
            code, _ = ui_action(st, cfg, names, action)
    else:
        code = blocked
    return finish_cycle(st, cfg, action, code, fingerprint if not blocked else "")


def finish_cycle(st, cfg, action, code, fingerprint):
    tid = st["thread_id"]
    now = time.time()
    if code in BLOCKED:
        delay = blocked_delay(st, cfg, code, cycle=True)
        if st["blocked_note"] != code or now - st["blocked_log_at"] >= 300:
            log(f"BLOCKED thread={tid} action={action} {code} {HINTS[code]}，{delay:g} 秒后复查")
            st["blocked_log_at"] = now
        st.update(next_try_at=now + delay, blocked_note=code, last_failure="")
        return None
    if action == "Stop" and code == "STOP-REQUESTED-UI":
        policy.capture(st)
        st.update(resume_stage="stopping", resume_confirmed=False, resume_turn=st["turn_id"], resume_window=st["compacted"],
                  resume_title=fingerprint, stop_used=True)
        log(f"INTERRUPT-REQUESTED thread={tid} count={turn_count(st)} 等待原任务中断记录")
    elif action == "Compact" and code == "NO-MENU" and not st["menu_retried"]:
        # 尚未点击任何菜单项。给刚切换的页面一次重新加载菜单的机会。
        st.update(menu_retried=True, blocked_note=code, next_try_at=now + MENU_RECHECK, switch_at=0.0)
        log(f"MENU-RETRY thread={tid} code={code} {MENU_RECHECK} 秒后重新检查一次菜单")
        return None
    elif action == "Compact" and code in ("ROW-STILL-OPEN", "ROW-NO-EFFECT"):
        mark_pending(st, now)
        st.update(resume_stage="confirming", resume_at=now, resume_title=fingerprint, last_failure="", blocked_note=code,
                  next_try_at=now + MENU_RECHECK)
        log(f"MENU-CHECK thread={tid} code={code} {MENU_RECHECK} 秒后核对压缩记录")
        return True
    elif action == "Compact" and code in ("SELECTED", "SELECTED-KEYS"):
        st.update(resume_stage="confirming", resume_title=fingerprint, fired_via=cfg.trigger)
        mark_pending(st, now)
        log(f"FIRED thread={tid} via={cfg.trigger} 已请求压缩，确认成功后尝试继续")
    elif action in ("Resume", "ResumeGoal") and code == "RESUME-REQUESTED":
        st["resume_stage"] = "sent"
        detail = "已点击恢复目标，等待运行状态" if action == "ResumeGoal" else "已点击发送，等待继续指令写入"
        log(f"RESUME-REQUESTED thread={tid} {detail}")
    else:
        if action == "Stop":
            st["stop_used"] = True
        hold_cycle(st, code.partition(" ")[0] or "ACTION-UNCERTAIN")
        log(f"RESUME-HOLD thread={tid} action={action} code={code} 不自动重发，请核对会话")
        return False
    st.update(resume_at=now, next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)
    return True


def alert(st, cfg, code, now):
    if st["alert_code"] == code and 0 <= now - st["alert_at"] < 1800:
        return
    st.update(alert_code=code, alert_at=now)
    log(f"ALERT thread={st['thread_id']} code={code} {HINTS.get(code, '请检查当前压缩状态')}")
    if getattr(cfg, "notify", False) and not cfg.dry_run:
        try:
            if os.name == "nt":
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            elif sys.stderr and sys.stderr.isatty():
                print(chr(7), end="", file=sys.stderr, flush=True)
        except (OSError, RuntimeError):
            pass


def check_health(st, cfg, now):
    if policy.verifying(st) and (now < st["verify_at"] or now - st["verify_at"] >= getattr(cfg, "progress_timeout", 300)):
        policy.review(st, "PROGRESS-TIMEOUT")
    if st["verification"] == "review" or st["verify_repeat"] and policy.verifying(st):
        alert(st, cfg, st["verify_reason"] or "REPEATED-TOOL", now)
    elif st["resume_stage"] == "manual":
        alert(st, cfg, st["last_failure"] or "NO-MATCH", now)
    elif st["phase"] == "fired" and st["fired_at"] and now - st["fired_at"] >= 300:
        alert(st, cfg, "SLOW-COMPACT", now)
    elif st["blocked_note"]:
        st["blocked_since"] = st["blocked_since"] or now
        if (now - st["blocked_since"] >= getattr(cfg, "alert_after", 60)
                or policy.reached(st, cfg, urgent=True)):
            alert(st, cfg, st["blocked_note"], now)
    else:
        st["blocked_since"] = 0.0


def decide(st, cfg, names, ready=None):
    tid = st["thread_id"]
    if not tid or not eligible(st, cfg):
        return
    if st["limit_hit"] and not st["limit_logged"]:
        st["limit_logged"] = True
        log(f"LIMIT-HIT thread={tid} asst={st['asst']} resp={st['resp']}")
    count = turn_count(st)
    if is_subagent(st) and not (getattr(cfg, "compact_subagents", False) and cfg.trigger in ("auto", "native")
                                and not st["busy"] and not st["resume_stage"]):
        if policy.reached(st, cfg) and not st["over_logged"]:
            st["over_logged"] = True
            log(f"SUBAGENT counted only thread={tid} parent={st['parent_thread_id']} turns={count}")
        return

    now = time.time()
    check_health(st, cfg, now)
    if st["disarmed"] or st["verification"] == "review" or st["skip_history"] or st["read_error"]:
        return
    if st["resume_stage"]:
        issue = cycle_issue(st, now)
        if issue or (not interrupt_enabled(cfg) and st["resume_stage"] != "manual"):
            hold_cycle(st, issue or "NO-MATCH")
            log(f"RESUME-HOLD thread={tid} {st['last_failure']} 已停止自动接续")
        recheck_menu(st, now)
        if st["resume_stage"] == "manual":
            return
    # 可能在两次扫描之间已收到 /compact 及其普通回复，包括程序中途重启的情况。
    if st["text_only"] > st["fired_text_only"]:
        st["phase"] = "fired"
        if not st["text_only_at"]:
            st["text_only_at"] = now
            log(f"TEXT-ONLY thread={tid} watching {cfg.retry_after:g}s for a compaction")
        if now - st["text_only_at"] >= cfg.retry_after:
            st.update(phase="armed", attempts=0, next_try_at=0.0, disarmed=True)
            log(f"TEXT-ONLY thread={tid} paused until the next compaction")
        return
    recover_workspace(st, cfg, names, now)
    if st["resume_stage"]:
        if now >= st["next_try_at"] and ready is not None and cycle_action(st, cfg):
            ready.append(st)
        return
    if st["phase"] == "fired" and st["fired_via"] == "native":
        if now - st["fired_at"] >= CYCLE_TIMEOUT:
            hold_cycle(st, "COMPACT-TIMEOUT")
            log(f"RESUME-HOLD thread={tid} code=COMPACT-TIMEOUT")
        return  # An acknowledged RPC can be slow. Never re-submit it on a timer.
    if not policy.reached(st, cfg):
        st["wait_since"] = 0.0
        return
    st["wait_since"] = st["wait_since"] or now
    if st["identity_conflict"]:
        if now >= st["next_try_at"]:
            fire(st, cfg, names, "ID-MISMATCH")
        return
    if policy.reached(st, cfg, urgent=True) and not st["cap_logged"]:
        st["cap_logged"] = True
        log(f"URGENT thread={tid} turns={count} used={st['context_tokens']} window={st['context_window']}")
        if st["blocked_note"]:
            st["next_try_at"] = now
        if policy.tool_guard(st, cfg):
            alert(st, cfg, policy.tool_guard(st, cfg), now)
    if st["invalid_lines"] or st["offset"] != st["snapshot_size"] or policy.tool_guard(st, cfg):
        return
    if st["pending_compact"]:
        if st["phase"] == "armed":
            mark_pending(st, now)
            st["next_try_at"] = now + cfg.retry_after
            log(f"ADOPT thread={tid} waiting for compacted")
        if now - max(os.path.getmtime(st["path"]), st["last_event_ns"] / 1e9) < cfg.stale_busy_seconds:
            return
        st["pending_compact"] = False
    if cycle_action(st, cfg) == "Stop":
        if now >= st["next_try_at"] and ready is not None:
            ready.append(st)
        return
    if st["busy"] and (st["stop_used"] or interrupt_enabled(cfg) or st["turn_id"]):
        return  # 已恢复的任务即使长时间没有写入，也必须等明确的结束记录。
    if (st["phase"] == "fired" and st["attempts"] and not st["no_effect_logged"]
            and st["offset"] == st["fired_offset"] and now - st["fired_at"] > 120):
        st["no_effect_logged"] = True
        log(f"NO-EFFECT thread={tid} rollout unchanged {int(now - st['fired_at'])}s after selection")
    if not is_idle(st, cfg):
        if st["phase"] == "armed" and not st["over_logged"]:
            st["over_logged"] = True
            log(f"OVER-THRESHOLD thread={tid} asst={st['asst']} resp={st['resp']}, waiting for idle")
        return
    if now < st["next_try_at"]:
        return
    # 初次触发与所有重试必须通过同一个只读检查。
    if cfg.trigger == "none" or cfg.dry_run:
        if not st["dry_logged"]:
            st["dry_logged"] = True
            log(f"WOULD-COMPACT thread={tid} asst={st['asst']} resp={st['resp']}")
        return
    if ready is not None:
        ready.append(st)
        return
    return fire(st, cfg, names)


def checkpoint(states, st, cfg):
    """点击前先写入最短等待期。即使进程在点击后被关闭，重启也不会立刻再点。"""
    reserved = st.copy()
    reserved.update(next_try_at=time.time() + cfg.retry_after, blocked_note="", last_failure="INTERRUPTED")
    return save_states({**states, st["path"]: reserved})


def action_priority(st, cfg):
    # 已中断的任务先收尾。正在运行的任务会继续涨轮数，优先于早已结束的会话。
    lane = 3 if st["resume_stage"] else 2 if cycle_action(st, cfg) == "Stop" else 1
    switching = st["blocked_note"] == "OPENING-THREAD" and time.time() - st["switch_at"] < SWITCH_GRACE
    return (lane, switching, st["limit_hit"], policy.reached(st, cfg, urgent=True),
            -(st["wait_since"] or time.time()) // 30, policy.ratio(st) or turn_count(st), activity_ns(st))


def run_native_batch(states, ready, cfg, counts, stopping):
    """Reserve the entire batch atomically. Only this thread owns the state and log files."""
    jobs = []
    reserved = dict(states)
    native = argparse.Namespace(**{**vars(cfg), "trigger": "native"})
    for st in sorted(ready, key=lambda s: action_priority(s, cfg), reverse=True):
        if len(jobs) >= cfg.native_workers or stopping():
            break
        cycle = cycle_action(st, cfg)
        action = cycle or "Compact"
        if not cycle and not is_idle(st, cfg):
            continue
        tid = st["thread_id"]
        reason = "DUPLICATE-ROLLOUT" if counts[tid] > 1 else ""
        if not st["session_meta_seen"] or file_thread_id(st["path"]) != tid or st["identity_conflict"]:
            reason = "ID-MISMATCH"
        if st["resume_title"] not in ("", "pending") and not st["resume_title"].startswith("native:"):
            reason = "SESSION-CHANGED"
        if reason:
            fire(st, native, None, reason)
            continue
        if not snapshot_current(st):
            continue
        safe = st.copy()
        if action == "Stop":
            policy.capture(safe)
            safe.update(resume_turn=st["turn_id"], resume_window=st["compacted"], stop_used=True)
        hold_cycle(safe, "ACTION-UNCERTAIN")
        safe["resume_at"] = time.time()
        reserved[st["path"]] = safe
        jobs.append((st, action, cycle))
    if not jobs:
        return False
    if not save_states(reserved):
        for st, _, _ in jobs:
            st.update(last_failure="SAVE-FAILED", next_try_at=time.time() + 5)
        return True

    def execute(st, action):
        def guard():
            if stopping():
                return "STOP-REQUESTED"
            return "" if snapshot_current(st) else "SESSION-CHANGED"

        if guard():
            return app_server.Result(guard() or "SESSION-CHANGED")
        return app_server.execute(CODEX_DIR, st, action, policy.resume_message(st, RESUME_TEXT), guard,
                                  allow_child=is_subagent(st))

    failed = False
    with ThreadPoolExecutor(max_workers=cfg.native_workers, thread_name_prefix="compact") as pool:
        futures = {pool.submit(execute, st.copy(), action): (st, action, cycle) for st, action, cycle in jobs}
        for future in as_completed(futures):
            st, action, cycle = futures[future]
            try:
                result = future.result()
            except Exception:  # noqa: BLE001 - The worker may have sent a request. Never replay it.
                result = app_server.Result("ACTION-UNCERTAIN")
            if cycle:
                if result.turn:
                    st["verify_turn"] = result.turn
                outcome = finish_cycle(st, native, action, result.code, result.binding)
            else:
                outcome = fire(st, native, None, result.code)
            failed |= outcome is False
            check_health(st, cfg, time.time())
    # A failed final commit leaves conservative reservations on disk for every in-flight request.
    return not save_states(states) or failed


def record_transition(st, previous, stage, known, was_confirmed, verification, fired_at):
    tid = st["thread_id"]
    if known and st["compacted"] > previous:
        elapsed = f" elapsed={max(0, time.time() - fired_at):.3f}" if fired_at else ""
        log(f"COMPACTED thread={tid}{elapsed} 已确认压缩，开始重新计数")
    if stage != "manual" and st["aborted_compact"]:
        log(f"COMPACT-ABORTED thread={tid} 压缩已中断，等待新任务或人工重试")
    if stage == "stopping" and st["resume_stage"] == "compacting":
        log(f"INTERRUPTED thread={tid} 已确认原任务中断，准备压缩")
    elif stage == "sent" and st["verification"]:
        log(f"RESUME-DELIVERED thread={tid} 已确认继续指令或目标状态")
    elif stage and not st["resume_stage"]:
        log(f"RESUME-END thread={tid} stage={stage} 已有新进展，取消待执行动作")
    if not was_confirmed and st["resume_confirmed"] and st["verification"]:
        log(f"RESUMED thread={tid} 已确认接续回合实际执行")
    if st["verification"] != verification and st["verification"] in ("progress", "evidence", "review"):
        log(f"PROGRESS thread={tid} status={st['verification']} results={st['verify_progress']} "
            f"reason={st['verify_reason'] or '-'}")


def scan_once(states, cfg, names=None, act=True, persist=False, cancel=None, retry_requests=None):
    """返回活跃会话和故障标记。开始操作前中断读取时返回 None，调用方丢弃这一轮。"""
    def stopping():
        return (cancel is not None and cancel.is_set()) or (
            act and not cfg.dry_run and os.path.exists(STOP_FILE))

    errors = []
    active = discover(states, cfg, errors.append, stopping if act else None)
    approval = None
    if act and persist and retry_requests is not None and not cfg.dry_run and cfg.trigger != "none" and owns_monitor():
        try:
            approval = retry_requests.get_nowait()
        except Empty:
            pass
    ready = []
    # Even a file that cannot be read reserves its filename's UUID against duplicates.
    counts = Counter(file_thread_id(st["path"]) or st["thread_id"] for st in active.values())
    for exc in errors:
        if getattr(exc, "filename", None):
            counts[file_thread_id(exc.filename)] += 1
    for exc in errors[:3]:
        (log if act else say)(f"WARN 无法枚举会话记录 {exc}")
    healthy = []
    for st in active.values():
        if stopping():
            return None, bool(errors)
        try:
            known = st["session_meta_seen"]
            previous, stage = st["compacted"], st["resume_stage"]
            confirmed, verification, fired_at = st["resume_confirmed"], st["verification"], st["fired_at"]
            old_offset, old_file = st["offset"], st["file_id"]
            advance(st, stopping if act else None)
            if stopping():
                return None, bool(errors)
            st.update(read_error="", read_error_at=0.0)
            # Initial history and replaced files provide a baseline, never a live recovery event.
            initial = not known or st["offset"] < old_offset or (old_file and old_file != st["file_id"])
            if st["workspace_turn"] and (initial or not act or not persist):
                st.update(workspace_turn="", skip_history=True)
            if (initial and not st["busy"] and st["last_turn_id"] and not st["resume_stage"]
                    and time.time() - activity_ns(st) / 1e9 > 300):
                st["skip_history"] = True
            if act:
                record_transition(st, previous, stage, known, confirmed, verification, fired_at)
                decide(st, cfg, names, ready)
            healthy.append(st)
        except Exception as exc:  # noqa: BLE001 - Isolate malformed rollout extensions per thread.
            errors.append(exc)
            now = time.time()
            code = type(exc).__name__
            if st["read_error"] != code or now - st["read_error_at"] >= 300:
                st.update(read_error=code, read_error_at=now)
                ident = file_thread_id(st["path"]) or "unknown"
                (log if act else say)(f"READ-ERROR thread={ident} code={code} 仅跳过此会话")
    if stopping():
        return None, bool(errors)
    failed = bool(errors)
    if approval:
        targets = [s for s in healthy if s["thread_id"] == approval[0]]
        if (counts[approval[0]] == 1 and len(targets) == 1 and approve_menu_retry(
                targets[0], cfg, approval, display_names() if names is None else names)):
            ready.append(targets[0])
        else:
            log("MENU-CANCELLED 目标记录或标题已变化，已取消本次人工重试")
            failed = True
    if ready:
        # Pick ownership per thread. A previously bound handoff may never change transport here.
        loaded = app_server.probe(CODEX_DIR) if cfg.trigger == "auto" and persist else None
        desktop, native = [], []
        for st in ready:
            bound = st["resume_title"]
            owned = bound.startswith("native:") or st["fired_via"] == "native"
            flexible = bound in ("", "pending") and not st["cdp_switched"] and not st["fired_via"]
            if owned or cfg.trigger == "native" or is_subagent(st) or (flexible and loaded and st["thread_id"] in loaded):
                if cfg.trigger not in ("native", "auto"):
                    hold_cycle(st, "NATIVE-INSTANCE-CHANGED")
                elif is_subagent(st) and cfg.trigger == "auto" and (not loaded or st["thread_id"] not in loaded):
                    fire(st, cfg, names, "NATIVE-NOT-LOADED")
                else:
                    native.append(st)
            else:
                desktop.append(st)
        if native and persist:
            failed |= run_native_batch(states, native, cfg, counts, stopping)
        ready = desktop
    if ready:
        resolved = channel_config(cfg)
        if persist and resolved.trigger == "cdp" and verified_disconnect(cfg, ready):
            # Never navigate, activate a window or type into a non-foreground page on this fallback.
            cfg = argparse.Namespace(**{**vars(cfg), "trigger": "ui", "switch_threads": False, "allow_keys": False})
            for st in ready:
                if st["blocked_note"] == "CDP-UNAVAILABLE":
                    log(f"FALLBACK thread={st['thread_id']} CDP-REFUSED 只检查前台同账号窗口")
        else:
            cfg = resolved
        if cfg.trigger == "native":
            if persist:
                failed |= run_native_batch(states, ready, cfg, counts, stopping)
            return active, failed
        switching = auto_switch(cfg)
        if switching and not persist:
            return active, failed
        desktop_healthy = [st for st in healthy if not st["resume_title"].startswith("native:")]
        if switching:
            # 等待刚发出的切换完成时，即使目标正处于复查间隔，也不能让另一会话抢走窗口。
            now = time.time()
            opening = [s for s in desktop_healthy if s["switch_at"] and 0 <= now - s["switch_at"] < SWITCH_GRACE
                       and s["blocked_note"] in ("OPENING-THREAD", "USER-ACTIVE", "NO-COMPOSER", "NO-SEND-BUTTON")]
            if opening:
                owner = max(opening, key=lambda s: s["switch_at"])
                ready = [s for s in ready if s is owner]
        # 短暂保留当前交接的窗口。草稿、标题重复等长期阻塞不能拖住其他会话。
        if any(s["resume_stage"] in ("stopping", "sent") or (s["resume_stage"] in ("compacting", "resuming")
               and s["blocked_note"] in ("", "OPENING-THREAD", "USER-ACTIVE", "NO-MENU"))
               or (s["resume_stage"] == "confirming" and (s["blocked_note"] or s["resume_title"].startswith("cdp:")))
               for s in desktop_healthy if time.time() - s["resume_at"] < 30):
            # 不让其它达标会话在直连压缩期间切走窗口，避免完成时还要再切回来。
            ready = [s for s in ready if s["resume_stage"]]
        # 旧预筛会排除所有后台会话，启用自动切换时逐个核验并串行调度。
        skipped = {} if switching or cfg.trigger == "cdp" else offscreen_reasons(ready, names)
        for st in sorted(ready, key=lambda s: action_priority(s, cfg), reverse=True):
            if stopping():
                break
            tid = st["thread_id"]
            reason = "DUPLICATE-ROLLOUT" if counts[tid] > 1 else skipped.get(tid)
            if persist and not reason and st["cdp_switched"] and getattr(cfg, "plain", None):
                recover_unstarted_idle(st, cfg)
            if cfg.trigger != "cdp" and (st["cdp_switched"] or st["fired_via"] == "cdp"
                                         or (getattr(cfg, "plain", None) and st["phase"] == "fired"
                                             and st["fired_via"] != "ui")):
                reason = reason or "CDP-UNAVAILABLE"
            action = cycle_action(st, cfg)
            if action:
                if not persist:
                    continue
                outcome = cycle_step(states, st, cfg, names, action, reason, stopping)
                if outcome is False:
                    failed = True
                if outcome is not None or st["blocked_note"] in ("OPENING-THREAD", "USER-ACTIVE", "STOP-REQUESTED", "NO-MENU"):
                    break
                continue
            if not is_idle(st, cfg):
                continue
            if not reason and persist:
                if not checkpoint(states, st, cfg):
                    st.update(last_failure="SAVE-FAILED", next_try_at=time.time() + cfg.blocked_retry)
                    failed = True
                    break
                if stopping() or not is_idle(st, cfg):
                    st.update(last_failure="INTERRUPTED", next_try_at=time.time() + cfg.retry_after)
                    break
            if fire(st, cfg, names, reason, stopping) is False:
                failed = True
                break
            elif st["blocked_note"] in ("OPENING-THREAD", "USER-ACTIVE", "STOP-REQUESTED"):
                break
            elif st["phase"] == "fired" and not st["blocked_note"]:
                # 一轮只操作一次，避免刚切换窗口时继续键入。
                break
    return active, failed


def blocked_status(st, cfg, remaining):
    reason = st["blocked_note"] or st["last_failure"]
    hint = HINTS.get(reason, reason)
    label = BLOCKED_LABELS.get(reason, "稍后重试")
    if auto_switch(cfg) and reason in WINDOW_WAIT:
        hint = ("等待核对会话，窗口不会刷新" if cfg.trigger == "cdp" else "窗口暂未就绪，稍后会自动重新切换")
    if reason == "USER-ACTIVE" and getattr(cfg, "allow_mouse_move", False):
        label, hint = "等待输入结束", "可移动鼠标。输入、点击、拖拽或无法区分操作时会暂缓"
    retry = f"{remaining} 秒后复查" if remaining else "正在复查"
    stage = {"resuming": "已压缩，等待继续。", "compacting": "已中断，等待压缩。"}.get(st["resume_stage"], "")
    if st["resume_stage"] == "compacting" and st["workspace_recovered"]:
        stage = "工作区自愈，等待压缩。"
    return label, f"{stage}{hint}，{retry}。"


def session_status(st, cfg, names, now=None):
    """给当前会话一个最具体的状态和下一步提示，不执行任何动作。"""
    now = time.time() if now is None else now
    cfg = channel_config(cfg)
    native = (cfg.trigger == "native" or st["resume_title"].startswith("native:")
              or st["thread_id"] in (getattr(cfg, "native_loaded", None) or ()))
    direct = native or cfg.trigger == "cdp"
    age = now - activity_ns(st) / 1e9
    count = turn_count(st)
    name, same = names.get(st["thread_id"], ("", 0))
    if st["read_error"]:
        return "读取异常", "仅跳过此会话，其他会话继续监控。"
    if is_subagent(st) and not (getattr(cfg, "compact_subagents", False) and not st["busy"] and native):
        return "子代理", "子代理只统计次数，不会自动压缩。"
    if st["identity_conflict"]:
        return "标识不符", HINTS["ID-MISMATCH"]
    if not eligible(st, cfg):
        return "仅计数", "等待识别模型或匹配指定模型。"
    if st["skip_history"]:
        return "历史记录", "首次读取的历史回合只建立基线，等待新任务。"
    if st["verification"] == "review" or st["verify_repeat"] and policy.verifying(st):
        return "请核对进度", HINTS.get(st["verify_reason"] or "REPEATED-TOOL", "请核对原任务的执行结果")
    if st["invalid_lines"]:
        return "记录异常", HINTS["INVALID-RECORD"]
    if st["disarmed"]:
        return "已暂停", "命令被当作普通消息处理。请手动选择压缩菜单，成功后会恢复。"
    if st["text_only"] > st["fired_text_only"]:
        return "观察中", "检测到 /compact 普通回复，正在等待压缩记录。"
    if st["offset"] < st["snapshot_size"]:
        return "写入中", "等待最后一行会话记录写完。"
    if not st["resume_stage"]:
        guard = policy.tool_guard(st, cfg, now)
        if guard:
            return BLOCKED_LABELS[guard], HINTS[guard]
        if policy.verifying(st) and not cycle_action(st, cfg):
            if st["verification"] == "delivered":
                return "已送达待执行", "尚未确认新回合执行。监控会持续核对，不会重发指令。"
            if st["verification"] == "executing":
                return "已恢复执行", "已观察到模型活动，继续核对工具结果和计划。"
            return "核对进度中", f"接续后已观察到 {st['verify_progress']} 个工具结果，仍在跟踪本回合。"
    remaining = max(0, math.ceil(st["next_try_at"] - now))
    stage = st["resume_stage"]
    if stage == "manual" or cycle_issue(st, now):
        reason = HINTS.get(st["last_failure"], "未能确认操作结果，请检查会话")
        if st["aborted_compact"] and not st["resume_turn"]:
            return "压缩已中断", f"{reason}。可手动重试压缩，或等新任务开始后再自动检查。"
        if menu_retry_key(st, cfg, names) and binding_matches(st, cfg, names):
            return "需手动确认", f"{reason}。如任务仍中断且未压缩，可在监控面板重试压缩并继续。"
        if st["goal_pause"]:
            return "需手动确认", f"{reason}。请核对原会话的压缩结果和目标状态，必要时点击恢复目标。"
        return "需手动确认", f"{reason}。如任务已中断，请确认压缩结果后手动继续。"
    if stage or cycle_action(st, cfg):
        if not interrupt_enabled(cfg):
            return "接续已关闭", "已暂停自动中断和接续，请检查原任务。"
        reason = st["blocked_note"] or st["last_failure"]
        if reason:
            return blocked_status(st, cfg, remaining)
        if stage == "stopping":
            return "等待中断", "已点击停止，正在核对原任务的中断记录。"
        if st["goal_pause"] == "paused" and stage in ("confirming", "resuming", "sent"):
            if stage == "sent":
                return "等待目标运行", "已请求恢复目标，正在核对原会话的目标状态。"
            return "等待恢复目标", "压缩确认并结束后，将点击原会话的恢复目标按钮。"
        if stage == "confirming":
            return "等待压缩", "已选择压缩，确认成功后才会发送继续指令。"
        if stage == "sent":
            return "等待接续", "已点击发送，等待继续指令写入。不会重复发送。"
        if native:
            return {"compacting": "准备压缩", "resuming": "准备继续"}.get(stage, "准备中断"), "原生服务将核对当前回合和会话归属。"
        if not direct and not names:
            return "等待数据库", HINTS["STATE-UNAVAILABLE"]
        if not direct and not name:
            return "标题不可用", HINTS["NO-NAME"]
        if not direct and same > 1:
            return "标题重复", HINTS["NAME-NOT-UNIQUE"]
        if stage == "compacting":
            if st["workspace_recovered"]:
                return "工作区自愈", "上轮未调用工具就报告无法访问工作区。正在核对输入框，压缩确认后将继续。"
            return "准备压缩", "已确认原任务中断。正在核对会话与输入框。"
        if stage == "resuming":
            if st["busy"]:
                return "压缩收尾中", "已确认压缩，等压缩任务结束后再发送继续指令。"
            return "准备继续", "压缩已完成。输入框空白时，程序会发送一次继续指令。"
        mode = "将自动切到此会话" if auto_switch(cfg) else "请将此会话留在前台"
        if direct:
            mode = "将在后台按会话 ID 核对" if auto_switch(cfg) else "请在对应实例打开此会话，可最小化"
        return "准备中断", f"已达阈值。{mode}，中断并确认压缩后将继续任务。"
    if st["pending_compact"]:
        return "等待确认", "检测到压缩命令，等待结果。"
    if st["busy"] and st["stop_used"]:
        return "等待任务结束", "本次计数期间已请求过停止，不再中断当前任务。结束后会按空闲设置检查压缩。"
    if st["phase"] == "fired" and not st["blocked_note"] and not st["last_failure"]:
        return "等待压缩" if st["busy"] else "等待确认", "已请求压缩，读到 compacted 记录后计数归零。"
    if st["busy"] and (st["turn_id"] or interrupt_enabled(cfg) or age < cfg.stale_busy_seconds):
        if interrupt_enabled(cfg) and policy.reached(st, cfg) and st["phase"] == "armed":
            reason = policy.stop_guard(st, cfg)
            if reason:
                return BLOCKED_LABELS[reason], HINTS[reason]
            if st["invalid_lines"]:
                return "等待结束", HINTS["INVALID-RECORD"]
            if not st["turn_id"]:
                return "等待结束", HINTS["NO-TURN-ID"]
            if st["turn_trigger"]:
                return "等待任务结束", "未识别的任务类型，等待任务结束或压缩记录后再检查。"
            return "核对压缩状态", "可能正在单独压缩，暂不中断。等候压缩记录或普通任务标识。"
        if policy.basis(st, cfg) != "count":
            return "任务进行中", policy.capacity(st, cfg)
        if interrupt_enabled(cfg) and count < cfg.threshold:
            return "任务进行中", f"还有 {cfg.threshold-count} 次达到阈值。届时将尝试中断、压缩并继续。"
        return "任务进行中", "当前任务未结束，完成前不会操作输入框。"
    if cfg.trigger == "none" or cfg.dry_run:
        return "仅计数", "当前模式不会操作界面。"
    if not direct and not names:
        return "等待数据库", HINTS["STATE-UNAVAILABLE"]
    if not direct and not name:
        return "标题不可用", HINTS["NO-NAME"]
    if not direct and same > 1:
        return "标题重复", HINTS["NAME-NOT-UNIQUE"]
    if not policy.reached(st, cfg):
        if st["verification"] == "evidence":
            return "已观察到结果", "接续回合已结束，工具返回成功。仍需核对实际交付物。"
        if policy.basis(st, cfg) != "count":
            return "未达阈值", policy.capacity(st, cfg)
        return "未达阈值", f"距离阈值还有 {cfg.threshold - count} 次。"
    if age < cfg.idle_seconds:
        return "等待空闲", f"会话静默 {cfg.idle_seconds:g} 秒后再检查输入框。"
    reason = st["blocked_note"] or st["last_failure"]
    if reason:
        return blocked_status(st, cfg, remaining)
    hint = "自动切换会话并检查输入框。" if auto_switch(cfg) else "保持会话在前台、输入框为空。"
    hint += "可以移动鼠标，点击或打字时会暂缓。" if getattr(cfg, "allow_mouse_move", False) else "请留出键鼠空闲时间。"
    if direct:
        hint = "后台直连会核对会话 ID，请留空输入框。" if auto_switch(cfg) else "请在对应实例打开此会话，输入框留空，可最小化。"
    if native:
        hint = "原生服务将按账号、会话路径和回合标识核对。"
    return "已达阈值" if not st["limit_hit"] else "已达上限", hint


def print_status(states, names, cfg):
    cfg, channel = channel_status(cfg)
    selected = [s for s in states.values() if s["thread_id"] and eligible(s, cfg)]
    model = cfg.model_prefix.strip() or "all"
    running = "正在监控" if monitor_running() else "监控未启动"
    say(f"{running} | {len(selected)} matching sessions | threshold {cfg.threshold} | model {model}")
    say(channel)
    if not selected:
        return
    say(f"{'thread':36} {'asst':>5} {'resp':>5} {'comp':>4} {'busy':5} {'phase':8} model | name | cwd")
    for s in sorted(selected, key=turn_count, reverse=True):
        name, same = names.get(s["thread_id"], ("", 0))
        name = name[:60]
        phase = "paused" if s["disarmed"] else s["phase"]
        if is_subagent(s):
            phase += "*"
        elif cfg.trigger == "cdp":
            name = name or "未命名"
        elif not name:
            name = "[NO-NAME]"
        elif same > 1:
            name += f" [NAME-NOT-UNIQUE ×{same}]"
        busy = "yes" if s["busy"] else "no"
        say(f"{s['thread_id']:36} {s['asst']:5} {s['resp']:5} {s['compacted']:4} {busy:5} {phase:8} "
            f"{s['model'] or '-'} | {name} | {s['cwd'] or ''}")
        status, hint = session_status(s, cfg, names)
        say(f"  {status}  {hint}")
        if policy.has_tokens(s) and policy.capacity(s, cfg) not in hint:
            say(f"  {policy.capacity(s, cfg)}")
    say("(* = sub-agent, counted only)")


_lock_handle = None


def try_lock(path, create=True):
    """获取非阻塞独占锁。返回的文件句柄关闭时由系统释放。"""
    for attempt in range(5):
        try:
            handle = open(path, "a+b" if create else "r+b")  # noqa: SIM115 - 调用方持有此锁直到显式关闭
            break
        except PermissionError:
            # Windows may deny opening a file between DeleteFile and final removal.
            # Only retry the open, never wait on an acquired lock or mask a real ACL error.
            if os.name != "nt" or attempt == 4:
                raise
            time.sleep(0.02)
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    return handle


def owns_monitor():
    return _lock_handle is not None


def monitor_running():
    if _lock_handle is not None:
        return True
    try:
        lock = try_lock(LOCK_FILE, create=False)
    except FileNotFoundError:
        return False
    if lock is None:
        return True
    lock.close()
    return False


def acquire_lock():
    global _lock_handle
    if _lock_handle is not None:
        return False
    _lock_handle = try_lock(LOCK_FILE)
    return _lock_handle is not None


def publish_config(args):
    """文件的第一个字节被锁定，后面只放当前监控参数，供另一个进程只读查询。"""
    _lock_handle.truncate(0)
    _lock_handle.write(b"\n" + json.dumps(vars(args), ensure_ascii=True).encode("ascii"))
    _lock_handle.flush()


def running_config():
    if not monitor_running():
        return None
    try:
        with open(LOCK_FILE, "rb", buffering=0) as src:
            src.seek(1)
            values = json.loads(src.read(65536))
    except (OSError, ValueError, RecursionError):
        return None
    defaults = vars(parse_args([]))
    if isinstance(values, dict):
        values.setdefault("resume_after_compact", False)  # 旧面板正在运行时仍可只读查看。
        values.setdefault("switch_threads", False)
        values.setdefault("allow_mouse_move", False)
        for key in ("threshold_mode", "context_percent", "urgent_percent", "reserve_tokens", "min_turn_responses",
                    "tool_grace", "workspace_recovery", "progress_timeout", "native_workers", "compact_subagents",
                    "alert_after", "notify", "doctor", "metrics", "json", "since_version", "since",
                    "set_native_limit", "remove_native_limit", "response_headroom"):
            values.setdefault(key, defaults[key])
        values.pop("cdp_port", None)  # 只读兼容旧监控的锁文件，绝不沿用旧端口。
    if not isinstance(values, dict) or values.keys() != defaults.keys():
        return None
    if not all(valid_field(values[k], default) for k, default in defaults.items()):
        return None
    if not all(isinstance(t, str) and THREAD_ID.fullmatch(t) for t in values["threads"]):
        return None
    if values["trigger"] not in TRIGGERS or values["stop"] or values["status"]:
        return None
    args = argparse.Namespace(**values)
    return None if config_error(args) else args


def release_lock():
    global _lock_handle
    if _lock_handle is None:
        return
    _lock_handle.close()
    # Windows 上已打开的文件不能删除，另一进程抢先获取锁时会保留该文件。
    if os.name == "nt":
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass
    _lock_handle = None


def request_stop():
    if acquire_lock():
        release_lock()
        say("Auto Compact is not running.")
        return 0
    say("Stopping Auto Compact...")
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        Path(STOP_FILE).touch()
        time.sleep(0.25)
        if acquire_lock():
            try:
                Path(STOP_FILE).unlink(missing_ok=True)
            finally:
                release_lock()
            say("Auto Compact stopped.")
            return 0
    say("Stop requested, still waiting for the monitor to exit.")
    return 1


def config_error(args):
    """锁文件里的运行参数和新启动时的参数使用相同的范围检查。"""
    if args.threshold < 1 or args.hard_cap < args.threshold:
        return "--hard-cap must be >= --threshold >= 1"
    if args.max_attempts < 1:
        return "--max-attempts must be >= 1"
    if not 1 <= args.context_percent <= args.urgent_percent <= 100:
        return "require 1 <= --context-percent <= --urgent-percent <= 100"
    if not 0 <= args.reserve_tokens <= policy.MAX_TOKENS:
        return "invalid --reserve-tokens"
    if not 0 <= args.response_headroom <= 1000:
        return "invalid --response-headroom"
    if not 1 <= args.native_workers <= 8 or not 1 <= args.min_turn_responses <= 1000:
        return "require --native-workers 1..8 and --min-turn-responses 1..1000"
    if (args.threshold_mode not in ("auto", "tokens", "count")
            or args.workspace_recovery not in ("off", "structured", "strict-text")):
        return "invalid monitoring mode"
    for key in ("poll", "idle_seconds", "retry_after", "give_up_retry_after", "blocked_retry",
                "stale_busy_seconds", "lookback_hours", "tool_grace", "progress_timeout", "alert_after"):
        value = getattr(args, key)
        zero_ok = key in ("idle_seconds", "stale_busy_seconds", "tool_grace", "alert_after")
        if not math.isfinite(value) or value < 0 or value > 1e12 or (not zero_ok and value == 0):
            return f"invalid time for --{key.replace('_', '-')}: {value}"
    return ""


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Codex 自动压缩 · 本机原生服务与桌面兼容通道", allow_abbrev=False)
    ap.add_argument("--threshold-mode", choices=("auto", "tokens", "count"), default="auto",
                    help="auto 优先使用上下文占用率，用量不可用时按次数判断")
    ap.add_argument("--context-percent", type=int, default=80, help="上下文触发百分比，默认 %(default)s")
    ap.add_argument("--response-headroom", type=int, default=5, help="自动模式下在次数紧急线前预留的响应数")
    ap.add_argument("--urgent-percent", type=int, default=92, help="上下文紧急百分比，默认 %(default)s")
    ap.add_argument("--reserve-tokens", type=int, default=0, help="剩余 token 不足此值时也紧急处理，0 关闭")
    ap.add_argument("--min-turn-responses", type=int, default=1, help="主动停止前本轮最少响应数")
    ap.add_argument("--tool-grace", type=float, default=3.0, help="工具结果返回后的保护秒数")
    ap.add_argument("--workspace-recovery", choices=("off", "structured", "strict-text"), default="structured",
                    help="默认仅识别结构化工作区错误。strict-text 另接受严格的直接报错")
    ap.add_argument("--progress-timeout", type=float, default=300.0, help="接续后没有执行证据的告警秒数")
    ap.add_argument("--native-workers", type=int, default=3, help="原生通道并行会话数（1 到 8）")
    ap.add_argument("--compact-subagents", action="store_true", help="只允许原生服务压缩已空闲的子代理")
    ap.add_argument("--alert-after", type=float, default=60.0, help="持续阻塞告警秒数")
    ap.add_argument("--notify", action="store_true", help="检测到异常时发出本地提示音")
    ap.add_argument("--threshold", type=int, default=80, help="助手消息数或模型响应数达到阈值后等候空闲，默认 %(default)s")
    ap.add_argument("--hard-cap", type=int, default=95, help="紧急日志阈值，默认 %(default)s")
    ap.add_argument("--poll", type=float, default=5.0, help="扫描间隔，默认 %(default)g 秒")
    ap.add_argument("--idle-seconds", type=float, default=20.0, help="会话空闲时间，默认 %(default)g 秒")
    ap.add_argument("--retry-after", type=float, default=180.0, help="触发后等待确认的时间，默认 %(default)g 秒")
    ap.add_argument("--max-attempts", type=int, default=3, help="累计尝试多少次后降低重试频率，默认 %(default)s")
    ap.add_argument("--give-up-retry-after", type=float, default=1800.0, help="降频后的重试间隔，默认 %(default)g 秒")
    ap.add_argument("--blocked-retry", type=float, default=60.0, help="界面条件不满足时的复查间隔，默认 %(default)g 秒")
    ap.add_argument("--stale-busy-seconds", type=float, default=1800.0, help="忙碌记录过期时间，默认 %(default)g 秒")
    ap.add_argument("--model-prefix", default="", help="模型名称前缀，默认监控所有模型；可用 * 或 all 明确表示全部")
    ap.add_argument("--lookback-hours", type=float, default=48.0, help="只扫描最近更新的会话，默认回溯 %(default)g 小时")
    ap.add_argument("--thread", dest="threads", action="append", default=[], help="仅监控给定的完整会话 ID，可重复")
    ap.add_argument("--trigger", choices=TRIGGERS, default="auto",
                    help="auto 优先使用实际托管会话的原生服务。native 仅原生，cdp 仅后台直连，ui 仅 Windows，none 仅计数")
    ap.add_argument("--resume-after-compact", action="store_true",
                    help="达到阈值时可中断任务，确认压缩后发送一次继续指令（仅持续监控）")
    ap.add_argument("--switch-threads", action="store_true", help="按 ID 切到目标会话，重新核对后操作（仅持续监控）")
    ap.add_argument("--allow-mouse-move", action="store_true", help="允许单纯移动鼠标，点击、拖拽、打字时仍会暂缓")
    ap.add_argument("--allow-keys", action="store_true", help="允许将已显示目标会话的 Codex 窗口切到前台")
    ap.add_argument("--dry-run", action="store_true", help="只模拟判断，不操作界面或保存状态")
    ap.add_argument("--once", action="store_true", help="只扫描一轮")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="只读查看计数")
    mode.add_argument("--doctor", action="store_true", help="只读检查控制服务与桌面通道")
    mode.add_argument("--metrics", action="store_true", help="读取本地轮换日志，按压缩请求统计耗时和趋势")
    ap.add_argument("--since-version", default="", help="统计从指定版本首次启动以来的记录")
    ap.add_argument("--since", default="", help="按本地日期筛选统计记录，格式 YYYY-MM-DD")
    mode.add_argument("--set-native-limit", type=int, metavar="TOKENS",
                      help="显式设置当前账号的 Codex 内置自动压缩阈值，保留用户已有配置")
    mode.add_argument("--remove-native-limit", action="store_true", help="仅移除本工具写入的原生阈值")
    ap.add_argument("--json", action="store_true", help="诊断或统计结果以 JSON 输出")
    mode.add_argument("--stop", action="store_true", help="停止本目录下当前账号的监控程序")
    args = ap.parse_args(argv)
    if args.since:
        try:
            datetime.strptime(args.since, "%Y-%m-%d")
        except ValueError:
            ap.error("--since 需要 YYYY-MM-DD 日期")
    if (args.since or args.since_version) and not args.metrics:
        ap.error("--since 和 --since-version 仅用于 --metrics")
    if args.json and not (args.metrics or args.doctor):
        ap.error("--json 仅用于 --metrics 或 --doctor")
    if any(not THREAD_ID.fullmatch(t) for t in args.threads):
        ap.error("--thread 需要完整的会话 ID，请用 --status 查看")
    args.threads = list(dict.fromkeys(t.lower() for t in args.threads))
    if args.once and args.resume_after_compact and args.trigger != "none" and not args.dry_run:
        ap.error("--resume-after-compact 需要持续监控，不能与 --once 一起操作界面")
    invalid = config_error(args)
    if invalid:
        ap.error(invalid)
    return args


def run_monitor(args, on_scan=None, cancel=None, refresh=None, retry_requests=None):
    Path(STOP_FILE).unlink(missing_ok=True)
    migration = []
    states = load_states(migration)
    if args.dry_run or args.trigger == "none":
        for st in states.values():
            st["dry_logged"] = False
    log(f"START threshold={args.threshold} hard-cap={args.hard_cap} trigger={args.trigger} profile={PROFILE.kind} "
        f"threshold_mode={args.threshold_mode} "
        f"poll={args.poll:g}s idle={args.idle_seconds:g}s dry_run={args.dry_run} resume={args.resume_after_compact} "
        f"switch={auto_switch(args)} mouse_move={args.allow_mouse_move} threads={args.threads or 'all'} version={VERSION}")
    if not args.once and args.trigger != "none" and not args.dry_run:
        mode = "允许切到已显示目标会话的窗口" if args.allow_keys else "请将目标会话保持在 Codex 前台"
        if auto_switch(args):
            mode = "将自动切换会话，允许移动鼠标" if args.allow_mouse_move else "键鼠空闲时会自动打开目标会话"
        if args.trigger in ("auto", "cdp"):
            channel, mode = channel_status(args)
            if getattr(channel, "plain", None):
                log("CHANNEL ui 主账号已普通启动，旧端口失效，按进程核对兼容窗口")
        model = args.model_prefix.strip()
        scope = f"{model} 模型" if model else "所有模型"
        say(f"正在监控{scope}。{mode}，输入框留空。按 Ctrl+C 停止。")
    dirty = False
    first_commit = bool(migration)  # Remove legacy excerpts even if no rollout changed.
    failed = False

    def stopping():
        return os.path.exists(STOP_FILE) or (cancel is not None and cancel.is_set())

    while not stopping():
        before = {path: st.copy() for path, st in states.items()}
        active, failed = scan_once(states, args, persist=True, cancel=cancel, retry_requests=retry_requests)
        if active is None:
            break
        if not args.dry_run and (first_commit or dirty or states != before):
            dirty = not save_states(states)
            first_commit = False
        if on_scan and not stopping():
            on_scan(active, failed, dirty)
        if args.once:
            break
        in_transition = any(st["resume_stage"] not in ("", "manual") or st["blocked_note"] == "OPENING-THREAD"
                            or policy.verifying(st) or (st["busy"] and not is_subagent(st) and interrupt_enabled(args)
                                and policy.reached(st, args, near=True)) for st in active.values())
        deadline = time.monotonic() + (min(args.poll, 1.0) if in_transition else args.poll)
        while not stopping():
            if refresh is not None and refresh.is_set():
                refresh.clear()
                break
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if refresh is not None:
                # 还原面板或按 F5 时立即刷新，同时保留外部停止信号的轮询。
                refresh.wait(min(0.5, left))
            elif cancel is not None:
                cancel.wait(min(0.5, left))
            else:
                time.sleep(min(0.5, left))
    log("STOP")
    return 1 if dirty or (args.once and failed) else 0


def ui_available():
    return bool(os.path.isfile(UI_SCRIPT) and shutil.which(powershell()))


def main(argv=None, on_scan=None, cancel=None, refresh=None, retry_requests=None):
    args = parse_args(argv)
    if args.metrics:
        report = monitor_health.summary(LOG_FILE, since=args.since, since_version=args.since_version)
        say(json.dumps(report, ensure_ascii=False) if args.json else monitor_health.describe(report))
        return int(bool(report["log_read_errors"]) or not report["since_version_found"])
    if args.doctor:
        loaded = app_server.probe(CODEX_DIR)
        try:
            _, _, _, limit, marker = native_config.inspect(CODEX_DIR)
            native_limit = limit if type(limit) is int else None
            configured = "managed" if marker else "existing" if limit is not None else "default"
        except (OSError, ValueError):
            configured, native_limit = "unknown", None
        endpoint = cdp_compact.discover(PROFILE.web_dir)
        desktop = channel_config(running_config() or args)
        checks = {"version": VERSION, "profile": PROFILE.kind, "sessions": os.path.isdir(SESSIONS),
                  "desktop_channel": desktop.trigger, "stale_port_ignored": bool(getattr(desktop, "plain", None)),
                  "native_connected": loaded is not None, "loaded_threads": len(loaded or ()),
                  "native_limit": native_limit, "native_config": configured, "uia_available": ui_available(),
                  "cdp_ready": bool(endpoint and cdp_compact.cdp_status(endpoint)["ok"]),
                  "monitor_running": monitor_running()}
        say(json.dumps(checks) if args.json else chr(10).join(f"{k} = {v}" for k, v in checks.items()))
        return int(not checks["sessions"])
    if args.set_native_limit is not None or args.remove_native_limit:
        try:
            if args.dry_run:
                say("模拟模式，未修改原生配置。")
            elif native_config.configure(CODEX_DIR, args.set_native_limit):
                say("已更新当前账号的 Codex 原生配置。请在空闲时重新启动客户端使配置生效。")
            else:
                say("原生配置无需更改。")
            return 0
        except (ValueError, OSError) as exc:
            say(f"配置未更新。{exc}")
            return 1
    if args.stop:
        return request_stop()
    if not os.path.isdir(SESSIONS):
        say(f"Codex sessions directory not found: {SESSIONS}")
        return 1
    if args.status:
        running = running_config()
        if running:
            # 不带额外选项时按正在运行的阈值、会话范围和模式显示。
            given = {a.split("=", 1)[0] for a in (sys.argv[1:] if argv is None else argv)}
            for key in ("threshold", "hard_cap", "idle_seconds", "stale_busy_seconds", "lookback_hours",
                        "context_percent", "urgent_percent", "threshold_mode", "response_headroom", "reserve_tokens",
                        "tool_grace", "min_turn_responses", "compact_subagents", "workspace_recovery", "progress_timeout",
                        "model_prefix", "threads", "trigger", "dry_run", "allow_keys", "resume_after_compact", "switch_threads",
                        "allow_mouse_move"):
                option = "--thread" if key == "threads" else "--" + key.replace("_", "-")
                if option not in given:
                    setattr(args, key, getattr(running, key))
        names = display_names()
        active, failed = scan_once(load_states(), args, names, act=False)
        print_status(active, names, args)
        return 1 if failed else 0
    if args.dry_run and args.once:
        states = load_states()
        for st in states.values():
            st["dry_logged"] = False
        _, failed = scan_once(states, args)
        return 1 if failed else 0
    if args.trigger == "ui" and not args.dry_run and not args.once and not ui_available():
        say("缺少 uia_compact.ps1 或 Windows PowerShell。可使用 --trigger none 仅计数。")
        return 1
    if not acquire_lock():
        say(f"another auto_compact.py is already running ({LOCK_FILE})")
        return 1
    try:
        publish_config(args)
        return run_monitor(args, on_scan=on_scan, cancel=cancel, refresh=refresh, retry_requests=retry_requests)
    except KeyboardInterrupt:
        log("STOP (interrupted)")
        return 0
    finally:
        try:
            Path(STOP_FILE).unlink(missing_ok=True)
        finally:
            release_lock()


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as e:  # noqa: BLE001 - 命令行顶层负责记录故障并返回非零退出码
        log(f"FATAL {e!r}")
        rc = 1
    sys.exit(rc)
