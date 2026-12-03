"""Local web dashboard for live speaker/mic/camera usage per process.

Usage:
    python webui.py                      # http://127.0.0.1:8765
    python webui.py --port 9000 --log usage.csv
"""

import argparse
import base64
import calendar
import ctypes
import csv
import json
import os
import queue
import re
import subprocess
import threading
import time
import webbrowser
import winreg
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from ctypes import wintypes
from urllib.parse import parse_qs, urlparse

import comtypes
import psutil
from comtypes import CLSCTX_ALL
from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
from pycaw.api.endpointvolume import IAudioMeterInformation
from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.constants import CLSID_MMDeviceEnumerator, DEVICE_STATE, AudioSessionState, EDataFlow
from pycaw.utils import AudioUtilities

from soundtracker import CONSENT_STORE, process_name

PAGE = Path(__file__).with_name("webui.html")
NO_WINDOW = subprocess.CREATE_NO_WINDOW

# Bluetooth Hands-Free (111E) and Headset (1108) profile UUIDs, as they appear in the endpoint's BTHENUM id.
HANDSFREE_UUIDS = ("0000111E", "00001108")

# Windows privacy record ("ConsentStore"): per-user and system-wide copies, per capability.
PRIVACY_CAPABILITIES = {"MIC": "microphone", "CAMERA": "webcam"}
PRIVACY_HIVES = ((winreg.HKEY_CURRENT_USER, "user"), (winreg.HKEY_LOCAL_MACHINE, "system"))
PRIVACY_DEVICE = "Windows privacy record"

PLAYBACK_LOG = "Microsoft-Windows-Audio/PlaybackManager"

FRIENDLY_APPS = {
    "Microsoft.ZuneMusic": "Media Player",
    "Microsoft.Windows.ShellExperienceHost": "Windows Shell",
    "Microsoft.WindowsSoundRecorder": "Sound Recorder",
    "Microsoft.WindowsCamera": "Camera",
}

ICON_SCRIPT = (
    "Add-Type -AssemblyName System.Drawing;"
    "$ms = New-Object IO.MemoryStream;"
    "[Drawing.Icon]::ExtractAssociatedIcon($env:ICON_PATH).ToBitmap().Save($ms, [Drawing.Imaging.ImageFormat]::Png);"
    "[Convert]::ToBase64String($ms.ToArray())"
)

SIGNATURE_SCRIPT = (
    "$s = Get-AuthenticodeSignature -LiteralPath $env:SIG_PATH;"
    "[pscustomobject]@{status=[string]$s.Status; subject=[string]$s.SignerCertificate.Subject} | ConvertTo-Json -Compress"
)

_windir = os.environ.get("WINDIR", r"C:\Windows")
_program_files = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
_local = os.environ.get("LOCALAPPDATA", "")

# Well-known names that malware likes to borrow: who must have signed them, and where they may live (None = anywhere).
KNOWN_APPS = {
    "chrome.exe": ("Google", [os.path.join(p, "Google", "Chrome") for p in _program_files] + [os.path.join(_local, "Google", "Chrome")]),
    "msedge.exe": ("Microsoft", [os.path.join(p, "Microsoft", "Edge") for p in _program_files]),
    "msedgewebview2.exe": ("Microsoft", [os.path.join(p, "Microsoft", "EdgeWebView") for p in _program_files]),
    "firefox.exe": ("Mozilla", [os.path.join(p, "Mozilla Firefox") for p in _program_files]),
    "svchost.exe": ("Microsoft", [_windir]),
    "explorer.exe": ("Microsoft", [_windir]),
    "RuntimeBroker.exe": ("Microsoft", [_windir]),
    "audiodg.exe": ("Microsoft", [_windir]),
    "sihost.exe": ("Microsoft", [_windir]),
    "rundll32.exe": ("Microsoft", [_windir]),
    "ms-teams.exe": ("Microsoft", None),
    "Teams.exe": ("Microsoft", None),
    "Zoom.exe": ("Zoom", None),
    "Discord.exe": ("Discord", None),
    "steam.exe": ("Valve", None),
    "steamwebhelper.exe": ("Valve", None),
    "Spotify.exe": ("Spotify", None),
}

# Folders where legitimate apps rarely run from, but downloaded or dropped malware often does.
SUSPICIOUS_DIRS = {
    "temp folder": os.environ.get("TEMP", ""),
    "Downloads": os.path.join(os.path.expanduser("~"), "Downloads"),
    "Public user folder": os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public")),
    "Recycle Bin": "$Recycle.Bin",
}


class SessionReader:
    """Lists active audio sessions like soundtracker.audio_sessions(), but fast enough to run 10x a second:
    the device enumerator, session managers, device names and process names are cached."""

    def __init__(self):
        self.enumerator = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        self.devices = {}  # device id -> (name, session manager)
        self.names = {}  # pid -> process name

    def sessions(self, flow):
        """Yield (device_name, pid, process_name, peak) for active sessions on all active endpoints of a flow."""
        collection = self.enumerator.EnumAudioEndpoints(flow.value, DEVICE_STATE.ACTIVE.value)
        for i in range(collection.GetCount()):
            device = collection.Item(i)
            dev_id = device.GetId()
            if dev_id not in self.devices:
                manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
                self.devices[dev_id] = (AudioUtilities.CreateDevice(device).FriendlyName, manager)
            name, manager = self.devices[dev_id]
            sessions = manager.GetSessionEnumerator()
            for j in range(sessions.GetCount()):
                control = sessions.GetSession(j).QueryInterface(IAudioSessionControl2)
                if control.GetState() != AudioSessionState.Active:
                    continue
                pid = control.GetProcessId()
                if pid not in self.names:
                    self.names[pid] = process_name(pid)
                yield name, pid, self.names[pid], control.QueryInterface(IAudioMeterInformation).GetPeakValue()


_advapi32 = ctypes.WinDLL("advapi32")
_kernel32 = ctypes.WinDLL("kernel32")
_advapi32.RegNotifyChangeKeyValue.argtypes = [wintypes.HANDLE, wintypes.BOOL, wintypes.DWORD, wintypes.HANDLE, wintypes.BOOL]
_kernel32.CreateEventW.restype = wintypes.HANDLE
_kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
REG_NOTIFY_FLAGS = 0x1 | 0x4 | 0x10000000  # subkey added/removed | value changed | thread agnostic


class RegistryWatch:
    """Tells us when anything in the privacy record changed, so it's only re-read when needed.

    Falls back to re-reading every few seconds if Windows refuses the change notification."""

    FALLBACK_SECONDS = 5

    def __init__(self):
        self.watches = []  # [key, event, armed]
        self.last_read = 0
        for hive, _ in PRIVACY_HIVES:
            try:
                key = winreg.OpenKey(hive, CONSENT_STORE, 0, winreg.KEY_NOTIFY)
            except OSError:
                continue
            event = _kernel32.CreateEventW(None, False, True, None)  # auto-reset, starts signaled so we read once
            self.watches.append([key, event, True])

    def changed(self):
        hit = time.time() - self.last_read > self.FALLBACK_SECONDS and not all(w[2] for w in self.watches)
        for watch in self.watches:
            key, event, _ = watch
            if _kernel32.WaitForSingleObject(event, 0) == 0:  # signaled
                hit = True
                watch[2] = _advapi32.RegNotifyChangeKeyValue(key.handle, True, REG_NOTIFY_FLAGS, event, True) == 0
        if hit:
            self.last_read = time.time()
        return hit or not self.watches


def _under(path, folder):
    return bool(folder) and path.lower().startswith(folder.lower().rstrip("\\") + "\\")


def verify_exe(exe):
    """Check where an exe lives and who signed it. Returns {path, signer, status, issues, level}."""
    result = {"path": exe, "signer": None, "status": None, "issues": [], "level": "ok"}
    name = os.path.basename(exe)
    issues = result["issues"]

    if "\\WindowsApps\\" in exe:
        # Store apps are verified as a signed package when installed; their exes usually carry no own signature.
        result.update(status="Store app", signer="Microsoft Store package")
        return result

    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", SIGNATURE_SCRIPT],
            env={**os.environ, "SIG_PATH": exe}, capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW,
        )
        sig = json.loads(out.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, ValueError):
        sig = {}
    status = sig.get("status") or "Unknown"
    subject = sig.get("subject") or ""
    org = re.search(r'O="?([^,"]+)', subject) or re.search(r'CN="?([^,"]+)', subject)
    result.update(status=status, signer=org.group(1).strip() if org else None)

    if status == "NotSigned":
        issues.append(("warn", "Not digitally signed"))
    elif status not in ("Valid", "Unknown"):
        issues.append(("danger", f"Signature problem: {status}"))
    for label, folder in SUSPICIOUS_DIRS.items():
        if (folder.startswith("$") and folder.lower() in exe.lower()) or _under(exe, folder):
            issues.append(("warn", f"Runs from the {label}"))

    known = next((v for k, v in KNOWN_APPS.items() if k.lower() == name.lower()), None)
    if known:
        signer, places = known
        if status == "Valid" and signer.lower() not in subject.lower():
            issues.append(("danger", f"Named {name} but signed by {result['signer'] or 'someone else'}, not {signer}"))
        if places and not any(_under(exe, p) for p in places):
            issues.append(("danger", f"{name} running from an unexpected location"))

    levels = [lvl for lvl, _ in issues]
    result["level"] = "danger" if "danger" in levels else "warn" if levels else "ok"
    result["issues"] = [text for _, text in issues]
    return result


def handsfree_mics():
    """Return {capture device name: headset label} for mics that are Bluetooth Hands-Free endpoints.

    Opening one of these switches the headset out of stereo (A2DP) into low-quality call mode.
    """
    result = {}
    for device in AudioUtilities.GetAllDevices(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value):
        values = [v.upper() for v in device.properties.values() if isinstance(v, str)]
        if any("BTHENUM" in v and any(u in v for u in HANDSFREE_UUIDS) for v in values):
            name = device.FriendlyName
            label = re.search(r"\((.+)\)", name)
            result[name] = label.group(1) if label else name
    return result


def packaged_logo(exe_path):
    """For Store (WindowsApps) apps, return the package's own logo PNG, which is nicer than the exe icon."""
    exe = Path(exe_path)
    package = next((p for p in exe.parents if (p / "AppxManifest.xml").exists()), None)
    if not package or "WindowsApps" not in exe.parts:
        return None
    try:
        manifest = (package / "AppxManifest.xml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = re.search(r'Square44x44Logo="([^"]+)"', manifest) or re.search(r"<Logo>([^<]+)</Logo>", manifest)
    if not match:
        return None
    logo = package / match.group(1).replace("\\", "/")
    # The manifest names e.g. Assets\Logo.png; the files on disk are scale/targetsize variants of it.
    variants = list(logo.parent.glob(f"{logo.stem}*{logo.suffix}"))
    if not variants:
        return None
    best = max(variants, key=lambda p: ("unplated" in p.name, "targetsize-48" in p.name, p.stat().st_size))
    try:
        return best.read_bytes()
    except OSError:
        return None


def extract_icon(exe_path):
    """Return the exe's icon as PNG bytes, or None if it can't be read."""
    logo = packaged_logo(exe_path)
    if logo:
        return logo
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ICON_SCRIPT],
            env={**os.environ, "ICON_PATH": exe_path},
            capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW,
        )
        return base64.b64decode(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def app_name(package_id):
    """'5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App' -> 'WhatsAppDesktop'."""
    base = package_id.split("!")[0].split("_")[0]
    parts = base.split(".")
    if len(parts) > 1 and re.fullmatch(r"[0-9A-F]{6,}", parts[0]):
        parts = parts[1:]
    base = ".".join(parts)
    return FRIENDLY_APPS.get(base, base)


def privacy_records(capability):
    """Every app in the Windows privacy record for a capability, from the user's and the system-wide copy.

    Each record: id, scope ("user"/"system"), name, path (desktop apps), package (Store apps),
    start and stop as epoch seconds; stop is None while the app is using it right now.
    """
    def epoch(filetime):
        return filetime / 1e7 - 11644473600

    records = []
    for hive, scope in PRIVACY_HIVES:
        for path, packaged in ((rf"{CONSENT_STORE}\{capability}", True), (rf"{CONSENT_STORE}\{capability}\NonPackaged", False)):
            try:
                key = winreg.OpenKey(hive, path)
            except OSError:
                continue
            with key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    sub = winreg.EnumKey(key, i)
                    if sub == "NonPackaged":
                        continue
                    try:
                        with winreg.OpenKey(key, sub) as app:
                            start = winreg.QueryValueEx(app, "LastUsedTimeStart")[0]
                            stop = winreg.QueryValueEx(app, "LastUsedTimeStop")[0]
                    except OSError:
                        continue
                    if not start:
                        continue
                    exe = None if packaged else sub.replace("#", "\\")
                    records.append({
                        "id": sub, "scope": scope,
                        "name": app_name(sub) if packaged else os.path.basename(exe),
                        "path": exe, "package": sub.split("_")[0] if packaged else None,
                        "start": epoch(start), "stop": epoch(stop) if stop else None,
                    })
    return records


def playback_log_records():
    """Stream start/stop pairs from the Windows Audio PlaybackManager event log: [(name, start, end)]."""
    try:
        out = subprocess.run(
            ["wevtutil", "qe", PLAYBACK_LOG, "/q:*[System[(EventID=24 or EventID=25)]]", "/f:xml"],
            capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    records, open_streams = [], {}
    for event in out.split("</Event>"):
        m = re.search(r"<EventID>(\d+)</EventID>.*?SystemTime='([^'.]+).*?<Data Name='AppId'>([^<]*)</Data><Data Name='PID'>(\d+)", event, re.S)
        if not m:
            continue
        event_id, utc, app, pid = m.groups()
        t = calendar.timegm(time.strptime(utc, "%Y-%m-%dT%H:%M:%S"))
        if event_id == "24":
            open_streams[(app, pid)] = t
        elif (app, pid) in open_streams:
            records.append((app_name(app), open_streams.pop((app, pid)), t))
    return records


_windows_cache = {"at": 0, "rows": []}


def windows_rows():
    """Windows' own records as history rows (same shape as CSV rows), refreshed at most every 30 seconds."""
    if time.time() - _windows_cache["at"] < 30:
        return _windows_cache["rows"]
    rows = []

    def add(kind, name, device, start, end):
        stamp = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
        base = {"device_type": kind, "process": name, "device": device, "source": "windows"}
        rows.append({**base, "timestamp": stamp(start), "t": start, "event": "START", "duration_s": "", "live": end is None})
        if end is not None:
            rows.append({**base, "timestamp": stamp(end), "t": end, "event": "STOP", "duration_s": str(round(end - start))})

    for kind, capability in PRIVACY_CAPABILITIES.items():
        for rec in privacy_records(capability):
            device = PRIVACY_DEVICE + (" (system-wide)" if rec["scope"] == "system" else "")
            add(kind, rec["name"], device, rec["start"], rec["stop"])
    for name, start, end in playback_log_records():
        add("SPEAKER", name, "Windows playback log", start, end)
    _windows_cache.update(at=time.time(), rows=rows)
    return rows


def read_history(log_path, date=None):
    """Events from the CSV log plus Windows' own records, optionally limited to one YYYY-MM-DD day, newest first."""
    rows = []
    has_log = bool(log_path) and Path(log_path).exists()
    if has_log:
        with open(log_path, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:  # epoch seconds, so the browser never re-interprets the local timestamp text
            r["t"] = time.mktime(time.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S"))
            r["source"] = "soundtracker"
    rows += windows_rows()
    dates = sorted({r["timestamp"][:10] for r in rows}, reverse=True)
    if date:
        rows = [r for r in rows if r["timestamp"].startswith(date)]
    rows.sort(key=lambda r: r["t"], reverse=True)
    return {
        "file": str(Path(log_path).resolve()) if has_log else None,
        "dates": dates,
        "rows": rows,
    }


class Tracker:
    """Polls audio sessions and the privacy record in a background thread; keeps live state and event history.

    The mic and camera are checked every `mic_interval` seconds; the speakers every `interval`.
    """

    def __init__(self, interval, mic_interval, log_path):
        self.interval = interval
        self.mic_interval = mic_interval
        self.log_path = log_path
        self.lock = threading.Lock()
        self.active = {}  # (kind, name) -> {"devices", "pids", "exes", "peak", "since"}
        self.events = deque(maxlen=1000)
        self.totals = {}  # (kind, name) -> seconds of completed usage
        self.started_at = time.time()
        self.exe_paths = {}  # process name -> exe path, for icons
        self.pid_exe = {}  # pid -> exe path
        self.icons = {}  # process name -> PNG bytes or None
        self.verified = {}  # exe path -> verify_exe() result
        self.verify_queue = queue.Queue()
        self.handsfree = {}  # capture device name -> headset label
        self.known_mics = set()
        self.call_mode = []
        self.privacy_seen = {}  # (scope, kind, id) -> last LastUsedTimeStart
        self.privacy_ready = False
        self.privacy_cache = {}  # kind -> privacy_records(), re-read only when the registry changes
        self.reader = None  # SessionReader, created on the polling thread (COM is per-thread)
        self.watch = None
        self.bursts = []  # (kind, record) uses that started and ended between two polls

    def exe_for(self, pid):
        if pid not in self.pid_exe:
            try:
                self.pid_exe[pid] = psutil.Process(pid).exe()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                self.pid_exe[pid] = None
        return self.pid_exe[pid]

    @staticmethod
    def covered_by_session(rec, kind, *usage_maps):
        """True if a privacy record is the same app as one already seen through its audio session."""
        for usage in usage_maps:
            for (k, name), e in usage.items():
                if k != kind or not e["pids"]:
                    continue
                if name.lower() == rec["name"].lower():
                    return True
                for exe in e["exes"]:
                    if rec["path"] and exe.lower() == rec["path"].lower():
                        return True
                    if rec["package"] and rec["package"].lower() in exe.lower():
                        return True
        return False

    def poll(self, include_speakers):
        usage = {}
        flows = [("MIC", EDataFlow.eCapture)]
        if include_speakers:
            flows.insert(0, ("SPEAKER", EDataFlow.eRender))
        else:  # keep the last speaker reading until the next speaker poll
            usage.update({k: dict(e) for k, e in self.active.items() if k[0] == "SPEAKER"})
        for kind, flow in flows:
            for device, pid, name, peak in self.reader.sessions(flow):
                if pid == 0:
                    continue
                entry = usage.setdefault((kind, name), {"devices": set(), "pids": set(), "exes": set(), "peak": 0.0})
                entry["devices"].add(device)
                entry["pids"].add(pid)
                entry["peak"] = max(entry["peak"], peak)
                exe = self.exe_for(pid)
                if exe:
                    entry["exes"].add(exe)
                    self.exe_paths.setdefault(name, exe)

        if self.watch.changed():
            self.privacy_cache = {kind: privacy_records(cap) for kind, cap in PRIVACY_CAPABILITIES.items()}
        for kind, records in self.privacy_cache.items():
            for rec in records:
                seen_key = (rec["scope"], kind, rec["id"])
                previous = self.privacy_seen.get(seen_key)
                self.privacy_seen[seen_key] = rec["start"]
                if rec["path"]:
                    self.exe_paths.setdefault(rec["name"], rec["path"])
                if rec["stop"] is None:
                    if not self.covered_by_session(rec, kind, usage):
                        entry = usage.setdefault((kind, rec["name"]), {"devices": set(), "pids": set(), "exes": set(), "peak": None})
                        entry["devices"].add(PRIVACY_DEVICE + (" (system-wide)" if rec["scope"] == "system" else ""))
                        if rec["path"]:
                            entry["exes"].add(rec["path"])
                elif self.privacy_ready and rec["start"] != previous:
                    # A new use that already ended: it happened entirely between two polls.
                    if not self.covered_by_session(rec, kind, usage, self.active):
                        self.bursts.append((kind, rec))
        self.privacy_ready = True

        mic_devices = {d for (kind, _), e in usage.items() if kind == "MIC" for d in e["devices"]}
        if mic_devices - self.known_mics:  # only re-read device properties when a new mic shows up
            self.handsfree = handsfree_mics()
            self.known_mics |= mic_devices
        call_mode = {}
        for (kind, name), e in usage.items():
            for device in e["devices"]:
                if kind == "MIC" and device in self.handsfree:
                    mode = call_mode.setdefault(device, {"headset": self.handsfree[device], "device": device, "apps": []})
                    mode["apps"].append(name)
        self.call_mode = list(call_mode.values())
        return usage

    def verification(self, exe):
        if exe not in self.verified:
            self.verified[exe] = {"path": exe, "level": "pending", "issues": [], "signer": None, "status": None}
            self.verify_queue.put(exe)
        return self.verified[exe]

    def verify_worker(self):
        while True:
            exe = self.verify_queue.get()
            self.verified[exe] = verify_exe(exe)

    def icon(self, name):
        if name not in self.icons:
            exe = self.exe_paths.get(name)
            if not exe:
                exe = next((p.info["exe"] for p in psutil.process_iter(["name", "exe"])
                            if p.info["name"] == name and p.info["exe"]), None)
            self.icons[name] = extract_icon(exe) if exe else None
        return self.icons[name]

    def record(self, event, kind, name, devices, duration=None, at=None):
        item = {
            "time": at or time.time(),
            "event": event,
            "kind": kind,
            "process": name,
            "device": ", ".join(sorted(devices)),
            "duration": duration,
        }
        self.events.append(item)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as log:
                if log.tell() == 0:
                    log.write("timestamp,event,device_type,process,device,duration_s\n")
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["time"]))
                dur = "" if duration is None else round(duration)
                log.write(f'{stamp},{event},{kind},{name},"{item["device"]}",{dur}\n')

    def run(self):
        comtypes.CoInitialize()
        self.watch = RegistryWatch()
        last_speakers = 0
        while True:
            began = time.time()
            include_speakers = began - last_speakers >= self.interval
            try:
                if self.reader is None:
                    self.reader = SessionReader()
                usage = self.poll(include_speakers)
            except Exception as exc:  # device changes can briefly break COM enumeration
                print("poll failed:", exc)
                self.reader = None  # rebuild cached devices and session managers on the next poll
                time.sleep(self.interval)
                continue
            if include_speakers:
                last_speakers = began
            now = time.time()
            with self.lock:
                for key, entry in usage.items():
                    if key in self.active:
                        entry["since"] = self.active[key]["since"]
                    else:
                        entry["since"] = now
                        self.record("START", *key, entry["devices"])
                for key in [k for k in self.active if k not in usage]:
                    gone = self.active[key]
                    duration = now - gone["since"]
                    self.totals[key] = self.totals.get(key, 0) + duration
                    self.record("STOP", *key, gone["devices"], duration)
                for kind, rec in self.bursts:
                    devices = {f"{PRIVACY_DEVICE} (short use)"}
                    duration = rec["stop"] - rec["start"]
                    self.record("START", kind, rec["name"], devices, at=rec["start"])
                    self.record("STOP", kind, rec["name"], devices, duration, at=rec["stop"])
                    key = (kind, rec["name"])
                    self.totals[key] = self.totals.get(key, 0) + duration
                    if rec["path"]:
                        self.verification(rec["path"])
                self.bursts = []
                self.active = usage
            time.sleep(max(0.0, self.mic_interval - (time.time() - began)))

    def snapshot(self):
        now = time.time()
        with self.lock:
            active = []
            for (kind, name), e in self.active.items():
                checks = [self.verification(x) for x in sorted(e["exes"])]
                active.append({
                    "kind": kind,
                    "process": name,
                    "devices": sorted(e["devices"]),
                    "pids": sorted(e["pids"]),
                    "peak": e["peak"],
                    "since": e["since"],
                    "checks": checks,
                })
            totals = dict(self.totals)
            for key, e in self.active.items():
                totals[key] = totals.get(key, 0) + now - e["since"]
            return {
                "now": now,
                "started_at": self.started_at,
                "active": active,
                "call_mode": self.call_mode,
                "events": sorted(self.events, key=lambda e: e["time"], reverse=True)[:300],
                "totals": sorted(
                    ({"kind": k, "process": n, "seconds": s} for (k, n), s in totals.items()),
                    key=lambda t: -t["seconds"],
                ),
            }


def make_handler(tracker):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            cache = "no-store"
            if url.path == "/api/icon":
                png = tracker.icon(parse_qs(url.query).get("name", [""])[0])
                if not png:
                    self.send_error(404)
                    return
                body, ctype, cache = png, "image/png", "max-age=86400"
            elif url.path == "/api/state":
                body, ctype = json.dumps(tracker.snapshot()).encode(), "application/json"
            elif url.path == "/api/history":
                date = parse_qs(url.query).get("date", [None])[0]
                body, ctype = json.dumps(read_history(tracker.log_path, date)).encode(), "application/json"
            elif url.path in ("/", "/index.html"):
                body, ctype = PAGE.read_bytes(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # keep the console quiet; the page polls constantly

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1", help="bind address (use 0.0.0.0 to allow other devices)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--interval", type=float, default=0.5, help="speaker poll interval in seconds")
    parser.add_argument("--mic-interval", type=float, default=0.1, help="mic and camera poll interval in seconds")
    parser.add_argument("--log", metavar="CSV", help="also append events to this CSV file")
    parser.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    args = parser.parse_args()
    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}"

    tracker = Tracker(args.interval, args.mic_interval, args.log)
    # Without this, Windows lets a second copy bind the same port and silently share requests with the first.
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        server = ThreadingHTTPServer((args.host, args.port), make_handler(tracker))
    except OSError:
        if args.open:  # already running (e.g. launched again from the shortcut): just show it
            webbrowser.open(url)
            return
        raise SystemExit(f"Port {args.port} is already in use. Is SoundTracker already running? "
                         f"Open http://{args.host}:{args.port} or stop the other copy first.")
    threading.Thread(target=tracker.run, daemon=True).start()
    threading.Thread(target=tracker.verify_worker, daemon=True).start()
    print(f"SoundTracker dashboard: http://{args.host}:{args.port}  (Ctrl+C to stop)")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
