# Dot-source from a PowerShell session: . .\agent_platform\enter.ps1
if ($script:AILabSessionRoot) { Write-Host 'AI Lab is already active in this shell.'; return }
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $root '.venv\Scripts\python.exe'
$scripts = Join-Path $root '.venv\Scripts'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { Write-Error "Project venv not found at $python. Create it first; shell was not changed."; return }
if (Get-Command ailab -ErrorAction SilentlyContinue) { Write-Error 'An existing ailab command would be overwritten; shell was not changed.'; return }
$script:AILabSessionRoot = $root
$script:AILabSessionPython = $python
$script:AILabSessionScripts = $scripts
$script:AILabPreviousVenv = $env:VIRTUAL_ENV
$script:AILabAddedScriptsPath = -not (($env:PATH -split [IO.Path]::PathSeparator) -contains $scripts)
if ($script:AILabAddedScriptsPath) { $env:PATH = $scripts + [IO.Path]::PathSeparator + $env:PATH }
$env:VIRTUAL_ENV = Join-Path $root '.venv'
function ailab {
    Push-Location -LiteralPath $script:AILabSessionRoot
    try { & $script:AILabSessionPython -m agent_platform.apps.cli --project $script:AILabSessionRoot @args }
    finally { Pop-Location }
}
$script:AILabFunctionBody = (Get-Command ailab).ScriptBlock.ToString()
Write-Host 'AI Lab active for this PowerShell session. Dot-source .\agent_platform\exit.ps1 to restore it.'
