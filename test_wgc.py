"""Test Windows Graphics Capture on protected windows.
Two approaches:
  A) Direct Graphics Capture on each target window
  B) DWM Thumbnail -> host window -> Graphics Capture on host
Saves captured frames to captures/ folder as PNG."""
import ctypes
from ctypes import wintypes
import os, sys, time, struct, threading

try:
    from windows_capture import WindowsCapture, Frame, InternalCaptureControl
except ImportError:
    print("Install: pip install windows-capture")
    sys.exit(1)

u32 = ctypes.WinDLL("user32", use_last_error=True)
dwm = ctypes.WinDLL("dwmapi", use_last_error=True)

u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.restype = ctypes.c_int
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetClassNameW.restype = ctypes.c_int
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowRect.restype = wintypes.BOOL
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetWindowLongW.restype = ctypes.c_long
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowThreadProcessId.restype = wintypes.DWORD
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.IsWindowVisible.restype = wintypes.BOOL
u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPARAM]
u32.CreateWindowExW.restype = wintypes.HWND
u32.DestroyWindow.argtypes = [wintypes.HWND]
u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_byte, wintypes.DWORD]
u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

dwm.DwmRegisterThumbnail.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)]
dwm.DwmRegisterThumbnail.restype = ctypes.c_long
dwm.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
dwm.DwmUnregisterThumbnail.restype = ctypes.c_long
dwm.DwmUpdateThumbnailProperties.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
dwm.DwmUpdateThumbnailProperties.restype = ctypes.c_long

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOREDIRECTIONBITMAP = 0x200000

class DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
    _fields_ = [("dwFlags", wintypes.DWORD), ("rcDestination", wintypes.RECT),
                 ("rcSource", wintypes.RECT), ("opacity", ctypes.c_byte),
                 ("fVisible", wintypes.BOOL), ("fSourceClientAreaOnly", wintypes.BOOL)]

# --- Find target windows ---
KEYWORDS = ["nicsial", "parakeet", "pmodule", "interview"]
target_pids = set()
all_wins = []

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def enum_all(hwnd, _lp):
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    cn, tn = cls.value.lower(), title.value.lower()
    for kw in KEYWORDS:
        if kw in cn or kw in tn:
            target_pids.add(pid.value)
    all_wins.append((int(hwnd), pid.value, cls.value, title.value))
    return True

u32.EnumWindows(enum_all, 0)
if not target_pids:
    for hw, pid, cls, title in all_wins:
        wda = wintypes.DWORD()
        u32.GetWindowDisplayAffinity(hw, ctypes.byref(wda))
        if wda.value in (0x01, 0x11):
            target_pids.add(pid)

if not target_pids:
    print("No target app found.")
    sys.exit(1)

targets = []
for hw, pid, cls, title in all_wins:
    if pid not in target_pids:
        continue
    r = wintypes.RECT()
    u32.GetWindowRect(hw, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    wda = wintypes.DWORD()
    u32.GetWindowDisplayAffinity(hw, ctypes.byref(wda))
    ex = u32.GetWindowLongW(hw, GWL_EXSTYLE) & 0xFFFFFFFF
    vis = u32.IsWindowVisible(hw)
    targets.append({
        "hwnd": hw, "cls": cls, "title": title, "x": r.left, "y": r.top,
        "w": w, "h": h, "wda": wda.value, "vis": vis, "ex": ex
    })

out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captures")
os.makedirs(out, exist_ok=True)

print("Target PIDs: %s" % list(target_pids))
for t in targets:
    flags = []
    if t["ex"] & WS_EX_LAYERED: flags.append("LAYERED")
    if t["ex"] & WS_EX_TRANSPARENT: flags.append("TRANSPARENT")
    if t["ex"] & WS_EX_TOOLWINDOW: flags.append("TOOL")
    if t["ex"] & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
    print("  hwnd=%d  %s  '%s'  %dx%d at (%d,%d)  WDA=0x%X  Vis=%s  [%s]"
          % (t["hwnd"], t["cls"][:30], t["title"][:30], t["w"], t["h"],
             t["x"], t["y"], t["wda"], t["vis"], ",".join(flags) or "none"))


def capture_window(hwnd, label, timeout=5):
    """Capture a window via Graphics Capture API. Returns True if content found."""
    result = {"frame": None, "done": threading.Event()}
    frame_count = [0]

    try:
        capture = WindowsCapture(
            cursor_capture=False,
            draw_border=False,
            window_hwnd=hwnd,
        )
    except Exception as e:
        print("  [%s] WindowsCapture create failed: %s" % (label, e))
        return False

    @capture.event
    def on_frame_arrived(frame: Frame, control: InternalCaptureControl):
        frame_count[0] += 1
        if frame_count[0] >= 3:  # skip first few frames for DWM to settle
            path = os.path.join(out, "%s.png" % label)
            try:
                frame.save_as_image(path)
                buf = frame.frame_buffer
                w, h = buf.shape[1], buf.shape[0]
                total = w * h
                nz = 0
                # Check a sample of pixels (every 10th for speed)
                for y in range(0, h, 3):
                    for x in range(0, w, 3):
                        r, g, b = buf[y, x, 0], buf[y, x, 1], buf[y, x, 2]
                        if r > 5 or g > 5 or b > 5:
                            nz += 1
                sampled = (h // 3) * (w // 3)
                pct = 100.0 * nz / sampled if sampled else 0
                print("  [%s] %dx%d  non-black: %.1f%%  saved: %s" % (label, w, h, pct, path))
                result["frame"] = pct > 2
            except Exception as e:
                print("  [%s] frame save error: %s" % (label, e))
                result["frame"] = False
            control.stop()
            result["done"].set()

    @capture.event
    def on_closed():
        result["done"].set()

    try:
        capture.start_free_threaded()
        result["done"].wait(timeout=timeout)
        return result["frame"] or False
    except Exception as e:
        print("  [%s] capture error: %s" % (label, e))
        return False


# === Test A: Direct Graphics Capture on target windows ===
print("\n=== Test A: Direct Graphics Capture ===")
for t in targets:
    hw = t["hwnd"]
    if t["w"] < 50 or t["h"] < 50:
        continue
    label = "direct_%s_%d" % (t["cls"][:15].replace(" ", "_"), hw)
    print("\n  Testing hwnd=%d %s '%s' %dx%d" % (hw, t["cls"][:30], t["title"][:20], t["w"], t["h"]))
    ok = capture_window(hw, label)
    if ok:
        print("  ** CONTENT CAPTURED via direct Graphics Capture! **")
    else:
        print("  No content (BLACK or capture failed)")


# === Test B: DWM Thumbnail -> host -> Graphics Capture ===
print("\n=== Test B: DWM Thumbnail + Graphics Capture ===")
host_idx = 0
for t in targets:
    hw = t["hwnd"]
    w, h = t["w"], t["h"]
    if w < 50 or h < 50:
        continue

    label = "dwmgc_%s_%d" % (t["cls"][:15].replace(" ", "_"), hw)
    print("\n  Testing hwnd=%d %s '%s' %dx%d" % (hw, t["cls"][:30], t["title"][:20], w, h))

    # Create host window (off-screen but shown)
    tw, th = min(w, 800), min(h, 800)
    host_name = "RS_Thumb_%d" % host_idx
    host = u32.CreateWindowExW(
        WS_EX_TOOLWINDOW | WS_EX_LAYERED,
        "Static", host_name,
        0x80000000 | 0x10000000,  # WS_POPUP | WS_VISIBLE
        -2000, -2000, tw, th,
        0, 0, 0, 0)
    if not host:
        print("  CreateWindow failed")
        continue
    u32.SetLayeredWindowAttributes(host, 0, 255, 0x02)
    host_idx += 1

    # Register DWM Thumbnail
    thumb = ctypes.c_void_p()
    hr = dwm.DwmRegisterThumbnail(host, hw, ctypes.byref(thumb))
    if hr != 0:
        print("  DwmRegisterThumbnail: 0x%08X (child window? only top-level)" % (hr & 0xFFFFFFFF))
        u32.DestroyWindow(host)
        continue

    props = DWM_THUMBNAIL_PROPERTIES()
    props.dwFlags = 0x1F
    props.rcDestination = wintypes.RECT(0, 0, tw, th)
    props.rcSource = wintypes.RECT(0, 0, w, h)
    props.opacity = 255
    props.fVisible = True
    props.fSourceClientAreaOnly = False
    dwm.DwmUpdateThumbnailProperties(thumb, ctypes.byref(props))

    time.sleep(0.5)  # wait for DWM to composite

    # Capture the host via Graphics Capture
    ok = capture_window(host, label)
    if ok:
        print("  ** CONTENT CAPTURED via DWM Thumbnail + Graphics Capture! **")
    else:
        print("  No content (DWM Thumb might not appear in GC)")

    # Also try with host on-screen
    label2 = "dwmgc_onscreen_%d" % hw
    u32.ShowWindow(host, 5)  # SW_SHOW
    # Move to visible position briefly
    ctypes.windll.user32.SetWindowPos(host, 0, 0, 0, tw, th, 0x0040)  # SWP_SHOWWINDOW
    time.sleep(0.3)
    ok2 = capture_window(host, label2)
    if ok2:
        print("  ** CONTENT via on-screen DWM Thumb + GC! **")
    # Move back off-screen
    ctypes.windll.user32.SetWindowPos(host, 0, -2000, -2000, tw, th, 0x0040)

    dwm.DwmUnregisterThumbnail(thumb)
    u32.DestroyWindow(host)


# === Test C: Full monitor capture via Graphics Capture ===
print("\n=== Test C: Full monitor Graphics Capture (baseline) ===")
try:
    result_c = {"done": threading.Event()}
    cap = WindowsCapture(
        cursor_capture=False,
        draw_border=False,
        monitor_index=0,
    )

    @cap.event
    def on_frame_c(frame: Frame, control: InternalCaptureControl):
        path = os.path.join(out, "monitor_full.png")
        frame.save_as_image(path)
        buf = frame.frame_buffer
        print("  [monitor] %dx%d  saved: %s" % (buf.shape[1], buf.shape[0], path))
        control.stop()
        result_c["done"].set()

    @cap.event
    def on_closed_c():
        result_c["done"].set()

    cap.start_free_threaded()
    result_c["done"].wait(timeout=5)
except Exception as e:
    print("  Monitor capture error: %s" % e)

print("\n=== DONE ===")
print("Check captures/ folder for results.")
print("If any 'CONTENT CAPTURED' message appeared, we have a working path!")
