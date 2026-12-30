"""Decisions based on observed Codex events. No desktop access, file writes or raw transcript cache."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time

MAX_TOKENS = 10**10
MAX_PENDING = 256
MAX_HISTORY = 80
MAX_PLAN = 64
HOSTED = {"web_search_call", "image_generation_call", "file_search_call", "code_interpreter_call"}
TERMINAL = {"completed", "failed", "cancelled", "canceled", "interrupted", "declined"}
TOOL_ITEMS = {"CommandExecution", "FileChange", "McpToolCall", "DynamicToolCall", "WebSearch", "ImageGeneration"}
WORKSPACE_CODES = {"workspace_unavailable", "workspace_not_attached", "workspace_context_unavailable"}
# Legacy text matching is opt-in. Only accept a direct, complete failure report.
FAILURE = re.compile(
    r"(?:我)?(?:当前|目前|现在)?(?:确实)?无法访问(?:本地)?工作区(?:[及和与]部署环境)?"
    r"(?:[，,。]\s*(?:因此|所以)?(?:暂时)?(?:无法|不能)继续(?:执行)?(?:此|当前|这项)?(?:任务|操作)?)?[。.!！]?"
)
COMPLETION_CLAIM = re.compile(r"(?:任务|操作|工作|问题)?(?:均|全|全部|都)?已(?:经)?(?:完成|解决|处理完毕)|^(?:all )?done[.! ]*$", re.I)
READ_ONLY = {"read_file", "list_dir", "grep_files", "web_search", "view_image", "update_plan", "list_agents"}


def fields():
    return {
        "context_window": 0, "context_tokens": 0, "token_source": "", "token_gap": 0, "usage_tag": "",
        "turn_token_events": 0, "turn_messages": 0, "turn_start_count": 0, "turn_limit": False,
        "last_turn_id": "", "goal_created": 0, "pending_calls": [], "pending_events": [], "tool_uncertain": False,
        "last_tool_ns": 0, "last_tool_offset": 0, "tool_results": 0, "tool_history": [], "waiting_user": False,
        "plan_todo": [], "plan_done": [], "plan_total": 0, "request_marks": [], "last_claim": False,
        "workspace_signal": "", "workspace_ended_ns": 0, "skip_history": False,
        "checkpoint_done": [], "checkpoint_todo": [], "checkpoint_tools": [], "checkpoint_requests": [],
        "checkpoint_results": 0, "checkpoint_total": 0,
        "verification": "", "verify_turn": "", "verify_at": 0.0, "verify_activity_ns": 0,
        "verify_reason": "", "verify_progress": 0, "verify_repeat": False, "verify_claim": False,
        "verify_failed": False, "verify_started": False, "verify_user_seen": False,
        "alert_code": "", "alert_at": 0.0, "blocked_since": 0.0, "wait_since": 0.0,
        "read_error": "", "read_error_at": 0.0,
    }


def valid_cache(saved):
    for key, value in fields().items():
        if isinstance(value, list):
            values = saved.get(key, [])
            pattern = r"[0-9a-f]{32}:(?:[0-9a-f]{32})?" if key == "pending_calls" else r"[0-9a-f]{32}"
            if (not isinstance(values, list) or len(values) > MAX_PENDING
                    or any(not isinstance(x, str) or not re.fullmatch(pattern, x) for x in values)):
                return False
    return (saved.get("verification", "") in ("", "delivered", "executing", "progress", "review", "evidence")
            and saved.get("workspace_signal", "") in ("", "structured", "text")
            and saved.get("context_tokens", 0) <= MAX_TOKENS and saved.get("context_window", 0) <= MAX_TOKENS)


def digest(value):
    return hashlib.blake2s(value.encode("utf-8", "replace"), digest_size=16).hexdigest()


def number(value):
    return type(value) is int and 0 < value <= MAX_TOKENS


def clear_usage(st, *, window=False):
    st.update(context_tokens=0, token_gap=0, token_source="", usage_tag="", turn_token_events=0)
    if window:
        st["context_window"] = 0


def set_window(st, value):
    if value is None:
        return
    if not number(value):
        clear_usage(st, window=True)
    elif value != st["context_window"]:
        if st["context_window"]:
            clear_usage(st)
        st["context_window"] = value


def set_model(st, name):
    if isinstance(name, str) and name:
        if st["model"] and st["model"] != name:
            clear_usage(st, window=True)
        st["model"] = name


def usage(st, payload, event=False):
    """Only the latest response is a window sample. Cumulative and cached subtotals overlap."""
    if payload.get("turn_id") and st["turn_id"] and payload["turn_id"] != st["turn_id"]:
        return
    if payload.get("thread_id") and st["thread_id"] and payload["thread_id"] != st["thread_id"]:
        return
    info = payload.get("info") if event else payload
    if not isinstance(info, dict):
        return
    set_window(st, info.get("model_context_window"))
    sample = info.get("last_token_usage" if event else "usage")
    if sample is None and not event:
        sample = info.get("last_token_usage", info)
    used = 0
    if isinstance(sample, dict):
        used = sample.get("total_tokens")
        if used is None:
            inp, out = sample.get("input_tokens"), sample.get("output_tokens", 0)
            if number(inp) and type(out) is int and out >= 0:
                used = inp + out
    if not number(used):
        if not event:
            st["token_gap"] += 1
        return
    # A token_count notification can repeat on a rate limit refresh without a new inference.
    cumulative = info.get("total_token_usage")
    seq = cumulative.get("total_tokens") if isinstance(cumulative, dict) else None
    tag = digest(str((used, seq if number(seq) else None)))
    if event and st["busy"] and tag != st["usage_tag"] and st["turn_responses"] == 0:
        if st["usage_tag"] or st["turn_messages"] or st["turn_tools"]:
            st["turn_token_events"] += 1
    st.update(context_tokens=used, token_gap=0, token_source="token_count" if event else "usage", usage_tag=tag)


def has_tokens(st):
    return bool(st["context_window"] and st["context_tokens"] and st["token_gap"] < 2)


def ratio(st):
    return st["context_tokens"] * 100 / st["context_window"] if has_tokens(st) else None


def basis(st, cfg):
    mode = getattr(cfg, "threshold_mode", "auto")
    if mode != "count" and has_tokens(st):
        return "tokens"
    return "missing" if mode == "tokens" else "count"


def reached(st, cfg, *, urgent=False, near=False):
    if st["limit_hit"]:
        return True
    mode = basis(st, cfg)
    if mode == "tokens":
        # Some providers cap responses independently of tokens (e.g. 100 per session window).
        if getattr(cfg, "threshold_mode", "auto") == "auto":
            lead = 0 if urgent else getattr(cfg, "response_headroom", 5)
            if st["resp"] >= max(cfg.threshold, cfg.hard_cap - lead - (5 if near else 0)):
                return True
        threshold = getattr(cfg, "urgent_percent", 92) if urgent else getattr(cfg, "context_percent", 80)
        margin = getattr(cfg, "reserve_tokens", 0)
        return (ratio(st) >= max(1, threshold - (5 if near else 0))
                or bool(margin and st["context_window"] - st["context_tokens"] <= margin))
    if mode == "missing":
        return False
    threshold = cfg.hard_cap if urgent else cfg.threshold
    return max(st["asst"], st["resp"]) >= max(1, threshold - (5 if near else 0))


def capacity(st, cfg):
    if has_tokens(st):
        used, total = st["context_tokens"], st["context_window"]
        return f"最近上报 {used:,} / {total:,} token（{ratio(st):.1f}%），估计剩余 {max(0, total-used):,}"
    if basis(st, cfg) == "missing":
        return "缺少可靠的上下文用量，等待上报"
    return "缺少可靠的上下文用量，按次数判断"


def start_turn(st):
    st.update(turn_messages=0, turn_token_events=0, turn_start_count=max(st["asst"], st["resp"]), turn_limit=False,
              pending_calls=[], pending_events=[], tool_uncertain=False, last_tool_ns=0, last_tool_offset=0,
              tool_results=0, tool_history=[], waiting_user=False, plan_todo=[], plan_done=[], plan_total=0,
              request_marks=[], last_claim=False, workspace_signal="", workspace_ended_ns=0, skip_history=False)


def note_user(st, text):
    if not text or not isinstance(text, str):
        return
    mark = digest(text.strip())
    if st["request_marks"][-1:] != [mark]:
        st["request_marks"] = (st["request_marks"] + [mark])[-32:]
    if st["busy"]:
        # A user may steer a running turn. Require fresh model work after the latest instruction.
        st.update(turn_responses=0, turn_messages=0, turn_token_events=0, turn_limit=False, waiting_user=False)
    st.update(skip_history=False, workspace_signal="", last_claim=False)


def note_assistant(st, text):
    candidate = text.strip() if isinstance(text, str) and len(text) < 256 else ""
    if st["workspace_signal"] != "structured":
        st["workspace_signal"] = "text" if FAILURE.fullmatch(candidate) else ""
    st["last_claim"] = bool(COMPLETION_CLAIM.search(candidate))


def note_error(st, payload):
    error = payload.get("error")
    error = error if isinstance(error, dict) else payload
    code = error.get("code")
    if isinstance(code, str) and code in WORKSPACE_CODES and st["busy"]:
        st["workspace_signal"] = "structured"


def workspace_ok(st, cfg, now):
    mode = getattr(cfg, "workspace_recovery", "structured")
    signal = st["workspace_signal"]
    if (mode == "off" or not signal or st["last_claim"] or (signal == "text" and mode != "strict-text")
            or not st["workspace_ended_ns"] or not 0 <= now - st["workspace_ended_ns"] / 1e9 <= 60):
        return False
    if basis(st, cfg) == "tokens":
        enough = ratio(st) >= max(40, cfg.context_percent // 2)
    else:
        enough = basis(st, cfg) == "count" and max(st["asst"], st["resp"]) >= max(40, cfg.threshold // 2)
    cwd = st["cwd"]
    if not enough or not cwd or not os.path.isabs(cwd) or cwd.startswith(("//", "\\\\")):
        return False
    try:
        with os.scandir(cwd) as entries:
            next(entries, None)
    except (OSError, ValueError):
        return False
    return True


def plan(st, steps):
    if not isinstance(steps, list) or not steps or len(steps) > MAX_PLAN:
        return
    done, todo = [], []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("step"), str) or not step["step"].strip():
            return
        mark = digest(step["step"].strip())
        (done if step.get("status") == "completed" else todo).append(mark)
    st.update(plan_total=len(steps), plan_done=done, plan_todo=todo)


def tool_call(st, p, stamp):
    kind = p["type"]
    st["turn_tools"] += 1
    st.update(workspace_turn="", workspace_signal="", last_tool_ns=stamp, last_tool_offset=st["offset"])
    name = p.get("name") if isinstance(p.get("name"), str) else ""
    args = p.get("arguments", p.get("input", ""))
    if name == "update_plan":
        try:
            body = json.loads(args) if isinstance(args, str) else args
            if isinstance(body, dict):
                plan(st, body.get("plan"))
        except (ValueError, RecursionError):
            pass
    if name in ("request_user_input", "request_user_input_async"):
        st["waiting_user"] = True
    if kind in HOSTED and p.get("status") in ("completed", "failed"):
        if p["status"] == "completed":
            st["tool_results"] += 1
        return
    call_id = p.get("call_id") or p.get("id")
    if not isinstance(call_id, str) or not call_id or len(st["pending_calls"]) >= MAX_PENDING:
        st["tool_uncertain"] = True
        return
    key = digest(kind + ":" + call_id)
    if any(x.startswith(key + ":") for x in st["pending_calls"]):
        st["tool_uncertain"] = True
        return
    # Retain only fingerprints. The opaque exec wrapper can contain several non-idempotent actions.
    data = args if isinstance(args, str) else json.dumps(args, sort_keys=True)
    sig = digest(name + "\n" + data) if data and name not in READ_ONLY else ""
    st["pending_calls"] = st["pending_calls"] + [key + ":" + sig]
    if sig and verifying(st) and sig in st["checkpoint_tools"]:
        st["verify_repeat"] = True


def tool_output(st, p, stamp):
    call_id = p.get("call_id") or p.get("id")
    if not isinstance(call_id, str) or not call_id:
        st["tool_uncertain"] = True
        return False
    key = digest(p["type"][:-7] + ":" + call_id)
    row = next((x for x in st["pending_calls"] if x.startswith(key + ":")), None)
    if not row:
        return False
    st["pending_calls"] = [x for x in st["pending_calls"] if x != row]
    st.update(last_tool_ns=stamp, last_tool_offset=st["offset"])
    output = p.get("output")
    obj = output
    if isinstance(output, str) and len(output) <= 100000 and output.lstrip().startswith("{"):
        try:
            obj = json.loads(output)
        except (ValueError, RecursionError):
            pass
    obj = obj if isinstance(obj, dict) else {}
    if (obj.get("session_id") is not None or obj.get("status") in ("in_progress", "running", "pending")
            or isinstance(output, str) and re.search(r"Process running with session ID \d+", output)):
        # A detached subprocess can outlive the parent tool response. Wait for a real turn boundary.
        st["tool_uncertain"] = True
        return False
    if (output is None or p.get("status") in ("failed", "error", "cancelled") or p.get("is_error")
            or obj.get("error") or obj.get("isError") or obj.get("exit_code") not in (None, 0)
            or isinstance(output, str) and re.search(r"(?:exit code|Process exited with code)\s*:?\s*[1-9]", output, re.I)):
        return False
    sig = row.partition(":")[2]
    if sig:
        st["tool_history"] = (st["tool_history"] + [sig])[-MAX_HISTORY:]
    st["tool_results"] += 1
    return True


def tool_event(st, p, stamp):
    """Some clients also stream execution/approval events independently of response items."""
    kind = p.get("type", "")
    item = p.get("item")
    if kind in ("item_started", "item_completed") and isinstance(item, dict):
        if item.get("type") not in TOOL_ITEMS:
            return
        start = kind == "item_started"
        ident = item.get("id")
        label = item["type"]
        if item.get("status") in ("inProgress", "in_progress", "running"):
            start = True
    elif kind in ("exec_command_begin", "exec_command_end", "patch_apply_begin", "patch_apply_end",
                  "mcp_tool_call_begin", "mcp_tool_call_end", "web_search_begin", "web_search_end"):
        start = kind.endswith("_begin")
        ident = p.get("call_id")
        label = kind.rsplit("_", 1)[0]
    else:
        return
    st.update(workspace_signal="", workspace_turn="", last_tool_ns=stamp, last_tool_offset=st["offset"])
    if not isinstance(ident, str) or not ident:
        st["tool_uncertain"] = True
        return
    key = digest(label + ":" + ident)
    if start:
        if len(st["pending_events"]) >= MAX_PENDING:
            st["tool_uncertain"] = True
        elif key not in st["pending_events"]:
            st["pending_events"] = st["pending_events"] + [key]
    else:
        st["pending_events"] = [x for x in st["pending_events"] if x != key]


def tool_guard(st, cfg, now=None):
    if st["pending_calls"] or st["pending_events"]:
        return "TOOL-PENDING"
    if st["busy"] and (st["tool_uncertain"] or not st["turn_tools_known"]):
        return "TOOL-UNKNOWN"
    if st["busy"] and st["waiting_user"]:
        return "USER-WAIT"
    if st["busy"] and (st["turn_tools"] or st["last_tool_offset"]):
        last = st["last_tool_ns"] or st["mtime_ns"]
        if not last or (time.time() if now is None else now) - last / 1e9 < getattr(cfg, "tool_grace", 3):
            return "TOOL-GRACE"
    return ""


def stop_guard(st, cfg):
    reason = tool_guard(st, cfg)
    if reason:
        return reason
    required = getattr(cfg, "min_turn_responses", 1)
    if st["turn_start_count"] >= cfg.threshold:
        required = max(required, 2)
    if max(st["turn_responses"], st["turn_messages"], st["turn_token_events"]) < required:
        return "TURN-NEW"
    return ""


def capture(st):
    st.update(checkpoint_done=st["plan_done"], checkpoint_todo=st["plan_todo"],
              checkpoint_total=st["plan_total"], checkpoint_requests=st["request_marks"],
              checkpoint_tools=st["tool_history"], checkpoint_results=st["tool_results"],
              verification="", verify_turn="", verify_reason="", verify_progress=0,
              verify_repeat=False, verify_claim=False, verify_failed=False, verify_started=False,
              verify_user_seen=False, verify_activity_ns=0, verify_at=0.0)


def checkpoint_numbers(st):
    counts = (len(st["checkpoint_requests"]), len(st["checkpoint_done"]),
              len(st["checkpoint_todo"]), st["checkpoint_results"])
    if counts[0] <= 1 and not any(counts[1:]):
        return ""
    return ",".join(str(min(x, 999999)) for x in counts)


def resume_message(st, base):
    nums = checkpoint_numbers(st)
    if not nums:
        return base
    return (base + "\n接续检查点（用户输入、已完成计划项、待办计划项、已返回成功的工具调用）=" + nums
            + "。请逐项核对原始要求和计划，先验证已有结果，再执行缺项。提供验证结果，明确仍未完成或无法核实的部分。")


WATCHING = {"delivered", "executing", "progress"}


def verifying(st):
    return st["verification"] in WATCHING


def delivered(st):
    st.update(verification="delivered", verify_at=time.time(), verify_user_seen=True,
              verify_activity_ns=st["last_event_ns"], resume_confirmed=False)
    if st["busy"] and st["turn_id"]:
        st.update(verify_turn=st["turn_id"], verify_started=True)


def review(st, reason):
    st.update(verification="review", verify_reason=reason)


def progress(st, stamp, *, result=False, failed=False):
    if not verifying(st) or not st["busy"] or not st["verify_started"] or st["turn_id"] != st["verify_turn"]:
        return
    st.update(resume_confirmed=True, verify_activity_ns=max(stamp, st["verify_activity_ns"]), verify_at=time.time())
    if result:
        st["verify_progress"] += 1
    if result or failed:
        st["verify_failed"] = failed
    st["verification"] = "progress" if st["verify_progress"] else "executing"


def finish_verification(st, aborted=False):
    if not verifying(st):
        return
    unverified = set(st["checkpoint_todo"]) - set(st["plan_done"])
    if aborted:
        review(st, "RESUME-ABORTED")
    elif st["verify_repeat"]:
        review(st, "REPEATED-TOOL")
    elif unverified or st["plan_todo"]:
        review(st, "PLAN-INCOMPLETE")
    elif st["verify_failed"] or st["pending_calls"] or st["pending_events"] or st["tool_uncertain"]:
        review(st, "TOOL-UNVERIFIED")
    elif not st["verify_progress"]:
        review(st, "CLAIM-ONLY" if st["last_claim"] else "NO-PROGRESS")
    else:
        st.update(verification="evidence", verify_reason="")

