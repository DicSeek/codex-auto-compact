param(
    [string]$Desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory),
    [switch]$ConsoleOnly
)
# ASCII source for Windows PowerShell 5.1. Respect redirected/OneDrive desktops.
$ErrorActionPreference = 'Stop'
$name = [regex]::Unescape('Codex \u81ea\u52a8\u538b\u7f29')
$description = 'Codex Auto Compact | ' + [regex]::Unescape('\u542f\u52a8\u6216\u67e5\u770b\u76d1\u63a7')
$linkPath = Join-Path $Desktop ($name + '.lnk')
$launcher = Join-Path $PSScriptRoot 'Start_Auto_Compact.bat'
$panel = Join-Path $PSScriptRoot 'control_panel.py'
$icon = Join-Path $PSScriptRoot 'auto_compact.ico'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { throw 'Start_Auto_Compact.bat not found' }
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'auto_compact.py') -PathType Leaf)) {
    throw 'auto_compact.py not found. Extract the entire folder before installing the shortcut.'
}
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut($linkPath)
if ((Test-Path -LiteralPath $linkPath) -and $link.Description -ne $description) {
    throw "Another shortcut already exists. Rename it first: $linkPath"
}

function Test-WindowedPython([string]$exe) {
    if (-not $exe -or $exe -like '*\Microsoft\WindowsApps\*' -or -not [IO.File]::Exists($exe)) { return $false }
    $python = Join-Path (Split-Path -Parent $exe) 'python.exe'
    if (-not [IO.File]::Exists($python)) { return $false }
    try {
        & $python -c "import sys, tkinter.ttk, sqlite3; sys.exit(sys.version_info < (3,9))" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Find-WindowedPython {
    $exe = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
    if (Test-WindowedPython $exe) { return $exe }
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py -and $py.Source -notlike '*\Microsoft\WindowsApps\*') {
        # Escape the path as ASCII, including non-Latin profile names.
        try { $path = & $py.Source -3 -c "import sys; print(sys.executable.encode('utf-8').hex())" 2>$null }
        catch { $path = '' }
        if ($LASTEXITCODE -eq 0 -and $path -match '^[a-fA-F0-9]+$') {
            $bytes = for ($i=0; $i -lt $path.Length; $i+=2) { [Convert]::ToByte($path.Substring($i,2),16) }
            $dir = Split-Path -Parent ([Text.Encoding]::UTF8.GetString([byte[]]$bytes))
            $exe = Join-Path $dir 'pythonw.exe'
            if (Test-WindowedPython $exe) { return $exe }
        }
    }
    # A per-user install need not be on PATH or have the Python launcher installed.
    if ($env:LOCALAPPDATA) {
        foreach ($version in '315','314','313','312','311','310','39') {
            $exe = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$version\pythonw.exe"
            if (Test-WindowedPython $exe) { return $exe }
        }
    }
}

$windowed = if (-not $ConsoleOnly -and (Test-Path -LiteralPath $panel -PathType Leaf)) { Find-WindowedPython }
if ($windowed) {
    $link.TargetPath = $windowed
    $link.Arguments = '-X utf8 "' + $panel + '" --start'
} else {
    $link.TargetPath = $launcher
    $link.Arguments = ''
}
$link.WorkingDirectory = $PSScriptRoot
$link.WindowStyle = 1
$link.Description = $description
if (Test-Path -LiteralPath $icon -PathType Leaf) { $link.IconLocation = $icon + ',0' }
$link.Save()
$saved = $shell.CreateShortcut($linkPath)
if ($saved.TargetPath -ne $link.TargetPath -or $saved.Arguments -ne $link.Arguments -or
    $saved.WorkingDirectory -ne $PSScriptRoot -or -not [IO.File]::Exists($saved.TargetPath)) {
    throw "Shortcut verification failed: $linkPath"
}
Write-Output "OK: $linkPath -> $($saved.TargetPath) $($saved.Arguments)"
