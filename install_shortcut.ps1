param(
    [string]$Desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory),
    [switch]$ConsoleOnly
)
# ASCII source for Windows PowerShell 5.1. Respect redirected/OneDrive desktops.
$ErrorActionPreference = 'Stop'
$name = [regex]::Unescape('Codex \u81ea\u52a8\u538b\u7f29')
$description = 'Codex Auto Compact | ' + [regex]::Unescape('\u542f\u52a8\u6216\u67e5\u770b\u76d1\u63a7')
$folder = Get-Item -LiteralPath $Desktop -Force
if ($folder -isnot [IO.DirectoryInfo]) { throw 'Desktop must be an existing directory.' }
$linkPath = Join-Path $folder.FullName ($name + '.lnk')
$launcher = Join-Path $PSScriptRoot 'Start_Auto_Compact.bat'
$panel = Join-Path $PSScriptRoot 'control_panel.py'
$icon = Join-Path $PSScriptRoot 'auto_compact.ico'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { throw 'Start_Auto_Compact.bat not found' }
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'auto_compact.py') -PathType Leaf)) {
    throw 'auto_compact.py not found. Extract the entire folder before installing the shortcut.'
}

# WScript.Shell can convert paths through the system ANSI code page. Use the
# Unicode shell interface for the .lnk file, its target and every string field.
if (-not ('AutoCompactShortcut' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

public static class AutoCompactShortcut {
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    private class ShellLink { }

    // IShellLinkW vtable order, including unused methods.
    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"),
     InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellLinkW {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int len, IntPtr data, uint flags);
        void GetIDList(out IntPtr list);
        void SetIDList(IntPtr list);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int len);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string value);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int len);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string value);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int len);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string value);
        void GetHotkey(out short key);
        void SetHotkey(short key);
        void GetShowCmd(out int command);
        void SetShowCmd(int command);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder value, int len, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string value, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string value, uint reserved);
        void Resolve(IntPtr hwnd, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string value);
    }

    private static string Read(string path, string target, string args, string dir, string icon) {
        IShellLinkW link = (IShellLinkW)new ShellLink();
        try {
            ((IPersistFile)link).Load(path, 0);
            var buf = new StringBuilder(32768);
            if (target != null) {
                var cmp = StringComparer.OrdinalIgnoreCase;
                link.GetPath(buf, buf.Capacity, IntPtr.Zero, 0);
                if (!cmp.Equals(buf.ToString(), target) || !File.Exists(target)) throw new IOException("Invalid target");
                link.GetWorkingDirectory(buf, buf.Capacity);
                if (!cmp.Equals(buf.ToString(), dir)) throw new IOException("Invalid working directory");
                link.GetArguments(buf, buf.Capacity);
                if (buf.ToString() != args) throw new IOException("Invalid arguments");
                if (!String.IsNullOrEmpty(icon)) {
                    int index;
                    link.GetIconLocation(buf, buf.Capacity, out index);
                    if (index != 0 || !cmp.Equals(buf.ToString(), icon)) throw new IOException("Invalid icon");
                }
            }
            link.GetDescription(buf, buf.Capacity);
            return buf.ToString();
        } finally { Marshal.ReleaseComObject(link); }
    }

    public static void Install(string path, string target, string args, string dir, string icon, string description) {
        // Validate a sibling first. Never truncate an unrelated or working shortcut on failure.
        string tmp = Path.Combine(Path.GetDirectoryName(path), Guid.NewGuid().ToString("N") + ".lnk");
        try {
            IShellLinkW link = (IShellLinkW)new ShellLink();
            try {
                link.SetPath(target);
                link.SetArguments(args);
                link.SetWorkingDirectory(dir);
                link.SetShowCmd(1);
                link.SetDescription(description);
                if (!String.IsNullOrEmpty(icon)) link.SetIconLocation(icon, 0);
                ((IPersistFile)link).Save(tmp, true);
            } finally { Marshal.ReleaseComObject(link); }
            if (Read(tmp, target, args, dir, icon) != description) throw new IOException("Invalid description");
            if (File.Exists(path)) {
                if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0 ||
                    Read(path, null, null, null, null) != description)
                    throw new IOException("Another shortcut already exists. Rename it first: " + path);
                File.Replace(tmp, path, null);
            } else {
                File.Move(tmp, path);
            }
        } finally { if (File.Exists(tmp)) File.Delete(tmp); }
    }
}
'@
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
    $target = $windowed
    $arguments = '-X utf8 "' + $panel + '" --start'
} else {
    $target = $launcher
    $arguments = ''
}
if (-not (Test-Path -LiteralPath $icon -PathType Leaf)) { $icon = '' }
[AutoCompactShortcut]::Install($linkPath, $target, $arguments, $PSScriptRoot, $icon, $description)
Write-Output "OK: $linkPath -> $target $arguments"
