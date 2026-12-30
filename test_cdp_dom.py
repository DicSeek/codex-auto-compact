"""Exercise the production DOM checks in a temporary offline Chromium profile."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import cdp_compact as cdp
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
