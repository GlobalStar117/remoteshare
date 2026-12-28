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


def check_driver():
    import winreg
    dll64 = _reg_value(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{OBS_CLSID}\InprocServer32",
                       view=winreg.KEY_WOW64_64KEY)
    dll32 = _reg_value(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Classes\CLSID\{OBS_CLSID}\InprocServer32",
                       view=winreg.KEY_WOW64_32KEY)
    obs_dir = _reg_value(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\OBS Studio") or r"C:\Program Files\obs-studio"
    fix = ("Run the OBS Studio installer again, or in an administrator command prompt run:\n"
           f"  \"{os.path.join(obs_dir, 'data', 'obs-plugins', 'win-dshow', 'virtualcam-install.bat')}\"\n"
           "then restart the browser / meeting app.")
    if dll64 and os.path.exists(dll64):
        _report(True, "OBS Virtual Camera driver is installed (64-bit)")
    else:
        _report(False, "OBS Virtual Camera driver is not installed (64-bit)", fix)
    if not (dll32 and os.path.exists(dll32)):
        _report(None, "OBS Virtual Camera driver is missing for 32-bit apps (only matters for old 32-bit apps)", fix)


def check_receiver(port):
    """True when something on this port answers like a RemoteCam receiver."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.sendall(P.MAGIC + os.urandom(16))
            s.settimeout(3)
            ok = s.recv(len(P.MAGIC)) == P.MAGIC
    except OSError:
        ok = False
    if ok:
        _report(True, f"The RemoteCam receiver is running (port {port})")
    else:
        _report(False, f"No RemoteCam receiver answers on port {port}",
                "Start receive.bat (in this same remote desktop session), then run this check again.")
    return ok


def check_picture(receiver_up):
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
    _report(True, f"Windows lists \"{CAMERA}\"" + (f" (other cameras: {', '.join(n for n in names if n != CAMERA)})"
                                                   if len(names) > 1 else ""))
    cap = cv2.VideoCapture(names.index(CAMERA), cv2.CAP_DSHOW)
    img = None
    if cap.isOpened():
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            ok, frame = cap.read()
            if ok:
                img = frame
    cap.release()
    if img is None:
        if receiver_up:
            fix = ("The receiver is running, but in another Windows session or user account (for example as a\n"
                   "service, or in another Remote Desktop login). Close it and start receive.bat here, in the\n"
                   "session where you open the meeting.")
        else:
            fix = "Start receive.bat in this session; the camera only works while the receiver runs."
        _report(False, f"Apps can't open \"{CAMERA}\": nothing feeds it in this session", fix)
    elif img.mean() < 3 and img.std() < 3:
        _report(None, f"\"{CAMERA}\" works but shows black: no sender is connected",
                "Start send.bat on your own computer and check that its window says Live.")
    else:
        _report(True, f"\"{CAMERA}\" shows your picture ({img.shape[1]}x{img.shape[0]})")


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
    up = check_receiver(port)
    check_picture(up)
    check_privacy()
    check_media_foundation()
    print("       (checking Chrome / Edge, this takes a few seconds...)")
    check_browsers()
    print(MEET_STEPS)
    return 1 if False in _results else 0
