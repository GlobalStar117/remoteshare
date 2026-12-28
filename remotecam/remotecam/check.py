"""`python -m remotecam check` (check-camera.bat): why doesn't a meeting app show the RemoteCam picture? Windows only.

Checks, in order: OBS's camera driver, the receiver, the picture an app actually gets from the camera, Windows'
camera privacy switches, Media Foundation on Windows Server, and whether Chrome / Edge list the camera. Nothing
here opens a real webcam.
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
    r = JSON.stringify(d.filter(x => x.kind === "videoinput").map(x => x.label));
  } catch (e) { r = JSON.stringify({error: String(e)}); }
  await fetch("/result?" + encodeURIComponent(r));
})();
</script></body></html>"""


def browser_cameras(exe, timeout=25):
    """The cameras a Chromium browser lists, using a throwaway profile that already has camera permission for a
    local test page (without permission, browsers show only one camera). No camera is opened."""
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
        json.dump({"profile": {"content_settings": {"exceptions": {
            "media_stream_camera": {f"http://127.0.0.1:{port},*": {"setting": 1}}}}}}, f)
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
    return data if isinstance(data, list) else None


def check_browsers():
    found = _browsers()
    if not found:
        _report(None, "Neither Chrome nor Edge is installed in the usual place; skipped the browser check")
        return
    for name, exe in found:
        cams = browser_cameras(exe)
        if cams is None:
            _report(None, f"{name}: couldn't run the browser check")
        elif CAMERA in cams:
            _report(True, f"{name} lists \"{CAMERA}\"")
        else:
            _report(False, f"{name} doesn't list \"{CAMERA}\" (it sees: {', '.join(cams) or 'no camera'})",
                    "Fix the lines marked FAIL above, then restart the browser.")


MEET_STEPS = """
In Google Meet (on this VPS):
  1. Open Meet in the browser here, inside this remote desktop - not on your own computer.
  2. Restart the browser completely: type chrome://restart (Edge: edge://restart) in the address bar.
     A browser that was already open when OBS was installed keeps its old camera list.
  3. In Meet, open the three-dot menu > Settings > Video, and choose "OBS Virtual Camera" as the camera.
     If Meet says the camera is blocked: click the icon left of the address, set Camera to Allow, reload.
  4. Don't click "Start Virtual Camera" in OBS: it fails while RemoteCam is running (that's normal),
     because RemoteCam is already feeding the camera. You can close OBS.
"""


def run(port):
    if sys.platform != "win32":
        print("The camera check is for Windows.")
        return 1
    print("Checking why a meeting app might not show the RemoteCam camera...\n")
    check_driver()
    obs_open = check_obs_running()
    up = check_receiver(port)
    check_picture(up, obs_open)
    check_privacy()
    check_media_foundation()
    print("       (checking Chrome / Edge, this takes a few seconds...)")
    check_browsers()
    print(MEET_STEPS)
    return 1 if False in _results else 0
