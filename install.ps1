# Install desktop-control on Windows: Python venv, MCP registration in Claude Code, and the skill.
#   powershell -ExecutionPolicy Bypass -File install.ps1
Write-Host "desktop-control installer. If PowerShell refuses to run it, start it as: powershell -ExecutionPolicy Bypass -File install.ps1"
Set-Location -LiteralPath $PSScriptRoot
$Dir = $PSScriptRoot

# ---- Python >= 3.10 ----
# Native stderr must not become a terminating error in Windows PowerShell 5.1.
$ErrorActionPreference = "Continue"
$pyExe = $null; $pyArgs = @(); $ver = $null
foreach ($cand in @("py -3", "python", "python3")) {
    $parts = $cand.Split(" ")
    if (-not (Get-Command $parts[0] -ErrorAction SilentlyContinue)) { continue }
    $rest = @($parts | Select-Object -Skip 1)
    # the Microsoft Store stub "python.exe" exits non-zero without printing a version
    $ver = & $parts[0] @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and $ver -and ([version]"$ver" -ge [version]"3.10")) {
        $pyExe = $parts[0]; $pyArgs = $rest; break
    }
}
if (-not $pyExe) {
    Write-Host "Python 3.10+ not found. Install it from https://www.python.org/downloads/ or:"
    Write-Host "  winget install Python.Python.3.12"
    exit 1
}
Write-Host "Python: $pyExe $pyArgs ($ver)"

# ---- venv + package ----
$venvPy = Join-Path $Dir ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    & $pyExe @pyArgs -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
& $venvPy -m pip install -q --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }
& $venvPy -m pip install -q -e ".[all]"
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# ---- register with Claude Code ----
if (Get-Command claude -ErrorAction SilentlyContinue) {
    claude mcp remove desktop -s user 2>$null | Out-Null
    # passed as an array: a literal -- on the command line is eaten by Windows PowerShell
    $mcpArgs = @("mcp", "add", "desktop", "-s", "user", "--", $venvPy, "-m", "desktop_control.server")
    & claude @mcpArgs
} else {
    Write-Host "Claude Code not found; register manually:"
    Write-Host "  claude mcp add desktop -s user -- `"$venvPy`" -m desktop_control.server"
}

# ---- skill: junction (no admin needed), copy as a fallback ----
$skills = Join-Path $env:USERPROFILE ".claude\skills"
$target = Join-Path $skills "desktop-control"
New-Item -ItemType Directory -Force -Path $skills | Out-Null
if (Test-Path $target) {
    $item = Get-Item $target -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { $item.Delete() }
    else { Remove-Item -Recurse -Force $target }
}
try {
    New-Item -ItemType Junction -Path $target -Target (Join-Path $Dir "skill") | Out-Null
} catch {
    Copy-Item -Recurse (Join-Path $Dir "skill") $target
    Write-Host "Skill copied (junction failed); re-run install.ps1 after updating."
}

Write-Host ""
& $venvPy -c "from desktop_control.server import doctor; print(doctor())"
Write-Host ""
Write-Host "Done. Restart Claude Code; the tools appear as mcp__desktop__*."
