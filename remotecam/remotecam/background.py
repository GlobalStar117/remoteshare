"""Run the receiver in the background: no window, and it starts again at every sign-in (Windows).

Not a Windows service on purpose: services run in session 0, a separate hidden session, and OBS Virtual Camera
only shares its picture within one session, so meeting apps would see nothing. Instead a shortcut in the user's
Startup folder starts the receiver with pythonw (no console) in the session where the meetings happen, the same
way RemoteShare's host-background-start.bat runs the host.

The hidden receiver writes its log to ~/.remotecam/receiver.log and keeps trying again when it can't start (for
example while OBS's own virtual camera is on).
"""
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

from .util import CONF_DIR, load_conf, log

HERE = Path(__file__).resolve().parent.parent  # the folder that holds the remotecam package
STARTUP = Path(os.environ.get("REMOTECAM_STARTUP_DIR") or
               Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup")
LNK = STARTUP / "RemoteCam Receiver.lnk"
CMD = STARTUP / "RemoteCam Receiver.cmd"
LOG = CONF_DIR / "receiver.log"
PID_FILE = CONF_DIR / "receiver.pid"
STILL_ACTIVE = 259


# ---------------------------------------------------------------- which process is the background receiver

def _process_started(pid):
    """When the process started (an opaque number), or None if it isn't running. With the PID it identifies a
    process for sure: a PID can be reused by another program, the pair can't."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return 0
        except OSError:
            return None
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != STILL_ACTIVE:
            return None
        t = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            return None
        return (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
    finally:
        k32.CloseHandle(h)


def running_pid():
    """The PID of the background receiver, or None."""
    try:
        info = json.loads(PID_FILE.read_text("utf-8"))
        pid, started = int(info["pid"]), info["started"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pid if _process_started(pid) == started else None


def _write_pid():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(json.dumps({"pid": os.getpid(), "started": _process_started(os.getpid()),
                                    "since": time.strftime("%Y-%m-%d %H:%M:%S")}), "utf-8")


def _clear_pid():
    try:
        if json.loads(PID_FILE.read_text("utf-8")).get("pid") == os.getpid():
            PID_FILE.unlink()
    except (OSError, ValueError):
        pass


def _terminate(pid, timeout=10):
    if sys.platform != "win32":
        import signal
        os.kill(pid, signal.SIGTERM)
    else:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x0001 | 0x00100000, False, pid)  # PROCESS_TERMINATE | SYNCHRONIZE
        if h:
            try:
                k32.TerminateProcess(h, 0)
                k32.WaitForSingleObject(h, int(timeout * 1000))
            finally:
                k32.CloseHandle(h)
    deadline = time.monotonic() + timeout
    while _process_started(pid) is not None and time.monotonic() < deadline:
        time.sleep(0.1)


def _windowed_receivers():
    """PIDs of receivers started by hand (receive.bat windows), which would hold the camera."""
    from .check import _processes
    import re
    return [pid for pid, _session, cmd in _processes("python.exe")
            if re.search(r"-m\s+remotecam\s+receive\b", cmd or "") and "--background" not in cmd]


# ---------------------------------------------------------------- inside the hidden process

def supervise(run_once):
    """Body of the hidden receiver: log to a file, keep a PID file, and start the receiver again if it fails."""
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if LOG.stat().st_size > 2_000_000:
            os.replace(LOG, LOG.with_suffix(".log.old"))
    except OSError:
        pass
    out = open(LOG, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = out
    other = running_pid()
    if other and other != os.getpid():
        log(f"A background receiver is already running (pid {other}); this one exits.")
        return 0
    _write_pid()
    log(f"Background receiver started (pid {os.getpid()}).")
    failures = 0
    try:
        while True:
            try:
                run_once()
            except Exception:
                log("The receiver stopped with an error:\n" + traceback.format_exc())
            failures += 1
            wait = 10 if failures <= 6 else 60
            log(f"Trying again in {wait} s.")
            time.sleep(wait)
    finally:
        _clear_pid()


# ---------------------------------------------------------------- start / stop / status (from a console)

def _make_shortcut(pyw, args):
    STARTUP.mkdir(parents=True, exist_ok=True)

    def q(s):
        return "'" + str(s).replace("'", "''") + "'"
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut(%s);"
          "$s.TargetPath=%s;$s.Arguments=%s;$s.WorkingDirectory=%s;$s.WindowStyle=7;"
          "$s.Description='RemoteCam receiver (virtual camera for meetings)';$s.Save()"
          % (q(LNK), q(pyw), q(subprocess.list2cmdline(args)), q(HERE)))
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       check=True, capture_output=True, timeout=30)
        CMD.unlink(missing_ok=True)
    except Exception:  # no PowerShell: a plain startup script does the same
        line = subprocess.list2cmdline([str(pyw)] + args).replace("%", "%%")
        CMD.write_text(f'@cd /d "{HERE}"\r\n@start "" {line}\r\n', encoding="oem", errors="replace")


def _remove_shortcut():
    for p in (LNK, CMD):
        p.unlink(missing_ok=True)


def _tail(path, start, n=12):
    """The last n lines written after byte offset start."""
    try:
        with open(path, "rb") as f:
            f.seek(start)
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


def start(receiver_args, autostart=True):
    if sys.platform != "win32":
        print("Background mode is for Windows. On Linux, run the receiver from a systemd user service or tmux.")
        return 1
    windowed = _windowed_receivers()
    if windowed:
        print("A receiver is already running in a window (receive.bat). Close that window first, then run this "
              "again.")
        return 1
    if running_pid():
        stop(quiet=True, keep_autostart=True)
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        pyw = Path(sys.executable)
    args = ["-m", "remotecam", "receive", "--background", *receiver_args]
    if autostart:
        _make_shortcut(pyw, args)
    else:
        _remove_shortcut()
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    offset = LOG.stat().st_size if LOG.exists() else 0
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP: no window, outlives this one
    subprocess.Popen([str(pyw), *args], cwd=str(HERE), creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    deadline = time.monotonic() + 45  # the first start can be slow (antivirus scans the new files)
    state = None
    while time.monotonic() < deadline and state is None:
        time.sleep(0.5)
        text = "\n".join(_tail(LOG, offset, 400))
        if "receiver" in text and "is running." in text:
            state = "running"
        elif "Could not" in text or "stopped with an error" in text or "already running" in text:
            state = "problem"
    lines = _tail(LOG, offset, 40)
    conf = load_conf("receiver")
    if state == "running" and running_pid():
        def field(name):
            return next((l.split(":", 1)[1].strip() for l in lines if l.strip().startswith(name + ":")), "")

        device, mic = field("Virtual camera"), field("Virtual microphone")
        print("The RemoteCam receiver is running in the background (no window).")
        if device:
            print(f"  Virtual camera:      {device}")
        if mic:
            print(f"  Virtual microphone:  {mic}")
        print(f"  Password:            {conf.get('password', '(see receive-background-status.bat)')}")
        print(f"  Starts by itself when you sign in to Windows: {'yes' if autostart else 'no'}")
        print(f"  Log:                 {LOG}")
        problem = [l for l in lines if l.startswith("No virtual microphone:")]
        if problem:
            i = lines.index(problem[0])
            print("\n" + "\n".join(lines[i:i + 8]).split("The camera works without it.")[0].rstrip())
        print("\nStop it with receive-background-stop.bat. In Meet, choose the camera \"OBS Virtual Camera\""
              + (f" and the microphone \"{mic}\"." if mic and not mic.startswith(("none", "off")) else "."))
        return 0
    if state == "problem":
        print("The background receiver started but can't open the camera or the port yet:\n")
        for l in lines:
            if l.strip() and not l.startswith(("  ", "On the", "In Zoom", "Press", "(this")):
                print("  " + l)
        print("\nIt keeps trying every 10 seconds and starts by itself once the problem is gone (for example once "
              "the other program using OBS Virtual Camera is closed). To give up, run receive-background-stop.bat.")
        print(f"Log: {LOG}")
        return 1
    print(f"The background receiver hasn't reported back yet. Look at the log: {LOG}")
    return 1


def stop(quiet=False, keep_autostart=False):
    if not keep_autostart:
        _remove_shortcut()
    pid = running_pid()
    if pid:
        _terminate(pid)
        PID_FILE.unlink(missing_ok=True)
    if not quiet:
        if pid:
            print("Stopped the background receiver. It won't start at sign-in any more.")
        else:
            print("No background receiver was running. (It won't start at sign-in either.)")
    return 0


def status():
    pid = running_pid()
    since = ""
    try:
        since = json.loads(PID_FILE.read_text("utf-8")).get("since", "")
    except (OSError, ValueError):
        pass
    print(f"Background receiver: {'running (pid %s, since %s)' % (pid, since) if pid else 'not running'}")
    print(f"Starts at sign-in:   {'yes' if LNK.exists() or CMD.exists() else 'no'}")
    print(f"Password:            {load_conf('receiver').get('password', '(none yet)')}")
    print(f"Log:                 {LOG}")
    lines = [l for l in _tail(LOG, 0, 400) if l[:2].isdigit()][-10:]
    if lines:
        print("\nLast log lines:")
        for l in lines:
            print("  " + l)
    return 0 if pid else 1
