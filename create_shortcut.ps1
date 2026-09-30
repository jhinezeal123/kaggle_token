$ErrorActionPreference = 'Stop'
$desktop = [Environment]::GetFolderPath('Desktop')
$pythonw = 'C:\Users\DELL\AppData\Local\Programs\Python\Python312\pythonw.exe'
$script  = 'D:\Documents\kaggle_token\start_kaggle_ui.py'
$lnkPath = Join-Path $desktop 'Kaggle UI.lnk'
$ws = New-Object -ComObject WScript.Shell
$s = $ws.CreateShortcut($lnkPath)
$s.TargetPath = $pythonw
$s.Arguments = '"' + $script + '"'
$s.WorkingDirectory = 'D:\Documents\kaggle_token'
$s.IconLocation = $pythonw + ',0'
$s.Description = 'Kaggle Account Manager — mở UI quản lý account (proxy + ui_server)'
$s.Save()
Write-Output ('Created: ' + $lnkPath)
Write-Output ('Target : ' + $pythonw + ' "' + $script + '"')