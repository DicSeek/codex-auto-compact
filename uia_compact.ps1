param(
  [ValidatePattern('^(?:[0-9]{1,6},){3}[0-9]{1,6}$')][string]$Checkpoint = '',
  [string]$ExpectNameEsc = '',
  [string]$Rollout = '',
  [long]$ExpectedSize = -1,
  [long]$ExpectedWriteTime = -1,
  [string]$StopFile = '',
  [int]$BrowserProcessId = 0,
  [string]$SwitchThread = '',
  [switch]$SidebarOnly,
  [ValidateSet('Compact','Stop','Resume','ResumeGoal')][string]$Action = 'Compact',
  [switch]$DryRun,
  [switch]$ListTitles,
  [switch]$ProbeSet,
  [switch]$AllowMouseMove,
  [switch]$ActivateVisible,
  [switch]$AllowKeys
)
# Windows PowerShell 5.1 reads unmarked files as ANSI. Keep source and output ASCII.
# Compact only selects a slash-menu item. Resume sends one fixed instruction, never a draft.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName WindowsBase
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class CacInput {
  [StructLayout(LayoutKind.Sequential)]
  struct KEYBDINPUT { public ushort vk, scan; public uint flags, time; public IntPtr extra; }
  [StructLayout(LayoutKind.Sequential)]
  struct MOUSEINPUT { public int x, y; public uint data, flags, time; public IntPtr extra; }
  // SendInput requires the full union even when typing only keyboard events.
  [StructLayout(LayoutKind.Explicit)]
  struct InputUnion {
    [FieldOffset(0)] public KEYBDINPUT key;
    [FieldOffset(0)] public MOUSEINPUT mouse;
  }
  [StructLayout(LayoutKind.Sequential)]
  struct INPUT { public uint type; public InputUnion value; }
  [DllImport("user32.dll", SetLastError=true)]
  static extern uint SendInput(uint count, INPUT[] inputs, int size);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
  [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
  // UI Automation reports physical coordinates. Use the same units for virtual-screen metrics.
  public static IntPtr UsePhysicalPixels() {
    try {
      IntPtr old = SetThreadDpiAwarenessContext(new IntPtr(-4));
      return old != IntPtr.Zero ? old : SetThreadDpiAwarenessContext(new IntPtr(-3));
    } catch (EntryPointNotFoundException) { return IntPtr.Zero; }
  }
  public static void RestoreDpi(IntPtr old) {
    if (old != IntPtr.Zero) SetThreadDpiAwarenessContext(old);
  }
  [DllImport("user32.dll")] static extern int GetSystemMetrics(int index);
  [StructLayout(LayoutKind.Sequential)]
  struct LastInput { public uint size, tick; }
  [StructLayout(LayoutKind.Sequential)]
  struct Point { public int x, y; }
  [StructLayout(LayoutKind.Sequential)]
  struct MovePoint { public int x, y; public uint tick; public UIntPtr extra; }
  [DllImport("user32.dll")] static extern int GetMouseMovePointsEx(uint size, ref MovePoint current,
    [Out] MovePoint[] history, int count, uint mode);
  [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
  [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr window, uint flag);
  [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr window, ref Point point);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr window,
    uint message, UIntPtr wParam, IntPtr lParam, uint flags, uint timeout, out UIntPtr result);
  [DllImport("user32.dll")] static extern bool GetLastInputInfo(ref LastInput info);
  [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
  [DllImport("user32.dll")] static extern bool GetCursorPos(out Point point);
  public static bool AllowMouseMove;
  public static bool Moving { get; private set; }
  static long lastAction = -1L;
  static long lastSample = -1L;
  static long RawTick() {
    LastInput info = new LastInput();
    info.size = (uint)Marshal.SizeOf(typeof(LastInput));
    return GetLastInputInfo(ref info) ? (long)info.tick : -1L;
  }
  // Check whether the last input really was movement. Never treat an arbitrary new tick as motion.
  // No keyboard hook, button history or input contents are collected.
  static bool IsPointerMovement(long tick) {
    Point p;
    if (!GetCursorPos(out p)) return false;
    MovePoint current = new MovePoint();
    current.x = p.x & 0xffff; current.y = p.y & 0xffff;
    MovePoint[] recent = new MovePoint[8];
    int count = GetMouseMovePointsEx((uint)Marshal.SizeOf(typeof(MovePoint)), ref current, recent, recent.Length, 1);
    for (int i=0; i+1<count; ++i) {
      if (recent[i].tick == tick)
        return recent[i].x != recent[i+1].x || recent[i].y != recent[i+1].y;
    }
    return false;
  }
  public static long InputTick() {
    long tick = RawTick();
    if (!AllowMouseMove || tick < 0) return tick;
    if (!KeysReleased()) { lastAction = lastSample = tick; return -1L; }
    if (tick == lastSample) return lastAction;
    // A fast mouse can move between the clock and history reads. Re-sample before deciding.
    int consecutive = 0;
    for (int i=0; i<16; i++) {
      bool moved = IsPointerMovement(tick);
      long after = RawTick();
      if (after < 0) return -1L;
      if (!KeysReleased()) { lastAction = lastSample = after; return -1L; }
      if (after != tick) {
        consecutive = moved ? consecutive + 1 : 0;
        // Only cache a verified sample. The later tick may still be a key or a click.
        if (consecutive >= 3) {
          Moving = true;
          lastSample = tick;
          if (lastAction < 0) lastAction = 0;
          return lastAction;
        }
        tick = after;
        continue;
      }
      lastSample = tick;
      if (moved) {
        if (unchecked((uint)Environment.TickCount - (uint)tick) < 3000) Moving = true;
        if (lastAction < 0) lastAction = 0;
      } else { lastAction = tick; Moving = false; motionChecked = false; }
      return lastAction;
    }
    return -1L;
  }
  public static long AfterInput(long previous) {
    // Some systems update LastInput after SendInput returns. Wait only for that first change.
    long current = InputTick();
    for (int i=0; current == previous && i<20; ++i) {
      System.Threading.Thread.Sleep(2);
      current = InputTick();
    }
    return current;
  }
  static bool KeysReleased() {
    // Mouse buttons, shift/ctrl/alt and Windows keys can change the outcome of a click.
    foreach (int key in new int[] {1,2,4,5,6,16,17,18,91,92}) {
      if (GetAsyncKeyState(key) < 0) return false;
    }
    return true;
  }
  public static bool Idle(uint milliseconds) {
    long tick = InputTick();
    if (tick < 0 || !KeysReleased()) return false;
    // A known recent action must block this pass even if there is motion during observation.
    if (unchecked((uint)Environment.TickCount - (uint)tick) < milliseconds) return false;
    if (AllowMouseMove && Moving && !motionChecked) {
      // An earlier click may be hidden by a newer movement. Observe a full quiet interval once.
      uint start = (uint)Environment.TickCount;
      while (unchecked((uint)Environment.TickCount - start) < milliseconds) {
        System.Threading.Thread.Sleep(12);
        if (InputTick() != tick || !KeysReleased()) return false;
      }
      motionChecked = true;
    }
    return unchecked((uint)Environment.TickCount - (uint)tick) >= milliseconds && KeysReleased();
  }
  static bool motionChecked;
  static bool Send(IntPtr window, INPUT[] inputs) {
    return KeysReleased() && GetForegroundWindow() == window &&
      SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT))) == inputs.Length;
  }
  public static bool TypeCommand(IntPtr window) {
    return TypeText(window, "/compact");
  }
  public static bool TypeText(IntPtr window, string text) {
    INPUT[] inputs = new INPUT[2 * text.Length];
    for (int i=0; i<inputs.Length; ++i) {
      inputs[i].type = 1;
      inputs[i].value.key.scan = text[i / 2];
      inputs[i].value.key.flags = (i % 2 == 0) ? 4u : 6u;
    }
    return Send(window, inputs);
  }
  public static bool Click(IntPtr window, int x, int y) {
    if (AllowMouseMove) {
      long tick = InputTick();
      if (tick < 0 || unchecked((uint)Environment.TickCount - (uint)tick) < 250) return false;
      if (Moving) return ClickInWindow(window, x, y);
    }
    int left=GetSystemMetrics(76), top=GetSystemMetrics(77);
    int width=GetSystemMetrics(78), height=GetSystemMetrics(79);
    if (x<left || y<top || x>=left+width || y>=top+height || width<=1 || height<=1) return false;
    Point previous;
    if (!GetCursorPos(out previous)) return false;
    INPUT[] inputs = new INPUT[4];
    inputs[0].value.mouse.x = (int)Math.Round((x-left)*65535.0/(width-1));
    inputs[0].value.mouse.y = (int)Math.Round((y-top)*65535.0/(height-1));
    inputs[0].value.mouse.flags = 0xC001; // absolute movement on virtual desktop
    inputs[1].value.mouse.flags = 2;
    inputs[2].value.mouse.flags = 4;
    inputs[3].value.mouse.x = (int)Math.Round((previous.x-left)*65535.0/(width-1));
    inputs[3].value.mouse.y = (int)Math.Round((previous.y-top)*65535.0/(height-1));
    inputs[3].value.mouse.flags = 0xC001;
    return Send(window, inputs);
  }
  // For a moving pointer, address the already hit-tested popup in the foreground window directly.
  // Never reposition the user's pointer, never send a second click after an uncertain result.
  static bool ClickInWindow(IntPtr window, int x, int y) {
    Point p = new Point { x=x, y=y };
    IntPtr child = WindowFromPoint(p);
    if (child == IntPtr.Zero || GetAncestor(child, 2) != window || !ScreenToClient(child, ref p) ||
        p.x < 0 || p.y < 0 || p.x > 32767 || p.y > 32767) return false;
    IntPtr pos = new IntPtr(p.x | (p.y << 16));
    UIntPtr result;
    if (!KeysReleased() || GetForegroundWindow() != window) return false;
    bool down = SendMessageTimeout(child, 0x0201, (UIntPtr)1, pos, 0x22, 400, out result) != IntPtr.Zero;
    bool up = SendMessageTimeout(child, 0x0202, UIntPtr.Zero, pos, 0x22, 400, out result) != IntPtr.Zero;
    return down && up;
  }
}
'@

$script:docName = ''
$script:ownInputTick = $null
$script:resumeText = [regex]::Unescape('\u8bf7\u4ece\u521a\u624d\u4e2d\u65ad\u7684\u4f4d\u7f6e\u7ee7\u7eed\u5b8c\u6210\u539f\u4efb\u52a1\u3002\u5148\u5b9e\u9645\u8bfb\u53d6\u5de5\u4f5c\u76ee\u5f55\uff0c\u6838\u5bf9\u8fdb\u5ea6\u548c\u4ecd\u5728\u8fd0\u884c\u7684\u64cd\u4f5c\uff0c\u907f\u514d\u91cd\u590d\u6267\u884c\u3002\u5982\u679c\u8bbf\u95ee\u5931\u8d25\uff0c\u8bf7\u62a5\u544a\u5177\u4f53\u64cd\u4f5c\u548c\u9519\u8bef\uff0c\u533a\u5206\u672c\u5730\u5de5\u4f5c\u533a\u4e0e\u90e8\u7f72\u73af\u5883\u3002\u5982\u539f\u4efb\u52a1\u5df2\u5b8c\u6210\u6216\u5df2\u53d6\u6d88\uff0c\u8bf7\u4e0d\u8981\u91cd\u65b0\u6267\u884c\u3002')
if ($Checkpoint) {
  $script:resumeText += " " + [regex]::Unescape('\u63a5\u7eed\u68c0\u67e5\u70b9\uff08\u7528\u6237\u8f93\u5165\u3001\u5df2\u5b8c\u6210\u8ba1\u5212\u9879\u3001\u5f85\u529e\u8ba1\u5212\u9879\u3001\u5df2\u8fd4\u56de\u6210\u529f\u7684\u5de5\u5177\u8c03\u7528\uff09=') + $Checkpoint + [regex]::Unescape('\u3002\u8bf7\u9010\u9879\u6838\u5bf9\u539f\u59cb\u8981\u6c42\u548c\u8ba1\u5212\uff0c\u5148\u9a8c\u8bc1\u5df2\u6709\u7ed3\u679c\uff0c\u518d\u6267\u884c\u7f3a\u9879\u3002\u63d0\u4f9b\u9a8c\u8bc1\u7ed3\u679c\uff0c\u660e\u786e\u4ecd\u672a\u5b8c\u6210\u6216\u65e0\u6cd5\u6838\u5b9e\u7684\u90e8\u5206\u3002')
}
function Write-Result([string]$Code) {
  $sb = New-Object System.Text.StringBuilder
  foreach ($c in $script:docName.ToCharArray()) {
    $n = [int]$c
    if ($n -ge 32 -and $n -lt 127 -and $n -ne 34 -and $n -ne 92) {
      [void]$sb.Append($c)
    } else {
      [void]$sb.Append(('\u{0:x4}' -f $n))
    }
  }
  Write-Output ($Code + ' doc=' + $sb.ToString())
}

$element = [System.Windows.Automation.AutomationElement]
$control = [System.Windows.Automation.ControlType]
$scope = [System.Windows.Automation.TreeScope]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$sendNames = @('Send', 'Send message', [regex]::Unescape('\u53d1\u9001'), [regex]::Unescape('\u53d1\u9001\u6d88\u606f'))
$stopNames = @('Stop', 'Stop generating', 'Stop response', 'Stop turn', [regex]::Unescape('\u505c\u6b62'),
  [regex]::Unescape('\u505c\u6b62\u751f\u6210'), [regex]::Unescape('\u505c\u6b62\u56de\u590d'), [regex]::Unescape('\u505c\u6b62\u54cd\u5e94'))

function Test-ComposerEditor($Info) {
  return ($Info.ClassName -match '(?:^|\s)ProseMirror(?:\s|$)' -or
          $Info.AutomationId -cin @('prompt-textarea','composer-input'))
}

function Test-ComposerAction($Info) {
  # A stable automation ID may replace CSS tokens. The action label is still mandatory.
  return ($Info.ClassName -match '(?:^|\s)(?:size-token-button-composer|bg-composer-primary)(?:\s|$)' -or
          $Info.AutomationId -cin @('send-button','stop-button','composer-submit-button'))
}

function Test-SendLabel([string]$Name) {
  $label = $Name.Trim() -replace '\s*[\(\uff08](?:Ctrl\+)?(?:Enter|Return|\u56de\u8f66|\u21b5)[\)\uff09]$', ''
  return ($label.Trim() -in $sendNames -or $label -match '^(?:Send (?:now|follow-up|prompt)|\u7acb\u5373\u53d1\u9001|\u53d1\u9001\u540e\u7eed\u6d88\u606f|\u53d1\u9001\u63d0\u793a)$')
}

function Test-IdleAlternative($Info) {
  # The empty editor may expose a voice/continue control instead of a send button.
  # Such controls must NEVER be clicked. Resume requires a positively identified send label later.
  if ($Info.ClassName -notmatch '(?:^|\s)size-token-button-composer(?:\s|$)') { return $false }
  if (-not $Info.IsEnabled -and $Info.ClassName -match '(?:^|\s)bg-composer-primary(?:\s|$)') { return $true }
  return ($Info.Name -match '^(?:Continue|Resume|Continue generating|Resume task|Dictate|Start dictation|Voice mode|Start voice mode|Use voice|\u7ee7\u7eed(?:\u751f\u6210|\u4efb\u52a1)?|\u6062\u590d\u4efb\u52a1|(?:\u5f00\u59cb)?\u542c\u5199|(?:\u5f00\u59cb|\u4f7f\u7528)?\u8bed\u97f3(?:\u6a21\u5f0f|\u8f93\u5165)?)$')
}

function Find-Controls($Parent, $Type) {
  $filter = New-Object System.Windows.Automation.PropertyCondition($element::ControlTypeProperty, $Type)
  $Parent.FindAll($scope::Descendants, $filter)
}

function Get-ComposerText($Editor) {
  $pattern = $Editor.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
  # Remove at most ONE synthetic paragraph ending. Preserve user-entered blank lines.
  return ([string]$pattern.Current.Value) -replace '(?:\r\n|\n|\r)\z', ''
}

function Set-ComposerText($Editor, [string]$Text) {
  $Editor.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($Text)
}

function Test-Rollout {
  if ($StopFile -and [IO.File]::Exists($StopFile)) { return 'STOP-REQUESTED' }
  if ($Rollout -and $ExpectedSize -ge 0) {
    $file = New-Object IO.FileInfo($Rollout)
    if (-not $file.Exists -or $file.Length -ne $ExpectedSize) { return 'SESSION-CHANGED' }
    if ($ExpectedWriteTime -ge 0 -and $file.LastWriteTimeUtc.ToFileTimeUtc() -ne $ExpectedWriteTime) { return 'SESSION-CHANGED' }
  }
  return ''
}

function Test-Session {
  $reason = Test-Rollout
  if ($reason) { return $reason }
  if ($win.Current.IsOffscreen -or [CacInput]::IsIconic($hwnd)) { return 'MINIMIZED' }
  if (-not [string]::Equals($doc.Current.Name, $script:docName, [StringComparison]::Ordinal)) { return 'SESSION-CHANGED' }
  if ($composer.Current.IsOffscreen -or -not $composer.Current.IsEnabled) { return 'NO-COMPOSER' }
  if ($send.Current.IsOffscreen) { return 'NO-SEND-BUTTON' }
  if (($send.Current.AutomationId -ceq 'stop-button' -and (Test-SendLabel $send.Current.Name)) -or
      ($send.Current.AutomationId -ceq 'send-button' -and $send.Current.Name -in $stopNames)) { return 'SEND-UNKNOWN' }
  if ($Action -eq 'Stop') {
    if (Test-SendLabel $send.Current.Name) { return 'TURN-NOT-RUNNING' }
    if ($send.Current.Name -notin $stopNames -or -not $send.Current.IsEnabled) { return 'NO-STOP-BUTTON' }
    return ''
  }
  if ($send.Current.Name -in $stopNames) { return 'TURN-RUNNING' }
  if (-not (Test-SendLabel $send.Current.Name) -and -not (Test-IdleAlternative $send.Current)) { return 'SEND-UNKNOWN' }
  return ''
}

function Test-EmptyComposer {
  $reason = Test-Session
  if ($reason) { return $reason }
  if ((Get-ComposerText $composer) -cne '') { return 'COMPOSER-BUSY' }
  if ($Action -ne 'Stop' -and $send.Current.IsEnabled -and -not (Test-IdleAlternative $send.Current)) { return 'COMPOSER-BUSY' }
  return ''
}

function Clear-OwnCommand {
  # If the user navigated or added their own text, leave the draft alone.
  if (-not [string]::Equals($doc.Current.Name, $script:docName, [StringComparison]::Ordinal)) { return 'SESSION-CHANGED' }
  $text = Get-ComposerText $composer
  if ($text -eq '') { return '' }
  $expected = if ($Action -eq 'Resume') { $script:resumeText } else { '/compact' }
  if (-not [string]::Equals($text, $expected, [StringComparison]::Ordinal)) { return 'COMPOSER-BUSY' }
  if ($null -ne $script:ownInputTick -and [CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
  Set-ComposerText $composer ''
  Start-Sleep -Milliseconds 160
  if ((Get-ComposerText $composer) -ne '') { return 'CLEAR-FAILED' }
  return ''
}

function Test-CompactItem([string]$Name) {
  # Match the command label or label + description, never a sentence mentioning it.
  $label = '(?:/?compact|\u538b\u7f29(?:\u4e0a\u4e0b\u6587)?)'
  $english = '(?:Compact\b|Summarize\b|/compact\b|(?:this |the |current )?(?:chat|conversation|context)\b)'
  $chinese = '(?:\u538b\u7f29|\u603b\u7ed3|\u5c06\u5f53\u524d|\u5728\u6b64|(?:\u5f53\u524d|\u6b64)(?:\u5bf9\u8bdd|\u4f1a\u8bdd|\u804a\u5929|\u4e0a\u4e0b\u6587))'
  return ($Name.Trim() -match ('^' + $label + '(?:$|\s*' + $chinese + '|\s+' + $english + '|Compact this chat\b)'))
}

function Find-CompactRow {
  $cr = $composer.Current.BoundingRectangle
  $row = $null
  # Search inside the command popup only. A long transcript can contain thousands of text nodes.
  $types = @($control::List, $control::Menu, $control::Group)
  $conditions = foreach ($type in $types) {
    New-Object System.Windows.Automation.PropertyCondition($element::ControlTypeProperty, $type)
  }
  $filter = [System.Windows.Automation.OrCondition]::new([System.Windows.Automation.Condition[]]$conditions)
  foreach ($menu in $doc.FindAll($scope::Descendants, $filter)) {
    $info = $menu.Current
    if ($info.Name -notmatch '^(Slash commands?|\u659c\u6760\u547d\u4ee4)$' -and
        $info.ClassName -notmatch 'suggestion[-_]?menu|slash[-_]?command') { continue }
    if ($info.IsOffscreen) { continue }
    foreach ($item in $menu.FindAll($scope::Descendants, [System.Windows.Automation.Condition]::TrueCondition)) {
      $c = $item.Current
      if ($c.ControlType -notin @($control::ListItem, $control::MenuItem, $control::Button)) { continue }
      if ($c.IsOffscreen -or -not $c.IsEnabled -or -not (Test-CompactItem $c.Name)) { continue }
      $r = $c.BoundingRectangle
      if ($r.Width -le 0 -or $r.Height -le 0 -or $r.Top -lt ($cr.Top - 900) -or
          $r.Bottom -gt ($cr.Bottom + 60) -or $r.Left -ge $cr.Right -or $r.Right -le $cr.Left) { continue }
      if ($null -ne $row -and -not $element::Equals($row, $item)) { return $null }
      $row = $item
    }
  }
  return $row
}

function Invoke-CompactRow($Row) {
  $reason = Test-Session
  if ($reason) { return $reason }
  if ((Get-ComposerText $composer) -cne '/compact') { return 'COMPOSER-BUSY' }
  if ($Row.Current.IsOffscreen -or -not $Row.Current.IsEnabled -or -not (Test-CompactItem $Row.Current.Name)) { return 'NO-MENU' }
  # InvokePattern dismisses this Chromium popup without running its pointer handler.
  $rect = $Row.Current.BoundingRectangle
  $point = [System.Windows.Point]::new($rect.Left + $rect.Width/2, $rect.Top + $rect.Height/2)
  $hit = $element::FromPoint($point)
  while ($null -ne $hit -and -not $element::Equals($hit, $Row)) {
    $hit = $walker.GetParent($hit)
  }
  if ($null -eq $hit) { return 'NO-FOCUS' }
  $reason = Test-Session
  if ($reason) { return $reason }
  if ((Get-ComposerText $composer) -cne '/compact') { return 'COMPOSER-BUSY' }
  # The slash popup can take keyboard focus. The hit-tested command is the only allowed alternative.
  if (-not $composer.Current.HasKeyboardFocus -and -not $Row.Current.HasKeyboardFocus) { return 'NO-FOCUS' }
  if ($Row.Current.BoundingRectangle -ne $rect -or -not (Test-CompactItem $Row.Current.Name)) { return 'NO-MENU' }
  if (-not [CacInput]::Idle(250) -or [CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
  if ($StopFile -and [IO.File]::Exists($StopFile)) { return 'STOP-REQUESTED' }
  $script:clickAttempted = $true
  if (-not [CacInput]::Click($hwnd, $point.X, $point.Y)) { return 'ACTION-UNCERTAIN' }
  $script:ownInputTick = [CacInput]::AfterInput($script:ownInputTick)
  return 'SELECTED-KEYS'
}

function Invoke-CommandMenu {
  if (-not $ProbeSet) {
    if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
    $composer.SetFocus()
    Start-Sleep -Milliseconds 150
    for ($i=0; $i -lt 8 -and -not $composer.Current.HasKeyboardFocus; $i++) {
      if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
      Start-Sleep -Milliseconds 75
    }
    if (-not $composer.Current.HasKeyboardFocus) { return 'NO-FOCUS' }
  }
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  $previousTick = [CacInput]::InputTick()
  if (-not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  if ($previousTick -lt 0 -or [CacInput]::InputTick() -ne $previousTick) { return 'USER-ACTIVE' }
  if (-not $ProbeSet) {
    if (-not $composer.Current.HasKeyboardFocus) { return 'NO-FOCUS' }
    if (-not [CacInput]::TypeCommand($hwnd)) { return 'TYPE-FAILED' }
  } else {
    try { Set-ComposerText $composer '/compact' } catch { return 'SET-FAILED' }
  }
  $script:ownsCommand = $true
  $script:ownInputTick = [CacInput]::AfterInput($previousTick)
  if ($script:ownInputTick -lt 0) { $script:ownsCommand = $false; return 'USER-ACTIVE' }
  Start-Sleep -Milliseconds 350
  if ((Get-ComposerText $composer) -cne '/compact') { return 'SET-FAILED' }
  # Slow desktops may take more than one animation frame to populate the popup.
  $until = [DateTime]::UtcNow.AddSeconds(2)
  do {
    $reason = Test-Session
    if ($reason) { return $reason }
    if ([CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
    $row = Find-CompactRow
    if ($null -ne $row) { break }
    Start-Sleep -Milliseconds 160
  } while ([DateTime]::UtcNow -lt $until)
  if ($ProbeSet) {
    if ($null -ne $row) { return 'PROBE-MENU-FOUND' }
    return 'PROBE-NO-MENU'
  }
  if ($null -eq $row) { return 'NO-MENU' }
  $code = Invoke-CompactRow $row
  if ($code -eq 'NO-FOCUS' -or $code -eq 'NO-MENU') {
    # Re-acquire the menu after its opening animation, without retyping the command.
    Start-Sleep -Milliseconds 300
    if ([CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
    $row = Find-CompactRow
    if ($null -ne $row) { $code = Invoke-CompactRow $row }
  }
  if ($code -like 'SELECTED*') {
    # A slow renderer may still expose /compact well after the click. Poll without re-clicking.
    # After any sign of progress the only authority is the next scan of the rollout.
    for ($i=0; $i -lt 20; $i++) {
      Start-Sleep -Milliseconds 150
      if ((Get-ComposerText $composer) -cne '/compact') {
        $script:ownsCommand = $false
        return $code
      }
      if ([CacInput]::InputTick() -ne $script:ownInputTick -or [CacInput]::GetForegroundWindow() -ne $hwnd) {
        $script:ownsCommand = $false
        return 'ACTION-UNCERTAIN'
      }
      $reason = Test-Session
      if ($reason -in @('TURN-RUNNING','SESSION-CHANGED')) {
        $script:ownsCommand = $false
        return $code
      }
      if ($reason) { return 'ACTION-UNCERTAIN' }
    }
    # Only a still-open, uniquely identified command with unchanged text can be retried.
    if ($null -ne (Find-CompactRow) -and -not (Test-Session) -and
        [CacInput]::InputTick() -eq $script:ownInputTick -and (Get-ComposerText $composer) -ceq '/compact') {
      return 'ROW-STILL-OPEN'
    }
    return 'ROW-NO-EFFECT'
  }
  return $code
}

function Invoke-GoalResume {
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  $targets = @(Find-Controls $doc $control::Button | Where-Object {
    -not $_.Current.IsOffscreen -and $_.Current.IsEnabled -and
    $_.Current.Name -match '^(Resume goal|\u6062\u590d\u76ee\u6807)$'
  })
  if (!$targets.Count) { return 'NO-GOAL-BUTTON' }
  if ($targets.Count -ne 1) { return 'AMBIGUOUS' }
  $button = $targets[0]
  $invoke = $null
  if (-not $button.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) {
    return 'NO-GOAL-BUTTON'
  }
  if (-not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  if ($button.Current.IsOffscreen -or -not $button.Current.IsEnabled -or
      $button.Current.Name -notmatch '^(Resume goal|\u6062\u590d\u76ee\u6807)$') { return 'NO-GOAL-BUTTON' }
  $script:clickAttempted = $true
  try { $invoke.Invoke() } catch { return 'ACTION-UNCERTAIN' }
  return 'RESUME-REQUESTED'
}

function Invoke-ComposerButton {
  if ($Action -notin @('Stop','Resume')) { return 'SCRIPT-ERROR' }
  if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
  $reason = Test-Session
  if ($reason) { return $reason }
  $rect = $send.Current.BoundingRectangle
  if ($rect.Width -le 0 -or $rect.Height -le 0) { return 'NO-SEND-BUTTON' }
  $point = [System.Windows.Point]::new($rect.Left + $rect.Width/2, $rect.Top + $rect.Height/2)
  $hit = $element::FromPoint($point)
  while ($null -ne $hit -and -not $element::Equals($hit, $send)) {
    $hit = $walker.GetParent($hit)
  }
  if ($null -eq $hit) { return 'NO-FOCUS' }
  $reason = Test-Session
  if ($reason) { return $reason }
  if ($send.Current.BoundingRectangle -ne $rect -or -not $send.Current.IsEnabled) { return 'SEND-UNKNOWN' }
  $draft = Get-ComposerText $composer
  if ($Action -eq 'Stop') {
    if ($send.Current.Name -notin $stopNames) { return 'NO-STOP-BUTTON' }
    if ($draft -cne '') { return 'COMPOSER-BUSY' }
    if (-not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  } else {
    if (-not (Test-SendLabel $send.Current.Name) -or -not $composer.Current.HasKeyboardFocus) { return 'NO-FOCUS' }
    if (-not $script:ownsCommand -or -not $script:resumeText -or
        -not [string]::Equals($draft, $script:resumeText, [StringComparison]::Ordinal)) { return 'COMPOSER-BUSY' }
    if (-not [CacInput]::Idle(250) -or [CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
  }
  $reason = Test-Session
  if ($reason) { return $reason }
  if (-not [string]::Equals((Get-ComposerText $composer),$draft,[StringComparison]::Ordinal)) { return 'COMPOSER-BUSY' }
  if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
  if ($send.Current.BoundingRectangle -ne $rect -or -not $send.Current.IsEnabled) { return 'SEND-UNKNOWN' }
  $invoke = $null
  if ($AllowMouseMove -and [CacInput]::Moving) {
    # Invoke the identified control, without moving the cursor or clicking whatever is under it.
    if ($send.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) {
      if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
      $reason = Test-Session
      if ($reason) { return $reason }
      if (-not [string]::Equals((Get-ComposerText $composer),$draft,[StringComparison]::Ordinal)) { return 'COMPOSER-BUSY' }
      if (-not $send.Current.IsEnabled -or ($Action -eq 'Resume' -and -not (Test-SendLabel $send.Current.Name))) {
        return 'SEND-UNKNOWN'
      }
      if (-not [CacInput]::Idle(250)) { return 'USER-ACTIVE' }
      if ($Action -eq 'Resume' -and [CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
    }
  }
  if ($StopFile -and [IO.File]::Exists($StopFile)) { return 'STOP-REQUESTED' }
  # Do not retry a partial SendInput: the down/up events may already have been delivered.
  $script:clickAttempted = $true
  if ($null -ne $invoke) {
    try { $invoke.Invoke() } catch { return 'ACTION-UNCERTAIN' }
  } elseif (-not [CacInput]::Click($hwnd, $point.X, $point.Y)) { return 'ACTION-UNCERTAIN' }
  if ($Action -eq 'Stop') { return 'STOP-REQUESTED-UI' }
  $script:ownsCommand = $false
  return 'RESUME-REQUESTED'
}

function Invoke-Resume {
  if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
  $composer.SetFocus()
  Start-Sleep -Milliseconds 150
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  if (-not $composer.Current.HasKeyboardFocus) { return 'NO-FOCUS' }
  $previousTick = [CacInput]::InputTick()
  if (-not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  # SetValue targets this one empty editor, avoiding dropped/repeated Unicode keystrokes.
  if ([CacInput]::GetForegroundWindow() -ne $hwnd) { return 'NO-FOREGROUND' }
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  if ([CacInput]::InputTick() -ne $previousTick) { return 'USER-ACTIVE' }
  try { Set-ComposerText $composer $script:resumeText } catch { return 'SET-FAILED' }
  $script:ownsCommand = $true
  $script:ownInputTick = $previousTick
  Start-Sleep -Milliseconds 350
  for ($n=0; $n -lt 10; $n++) {
    $reason = Test-Session
    if ($reason) { return $reason }
    if ([CacInput]::InputTick() -ne $script:ownInputTick) { return 'USER-ACTIVE' }
    if ($send.Current.IsEnabled -and (Test-SendLabel $send.Current.Name) -and
        [string]::Equals((Get-ComposerText $composer),$script:resumeText,[StringComparison]::Ordinal)) {
      return Invoke-ComposerButton
    }
    Start-Sleep -Milliseconds 100
  }
  return 'SEND-UNKNOWN'
}

function Test-SwitchOptions {
  if ($SidebarOnly -and (-not $SwitchThread -or $BrowserProcessId -le 0)) { return 'ID-MISMATCH' }
  if ($ActivateVisible -and ($SwitchThread -or $AllowKeys -or $DryRun -or $ProbeSet -or $ListTitles -or
      -not $ExpectNameEsc -or -not $Rollout -or -not $StopFile -or $ExpectedSize -le 0 -or $ExpectedWriteTime -le 0)) {
    return 'ID-MISMATCH'
  }
  if (-not $SwitchThread) { return '' }
  if ($DryRun -or $ProbeSet -or $ListTitles -or $AllowKeys -or -not $ExpectNameEsc -or
      -not $StopFile -or $ExpectedSize -le 0 -or $ExpectedWriteTime -le 0 -or
      $SwitchThread -cnotmatch '^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\z' -or
      -not [IO.Path]::GetFileName($Rollout).EndsWith(($SwitchThread + '.jsonl'), [StringComparison]::OrdinalIgnoreCase)) {
    return 'ID-MISMATCH'
  }
  return ''
}

function Test-NavigationDraft($Documents) {
  foreach ($source in $Documents) {
    foreach ($edit in @(Find-Controls $source $control::Edit)) {
      if ($edit.Current.IsOffscreen -or -not (Test-ComposerEditor $edit.Current)) { continue }
      if ((Get-ComposerText $edit) -cne '') { return 'SWITCH-DRAFT' }
    }
    foreach ($button in @(Find-Controls $source $control::Button)) {
      $info = $button.Current
      if (-not $info.IsOffscreen -and $info.IsEnabled -and
          (Test-ComposerAction $info) -and
          (Test-SendLabel $info.Name)) { return 'SWITCH-DRAFT' }
    }
  }
  return ''
}

function Open-ThreadLink([string]$Id) {
  # Windows registers the desktop protocol for OpenAI.Codex. Never start a second app-server.
  try {
    $package = Get-AppxPackage -Name OpenAI.Codex -ErrorAction Stop | Where-Object {
      $_.PublisherId -in @('2p2nqsd0c76g0', '3k8sg7r9htsxt')
    } | Select-Object -First 1
    if ($null -eq $package) { return 'SWITCH-UNAVAILABLE' }
  } catch { return 'SWITCH-UNAVAILABLE' }
  $reason = Test-Rollout
  if ($reason) { return $reason }
  if (-not [CacInput]::Idle(3000) -or [CacInput]::InputTick() -ne $initialTick) { return 'USER-ACTIVE' }
  try {
    Start-Process -FilePath ('codex://threads/' + $Id) -ErrorAction Stop
    return 'OPENING-THREAD'
  } catch { return 'OPEN-FAILED' }
}

function Get-SidebarSection($Row) {
  # The same chat can appear both under its project and in the recent list.
  # Count list-item ancestors only within the actual navigation pane.
  if ($null -eq $walker) { return 0 }
  $node = $Row
  $depth = 0
  for ($i = 0; $i -lt 16; $i++) {
    $node = $walker.GetParent($node)
    if ($null -eq $node -or $node.Current.ControlType -eq $control::Document) { break }
    if ($node.Current.ControlType -eq $control::ListItem) { $depth++ }
    if ($node.Current.ClassName -cmatch '(?:^|\s)sidebar-foreground(?:\s|$)') { return $depth }
  }
  return 0
}

function Invoke-SidebarThread($Documents) {
  # Only navigate within the verified profile window. A row may be scrolled out of
  # view, so invoke the row itself, never click a coordinate or send a global URI.
  if ($BrowserProcessId -le 0 -or -not $SidebarOnly -or -not $expect) { return 'ID-MISMATCH' }
  if (@($Documents).Count -ne 1) { return 'NOT-ON-SCREEN' }
  $source = @($Documents)[0]
  if ($source.Current.IsOffscreen) { return 'MINIMIZED' }
  $oldName = $source.Current.Name
  $rows = @(Find-Controls $source $control::Button | Where-Object {
    $_.Current.ClassName -cmatch '(?:^|\s)sidebar-item(?:\s|$)' -and
    [string]::Equals($_.Current.Name, $expect, [StringComparison]::Ordinal)
  })
  if ($rows.Count -eq 2) {
    $first = Get-SidebarSection $rows[0]
    $second = Get-SidebarSection $rows[1]
    if ($first -eq 1 -and $second -eq 2) { $rows = @($rows[0]) }
    elseif ($first -eq 2 -and $second -eq 1) { $rows = @($rows[1]) }
  }
  if ($rows.Count -gt 1) { return 'AMBIGUOUS' }
  if ($rows.Count -ne 1 -or -not $rows[0].Current.IsEnabled) { return 'NOT-ON-SCREEN' }
  $invoke = $null
  if (-not $rows[0].TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) {
    return 'SWITCH-UNAVAILABLE'
  }
  $reason = Test-NavigationDraft $Documents
  if ($reason) { return $reason }
  $reason = Test-Rollout
  if ($reason) { return $reason }
  if ($source.Current.IsOffscreen -or $source.Current.Name -cne $oldName -or
      -not $rows[0].Current.IsEnabled -or
      -not [string]::Equals($rows[0].Current.Name, $expect, [StringComparison]::Ordinal)) { return 'SESSION-CHANGED' }
  if (-not [CacInput]::Idle(3000) -or [CacInput]::InputTick() -ne $initialTick) { return 'USER-ACTIVE' }
  try { [void]$invoke.Invoke() } catch { return 'OPEN-FAILED' }
  return 'OPENING-THREAD'
}

function Request-ThreadSwitch($Target, $Documents) {
  # Navigation is a separate operation. Never type or click in the same pass as a switch.
  $reason = Test-SwitchOptions
  if ($reason) { return $reason }
  if (-not $SwitchThread) { return 'NOT-ON-SCREEN' }
  $initialTick = [CacInput]::InputTick()
  if ($initialTick -lt 0 -or -not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  $reason = Test-Rollout
  if ($reason) { return $reason }
  if ($null -ne $Target) {
    $handle = [IntPtr]$Target.Current.NativeWindowHandle
    if (-not [string]::Equals($doc.Current.Name, $expect, [StringComparison]::Ordinal)) { return 'SESSION-CHANGED' }
    if ([CacInput]::InputTick() -ne $initialTick) { return 'USER-ACTIVE' }
    if ([CacInput]::SetForegroundWindow($handle)) { return 'OPENING-THREAD' }
    if ($SidebarOnly) { return 'NO-FOREGROUND' }
  }
  if ($SidebarOnly) { return Invoke-SidebarThread $Documents }
  $reason = Test-NavigationDraft $Documents
  if ($reason) { return $reason }
  if ([CacInput]::InputTick() -ne $initialTick) { return 'USER-ACTIVE' }
  return Open-ThreadLink $SwitchThread
}

function Start-Compact {
  $expect = [regex]::Unescape($ExpectNameEsc)
  $reason = Test-SwitchOptions
  if ($reason) { return $reason }
  if ($Action -ne 'Compact' -and ($ProbeSet -or $ListTitles -or $AllowKeys -or -not $expect -or
      -not $Rollout -or -not $StopFile -or $ExpectedSize -le 0 -or $ExpectedWriteTime -le 0)) { return 'SCRIPT-ERROR' }
  if ($StopFile -and [IO.File]::Exists($StopFile)) { return 'STOP-REQUESTED' }
  if (-not $expect -and -not $DryRun -and -not $ProbeSet -and -not $ListTitles) { return 'NO-NAME' }
  $filter = New-Object System.Windows.Automation.PropertyCondition($element::ClassNameProperty, 'Chrome_WidgetWin_1')
  $windows = @($element::RootElement.FindAll($scope::Children, $filter) | Where-Object {
    ($BrowserProcessId -eq 0 -or $_.Current.ProcessId -eq $BrowserProcessId) -and
    $_.Current.Name -in @('ChatGPT', 'Codex') -and
      (Get-Process -Id $_.Current.ProcessId -ErrorAction SilentlyContinue).ProcessName -in @('ChatGPT', 'Codex')
  })
  if (-not $windows.Count) { return 'NO-WINDOW' }
  $skip = 'MINIMIZED'
  $win = $null
  $titles = @()
  $documents = @()
  foreach ($candidate in $windows) {
    if ($candidate.Current.IsOffscreen -or [CacInput]::IsIconic([IntPtr]$candidate.Current.NativeWindowHandle)) { continue }
    if ($skip -eq 'MINIMIZED') { $skip = 'NO-DOCUMENT' }
    $docs = @(Find-Controls $candidate $control::Document)
    if (-not $docs.Count) {
      # Electron may populate the accessibility tree only after the first query.
      Start-Sleep -Milliseconds 350
      $docs = @(Find-Controls $candidate $control::Document)
    }
    foreach ($page in $docs) {
      if ($page.Current.IsOffscreen -or $page.Current.AutomationId -ne 'RootWebArea') { continue }
      if ($SwitchThread) { $documents += $page }
      $title = $page.Current.Name
      if (-not $title -or $title -in @('ChatGPT', 'Codex')) {
        if ($skip -eq 'NO-DOCUMENT') { $skip = 'HOME-SCREEN' }
        continue
      }
      if ($ListTitles) {
        $titles += $title
        continue
      }
      if ($expect -and -not [string]::Equals($title, $expect, [StringComparison]::Ordinal)) {
        $skip = 'NOT-ON-SCREEN'
        continue
      }
      if ($null -ne $win) { return 'AMBIGUOUS' }
      $win = $candidate
      $doc = $page
      $script:docName = $title
    }
  }
  if ($ListTitles) {
    # Read-only prefilter. A real trigger always revalidates the window and rollout.
    if (-not $titles.Count) { return $skip }
    $script:docName = ConvertTo-Json -InputObject $titles -Compress
    return 'VISIBLE'
  }
  if ($null -eq $win) {
    if ($SwitchThread -and $skip -in @('NOT-ON-SCREEN','HOME-SCREEN','MINIMIZED','NO-DOCUMENT')) {
      return Request-ThreadSwitch $null $documents
    }
    return $skip
  }
  $hwnd = [IntPtr]$win.Current.NativeWindowHandle
  $editors = @(Find-Controls $doc $control::Edit | Where-Object {
    (Test-ComposerEditor $_.Current) -and -not $_.Current.IsOffscreen
  })
  if (-not $editors.Count) { return 'NO-COMPOSER' }
  if ($editors.Count -ne 1) { return 'AMBIGUOUS' }
  $composer = $editors[0]
  $buttons = @(Find-Controls $doc $control::Button | Where-Object {
    (Test-ComposerAction $_.Current) -and -not $_.Current.IsOffscreen
  })
  if (-not $buttons.Count) { return 'NO-SEND-BUTTON' }
  if ($buttons.Count -ne 1) { return 'AMBIGUOUS' }
  $send = $buttons[0]
  $reason = Test-EmptyComposer
  if ($reason) { return $reason }
  $prev = [CacInput]::GetForegroundWindow()
  if ($SwitchThread -and $prev -ne $hwnd) { return Request-ThreadSwitch $win $documents }
  if ($ProbeSet -and $prev -eq $hwnd) { return 'PROBE-SKIPPED-FOREGROUND' }
  if (-not $ProbeSet -and -not $AllowKeys -and -not $ActivateVisible -and $prev -ne $hwnd) { return 'NO-FOREGROUND' }
  if ($ActivateVisible -and $prev -ne $hwnd) { $activationTick = [CacInput]::InputTick() }
  if (-not [CacInput]::Idle(3000)) { return 'USER-ACTIVE' }
  if ($ActivateVisible -and $prev -ne $hwnd) {
    $reason = Test-EmptyComposer
    if ($reason) { return $reason }
    if ($activationTick -lt 0 -or [CacInput]::InputTick() -ne $activationTick) { return 'USER-ACTIVE' }
    if ([CacInput]::GetForegroundWindow() -ne $prev) { return 'NO-FOREGROUND' }
    if ([CacInput]::SetForegroundWindow($hwnd)) { return 'OPENING-THREAD' }
    return 'NO-FOREGROUND'
  }
  if ($DryRun) { return 'WOULD-SUBMIT' }
  $script:ownsCommand = $false
  $restore = -not $ProbeSet -and $prev -ne $hwnd
  try {
    if ($restore) {
      [void][CacInput]::SetForegroundWindow($hwnd)
      Start-Sleep -Milliseconds 200
    }
    if ($Action -eq 'Stop') { $code = Invoke-ComposerButton }
    elseif ($Action -eq 'ResumeGoal') { $code = Invoke-GoalResume }
    elseif ($Action -eq 'Resume') { $code = Invoke-Resume }
    else { $code = Invoke-CommandMenu }
  } finally {
    try {
      if ($script:ownsCommand) {
        $cleanup = Clear-OwnCommand
        if ($cleanup) {
          if ($script:clickAttempted) { $code = 'ACTION-UNCERTAIN' } else { $code = $cleanup }
        }
      }
    } finally {
      if ($restore -and $prev -ne [IntPtr]::Zero -and [CacInput]::GetForegroundWindow() -eq $hwnd -and
          ($null -eq $script:ownInputTick -or [CacInput]::InputTick() -eq $script:ownInputTick)) {
        [void][CacInput]::SetForegroundWindow($prev)
      }
    }
  }
  return $code
}

$script:clickAttempted = $false
[CacInput]::AllowMouseMove = $AllowMouseMove.IsPresent
$oldDpi = [CacInput]::UsePhysicalPixels()
try { Write-Result (Start-Compact) }
catch [System.Windows.Automation.ElementNotAvailableException] {
  if ($script:clickAttempted) { Write-Result 'ACTION-UNCERTAIN' } else { Write-Result 'SESSION-CHANGED' }
}
finally { [CacInput]::RestoreDpi($oldDpi) }
