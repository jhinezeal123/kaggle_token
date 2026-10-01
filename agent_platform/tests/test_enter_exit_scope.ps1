$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$beforeLocation = (Get-Location).Path
$beforePath = $env:PATH
$beforeVenv = $env:VIRTUAL_ENV
$scripts = Join-Path $root '.venv\Scripts'
$marker = Join-Path $env:TEMP 'ailab-path-edit-survives-exit'
try {
    . (Join-Path $root 'agent_platform\enter.ps1')
    . (Join-Path $root 'agent_platform\enter.ps1')
    if (-not (Get-Command ailab -ErrorAction SilentlyContinue)) { throw 'ailab alias was not installed' }
    if ($env:VIRTUAL_ENV -ne (Join-Path $root '.venv')) { throw 'project venv was not selected' }
    Set-Location $env:TEMP
    $help = ailab --help | Out-String
    if ($LASTEXITCODE -ne 0 -or $help -notmatch 'usage: ailab') { throw 'ailab alias failed outside the repository root' }
    if ((Get-Location).Path -ne $env:TEMP) { throw 'ailab did not restore the caller working directory' }
    $env:PATH += [IO.Path]::PathSeparator + $marker
    $env:VIRTUAL_ENV = 'changed-after-enter'
    . (Join-Path $root 'agent_platform\exit.ps1')
    if ((Get-Command ailab -ErrorAction SilentlyContinue)) { throw 'exit.ps1 left its function installed' }
    if (($env:PATH -split [IO.Path]::PathSeparator) -contains $scripts) { throw 'exit.ps1 left its venv PATH addition' }
    if (($env:PATH -split [IO.Path]::PathSeparator) -notcontains $marker) { throw 'exit.ps1 erased a later PATH edit' }
    if ($env:VIRTUAL_ENV -ne 'changed-after-enter') { throw 'exit.ps1 erased a later VIRTUAL_ENV edit' }
    $env:PATH = $beforePath
    $env:VIRTUAL_ENV = $beforeVenv
    . (Join-Path $root 'agent_platform\enter.ps1')
    . (Join-Path $root 'agent_platform\exit.ps1')
    if ($env:VIRTUAL_ENV -ne $beforeVenv) { throw 'exit.ps1 did not restore an unchanged prior VIRTUAL_ENV' }
    'PASS: scoped venv, idempotence, outside-root alias, cwd and later shell edits'
}
finally {
    Set-Location $beforeLocation
    $env:PATH = $beforePath
    if ($null -eq $beforeVenv) { Remove-Item Env:\VIRTUAL_ENV -ErrorAction SilentlyContinue } else { $env:VIRTUAL_ENV = $beforeVenv }
    if (Get-Command ailab -ErrorAction SilentlyContinue) { Remove-Item Function:\ailab -ErrorAction SilentlyContinue }
    Remove-Variable AILabSessionRoot, AILabSessionPython, AILabSessionScripts, AILabPreviousVenv, AILabAddedScriptsPath, AILabFunctionBody -Scope Script -ErrorAction SilentlyContinue
}
