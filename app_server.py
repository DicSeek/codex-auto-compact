"""Local Codex App Server client. Never launch a server or load/resume a thread."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app_version import VERSION
from cdp_compact import THREAD, LocalWebSocket, _remaining, _Wire
from codex_profile import path_key, same_dir

DEADLINE = 4.0
ERRORS = (OSError, ValueError, RecursionError, subprocess.SubprocessError)


def control_path(home):
    return Path(home) / "app-server-control" / "app-server-control.sock"


def instance_key(home):
    path = control_path(home)
    stat = path.stat()
    key = f"{path_key(home)}:{stat.st_dev}:{stat.st_ino}:{stat.st_ctime_ns}"
    return hashlib.blake2s(os.fsencode(key), digest_size=16).hexdigest()


def codex_binary():
    # Do not resolve an executable from a user's project via Windows' implicit cwd search.
    for directory in os.get_exec_path():
        path = Path(directory.strip('"')) / 'codex.exe'
        if path.is_absolute() and path.is_file() and not same_dir(path.parent, Path.cwd()):
            return str(path)
    raise FileNotFoundError("codex.exe")


class _ControlWire(_Wire):
    """WebSocket over the private control socket, also on Python without AF_UNIX."""
    def __init__(self, home, deadline):
        self.port = 80  # Host header only. No TCP listener or connection.
        self.deadline = deadline
        self.buf = bytearray()
        self.child = None
        path = control_path(home)
        if hasattr(socket, "AF_UNIX"):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.sock.settimeout(_remaining(deadline))
                self.sock.connect(str(path))
            except BaseException:
                self.sock.close()
                raise
        else:
            self.child = subprocess.Popen(
                [codex_binary(), "app-server", "proxy", "--sock", str(path)],
                env={**os.environ, "CODEX_HOME": str(home)}, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            # A pipe has no socket timeout. This timer only terminates our short-lived proxy.
            self.timer = threading.Timer(max(0, deadline - time.monotonic()), self.child.kill)
            self.timer.daemon = True
            self.timer.start()

    def send(self, data):
        if self.child is None:
            return super().send(data)
        _remaining(self.deadline)
        self.child.stdin.write(data)
        self.child.stdin.flush()

    def recv(self):
        if self.child is None:
            return super().recv()
        _remaining(self.deadline)
        return self.child.stdout.read1(65536)

    def close(self):
        if self.child is None:
            return super().close()
        self.timer.cancel()
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait(timeout=1)
        self.child.stdout.close()
        try:
            self.child.stdin.close()
        except OSError:
            pass


class Rejected(ValueError):
    """No raw server error data belongs in the monitor log."""


class Client(LocalWebSocket):
    def __init__(self, home, timeout=DEADLINE):
        self.key = instance_key(home)
        self.home = home
        deadline = time.monotonic() + timeout
        super().__init__(_ControlWire(home, deadline), "/", deadline)
        self.changed = set()
        try:
            info = self.rpc("initialize", {"clientInfo": {"name": "codex-auto-compact", "version": VERSION}})
            reported = info.get("codexHome")
            if not isinstance(reported, str) or not os.path.isabs(reported) or not same_dir(reported, home):
                raise Rejected("wrong profile")
            self._send(1, b'{"method":"initialized","params":{}}')
        except BaseException:
            self.close()
            raise

    def rpc(self, method, params):
        self.sequence += 1
        request = {"id": self.sequence, "method": method, "params": params}
        self._send(1, json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
        while True:
            reply = self._message()
            if not isinstance(reply, dict):
                raise ValueError("bad message")  # noqa: TRY004 - malformed wire data, not a caller type error
            if "method" in reply:
                if "id" in reply:  # Never answer an approval, elicitation or tool request.
                    raise ValueError("unexpected server request")
                params = reply.get("params")
                if isinstance(params, dict) and isinstance(params.get("threadId"), str):
                    self.changed.add(params["threadId"])
                continue
            if type(reply.get("id")) is not int or reply["id"] != self.sequence:
                raise ValueError("bad request id")
            if "error" in reply:
                raise Rejected(method)
            if not isinstance(reply.get("result"), dict):
                raise ValueError("bad result")  # noqa: TRY004 - malformed wire data
            return reply["result"]

    def loaded(self):
        ids = set()
        cursor = None
        for _ in range(64):
            reply = self.rpc("thread/loaded/list", {"cursor": cursor, "limit": 200})
            batch = reply.get("data")
            if not isinstance(batch, list) or any(not isinstance(x, str) for x in batch):
                raise ValueError("bad thread list")
            ids.update(x.lower() for x in batch if THREAD.fullmatch(x.lower()))
            cursor = reply.get("nextCursor")
            if cursor is None:
                return ids
            if not isinstance(cursor, str) or len(cursor) > 2048:
                break
        raise ValueError("incomplete thread list")


def probe(home):
    """Return None on failure, a possibly empty set when ownership is known."""
    try:
        with Client(home, timeout=1.5) as client:
            return client.loaded()
    except ERRORS:
        return None


@dataclass(frozen=True)
class Result:
    code: str
    binding: str = ""
    turn: str = ""


def check_target(client, st, action, allow_child):
    tid = st["thread_id"]
    if tid not in client.loaded():
        return Result("NATIVE-NOT-LOADED")
    thread = client.rpc("thread/read", {"threadId": tid, "includeTurns": False}).get("thread")
    if not isinstance(thread, dict) or thread.get("id") != tid or thread.get("ephemeral") is not False:
        return Result("ID-MISMATCH")
    path, session = thread.get("path"), thread.get("sessionId")
    if (not isinstance(path, str) or not os.path.isabs(path) or not same_dir(path, st["path"])
            or not isinstance(session, str) or not session or thread.get("parentThreadId") and not allow_child):
        return Result("ID-MISMATCH")
    digest = hashlib.blake2s((client.key + tid + session).encode(), digest_size=16).hexdigest()
    binding = "native:" + digest
    if (st["resume_title"] not in ("", "pending", binding)
            or (action == "Compact" and st.get("fired_binding") and st["fired_binding"] != binding)):
        return Result("NATIVE-INSTANCE-CHANGED")
    status = thread.get("status")
    if not isinstance(status, dict) or status.get("type") not in ("active", "idle"):
        return Result("NATIVE-NOT-LOADED")
    if status.get("type") == "active" and status.get("activeFlags") != []:
        return Result("NATIVE-WAITING")
    if action == "Stop" and status["type"] != "active":
        return Result("TURN-NOT-RUNNING")
    if action != "Stop" and status["type"] != "idle":
        return Result("TURN-RUNNING")
    turns = client.rpc("thread/turns/list", {"threadId": tid, "itemsView": "notLoaded",
                                              "sortDirection": "desc", "limit": 1}).get("data")
    if not isinstance(turns, list) or len(turns) != 1 or not isinstance(turns[0], dict):
        return Result("NATIVE-STALE")
    last = turns[0]
    expected = st["turn_id"] if action == "Stop" else st["last_turn_id"]
    if not expected or last.get("id") != expected:
        return Result("NATIVE-STALE")
    if action == "Stop":
        if last.get("status") != "inProgress":
            return Result("NATIVE-STALE")
    elif last.get("status") not in ("completed", "interrupted", "failed"):
        return Result("NATIVE-STALE")
    if action == "ResumeGoal":
        goal = client.rpc("thread/goal/get", {"threadId": tid}).get("goal")
        if (not isinstance(goal, dict) or goal.get("threadId") != tid or goal.get("status") != "paused"
                or not st["goal_created"] or goal.get("createdAt") != st["goal_created"]):
            return Result("NO-MATCH")
    return Result("READY", binding)


def execute(home, st, action, message, guard, *, allow_child=False):
    """A request with uncertain outcome is never replayed or retried through the UI."""
    tid = st["thread_id"]
    if (not isinstance(tid, str) or not THREAD.fullmatch(tid) or st["identity_conflict"]
            or not os.path.basename(st["path"]).lower().endswith(tid + ".jsonl")
            or (allow_child and action != "Compact")):
        return Result("ID-MISMATCH")
    methods = {
        "Stop": ("turn/interrupt", {"turnId": st["turn_id"]}, "STOP-REQUESTED-UI"),
        "Compact": ("thread/compact/start", {}, "SELECTED"),
        "Resume": ("turn/start", {"input": [{"type": "text", "text": message, "text_elements": []}]}, "RESUME-REQUESTED"),
        "ResumeGoal": ("thread/goal/set", {"status": "active", "origin": "automatic"}, "RESUME-REQUESTED"),
    }
    method, args, success = methods[action]
    attempted = False
    try:
        with Client(home) as client:
            target = check_target(client, st, action, allow_child)
            if target.code != "READY":
                return target
            if instance_key(home) != client.key or tid in client.changed:
                return Result("SESSION-CHANGED")
            reason = guard()
            if reason:
                return Result(reason)
            attempted = True
            reply = client.rpc(method, {"threadId": tid, **args})
            if action == "Resume":
                turn = reply.get("turn")
                if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
                    return Result("ACTION-UNCERTAIN")
                return Result(success, target.binding, turn["id"])
            if action == "ResumeGoal":
                goal = reply.get("goal")
                if not isinstance(goal, dict) or goal.get("threadId") != tid or goal.get("status") != "active":
                    return Result("ACTION-UNCERTAIN")
            return Result(success, target.binding)
    except Rejected:
        return Result("NATIVE-REJECTED" if attempted else "NATIVE-INCOMPATIBLE")
    except ERRORS:
        return Result("ACTION-UNCERTAIN" if attempted else "NATIVE-UNAVAILABLE")

