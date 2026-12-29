"""`python -m remotecam check` (check-camera.bat): why doesn't a meeting app show the RemoteCam picture, or hear its
sound? Windows only.

Checks, in order: OBS's camera driver, the receiver, the picture an app actually gets from the camera, Windows'
camera privacy switches, Media Foundation on Windows Server; then the sound: the Windows Audio service, VB-CABLE,
the microphone privacy switches and whether sound arrives on the virtual microphone; last, whether Chrome / Edge
list the camera and the microphone. Nothing here opens a real webcam or microphone.
"""
import http.server
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from . import protocol as P

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")  # no OpenCV warnings in the report

OBS_CLSID = "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"
CAMERA = "OBS Virtual Camera"
_results = []


def _report(state, title, fix=None):
    tag = {True: "[ OK ]", False: "[FAIL]", None: "[WARN]"}[state]
    print(f"{tag} {title}")
    if fix:
        for line in fix.splitlines():
            print(f"       {line}")
    _results.append(state)


def _reg_value(root, path, name="", view=0):
    import winreg
    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_READ | view) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def _obs_dir():
    import winreg
    return _reg_value(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio") or r"C:\Program Files\obs-studio"


def check_driver():
    import winreg
    dll64 = _reg_value(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{OBS_CLSID}\InprocServer32",
                       view=winreg.KEY_WOW64_64KEY)
    dll32 = _reg_value(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{OBS_CLSID}\InprocServer32",
                       view=winreg.KEY_WOW64_32KEY)
    fix = ("Run the OBS Studio installer again, or in an administrator command prompt run:\n"
           f"  \"{os.path.join(_obs_dir(), 'data', 'obs-plugins', 'win-dshow', 'virtualcam-install.bat')}\"\n"
           "then restart the browser / meeting app.")
    if dll64 and os.path.exists(dll64):
        _report(True, "OBS Virtual Camera driver is installed (64-bit)")
    else:
        _report(False, "OBS Virtual Camera driver is not installed (64-bit)", fix)
    if not (dll32 and os.path.exists(dll32)):
        _report(None, "OBS Virtual Camera driver is missing for 32-bit apps (only matters for old 32-bit apps)", fix)


def _session_id(pid=None):
    import ctypes
    sid = ctypes.c_ulong()
    if ctypes.windll.kernel32.ProcessIdToSessionId(pid or os.getpid(), ctypes.byref(sid)):
        return sid.value
    return None


def _processes(name):
    """[(pid, session id, command line)] of running processes with this image name."""
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
          "ForEach-Object { '{0}|{1}|{2}' -f $_.ProcessId, $_.SessionId, $_.CommandLine }" % name)
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                             text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.strip().split("|", 2)
        if len(parts) == 3 and parts[0].isdigit():
            rows.append((int(parts[0]), int(parts[1]) if parts[1].isdigit() else None, parts[2]))
    return rows


def _receivers():
    """Running receivers as [(session id, port)]. A receiver shows up as two python.exe processes (the venv
    launcher and the interpreter); both have the same session and command line, so duplicates are dropped."""
    import re
    found = set()
    for _pid, session, cmd in _processes("python.exe") + _processes("pythonw.exe"):  # pythonw: background mode
        if re.search(r"-m\s+remotecam\s+receive\b", cmd or ""):
            m = re.search(r"--port[ =](\d+)", cmd)
            found.add((session, int(m.group(1)) if m else P.DEFAULT_PORT))
    return sorted(found, key=lambda r: (r[0] is None, r))


def check_obs_running():
    if any(True for _ in _processes("obs64.exe")):
        _report(None, "OBS Studio is open",
                "Close OBS. If its own virtual camera is on, it takes the camera from RemoteCam (and the\n"
                "receiver can't start). RemoteCam doesn't need OBS to be open.")
        return True
    return False


def check_receiver(port):
    """True when a receiver feeds the camera in this session (whether or not it answers on this port).
    Reports where a receiver is when it isn't the expected one."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.sendall(P.MAGIC + os.urandom(16))
            s.settimeout(3)
            ok = s.recv(len(P.MAGIC)) == P.MAGIC
    except OSError:
        ok = False
    here = _session_id()
    running = _receivers()
    if ok:
        others = [r for r in running if r[0] not in (None, here)]
        if others and not any(r[0] == here for r in running):
            _report(False, f"The receiver on port {port} runs in another Windows session (session {others[0][0]}; "
                           f"this is session {here})",
                    "Meeting apps here can't see its picture. Close that receiver and start receive.bat in this\n"
                    "session, where you open the meeting.")
            return False
        _report(True, f"The RemoteCam receiver is running (port {port})")
        return True
    in_session = any(r[0] == here for r in running)
    other_port = [r for r in running if r[1] != port]
    other_session = [r for r in running if r[0] not in (None, here)]
    if other_port:
        _report(None, f"No receiver on port {port}, but one runs with --port {other_port[0][1]}",
                f"Check that port instead:  check-camera.bat --port {other_port[0][1]}\n"
                f"(the sender then needs the same port:  send.bat <vps>:{other_port[0][1]})")
    elif other_session:
        _report(False, f"The receiver runs in another Windows session (session {other_session[0][0]}; "
                       f"this is session {here})",
                "Meeting apps here can't see its picture. Close that receiver and start receive.bat in this\n"
                "session, where you open the meeting.")
    elif running:
        _report(False, f"A receiver is running but doesn't answer on port {port}",
                "It's waiting for the camera or the port. receive-background-status.bat (or the receiver window)\n"
                "shows why, for example OBS Virtual Camera being in use by another program.")
    else:
        _report(False, "The RemoteCam receiver isn't running",
                "Start receive-background-start.bat (runs hidden, and at every sign-in), or receive.bat and\n"
                "keep its window open, then run this check again. The camera only shows your picture while\n"
                "the receiver runs.")
    return in_session


def _looks_like_obs_placeholder(img):
    """True when the picture is OBS's own "camera off" image (the OBS logo on dark blue), however it was scaled.
    Both the colours and the shapes must match, so a plain dark picture doesn't count."""
    try:
        import cv2
        import numpy as np
        ph = cv2.imread(os.path.join(_obs_dir(), "data", "obs-plugins", "win-dshow", "placeholder.png"))
        if ph is None:
            return False
        h, w = img.shape[:2]
        small = (64, 36)

        def shrink(x):
            return cv2.resize(x, small, interpolation=cv2.INTER_AREA).astype(np.float64)

        a = shrink(img)
        candidates = [ph]  # stretched
        ph_h = h * ph.shape[1] // w
        if ph_h <= ph.shape[0]:  # cropped top and bottom to the frame's shape
            y = (ph.shape[0] - ph_h) // 2
            candidates.append(ph[y:y + ph_h])
        else:  # cropped at the sides
            ph_w = w * ph.shape[0] // h
            x = (ph.shape[1] - ph_w) // 2
            candidates.append(ph[:, x:x + ph_w])
        fit_h = ph.shape[0] * w // ph.shape[1]
        if fit_h <= h:  # letterboxed into the frame
            box = np.zeros_like(img)
            y = (h - fit_h) // 2
            box[y:y + fit_h] = cv2.resize(ph, (w, fit_h), interpolation=cv2.INTER_AREA)
            candidates.append(box)
        for c in candidates:
            b = shrink(c)
            if np.abs(a - b).mean() >= 20 or a.std() < 5:
                continue
            corr = np.corrcoef(a.ravel(), b.ravel())[0, 1]
            if corr > 0.85:
                return True
        return False
    except Exception:
        return False


def check_picture(receiver_up, obs_open):
    """Read the camera the way Zoom or Teams would, and say what an app would see."""
    try:
        import cv2
        from pygrabber.dshow_graph import FilterGraph
        names = FilterGraph().get_input_devices()
    except Exception as e:
        _report(None, f"Couldn't list the cameras ({e})")
        return
    if CAMERA not in names:
        _report(False, f"Windows doesn't list \"{CAMERA}\" (cameras: {', '.join(names) or 'none'})",
                "Install OBS Studio, or repair it (see the driver line above).")
        return
    others = [n for n in names if n != CAMERA]
    _report(True, f"Windows lists \"{CAMERA}\"" + (f" (other cameras: {', '.join(others)})" if others else ""))
    cap = cv2.VideoCapture(names.index(CAMERA), cv2.CAP_DSHOW)
    img = None
    if cap.isOpened():
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            ok, frame = cap.read()
            if ok:
                img = frame
    cap.release()
    start_here = "Start receive.bat in this session; the camera only shows your picture while the receiver runs."
    if img is None:
        _report(False, f"Apps can't open \"{CAMERA}\": nothing feeds it in this session",
                start_here if not receiver_up else
                "The receiver may be running in another Windows session or user account. Start receive.bat in\n"
                "this session, where you open the meeting.")
    elif _looks_like_obs_placeholder(img):
        _report(False, f"\"{CAMERA}\" shows OBS's \"camera off\" picture: nothing feeds it",
                start_here + "\nMeet shows the same OBS logo picture until then.")
    elif img.mean() < 3 and img.std() < 3:
        if receiver_up:
            _report(None, f"\"{CAMERA}\" works but shows black: no sender is connected",
                    "Start send.bat on your own computer and check that its window says Live.")
        else:
            _report(False, f"\"{CAMERA}\" shows black, and not from RemoteCam (the receiver isn't running)",
                    "OBS itself is probably feeding it (Start Virtual Camera). Close OBS, then start receive.bat."
                    if obs_open else start_here)
    elif receiver_up:
        _report(True, f"\"{CAMERA}\" shows your picture ({img.shape[1]}x{img.shape[0]})")
    else:
        _report(False, f"\"{CAMERA}\" shows a picture, but it doesn't come from RemoteCam (the receiver isn't running)",
                ("OBS itself is feeding the camera (Start Virtual Camera). Close OBS, then start receive.bat."
                 if obs_open else "Another program is feeding the camera. Close it, then start receive.bat."))


def check_privacy():
    import winreg
    base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam"
    machine = _reg_value(winreg.HKEY_LOCAL_MACHINE, base.replace("Software", "SOFTWARE", 1), "Value")
    user = _reg_value(winreg.HKEY_CURRENT_USER, base, "Value")
    desktop = _reg_value(winreg.HKEY_CURRENT_USER, base + r"\NonPackaged", "Value")
    off = [name for name, v in (("Camera access (for the whole PC)", machine), ("Camera access", user),
                                ("Let desktop apps access your camera", desktop)) if v == "Deny"]
    if off:
        _report(False, "Windows camera privacy is switched off: " + "; ".join(off),
                "Open Settings > Privacy & security > Camera and turn on Camera access and\n"
                "Let desktop apps access your camera. Then restart the browser.")
    else:
        _report(True, "Windows camera privacy allows apps to use cameras")


def check_media_foundation():
    edition = platform.win32_edition() or ""
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    has_mf = os.path.exists(os.path.join(system32, "mfplat.dll"))
    if has_mf:
        _report(True, "Media Foundation is installed")
    elif "server" in edition.lower():
        _report(False, "Media Foundation is missing (Windows Server)",
                "In an administrator PowerShell run:  Install-WindowsFeature Server-Media-Foundation\n"
                "then restart the VPS. Browsers and meeting apps need it for cameras.")
    else:
        _report(False, "Media Foundation is missing",
                "Install the Windows Media Feature Pack (Settings > Apps > Optional features), then restart.")


def check_sound_service():
    try:
        out = subprocess.run(["sc", "query", "Audiosrv"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return True
    if "RUNNING" in out:
        _report(True, "The Windows Audio service is running")
        return True
    _report(False, "The Windows Audio service isn't running (Windows Server turns it off), so there is no sound at all",
            "In an administrator PowerShell run:\n"
            "  Set-Service Audiosrv -StartupType Automatic; Start-Service Audiosrv\n"
            "then start the receiver again.")
    return False


def _cable_driver_installed():
    ps = "Get-CimInstance Win32_SoundDevice | ForEach-Object { $_.Name }"
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             timeout=30).stdout
    except Exception:
        return None
    return "vb-audio virtual cable" in out.lower()


def check_cable():
    """Is there a virtual cable this session can use? Returns (playback device, its microphone) or None."""
    from . import audio as A
    try:
        cable = A.find_cable()
    except A.AudioError as e:
        installed = _cable_driver_installed()
        if installed and A.in_remote_desktop():
            _report(False, "VB-CABLE is installed, but Remote Desktop hides it in this session",
                    A.REMOTE_DESKTOP_NOTE)
        elif installed:
            _report(False, "VB-CABLE is installed, but Windows doesn't list its devices",
                    "Restart the VPS. If that doesn't help, run the VB-CABLE installer again as administrator.")
        else:
            _report(False, "No virtual microphone: VB-CABLE isn't installed",
                    f"Install VB-CABLE (free) from {A.VBCABLE_URL}: unzip it, right-click VBCABLE_Setup_x64.exe >\n"
                    "Run as administrator > Install Driver, restart the VPS, then start the receiver again.\n"
                    "Without it the camera still works, without sound." + ("" if "sound library" not in str(e) else
                                                                           f"\n({e})"))
        return None
    mic = A.cable_microphone(cable)
    if not mic:
        _report(False, f"Windows lists \"{cable}\" but not its recording side, which meeting apps use",
                "Open Sound settings > More sound settings > Recording, right-click > Show disabled devices,\n"
                "and enable \"CABLE Output\".")
        return None
    _report(True, f"Windows lists the virtual microphone \"{mic}\"")
    if A.default_output_is(cable):
        _report(None, f"\"{cable}\" is also Windows' default speaker, so the meeting's own sound would go into the "
                      "microphone",
                "In the meeting's settings choose another speaker, or make another output device the default in\n"
                "Windows' sound settings.")
    return cable, mic


def check_microphone_privacy():
    from .audio import PRIVACY_FIX, microphone_blocked
    off = microphone_blocked()
    if off:
        _report(False, "Windows microphone privacy is switched off: " + "; ".join(off),
                PRIVACY_FIX.replace(" and \"Let", "\nand \"Let") + " Then restart the browser.")
        return False
    _report(True, "Windows microphone privacy allows apps to use microphones")
    return True


def check_sound(receiver_up, mic, allowed):
    """Listen to the virtual microphone for 2 seconds, the way a meeting app would."""
    if not (receiver_up and mic and allowed):
        return
    import numpy as np
    from . import audio as A
    got = []
    try:
        stream, _ = A._open("in", mic, lambda data, n, t, status: got.append(int(np.abs(data.astype(np.int32)).max())), A.FRAME)
    except A.AudioError as e:
        _report(None, f"Couldn't listen to \"{mic}\" ({e})")
        return
    time.sleep(2)
    stream.close()
    peak = max(got, default=0)
    if peak > 30:
        _report(True, f"Sound arrives on \"{mic}\" (loudest: {20 * np.log10(peak / 32768):.0f} dB)")
    else:
        _report(None, f"\"{mic}\" is silent: no sound is coming from the sender right now",
                "On your computer, check that the sender window says \"Sound: ...\" and that its status line\n"
                "shows a sound level when you speak (choose the right source when send.bat starts).")


# ---------------------------------------------------------------- deep sound diagnosis (fix-audio.bat)

_SOUND_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$r = @{}
$r.services = @(Get-Service AudioEndpointBuilder, Audiosrv | ForEach-Object {
    @{ name = $_.Name; status = "$($_.Status)"; start = "$($_.StartType)" } })
$r.devices = @(Get-PnpDevice | Where-Object {
    $_.FriendlyName -match 'VB-Audio|Virtual Audio Cable|Voicemeeter' -and $_.Class -ne 'AudioEndpoint' } |
    ForEach-Object { @{ name = $_.FriendlyName; status = "$($_.Status)"; code = [int]$_.ConfigManagerErrorCode;
                        present = [bool]$_.Present } })
$r.endpoints = @(Get-PnpDevice -Class AudioEndpoint | ForEach-Object {
    @{ name = $_.FriendlyName; status = "$($_.Status)"; present = [bool]$_.Present } })
$r.store = @((pnputil /enum-drivers) -match 'vb-audio|vbaudio|vbcable|vbmme').Count
$r | ConvertTo-Json -Depth 4 -Compress
"""

# Device Manager's error codes, in plain words.
_PROBLEMS = {
    1: "it isn't set up correctly", 10: "it can't start", 18: "its driver needs reinstalling",
    22: "it is disabled in Device Manager", 24: "it isn't working or has no driver", 28: "its driver isn't installed",
    31: "Windows can't load its driver", 37: "its driver can't start", 39: "its driver is missing or damaged",
    43: "Windows stopped it after it reported problems", 48: "Windows blocks its driver", 52:
    "Windows can't verify its driver's signature",
}


def _sound_state():
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", _SOUND_PS], capture_output=True, text=True,
                             timeout=90).stdout
        data = json.loads(out.strip() or "{}")
    except Exception:
        data = {}
    for k in ("services", "devices", "endpoints"):
        v = data.get(k) or []
        data[k] = v if isinstance(v, list) else [v]
    return data


def _is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _fix_services(services):
    """Set both sound services to start automatically and start them (Endpoint Builder first). Needs admin."""
    ps = ("$ErrorActionPreference = 'Stop'; foreach ($n in 'AudioEndpointBuilder', 'Audiosrv') { "
          "Set-Service $n -StartupType Automatic; Start-Service $n }")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60)
    return r.returncode == 0, (r.stderr or "").strip().splitlines()[:1]


def run_sound(fix=False):
    """Why is there no virtual microphone? Says which of the usual reasons it is, and fixes the services."""
    from . import audio as A
    if sys.platform != "win32":
        print("The sound check is for Windows.")
        return 1
    edition = platform.win32_edition() or ""
    session = os.environ.get("SESSIONNAME") or "?"
    print(f"Sound check on Windows {platform.release()} {edition} ({platform.version()}), session \"{session}\""
          f"{' (Remote Desktop)' if A.in_remote_desktop() else ''}, "
          f"{'as administrator' if _is_admin() else 'not as administrator'}.\n")
    state = _sound_state()

    # 1. The two Windows sound services. Without them there is no sound device at all, VB-CABLE included.
    off = [x for x in state["services"] if x.get("status") != "Running" or x.get("start") == "Disabled"]
    if not state["services"]:
        _report(None, "Couldn't read the Windows sound services")
    elif not off:
        _report(True, "The Windows Audio services are running (Audiosrv, AudioEndpointBuilder)")
    elif fix and _is_admin():
        ok, err = _fix_services(off)
        if ok:
            _report(True, "Turned the Windows Audio services on, and set them to start with Windows")
            state = _sound_state()
        else:
            _report(False, "Couldn't turn the Windows Audio services on" + (f": {err[0]}" if err else ""),
                    "Open services.msc, set \"Windows Audio\" and \"Windows Audio Endpoint Builder\" to\n"
                    "Automatic, start both, then restart the VPS.")
    else:
        names = ", ".join(f"{x.get('name')} ({x.get('status')}, {x.get('start')})" for x in off)
        _report(False, f"The Windows Audio services are off: {names}",
                "Run fix-audio.bat: it asks for administrator rights and turns them on. Many VPS images switch\n"
                "them off, and then Windows shows no sound device at all, VB-CABLE included.")

    # 2. The VB-CABLE driver itself, as Device Manager sees it.
    devices = [d for d in state["devices"] if d.get("present")]
    cable = [d for d in devices if "vb-audio virtual cable" in (d.get("name") or "").lower()]
    if cable and all(d.get("code", 0) == 0 for d in cable):
        _report(True, "The VB-CABLE driver is installed and working (Device Manager: \"VB-Audio Virtual Cable\")")
    elif cable:
        d = next(d for d in cable if d.get("code", 0))
        why = _PROBLEMS.get(d["code"], f"Device Manager error code {d['code']}")
        fixes = {22: "Open Device Manager > Sound, video and game controllers > VB-Audio Virtual Cable >\n"
                     "right-click > Enable device.",
                 52: "Install the newest VB-CABLE driver pack from https://vb-audio.com/Cable/ and run Windows\n"
                     "Update, then restart. Don't turn signature checks off."}
        _report(False, f"VB-CABLE is installed, but {why} (code {d['code']})",
                fixes.get(d["code"], "Run VBCABLE_Setup_x64.exe again as administrator: first Remove Driver,\n"
                                     "restart, then Install Driver, and restart again."))
    else:
        staged = state.get("store", 0)
        _report(False, "The VB-CABLE driver isn't installed" +
                (" (its files are on the VPS, but no device was created)" if staged else ""),
                f"1. Download the driver pack from {A.VBCABLE_URL} and unzip ALL of it into a folder\n"
                "   (running the installer from inside the zip fails).\n"
                "2. Right-click VBCABLE_Setup_x64.exe > Run as administrator > Install Driver.\n"
                "3. Restart the VPS, even if the installer doesn't ask. The device only appears after that.\n"
                "If the installer shows an error, run this check again and send its output with the error.")

    # 3. The sound devices it creates: in Windows as a whole, and in this session.
    endpoints = [e for e in state["endpoints"] if e.get("present")]
    system_cable = [e["name"] for e in endpoints if "vb-audio" in (e.get("name") or "").lower()]
    try:
        session_in = [n for n, _ in A.devices("in")]
        session_out = [n for n, _ in A.devices("out")]
    except A.AudioError as e:
        session_in = session_out = []
        _report(False, f"RemoteCam can't use sound here: {e}")
    session_cable = [n for n in session_in + session_out if "vb-audio" in n.lower()]
    told_rdp = False
    if session_cable:
        mic = next((n for n in session_in if "vb-audio virtual cable" in n.lower()), None)
        _report(True, f"This session has the virtual microphone \"{mic or session_cable[0]}\". Restart the receiver "
                      "and it will use it.")
    elif system_cable and A.in_remote_desktop():
        _report(False, "Windows has VB-CABLE's devices (" + ", ".join(system_cable) + "), but Remote Desktop hides "
                       "them from this session", A.REMOTE_DESKTOP_NOTE)
        told_rdp = True
    elif system_cable:
        _report(False, "Windows has VB-CABLE's devices (" + ", ".join(system_cable) + "), but this session doesn't "
                       "see them",
                "Restart the VPS. If they're still missing, open Sound settings > More sound settings,\n"
                "right-click in the Playback and Recording lists > Show disabled devices, and enable the CABLE ones.")
    if not session_cable and not told_rdp and any("remote audio" in n.lower() for n in session_in):
        _report(None, "Without VB-CABLE: Remote Desktop already brings your PC's microphone in as \"Remote Audio\"",
                "Choose \"Remote Audio\" as the microphone in the meeting, and send with --audio off. It needs\n"
                "Remote Desktop Connection > Show Options > Local Resources > Remote audio > Settings >\n"
                "\"Record from this computer\".")
    print("\n       Sound devices this session sees:")
    print("         playback:  " + (", ".join(session_out) or "none"))
    print("         recording: " + (", ".join(session_in) or "none"))
    return 1 if False in _results else 0


def _browsers():
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        ("Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("Chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        ("Chrome", os.path.join(local, r"Google\Chrome\Application\chrome.exe")),
        ("Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("Edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    seen, out = set(), []
    for name, path in candidates:
        if name not in seen and path and os.path.exists(path):
            seen.add(name)
            out.append((name, path))
    return out


_PAGE = b"""<!DOCTYPE html><html><body><script>
(async () => {
  let r;
  try {
    const d = await navigator.mediaDevices.enumerateDevices();
    r = JSON.stringify({video: d.filter(x => x.kind === "videoinput").map(x => x.label),
                        audio: d.filter(x => x.kind === "audioinput").map(x => x.label)});
  } catch (e) { r = JSON.stringify({error: String(e)}); }
  await fetch("/result?" + encodeURIComponent(r));
})();
</script></body></html>"""


def browser_devices(exe, timeout=25):
    """{"video": [...], "audio": [...]}: the cameras and microphones a Chromium browser lists, using a throwaway
    profile that already has camera and microphone permission for a local test page (without permission, browsers
    show only one of each). Nothing is opened."""
    answer, got = [], threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/result?"):
                answer.append(urllib.parse.unquote(self.path.split("?", 1)[1]))
                got.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(_PAGE)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    profile = tempfile.mkdtemp(prefix="remotecam-check-")
    os.makedirs(os.path.join(profile, "Default"))
    with open(os.path.join(profile, "Default", "Preferences"), "w") as f:
        allow = {f"http://127.0.0.1:{port},*": {"setting": 1}}
        json.dump({"profile": {"content_settings": {"exceptions": {
            "media_stream_camera": allow, "media_stream_mic": allow}}}}, f)
    proc = subprocess.Popen([exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                             f"--user-data-dir={profile}", f"http://127.0.0.1:{port}/"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        got.wait(timeout)
    finally:
        proc.kill()
        proc.wait(10)
        srv.shutdown()
        time.sleep(0.5)
        shutil.rmtree(profile, ignore_errors=True)
    if not answer:
        return None
    data = json.loads(answer[0])
    return data if isinstance(data, dict) and "video" in data else None


def check_browsers(mic=None):
    found = _browsers()
    if not found:
        _report(None, "Neither Chrome nor Edge is installed in the usual place; skipped the browser check")
        return
    for name, exe in found:
        seen = browser_devices(exe)
        if seen is None:
            _report(None, f"{name}: couldn't run the browser check")
            continue
        cams = seen["video"]
        if CAMERA in cams:
            _report(True, f"{name} lists \"{CAMERA}\"")
        else:
            _report(False, f"{name} doesn't list \"{CAMERA}\" (it sees: {', '.join(cams) or 'no camera'})",
                    "Fix the lines marked FAIL above, then restart the browser.")
        if mic:
            if any(mic.lower() in label.lower() for label in seen.get("audio", [])):
                _report(True, f"{name} lists the microphone \"{mic}\"")
            else:
                mics = sorted({l for l in seen.get("audio", []) if l and not l.startswith(("Default", "Communications"))})
                _report(False, f"{name} doesn't list \"{mic}\" (it sees: {', '.join(mics) or 'no microphone'})",
                        "Fix the lines marked FAIL above, then restart the browser.")


MEET_STEPS = """
In Google Meet (on this VPS):
  1. Open Meet in the browser here, inside this remote desktop - not on your own computer.
  2. Restart the browser completely: type chrome://restart (Edge: edge://restart) in the address bar.
     A browser that was already open when OBS was installed keeps its old camera list.
  3. In Meet, open the three-dot menu > Settings > Video, and choose "OBS Virtual Camera" as the camera.
     If Meet says the camera is blocked: click the icon left of the address, set Camera to Allow, reload.
     Under Audio choose "{mic}" as the microphone{speaker}.
  4. Don't click "Start Virtual Camera" in OBS: it fails while RemoteCam is running (that's normal),
     because RemoteCam is already feeding the camera. You can close OBS.
"""


def run(port):
    if sys.platform != "win32":
        print("The camera check is for Windows.")
        return 1
    print("Checking why a meeting app might not show the RemoteCam camera or hear its sound...\n")
    check_driver()
    obs_open = check_obs_running()
    up = check_receiver(port)
    check_picture(up, obs_open)
    check_privacy()
    check_media_foundation()
    print("\nSound:")
    cable = check_cable() if check_sound_service() else None
    allowed = check_microphone_privacy()
    check_sound(up, cable and cable[1], allowed)
    print("\n       (checking Chrome / Edge, this takes a few seconds...)")
    check_browsers(cable and cable[1])
    print(MEET_STEPS.format(
        mic=cable[1] if cable else "CABLE Output (VB-Audio Virtual Cable)",
        speaker=f',\n     and as the speaker anything except "{cable[0]}"' if cable else ""))
    return 1 if False in _results else 0
