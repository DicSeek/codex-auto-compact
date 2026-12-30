"""本机回环 HTTP/WS、会话恢复、通道切换与安全启动的离线测试。使用合成会话。"""

import base64
import contextlib
import hashlib
import io
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from unittest.mock import Mock, patch

import auto_compact as ac
import cdp_compact as cdp
import codex_launcher as launcher
import codex_profile as profiles
import control_panel as panel
from test_regressions import OTHER, TID, USAGE, encode
from test_reliability import IsolatedMonitor, header
from test_resume import ABORT, BEGIN_COMPACT, END_COMPACT, event, goal_events
from test_state import compacted, complete, msg, rec, started

ROUTE = "/local/" + TID
BROWSER_PATH = "/devtools/browser/" + TID
ERROR_TEXT = "当前无法访问工作区及部署环境，无法继续。"


def server_frame(data, opcode=1, final=True):
    n = len(data)
    size = bytes([n]) if n < 126 else (b"\x7e" + struct.pack("!H", n) if n < 65536 else b"\x7f" + struct.pack("!Q", n))
    return bytes([opcode | (128 if final else 0)]) + size + data


def client_frame(stream):
    head = stream.read(2)
    if not head:
        return 8, b""
    first, length = head
    if not first & 128 or not length & 128:
        raise AssertionError("client frame must be unfragmented and masked")
    length &= 127
    if length == 126:
        length = struct.unpack("!H", stream.read(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", stream.read(8))[0]
    mask = stream.read(4)
    return first & 15, bytes(b ^ mask[i % 4] for i, b in enumerate(stream.read(length)))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 2
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_GET(self):
        s = self.server
        if self.request_version != "HTTP/1.1" or self.headers.get("Host") != f"127.0.0.1:{s.server_port}":
            raise AssertionError("Chromium requires a local HTTP/1.1 request")
        try:
            s.requests.append(self.path)
            if self.path != BROWSER_PATH or self.headers.get("Upgrade") != "websocket":
                raise AssertionError(self.path)
            if s.http_status != 101:
                self.send_response(s.http_status)
                self.send_header("Connection", "close")
                self.end_headers()
                return
            key = self.headers["Sec-WebSocket-Key"]
            assert len(base64.b64decode(key)) == 16 and self.headers["Sec-WebSocket-Version"] == "13"
            guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            accept = base64.b64encode(hashlib.sha1((key + guid).encode()).digest()).decode()
            self.send_response(s.http_status)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "keep-alive, Upgrade")
            self.send_header("Sec-WebSocket-Accept", "bad" if s.bad_upgrade else accept)
            self.end_headers()
            self.close_connection = True
            sessions = {}
            while True:
                opcode, body = client_frame(self.rfile)
                if opcode == 8:
                    s.closes.append(body)
                    return
                if opcode == 10:
                    s.pongs.append(body)
                    if len(s.pongs) == 3:
                        s.pongs_received.set()
                    continue
                assert opcode == 1
                request = json.loads(body)
                method, params = request["method"], request["params"]
                session = request.get("sessionId")
                if method == "Target.getTargets":
                    assert session is None
                    result = {"targetInfos": s.targets}
                elif method == "Target.attachToTarget":
                    assert session is None and params.get("flatten") is True
                    target = params["targetId"]
                    assert target in s.routes
                    key = "session-" + str(len(sessions) + 1)
                    sessions[key] = target
                    result = {"sessionId": key}
                else:
                    assert session in sessions, "Page command needs a flat session on this browser socket"
                    result = s.dispatch(sessions[session], method, params)
                if result == "hang":
                    s.done.wait(1)
                    return
                if result == "disconnect":
                    return
                if isinstance(result, bytes):
                    self.wfile.write(result)
                    continue
                reply = {"id": request["id"], "result": result}
                if s.error:
                    reply = {"id": request["id"], "error": {"code": -1, "message": "simulated"}}
                if session is not None:
                    reply["sessionId"] = session
                    if s.cross_session:
                        wrong = dict(reply, sessionId="unrelated", result={"result": {"value": "wrong"}})
                        self.wfile.write(server_frame(json.dumps(wrong).encode()))
                data = json.dumps(reply, ensure_ascii=False).encode()
                if s.fragment:
                    split = max(1, data.find("压".encode()) + 1) if b"\xe5\x8e\x8b" in data else len(data) // 2
                    self.wfile.write(
                        server_frame(b'{"method":"Page.loadEventFired"}')
                        + server_frame(b'{"id":-1}')
                        + server_frame(data[:split], final=False)
                        + server_frame(b"probe", 9)
                        + server_frame(data[split:], 0)
                    )
                else:
                    self.wfile.write(server_frame(data))
        except (ConnectionError, TimeoutError):
            return


class LocalPage(ThreadingHTTPServer):
    """只模拟页面返回值，WebSocket 升级、掩码、分片、超时都走真实 TCP。"""

    def __init__(self):
        super().__init__((cdp.HOST, 0), Handler)
        self.routes = {"MAIN": ROUTE}
        self.targets = [self.target("MAIN")]
        self.entry = None
        self.pongs_received = threading.Event()
        self.http_status = 101
        self.requests = []
        self.cross_session = False
        self.endpoint = cdp.Endpoint(self.server_port, BROWSER_PATH)
        self.bad_upgrade = self.error = self.fragment = self.running = self.attached = False
        self.spa = "works"
        self.draft = self.effect = ""
        self.menu = self.send = True
        self.ops, self.clicks, self.calls, self.pongs, self.closes = [], [], [], [], []
        self.inject = self.hook = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def target(self, name):
        return {
            "type": "page",
            "url": "app://-/index.html",
            "title": "irrelevant",
            "targetId": name,
        }

    def finish(self):
        self.done.set()
        self.shutdown()
        self.thread.join(2)
        self.server_close()
        if hasattr(self, "failure"):
            raise self.failure

    def handle_error(self, request, client_address):
        import sys

        self.failure = sys.exc_info()[1]

    def dispatch(self, name, method, params):
        self.calls.append((name, method, params))
        if self.inject is not None:
            return self.inject
        if method == "Emulation.setFocusEmulationEnabled":
            return {}
        if method == "Input.insertText":
            self.draft += params["text"]
            if self.hook:
                self.hook()
            return {}
        if method != "Runtime.evaluate":
            raise AssertionError(method)
        expr = params["expression"]
        if expr == cdp._LOCATION:
            path = self.routes[name]
            value = {"path": path, "href": "app://-" + (path or "/index.html"), "active": path}
            if self.entry:
                value.update(path="/index.html", href=self.entry)
        elif expr.startswith(cdp._DOM + "("):
            args = json.loads(expr[len(cdp._DOM) + 1 : -1])
            self.ops.append(args["op"])
            value = self.dom(name, **args)
            if value == "disconnect":
                return value
        else:
            value = expr
        return {"result": {"value": value}}

    def dom(self, name, op, path, dest, marker, text):
        if self.routes[name] != path:
            return "SESSION-CHANGED"
        if op == "switch":
            if self.draft or self.attached:
                return "SWITCH-DRAFT"
            if not self.spa:
                return "CDP-NO-TARGET"
            if self.spa == "disconnect":
                return "disconnect"
            if self.spa == "works":
                self.routes[name] = dest
            return "SPA"
        if op == "release":
            return "OK"
        if op in ("settle", "clear"):
            if self.draft and self.draft != text:
                return "COMPOSER-BUSY"
            self.draft = ""
            if op == "settle":
                return self.effect or "SELECTED"
            return "OK"
        if op in ("stop", "focus", "verifyInput", "resumegoal") and (self.draft or self.attached):
            return "COMPOSER-BUSY"
        if op == "resumegoal":
            self.clicks.append("ResumeGoal")
            return "RESUME-REQUESTED"
        if op == "stop":
            if not self.running:
                return "TURN-NOT-RUNNING"
            self.clicks.append("Stop")
            self.running = False
            return self.effect or "STOP-REQUESTED-UI"
        if op in ("focus", "verifyInput"):
            return "TURN-RUNNING" if self.running else "READY"
        if op == "effect":
            return self.effect or "SELECTED"
        if self.draft != text:
            return "COMPOSER-BUSY"
        if op == "resume":
            if not self.send:
                return "WAIT-SEND"
            self.clicks.append("Resume")
            self.draft = ""
            return self.effect or "RESUME-REQUESTED"
        if op == "compact":
            if not self.menu:
                return "WAIT-MENU"
            self.clicks.append("Compact")
            if not self.effect:
                self.draft = ""
            return "CLICKED"
        raise AssertionError(op)


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.s = LocalPage()
        self.addCleanup(self.s.finish)
        self.port = self.s.server_port
        self.endpoint = self.s.endpoint

    def test_poll_scheduler_delay_keeps_last_definitive_observation(self):
        for status in ("WAIT-MENU", "ROW-STILL-OPEN", "ROW-NO-EFFECT"):
            check = Mock(return_value=status)
            with patch.object(cdp, "time") as clock:
                clock.monotonic.side_effect = [0.0, 0.0, 0.0, 0.36]
                self.assertEqual(cdp._poll(check, 0.35, {status}), status)
                check.assert_called_once()
                clock.sleep.assert_called_once()

    def test_status_filters_auxiliary_pages_and_redirects(self):
        for url in (
            "app://-/avatar-overlay",
            "app://-/spotlight?q=1",
            "devtools://devtools/bundled",
            "app://-/index.html?initialRoute=%2Favatar-overlay",
            "app://-/index.html#initialRoute=%2Fspotlight",
            "https://example.org/",
            "app://-/devtools",
        ):
            self.s.targets.append({"type": "page", "url": url})
        self.s.targets.append({"type": "worker", "url": "app://-/"})
        self.assertEqual(cdp.cdp_status(self.endpoint), {"ok": True, "pages": 1})
        with cdp.CDP(self.endpoint) as browser:
            self.assertEqual(cdp.pages(browser), ["MAIN"])
        self.assertEqual(self.s.requests, [BROWSER_PATH, BROWSER_PATH])
        self.s.http_status = 302
        self.assertFalse(cdp.cdp_status(self.endpoint)["ok"])
        with self.assertRaises(cdp.CDPError):
            cdp.CDP(self.endpoint)

    def test_reject_foreign_or_unsafe_ws_before_connection(self):
        with patch.object(cdp.socket, "create_connection") as connect:
            for value in [
                None,
                "",
                "ws://localhost:2222" + BROWSER_PATH,
                "ws://10.1.1.1:1234" + BROWSER_PATH,
                BROWSER_PATH.replace("/browser/", "/page/"),
                BROWSER_PATH + "?x=y",
                BROWSER_PATH + "\r\nBad: 1",
                BROWSER_PATH + "/../MAIN",
                BROWSER_PATH + "#",
            ]:
                with self.subTest(value=value), self.assertRaises(cdp.CDPError):
                    cdp.CDP(cdp.Endpoint(self.port, value))
            connect.assert_not_called()

    def test_real_masked_frames_fragmented_utf8_interleaved_ping_and_length_encodings(self):
        with cdp.CDP(self.endpoint) as browser:
            page = browser.attach("MAIN")
            self.s.fragment = self.s.cross_session = True
            for value in ("压缩", "x" * 800, "z" * 135000):
                self.assertEqual(page.evaluate(value), value)
        self.assertTrue(self.s.pongs_received.wait(2), self.s.pongs)
        self.assertEqual(self.s.pongs, [b"probe"] * 3)

    def test_invalid_upgrade_cdp_error_and_exception(self):
        self.s.bad_upgrade = True
        with self.assertRaises(cdp.CDPError):
            cdp.CDP(self.endpoint)
        self.s.bad_upgrade = False
        with cdp.CDP(self.endpoint) as browser:
            page = browser.attach("MAIN")
            self.s.error = True
            with self.assertRaises(cdp.CDPError):
                page.evaluate("42")
            self.s.error = False
            self.s.inject = {"exceptionDetails": {"text": "boom"}, "result": {"value": "ok"}}
            with self.assertRaises(cdp.CDPError):
                page.evaluate("42")

    def test_websocket_closes_malformed_frames_and_deadline(self):
        for data in [
            server_frame(b"\x03\xe8", 8),
            server_frame(b"x", 2),
            b"\x81\x7f" + struct.pack("!Q", cdp.MAX_MESSAGE + 1),
            server_frame(b"x", 9, False),
            server_frame(b"y", 0),
            b"\x81\x80",
            "hang",
        ]:
            self.s.inject = data
            with self.subTest(data=data), cdp.CDP(self.endpoint) as browser:
                page = browser.attach("MAIN")
                start = time.monotonic()
                with self.assertRaises(OSError):
                    page.evaluate("42", timeout=0.1)
                self.assertLess(time.monotonic() - start, 0.7)
        self.assertIn(b"\x03\xe8", self.s.closes)

    def test_closed_port_and_out_of_range(self):
        with socket.socket() as held:
            held.bind((cdp.HOST, 0))
            for value in (held.getsockname()[1], 0, 65536, -2, True, "19222"):
                with self.subTest(port=value), patch.object(cdp, "CONNECT_TIMEOUT", 0.04):
                    endpoint = cdp.Endpoint(value, BROWSER_PATH)
                    self.assertEqual(cdp.cdp_status(endpoint), {"ok": False, "pages": 0})

    def test_discovery_file_strictly_accepts_only_local_browser_paths(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / cdp.DISCOVERY_FILE
            self.assertIsNone(cdp.discover(root))
            self.assertFalse(cdp.discovery_present(root))
            good = f"{self.port}\n{BROWSER_PATH}"
            for value in (good, good + "\n", good.replace("\n", "\r\n") + "\r\n"):
                path.write_bytes(value.encode())
                self.assertEqual(cdp.discover(root), self.endpoint)
            for value in ("", "5000", "5000\n", "70000\n" + BROWSER_PATH, "0\n" + BROWSER_PATH,
                          "5a\n" + BROWSER_PATH, good + "\nother", good + "\r\nBad: 1", good + "?q", good + "#",
                          good + "a" * 1000, good + "\u4e2d", good.replace("browser", "page")):
                path.write_bytes(value.encode())
                self.assertTrue(cdp.discovery_present(root))
                self.assertIsNone(cdp.discover(root), value)

    def test_detached_session_cannot_complete_a_page_request(self):
        with cdp.CDP(self.endpoint) as browser:
            page = browser.attach("MAIN")
            self.s.inject = server_frame(json.dumps({"method": "Target.detachedFromTarget",
                                                      "params": {"sessionId": page.session}}).encode())
            with self.assertRaisesRegex(cdp.CDPError, "detached"):
                page.evaluate("42")


class ActionTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.s = LocalPage()
        self.addCleanup(self.s.finish)
        self.port = self.s.server_port
        self.cfg = ac.parse_args(["--resume-after-compact", "--switch-threads"])
        self.handshake = ac.PROFILE.web_dir / cdp.DISCOVERY_FILE
        self.handshake.parent.mkdir(parents=True)
        self.write_handshake()
        self.st = self.read()
        self.states = {self.st["path"]: self.st}
        short = patch.multiple(cdp, MENU_TIMEOUT=0.16, EFFECT_TIMEOUT=0.16)
        short.start()
        self.addCleanup(short.stop)

    def write_handshake(self, path=BROWSER_PATH):
        self.handshake.write_text(f"{self.port}\n{path}", encoding="ascii")

    def execute(self, action="Compact", **kwargs):
        return cdp.execute(self.st, action, endpoint=self.s.endpoint, stop_file=ac.STOP_FILE, **kwargs)

    def test_all_actions_and_focus_emulation(self):
        self.s.fragment = True
        self.s.running = True
        self.assertEqual(self.execute(), "TURN-RUNNING")
        self.assertEqual(self.execute("Stop"), "STOP-REQUESTED-UI")
        self.assertEqual(self.execute("Stop"), "TURN-NOT-RUNNING")
        self.assertEqual(self.execute(), "SELECTED")
        self.assertEqual(self.execute("Resume"), "RESUME-REQUESTED")
        self.assertEqual(self.s.clicks, ["Stop", "Compact", "Resume"])
        self.assertEqual(
            [p["text"] for _, m, p in self.s.calls if m == "Input.insertText"], ["/compact", ac.RESUME_TEXT]
        )
        self.assertEqual(
            [p["enabled"] for _, m, p in self.s.calls if m == "Emulation.setFocusEmulationEnabled"], [True, False] * 5
        )
        self.assertNotIn("Page.bringToFront", [m for _, m, _ in self.s.calls])
        self.ui.assert_not_called()

    def test_select_page_by_path_not_target_title(self):
        self.s.targets.append(self.s.target("OTHER"))
        self.s.routes["OTHER"] = ROUTE
        self.assertEqual(self.execute(), "AMBIGUOUS")
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.assertEqual(self.execute(), "SELECTED")
        self.assertEqual([n for n, m, _ in self.s.calls if m == "Input.insertText"], ["OTHER"])
        self.s.routes["OTHER"] = "/"
        self.assertEqual(self.execute(switch=True), "AMBIGUOUS")
        self.s.targets.clear()
        self.assertEqual(self.execute(switch=True), "NO-WINDOW")

    def test_auxiliary_renderer_with_generic_entry_never_receives_actions(self):
        self.s.targets.insert(0, self.s.target("overlay"))
        self.s.routes["overlay"] = "/avatar-overlay"
        self.assertEqual(self.execute(), "SELECTED")
        self.assertEqual([p["expression"] for n, m, p in self.s.calls if n == "overlay"], [cdp._LOCATION])
        self.s.targets.pop()
        self.s.routes["overlay"] = "/spotlight"
        self.assertEqual(self.execute(switch=True), "NO-WINDOW")
        self.assertEqual(self.s.clicks, ["Compact"])

    def test_static_entry_real_active_id_overrides_stale_launch_routes(self):
        for separator in ("?", "#"):
            self.s.entry = "app://-/index.html" + separator + "restoreLastRoute=1&initialRoute=%2Flocal%2F" + OTHER
            self.assertEqual(self.execute(), "SELECTED")
            self.s.entry = "app://-/index.html" + separator + "initialRoute=%2Flocal%2F" + TID
            self.s.routes["MAIN"] = "/local/" + OTHER
            self.assertEqual(self.execute(), "NOT-ON-SCREEN")
            self.s.routes["MAIN"] = ROUTE
        self.assertEqual(self.s.clicks, ["Compact", "Compact"])

    def test_conflicting_visible_composer_and_sidebar_never_switch_or_type(self):
        self.s.entry = "app://-/index.html?initialRoute=%2Flocal%2F" + TID
        self.s.routes["MAIN"] = None
        for action in ("Stop", "Compact", "Resume"):
            self.assertEqual(self.execute(action, switch=True), "CDP-IDENTITY")
        self.assertFalse(self.s.ops)
        self.assertFalse(self.s.clicks)
        self.assertTrue(all(m == "Runtime.evaluate" for _, m, _ in self.s.calls))

    def test_draft_and_attachment_block_actions_and_navigation(self):
        for draft, attached in [("  ", False), ("/compact", False), (ac.RESUME_TEXT, False), ("", True)]:
            self.s.draft, self.s.attached = draft, attached
            self.s.routes["MAIN"] = ROUTE
            for action in ("Stop", "Compact", "Resume"):
                self.assertEqual(self.execute(action), "COMPOSER-BUSY")
            self.s.routes["MAIN"] = "/local/" + OTHER
            self.assertEqual(self.execute(), "NOT-ON-SCREEN")
            self.assertEqual(self.execute(switch=True), "SWITCH-DRAFT")
            self.assertEqual(self.s.draft, draft)
        self.assertFalse(self.s.clicks)
        self.assertFalse(any(m in ("Page.navigate", "Input.insertText") for _, m, _ in self.s.calls))

    def test_spa_switch_only_then_recheck_visible_composer_next_scan(self):
        self.s.entry = "app://-/index.html?initialRoute=%2Flocal%2F" + OTHER
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.assertEqual(self.execute(switch=True), "OPENING-THREAD")
        self.assertEqual(self.s.ops, ["switch"])
        self.assertFalse(self.s.clicks)
        self.assertEqual(self.execute(), "SELECTED")
        self.assertFalse(any(m in ("Page.navigate", "Page.reload") for _, m, _ in self.s.calls))

    def test_missing_sidebar_never_reloads_a_static_entry(self):
        self.s.spa = False
        for separator in ("?", "#"):
            self.s.entry = "app://-/index.html" + separator + "initialRoute=%2Flocal%2F" + TID
            self.s.routes["MAIN"] = "/local/" + OTHER
            for _ in range(3):
                self.assertEqual(self.execute(switch=True), "CDP-NO-TARGET")
        self.assertTrue(all(m == "Runtime.evaluate" for _, m, _ in self.s.calls))
        self.assertFalse(self.s.clicks)

    def test_late_switch_or_user_takeover_never_repeats_a_sidebar_click(self):
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.s.entry = "app://-/index.html?initialRoute=%2Flocal%2F" + TID
        self.s.spa = "stalled"
        self.cfg.trigger = "cdp"
        self.cfg.idle_seconds = 0
        self.add(started(), msg("user", "run"), *([USAGE] * 81))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.st["blocked_note"], "OPENING-THREAD")
        self.assertTrue(self.st["cdp_switched"])
        self.add(complete())
        self.assertTrue(ac.save_states(self.states))
        states = ac.load_states()
        st = states[self.st["path"]]
        for _ in range(6):
            st.update(switch_at=time.time()-90, next_try_at=0)
            ac.scan_once(states, self.cfg, {}, persist=True)
            self.assertEqual(st["blocked_note"], "CDP-SWITCH-WAIT")
        self.assertEqual(self.s.ops, ["switch"])
        self.assertFalse(self.s.clicks)
        self.assertTrue(all(m == "Runtime.evaluate" for _, m, _ in self.s.calls))
        self.assertIn("手动打开", ac.session_status(st, self.cfg, {})[1])
        self.s.routes["MAIN"] = ROUTE
        st["next_try_at"] = 0
        ac.scan_once(states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.clicks, ["Compact"])
        self.assertEqual(self.s.ops.count("switch"), 1)
        ac.apply(st, compacted())
        self.assertFalse(st["cdp_switched"])

    def test_switch_unknown_result_survives_port_failure_and_blocks_uia(self):
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.s.spa = "disconnect"
        self.cfg.idle_seconds = 0
        self.add(*([USAGE] * 82))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.st["blocked_note"], "CDP-SWITCH-WAIT")
        self.st["next_try_at"] = 0
        self.handshake.unlink()
        with patch.object(ac, "ui_action", side_effect=AssertionError):
            ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertEqual(self.st["blocked_note"], "CDP-UNAVAILABLE")
        self.st["next_try_at"] = 0
        self.write_handshake()
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.ops.count("switch"), 1)
        self.assertFalse(self.s.clicks)

    def test_after_insert_guard_stop_size_time_route_and_user_edit(self):
        def change_stamp():
            new = self.st["mtime_ns"] + 1000000000
            os.utime(self.path, ns=(new, new))

        stop = Path(ac.STOP_FILE)
        for fn, expected in [
            (stop.touch, "STOP-REQUESTED"),
            (change_stamp, "SESSION-CHANGED"),
            (lambda: self.add(USAGE), "SESSION-CHANGED"),
            (lambda: self.s.routes.update(MAIN="/"), "SESSION-CHANGED"),
            (lambda: setattr(self.s, "draft", "/compact 用户编辑"), "COMPOSER-BUSY"),
        ]:
            with self.subTest(expected=expected):
                self.st = self.read()
                self.s.routes["MAIN"] = ROUTE
                self.s.draft = ""
                self.s.hook = fn
                self.assertEqual(self.execute(), expected)
                if expected == "COMPOSER-BUSY":
                    self.assertEqual(self.s.draft, "/compact 用户编辑")
                elif self.s.routes["MAIN"] == ROUTE:
                    self.assertEqual(self.s.draft, "")
                else:
                    self.assertEqual(self.s.draft, "/compact")
                self.assertFalse(self.s.clicks)
                stop.unlink(missing_ok=True)

    def test_stale_snapshot_or_stop_before_connect(self):
        stop = Path(ac.STOP_FILE)
        with patch.object(cdp, "pages", side_effect=AssertionError("no CDP")):
            stop.touch()
            self.assertEqual(self.execute(), "STOP-REQUESTED")
            stop.unlink()
            self.add(USAGE)
            self.assertEqual(self.execute("Stop"), "SESSION-CHANGED")
            self.st["thread_id"] = OTHER
            self.assertEqual(self.execute(), "ID-MISMATCH")

    def test_no_menu_no_effect_or_disabled_send_cleans_only_own_command(self):
        for code in ("ROW-STILL-OPEN", "ROW-NO-EFFECT"):
            self.s.effect = code
            self.assertEqual(self.execute(), code)
            self.assertEqual(self.s.draft, "")
        self.s.menu = self.s.send = False
        self.assertEqual(self.execute(), "NO-MENU")
        self.assertEqual(self.execute("Resume"), "SEND-UNKNOWN")
        self.assertEqual(self.s.clicks, ["Compact", "Compact"])
        self.assertEqual(self.s.ops.count("clear"), 2)
        self.assertEqual(self.s.ops.count("settle"), 2)
        self.assertEqual(self.s.draft, "")

    def test_only_acknowledged_click_allows_timeout_recheck_without_a_second_click(self):
        original = cdp._dom

        def slow_check(page, op, path, **kwargs):
            if op == "effect":
                raise TimeoutError("renderer busy")
            return original(page, op, path, **kwargs)

        with patch.object(cdp, "_dom", side_effect=slow_check):
            for code in ("ROW-STILL-OPEN", "ROW-NO-EFFECT", ""):
                self.s.effect = code
                self.assertEqual(self.execute(), code or "SELECTED")
                self.assertEqual(self.s.draft, "")
        self.assertEqual(self.s.ops.count("settle"), 3)
        self.assertEqual(self.s.clicks, ["Compact"] * 3)

    def test_cleanup_observes_late_success_or_user_edit_without_blind_retry(self):
        original = self.s.dom

        def late_change(name, **args):
            if args["op"] == "settle":
                self.s.draft = replacement
                self.s.effect = ""
            return original(name, **args)

        with patch.object(self.s, "dom", side_effect=late_change):
            for replacement, expected in (("", "SELECTED"), ("用户内容", "ACTION-UNCERTAIN")):
                self.s.effect = "ROW-STILL-OPEN"
                self.assertEqual(self.execute(), expected)
                self.assertEqual(self.s.draft, replacement)
        self.assertEqual(self.s.clicks, ["Compact"] * 2)

    def test_ambiguous_click_result_never_repeats_or_falls_back(self):
        self.cfg.trigger = "cdp"
        self.s.effect = "disconnect"
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 80))
        _, failed = ac.scan_once(self.states, self.cfg, persist=True)
        self.assertTrue(failed)
        self.assertEqual(self.st["resume_stage"], "manual")
        self.assertEqual(self.st["last_failure"], "ACTION-UNCERTAIN")
        saved = ac.load_states()
        self.assertTrue(saved[self.st["path"]]["stop_used"])
        ac.scan_once(saved, self.cfg, persist=True)
        self.assertEqual(self.s.clicks, ["Stop"])
        self.ui.assert_not_called()

    def test_compact_click_then_route_change_or_missing_editor_never_retries(self):
        for code in ("SESSION-CHANGED", "NO-COMPOSER", "AMBIGUOUS", "disconnect"):
            with self.subTest(code=code):
                self.s.draft = ""
                self.s.effect = code
                self.assertEqual(self.execute(), "ACTION-UNCERTAIN")
                self.assertEqual(self.s.draft, "/compact")
        self.assertNotIn("clear", self.s.ops)
        self.assertEqual(self.s.clicks, ["Compact"] * 4)

    def test_user_edit_between_focus_and_insert_survives_without_input(self):
        original = self.s.dom

        def user_edit(name, **args):
            result = original(name, **args)
            if args["op"] == "focus":
                self.s.draft = "用户已接手"
            return result

        with patch.object(self.s, "dom", side_effect=user_edit):
            for action in ("Compact", "Resume"):
                self.s.draft = ""
                self.assertEqual(self.execute(action), "COMPOSER-BUSY")
                self.assertEqual(self.s.draft, "用户已接手")
        self.assertFalse(self.s.clicks)
        self.assertFalse(any(method == "Input.insertText" for _, method, _ in self.s.calls))

    def test_auto_unnamed_duplicate_and_unavailable_db_skip_uia(self):
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        with patch.object(ac, "display_names", side_effect=AssertionError("no DB")):
            ac.scan_once(self.states, self.cfg, persist=True)
            self.assertEqual(self.st["resume_stage"], "stopping")
            self.assertIn(self.s.endpoint.fingerprint, self.st["resume_title"])
            self.assertNotIn(BROWSER_PATH, self.state.read_text(encoding="utf8"))
            self.add(ABORT)
            ac.scan_once(self.states, self.cfg, {TID: ("duplicate", 2)}, persist=True)
            self.assertEqual(self.st["resume_stage"], "confirming")
            self.add(BEGIN_COMPACT, compacted(), END_COMPACT)
            ac.scan_once(self.states, self.cfg, {}, persist=True)
            self.assertEqual(self.st["resume_stage"], "sent")
            self.add(started(), msg("user", ac.RESUME_TEXT))
            ac.scan_once(self.states, self.cfg, persist=True)
            self.assertFalse(self.st["resume_confirmed"])
            self.assertEqual(self.st["verification"], "delivered")
            self.add(USAGE)
            ac.scan_once(self.states, self.cfg, persist=True)
            self.assertTrue(self.st["resume_confirmed"])
            self.assertEqual(self.s.clicks, ["Stop", "Compact", "Resume"])
            self.assertIn("已就绪", ac.channel_status(self.cfg)[1])

    def test_auto_cdp_plain_compact_no_switch_or_visible_title_prefilter(self):
        self.cfg = ac.parse_args(["--idle-seconds", "0", "--threshold", "1"])
        self.other.write_bytes(header(OTHER) + encode(USAGE))
        with patch.object(ac, "display_names", side_effect=AssertionError):
            ac.scan_once(self.states, self.cfg, persist=True)
            self.assertEqual(self.st["phase"], "fired")
            self.assertEqual(self.s.clicks, ["Compact"])
            self.assertFalse(any(m == "Page.navigate" for _, m, _ in self.s.calls))
            self.assertNotIn("标题", ac.session_status(self.st, self.cfg, {})[0])
            self.assertIn("CDP", ac.channel_status(self.cfg)[1])

    def test_auto_unusable_open_port_does_not_operate_a_different_window(self):
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        self.s.http_status = 503
        with patch.object(ac, "ui_action", side_effect=AssertionError):
            ac.scan_once(self.states, self.cfg, self.names, persist=True)
            self.assertEqual(self.st["blocked_note"], "CDP-UNAVAILABLE")
            self.assertFalse(self.st["stop_used"])
            self.assertIn("未就绪", ac.channel_status(self.cfg)[1])

    def test_auto_missing_file_falls_back_and_forced_cdp_does_not(self):
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        self.ui.side_effect = None
        self.ui.return_value = ("STOP-REQUESTED-UI", self.names[TID][0])
        self.handshake.unlink()
        with patch.object(cdp.socket, "create_connection", side_effect=AssertionError):
            self.cfg.trigger = "cdp"
            ac.scan_once(self.states, self.cfg, {}, persist=True)
            self.ui.assert_not_called()
            self.assertEqual(self.st["blocked_note"], "CDP-UNAVAILABLE")
            self.assertEqual(self.st["attempts"], 0)
            self.cfg.trigger = "auto"
            self.st["next_try_at"] = 0.0
            ac.scan_once(self.states, self.cfg, self.names, persist=True)
            self.ui.assert_called_once()
            self.assertIn("-SwitchThread", self.ui.call_args.args[0])
            self.assertIn("兼容模式", ac.channel_status(self.cfg)[1])
            self.assertTrue(self.st["stop_used"])

    def test_goal_pause_and_resume_across_cdp_switch_and_restart(self):
        self.s.running = True
        self.s.routes["MAIN"] = "/local/" + OTHER

        def scan(*events):
            self.add(*events)
            active, failed = ac.scan_once(self.states, self.cfg, {}, persist=True)
            self.assertFalse(failed)
            self.assertTrue(ac.save_states(active))
            self.states = ac.load_states()
            return self.states[str(self.path)]

        st = scan(event("task_started", turn_attribution={"turn_trigger": "goal"}), *([USAGE] * 79))
        self.assertEqual(st["blocked_note"], "OPENING-THREAD")
        st["next_try_at"] = 0
        self.assertEqual(scan()["resume_stage"], "stopping")
        self.assertEqual(scan(*goal_events("paused"), ABORT)["resume_stage"], "confirming")
        self.assertEqual(scan(BEGIN_COMPACT, compacted())["resume_stage"], "resuming")
        self.s.draft = "草稿"
        st = scan(END_COMPACT)
        self.assertEqual(st["blocked_note"], "COMPOSER-BUSY")
        st["next_try_at"] = 0
        self.s.draft = ""
        self.assertEqual(scan()["resume_stage"], "sent")
        self.assertFalse(scan(*goal_events("active"))["resume_confirmed"])
        self.assertTrue(scan(event("task_started", "goal-next"), USAGE)["resume_confirmed"])
        self.assertEqual(self.s.clicks, ["Stop", "Compact", "ResumeGoal"])
        self.assertEqual([p["text"] for _, m, p in self.s.calls if m == "Input.insertText"], ["/compact"])

    def test_cdp_cycle_is_bound_to_browser_even_on_same_port_after_restart(self):
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        ac.scan_once(self.states, self.cfg, persist=True)
        self.handshake.unlink()
        self.add(ABORT)
        ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertEqual(self.st["blocked_note"], "CDP-UNAVAILABLE")
        self.assertEqual(self.st["resume_stage"], "compacting")
        self.write_handshake("/devtools/browser/" + OTHER)
        self.cfg.trigger = "cdp"
        self.st["next_try_at"] = 0
        waiting = self.st.copy()
        with patch.object(cdp, "execute", side_effect=AssertionError("wrong browser")):
            ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertEqual((self.st["resume_stage"], self.st["last_failure"]), ("manual", "CDP-INSTANCE-CHANGED"))
        self.assertEqual(self.s.clicks, ["Stop"])
        self.write_handshake()
        self.st.update(waiting)
        ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertEqual(self.s.clicks, ["Stop", "Compact"])

    def test_cdp_switch_and_revalidate_on_next_scan(self):
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.cfg.trigger = "cdp"
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.st["blocked_note"], "OPENING-THREAD")
        self.assertFalse(self.s.clicks)
        self.st["next_try_at"] = 0
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.clicks, ["Stop"])

    def test_return_to_resume_does_not_consume_the_next_threshold_switch(self):
        self.cfg.trigger = "cdp"
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 79))

        def scan(*events):
            self.add(*events)
            active, failed = ac.scan_once(self.states, self.cfg, {}, persist=True)
            self.assertFalse(failed)
            self.assertTrue(ac.save_states(active))
            self.states = ac.load_states()
            return self.states[str(self.path)]

        self.assertEqual(scan()["resume_stage"], "stopping")
        self.assertEqual(scan(ABORT)["resume_stage"], "confirming")
        # The user changed pages while waiting for compaction to finish.
        self.s.routes["MAIN"] = "/local/" + OTHER
        st = scan(BEGIN_COMPACT, compacted(), END_COMPACT)
        self.assertTrue(st["cdp_switched"])
        st["next_try_at"] = 0
        self.assertEqual(scan()["resume_stage"], "sent")
        st = scan(started(), msg("user", ac.RESUME_TEXT), USAGE)
        self.assertTrue(st["resume_confirmed"])
        self.assertFalse(st["cdp_switched"])
        self.s.routes["MAIN"] = "/local/" + OTHER
        self.s.running = True
        st = scan(*([USAGE] * 79))
        self.assertEqual(st["blocked_note"], "OPENING-THREAD")
        st["next_try_at"] = 0
        self.assertEqual(scan()["resume_stage"], "stopping")
        self.assertEqual(scan(ABORT)["resume_stage"], "confirming")
        self.assertEqual(scan(BEGIN_COMPACT, compacted(), END_COMPACT)["resume_stage"], "sent")
        self.assertTrue(scan(started(), msg("user", ac.RESUME_TEXT), USAGE)["resume_confirmed"])
        for _ in range(4):
            scan()
        self.assertEqual(self.s.clicks, ["Stop", "Compact", "Resume"] * 2)
        self.assertEqual(self.s.ops.count("switch"), 2)

    def test_legacy_confirmed_return_only_releases_the_unused_window(self):
        self.st.update(resume_confirmed=True, compacted=1, cdp_switch_port=self.port, resp=0)
        del self.st["cdp_switched"]
        for count, expected in ((0, False), (80, True)):
            self.st["resp"] = count
            self.assertTrue(ac.save_states(self.states))
            self.assertIs(ac.load_states()[str(self.path)]["cdp_switched"], expected)

    def test_second_threshold_cannot_switch_away_during_cdp_compaction(self):
        self.cfg.trigger = "cdp"
        self.cfg.idle_seconds = 0
        self.s.running = True
        self.add(started(), msg("user", "run"), *([USAGE] * 79))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.add(ABORT)
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.other.write_bytes(header(OTHER) + encode(*([USAGE] * 103)))
        self.add(BEGIN_COMPACT)
        for _ in range(8):
            ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.clicks, ["Stop", "Compact"])
        self.assertNotIn("switch", self.s.ops)
        self.add(compacted(), END_COMPACT)
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.clicks, ["Stop", "Compact", "Resume"])
        self.add(started(), msg("user", ac.RESUME_TEXT))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.s.ops.count("switch"), 1)
        self.assertEqual(self.s.routes["MAIN"], "/local/" + OTHER)

    def test_real_websocket_recovery_restart_then_one_resume(self):
        self.cfg.trigger = "cdp"
        self.cfg.workspace_recovery = "strict-text"
        self.st["cwd"] = str(self.root)
        self.add(*([USAGE] * 39), started(), msg("assistant", ERROR_TEXT), fresh(complete()))
        ac.scan_once(self.states, self.cfg, {}, persist=True)
        self.assertEqual(self.st["resume_stage"], "confirming")
        self.assertTrue(self.st["workspace_recovered"])
        self.assertEqual(self.s.clicks, ["Compact"])
        self.assertTrue(ac.save_states(self.states))
        states = ac.load_states()
        self.add(BEGIN_COMPACT, compacted())
        ac.scan_once(states, self.cfg, {}, persist=True)
        self.assertEqual(states[self.st["path"]]["resume_stage"], "resuming")
        self.add(END_COMPACT)
        ac.scan_once(states, self.cfg, {}, persist=True)
        self.assertEqual(states[self.st["path"]]["resume_stage"], "sent")
        ac.save_states(states)
        ac.scan_once(ac.load_states(), self.cfg, {}, persist=True)
        self.assertEqual(self.s.clicks, ["Compact", "Resume"])

    def test_preview_queue_reports_channel_and_account_without_port(self):
        values = dict(panel.DEFAULTS)
        messages = Queue()
        with patch.object(ac, "display_names", return_value={}):
            panel.worker(messages, values, report_channel=True)
        kind, _, channel = messages.get_nowait()
        self.assertEqual(kind, "preview-channel")
        self.assertIn("主账号", channel)
        self.assertNotIn(str(self.port), channel)
        self.assertIn("已就绪", channel)
        kind, rows, warning = messages.get_nowait()
        self.assertEqual((kind, warning), ("snapshot", ""))
        self.assertEqual(rows[TID]["status"], "未达阈值")
        self.assertFalse(self.s.clicks)
        self.assertFalse(self.state.exists())

        self.ui.assert_not_called()


def fresh(record):
    return {**record, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


class RecoveryTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.cfg = ac.parse_args(["--trigger", "ui", "--resume-after-compact", "--switch-threads"])
        self.cfg.workspace_recovery = "strict-text"
        self.path.write_bytes(header(TID, cwd=str(self.root)) + encode(*([USAGE] * 40)))
        self.states = {str(self.path): self.read()}  # History alone cannot trigger recovery.

    def scan(self, *records):
        if records:
            self.add(*(fresh(r) for r in records))
        active, failed = ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertFalse(failed)
        self.assertTrue(ac.save_states(self.states))
        return active[str(self.path)]

    def test_completed_turn_immediate_recovery_ignores_idle_but_waits_for_confirmation(self):
        self.ui.side_effect = [("COMPOSER-BUSY", "主会话"), ("SELECTED", "主会话"), ("RESUME-REQUESTED", "主会话")]
        st = self.scan(started(), msg("assistant", ERROR_TEXT), complete())
        self.assertEqual(st["turn_tools"], 0)
        self.assertNotIn("last_asst_text", st)
        self.assertNotIn(ERROR_TEXT, self.state.read_text(encoding="utf8"))
        self.assertTrue(st["workspace_recovered"])
        self.assertEqual(st["resume_stage"], "compacting")
        self.assertEqual(st["resume_title"], ac.title_hash("主会话"))
        self.assertEqual(st["resume_turn"], "t")
        self.assertFalse(st["stop_used"])
        self.states = ac.load_states()
        self.states[str(self.path)]["next_try_at"] = 0
        self.assertEqual(self.scan()["resume_stage"], "confirming")
        self.scan()
        self.assertEqual(self.ui.call_count, 2)
        st = self.scan(BEGIN_COMPACT, compacted())
        self.assertFalse(st["workspace_recovered"])
        self.assertEqual(st["resume_stage"], "resuming")
        self.assertEqual(st["compacted"], 1)
        self.assertEqual(self.scan(END_COMPACT)["resume_stage"], "sent")
        self.states = ac.load_states()
        self.scan()
        self.assertEqual([x.args[0][1] for x in self.ui.call_args_list], ["Compact", "Compact", "Resume"])
        self.assertTrue(self.scan(started(), msg("user", ac.RESUME_TEXT), USAGE)["resume_confirmed"])
        log = Path(ac.LOG_FILE).read_text(encoding="utf8")
        self.assertEqual(log.count("WORKSPACE-RECOVERY thread="), 1)
        self.assertNotIn(ERROR_TEXT, log)

    def test_once_per_window_after_takeover_reload_and_repeated_error(self):
        self.ui.side_effect = [("SELECTED", "主会话")] * 2
        st = self.scan(started(), msg("assistant", "无法访问本地工作区"), complete())
        self.assertTrue(st["workspace_recovered"])
        self.states = ac.load_states()
        st = self.scan(started(), msg("user", "用户已接手"), msg("assistant", ERROR_TEXT), complete())
        self.assertFalse(st["resume_stage"])
        self.assertTrue(st["workspace_recovered"])
        st["phase"] = "armed"
        self.scan(started(), msg("assistant", ERROR_TEXT), complete())
        self.assertEqual(self.ui.call_count, 1)
        self.assertFalse(self.scan(compacted())["workspace_recovered"])
        self.scan(*([USAGE] * 40), started(), msg("assistant", "无法访问工作区与部署环境"), complete())
        self.assertEqual(self.ui.call_count, 2)

    def test_tool_calls_including_new_types_prevent_false_recovery(self):
        for kind in [
            "function_call",
            "custom_tool_call",
            "local_shell_call",
            "mcp_tool_call",
            "web_search_call",
            "image_generation_call",
            "computer_call",
            "future_tool_call",
        ]:
            with self.subTest(kind=kind):
                st = self.scan(started(), rec("response_item", type=kind), msg("assistant", ERROR_TEXT), complete())
                self.assertEqual(st["turn_tools"], 1)
                self.assertFalse(st["resume_stage"] or st["workspace_recovered"])
        self.ui.assert_not_called()
        self.ui.side_effect = [("SELECTED", "主会话")]
        st = self.scan(started(), msg("assistant", ERROR_TEXT), complete())
        self.assertEqual(st["turn_tools"], 0)
        self.assertEqual(st["resume_stage"], "confirming")

    def test_only_latest_assistant_completed_not_aborted_or_replaced(self):
        bad = msg("assistant", ERROR_TEXT)
        for events in [
            (bad, ABORT),
            (bad, msg("assistant", "已完成"), complete()),
            (bad, complete("network failure")),
            (bad, complete(), msg("user", "take over")),
            (bad, complete(), started()),
            (bad, event("task_complete", "another")),
            (bad, complete(), compacted()),
            (complete(),),
        ]:
            with self.subTest(events=events):
                st = self.scan(started(), *events)
                self.assertFalse(st["workspace_recovered"] or st["resume_stage"])
        self.ui.assert_not_called()

    def test_candidates_ignored_for_low_count_subagent_disabled_or_dry_run(self):
        for extra, count, meta in [
            ([], 39, {}),
            (["--threshold", "110", "--hard-cap", "120"], 54, {}),
            ([], 40, {"source": "subagent"}),
            ([], 40, {"parent_thread_id": OTHER}),
            (["--dry-run"], 40, {}),
            (["--trigger", "none"], 40, {}),
            (["--once"], 40, {}),
        ]:
            with self.subTest(extra=extra, count=count, meta=meta):
                self.cfg = ac.parse_args(extra + ([] if "--once" in extra else ["--resume-after-compact"]))
                self.states = {}
                self.path.write_bytes(header(TID, **meta) + encode(*([USAGE] * count)))
                st = self.scan(started(), msg("assistant", ERROR_TEXT), complete())
                self.assertFalse(st["workspace_recovered"] or st["resume_stage"])
        self.ui.assert_not_called()

    def test_pending_partial_line_and_new_user_message_cancel_candidate(self):
        self.add(started(), msg("assistant", ERROR_TEXT), complete())
        message = encode(msg("user", "reply"))
        with self.path.open("ab") as f:
            f.write(message[:8])
        st = self.scan()
        self.assertFalse(st["resume_stage"])
        with self.path.open("ab") as f:
            f.write(message[8:])
        self.assertFalse(self.scan()["workspace_recovered"])
        self.ui.assert_not_called()

    def test_recovery_crash_checkpoint_does_not_click_again(self):
        self.ui.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.scan(started(), msg("assistant", ERROR_TEXT), complete())
        self.states = ac.load_states()
        st = self.scan()
        self.assertEqual(st["last_failure"], "ACTION-UNCERTAIN")
        self.assertEqual(st["resume_stage"], "manual")
        self.assertTrue(st["workspace_recovered"])
        self.ui.assert_called_once()

    def test_migrate_cached_state_and_restore_missing_current_tool_count(self):
        for busy in (False, True):
            if busy:
                self.add(started(), rec("response_item", type="function_call"))
            st = self.read()
            for name in ("turn_tools", "pending_calls", "workspace_turn", "workspace_recovered"):
                del st[name]
            self.assertTrue(ac.save_states({str(self.path): st}))
            self.states = ac.load_states()
            st = self.states[str(self.path)]
            self.assertEqual(st["turn_tools"], int(busy))
            self.assertNotIn("last_asst_text", st)
            self.assertFalse(st["workspace_recovered"])
        self.assertFalse(self.scan(msg("assistant", ERROR_TEXT), complete())["resume_stage"])
        self.ui.assert_not_called()

    def test_upgrade_reads_only_cached_prefix_then_applies_appended_completion_once(self):
        self.add(started(), rec("response_item", type="function_call"))
        old = self.read()
        for field in ("turn_tools", "pending_calls", "workspace_turn", "workspace_recovered"):
            del old[field]
        self.assertTrue(ac.save_states({str(self.path): old}))
        self.add(rec("response_item", type="web_search_call"), msg("assistant", ERROR_TEXT), complete())
        self.states = ac.load_states()
        restored = self.states[str(self.path)]
        self.assertEqual(restored["offset"], old["offset"])
        self.assertEqual(restored["turn_tools"], 1)
        st = self.scan()
        self.assertEqual(st["turn_tools"], 2)
        self.assertFalse(st["resume_stage"] or st["workspace_recovered"])
        self.ui.assert_not_called()

    def test_upgrade_does_not_mistake_tool_error_for_zero_tool_reply(self):
        self.add(started(), rec("response_item", type="mcp_tool_call"))
        old = self.read()
        del old["turn_tools"], old["pending_calls"]
        self.assertTrue(ac.save_states({str(self.path): old}))
        self.add(msg("assistant", ERROR_TEXT), complete())
        self.states = ac.load_states()
        self.assertFalse(self.scan()["workspace_recovered"])
        self.ui.assert_not_called()

    def test_compaction_mid_turn_does_not_erase_tool_history(self):
        st = self.scan(
            started(),
            rec("response_item", type="function_call"),
            compacted(),
            *([USAGE] * 40),
            msg("assistant", ERROR_TEXT),
            complete(),
        )
        self.assertEqual(st["turn_tools"], 1)
        self.assertFalse(st["workspace_recovered"])
        self.ui.assert_not_called()

    def test_failed_cache_backfill_blocks_recovery_only_for_unknown_turn(self):
        self.add(started(), rec("response_item", type="custom_tool_call"))
        old = self.read()
        del old["turn_tools"], old["pending_calls"]
        self.assertTrue(ac.save_states({str(self.path): old}))
        with patch.object(ac, "read_records", side_effect=PermissionError("busy")):
            self.states = ac.load_states()
        st = self.scan(msg("assistant", ERROR_TEXT), complete())
        self.assertFalse(st["turn_tools_known"] or st["workspace_recovered"])
        self.ui.assert_not_called()
        self.ui.side_effect = [("SELECTED", "主会话")]
        st = self.scan(started(), msg("assistant", ERROR_TEXT), complete())
        self.assertTrue(st["turn_tools_known"] and st["workspace_recovered"])
        self.ui.assert_called_once()

    def test_working_directory_error_in_agent_event_and_final_completion_field(self):
        self.ui.side_effect = [("SELECTED", "主会话")] * 2
        st = self.scan(started(), event("agent_message", message="无法访问工作区和部署环境"), complete())
        self.assertEqual(st["resume_stage"], "confirming")
        st = self.scan(
            compacted(),
            started(),
            msg("user", "接手"),
            *([USAGE] * 40),
            event("task_complete", last_agent_message=ERROR_TEXT),
        )
        self.assertEqual(st["resume_stage"], "confirming")
        self.assertEqual(self.ui.call_count, 2)


class ConfigTests(IsolatedMonitor):
    def test_arguments_and_old_running_lock_round_trip(self):
        with patch.dict(os.environ, {"CODEX_CDP_PORT": "19223"}):
            cfg = ac.parse_args([])
            self.assertEqual(cfg.trigger, "auto")
            self.assertFalse(hasattr(cfg, "cdp_port"))
            for args in [
                ["--cdp-port", "19222"],
                ["--once", "--trigger", "cdp", "--resume-after-compact"],
            ]:
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    ac.parse_args(args)
            self.assertTrue(ac.acquire_lock())
            self.addCleanup(ac.release_lock)
            for trigger in ac.TRIGGERS:
                cfg = ac.parse_args(["--trigger", trigger])
                ac.publish_config(cfg)
                self.assertEqual(ac.running_config(), cfg)
            old = ac.parse_args(["--trigger", "ui"])
            old.cdp_port = 19223
            ac.publish_config(old)
            self.assertEqual(ac.running_config().trigger, "ui")
            self.assertFalse(hasattr(ac.running_config(), "cdp_port"))

    def test_panel_legacy_settings_discard_only_the_obsolete_port(self):
        with patch.object(panel, "SETTINGS", self.root / "settings.json"):
            expected = dict(panel.DEFAULTS, threshold=65, thread=TID, switch_threads=False)
            for old in (expected, dict(expected, cdp_port=19223), dict(expected, cdp_port="invalid")):
                ac.write_json(str(panel.SETTINGS), old)
                values = panel.load_settings()
                self.assertEqual(values, expected)
                self.assertNotIn("--cdp-port", panel.options(values))
                cfg = ac.parse_args(panel.options(values))
                self.assertEqual(cfg.trigger, "auto")
                self.assertEqual(cfg.threads, [TID])

    def test_switch_cooldown_allows_activation_without_new_uri_and_preserves_timer(self):
        cfg = ac.parse_args(["--switch-threads", "--trigger", "ui", "--resume-after-compact"])
        st = self.read()
        st["switch_at"] = before = time.time() - 10
        self.ui.side_effect = None
        self.ui.return_value = ("OPENING-THREAD", "主会话")
        for action in ("Stop", "Compact", "Resume"):
            self.assertEqual(ac.ui_action(st, cfg, self.names, action)[0], "OPENING-THREAD")
            args = self.ui.call_args.args[0]
            self.assertIn("-ActivateVisible", args)
            self.assertNotIn("-SwitchThread", args)
            self.assertNotIn("-AllowKeys", args)
            self.assertEqual(st["switch_at"], before)

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_launcher_never_starts_on_conflict_or_unknown_state(self):
        with (
            patch.object(launcher, "find_codex") as find,
            patch.object(launcher.subprocess, "Popen") as popen,
            patch.object(launcher, "running_instances", return_value={123: ac.PROFILE.web_dir}) as running,
            patch.object(cdp, "cdp_status", return_value={"pages": 0}) as status,
        ):
            self.assertIn("手动退出", launcher.start_codex()[1])
            status.return_value = {"pages": 1}
            self.assertTrue(launcher.start_codex()[0])
            running.side_effect = subprocess.TimeoutExpired("ps", 5)
            self.assertFalse(launcher.start_codex()[0])
            find.assert_not_called()
            popen.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_launcher_rechecks_and_waits_for_new_handshake_in_secondary_profile(self):
        account = profiles.Profile(self.root / ".codex-account", self.root / "Codex-Account", "account")
        main = {1: ac.PROFILE.web_dir}
        both = {**main, 2: account.web_dir}
        old, fresh = cdp.Endpoint(33333, BROWSER_PATH), cdp.Endpoint(34567, "/devtools/browser/" + OTHER)
        with (
            patch.object(ac, "PROFILE", account),
            patch.object(launcher, "find_codex", return_value=Path("ChatGPT.exe")),
            patch.object(launcher.subprocess, "Popen") as popen,
            patch.object(launcher, "running_instances", side_effect=[main, both, main, main]),
            patch.object(cdp, "discover", side_effect=[None, old, old, None, fresh]),
            patch.object(cdp, "cdp_status", side_effect=[{"pages": 0}, {"pages": 1}]) as status,
            patch.object(launcher.time, "sleep"),
        ):
            self.assertFalse(launcher.start_codex()[0])
            popen.assert_not_called()
            self.assertTrue(launcher.start_codex()[0])
            popen.assert_called_once()
            self.assertEqual(status.call_count, 2)
            status.assert_called_with(fresh)
            self.assertEqual(
                popen.call_args.args[0],
                ["ChatGPT.exe", f"--user-data-dir={account.web_dir}", "--remote-debugging-address=127.0.0.1",
                 "--remote-debugging-port=0"],
            )
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["CODEX_HOME"], str(account.home))
            self.assertEqual(env["CODEX_ELECTRON_USER_DATA_PATH"], str(account.electron_dir))

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_browser_directory_and_windows_quoting(self):
        fallback = self.root / "Codex" / "web" / "Codex"
        other = self.root / "Codex-Account" / "web" / "Codex"
        exe = str(self.root / "OpenAI.Codex_1" / "app" / "ChatGPT.exe")
        entry = {"ExecutablePath": exe, "ProcessId": 10, "CommandLine": f'"{exe}"'}
        for flags in (f'--user-data-dir="{other}"', f'"--user-data-dir={other}"', f'--user-data-dir "{other}"'):
            rows = [entry, dict(entry, ProcessId=11, CommandLine=f'"{exe}" {flags}'),
                    dict(entry, ProcessId=12, CommandLine=f'"{exe}" --type=renderer {flags}'),
                    dict(entry, ProcessId=13, ExecutablePath=str(self.root / "bin" / "codex.exe"))]
            with patch.dict(os.environ, {"APPDATA": str(self.root)}), \
                    patch.object(profiles, "windows_query", return_value=json.dumps(rows)):
                instances = profiles.running_instances()
                self.assertEqual(instances, {10: fallback, 11: other})
                self.assertEqual(launcher.matching_instances(str(other).upper() + "\\"), [11])
                self.assertEqual(launcher.matching_instances(str(other) + "-old"), [])
        for flag in ("--user-data-dir=", "--user-data-dir", "--user-data-dir=relative"):
            with self.assertRaises(OSError):
                profiles.browser_dir([exe, flag], fallback)

    def test_refresh_transient_cim_rows_and_block_persistent_unknown_processes(self):
        incomplete = [{"ProcessId": 42, "ExecutablePath": None, "CommandLine": None}]
        with patch.object(profiles, "_process_snapshot", side_effect=[incomplete, []]):
            self.assertEqual(profiles.running_instances(), {})
        with patch.object(profiles, "_process_snapshot", return_value=incomplete), self.assertRaises(OSError):
            profiles.running_instances()

    def test_automatic_profile_selection_and_settings_isolation(self):
        env = {"APPDATA": str(self.root), "CODEX_ELECTRON_USER_DATA_PATH": str(self.root / "Codex-Account")}
        with patch.object(Path, "home", return_value=self.root), patch.dict(os.environ, env):
            main = profiles.profile_for(self.root / ".codex")
            other = profiles.profile_for(self.root / ".codex-account")
            custom = profiles.profile_for(self.root / "another")
            self.assertEqual(main.web_dir, self.root / "Codex" / "web" / "Codex")
            self.assertEqual(other.web_dir, self.root / "Codex-Account" / "web" / "Codex")
            self.assertEqual(main.prefix, "")
            self.assertEqual(len({main.prefix, other.prefix, custom.prefix}), 3)
            self.assertIsNone(custom.web_dir)
            with patch.dict(os.environ, {"CODEX_ELECTRON_USER_DATA_PATH": str(self.root / "Third")}):
                self.assertEqual(profiles.profile_for(custom.home).web_dir, self.root / "Third" / "web" / "Codex")
            for profile in (other, custom):
                with patch.object(ac, "PROFILE", profile):
                    self.assertEqual(ac.channel_config(self.cfg).trigger, "cdp")
                    self.assertIsNone(ac.channel_config(self.cfg).endpoint)

    def test_malformed_or_stale_file_does_not_fall_back(self):
        web = ac.PROFILE.web_dir
        web.mkdir(parents=True)
        with socket.socket() as held, patch.object(cdp, "CONNECT_TIMEOUT", 0.04):
            held.bind((cdp.HOST, 0))
            for payload in ("", "123", f"{held.getsockname()[1]}\n{BROWSER_PATH}"):
                (web / cdp.DISCOVERY_FILE).write_text(payload, encoding="ascii")
                cfg, text = ac.channel_status(self.cfg)
                self.assertEqual(cfg.trigger, "cdp")
                self.assertIn("未就绪", text)
                self.assertEqual(ac.cdp_action(self.read(), cfg, "Compact"), "CDP-UNAVAILABLE")
            self.ui.assert_not_called()


if __name__ == "__main__":
    unittest.main()
