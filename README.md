# SoundTracker

See which apps on your Windows PC are using your **speakers, microphone and camera**, live and over time,
in a local dashboard at http://127.0.0.1:8765.

Windows only shows a small "mic in use" icon. SoundTracker tells you *which* app it is, how long it
has been using it, and whether that app looks trustworthy.

## Install

All commands in this README are for **PowerShell**: open the Start menu, type `PowerShell`, and open it.
(They won't work in Command Prompt.) Then paste:

```powershell
irm https://raw.githubusercontent.com/coolsumesh/soundtracker/main/install.ps1 | iex
```

The installer:

1. Finds a stable 64-bit Python 3.10+, or installs Python 3.12 for your user with `winget` if there isn't one.
2. Downloads SoundTracker to `%LOCALAPPDATA%\SoundTracker` and sets up its own Python environment there.
3. Adds **SoundTracker** shortcuts to the Start Menu and Desktop, and to your Startup folder so it runs at every sign-in.
4. Starts SoundTracker in the background and opens the dashboard in your browser.

Run the same command again to update. Your usage history is kept.

If `winget` isn't available (some work PCs, Windows LTSC/Server, or a brand-new PC whose Store hasn't
finished setting up), install 64-bit Python from https://www.python.org/downloads/ first, then run the command again.

To uninstall (this also deletes the usage history):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\SoundTracker\uninstall.ps1"
```

## Running in the background

SoundTracker is meant to run all the time so it catches every use of your speakers, mic and camera.

- **It runs with no window.** Closing the browser tab does *not* stop it; it keeps monitoring and logging.
- **It starts automatically when you sign in**, in the background, without opening the browser.
  It runs as you (no admin rights), which it needs to see your apps' audio.
- **To look at it**, use the Start Menu or Desktop shortcut, or go to http://127.0.0.1:8765.
  If it's already running, the shortcut just opens the dashboard; it never starts a second copy.

Check whether it's running (prints the process ID, or nothing if it isn't running):

```powershell
Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | Select-Object OwningProcess
```

Stop it (until you next sign in or click the shortcut):

```powershell
Get-NetTCPConnection -LocalPort 8765 -State Listen | ForEach-Object { Stop-Process -Id $_.OwningProcess }
```

Turn off starting at sign-in (the shortcut on the Desktop and Start Menu keeps working):

```powershell
Remove-Item "$([Environment]::GetFolderPath('Startup'))\SoundTracker.lnk"
```

To turn it back on, run the install command again.

(This applies to the installed version. If you run it from source, it only runs while you keep it running.)

## What the dashboard shows

**Live**
- Every app using the speakers, mic or camera right now, with its icon, the device it is using, how long
  it has been using it and a live audio level.
- **Security checks** on each app: who digitally signed it, plus warnings if it is unsigned, runs from
  an unusual folder (like Temp or Downloads), or pretends to be a well-known app (e.g. a `chrome.exe`
  that isn't signed by Google or isn't in Chrome's folder).
- **Headset call mode**: tells you when an app opens a Bluetooth headset's mic, which switches the headset
  from stereo music quality into low-quality "hands-free" call mode.
- A feed of recent start/stop events, filterable by speaker, mic or camera, and total usage per app since
  SoundTracker started.
- Optional **desktop notifications** (bell button) when the mic or camera is used, a headset enters call
  mode, or a suspicious app appears.

**History**
- A timeline, top apps and busiest hours for any day.
- Combines SoundTracker's own log (`usage.csv`) with what Windows itself recorded: the privacy record
  behind the "mic/camera in use" icon and the audio playback event log. You get some history even from
  before SoundTracker was installed.

## How it works

SoundTracker only reads what Windows already exposes. It doesn't install drivers or hook into other apps.

- **Audio sessions (WASAPI)**: each app playing or recording audio, per device, with its level.
- **Windows privacy record (ConsentStore registry)**: the same data that drives the taskbar mic/camera icon.
  It also catches apps that don't show up as normal audio sessions, plus all camera use.
- **Authenticode signatures** checked with PowerShell's `Get-AuthenticodeSignature`.

Everything stays on your PC. The dashboard only listens on `127.0.0.1` unless you choose otherwise.

## Running from source

You need **Git** and a **64-bit Python 3.10+**. If you don't have them, install both with:

```powershell
winget install --id Git.Git
winget install --id Python.Python.3.12
```

Then open a **new** terminal so they're on your PATH. Check with `git --version` and `py -0p`
(`py` is the Python launcher that the python.org installer adds; `py -0p` lists the Pythons you have).
If `py` isn't found, use `python` instead of `py -3.12` below.

```powershell
git clone https://github.com/coolsumesh/soundtracker
cd soundtracker
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python webui.py --open --log usage.csv
```

`.venv` is a private Python environment for SoundTracker, created and filled by the commands above.
There's nothing in it to configure. You only need the setup steps once; after that, start SoundTracker with the
last command or by double-clicking `SoundTracker.cmd`.

`webui.py` options:

| Option | Default | Meaning |
|---|---|---|
| `--open` | off | Open the dashboard in the browser (just opens it if already running) |
| `--log CSV` | none | Also append events to this CSV file (needed for the History view to show SoundTracker's own data) |
| `--port` | 8765 | Port for the dashboard |
| `--host` | 127.0.0.1 | Use `0.0.0.0` to view it from other devices on your network |
| `--interval` | 0.5 | Speaker check interval, seconds |
| `--mic-interval` | 0.1 | Mic and camera check interval, seconds |

There is also a console tool, `soundtracker.py`:

```powershell
python soundtracker.py            # one-off snapshot
python soundtracker.py --watch    # refresh every second
python soundtracker.py --track --log usage.csv   # print/log start and stop events
```

## Requirements

Windows 10 or 11, PowerShell (built into Windows), and 64-bit Python 3.10+ (the installer gets Python for you).
Python packages, installed automatically: `pycaw`, `psutil`, `comtypes`.
