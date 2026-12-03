# SoundTracker one-line installer for Windows.
#
#   irm https://raw.githubusercontent.com/coolsumesh/soundtracker/main/install.ps1 | iex
#
# Installs to %LOCALAPPDATA%\SoundTracker, makes a private Python environment, adds Start Menu and
# Desktop shortcuts, and opens the dashboard. Run it again to update. To uninstall:
#   powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\SoundTracker\uninstall.ps1"
#
# Set $env:SOUNDTRACKER_URL first to download from somewhere else (e.g. a local test server).

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar on

$BaseUrl = if ($env:SOUNDTRACKER_URL) { $env:SOUNDTRACKER_URL } else { 'https://raw.githubusercontent.com/coolsumesh/soundtracker/main' }
$Dir     = Join-Path $env:LOCALAPPDATA 'SoundTracker'
$Files   = 'soundtracker.py', 'webui.py', 'webui.html', 'requirements.txt', 'uninstall.ps1'

function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

function Find-Python {
    # Needs a stable 64-bit Python: the dependencies ship no prebuilt wheels for 32-bit or preview builds.
    # Skips the Microsoft Store "python.exe" stub, which only opens the Store.
    $check = 'import sys; print(sys.version_info >= (3, 10) and sys.version_info.releaselevel == ''final'' and sys.maxsize > 2**32)'
    $candidates = @('3.14', '3.13', '3.12', '3.11', '3.10' | ForEach-Object { , @('py', "-$_") }) + , @('python')
    foreach ($cmd in $candidates) {
        if (-not (Get-Command $cmd[0] -ErrorAction SilentlyContinue)) { continue }
        try {
            $ok = & $cmd[0] @($cmd[1..9] | Where-Object { $_ }) -c $check 2>$null
            if ($ok -eq 'True') { return , $cmd }
        } catch {}
    }
    return $null
}

Step 'Looking for Python 3.10+'
$py = Find-Python
if (-not $py) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw 'Python 3.10+ is required. Install it from https://www.python.org/downloads/ and run this again.'
    }
    Step 'Installing Python with winget'
    winget install --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $py = Find-Python
    if (-not $py) { throw 'Python was installed but could not be found. Open a new terminal and run this again.' }
}
Write-Host "    using $(& $py[0] @($py[1..9] | Where-Object { $_ }) -c 'import sys; print(sys.executable)')"

# Stop a running copy so its files can be replaced.
# (A venv's pythonw.exe re-launches the base Python, so find the server by its port as well as its path.)
$pids = @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*$Dir*webui.py*" } | ForEach-Object ProcessId)
$pids += Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object OwningProcess
$pids | Where-Object { $_ } | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }

Step "Downloading SoundTracker to $Dir"
New-Item -ItemType Directory -Force $Dir | Out-Null
foreach ($f in $Files) {
    Invoke-WebRequest -UseBasicParsing "$BaseUrl/$f" -OutFile (Join-Path $Dir $f)
}

Step 'Setting up Python environment (first run takes a minute)'
$venv = Join-Path $Dir '.venv'
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    & $py[0] @($py[1..9] | Where-Object { $_ }) -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not create the Python environment.' }
}
& "$venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r (Join-Path $Dir 'requirements.txt')
if ($LASTEXITCODE) { throw 'Installing dependencies failed.' }

Step 'Creating shortcuts'
$shell = New-Object -ComObject WScript.Shell
# Start Menu and Desktop shortcuts start it if needed and open the dashboard.
# The Startup folder one starts it in the background at every sign-in, without opening the browser.
$targets = @{
    (Join-Path ([Environment]::GetFolderPath('Programs')) 'SoundTracker.lnk') = 'webui.py --open --log usage.csv'
    (Join-Path ([Environment]::GetFolderPath('Desktop')) 'SoundTracker.lnk')  = 'webui.py --open --log usage.csv'
    (Join-Path ([Environment]::GetFolderPath('Startup')) 'SoundTracker.lnk')  = 'webui.py --log usage.csv'
}
foreach ($lnk in $targets.Keys) {
    $s = $shell.CreateShortcut($lnk)
    $s.TargetPath = "$venv\Scripts\pythonw.exe"
    $s.Arguments = $targets[$lnk]
    $s.WorkingDirectory = $Dir
    $s.IconLocation = "$env:SystemRoot\System32\SndVol.exe,0"
    $s.Description = 'Which apps are using your speakers, microphone and camera'
    $s.Save()
}

Step 'Starting SoundTracker'
Start-Process "$venv\Scripts\pythonw.exe" -ArgumentList 'webui.py', '--open', '--log', 'usage.csv' -WorkingDirectory $Dir

Write-Host ''
Write-Host 'SoundTracker is installed and running in the background. It starts automatically when you sign in.' -ForegroundColor Green
Write-Host 'Open the dashboard any time from the Start Menu or Desktop shortcut, or at http://127.0.0.1:8765'
