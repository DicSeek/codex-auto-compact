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
from contextlib import closing
from datetime import datetime
from pathlib import Path
from queue import Empty

import cdp_compact

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "1.0.0"
CODEX_DIR = os.path.abspath(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
SESSIONS = os.path.join(CODEX_DIR, "sessions")
STATE_FILE = os.path.join(HERE, "state.json")
LOG_FILE = os.path.join(HERE, "auto_compact.log")
LOCK_FILE = os.path.join(HERE, "daemon.lock")
STOP_FILE = os.path.join(HERE, "daemon.stop")
UI_SCRIPT = os.path.join(HERE, "uia_compact.ps1")
LIMIT_MARK = "session_turn_limit_exceeded"
THREAD_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
THREAD_SUFFIX = re.compile(r"(" + THREAD_ID.pattern + r")\.jsonl$", re.IGNORECASE)
LOG_LIMIT = 2 * 1024 * 1024
TRIGGERS = ("auto", "cdp", "ui", "none")
WORKSPACE_ERROR = re.compile(r"(?:当前)?无法访问(?:本地)?工作区(?:[及和与]部署环境)?")
BLOCKED = {
    "NO-WINDOW", "MINIMIZED", "NO-DOCUMENT", "HOME-SCREEN", "NOT-ON-SCREEN", "NO-COMPOSER",
    "COMPOSER-BUSY", "TURN-RUNNING", "NO-NAME", "NAME-NOT-UNIQUE", "NO-FOREGROUND", "NO-FOCUS",
    "NO-SEND-BUTTON", "SEND-UNKNOWN", "AMBIGUOUS", "SESSION-CHANGED", "STOP-REQUESTED", "USER-ACTIVE",
    "DUPLICATE-ROLLOUT", "ID-MISMATCH", "STATE-UNAVAILABLE", "TURN-NOT-RUNNING", "NO-STOP-BUTTON",
    "OPENING-THREAD", "OPEN-FAILED", "SWITCH-DRAFT", "SWITCH-UNAVAILABLE", "CDP-UNAVAILABLE",
    "CDP-NO-TARGET", "CDP-SWITCH-WAIT", "CDP-IDENTITY",
}

# CLI、控制面板和日志共用同一组可操作的提示。
HINTS = {
    "CDP-NO-TARGET": "侧栏未找到安全的会话入口，请展开项目或手动打开目标会话。不会刷新窗口",
    "CDP-SWITCH-WAIT": "已尝试切换一次，请手动打开目标会话。只复核，不再自动切换或刷新",
    "CDP-IDENTITY": "暂时无法核对当前输入框所属的会话，等待页面就绪或手动打开目标会话",
    "CDP-UNAVAILABLE": "请用后台模式启动 Codex，并检查 CDP 调试端口和对应账号",
    "NO-WINDOW": "请打开 Codex 桌面端", "MINIMIZED": "请还原 Codex 窗口",
    "NO-DOCUMENT": "等会话界面加载完成", "HOME-SCREEN": "请打开目标会话",
    "NOT-ON-SCREEN": "请打开目标会话", "NO-COMPOSER": "等待输入框可用",
    "COMPOSER-BUSY": "保留了草稿或附件，等待输入框清空", "TURN-RUNNING": "等待任务结束",
    "NO-NAME": "请为会话设置简短的唯一标题", "NAME-NOT-UNIQUE": "请给会话换一个唯一标题",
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
USER_TRIGGERS = {"composer", "resume_interrupted_task"}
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
        "path": path, "thread_id": None, "parent_thread_id": None, "agent_path": None,
        "cwd": None, "model": None, "session_meta_seen": False, "busy": False, "turn_id": None,
        "source_subagent": False, "identity_conflict": False, "invalid_lines": 0,
        "offset": 0, "file_id": 0, "mtime_ns": 0, "last_event_ns": 0, "tail_hash": "", "snapshot_size": 0,
        "asst": 0, "resp": 0, "compacted": 0, "limit_hit": False,
        "limit_logged": False, "over_logged": False, "dry_logged": False,
        "cap_logged": False, "gave_up_logged": False, "no_effect_logged": False,
        "blocked_note": "", "blocked_log_at": 0.0, "disarmed": False,
        "pending_compact": False, "text_only": 0, "fired_text_only": 0, "text_only_at": 0.0,
        "phase": "armed", "fired_at": 0.0, "fired_compacted": 0, "fired_offset": 0,
        "attempts": 0, "next_try_at": 0.0, "last_failure": "",
        "turn_user": False, "turn_responses": 0, "turn_trigger": "", "switch_at": 0.0,
        "cdp_switch_port": 0,
        "turn_tools": 0, "turn_tools_known": True, "last_asst_text": "",
        "workspace_recovered": False, "workspace_turn": "",
        "resume_stage": "", "resume_turn": "", "resume_at": 0.0, "resume_window": 0, "resume_title": "",
        "resume_confirmed": False, "stop_used": False, "menu_retried": False,
    }


def file_thread_id(path):
    match = THREAD_SUFFIX.search(os.path.basename(path))
    return match.group(1).lower() if match else None


def clear_cycle(st):
    # 即使有人提前接手，当前压缩窗口已经发出的停止操作也不能再执行一次。
    # 确认压缩后，切回原会话只为完成上一次接续，不占用下一次达标时的切换机会。
    if st["resume_stage"] in ("resuming", "sent") and st["compacted"] == st["resume_window"] + 1:
        st["cdp_switch_port"] = 0
    st.update(resume_stage="", resume_turn="", resume_at=0.0, resume_window=0, resume_title="",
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


def observe_user(st, content):
    st["workspace_turn"] = ""
    if not st["resume_stage"]:
        return
    text = content.strip() if isinstance(content, str) else ""
    if st["resume_stage"] == "confirming" and text.lower() == "/compact":
        return
    if st["resume_stage"] == "sent" and text == RESUME_TEXT:
        st["resume_confirmed"] = True
    # 收到继续指令即完成交接。若用户先发了新消息，也必须让位，不能再替用户发送。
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
    if event == "task_started":
        # 桌面端恢复任务时可能只有开始记录，没有用户消息。不能把它认作独立压缩。
        if stage == "confirming" and not st["busy"] and task_trigger(payload) not in USER_TRIGGERS:
            return
        if stage != "sent":
            clear_cycle(st)
        return
    if event not in ("turn_aborted", "task_complete"):
        return
    if turn and st["turn_id"] and turn != st["turn_id"]:
        return
    if stage == "stopping":
        if (event == "turn_aborted" and turn and turn == st["turn_id"] == st["resume_turn"]
                and payload.get("reason") in (None, "interrupted")):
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
    if "timestamp" in rec:
        st["last_event_ns"] = max(st["last_event_ns"], event_ns(rec["timestamp"]))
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
        # 较早的日志把派生关系放在 source.subagent.thread_spawn 内。
        source = p.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        st["source_subagent"] = subagent is not None or source == "subagent"
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if isinstance(spawn, dict) and not st["parent_thread_id"]:
            parent = spawn.get("parent_thread_id")
            if isinstance(parent, str):
                st["parent_thread_id"] = parent
    elif t == "turn_context" and isinstance(p.get("model"), str) and p["model"]:
        st["model"] = p["model"]
    elif t == "token_usage_record":
        st["resp"] += 1
        if st["busy"]:
            st["turn_responses"] += 1
        if not st["model"] and isinstance(p.get("model"), str):
            st["model"] = p["model"]
    elif t == "compacted":
        # 包括手动压缩。上一次窗口的冷却、失败和停用标记都在此结束。
        st.update(compacted=st["compacted"] + 1, asst=0, resp=0, limit_hit=False,
                  limit_logged=False, over_logged=False, dry_logged=False, pending_compact=False,
                  cap_logged=False, gave_up_logged=False, no_effect_logged=False, disarmed=False,
                  phase="armed", attempts=0, next_try_at=0.0, text_only_at=0.0, switch_at=0.0, resume_confirmed=False,
                  stop_used=False, menu_retried=False, workspace_recovered=False, workspace_turn="", cdp_switch_port=0,
                  turn_tools=st["turn_tools"] if st["busy"] else 0, last_asst_text="",
                  blocked_note="", blocked_log_at=0.0, last_failure="", text_only=0,
                  fired_at=0.0, fired_offset=0, fired_compacted=0, fired_text_only=0)
    elif t == "response_item" and str(p.get("type", "")).endswith("_call"):
        st["turn_tools"] += 1
        st["workspace_turn"] = ""
    elif t == "response_item" and p.get("type") == "message":
        role = p.get("role")
        if role == "assistant":
            st["asst"] += 1
            st["last_asst_text"] = message_text(p.get("content"))[:500]
            st["workspace_turn"] = ""
        elif role == "user":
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
            st.update(busy=True, turn_user=False, turn_responses=0, turn_trigger=task_trigger(p),
                      turn_tools=0, turn_tools_known=True, last_asst_text="", workspace_turn="")
            reset_window_wait(st)
            st["turn_id"] = p.get("turn_id") if isinstance(p.get("turn_id"), str) else None
        elif pt == "agent_message" and st["busy"]:
            st["last_asst_text"] = message_text(p.get("message"))[:500]
        elif pt in ("task_complete", "turn_aborted"):
            # 迟到的上一轮完成通知不能让新一轮变为空闲。
            if st["turn_id"] and p.get("turn_id") and p["turn_id"] != st["turn_id"]:
                return
            if st["busy"]:
                reset_window_wait(st)
            # 只为当前正常完成的回合留下候选。整批增量读完再判断，避免压缩已被接手的任务。
            st["workspace_turn"] = ""
            if (pt == "task_complete" and st["busy"] and not stage and not p.get("error")
                    and not st["pending_compact"] and st["turn_tools_known"] and not st["turn_tools"]
                    and not st["workspace_recovered"]):
                if isinstance(p.get("last_agent_message"), str) and p["last_agent_message"]:
                    st["last_asst_text"] = p["last_agent_message"][:500]
                if WORKSPACE_ERROR.search(st["last_asst_text"]):
                    st["workspace_turn"] = st["turn_id"] or f"completed@{st['offset']}"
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
        elif pt == "error" and LIMIT_MARK in str(p):
            st["limit_hit"] = True
        elif pt == "thread_settings_applied":
            settings = p.get("thread_settings")
            if isinstance(settings, dict) and isinstance(settings.get("model"), str) and settings["model"]:
                st["model"] = settings["model"]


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


def load_states():
    try:
        with open(STATE_FILE, encoding="utf-8-sig") as f:
            raw = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict):
        return {}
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
        # 旧缓存可能保留已确认接续的回切标记。只修复新窗口尚无计数或待办的确定情形。
        if (st["resume_confirmed"] and st["compacted"] and not st["resume_stage"] and not turn_count(st)
                and not st["limit_hit"] and not st["switch_at"] and not st["blocked_note"] and not st["last_failure"]):
            st["cdp_switch_port"] = 0
        if "stop_used" not in saved and st["resume_turn"] and st["resume_window"] == st["compacted"]:
            # 旧版已中断或结果待核对，升级后也只允许在下一次真实压缩后再次中断。
            st["stop_used"] = True
        if st["busy"] and any(k not in saved for k in ("turn_trigger", "last_event_ns", "turn_tools", "last_asst_text")):
            # 只重放旧游标之前的记录。游标之后可能已经有新工具调用、完成或中断，留给 advance 处理。
            replay = new_state(path)
            if "turn_tools" not in saved:
                st["turn_tools_known"] = False  # 补读失败时无法证明本轮零调用。
            try:
                with open(path, "rb") as stream:
                    read_records(replay, stream, min(st["offset"], os.fstat(stream.fileno()).st_size))
                    replay["tail_hash"] = tail_hash(stream, replay["offset"])
            except OSError:
                pass
            else:
                if (replay["busy"] and replay["turn_id"] == st["turn_id"] and replay["offset"] == st["offset"]
                        and (not st["tail_hash"] or replay["tail_hash"] == st["tail_hash"])
                        and replay["thread_id"] == st["thread_id"] and not replay["identity_conflict"]):
                    for key in ("turn_trigger", "turn_user", "turn_responses", "last_event_ns", "turn_tools", "last_asst_text"):
                        st[key] = replay[key]
                    st["turn_tools_known"] = not replay["invalid_lines"]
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
        write_json(STATE_FILE, states)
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


def run_ui(params):
    cmd = [powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", UI_SCRIPT, "-StopFile", STOP_FILE, *params]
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


def channel_config(cfg):
    """同一次扫描只选一个通道，已连上的 CDP 即使中途出错也不再执行 UIA。"""
    if cfg.trigger != "auto" or cfg.dry_run:
        return cfg
    channel = "cdp" if cdp_compact.port_open(cfg.cdp_port) else "ui"
    return argparse.Namespace(**{**vars(cfg), "trigger": channel})


def channel_status(cfg):
    """供状态和面板使用。在工作线程中探测一次，整张表共用同一结果。"""
    resolved = channel_config(cfg)
    if cfg.dry_run or cfg.trigger == "none":
        return resolved, "仅计数 · 不操作 Codex"
    if resolved.trigger == "ui":
        if cfg.trigger == "ui":
            return resolved, "兼容模式 · 已指定窗口自动化（UIA）"
        return resolved, f"兼容模式 · 未检测到 CDP :{cfg.cdp_port}，使用窗口自动化"
    info = cdp_compact.cdp_status(cfg.cdp_port)
    if info["ok"] and info["pages"]:
        return resolved, f"后台直连已就绪（CDP :{cfg.cdp_port} · 可移动鼠标或最小化）"
    return resolved, f"后台直连未就绪（CDP :{cfg.cdp_port}）· 请检查端口和 Codex 主窗口"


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
    issued = st.get("cdp_switch_port", 0)
    if issued and issued != cfg.cdp_port:
        return "CDP-UNAVAILABLE"
    code = cdp_compact.execute(st, action, port=cfg.cdp_port, stop_file=STOP_FILE,
                               switch=switch and not issued and switch_due(st), stopping=stopping)
    if code in ("OPENING-THREAD", "CDP-SWITCH-WAIT"):
        st["cdp_switch_port"] = cfg.cdp_port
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
    code, actual = run_ui(params)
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
        if cfg.trigger == "cdp":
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
    if code == "ACTION-UNCERTAIN":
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
    log(f"FIRED thread={tid} asst={st['asst']} resp={st['resp']} attempt={st['attempts']} "
        f"code={code} 已选择压缩，等待日志确认")


def interrupt_enabled(cfg):
    return (getattr(cfg, "resume_after_compact", False) and cfg.trigger in ("auto", "cdp", "ui")
            and not cfg.dry_run and not cfg.once)


def cycle_action(st, cfg):
    """仅返回下一步。中断和接续都只能由持有监控锁的持久扫描执行。"""
    if not interrupt_enabled(cfg) or st["identity_conflict"] or st["invalid_lines"] or st["pending_compact"]:
        return None
    if st["resume_stage"]:
        if st["busy"]:
            return None
        return {"compacting": "Compact", "resuming": "Resume"}.get(st["resume_stage"])
    ordinary = (st["turn_trigger"] in USER_TRIGGERS
                or (not st["turn_trigger"] and (st["turn_user"] or st["turn_responses"] >= 2)))
    if (not st["stop_used"] and st["busy"] and st["turn_id"] and st["phase"] == "armed" and ordinary
            and (turn_count(st) >= cfg.threshold or st["limit_hit"])):
        # 独立压缩也写 task_started，不能只凭窗口累计次数中断它。
        return "Stop"
    return None


def cycle_issue(st, now):
    stage = st["resume_stage"]
    if not stage or stage == "manual":
        return ""
    if (not st["resume_turn"] or not st["resume_title"] or st["invalid_lines"]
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


def menu_retry_key(st, cfg):
    """把一次人工确认绑定到界面上看到的那次中断。不会生成新的停止或直接发送。"""
    if (st["resume_stage"] != "manual" or st["last_failure"] not in ("NO-MENU", "ROW-NO-EFFECT")
            or not interrupt_enabled(cfg) or not st["stop_used"] or not st["resume_turn"] or not st["resume_title"]
            or st["busy"] or st["disarmed"] or st["pending_compact"] or st["text_only"] or st["invalid_lines"]
            or st["offset"] != st["snapshot_size"] or st["compacted"] != st["resume_window"]
            or not st["session_meta_seen"] or st["identity_conflict"] or is_subagent(st) or not eligible(st, cfg)
            or not st["thread_id"] or file_thread_id(st["path"]) != st["thread_id"]
            or (cfg.threads and st["thread_id"] not in cfg.threads)):
        return None
    return (st["thread_id"], st["resume_turn"], st["resume_title"], st["resume_at"], st["resume_window"],
            st["file_id"], st["mtime_ns"], st["offset"], st["tail_hash"])


def approve_menu_retry(st, cfg, approval, names):
    """只恢复停在菜单步骤的原任务。最后一条记录必须仍是那次明确中断。"""
    if not approval or menu_retry_key(st, cfg) != approval or not snapshot_current(st):
        return False
    if not binding_matches(st, channel_config(cfg), names):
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
            or payload.get("turn_id") != st["resume_turn"] or payload.get("reason") not in (None, "interrupted")
            or not snapshot_current(st)):
        return False
    st.update(resume_stage="compacting", resume_at=time.time(), next_try_at=0.0, blocked_note="", last_failure="",
              switch_at=0.0, phase="armed", menu_retried=True)
    log(f"MENU-APPROVED thread={st['thread_id']} 已核对原中断记录，本次只重试压缩菜单")
    return True


def title_hash(title):
    return hashlib.blake2s(title.encode("utf8"), digest_size=16).hexdigest()


def page_binding(st, cfg):
    return f"cdp:{cfg.cdp_port}:/local/{st['thread_id']}"


def binding_matches(st, cfg, names):
    if cfg.trigger == "cdp":
        return st["resume_title"] == page_binding(st, cfg)
    name, same = names.get(st["thread_id"], ("", 0))
    return bool(name and same == 1 and title_hash(name) == st["resume_title"])


def recover_workspace(st, cfg, names, now):
    """零工具回合只消费一次。原任务已结束，不请求停止，不跨过压缩确认。"""
    if not st["workspace_turn"] or st["offset"] != st["snapshot_size"]:
        return
    turn, st["workspace_turn"] = st["workspace_turn"], ""
    if (not interrupt_enabled(cfg) or st["busy"] or st["resume_stage"] or st["workspace_recovered"]
            or not st["turn_tools_known"] or st["turn_tools"] or not WORKSPACE_ERROR.search(st["last_asst_text"])
            or turn_count(st) < max(40, cfg.threshold // 2) or st["phase"] != "armed" or st["disarmed"]
            or st["pending_compact"] or st["identity_conflict"] or st["invalid_lines"] or is_subagent(st)):
        return
    cfg = channel_config(cfg)
    if cfg.trigger == "cdp":
        binding = page_binding(st, cfg)
    else:
        title, _ = (display_names() if names is None else names).get(st["thread_id"], ("", 0))
        binding = title_hash(title) if title else "pending"
    st.update(workspace_recovered=True, resume_stage="compacting", resume_turn=turn, resume_at=now,
              resume_window=st["compacted"], resume_title=binding, resume_confirmed=False,
              next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)
    log(f"WORKSPACE-RECOVERY thread={st['thread_id']} 检测到零工具调用的工作区假报错，启动自动压缩并继续")


def cycle_step(states, st, cfg, names, action, blocked, stopping):
    """一次扫描最多尝试一个动作。预先保存保守状态，程序崩溃后不重复停止或发消息。"""
    tid = st["thread_id"]
    cfg = channel_config(cfg)
    direct = cfg.trigger == "cdp"
    if st["resume_title"].startswith("cdp:") and (not direct or st["resume_title"] != page_binding(st, cfg)):
        # 已用精确路由绑定的交接不可在另一实例里按标题继续。
        blocked = blocked or "CDP-UNAVAILABLE"
    if direct:
        fingerprint = page_binding(st, cfg)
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
    now = time.time()
    if code in BLOCKED:
        delay = blocked_delay(st, cfg, code, cycle=True)
        if st["blocked_note"] != code or now - st["blocked_log_at"] >= 300:
            log(f"BLOCKED thread={tid} action={action} {code} {HINTS[code]}，{delay:g} 秒后复查")
            st["blocked_log_at"] = now
        st.update(next_try_at=now + delay, blocked_note=code, last_failure="")
        return None
    if action == "Stop" and code == "STOP-REQUESTED-UI":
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
        st.update(resume_stage="confirming", resume_title=fingerprint)
        mark_pending(st, now)
        log(f"FIRED thread={tid} 已选择压缩，确认成功后尝试继续")
    elif action == "Resume" and code == "RESUME-REQUESTED":
        st["resume_stage"] = "sent"
        log(f"RESUME-REQUESTED thread={tid} 已点击发送，等待继续指令写入")
    else:
        if action == "Stop":
            st["stop_used"] = True
        hold_cycle(st, code.partition(" ")[0] or "ACTION-UNCERTAIN")
        log(f"RESUME-HOLD thread={tid} action={action} code={code} 不自动重发，请核对会话")
        return False
    st.update(resume_at=now, next_try_at=0.0, blocked_note="", last_failure="", switch_at=0.0)
    return True


def decide(st, cfg, names, ready=None):
    tid = st["thread_id"]
    if not tid or not eligible(st, cfg):
        return
    if st["limit_hit"] and not st["limit_logged"]:
        st["limit_logged"] = True
        log(f"LIMIT-HIT thread={tid} asst={st['asst']} resp={st['resp']}")
    count = turn_count(st)
    if is_subagent(st):
        if count >= cfg.threshold and not st["over_logged"]:
            st["over_logged"] = True
            log(f"SUBAGENT counted only thread={tid} parent={st['parent_thread_id']} turns={count}")
        return

    now = time.time()
    if st["disarmed"]:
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
    if count < cfg.threshold and not st["limit_hit"]:
        return
    if st["identity_conflict"]:
        if now >= st["next_try_at"]:
            fire(st, cfg, names, "ID-MISMATCH")
        return
    if count >= cfg.hard_cap and not st["cap_logged"]:
        st["cap_logged"] = True
        log(f"URGENT thread={tid} turns={count} >= hard cap {cfg.hard_cap}")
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
    if st["busy"] and st["stop_used"]:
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
    return (lane, switching, st["limit_hit"], turn_count(st), activity_ns(st))


def scan_once(states, cfg, names=None, act=True, persist=False, cancel=None, retry_requests=None):
    """返回活跃会话和故障标记。开始操作前中断读取时返回 None，调用方丢弃这一轮。"""
    def stopping():
        return (cancel is not None and cancel.is_set()) or (
            act and not cfg.dry_run and os.path.exists(STOP_FILE))

    errors = []
    active = discover(states, cfg, errors.append, stopping if act else None)
    approval = None
    if act and persist and retry_requests is not None and interrupt_enabled(cfg) and owns_monitor():
        try:
            approval = retry_requests.get_nowait()
        except Empty:
            pass
    ready = []
    for st in active.values():
        if stopping():
            return None, bool(errors)
        try:
            previous = st["compacted"]
            stage = st["resume_stage"]
            known = st["session_meta_seen"]
            advance(st, stopping if act else None)
            if act:
                if stopping():
                    return None, bool(errors)
                if known and st["compacted"] > previous:
                    log(f"COMPACTED thread={st['thread_id']} 已确认压缩，开始重新计数")
                if stage == "stopping" and st["resume_stage"] == "compacting":
                    log(f"INTERRUPTED thread={st['thread_id']} 已确认原任务中断，准备压缩")
                elif stage == "sent" and st["resume_confirmed"]:
                    log(f"RESUMED thread={st['thread_id']} 已在原会话读到继续指令")
                elif stage and not st["resume_stage"]:
                    log(f"RESUME-END thread={st['thread_id']} stage={stage} 已有新进展，取消待执行动作")
                if st["workspace_turn"] and interrupt_enabled(cfg):
                    cfg = channel_config(cfg)
                decide(st, cfg, names, ready)
        except OSError as exc:
            errors.append(exc)
    if stopping():
        return None, bool(errors)
    for exc in errors[:3]:
        (log if act else say)(f"WARN 无法读取会话记录 {exc}")
    failed = bool(errors)
    if approval or ready:
        cfg = channel_config(cfg)
    if approval:
        targets = [s for s in active.values() if s["thread_id"] == approval[0]]
        if (not failed and len(targets) == 1 and approve_menu_retry(
                targets[0], cfg, approval, display_names() if names is None and cfg.trigger == "ui" else names)):
            ready.append(targets[0])
        else:
            log("MENU-CANCELLED 目标记录或标题已变化，已取消本次人工重试")
            failed = True
    if ready:
        counts = Counter(s["thread_id"] for s in active.values())
        switching = auto_switch(cfg)
        if failed or (switching and not persist):
            return active, failed
        if switching:
            # 等待刚发出的切换完成时，即使目标正处于复查间隔，也不能让另一会话抢走窗口。
            now = time.time()
            opening = [s for s in active.values() if s["switch_at"] and 0 <= now - s["switch_at"] < SWITCH_GRACE
                       and s["blocked_note"] in ("OPENING-THREAD", "USER-ACTIVE", "NO-COMPOSER", "NO-SEND-BUTTON")]
            if opening:
                owner = max(opening, key=lambda s: s["switch_at"])
                ready = [s for s in ready if s is owner]
        # 短暂保留当前交接的窗口。草稿、标题重复等长期阻塞不能拖住其他会话。
        if any(s["resume_stage"] in ("stopping", "sent") or (s["resume_stage"] in ("compacting", "resuming")
               and s["blocked_note"] in ("", "OPENING-THREAD", "USER-ACTIVE", "NO-MENU"))
               or (s["resume_stage"] == "confirming" and (s["blocked_note"] or s["resume_title"].startswith("cdp:")))
               for s in active.values()):
            # 不让其它达标会话在直连压缩期间切走窗口，避免完成时还要再切回来。
            ready = [s for s in ready if s["resume_stage"]]
        # 旧预筛会排除所有后台会话，启用自动切换时逐个核验并串行调度。
        skipped = {} if switching or cfg.trigger == "cdp" else offscreen_reasons(ready, names)
        for st in sorted(ready, key=lambda s: action_priority(s, cfg), reverse=True):
            if stopping():
                break
            tid = st["thread_id"]
            reason = "DUPLICATE-ROLLOUT" if counts[tid] > 1 else skipped.get(tid)
            if st["cdp_switch_port"] and (cfg.trigger != "cdp" or cfg.cdp_port != st["cdp_switch_port"]):
                reason = reason or "CDP-UNAVAILABLE"
            action = cycle_action(st, cfg)
            if action:
                if not persist or errors:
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
    direct = cfg.trigger == "cdp"
    age = now - activity_ns(st) / 1e9
    count = turn_count(st)
    name, same = names.get(st["thread_id"], ("", 0))
    if is_subagent(st):
        return "子代理", "子代理只统计次数，不会自动压缩。"
    if st["identity_conflict"]:
        return "标识不符", HINTS["ID-MISMATCH"]
    if not eligible(st, cfg):
        return "仅计数", "等待识别模型或匹配指定模型。"
    if st["disarmed"]:
        return "已暂停", "命令被当作普通消息处理。请手动选择压缩菜单，成功后会恢复。"
    if st["text_only"] > st["fired_text_only"]:
        return "观察中", "检测到 /compact 普通回复，正在等待压缩记录。"
    if st["offset"] < st["snapshot_size"]:
        return "写入中", "等待最后一行会话记录写完。"
    remaining = max(0, math.ceil(st["next_try_at"] - now))
    stage = st["resume_stage"]
    if stage == "manual" or cycle_issue(st, now):
        reason = HINTS.get(st["last_failure"], "未能确认操作结果，请检查会话")
        if menu_retry_key(st, cfg) and binding_matches(st, cfg, names):
            return "需手动确认", f"{reason}。如任务仍中断且未压缩，可在监控面板重试压缩并继续。"
        return "需手动确认", f"{reason}。如任务已中断，请确认压缩结果后手动继续。"
    if stage or cycle_action(st, cfg):
        if not interrupt_enabled(cfg):
            return "接续已关闭", "已暂停自动中断和接续，请检查原任务。"
        reason = st["blocked_note"] or st["last_failure"]
        if reason:
            return blocked_status(st, cfg, remaining)
        if stage == "stopping":
            return "等待中断", "已点击停止，正在核对原任务的中断记录。"
        if stage == "confirming":
            return "等待压缩", "已选择压缩，确认成功后才会发送继续指令。"
        if stage == "sent":
            return "等待接续", "已点击发送，等待继续指令写入。不会重复发送。"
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
    if st["busy"] and age < cfg.stale_busy_seconds:
        if interrupt_enabled(cfg) and (count >= cfg.threshold or st["limit_hit"]) and st["phase"] == "armed":
            if st["invalid_lines"]:
                return "等待结束", HINTS["INVALID-RECORD"]
            if not st["turn_id"]:
                return "等待结束", HINTS["NO-TURN-ID"]
            return "核对压缩状态", "可能正在单独压缩，暂不中断。等候压缩记录或普通任务标识。"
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
    if count < cfg.threshold and not st["limit_hit"]:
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
    defaults = vars(parse_args(["--cdp-port", str(cdp_compact.DEFAULT_PORT)]))
    if isinstance(values, dict):
        values.setdefault("resume_after_compact", False)  # 旧面板正在运行时仍可只读查看。
        values.setdefault("switch_threads", False)
        values.setdefault("allow_mouse_move", False)
        values.setdefault("cdp_port", cdp_compact.DEFAULT_PORT)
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
    if not cdp_compact.valid_port(args.cdp_port):
        return "--cdp-port 必须是 1 到 65535 之间的整数"
    if args.threshold < 1 or args.hard_cap < args.threshold:
        return "--hard-cap must be >= --threshold >= 1"
    if args.max_attempts < 1:
        return "--max-attempts must be >= 1"
    for key in ("poll", "idle_seconds", "retry_after", "give_up_retry_after", "blocked_retry",
                "stale_busy_seconds", "lookback_hours"):
        value = getattr(args, key)
        zero_ok = key in ("idle_seconds", "stale_busy_seconds")
        if not math.isfinite(value) or value < 0 or value > 1e12 or (not zero_ok and value == 0):
            return f"invalid time for --{key.replace('_', '-')}: {value}"
    return ""


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Codex 自动压缩 · Windows 桌面端", allow_abbrev=False)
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
                    help="默认 auto 优先后台直连，端口关闭时用 UIA。cdp 仅直连，ui 仅窗口自动化，none 仅计数")
    ap.add_argument("--cdp-port", type=int, default=os.getenv("CODEX_CDP_PORT") or cdp_compact.DEFAULT_PORT,
                    help="本机 Codex 调试端口，默认读取 CODEX_CDP_PORT 或使用 19222")
    ap.add_argument("--resume-after-compact", action="store_true",
                    help="达到阈值时可中断任务，确认压缩后发送一次继续指令（仅持续监控）")
    ap.add_argument("--switch-threads", action="store_true", help="按 ID 切到目标会话，重新核对后操作（仅持续监控）")
    ap.add_argument("--allow-mouse-move", action="store_true", help="允许单纯移动鼠标，点击、拖拽、打字时仍会暂缓")
    ap.add_argument("--allow-keys", action="store_true", help="允许将已显示目标会话的 Codex 窗口切到前台")
    ap.add_argument("--dry-run", action="store_true", help="只模拟判断，不操作界面或保存状态")
    ap.add_argument("--once", action="store_true", help="只扫描一轮")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="只读查看计数")
    mode.add_argument("--stop", action="store_true", help="停止本目录下的监控程序")
    args = ap.parse_args(argv)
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
    states = load_states()
    if args.dry_run or args.trigger == "none":
        for st in states.values():
            st["dry_logged"] = False
    log(f"START threshold={args.threshold} hard-cap={args.hard_cap} trigger={args.trigger} cdp_port={args.cdp_port} "
        f"poll={args.poll:g}s idle={args.idle_seconds:g}s dry_run={args.dry_run} resume={args.resume_after_compact} "
        f"switch={auto_switch(args)} mouse_move={args.allow_mouse_move} threads={args.threads or 'all'} version={VERSION}")
    if not args.once and args.trigger != "none" and not args.dry_run:
        mode = "允许切到已显示目标会话的窗口" if args.allow_keys else "请将目标会话保持在 Codex 前台"
        if auto_switch(args):
            mode = "将自动切换会话，允许移动鼠标" if args.allow_mouse_move else "键鼠空闲时会自动打开目标会话"
        if args.trigger in ("auto", "cdp"):
            mode = channel_status(args)[1]
        model = args.model_prefix.strip()
        scope = f"{model} 模型" if model else "所有模型"
        say(f"正在监控{scope}。{mode}，输入框留空。按 Ctrl+C 停止。")
    dirty = False
    failed = False

    def stopping():
        return os.path.exists(STOP_FILE) or (cancel is not None and cancel.is_set())

    while not stopping():
        before = {path: st.copy() for path, st in states.items()}
        active, failed = scan_once(states, args, persist=True, cancel=cancel, retry_requests=retry_requests)
        if active is None:
            break
        if not args.dry_run and (dirty or states != before):
            dirty = not save_states(states)
        if on_scan and not stopping():
            on_scan(active, failed, dirty)
        if args.once:
            break
        in_transition = any(st["resume_stage"] not in ("", "manual") or st["blocked_note"] == "OPENING-THREAD"
                            or (st["busy"] and not is_subagent(st) and interrupt_enabled(args)
                                and turn_count(st) >= max(1, args.threshold - 5)) for st in active.values())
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


def powershell():
    root = os.environ.get("SystemRoot")
    if root:
        return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return "powershell.exe"


def ui_available():
    return bool(os.path.isfile(UI_SCRIPT) and shutil.which(powershell()))


def main(argv=None, on_scan=None, cancel=None, refresh=None, retry_requests=None):
    args = parse_args(argv)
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
                        "model_prefix", "threads", "trigger", "dry_run", "allow_keys", "resume_after_compact", "switch_threads",
                        "allow_mouse_move", "cdp_port"):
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
