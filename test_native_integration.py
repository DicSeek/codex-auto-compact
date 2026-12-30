"""Opt-in offline integration with an isolated Codex binary, control socket and loopback model."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import app_server
import auto_compact as ac
import monitor_health


class LocalModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests += 1
        number = self.server.requests
        if number == 2:
            self.server.waiting.set()
            self.server.unblock.wait(20)
        message = {"type": "message", "id": f"msg_{number}", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "Local fixture result.", "annotations": []}]}
        if number in (1, 4):
            plan = [{"step": "verify fixture", "status": "completed" if number == 4 else "in_progress"}]
            message = {"type": "function_call", "id": f"fc_{number}", "name": "update_plan",
                       "call_id": f"call_{number}", "arguments": json.dumps({"plan": plan}), "status": "completed"}
        response = {"id": f"resp_{number}", "object": "response", "status": "completed", "output": [message],
                    "usage": {"input_tokens": 1800, "output_tokens": 100, "total_tokens": 1900}}
        rows = [{"type": "response.created", "response": dict(response, status="in_progress", output=[])},
                {"type": "response.output_item.added", "item": dict(message, status="in_progress"), "output_index": 0},
                {"type": "response.output_item.done", "item": message, "output_index": 0},
                {"type": "response.completed", "response": response}]
        body = "".join("data: " + json.dumps(dict(row, sequence_number=i)) + "\n\n" for i, row in enumerate(rows)).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            if number != 2:
                raise


@unittest.skipUnless(os.getenv("AUTO_COMPACT_NATIVE_TEST") == "1", "opt in to the isolated local Codex CLI test")
class IsolatedAppServer(unittest.TestCase):
    @staticmethod
    def cleanup_directory(tmp):
        # Windows may briefly keep a directory handle after the test server exits.
        for attempt in range(81):
            try:
                tmp.cleanup()
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", 0) not in (5, 32, 33) or attempt == 80:
                    raise
                time.sleep(0.1)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="compact-")
        self.addCleanup(self.cleanup_directory, tmp)
        root = self.root = Path(tmp.name).resolve()
        self.home = home = root / "home"
        home.mkdir()
        model = self.model = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
        model.requests = 0
        model.waiting, model.unblock = threading.Event(), threading.Event()
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        def close_fixture():
            model.unblock.set()
            model.shutdown()
            worker.join(timeout=5)
            model.server_close()

        self.addCleanup(close_fixture)
        (home / "config.toml").write_text(f'''model_provider = "fixture"
model = "compact-local"
model_context_window = 200000
check_for_update_on_startup = false
[model_providers.fixture]
name = "Loopback Fixture"
base_url = "http://127.0.0.1:{model.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
[analytics]
enabled = false
''', encoding="utf8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "CODEX_"))}
        env.update(CODEX_HOME=str(home), HOME=str(root), USERPROFILE=str(root), NO_PROXY="127.0.0.1,localhost")
        # Keep background Git refreshes out of the fixture and its cleanup path.
        env.update(GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
        self.exe = app_server.codex_binary() if os.name == "nt" else shutil.which("codex")
        self.assertTrue(self.exe)
        self.env = env
        self.launch_isolated_server()
        isolated = patch.multiple(ac, CODEX_DIR=str(home), SESSIONS=str(home / "sessions"), STATE_FILE=str(root / "state.json"),
                                  LOCK_FILE=str(root / "daemon.lock"), STOP_FILE=str(root / "daemon.stop"),
                                  LOG_FILE=str(root / "offline.log"), PROFILE=ac.profile_for(home))
        isolated.start()
        self.addCleanup(isolated.stop)
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)

    def launch_isolated_server(self):
        self.assertEqual(Path(self.env["CODEX_HOME"]), self.root / "home")
        self.server = subprocess.Popen([self.exe, "app-server", "--listen", "unix://"], cwd=self.root, env=self.env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.addCleanup(self.close_isolated_server, self.server)
        deadline = time.monotonic() + 10
        while app_server.probe(self.home) is None:
            self.assertIsNone(self.server.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def close_isolated_server(self, server):
        if server.poll() is None:
            self.model.unblock.set()
            time.sleep(0.5)  # Allow the test process to finish flushing its rollout.
            server.terminate()
        server.wait(timeout=8)

    def test_native_interrupt_compact_resume_and_check_plan_across_restarts(self):
        self.exercise_cycle(lose_reply=False)

    def test_lost_resume_reply_then_isolated_server_restart_reads_proof_without_resending(self):
        self.exercise_cycle(lose_reply=True)

    def exercise_cycle(self, *, lose_reply):
        original = app_server.execute
        actions = []

        def execute(home, st, action, *args, **kwargs):
            if Path(home) != self.home:
                raise AssertionError("unexpected profile")
            actions.append(action)
            reply = original(home, st, action, *args, **kwargs)
            if lose_reply and action == "Resume" and reply.code == "RESUME-REQUESTED":
                raise TimeoutError("discard the successful reply before the monitor receives it")
            return reply

        isolated = patch.object(app_server, "execute", side_effect=execute)
        isolated.start()
        self.addCleanup(isolated.stop)
        block_ui = patch.object(ac, "run_ui", side_effect=AssertionError("no desktop actions in a native test"))
        blocked = block_ui.start()
        self.addCleanup(block_ui.stop)
        with app_server.Client(self.home, timeout=40) as owner:
            self.assertEqual(owner.loaded(), set())
            thread = owner.rpc("thread/start", {"cwd": str(self.root), "model": "compact-local", "modelProvider": "fixture",
                                               "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": False})["thread"]
            tid = thread["id"]
            self.assertIn(tid, owner.loaded())
            self.assertIn(self.home, Path(thread["path"]).parents)
            owner.rpc("turn/start", {"threadId": tid, "input": [{"type": "text", "text": "offline test"}]})
            self.assertTrue(self.model.waiting.wait(6))
            cfg = ac.parse_args(["--trigger", "auto", "--resume-after-compact", "--threshold-mode", "count",
                                 "--threshold", "1", "--tool-grace", "0", "--idle-seconds", "120", "--thread", tid])
            stages = []
            deadline = time.monotonic() + 16
            while True:
                states = ac.load_states()
                active, failed = ac.scan_once(states, cfg, {}, persist=True)
                self.assertTrue(ac.save_states(states))
                self.assertEqual(len(active), 1)
                st = next(iter(active.values()))
                stage = st["resume_stage"]
                if not stages or stage != stages[-1]:
                    stages.append(stage)
                if stage == "confirming":
                    self.model.unblock.set()
                if failed or st["verification"] in ("evidence", "review") or time.monotonic() > deadline:
                    break
                time.sleep(0.08)
            if lose_reply:
                self.assertTrue(failed)
                self.assertEqual(stages, ["stopping", "confirming", "manual"])
                self.assertTrue(st["receipt_pending"])
                self.assertEqual(st["last_failure"], "ACTION-UNCERTAIN")
                # Observe the temporary file on a copy, keeping the monitor's saved cursor untouched.
                probe = st.copy()
                while probe["verification"] != "evidence":
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.08)
                    ac.advance(probe)
            else:
                self.assertEqual(stages, ["stopping", "confirming", "sent", ""], st)

        if lose_reply:
            first = app_server.instance_key(self.home)
            self.close_isolated_server(self.server)
            self.assertIsNone(app_server.probe(self.home))
            self.launch_isolated_server()
            self.assertNotEqual(app_server.instance_key(self.home), first)
            for _ in range(3):
                states = ac.load_states()
                active, failed = ac.scan_once(states, cfg, {}, persist=True)
                self.assertFalse(failed)
                self.assertTrue(ac.save_states(states))
                st = next(iter(active.values()))
        self.assertEqual(actions, ["Stop", "Compact", "Resume"])
        self.assertEqual(st["compacted"], 1)
        self.assertTrue(st["resume_confirmed"])
        self.assertEqual(st["verification"], "evidence", st)
        self.assertEqual(len(st["checkpoint_todo"]), 1)
        self.assertEqual(st["plan_done"], st["checkpoint_todo"])
        self.assertEqual(self.model.requests, 5)
        log = Path(ac.LOG_FILE).read_text(encoding="utf8")
        sent = "RESUME-HOLD" if lose_reply else "RESUME-REQUESTED"
        for key in ("INTERRUPT-REQUESTED", "INTERRUPTED", "FIRED", "COMPACTED", sent, "RESUME-DELIVERED", "RESUMED"):
            self.assertEqual(log.count(f"] {key} thread="), 1)
        self.assertEqual(log.count("status=evidence"), 1)
        stats = monitor_health.summary(ac.LOG_FILE)
        self.assertEqual(stats["resume_requested"] + stats["resume_uncertain"], 1)
        self.assertEqual(stats["delivered"], 1)
        self.assertEqual(stats["execution_observed"], 1)
        self.assertEqual(stats["evidence"], 1)
        self.assertNotIn("offline test", Path(ac.STATE_FILE).read_text(encoding="utf8"))
        blocked.assert_not_called()

