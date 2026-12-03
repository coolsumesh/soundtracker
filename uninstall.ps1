# Removes SoundTracker installed by install.ps1 (including its usage.csv history).
$Dir = Join-Path $env:LOCALAPPDATA 'SoundTracker'

# (A venv's pythonw.exe re-launches the base Python, so find the server by its port as well as its path.)
$pids = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$Dir*webui.py*" } | ForEach-Object ProcessId)
$pids += Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object OwningProcess
$pids | Where-Object { $_ } | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

foreach ($folder in 'Programs', 'Desktop', 'Startup') {
    Remove-Item (Join-Path ([Environment]::GetFolderPath($folder)) 'SoundTracker.lnk') -ErrorAction SilentlyContinue
}
Set-Location $env:TEMP
Remove-Item -Recurse -Force $Dir -ErrorAction SilentlyContinue
Write-Host 'SoundTracker removed.'
