# Run with PowerShell 7 in a separate process. All profile paths belong to this temporary test.
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$dist = Join-Path $repo 'dist'
$version = (Get-Content -LiteralPath (Join-Path $dist 'RELEASE.json') -Raw -Encoding utf8 | ConvertFrom-Json).version
if ($version -notmatch '^[0-9]+[.][0-9]+[.][0-9]+$') { throw 'Invalid release version' }
$versionPattern = [regex]::Escape('v' + $version)
$release = Join-Path $dist ('v' + $version)
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ('AutoCompact 独立验收 ' + [guid]::NewGuid().ToString('N')))
Write-Output "Isolated test directory $($work.FullName)"
foreach ($row in (Get-Content -LiteralPath (Join-Path $release 'SHA256SUMS.txt'))) {
    $hash,$filename= $row -split '  '
    $zip=Join-Path $release $filename
    if ((Get-FileHash -LiteralPath $zip).Hash -ne $hash) {throw 'Bad digest'}
    Write-Output "SHA256 verified $filename"
    if ($filename -like '*Portable.zip') { $portable=$zip } else { $source=$zip }
}
$app=Join-Path $work.FullName '便携版'
$src=Join-Path $work.FullName '源码版'
[System.IO.Compression.ZipFile]::ExtractToDirectory($portable,$app)
[System.IO.Compression.ZipFile]::ExtractToDirectory($source,$src)
$exe=Join-Path $app 'CodexAutoCompact.exe'
$ver=(Get-Item -LiteralPath $exe).VersionInfo
if ($ver.ProductVersion -ne $version -or $ver.FileVersion -ne $version) { throw 'Wrong binary version' }
$env:USERPROFILE=Join-Path $work.FullName 'profile'
$env:APPDATA=Join-Path $env:USERPROFILE 'AppData/Roaming'
$env:CODEX_HOME=Join-Path $env:USERPROFILE '.codex'
$sessions=New-Item -ItemType Directory -Path (Join-Path $env:CODEX_HOME 'sessions') -Force
Set-Location -LiteralPath $src
python -X utf8 -c "import auto_compact as a,control_panel;assert a.VERSION=='$version' and a.PROFILE.kind=='main';print('Source imports verified')"
if ($LASTEXITCODE -ne 0) {throw 'Source package failed'}
Set-Location -LiteralPath $app
$env:Path="$env:SystemRoot\System32;$env:SystemRoot"
$env:PYTHONPATH=$null
$env:PYTHONHOME=$null
$env:TCL_LIBRARY=$null
$env:TK_LIBRARY=$null
if (Get-Command python -ErrorAction SilentlyContinue) {throw 'Python on test PATH'}
$tid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
$file=Join-Path $sessions.FullName "rollout-$tid.jsonl"
$usage='{"type":"token_usage_record","payload":{"usage":{"total_tokens":2400}}}'
$header='{"type":"session_meta","payload":{"id":"'+$tid+'","model_context_window":5000}}'
$header,$usage | Set-Content -LiteralPath $file -Encoding utf8NoBOM
$settings='{"threshold":71,"idle":35,"thread":"","count_only":true,"resume_after_compact":true,"switch_threads":true,"allow_mouse_move":true}'
Set-Content -LiteralPath panel_settings.json -Value $settings -Encoding utf8NoBOM
function Wait-Sample([int]$expected) {
    foreach ($index in 1..80) {
        if ($panel.HasExited) {throw "Premature exit $($panel.ExitCode)"}
        $panel.Refresh()
        if ($panel.MainWindowTitle -match $versionPattern -and (Test-Path -LiteralPath daemon.lock) -and
            (Get-Item -LiteralPath daemon.lock).Length -gt 1 -and (Test-Path -LiteralPath state.json)) {
            $values=(Get-Content -LiteralPath state.json -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable).Values
            $current=@($values)[0]
            if ($values.Count -eq 1 -and $current.thread_id -eq $tid -and $current.resp -eq $expected -and $current.context_tokens -eq 2400 -and $current.context_window -eq 5000) {return}
        }
        Start-Sleep -Milliseconds 200
    }
    throw "Counter mismatch, expected $expected"
}
foreach ($round in 1..2) {
    $panel=Start-Process -FilePath $exe -WorkingDirectory $app -ArgumentList '--start' -WindowStyle Hidden -PassThru
    try {
        Wait-Sample $round
        $panel.Refresh()
        Write-Output "Isolated round $round PID $($panel.Id) v$($ver.FileVersion) title $($panel.MainWindowTitle)"
        if ($panel.MainWindowTitle -notmatch $versionPattern -or !(Test-Path -LiteralPath daemon.lock)) {throw 'Missing panel or monitor lock'}
        if ($round -eq 1) {
            Add-Content -LiteralPath $file -Value $usage -Encoding utf8NoBOM
            Wait-Sample 2
            Write-Output 'Incremental scan OK'
        }
        if ((Get-Content panel_settings.json -Raw).Trim() -ne $settings) {throw 'Settings changed'}
    } finally {
        $panel.Refresh()
        if (!$panel.HasExited -and $panel.Path -eq $exe) {
            if (!$panel.CloseMainWindow() -or !$panel.WaitForExit(12000)) {throw 'Check isolated window shutdown'}
        }
    }
    if ($panel.ExitCode -ne 0 -or (Test-Path daemon.lock)) {throw 'Shutdown failed'}
}
$lines=Get-Content auto_compact.log -Encoding utf8
$lines
if (@($lines -match ('START threshold=71 .*trigger=none .*threshold_mode=count .*idle=35s .*version=' + [regex]::Escape($version))).Count -ne 2 -or @($lines -match '\] STOP$').Count -ne 2 -or ($lines -match 'ERROR|FAILED|FATAL|FIRED')) {throw 'Unexpected test log'}
if (Test-Path -LiteralPath (Join-Path $env:CODEX_HOME 'config.toml')) {throw 'Global configuration created'}
Write-Output 'PORTABLE PASS'
