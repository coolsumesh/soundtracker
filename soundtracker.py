"""Detect which processes are currently using the speakers (render) and microphone (capture).

Two sources are combined:
  1. WASAPI audio sessions on every active render/capture endpoint (per-process, with peak level).
  2. The Windows privacy ConsentStore registry, which is what drives the taskbar "mic in use"
     indicator. It also catches apps that don't show up as shared-mode sessions.

Usage:
    python soundtracker.py            # one-shot snapshot
    python soundtracker.py --watch    # refresh every second
    python soundtracker.py --all      # include idle (inactive) sessions too
    python soundtracker.py --track    # live log of which process starts/stops using audio
    python soundtracker.py --track --log usage.csv
"""

import argparse
import os
import time
import winreg

import comtypes
import psutil
from comtypes import CLSCTX_ALL
from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
from pycaw.api.endpointvolume import IAudioMeterInformation
from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
from pycaw.constants import CLSID_MMDeviceEnumerator, DEVICE_STATE, EDataFlow, AudioSessionState
from pycaw.utils import AudioUtilities

CONSENT_STORE = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"


def process_name(pid):
    if pid == 0:
        return "System Sounds"
    try:
        return psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return f"<pid {pid}>"


def audio_sessions(flow, include_inactive=False):
    """Yield (device_name, pid, process_name, state, peak) for sessions on all active endpoints."""
    enumerator = comtypes.CoCreateInstance(
        CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER
    )
    devices = enumerator.EnumAudioEndpoints(flow.value, DEVICE_STATE.ACTIVE.value)
    for i in range(devices.GetCount()):
        device = devices.Item(i)
        device_name = AudioUtilities.CreateDevice(device).FriendlyName
        manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
        manager = manager.QueryInterface(IAudioSessionManager2)
        sessions = manager.GetSessionEnumerator()
        for j in range(sessions.GetCount()):
            control = sessions.GetSession(j).QueryInterface(IAudioSessionControl2)
            state = control.GetState()
            if state != AudioSessionState.Active and not include_inactive:
                continue
            pid = control.GetProcessId()
            peak = control.QueryInterface(IAudioMeterInformation).GetPeakValue()
            yield device_name, pid, process_name(pid), AudioSessionState(state).name, peak


def consent_store_in_use(capability):
    """Return app identifiers the privacy registry reports as currently using `capability`.

    An entry is in use when LastUsedTimeStart is set and LastUsedTimeStop is 0.
    """
    in_use = []

    def scan(key_path, packaged):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path)
        except FileNotFoundError:
            return
        with key:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                if sub == "NonPackaged":
                    continue
                try:
                    with winreg.OpenKey(key, sub) as app:
                        start, _ = winreg.QueryValueEx(app, "LastUsedTimeStart")
                        stop, _ = winreg.QueryValueEx(app, "LastUsedTimeStop")
                except FileNotFoundError:
                    continue
                if start and stop == 0:
                    # Non-packaged apps store their exe path with '#' in place of '\'.
                    in_use.append(sub if packaged else os.path.basename(sub.replace("#", "\\")))

    base = rf"{CONSENT_STORE}\{capability}"
    scan(base, packaged=True)
    scan(rf"{base}\NonPackaged", packaged=False)
    return in_use


def print_snapshot(include_inactive):
    for label, flow in (("SPEAKERS (output)", EDataFlow.eRender), ("MICROPHONE (input)", EDataFlow.eCapture)):
        print(f"== {label} ==")
        rows = list(audio_sessions(flow, include_inactive))
        if not rows:
            print("  (no active sessions)")
        for device, pid, name, state, peak in rows:
            meter = "#" * int(peak * 20)
            print(f"  {name:<28} pid={pid:<6} {state:<8} peak={peak:4.2f} {meter:<20} [{device}]")
        print()

    print("== MICROPHONE in use (privacy indicator) ==")
    apps = consent_store_in_use("microphone")
    print("  " + ("\n  ".join(apps) if apps else "(none)"))


def active_usage():
    """Return {(kind, process_name): device} for everything currently using the speakers or mic."""
    usage = {}
    for kind, flow in (("SPEAKER", EDataFlow.eRender), ("MIC", EDataFlow.eCapture)):
        for device, pid, name, _, _ in audio_sessions(flow):
            if pid != 0:
                usage[(kind, name)] = device
    for name in consent_store_in_use("microphone"):
        usage.setdefault(("MIC", name), "privacy indicator")
    return usage


def track(interval, log_path):
    """Print a timestamped event whenever a process starts or stops using the speakers or mic."""
    log = open(log_path, "a", encoding="utf-8") if log_path else None
    if log and log.tell() == 0:
        log.write("timestamp,event,device_type,process,device,duration_s\n")

    def emit(event, kind, name, device, duration=None):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        extra = f"  ({duration:.0f}s)" if duration is not None else ""
        print(f"{stamp}  {event:<5} {kind:<7} {name:<28} [{device}]{extra}", flush=True)
        if log:
            log.write(f"{stamp},{event},{kind},{name},{device},{'' if duration is None else round(duration)}\n")
            log.flush()

    print(f"Tracking speaker/mic usage every {interval}s (Ctrl+C to stop)\n")
    started = {}  # (kind, name) -> (device, start_time)
    try:
        while True:
            now = time.time()
            current = active_usage()
            for key, device in current.items():
                if key not in started:
                    started[key] = (device, now)
                    emit("START", *key, device)
            for key in [k for k in started if k not in current]:
                device, began = started.pop(key)
                emit("STOP", *key, device, now - began)
            time.sleep(interval)
    finally:
        now = time.time()
        for key, (device, began) in started.items():
            emit("STOP", *key, device, now - began)
        if log:
            log.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--watch", action="store_true", help="refresh continuously")
    parser.add_argument("--track", action="store_true", help="log start/stop events as processes use audio")
    parser.add_argument("--log", metavar="CSV", help="with --track, also append events to this CSV file")
    parser.add_argument("--interval", type=float, default=1.0, help="refresh interval in seconds")
    parser.add_argument("--all", action="store_true", help="include inactive sessions")
    args = parser.parse_args()

    comtypes.CoInitialize()
    try:
        if args.track:
            track(args.interval, args.log)
            return
        if not args.watch:
            print_snapshot(args.all)
            return
        while True:
            os.system("cls")
            print(time.strftime("%H:%M:%S"), "(Ctrl+C to stop)\n")
            print_snapshot(args.all)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        comtypes.CoUninitialize()


if __name__ == "__main__":
    main()
