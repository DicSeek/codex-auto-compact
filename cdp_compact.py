"""Codex 桌面端的本机 CDP 通道。从用户数据目录发现浏览器端点。"""
import base64
import hashlib
import json
import os
import re
import socket
import struct
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import compact_policy

HOST = "127.0.0.1"
IO_TIMEOUT = 5.0
CONNECT_TIMEOUT = 0.25
ACTION_TIMEOUT = 15.0
MENU_TIMEOUT = 2.0
EFFECT_TIMEOUT = 3.0
MAX_MESSAGE = 4 * 1024 * 1024
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
THREAD = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
BROWSER_PATH = re.compile(r"/devtools/browser/" + THREAD.pattern)
DISCOVERY_FILE = "DevToolsActivePort"
MAX_DISCOVERY = 256
RESUME_TEXT = compact_policy.RESUME_TEXT
COMMAND = "/compact"


class CDPError(OSError):
    """无效的本地响应或 CDP 方法失败。错误信息不包含会话内容。"""


ERRORS = (OSError, ValueError, RecursionError)


def valid_port(port):
    return type(port) is int and 1 <= port <= 65535


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("CDP deadline exceeded")
    return min(left, IO_TIMEOUT)


def _connect(port, deadline):
    if not valid_port(port):
        raise ValueError("invalid CDP port")
    return socket.create_connection((HOST, port), timeout=min(CONNECT_TIMEOUT, _remaining(deadline)))


@dataclass(frozen=True)
class Endpoint:
    port: int
    path: str

    @property
    def fingerprint(self):
        # A browser restart can reuse the port. Persist only a digest of the handshake.
        return hashlib.blake2s(f"{self.port}{self.path}".encode("ascii"), digest_size=16).hexdigest()


def discover(web_dir):
    """Return the selected profile's endpoint. Treat incomplete or invalid files as unavailable."""
    if web_dir is None:
        return None
    try:
        with (Path(web_dir) / DISCOVERY_FILE).open("rb") as file:
            data = file.read(MAX_DISCOVERY + 1)
        if len(data) > MAX_DISCOVERY:
            return None
        lines = data.decode("ascii").splitlines()
        if len(lines) != 2 or not re.fullmatch(r"[0-9]{1,5}", lines[0]):
            return None
        port, path = int(lines[0]), lines[1]
        if valid_port(port) and BROWSER_PATH.fullmatch(path):
            return Endpoint(port, path)
    except (OSError, ValueError):
        pass
    return None


def discovery_present(web_dir):
    """A present but unreadable handshake must not enable an unbound fallback."""
    if web_dir is None:
        return False
    try:
        (Path(web_dir) / DISCOVERY_FILE).stat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


class _Wire:
    """Keep any frames buffered during the upgrade and enforce a total deadline."""
    def __init__(self, port, deadline):
        self.port = port
        self.deadline = deadline
        self.buf = bytearray()
        self.sock = _connect(port, deadline)

    def close(self):
        self.sock.close()

    def send(self, data):
        self.sock.settimeout(_remaining(self.deadline))
        self.sock.sendall(data)

    def recv(self):
        self.sock.settimeout(_remaining(self.deadline))
        return self.sock.recv(65536)

    def take(self, n):
        while len(self.buf) < n:
            data = self.recv()
            if not data:
                raise CDPError("unexpected EOF")
            self.buf.extend(data)
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def upgrade(self, path, key):
        self.send((f"GET {path} HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   "Sec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
        while b"\r\n\r\n" not in self.buf:
            data = self.recv()
            if not data or len(self.buf) > 16384:
                raise CDPError("bad HTTP header")
            self.buf.extend(data)
        end = self.buf.index(b"\r\n\r\n")
        if end > 16384:
            raise CDPError("oversize HTTP header")
        lines = self.take(end + 4).decode("latin1").split("\r\n")
        if not re.match(r"HTTP/1\.[01] 101(?: |$)", lines[0]):
            raise CDPError("unexpected HTTP status")  # 不跟随重定向。
        result = {}
        for line in lines[1:-2]:
            key, sep, value = line.partition(":")
            key = key.lower()
            if not sep or key in result:
                raise CDPError("bad HTTP header")
            result[key] = value.strip()
        return result


class LocalWebSocket:
    """Bounded RFC 6455 text transport for local CDP or the Codex control socket."""
    def __init__(self, wire, path, deadline):
        self.limit = deadline
        self.sequence = 0
        self.closed = False
        self.wire = wire
        try:
            nonce = base64.b64encode(os.urandom(16))
            reply = self.wire.upgrade(path, nonce.decode("ascii"))
            expected = base64.b64encode(hashlib.sha1(nonce + GUID).digest()).decode("ascii")
            if (reply.get("sec-websocket-accept") != expected or reply.get("upgrade", "").lower() != "websocket"
                    or "upgrade" not in [v.strip() for v in reply.get("connection", "").lower().split(",")]
                    or reply.get("sec-websocket-extensions")):
                raise CDPError("invalid WebSocket upgrade")
        except BaseException:
            self.wire.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.wire.deadline = min(self.limit, time.monotonic() + 0.1)
            with suppress(OSError):
                self._send(8, struct.pack("!H", 1000))
        self.wire.close()

    def _send(self, opcode, data):
        n = len(data)
        if n > MAX_MESSAGE:
            raise CDPError("oversize outbound frame")
        length = bytes([128 | n]) if n < 126 else (
            b"\xfe" + struct.pack("!H", n) if n <= 65535 else b"\xff" + struct.pack("!Q", n))
        mask = os.urandom(4)
        masked = bytes(value ^ mask[i % 4] for i, value in enumerate(data))
        self.wire.send(bytes([128 | opcode]) + length + mask + masked)

    def _message(self):
        data = bytearray()
        started = False
        while True:
            _remaining(self.wire.deadline)
            first, size = self.wire.take(2)
            opcode, final = first & 15, first & 128
            if first & 112 or size & 128 or (opcode >= 8 and (not final or size > 125)):
                raise CDPError("invalid WebSocket frame")
            if size == 126:
                size = struct.unpack("!H", self.wire.take(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self.wire.take(8))[0]
            if size > MAX_MESSAGE or (opcode < 8 and len(data) + size > MAX_MESSAGE):
                raise CDPError("oversize WebSocket message")
            payload = self.wire.take(size)
            if opcode == 8:
                self.closed = True
                with suppress(OSError):
                    self._send(8, payload if size != 1 else struct.pack("!H", 1002))
                raise CDPError("browser WebSocket closed")
            if opcode == 9:
                self._send(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode != (0 if started else 1):
                raise CDPError("unexpected data frame")
            started = True
            data.extend(payload)
            if final:
                return json.loads(data.decode("utf8"))

class CDP(LocalWebSocket):
    """Browser and its flat target sessions."""
    def __init__(self, endpoint, deadline=None):
        if (not isinstance(endpoint, Endpoint) or not valid_port(endpoint.port)
                or not isinstance(endpoint.path, str) or not BROWSER_PATH.fullmatch(endpoint.path)):
            raise CDPError("invalid local browser endpoint")
        limit = deadline if deadline is not None else float("inf")
        super().__init__(_Wire(endpoint.port, min(limit, time.monotonic() + IO_TIMEOUT)), endpoint.path, limit)

    def call(self, method, params=None, timeout=IO_TIMEOUT, *, session=None):
        if self.closed:
            raise CDPError("closed WebSocket")
        self.wire.deadline = min(self.limit, time.monotonic() + timeout)
        self.sequence += 1
        body = {"id": self.sequence, "method": method, "params": params or {}}
        if session is not None:
            body["sessionId"] = session
        self._send(1, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf8"))
        while True:
            reply = self._message()
            if not isinstance(reply, dict):
                raise CDPError("invalid CDP reply")
            if session is not None and reply.get("method") == "Target.detachedFromTarget":
                event = reply.get("params")
                if isinstance(event, dict) and event.get("sessionId") == session:
                    raise CDPError("target session detached")
            if reply.get("id") != self.sequence or reply.get("sessionId") != session:
                continue  # 异步事件或旧请求的迟到响应。
            if "error" in reply or not isinstance(reply.get("result"), dict):
                raise CDPError("CDP method failed: " + method)
            return reply["result"]

    def attach(self, target_id):
        reply = self.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})
        session = reply.get("sessionId")
        if not isinstance(session, str) or not session:
            raise CDPError("invalid target session")
        return _Page(self, session)


class _Page:
    def __init__(self, browser, session):
        self.browser = browser
        self.session = session

    def call(self, method, params=None, timeout=IO_TIMEOUT):
        return self.browser.call(method, params, timeout, session=self.session)

    def evaluate(self, expression, timeout=IO_TIMEOUT):
        reply = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, timeout)
        result = reply.get("result")
        if "exceptionDetails" in reply or not isinstance(result, dict) or "value" not in result:
            raise CDPError("page evaluation failed")
        return result["value"]


def _main_url(url):
    if not isinstance(url, str) or not url.startswith("app://-/"):
        return False
    parts = urlsplit(url)
    routes = [parts.path, parts.fragment]
    for fragment in (parts.query, parts.fragment):
        routes.extend(v for k, v in parse_qsl(fragment) if k == "initialRoute")
    return not any(re.match(r"^/(?:avatar-overlay|spotlight|devtools)(?:[/?#]|$)", route) for route in routes)


def pages(browser):
    targets = browser.call("Target.getTargets").get("targetInfos")
    if not isinstance(targets, list):
        raise CDPError("invalid page list")
    ids = []
    for page in targets:
        if not isinstance(page, dict) or page.get("type") != "page" or not _main_url(page.get("url")):
            continue
        target = page.get("targetId")
        if not isinstance(target, str) or not target or target in ids:
            raise CDPError("invalid page target ID")
        ids.append(target)
    return ids


def cdp_status(endpoint):
    try:
        with CDP(endpoint, time.monotonic() + 1.5) as browser:
            return {"ok": True, "pages": len(pages(browser))}
    except ERRORS:
        return {"ok": False, "pages": 0}


def refused(endpoint):
    """A stale handshake needs an explicit local refusal, never just a slow or unknown page."""
    if not isinstance(endpoint, Endpoint) or not valid_port(endpoint.port):
        return False
    try:
        with socket.create_connection((HOST, endpoint.port), timeout=2.75):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


# 桌面版可能一直停留在 /index.html。initialRoute 只代表启动意图，绝不能用来确认当前会话。
# 查找和执行复用同一段同步检查，忽略预挂载的后台编辑器，不传回用户文字。
_SURFACE = r"""
  const visible = el => el.getClientRects().length > 0 && !el.closest('[hidden],[inert],[aria-hidden="true"]') &&
    el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
  const all = selector => [...document.querySelectorAll(selector)].filter(visible);
  // A class rename is recoverable only inside a verified composer. Keep competing candidates
  // in the set so that a second visible editor or primary action always blocks mutation.
  const roots = '[data-codex-composer-root],[data-testid="composer"],[data-composer]';
  const outsideHistory = el => !el.closest('article,[data-message-id],nav,aside,[role=dialog],[aria-modal=true]');
  const inputsForPage = () => all('[contenteditable="true"]').filter(el => outsideHistory(el) &&
    (el.classList.contains('ProseMirror') || (el.closest(roots) &&
      el.matches('#prompt-textarea,[data-testid="composer-input"],[role="textbox"][aria-multiline="true"]'))));
  const enabled = el => !el.matches(':disabled') && !el.closest('[aria-disabled="true"],[inert]');
  const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
  const attr = 'data-app-action-sidebar-thread-';
  const sideRows = () => all('[data-app-action-sidebar-thread-row][data-app-action-sidebar-thread-id]')
    .filter(e => !e.closest('article,[data-message-id],[contenteditable=true],[data-codex-composer-root],[data-app-action-timeline-scroll]'));
  const localHost = e => e.getAttribute(attr+'host-id') === 'local' && e.getAttribute(attr+'kind') === 'local';
  const localRow = (e,id) => {
    if (!localHost(e) || !uuid.test(id)) return false;
    const archive = 'data-sidebar-archive-thread-id', key = e.getAttribute(attr+'id') || '';
    if (key === 'local:'+id) return !e.hasAttribute(archive) || e.getAttribute(archive) === id;
    // Newly created threads retain their temporary row key until the app reloads.
    // The archive ID must agree with the real destination or the visible editor.
    const prefix = 'local:client-new-thread:';
    if (!key.startsWith(prefix) || !uuid.test(key.slice(prefix.length)) || e.getAttribute(archive) !== id) return false;
    return sideRows().every(row => row.getAttribute(attr+'id') !== key ||
      (localHost(row) && row.getAttribute(archive) === id));
  };
  const activePath = () => {
    const raw = location.pathname;
    const inputs = inputsForPage();
    const root = inputs.length === 1 && inputs[0].closest('[data-codex-composer-root]');
    const active = sideRows().filter(r => r.getAttribute(attr+'active') === 'true');
    let id = '';
    if (root) {
      const marks = [...root.querySelectorAll('[data-above-composer-conversation-id]')]
        .filter(m => m.closest('[data-codex-composer-root]') === root && !inputs[0].contains(m));
      if (marks.length) {
        if (marks.length !== 1) return null;
        const mark = marks[0];
        // Codex hides the empty portal (empty:hidden) on idle and interrupted threads.
        // Only its direct owner, the one visible thread composer, supplies this ID.
        const emptyPortal = mark.parentElement === root && root.getAttribute('data-composer-placement') === 'thread' &&
          mark.matches('[data-above-composer-portal="true"]:empty') && getComputedStyle(mark).display === 'none' &&
          !mark.closest('[hidden],[inert],[aria-hidden="true"]');
        if (!visible(mark) && !emptyPortal) return null;
        id = mark.getAttribute('data-above-composer-conversation-id');
        if (!uuid.test(id) || (root.hasAttribute('data-composer-placement') &&
            root.getAttribute('data-composer-placement') !== 'thread')) return null;
      } else if (root.getAttribute('data-composer-placement') === 'thread' && !raw.startsWith('/local/')) {
        return null;
      }
    }
    if (raw.startsWith('/local/')) {
      if (!uuid.test(raw.slice(7)) || (id && raw.slice(7) !== id)) return null;
      id = raw.slice(7);
    } else if (id && raw !== '/index.html' && raw !== '/') return null;
    if (active.some(e => !id || !localRow(e,id))) return null;
    return id ? '/local/'+id : raw;
  };
"""

_LOCATION = "(() => {" + _SURFACE + """
  return {path:location.pathname, href:location.href, active:activePath()};
})()"""

# marker 是本次输入独有的临时属性，避免切换或编辑器重建后误清同文草稿。
_DOM = "(({op, path, dest, marker, text}) => {" + _SURFACE + r"""
  const samePage = () => location.href.startsWith('app://-/') && activePath() === path;
  if (!samePage()) return 'SESSION-CHANGED';
  const editors = inputsForPage();
  if (!editors.length) return 'NO-COMPOSER';
  if (editors.length !== 1) return 'AMBIGUOUS';
  const editor = editors[0];
  const owns = () => editor.isConnected && !!editor[marker];
  const read = () => {
    const raw = editor.innerText;
    return editor.querySelector('br.ProseMirror-trailingBreak:last-child') ? raw.replace(/\r?\n$/, '') : raw;
  };
  // innerText 会折叠首尾空格。要求 DOM 原文也一致，避免把仅含空格或隐藏字符的草稿视为空。
  const rich = () => editor.textContent !== read() || editor.childElementCount > 1 || editor.querySelector(
    'br:not(.ProseMirror-trailingBreak),img,video,audio,[contenteditable="false"],[data-attachment-id],[data-mention-id]');
  const label = b => (b.getAttribute('aria-label') || b.innerText || '').trim().replace(/\s+/g, ' ');
  const composer = editor.closest('[data-codex-composer-root]') || editor.closest(roots) || editor.closest('form');
  const buttons = all('button').filter(b => outsideHistory(b) && !b.closest('[contenteditable="true"]') &&
    (!composer || composer.contains(b)) && (b.matches('.size-token-button-composer,.bg-composer-primary') ||
      (composer && b.closest(roots) === composer &&
        b.matches('[data-testid="send-button"],[data-testid="stop-button"],[data-testid="composer-submit-button"]'))));
  const stop = buttons.filter(b => /^(stop( generating| response| turn)?|停止(生成|回复|响应)?)$/i.test(label(b)));
  const send = buttons.filter(b => /^(send( message| now| follow-up| prompt)?|发送(消息|后续消息|提示)?|立即发送)$/i.test(
    label(b).replace(/\s*[(（](?:Ctrl\+)?(?:Enter|Return|回车|↵)[)）]$/i, '')));
  const main = [...stop, ...send];
  if (send.some(b => b.matches('[data-testid="stop-button"]')) ||
      stop.some(b => b.matches('[data-testid="send-button"]'))) return 'SEND-UNKNOWN';
  const alternative = buttons.some(b => /^(continue( generating)?|resume( task)?|dictate|start dictation|(?:start )?voice mode|use voice|继续(生成|任务)?|恢复任务|(?:开始)?听写|(?:开始|使用)?语音(?:模式|输入)?)$/i.test(label(b)) ||
    (!enabled(b) && b.classList.contains('bg-composer-primary')));
  const form = composer || editor.parentElement;
  const attached = () => form.querySelector('[data-attachment-id],[data-testid*="attachment-preview"],[data-testid*="attachment-chip"]') ||
    [...form.querySelectorAll('input[type=file]')].some(f => f.files.length) ||
    [...form.querySelectorAll('button[aria-label]')].some(b => /^(remove (attachment|image|file)|(?:移除|删除)(?:附件|图片|文件))/i.test(label(b)));
  const draft = () => read() !== '' || rich() || attached() || send.some(enabled);
  if (op === 'switch' || op === 'inspectSwitch') {
    if (draft()) return 'SWITCH-DRAFT';
    if (main.length > 1) return 'AMBIGUOUS';
    if (!main.length && !alternative) return 'SEND-UNKNOWN';
    if (!dest.startsWith('/local/') || !uuid.test(dest.slice(7)) || dest === path) return 'SESSION-CHANGED';
    if (all('[aria-modal=true],[role=dialog][data-state=open]').length) return 'CDP-NO-TARGET';
    // 同一个会话可以同时出现在最近会话和项目列表中。只选已核实的同一主机、同一 ID。
    const rows = sideRows().filter(r => localRow(r,dest.slice(7)) && enabled(r) &&
      r.matches('[role=button],button') && !r.closest('a[href]') &&
      r.closest('[data-sidebar-nav-list],[data-sidebar-archive-list],aside,nav,[role=navigation]') &&
      r.getAttribute('data-sidebar-thread-actions-disabled') !== 'true' &&
      r.getAttribute(attr+'active') !== 'true');
    const inView = rows.filter(r => {
      const box = r.getBoundingClientRect();
      const hit = document.elementFromPoint(box.left + box.width/2, box.top + box.height/2);
      return hit && r.contains(hit);
    });
    const group = inView.length ? inView : rows;
    const recent = group.filter(r => r.closest('[data-sidebar-archive-list]')?.parentElement?.hasAttribute('data-sidebar-nav-list'));
    const candidates = recent.length ? recent : group;
    if (candidates.length > 1) return 'AMBIGUOUS';
    if (candidates.length === 1) {
      if (op === 'inspectSwitch') return 'SWITCH-READY';
      candidates[0].click();
      return 'SPA';
    }
    // 老版本可能只有链接。预先取消浏览器默认跳转，只允许应用自己的单页路由处理事件。
    const links = all('nav a[href],aside a[href],[role=navigation] a[href],[data-testid*="sidebar"] a[href]')
      .filter(a => a.href === 'app://-' + dest && !a.target && !a.hasAttribute('download') && enabled(a) &&
        !a.closest('article,[data-message-id],[contenteditable=true],[data-app-action-timeline-scroll]'));
    if (links.length !== 1) return links.length ? 'AMBIGUOUS' : 'CDP-NO-TARGET';
    if (op === 'inspectSwitch') return 'SWITCH-READY';
    const event = new MouseEvent('click',{bubbles:true,cancelable:true,view:window});
    event.preventDefault();
    links[0].dispatchEvent(event);
    return 'SPA';
  }
  const clearOwnText = () => {
    if (!owns()) return 'SESSION-CHANGED';
    const state = editor[marker];
    state.dispose();
    if (op === 'release' || read() === '') return 'OK';
    if (!state.inserted || state.changed || read() !== text || rich() || attached()) return 'COMPOSER-BUSY';
    if (document.activeElement !== editor && document.activeElement !== document.body) return 'NO-FOCUS';
    editor.focus({preventScroll:true});
    if (!samePage() || document.activeElement !== editor || read() !== text || rich() || attached()) return 'COMPOSER-BUSY';
    const range = document.createRange();
    range.selectNodeContents(editor);
    const selection = getSelection();
    selection.removeAllRanges(); selection.addRange(range);
    document.execCommand('delete');
    // Chromium 删除最后一个字符后可能先留下裸 br，ProseMirror 在下一次 DOM 更新时才加类名。
    const justDeleted = editor.textContent === '' && /^<(?:p|div)><br><\/(?:p|div)>$|^<br>$/i.test(editor.innerHTML);
    return read() === '' || justDeleted ? 'OK' : 'CLEAR-FAILED';
  };
  if (op === 'clear' || op === 'release') return clearOwnText();
  const menu = () => {
    const items = all('[role=option],[role=menuitem],[id*="-option-"],[class*="suggestion-menu"] button,' +
      '[class*="slash-command"] button,[class*="suggestion-menu-item"],[class*="slash-command-item"],' +
      '.suggestion-menu > div,.slash-command > div,button.slash-command');
    const matches = items.filter(el => enabled(el) && !editor.contains(el) && !el.closest('article,[data-message-id]') &&
      /^(?:\/?compact|压缩(?:上下文)?)(?:$|\s*(?:压缩|总结|将当前|在此|(?:当前|此)(?:对话|会话|聊天|上下文))|\s+(?:compact\b|summarize\b|\/compact\b|(?:this |the |current )?(?:chat|conversation|context)\b)|compact this chat\b)/i.test(label(el)));
    return matches.filter(el => !matches.some(child => child !== el && el.contains(child)));
  };
  if (op === 'effect' || op === 'settle') {
    if (stop.length === 1 || (owns() && read() === '' && !rich())) {
      if (op === 'settle' && owns()) editor[marker].dispose();
      return 'SELECTED';
    }
    if (!owns() || read() !== text || rich() || attached()) return 'ACTION-UNCERTAIN';
    const status = menu().length ? 'ROW-STILL-OPEN' : 'ROW-NO-EFFECT';
    // 清理时再同步核对一次，避免把刚刚生效的选择误当成需要重试的菜单。
    if (op === 'settle' && clearOwnText() !== 'OK') return 'ACTION-UNCERTAIN';
    return status;
  }
  if (main.length > 1) return 'AMBIGUOUS';
  if (op === 'stop') {
    if (read() !== '' || rich() || attached()) return 'COMPOSER-BUSY';
    if (send.length) return 'TURN-NOT-RUNNING';
    if (!stop.length || !enabled(stop[0])) return 'NO-STOP-BUTTON';
    stop[0].click(); return 'STOP-REQUESTED-UI';
  }
  if (stop.length) return 'TURN-RUNNING';
  if (op === 'resumegoal') {
    if (draft()) return 'COMPOSER-BUSY';
    // 桌面版会把整个输入区放在时间线内。只认当前可见编辑器所属的目标按钮。
    const root = editor.closest('[data-codex-composer-root]');
    const goals = all('button').filter(b => root && b.closest('[data-codex-composer-root]') === root &&
      enabled(b) && /^(resume goal|恢复目标)$/i.test(label(b)) &&
      !b.closest('article,[data-message-id],nav,aside,[role=dialog],[contenteditable=true]'));
    if (!goals.length) return 'NO-GOAL-BUTTON';
    if (goals.length !== 1) return 'AMBIGUOUS';
    goals[0].click(); return 'RESUME-REQUESTED';
  }
  if (op === 'focus' || op === 'verifyInput') {
    if (draft()) return 'COMPOSER-BUSY';
    if (!buttons.length) return 'NO-SEND-BUTTON';
    if (!send.length && !alternative) return 'SEND-UNKNOWN';
    if (op === 'focus') {
      editor.focus({preventScroll:true});
      if (!samePage() || !editor.isConnected || draft()) return 'SESSION-CHANGED';
      const state = {inserted:false, changed:false};
      // verifyInput 和 Input.insertText 是两条消息。若期间编辑器被替换、失焦或出现草稿，
      // 在浏览器实际写入前取消本次命令。普通用户输入照常通过，并取消程序对文本的所有权。
      const check = e => {
        if (state.inserted || !e.isTrusted || e.inputType !== 'insertText' || e.data !== text) {
          if (e.target === editor) state.changed = true;
          return;
        }
        if (!samePage() || !owns() || state.changed || e.target !== editor || document.activeElement !== editor ||
            !document.hasFocus() || draft() || e.isComposing || e.defaultPrevented) {
          e.preventDefault();
          state.changed = true;
          return;
        }
        state.inserted = true;
      };
      state.dispose = () => {
        window.removeEventListener('beforeinput', check, true);
        clearTimeout(state.timer);
        delete editor[marker];
      };
      Object.defineProperty(editor, marker, {configurable:true, value:state});
      window.addEventListener('beforeinput', check, true);
      state.timer = setTimeout(state.dispose, 16000);
    }
    if (!owns() || !document.hasFocus() || document.activeElement !== editor) return 'NO-FOCUS';
    return 'READY';
  }
  if (!owns()) return 'SESSION-CHANGED';
  if (editor[marker].changed || !editor[marker].inserted) return 'COMPOSER-BUSY';
  if (rich() || attached()) return 'COMPOSER-BUSY';
  if (read() === '') return 'WAIT-INPUT';
  if (read() !== text) return 'COMPOSER-BUSY';
  if (document.activeElement !== editor || !document.hasFocus()) return 'NO-FOCUS';
  if (op === 'resume') {
    if (!send.length || !enabled(send[0])) return 'WAIT-SEND';
    send[0].click(); return 'RESUME-REQUESTED';
  }
  if (op === 'compact') {
    const rows = menu();
    if (rows.length > 1) return 'AMBIGUOUS';
    if (!rows.length) return 'WAIT-MENU';
    rows[0].click(); return 'CLICKED';
  }
  return 'SCRIPT-ERROR';
})"""


def _location(page, skip_auxiliary=False):
    loc = page.evaluate(_LOCATION)
    # 目标列表中的辅助页有时只显示 index.html，实际路由在页面加载后才可见。
    if skip_auxiliary and isinstance(loc, dict):
        href = loc.get("href")
        if isinstance(href, str) and href.startswith("app://-/") and not _main_url(href):
            return None
    if (not isinstance(loc, dict) or not _main_url(loc.get("href"))
            or loc.get("path") != urlsplit(loc["href"]).path):
        raise CDPError("unexpected page route")
    active = loc.get("active", loc["path"])
    if active is None:
        # 页面尚未挂载完成，或地址、侧栏与可见输入框的身份不一致。不可切换或操作。
        return {**loc, "path": None}
    if active != loc["path"] and not (loc["path"] in ("/", "/index.html") and isinstance(active, str)
            and active.startswith("/local/") and THREAD.fullmatch(active[7:])):
        raise CDPError("invalid active thread")
    return {**loc, "path": active}


def _dom(page, op, path, *, dest="", marker="", text="", timeout=IO_TIMEOUT):
    args = {"op": op, "path": path, "dest": dest, "marker": marker, "text": text}
    result = page.evaluate(_DOM + "(" + json.dumps(args, ensure_ascii=True) + ")", timeout)
    if not isinstance(result, str) or not re.fullmatch("[A-Z-]{2,32}", result):
        raise CDPError("invalid page response")
    return result


def _switch(page, loc, dest, guard):
    # 只触发站内切换。桌面端使用内存路由，重新加载入口会闪现启动画面并恢复错误的会话。
    reason = guard()
    if reason:
        return reason
    try:
        code = _dom(page, "switch", loc["path"], dest=dest)
    except ERRORS:
        # 请求可能已被接收。后续仅核对是否到达，不再次点击。
        return "CDP-SWITCH-WAIT"
    return "OPENING-THREAD" if code == "SPA" else code


def _poll(check, timeout, pending):
    deadline = time.monotonic() + timeout
    code = check(_remaining(deadline))
    while code in pending and deadline - time.monotonic() > 0.10:
        time.sleep(0.05)
        # 调度延迟可能让等待跨过截止点。不要用只剩几毫秒的预算发出新的点击或查询。
        # 正在等待响应的调用若超时，仍交由上层按结果不明处理。
        left = deadline - time.monotonic()
        if left < 0.05:
            break
        code = check(min(IO_TIMEOUT, left))
    return code


def _operate(page, path, action, guard, resume_text=RESUME_TEXT):
    marker = "__auto_compact_" + os.urandom(12).hex()
    text = resume_text if action == "Resume" else COMMAND
    focused = inserted = attempted = False
    result = "CDP-UNAVAILABLE"

    def step(op, timeout=IO_TIMEOUT):
        return _dom(page, op, path, marker=marker, text=text, timeout=timeout)

    def click(timeout):
        nonlocal attempted
        reason = guard()
        if reason:
            return reason
        # 只有收到了明确的未点击结果才允许稍后再试。断线时按钮可能已经生效。
        attempted = True
        code = step(action.lower(), timeout)
        attempted = code in ("CLICKED", "RESUME-REQUESTED", "STOP-REQUESTED-UI")
        return code

    def run():
        nonlocal focused, inserted
        if action in ("Stop", "ResumeGoal"):
            return click(IO_TIMEOUT)
        focused = True
        code = guard() or step("focus")
        if code != "READY":
            return code
        code = guard() or step("verifyInput")
        if code != "READY":
            return code
        reason = guard()
        if reason:
            return reason
        inserted = True
        page.call("Input.insertText", {"text": text})
        code = _poll(click, MENU_TIMEOUT, {"WAIT-INPUT", "WAIT-SEND", "WAIT-MENU"})
        if code == "CLICKED":
            try:
                effect = _poll(lambda timeout: step("effect", timeout), EFFECT_TIMEOUT, {"ROW-STILL-OPEN", "ROW-NO-EFFECT"})
            except (TimeoutError, socket.timeout):  # noqa: UP041 - Python 3.9 区分这两种超时。
                # 只有收到 CLICKED 后的只读观察可在 finally 清理时复核。绝不重发点击。
                return "CHECK-EFFECT"
            # 一旦点击过，跳页、控件消失等情形都不能作为「未点击」再试。
            return effect if effect in ("SELECTED", "ROW-STILL-OPEN", "ROW-NO-EFFECT") else "ACTION-UNCERTAIN"
        return {"WAIT-INPUT": "SET-FAILED" if action == "Resume" else "TYPE-FAILED",
                "WAIT-SEND": "SEND-UNKNOWN", "WAIT-MENU": "NO-MENU"}.get(code, code)

    try:
        page.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
        result = run()
    except ERRORS:
        result = "ACTION-UNCERTAIN" if attempted else "CDP-UNAVAILABLE"
    finally:
        if result in ("CHECK-EFFECT", "ROW-STILL-OPEN", "ROW-NO-EFFECT"):
            result = "ACTION-UNCERTAIN"
            with suppress(*ERRORS):
                settled = step("settle", 1.0)
                if settled in ("SELECTED", "ROW-STILL-OPEN", "ROW-NO-EFFECT"):
                    result = settled
        elif focused:
            clear = inserted and result not in ("RESUME-REQUESTED", "SELECTED", "ACTION-UNCERTAIN")
            try:
                cleanup = step("clear" if clear else "release", 1.0)
            except ERRORS:
                cleanup = "CLEAR-FAILED"
            if clear and cleanup != "OK":
                if attempted:
                    result = "ACTION-UNCERTAIN"
                elif result not in ("STOP-REQUESTED", "SESSION-CHANGED"):
                    result = cleanup if cleanup in ("COMPOSER-BUSY", "SESSION-CHANGED") else "CLEAR-FAILED"
        with suppress(*ERRORS):
            page.call("Emulation.setFocusEmulationEnabled", {"enabled": False}, timeout=0.5)
    return result


def execute(st, action="Compact", *, endpoint, stop_file, switch=False, stopping=None):
    """仅操作同一浏览器内唯一匹配的本地 UUID。切换后本轮不再操作编辑器。"""
    tid = st.get("thread_id")
    if (not isinstance(tid, str) or not THREAD.fullmatch(tid) or st.get("identity_conflict")
            or not os.path.basename(st["path"]).lower().endswith(tid + ".jsonl")):
        return "ID-MISMATCH"
    if action not in ("Compact", "Resume", "ResumeGoal", "Stop"):
        return "SCRIPT-ERROR"

    def guard():
        if os.path.exists(stop_file) or (stopping and stopping()):
            return "STOP-REQUESTED"
        try:
            stat = os.stat(st["path"])
        except OSError:
            return "SESSION-CHANGED"
        if (stat.st_size != st["offset"] or stat.st_mtime_ns != st["mtime_ns"]
                or (st.get("file_id") and stat.st_ino != st["file_id"])):
            return "SESSION-CHANGED"
        return ""

    reason = guard()
    if reason:
        return reason
    dest = "/local/" + tid
    deadline = time.monotonic() + ACTION_TIMEOUT
    try:
        with CDP(endpoint, deadline) as browser:
            candidates = []
            for target in pages(browser):
                page = browser.attach(target)
                loc = _location(page, skip_auxiliary=True)
                if loc is not None:
                    candidates.append((page, loc))
            matches = [page for page, loc in candidates if loc["path"] == dest]
            if any(loc["path"] is None for _, loc in candidates):
                return "CDP-IDENTITY"
            if len(matches) == 1:
                message = compact_policy.resume_message(st, RESUME_TEXT) if action == "Resume" else RESUME_TEXT
                return guard() or _operate(matches[0], dest, action, guard, message)
            if not candidates:
                return "NO-WINDOW"
            if len(matches) > 1 or (switch and len(candidates) > 1):
                return "AMBIGUOUS"
            if not switch:
                return "NOT-ON-SCREEN"
            return _switch(*candidates[0], dest, guard)
    except ERRORS:
        return "CDP-UNAVAILABLE"
