"""用替身窗口、编辑器和输入时钟验证 PowerShell；永不执行真实的桌面查找和输入函数。"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import auto_compact as ac


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 only")
class ScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="界面测试 & mock ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = self.root / "test.ps1"
        self.source = Path(ac.UI_SCRIPT).read_text(encoding="ascii")

    def run_script(self, fixture, params=()):
        self.script.write_text(fixture, encoding="ascii")
        result = subprocess.run([ac.powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", str(self.script), *params], check=False, timeout=12,
                                creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr.decode("mbcs", errors="replace"))
        return result.stdout.decode("ascii").strip()

    def section(self, start, end):
        return self.source[self.source.index(start):self.source.index(end, self.source.index(start))]

    def test_checkpoint_is_single_line_and_matches_both_other_transports(self):
        st = ac.new_state("")
        st.update(checkpoint_done=["done"], checkpoint_todo=["todo"], checkpoint_requests=["a", "b"],
                  checkpoint_results=80)
        fixture = "$Checkpoint='2,1,1,80'\n" + self.section("$script:docName =", "function Write-Result")
        fixture += "Write-Output ([BitConverter]::ToString([Text.Encoding]::UTF8.GetBytes($script:resumeText)))"
        message = bytes.fromhex(self.run_script(fixture).replace("-", "")).decode("utf8")
        self.assertEqual(message, ac.policy.resume_message(st, ac.RESUME_TEXT))
        self.assertEqual(message.splitlines(), [message])

    def test_automation_ids_survive_css_change_and_ignore_lookalikes(self):
        script = self.section("$sendNames =", "function Find-Controls") + r"""
$ErrorActionPreference='Stop'
if (-not (Test-ComposerEditor @{ClassName='other';AutomationId='composer-input'})) {throw 'editor id'}
if (-not (Test-ComposerAction @{ClassName='other';AutomationId='send-button'})) {throw 'send id'}
if (Test-ComposerAction @{ClassName='not-bg-composer-primary';AutomationId='xsend-button'}) {throw 'unrelated'}
if (Test-ComposerEditor @{ClassName='ProseMirror-copy';AutomationId='unrelated'}) {throw 'lookalike'}
if (Test-SendLabel 'Send feedback') {throw 'unrelated action'}
Write-Output 'PASS'
"""
        self.assertEqual(self.run_script(script), "PASS")

    def test_complete_script_parses_and_input_class_compiles_without_invoking_it(self):
        fixture = self.section("param(", "$script:docName =") + r"""
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($Rollout, [ref]$null, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }
Write-Output 'PASS'
"""
        self.assertNotIn("RootElement", fixture)
        self.assertNotIn("[CacInput]::", fixture)
        self.assertEqual(self.run_script(fixture, ["-Rollout", ac.UI_SCRIPT]), "PASS")

    def test_movement_can_continue_without_cursor_injection_but_keys_and_drag_block(self):
        # 用模拟输入、时钟和窗口编译实际的分类及点击代码，不接入真实系统输入。
        fixture = r"""
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class CacInput {
  public static uint Now = 6000;
  public static int Button = 0, Messages = 0, Moves = 0, Target = 10, Focus = 10;
  public static bool Motion = true, Fail = false, Unknown = false;
  static long RawTick() { return Now; }
  struct Point { public int x, y; }
  struct MovePoint { public int x, y; public uint tick; public UIntPtr extra; }
  static short GetAsyncKeyState(int key) { return (short)(Button==key ? -1 : 0); }
  static bool GetCursorPos(out Point p) { p=new Point(); p.x=(int)Now; return true; }
  static int GetMouseMovePointsEx(uint size,ref MovePoint current, MovePoint[] recent, int count, uint mode) {
    recent[0].tick=Motion ? Now : Now-1; recent[0].x=current.x; recent[1].x=current.x-1; recent[0].extra=UIntPtr.Zero;
    return Unknown ? -1 : 2;
  }
  static IntPtr WindowFromPoint(Point p) { return new IntPtr(11); }
  static IntPtr GetAncestor(IntPtr window, uint flag) { return new IntPtr(Target); }
  static bool ScreenToClient(IntPtr win,ref Point p) { p.x-=10; p.y-=20; return true; }
  static IntPtr GetForegroundWindow() { return new IntPtr(Focus); }
  static IntPtr SendMessageTimeout(IntPtr child,uint msg,UIntPtr w,IntPtr pos,uint flags,uint timeout,out UIntPtr result) {
    result=UIntPtr.Zero;
    if (child.ToInt32()!=11 || msg!=0x0201+(Messages%2) || pos.ToInt32()!=(100|(200<<16))) throw new Exception("bad target");
    Messages++; return new IntPtr(Fail ? 0 : 1);
  }
  static void Wait(int amount) { Now+=(uint)amount; Moves++; }
  public static bool AllowMouseMove;
  public static bool Moving { get; private set; }
  static long lastAction = -1L, lastSample = -1L;
""" + self.section("  static bool IsPointerMovement", "  static bool Send(").replace(
            "Environment.TickCount", "Now").replace("System.Threading.Thread.Sleep", "Wait") + self.section(
            "  public static bool Click(", "    int left=GetSystemMetrics").replace("Environment.TickCount", "Now") + r"""
    throw new Exception("unexpected global click");
  }
""" + self.section("  static bool ClickInWindow", "$script:docName =") + r"""
if ([CacInput]::Idle(3000)) { throw 'strict mode ignored movement' }
[CacInput]::AllowMouseMove=$true
if (-not [CacInput]::Idle(3000) -or [CacInput]::Moves -ne 250) { throw 'continuous motion blocked' }
$baseline=[CacInput]::InputTick()
[CacInput]::Now+=50
if ([CacInput]::InputTick() -ne $baseline -or -not [CacInput]::Moving) { throw 'motion changed input guard' }
if (-not [CacInput]::Click([IntPtr]10,110,220) -or [CacInput]::Messages -ne 2) { throw 'direct click' }
[CacInput]::Target=9
if ([CacInput]::Click([IntPtr]10,110,220)) { throw 'other window' }
[CacInput]::Target=10
[CacInput]::Focus=9
if ([CacInput]::Click([IntPtr]10,110,220)) { throw 'lost focus' }
[CacInput]::Focus=10
foreach ($key in @(1,2,4,5,6,16,17,18,91,92)) {
  [CacInput]::Button=$key
  if ([CacInput]::Idle(250) -or [CacInput]::Click([IntPtr]10,110,220)) { throw 'held button' }
}
[CacInput]::Button=0
if ([CacInput]::Messages -ne 2) { throw 'sent to wrong window' }
[CacInput]::Motion=$false
[CacInput]::Now+=1
if ([CacInput]::InputTick() -eq $baseline -or [CacInput]::Idle(3000)) { throw 'keyboard or wheel' }
[CacInput]::Motion=$true
[CacInput]::Now+=200
if ([CacInput]::Idle(3000)) { throw 'movement hid recent click' }
[CacInput]::Unknown=$true
[CacInput]::Now+=4000
if ([CacInput]::Idle(3000)) { throw 'unclassified input' }
[CacInput]::Unknown=$false
[CacInput]::Now+=4000
[CacInput]::Fail=$true
if ([CacInput]::Click([IntPtr]10,110,220) -or [CacInput]::Messages -ne 4) { throw 'partial delivery' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertNotIn("RootElement", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_file_time_stop_signal_input_and_task_guards(self):
        rollout = self.root / "日志.jsonl"
        rollout.write_bytes(b"{}\n")
        stop = self.root / "stop"
        fixture = self.section("param(", "Add-Type -AssemblyName UIAutomationClient") + r"""
Add-Type -TypeDefinition @'
public static class CacInput {
  public static bool IsIconic(int window) { return false; }
  public static long InputTick() { return 1; }
}
'@
""" + self.section("$sendNames =", "function Find-Controls") + self.section(
            "function Test-Rollout", "function Find-CompactRow") + r"""
$win = @{Current=@{IsOffscreen=$false}}
$hwnd = 1
$script:docName = 'demo'
$doc = @{Current=@{Name='demo'}}
$composer = @{Current=@{IsEnabled=$true;IsOffscreen=$false}}
$send = @{Current=@{Name='Send';IsOffscreen=$false;IsEnabled=$false}}
$script:draft = ''
function Get-ComposerText($unused) { return $script:draft }
function Set-ComposerText($unused, [string]$text) { $script:draft = $text }
if ((Test-EmptyComposer) -ne '') { throw 'time precision mismatch or incorrect initial state' }
$ExpectedWriteTime++
if ((Test-Session) -ne 'SESSION-CHANGED') { throw 'same size rewrite' }
$ExpectedWriteTime--
$send.Current.Name = 'Stop generating'
if ((Test-EmptyComposer) -ne 'TURN-RUNNING') { throw 'running turn' }
$send.Current.Name = 'other'
if ((Test-Session) -ne 'SEND-UNKNOWN') { throw 'unknown button' }
$send.Current.ClassName = 'size-token-button-composer bg-composer-primary'
if ((Test-EmptyComposer) -ne '') { throw 'disabled primary button' }
$send.Current.IsEnabled = $true
if ((Test-EmptyComposer) -ne 'SEND-UNKNOWN') { throw 'unknown enabled button' }
$send.Current.Name = 'Dictate'
if ((Test-EmptyComposer) -ne '') { throw 'voice button' }
$send.Current.Name = 'Send (Enter)'
if ((Test-EmptyComposer) -ne 'COMPOSER-BUSY') { throw 'attachment' }
$send.Current.IsEnabled = $false
if ((Test-EmptyComposer) -ne '') { throw 'send label' }
$send.Current.Name = 'Send'
$script:draft = '/compact'
$script:ownInputTick = 0
if ((Clear-OwnCommand) -ne 'USER-ACTIVE' -or $script:draft -cne '/compact') { throw 'interrupted input' }
$script:ownInputTick = 1
if ((Clear-OwnCommand) -ne '' -or $script:draft) { throw 'cleanup' }
[IO.File]::WriteAllText($StopFile,'stop')
if ((Test-Session) -ne 'STOP-REQUESTED') { throw 'stop request' }
foreach ($name in @('Compact', 'Compact Compact this chat', 'Compact this chat', 'CompactCompact this chat',
  '/compact Summarize conversation', '/compact Compact conversation', 'Compact current context',
  [regex]::Unescape('\u538b\u7f29'), [regex]::Unescape('\u538b\u7f29\u4e0a\u4e0b\u6587'),
  [regex]::Unescape('\u538b\u7f29\u5f53\u524d\u5bf9\u8bdd'))) {
    if (-not (Test-CompactItem $name)) { throw ('legitimate menu ' + $name) }
}
foreach ($name in @('Use /compact', 'Compact archive files', 'compactifier', 'send /compact', '/compact-other',
  'compactchat', 'compactcontext', 'Compact a file', 'Compact this document')) {
    if (Test-CompactItem $name) { throw ('wrong menu ' + $name) }
}
Write-Output 'PASS'
"""
        stamp = rollout.stat().st_mtime_ns // 100 + 116444736000000000
        self.assertEqual(self.run_script(fixture, ["-Rollout", str(rollout), "-ExpectedSize", "3",
                                                   "-ExpectedWriteTime", str(stamp), "-StopFile", str(stop)]), "PASS")

    def test_fast_mouse_moves_between_every_pair_of_clock_samples(self):
        fixture = r"""
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class CacInput {
  public static uint Now=7000;
  public static int Key=0;
  public static bool Fast=false, Unknown=false, Stationary=false;
  static long RawTick() { if (Fast) ++Now; return Now; }
  struct Point { public int x,y; }
  struct MovePoint { public int x,y; public uint tick; public UIntPtr extra; }
  static short GetAsyncKeyState(int key) { return (short)(Key==key ? -1 : 0); }
  static bool GetCursorPos(out Point p) { p=new Point(); p.x=(int)Now; p.y=50; return true; }
  static int GetMouseMovePointsEx(uint size,ref MovePoint pt,MovePoint[] history,int count,uint mode) {
    if (Unknown) return -1;
    history[0].extra=UIntPtr.Zero;
    history[0].tick=Now; history[0].x=pt.x; history[1].x=pt.x-(Stationary ? 0 : 1);
    return 2;
  }
  static void Wait(int ms) { Now+=(uint)ms; }
  public static bool AllowMouseMove=true;
  public static bool Moving { get; private set; }
  static long lastAction=-1L, lastSample=-1L;
""" + self.section("  static bool IsPointerMovement", "  static bool Send(").replace(
            "Environment.TickCount", "Now").replace("System.Threading.Thread.Sleep", "Wait") + r"""
}
'@
[CacInput]::Stationary=$true
$baseline=[CacInput]::InputTick()
if ($baseline -ne 7000) { throw 'lost initial non-motion tick' }
[CacInput]::Stationary=$false
[CacInput]::Fast=$true
if ([CacInput]::Idle(3000)) { throw 'recent input lost' }
[CacInput]::Now+=4000
foreach ($i in 1..100) {
  if ([CacInput]::InputTick() -ne $baseline -or -not [CacInput]::Moving) { throw 'fast motion blocked' }
}
if (-not [CacInput]::Idle(3000)) { throw 'fast motion not idle' }
[CacInput]::Unknown=$true
if ([CacInput]::InputTick() -ne -1 -or [CacInput]::Idle(3000)) { throw 'history unavailable' }
[CacInput]::Unknown=$false
[CacInput]::Stationary=$true
if ([CacInput]::InputTick() -ne -1) { throw 'timestamps alone are not movement' }
[CacInput]::Stationary=$false
foreach ($key in @(1,2,4,5,6,16,17,18,91,92)) {
  [CacInput]::Key=$key
  if ([CacInput]::InputTick() -ne -1) { throw 'held key or drag' }
}
[CacInput]::Key=0
if ([CacInput]::Idle(3000)) { throw 'recent drag lost' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_cooldown_activates_only_checked_visible_window_and_returns_without_typing(self):
        fixture = self.section("param(", "Add-Type -AssemblyName UIAutomationClient") + r"""
Add-Type -TypeDefinition @'
public static class CacInput {
  public static int Activations=0;
  public static long Tick=123;
  public static long InputTick() { return Tick; }
  public static bool Ready=true, Accepted=true;
  public static bool Idle(int ms) { return Ready; }
  public static int GetForegroundWindow() { return 9; }
  public static bool SetForegroundWindow(int handle) {
    if (handle != 17) throw new System.Exception("wrong window");
    Activations++; return Accepted;
  }
}
'@
""" + self.section("function Test-SwitchOptions", "function Test-NavigationDraft") + r"""
$hwnd=17
$ExpectNameEsc='target'
$Rollout='rollout-cccccccc-aaaa-bbbb-cccc-dddddddddddd.jsonl'
$ExpectedSize=200
$ExpectedWriteTime=100
$StopFile='cancel'
$ActivateVisible=$true
$SwitchThread='cccccccc-aaaa-bbbb-cccc-dddddddddddd'
if ((Test-SwitchOptions) -ne 'ID-MISMATCH') { throw 'allowed simultaneous navigation' }
$SwitchThread=''
$AllowKeys=$true
if ((Test-SwitchOptions) -ne 'ID-MISMATCH') { throw 'allowed typing mode' }
$AllowKeys=$false
if ((Test-SwitchOptions) -ne '') { throw 'cooldown option rejected' }
function Test-EmptyComposer {
  $script:checks++
  if ($script:checks -eq 2 -and $script:inputRace) { [CacInput]::Tick++ }
  if ($script:checks -eq 2) { return $script:reason }
  return ''
}
function Check-Activation {
  $script:checks=0
""" + self.section("  $send = $buttons[0]", "  if ($DryRun) { return 'WOULD-SUBMIT'").replace(
            "  $send = $buttons[0]", "") + r"""
  throw 'should return before input'
}
[CacInput]::Ready=$false
if ((Check-Activation) -ne 'USER-ACTIVE') { throw 'activity' }
[CacInput]::Ready=$true
foreach ($script:reason in @('SESSION-CHANGED','STOP-REQUESTED','COMPOSER-BUSY')) {
  if ((Check-Activation) -ne $script:reason -or [CacInput]::Activations) { throw 'missed recheck' }
}
$script:reason=''
$script:inputRace=$true
if ((Check-Activation) -ne 'USER-ACTIVE' -or [CacInput]::Activations) { throw 'missed concurrent input' }
$script:inputRace=$false
[CacInput]::Accepted=$false
if ((Check-Activation) -ne 'NO-FOREGROUND') { throw 'activation failed' }
[CacInput]::Accepted=$true
foreach ($Action in @('Compact','Stop','Resume')) {
  if ((Check-Activation) -ne 'OPENING-THREAD') { throw 'activation did not return' }
}
if ([CacInput]::Activations -ne 4) { throw 'unexpected activation' }
Write-Output 'PASS'
"""
        self.assertNotIn("RootElement", fixture)
        self.assertNotIn("DllImport", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_navigation_opens_only_valid_thread_after_idle_then_returns_without_typing(self):
        fixture = self.section("param(", "Add-Type -TypeDefinition") + r"""
Add-Type -TypeDefinition @'
public static class CacInput {
  public static bool Ready = true;
  public static long Tick = 123;
  public static long InputTick() { return Tick; }
  public static bool Idle(int ms) { return Ready; }
  public static bool SetForegroundWindow(System.IntPtr handle) { return handle.ToInt64()==17; }
}
'@
""" + self.section("$sendNames =", "function Find-Controls") + self.section(
            "function Test-SwitchOptions", "function Start-Compact") + r"""
$control = [System.Windows.Automation.ControlType]
$script:id = 'cccccccc-aaaa-bbbb-cccc-dddddddddddd'
$SwitchThread = $script:id
$ExpectNameEsc = $expect = 'target'
$Rollout = 'rollout-' + $script:id + '.jsonl'
$ExpectedSize = 100
$ExpectedWriteTime = 200
$StopFile = 'cancel'
$script:launches = 0
$script:editor = @{Current=@{ClassName='ProseMirror';IsOffscreen=$false}}
$script:button = @{Current=@{Name='Send';IsEnabled=$false;ClassName='bg-composer-primary'}}
$script:draft = ''
$script:denied = ''
function Test-Rollout { return $script:denied }
function Find-Controls($doc,$type) { if ($type -eq $control::Edit) { return $script:editor }; return $script:button }
function Get-ComposerText($editor) { return $script:draft }
function Get-AppxPackage { if ($script:motion) { [CacInput]::Tick++ }; return @{PublisherId='2p2nqsd0c76g0'} }
function Start-Process([string]$FilePath) {
  if ($FilePath -cne ('codex://threads/' + $script:id)) { throw 'wrong target' }
  $script:launches++
}
$doc = @{Current=@{Name='target'}}
$SwitchThread = 'x/other'
if ((Request-ThreadSwitch $null @($doc)) -ne 'ID-MISMATCH') { throw 'bad id' }
$SwitchThread = $script:id
$DryRun = $true
if ((Request-ThreadSwitch $null @($doc)) -ne 'ID-MISMATCH') { throw 'dry run' }
$DryRun = $false
$script:draft = 'draft'
if ((Request-ThreadSwitch $null @($doc)) -ne 'SWITCH-DRAFT') { throw 'draft' }
$script:draft = ''
$script:button.Current.IsEnabled=$true
if ((Request-ThreadSwitch $null @($doc)) -ne 'SWITCH-DRAFT') { throw 'attachment' }
$script:button.Current.IsEnabled=$false
$script:denied='SESSION-CHANGED'
if ((Request-ThreadSwitch $null @($doc)) -ne 'SESSION-CHANGED') { throw 'stale' }
$script:denied=''
[CacInput]::Ready=$false
if ((Request-ThreadSwitch $null @($doc)) -ne 'USER-ACTIVE') { throw 'activity' }
[CacInput]::Ready=$true
$script:motion=$true
if ((Request-ThreadSwitch $null @($doc)) -ne 'USER-ACTIVE') { throw 'race' }
$script:motion=$false
$targetWindow = @{Current=@{NativeWindowHandle=17}}
if ((Request-ThreadSwitch $targetWindow @($doc)) -ne 'OPENING-THREAD' -or $script:launches) { throw 'visible target' }
if ((Request-ThreadSwitch $null @($doc)) -ne 'OPENING-THREAD' -or $script:launches -ne 1) { throw 'open by id' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertNotIn("RootElement", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_title_wire_format_roundtrip(self):
        fixture = self.section("param(", "Add-Type -AssemblyName UIAutomationClient") + self.section(
            "$script:docName =", "$element =") + r"""
$titles = @([regex]::Unescape($ExpectNameEsc))
$script:docName = ConvertTo-Json -InputObject $titles -Compress
Write-Result 'VISIBLE'
"""
        name = '对话 "Title" \\ 🧪'
        escaped = "".join(r"\u" + name.encode("utf-16-be")[i:i + 2].hex()
                          for i in range(0, len(name.encode("utf-16-be")), 2))
        self.script.write_text(fixture, encoding="ascii")
        with patch.object(ac, "UI_SCRIPT", str(self.script)), patch.object(ac, "running_instances", return_value={1: self.root}), \
                patch.object(ac, "PROFILE", Mock(web_dir=self.root)):
            code, doc = ac.run_ui(["-ExpectNameEsc", escaped, "-ListTitles"])
        self.assertEqual(code, "VISIBLE")
        self.assertEqual(json.loads(doc), [name])

    def test_popup_geometry_ambiguity_and_final_click_checks_with_fake_controls(self):
        # 使用真实的条件构建和菜单过滤代码。查找范围只包含在内存中构造的控件。
        fixture = self.section("Add-Type -AssemblyName UIAutomationClient", "Add-Type -TypeDefinition") + r"""
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
public static class CacInput {
  public static int Clicks = 0;
  public static long Tick = 123;
  public static long InputTick() { return Tick; }
  public static bool Idle(int ms) { return true; }
  public static bool Click(int win, int x, int y) {
    if (win != 13 || x != 270 || y != 320) return false;
    Clicks++; return true;
  }
  public static long AfterInput(long last) { return Tick; }
}
public static class FakeHitTest {
  public static object Hit;
  public static object FromPoint(object pt) { return Hit; }
}
'@
$control = [System.Windows.Automation.ControlType]
$element = [System.Windows.Automation.AutomationElement]
$scope = [System.Windows.Automation.TreeScope]
$doc = [pscustomobject]@{Current=@{Name='Demo'}}
Add-Member -InputObject $doc -MemberType ScriptMethod -Name FindAll -Value { return @($script:popup) }
$script:popup = [pscustomobject]@{Current=@{Name='Slash commands';ClassName='';IsOffscreen=$false}}
Add-Member -InputObject $script:popup -MemberType ScriptMethod -Name FindAll -Value { return $script:items }
$composer = @{Current=@{BoundingRectangle=[System.Windows.Rect]::new(100,400,600,80);HasKeyboardFocus=$true}}
function New-Row {
  return @{ Current=@{Name='Compact this chat';IsEnabled=$true;IsOffscreen=$false;ControlType=$control::MenuItem;
    BoundingRectangle=[System.Windows.Rect]::new(120,300,300,40)} }
}
$hwnd = 13
$script:ownInputTick = 123
$script:command='/compact'
function Get-ComposerText($editor) { return $script:command }
function Test-Session { return $script:reason }
""" + self.section("function Test-CompactItem", "function Invoke-CommandMenu") + r"""
$item = New-Row
$script:items = @($item)
if ($null -eq (Find-CompactRow)) { throw 'valid popup rejected' }
$script:popup.Current.Name='Transcript'
if ($null -ne (Find-CompactRow)) { throw 'transcript' }
$script:popup.Current.ClassName='suggestion-menu'
$script:items = @($item, (New-Row))
if ($null -ne (Find-CompactRow)) { throw 'ambiguous popup' }
$script:items = @($item)
$item.Current.BoundingRectangle = [System.Windows.Rect]::new(1000,300,400,40)
if ($null -ne (Find-CompactRow)) { throw 'outside composer' }
$item.Current.BoundingRectangle = [System.Windows.Rect]::new(120,300,300,40)
$item.Current.IsEnabled=$false
if ($null -ne (Find-CompactRow)) { throw 'disabled option' }
$item.Current.IsEnabled=$true
$found = Find-CompactRow
if ($null -eq $found) { throw 'suggestion menu' }
$element = [FakeHitTest]
$script:reason = 'STOP-REQUESTED'
if ((Invoke-CompactRow $found) -ne 'STOP-REQUESTED') { throw 'stop' }
$script:reason = ''
if ((Invoke-CompactRow $found) -ne 'NO-FOCUS') { throw 'covered by another control' }
[FakeHitTest]::Hit = $found
$composer.Current.HasKeyboardFocus = $false
if ((Invoke-CompactRow $found) -ne 'NO-FOCUS') { throw 'keyboard focus' }
$composer.Current.HasKeyboardFocus = $true
$script:command = '/compact my edit'
if ((Invoke-CompactRow $found) -ne 'COMPOSER-BUSY') { throw 'user draft' }
$script:command = '/compact'
[CacInput]::Tick = 124
if ((Invoke-CompactRow $found) -ne 'USER-ACTIVE') { throw 'mouse input' }
if ([CacInput]::Clicks) { throw 'unexpected click' }
[CacInput]::Tick = 123
if ((Invoke-CompactRow $found) -ne 'SELECTED-KEYS' -or [CacInput]::Clicks -ne 1) { throw 'no click' }
$composer.Current.HasKeyboardFocus = $false
$found.Current.HasKeyboardFocus = $true
if ((Invoke-CompactRow $found) -ne 'SELECTED-KEYS' -or [CacInput]::Clicks -ne 2) { throw 'menu focus' }
Write-Output 'PASS'
"""
        self.assertNotIn("RootElement", fixture)
        self.assertNotIn("DllImport", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_stop_and_resume_use_only_the_expected_button_and_exact_message(self):
        fixture = self.section("param(", "Add-Type -TypeDefinition") + r"""
Add-Type -TypeDefinition @'
public static class CacInput {
  public static int Clicks = 0;
  public static long Tick = 87;
  public static bool Moving = false;
  public static int Window = 17;
  public static string Draft = "";
  public static bool IsIconic(int hwnd) { return false; }
  public static int GetForegroundWindow() { return Window; }
  public static bool Idle(int ms) { return true; }
  public static long InputTick() { return Tick; }
  public static long AfterInput(long last) { return Tick; }
  public static bool Click(int win, int x, int y) {
    if (win != Window || x != 270 || y != 320) return false;
    Clicks++; return true;
  }
}
public static class FakeButtonHit {
  public static object Hit;
  public static object FromPoint(object pt) { return Hit; }
}
'@
""" + self.section("$script:docName =", "function Write-Result") + self.section(
            "$sendNames =", "function Find-Controls") + self.section(
            "function Test-Rollout", "function Test-CompactItem") + self.section(
            "function Invoke-GoalResume", "function Start-Compact") + r"""
$hwnd = 17
$win = @{Current=@{IsOffscreen=$false}}
$script:docName = 'demo'
$doc = @{Current=@{Name='demo'}}
$composer=[pscustomobject]@{Current=@{IsEnabled=$true; IsOffscreen=$false; HasKeyboardFocus=$true}}
Add-Member -InputObject $composer -MemberType ScriptMethod -Name SetFocus -Value {}
$send=@{Current=@{Name='Stop'; IsOffscreen=$false; IsEnabled=$true;
  BoundingRectangle=[System.Windows.Rect]::new(120,300,300,40)}}
$element = [FakeButtonHit]
function Get-ComposerText($editor) { return [CacInput]::Draft }
function Set-ComposerText($editor, [string]$text) { [CacInput]::Draft=$text }
function Start-Sleep([int]$Milliseconds) {
  if ($Milliseconds -eq 350) {
    $send.Current.IsEnabled=$true
    if ($script:edited) { [CacInput]::Draft+=' other'; [CacInput]::Tick++ }
  }
}
$Action='Stop'
if ((Test-EmptyComposer) -ne '') { throw 'valid stop blocked' }
if ((Invoke-ComposerButton) -ne 'NO-FOCUS') { throw 'occluded control' }
[FakeButtonHit]::Hit=$send
$send.Current.Name='Send'
if ((Invoke-ComposerButton) -ne 'TURN-NOT-RUNNING') { throw 'send is not stop' }
$Action='ResumeGoal'
$send.Current.IsEnabled=$false
function Find-Controls { return $script:goalButtons }
$script:goalButtons=@()
if ((Invoke-GoalResume) -ne 'NO-GOAL-BUTTON') { throw 'missing goal' }
$goalButton=[pscustomobject]@{Current=@{Name='Resume goal'; IsEnabled=$true; IsOffscreen=$false}}
$script:goalButtons=@($goalButton,$goalButton)
if ((Invoke-GoalResume) -ne 'AMBIGUOUS') { throw 'duplicate goal' }
$script:goalButtons=@($goalButton)
$script:goalClicks=0
$script:goalPattern=New-Object psobject
Add-Member -InputObject $script:goalPattern -MemberType ScriptMethod -Name Invoke -Value { $script:goalClicks++ }
Add-Member -InputObject $goalButton -MemberType ScriptMethod -Name TryGetCurrentPattern -Value {
  param($pattern,$result)
  $result.Value=$script:goalPattern
  return $true
}
[CacInput]::Draft='draft'
if ((Invoke-GoalResume) -ne 'COMPOSER-BUSY') { throw 'goal draft' }
[CacInput]::Draft=''
if ((Invoke-GoalResume) -ne 'RESUME-REQUESTED' -or $script:goalClicks -ne 1) { throw 'goal resume' }
$send.Current.IsEnabled=$true
$Action='Stop'
$send.Current.Name=[regex]::Unescape('\u505c\u6b62')
[CacInput]::Draft='my draft'
if ((Invoke-ComposerButton) -ne 'COMPOSER-BUSY') { throw 'draft' }
[CacInput]::Draft=''
[CacInput]::Window=18
if ((Invoke-ComposerButton) -ne 'NO-FOREGROUND') { throw 'foreground' }
[CacInput]::Window=17
if ([CacInput]::Clicks -or (Invoke-ComposerButton) -ne 'STOP-REQUESTED-UI') { throw 'stop' }
$Action='Resume'
if ((Invoke-Resume) -ne 'TURN-RUNNING') { throw 'running' }
$send.Current.Name='Send'
if ((Invoke-Resume) -ne 'COMPOSER-BUSY') { throw 'attached file' }
$send.Current.IsEnabled=$false
$script:edited=$true
if ((Invoke-Resume) -ne 'USER-ACTIVE') { throw 'user started typing' }
if ((Clear-OwnCommand) -ne 'COMPOSER-BUSY' -or -not [CacInput]::Draft.EndsWith(' other')) { throw 'edited draft' }
$script:edited=$false
$send.Current.IsEnabled=$false
[CacInput]::Draft=''
if ([CacInput]::Clicks -ne 1 -or (Invoke-Resume) -ne 'RESUME-REQUESTED') { throw 'resume' }
if ([CacInput]::Clicks -ne 2 -or $script:ownsCommand) { throw 'unexpected click count' }
if ((Invoke-ComposerButton) -ne 'COMPOSER-BUSY') { throw 'cannot send twice' }
$AllowMouseMove=$true
[CacInput]::Moving=$true
$script:invokes=0
$script:pattern=[pscustomobject]@{}
Add-Member -InputObject $script:pattern -MemberType ScriptMethod -Name Invoke -Value { $script:invokes++ }
Add-Member -InputObject $send -MemberType ScriptMethod -Name TryGetCurrentPattern -Value {
  param($pattern,$result)
  $result.Value=$script:pattern
  return $true
}
[CacInput]::Draft=''
$send.Current.Name='Stop'
$Action='Stop'
if ((Invoke-ComposerButton) -ne 'STOP-REQUESTED-UI' -or $script:invokes -ne 1) { throw 'direct stop' }
$send.Current.Name='Send'
$send.Current.IsEnabled=$false
$Action='Resume'
if ((Invoke-Resume) -ne 'RESUME-REQUESTED' -or $script:invokes -ne 2) { throw 'direct resume' }
if ([CacInput]::Clicks -ne 2) { throw 'motion moved the cursor' }
Write-Output ([BitConverter]::ToString([Text.Encoding]::UTF8.GetBytes([CacInput]::Draft)))
"""
        self.assertNotIn("RootElement", fixture)
        self.assertNotIn("DllImport", fixture)
        self.assertEqual(self.run_script(fixture), ac.RESUME_TEXT.encode("utf8").hex("-").upper())

    def test_menu_flow_with_fake_editor_and_clock(self):
        fixture = r"""
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
public static class CacInput {
    public static long Tick = 100;
    public static int Types = 0;
    public static int GetForegroundWindow() { return 12; }
    public static long InputTick() { return Tick; }
    public static long AfterInput(long prev) { return Tick; }
    public static bool Idle(int ms) { return true; }
    public static bool TypeCommand(int hwnd) { Types++; Tick++; return true; }
}
'@
$hwnd = 12
$ProbeSet = $false
$composer = [pscustomobject]@{Current=@{HasKeyboardFocus=$true}}
Add-Member -InputObject $composer -MemberType ScriptMethod -Name SetFocus -Value {}
function Test-EmptyComposer { return $script:blocked }
function Test-Session { return $script:changed }
function Get-ComposerText($editor) { if ($script:selected) { return '' }; return '/compact' }
function Find-CompactRow { $script:queries++; if ($script:queries -lt 2) { return $null }; return 'row' }
function Invoke-CompactRow($row) { $script:selected=$true; return 'SELECTED-KEYS' }
function Start-Sleep([int]$Milliseconds) { if ($script:interrupted) { [CacInput]::Tick++ } }
""" + self.section("function Invoke-CommandMenu", "function Start-Compact") + r"""
$script:blocked='COMPOSER-BUSY'
if ((Invoke-CommandMenu) -ne 'COMPOSER-BUSY' -or [CacInput]::Types) { throw 'draft' }
$script:blocked=''
$script:changed='STOP-REQUESTED'
if ((Invoke-CommandMenu) -ne 'STOP-REQUESTED' -or $script:selected) { throw 'stop' }
$script:changed=''
$script:interrupted=$true
if ((Invoke-CommandMenu) -ne 'USER-ACTIVE' -or $script:selected) { throw 'interruption' }
$script:interrupted=$false
if ((Invoke-CommandMenu) -ne 'SELECTED-KEYS' -or -not $script:selected -or $script:ownsCommand) { throw 'selection' }
if ($script:queries -ne 2) { throw 'slow popup' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertNotIn("RootElement", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")

    def test_after_click_polls_slow_menu_without_reissuing_input(self):
        fixture = r"""
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
public static class CacInput {
    public static long Tick = 100;
    public static int Types = 0;
    public static int GetForegroundWindow() { return 12; }
    public static long InputTick() { return Tick; }
    public static long AfterInput(long prev) { return Tick; }
    public static bool Idle(int ms) { return true; }
    public static bool TypeCommand(int hwnd) { Types++; Tick++; return true; }
}
'@
$hwnd = 12
$ProbeSet = $false
$composer = [pscustomobject]@{Current=@{HasKeyboardFocus=$true}}
Add-Member -InputObject $composer -MemberType ScriptMethod -Name SetFocus -Value {}
function Test-EmptyComposer { return '' }
function Test-Session {
    if ($script:clicked -and $script:case -eq 'changed') { return 'SESSION-CHANGED' }
    return ''
}
function Get-ComposerText($editor) {
    if ($script:case -eq 'slow' -and $script:waited -ge 1350) { return '' }
    return '/compact'
}
function Find-CompactRow {
    if ($script:clicked -and $script:case -eq 'closed') { return $null }
    return 'row'
}
function Invoke-CompactRow($row) {
    if ($script:clicked) { throw 'duplicate click' }
    $script:clicked = $true
    return 'SELECTED-KEYS'
}
function Start-Sleep([int]$Milliseconds) {
    if ($script:clicked) {
        $script:waited += $Milliseconds
        if ($script:case -eq 'user') { [CacInput]::Tick++ }
    }
}
""" + self.section("function Invoke-CommandMenu", "function Invoke-ComposerButton") + r"""
$tests = @{slow='SELECTED-KEYS';changed='SELECTED-KEYS';user='ACTION-UNCERTAIN';
           closed='ROW-NO-EFFECT';open='ROW-STILL-OPEN'}
foreach ($case in $tests.Keys) {
    $script:clicked = $false
    $script:waited = 0
    $result = Invoke-CommandMenu
    if (-not $script:clicked -or $result -ne $tests[$case]) { throw ($case + ': ' + $result) }
    if ($case -in @('open','closed') -and $script:waited -lt 3000) { throw 'premature failure' }
    if ($case -in @('user','changed','slow') -and $script:ownsCommand) { throw 'unsafe cleanup' }
}
if ([CacInput]::Types -ne $tests.Count) { throw 'typed twice' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertNotIn("RootElement", fixture)
        self.assertEqual(self.run_script(fixture), "PASS")


if __name__ == "__main__":
    unittest.main()
