# Dot-source after enter.ps1 in the same PowerShell session.
if (-not $script:AILabSessionRoot) { Write-Host 'AI Lab is not active in this shell.'; return }
$current = Get-Command ailab -ErrorAction SilentlyContinue
if ($current -and $current.CommandType -eq 'Function' -and $current.ScriptBlock.ToString() -eq $script:AILabFunctionBody) {
    Remove-Item Function:\ailab -ErrorAction SilentlyContinue
}
if ($script:AILabAddedScriptsPath) {
    $env:PATH = (($env:PATH -split [IO.Path]::PathSeparator | Where-Object { $_ -ne $script:AILabSessionScripts }) -join [IO.Path]::PathSeparator)
}
if ($env:VIRTUAL_ENV -eq (Join-Path $script:AILabSessionRoot '.venv')) {
    if ($null -eq $script:AILabPreviousVenv) { Remove-Item Env:\VIRTUAL_ENV -ErrorAction SilentlyContinue }
    else { $env:VIRTUAL_ENV = $script:AILabPreviousVenv }
}
Remove-Variable AILabSessionRoot, AILabSessionPython, AILabSessionScripts, AILabPreviousVenv, AILabAddedScriptsPath, AILabFunctionBody -Scope Script -ErrorAction SilentlyContinue
