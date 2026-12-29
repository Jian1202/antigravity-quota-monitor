$ErrorActionPreference = "Stop"

$SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$TargetDir = Join-Path $env:USERPROFILE ".gemini\config\plugins\quota-monitor"

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

$Files = @("plugin.json", "hooks.json", "README.md")
foreach ($file in $Files) {
    $src = Join-Path $SourceDir $file
    if (Test-Path $src) {
        Copy-Item -Force $src (Join-Path $TargetDir $file)
    }
}

$Dirs = @("assets", "rules", "skills", "scripts")
foreach ($dir in $Dirs) {
    $src = Join-Path $SourceDir $dir
    $dst = Join-Path $TargetDir $dir
    if (Test-Path $src) {
        New-Item -ItemType Directory -Force -Path $dst | Out-Null
        Copy-Item -Recurse -Force (Join-Path $src "*") $dst
    }
}

Write-Host "Installed quota-monitor plugin to: $TargetDir"
Write-Host "Existing data/ directory (if any) was preserved."

$Script = Join-Path $TargetDir "scripts\quota_monitor.py"
$PythonCmd = Get-Command python -ErrorAction SilentlyContinue
if ($PythonCmd) {
    & python -X utf8 $Script doctor
} else {
    Write-Warning "Python not found in PATH. Install Python 3.10+ and run: python -X utf8 `"$Script`" doctor"
}
