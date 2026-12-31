"""Exercise the production DOM checks in a temporary offline Chromium profile."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import cdp_compact as cdp
import compact_policy as policy
from test_regressions import OTHER, TID

# The desktop renderer keeps index.html even after the active thread changes.
# Only location is substituted. Visibility, contenteditable, CSS and clicks are real.
PAGE = r"""<!doctype html><meta charset="utf-8">
<style>[data-above-composer-portal]:empty {display:none}</style>
<nav data-sidebar-nav-list><div data-sidebar-archive-list></div></nav>
<div hidden><div data-codex-composer-root data-composer-placement="thread">
  <div data-above-composer-conversation-id="@OTHER@"></div>
  <div contenteditable="true" class="ProseMirror">inactive</div>
</div></div>
<section data-app-action-timeline-scroll>
<button id="history">恢复目标</button>
<div data-codex-composer-root data-composer-placement="thread" id="current">
  <div data-above-composer-portal="true" data-above-composer-conversation-id="@TID@"></div>
  <div contenteditable="true" class="ProseMirror"><p><br class="ProseMirror-trailingBreak"></p></div>
  <button class="size-token-button-composer" aria-label="发送" aria-disabled="true">Send</button>
</div>
</section>
<script>
(function(location) {
  const A='@TID@', B='@OTHER@', path='/local/'+A, dest='/local/'+B;
  const current=document.querySelector('#current'), mark=current.firstElementChild;
  const editor=current.querySelector('.ProseMirror'), control=current.querySelector('button');
  const nav=document.querySelector('nav > div'), clicks=[];
  const attr='data-app-action-sidebar-thread-';
  function row(id) {
    const r=document.createElement('button');
    for(const [key,value] of Object.entries({'row':'',id:'local:'+id,'host-id':'local',kind:'local',active:id===A}))
      r.setAttribute(attr+key,value);
    r.textContent='Same title';
    r.onclick=()=>{clicks.push(id); select(id)};
    nav.append(r);return r;
  }
  const first=row(A), second=row(B);
  function select(id) {
    mark.setAttribute('data-above-composer-conversation-id',id);
    first.setAttribute(attr+'active',id===A);second.setAttribute(attr+'active',id===B);
  }
  const locate=()=>@LOCATION@.active;
  const dom=@DOM@;
  const check=(op)=>dom({op,path,dest,marker:'__test',text:'/compact'});
  const assert=(ok,reason)=>{if(!ok)throw Error(reason)};
  let result;
  try {
    assert(!mark.getClientRects().length && locate()===path, 'empty idle portal');
    assert(check('inspectSwitch')==='SWITCH-READY' && !clicks.length, 'idle sidebar');
    const alias='local:client-new-thread:', archive='data-sidebar-archive-thread-id';
    first.setAttribute(attr+'id',alias+B);
    assert(locate()===null,'unbound new row');
    first.setAttribute(archive,A);
    assert(locate()===path,'new active row uses real archive id');
    second.setAttribute(attr+'id',alias+A);second.setAttribute(archive,B);
    assert(check('inspectSwitch')==='SWITCH-READY' && !clicks.length,'new destination');
    second.setAttribute(attr+'host-id','remote');
    assert(check('inspectSwitch')==='CDP-NO-TARGET','remote alias');second.setAttribute(attr+'host-id','local');
    second.setAttribute(attr+'id',alias+B);
    assert(locate()===null,'ambiguous client alias');
    second.setAttribute(attr+'id',alias+'invalid');
    assert(check('inspectSwitch')==='CDP-NO-TARGET','malformed alias');
    first.setAttribute(attr+'id','local:'+B);
    assert(locate()===null,'stable id conflict still blocks');
    first.setAttribute(attr+'id','local:'+A);second.setAttribute(attr+'id','local:'+B);
    first.removeAttribute(archive);second.removeAttribute(archive);
    let resumed=0;
    const goal=document.createElement('button');goal.textContent='恢复目标';goal.onclick=()=>resumed++;
    document.getElementById('history').onclick=()=>resumed+=10;
    assert(check('resumegoal')==='NO-GOAL-BUTTON','missing goal');
    current.append(goal);editor.textContent='draft';
    assert(check('resumegoal')==='COMPOSER-BUSY' && !resumed,'goal draft');
    editor.innerHTML='<p><br class="ProseMirror-trailingBreak"></p>';
    const otherGoal=goal.cloneNode(true);current.append(otherGoal);
    assert(check('resumegoal')==='AMBIGUOUS' && !resumed,'duplicate goal');otherGoal.remove();
    assert(check('resumegoal')==='RESUME-REQUESTED' && resumed===1,'goal resume');goal.remove();
    control.setAttribute('aria-label','继续');control.removeAttribute('aria-disabled');
    assert(check('inspectSwitch')==='SWITCH-READY', 'interrupted task');
    mark.textContent='running';
    assert(mark.getClientRects().length && locate()===path, 'visible running portal');
    mark.replaceChildren();mark.setAttribute('hidden','');
    assert(locate()===null, 'explicitly hidden marker');mark.removeAttribute('hidden');
    mark.removeAttribute('data-above-composer-portal');mark.style.display='none';
    assert(locate()===null, 'unrecognized hidden node');
    mark.setAttribute('data-above-composer-portal','true');mark.style.display='';
    const duplicate=mark.cloneNode();current.append(duplicate);
    assert(locate()===null, 'duplicate identity');duplicate.remove();
    first.setAttribute(attr+'active',false);second.setAttribute(attr+'active',true);
    assert(locate()===null && check('switch')==='SESSION-CHANGED', 'conflicting sidebar');select(A);
    second.setAttribute(attr+'host-id','remote');
    assert(check('switch')==='CDP-NO-TARGET', 'wrong host');second.setAttribute(attr+'host-id','local');
    for(const draft of ['  ','/compact','未发送的草稿','\u200b']) {
      editor.textContent=draft;
      assert(check('switch')==='SWITCH-DRAFT' && check('focus')==='COMPOSER-BUSY' &&
             check('stop')==='COMPOSER-BUSY' && editor.textContent===draft, 'draft changed');
    }
    editor.innerHTML='<p><br class="ProseMirror-trailingBreak"></p>';
    const file=document.createElement('span');file.setAttribute('data-attachment-id','A');current.append(file);
    assert(check('switch')==='SWITCH-DRAFT' && check('focus')==='COMPOSER-BUSY', 'attachment');file.remove();
    assert(!clicks.length && check('switch')==='SPA' && locate()===dest, 'one local sidebar click');
    assert(check('switch')==='SESSION-CHANGED' && clicks.length===1 && clicks[0]===B, 'stale retry');
    result='PASS';
  } catch(e) {result='FAIL '+e.message}
  document.body.replaceChildren(document.createTextNode(result));
})({pathname:'/index.html',href:'app://-/index.html?initialRoute=%2Flocal%2F@OTHER@'});
</script>"""


def browser_path():
    for base in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA'):
        if base not in os.environ:
            continue
        for suffix in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
            path = Path(os.environ[base]) / suffix
            if path.is_file():
                return path
    return None


@unittest.skipUnless(os.name == 'nt', 'Windows renderer test')
class ComposerDOMTests(unittest.TestCase):
    def test_real_insert_and_click_once_for_plain_and_checkpoint(self):
        """Use a private browser and the production Input.insertText / beforeinput path."""
        exe = browser_path()
        if not exe:
            self.skipTest("Requires Chromium")
        with tempfile.TemporaryDirectory(prefix="compact-input-") as directory:
            root = Path(directory)
            page_file = root / "index.html"
            html = PAGE.partition("<script>")[0].replace("@TID@", TID).replace("@OTHER@", OTHER)
            page_file.write_text(html + r"""<script>
const editor=document.querySelector('#current .ProseMirror'), send=document.querySelector('#current button');
const submitted=[];
const reset=()=>{editor.innerHTML='<p><br class="ProseMirror-trailingBreak"></p>';
                 send.setAttribute('aria-disabled','true'); return true};
editor.oninput=()=>send.setAttribute('aria-disabled', String(!editor.textContent));
send.onclick=()=>{submitted.push(editor.innerText);reset()};
</script>""", encoding="utf8")
            profile = root / "profile"
            child = subprocess.Popen(
                [str(exe), "--headless", "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                 "--disable-background-networking", "--disable-component-update", "--disable-gpu",
                 f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                 page_file.as_uri()], creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 15
                while not (endpoint := cdp.discover(profile)):
                    self.assertIsNone(child.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                with cdp.CDP(endpoint, time.monotonic() + 30) as browser:
                    while True:
                        matches = [t for t in browser.call("Target.getTargets")["targetInfos"]
                                   if t["type"] == "page" and t["url"] == page_file.as_uri()]
                        if matches:
                            break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    self.assertEqual(len(matches), 1)
                    page = browser.attach(matches[0]["targetId"])
                    while not page.evaluate("document.readyState==='complete' && typeof submitted==='object'"):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    # Only substitute the desktop location. Focus, insertion, rich checks and click are real.
                    dom = "((location)=>" + cdp._DOM + ")({pathname:'/index.html',href:'app://-/index.html'})"
                    with patch.object(cdp, "_DOM", dom):
                        self.check_sends(page)
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=10)

    def check_sends(self, page):
        def submit(text):
            return cdp._operate(page, "/local/" + TID, "Resume", lambda: "", text)

        st = policy.fields()
        st.update(checkpoint_results=80, checkpoint_todo=[policy.digest("pending")])
        message = policy.resume_message(st, cdp.RESUME_TEXT)
        self.assertEqual(submit(cdp.RESUME_TEXT), "RESUME-REQUESTED")
        self.assertEqual(submit(message), "RESUME-REQUESTED")
        self.assertEqual(page.evaluate("submitted"), [cdp.RESUME_TEXT, message])
        self.assertTrue(page.evaluate("(editor.innerHTML='<p>draft</p><p>content</p>',true)"))
        self.assertEqual(submit(message), "COMPOSER-BUSY")
        self.assertEqual(page.evaluate("editor.innerHTML"), "<p>draft</p><p>content</p>")
        self.assertTrue(page.evaluate("(reset(),send.setAttribute('data-attachment-id','file'),true)"))
        self.assertEqual(submit(message), "COMPOSER-BUSY")
        self.assertEqual(page.evaluate("submitted.length"), 2)
        self.assertTrue(page.evaluate("""(()=>{
            send.removeAttribute('data-attachment-id');send.className='new-class';editor.className='new-class';
            editor.setAttribute('role','textbox');editor.setAttribute('aria-multiline','true');
            send.setAttribute('data-testid','stop-button');return true})()"""))
        self.assertEqual(submit(message), "SEND-UNKNOWN")
        self.assertTrue(page.evaluate("(send.setAttribute('data-testid','send-button'),true)"))
        self.assertEqual(submit(message), "RESUME-REQUESTED")
        self.assertTrue(page.evaluate("(send.after(send.cloneNode(true)),true)"))
        self.assertEqual(submit(message), "AMBIGUOUS")
        self.assertTrue(page.evaluate("(editor.after(editor.cloneNode(true)),true)"))
        self.assertNotEqual(submit(message), "RESUME-REQUESTED")
        self.assertEqual(page.evaluate("submitted.length"), 3)

    def test_real_hidden_idle_portal_and_sidebar_guards(self):
        browser = browser_path()
        if not browser:
            if os.environ.get('GITHUB_ACTIONS'):
                self.fail('Expected Chrome or Edge on the Windows runner')
            self.skipTest('Install Chrome or Edge to run the offline renderer test')
        with tempfile.TemporaryDirectory(prefix='compact-dom-') as root:
            fixture = Path(root) / 'index.html'
            html = PAGE.replace('@TID@', TID).replace('@OTHER@', OTHER)
            fixture.write_text(html.replace('@LOCATION@', cdp._LOCATION).replace('@DOM@', cdp._DOM), encoding='utf-8')
            result = subprocess.run(
                [str(browser), '--headless', '--no-first-run', '--no-default-browser-check', '--disable-extensions',
                 '--disable-background-networking', '--disable-component-update', '--disable-gpu',
                 f'--user-data-dir={Path(root) / "profile"}', '--dump-dom', fixture.as_uri()],
                capture_output=True, timeout=35, check=False, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(result.returncode, 0, result.stderr[-1000:])
            self.assertIn(b'<body>PASS</body>', result.stdout, result.stdout[-600:])
