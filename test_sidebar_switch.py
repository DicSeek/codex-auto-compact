"""离线验证多账号的侧栏切换。仅使用模拟的进程、文档和 UIA 控件。"""
import os
import unittest
from unittest.mock import Mock, patch

import auto_compact as ac
import test_ui_offline as offline


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 only")
class SidebarTests(unittest.TestCase):
    def setUp(self):
        self.ps = offline.ScriptTests()
        self.addCleanup(self.ps.doCleanups)
        self.ps.setUp()

    def test_multi_account_switch_is_bound_to_the_matching_process(self):
        target, other = self.ps.root / "target", self.ps.root / "other"
        tid = "cccccccc-aaaa-bbbb-cccc-dddddddddddd"
        params = ["-SwitchThread", tid, "-ExpectNameEsc", "target"]
        with (
            patch.object(ac, "PROFILE", Mock(kind="main", web_dir=target)),
            patch.object(ac, "running_instances", return_value={11: other, 17: target}) as running,
            patch.object(ac.subprocess, "run", return_value=Mock(returncode=0, stdout="OPENING-THREAD doc=\n")) as run,
        ):
            self.assertEqual(ac.run_ui(params)[0], "OPENING-THREAD")
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("-BrowserProcessId") + 1], "17")
            self.assertIn("-SidebarOnly", cmd)
            self.assertIn("-SwitchThread", cmd)
            self.assertEqual(cmd[cmd.index("-SwitchThread") + 1], tid)
            self.assertNotIn("-ActivateVisible", cmd)
            running.return_value = {11: other, 17: target, 18: target}
            self.assertEqual(ac.run_ui(params)[0], "AMBIGUOUS")
            running.return_value = {11: other}
            self.assertEqual(ac.run_ui(params)[0], "NO-WINDOW")
            run.assert_called_once()

    def test_recheck_browser_and_handshake_before_running_powershell(self):
        target = self.ps.root / "target"
        with (
            patch.object(ac, "PROFILE", Mock(kind="main", web_dir=target)),
            patch.object(ac, "running_instances", return_value={17: target}),
            patch.object(ac.cdp_compact, "discover"),
            patch.object(ac, "handshake_key", return_value="old") as key,
            patch.object(ac.subprocess, "run") as run,
        ):
            self.assertEqual(ac.run_ui([], plain=("old", 18))[0], "SESSION-CHANGED")
            key.return_value = "new"
            self.assertEqual(ac.run_ui([], plain=("old", 17))[0], "SESSION-CHANGED")
            run.assert_not_called()

    def exercise_sidebar(self, cases):
        section = self.ps.section
        fixture = section("param(", "Add-Type -TypeDefinition") + r"""
Add-Type -TypeDefinition @'
public static class CacInput {
  public static bool Ready=true;
  public static long Tick=123;
  public static long InputTick() { return Tick; }
  public static bool Idle(int ms) { return Ready; }
}
'@
""" + section("$sendNames =", "function Find-Controls") + section(
            "function Test-SwitchOptions", "function Open-ThreadLink") + section(
            "function Get-SidebarSection", "function Start-Compact") + r"""
$control = [System.Windows.Automation.ControlType]
$expect = [regex]::Unescape($ExpectNameEsc)
$script:doc = @{Current=@{Name='other';ProcessId=17;IsOffscreen=$false}}
$script:editor = @{Current=@{ClassName='ProseMirror';IsOffscreen=$false}}
$script:send = @{Current=@{Name='Send';ClassName='bg-composer-primary';IsEnabled=$false;IsOffscreen=$false}}
$script:draft = $script:denied = $script:race = ''
$script:invokes = $script:launches = 0
function Open-ThreadLink { $script:launches++; throw 'unexpected URI' }
function Start-Process { $script:launches++; throw 'unexpected launch' }
function Test-Rollout { return $script:denied }
function Get-ComposerText { return $script:draft }
function Find-Controls($source,$type) {
  if ($type -eq $control::Edit) { return $script:editor }
  if ($type -ne $control::Button) { throw 'unexpected control' }
  return @($script:send) + $script:rows
}
$script:pattern = [pscustomobject]@{}
Add-Member -InputObject $script:pattern -MemberType ScriptMethod -Name Invoke -Value {
  $script:invokes++
  if ($script:race -eq 'disconnected') { throw 'lost after invocation' }
}
function New-Row {
  $row = [pscustomobject]@{Current=@{Name=$expect;ClassName='row sidebar-item selected';IsEnabled=$true;
    IsOffscreen=$false;ProcessId=17}}
  Add-Member -InputObject $row -MemberType ScriptMethod -Name TryGetCurrentPattern -Value {
    param($kind,$result)
    if ($kind -ne [System.Windows.Automation.InvokePattern]::Pattern) { throw 'unexpected pattern' }
    switch ($script:race) {
      'unsupported' { return $false }
      'input' { [CacInput]::Tick++ }
      'changed' { $script:denied='SESSION-CHANGED' }
      'draft' { $script:draft='user edit' }
      'navigated' { $script:doc.Current.Name='another conversation' }
      'renamed' { $this.Current.Name='different title' }
      'disabled' { $this.Current.IsEnabled=$false }
    }
    $result.Value = $script:pattern
    return $true
  }
  return $row
}
function Check-Blocked($case, $code='', $pages=@($script:doc)) {
  $result = Request-ThreadSwitch $null $pages
  if ($script:invokes -or $script:launches -or -not $result -or $result -eq 'OPENING-THREAD' -or
      ($code -and $code -ne $result)) { throw ("$case returned '$result'") }
}
$script:rows = @((New-Row))
""" + cases + r"""
if ($script:launches) { throw 'global navigation' }
Write-Output 'PASS'
"""
        self.assertNotIn("DllImport", fixture)
        self.assertNotIn("RootElement", fixture)
        tid = "cccccccc-aaaa-bbbb-cccc-dddddddddddd"
        args = ["-SidebarOnly", "-BrowserProcessId", "17", "-SwitchThread", tid, "-ExpectNameEsc", r"\u4f1a\u8bdd Test",
                "-Rollout", f"rollout-{tid}.jsonl", "-ExpectedSize", "100", "-ExpectedWriteTime", "200",
                "-StopFile", str(self.ps.root / "cancel")]
        self.assertEqual(self.ps.run_script(fixture, args), "PASS")

    def test_only_one_enabled_sidebar_button_in_one_document_can_be_invoked(self):
        self.exercise_sidebar(r"""
foreach ($BrowserProcessId in @(0,-1)) { Check-Blocked 'invalid pid' 'ID-MISMATCH' }
$BrowserProcessId=17
$requested=$SwitchThread
foreach ($SwitchThread in @('', 'bad', 'ffffffff-aaaa-bbbb-cccc-dddddddddddd')) {
  Check-Blocked 'invalid or mismatched thread' 'ID-MISMATCH'
}
$SwitchThread=$requested
Check-Blocked 'no document' 'NOT-ON-SCREEN' @()
Check-Blocked 'multiple documents' 'NOT-ON-SCREEN' @($script:doc,$script:doc)
$script:doc.Current.IsOffscreen=$true
Check-Blocked 'hidden document' 'MINIMIZED'
$script:doc.Current.IsOffscreen=$false
$script:rows=@()
Check-Blocked 'absent' 'NOT-ON-SCREEN'
$script:rows=@((New-Row),(New-Row))
Check-Blocked 'ambiguous' 'AMBIGUOUS'
$row=New-Row
$script:rows=@($row)
foreach ($name in @($expect.ToLowerInvariant(), ($expect + ' extra'), 'Test')) {
  $row.Current.Name=$name
  Check-Blocked 'title mismatch' 'NOT-ON-SCREEN'
}
$row.Current.Name=$expect
foreach ($class in @('row','other-sidebar-item','sidebar-item-menu')) {
  $row.Current.ClassName=$class
  Check-Blocked 'wrong class' 'NOT-ON-SCREEN'
}
$row.Current.ClassName='sidebar-item'
$row.Current.IsEnabled=$false
Check-Blocked 'disabled' 'NOT-ON-SCREEN'
$row.Current.IsEnabled=$true
$script:race='unsupported'
Check-Blocked 'no InvokePattern' 'SWITCH-UNAVAILABLE'
$script:race=''
$row.Current.IsOffscreen=$true
if ((Request-ThreadSwitch $null @($script:doc)) -ne 'OPENING-THREAD' -or $script:invokes -ne 1) {
  throw 'expected exactly one sidebar invocation'
}
""")

    def test_same_unique_chat_in_project_and_recent_list(self):
        self.exercise_sidebar(r"""
$walker = [pscustomobject]@{}
Add-Member -InputObject $walker -MemberType ScriptMethod -Name GetParent -Value { param($node) return $node.Parent }
$nav = @{Current=@{ClassName='Navigation sidebar-foreground'}}
$group = @{Current=@{ControlType=$control::ListItem};Parent=$nav}
$recent=New-Row
$project=New-Row
Add-Member -InputObject $recent -MemberType NoteProperty -Name Parent -Value $group
Add-Member -InputObject $project -MemberType NoteProperty -Name Parent -Value $group
$script:rows=@($project,$recent)
Check-Blocked 'two recent titles' 'AMBIGUOUS'
$project.Parent=@{Current=@{ControlType=$control::ListItem};Parent=$group}
$project.Current.IsEnabled=$false
foreach ($reverse in @($false,$true)) {
  if ($reverse) { $script:rows=@($recent,$project) }
  if ((Request-ThreadSwitch $null @($script:doc)) -ne 'OPENING-THREAD' -or $script:invokes -ne 1) {
    throw 'should navigate via the one recent chat entry'
  }
  $script:invokes=0
}
""")

    def test_draft_input_and_rollout_guards_are_rechecked_before_invocation(self):
        self.exercise_sidebar(r"""
$script:draft='draft'
Check-Blocked 'existing draft' 'SWITCH-DRAFT'
$script:draft=''
$script:send.Current.IsEnabled=$true
Check-Blocked 'attachment' 'SWITCH-DRAFT'
$script:send.Current.IsEnabled=$false
[CacInput]::Ready=$false
Check-Blocked 'user input' 'USER-ACTIVE'
[CacInput]::Ready=$true
foreach ($script:denied in @('SESSION-CHANGED','STOP-REQUESTED')) { Check-Blocked 'rollout' $script:denied }
$script:denied=''
$script:race='input'
Check-Blocked 'late input' 'USER-ACTIVE'
$script:race='changed'
Check-Blocked 'late change' 'SESSION-CHANGED'
$script:denied=''
$script:race='draft'
Check-Blocked 'late draft' 'SWITCH-DRAFT'
$script:draft=''
foreach ($script:race in @('navigated','renamed','disabled')) {
  Check-Blocked $script:race 'SESSION-CHANGED'
  $script:rows=@((New-Row))
}
$script:race='disconnected'
$result=Request-ThreadSwitch $null @($script:doc)
if ($script:invokes -ne 1 -or $result -eq 'OPENING-THREAD') { throw 'uncertain delivery' }
""")


if __name__ == "__main__":
    unittest.main()
