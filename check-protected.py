"""Scan all windows and report their capture-protection status."""
import ctypes
from ctypes import wintypes
import os

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.EnumWindows.argtypes = [
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
    wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowDisplayAffinity.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [
    wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOREDIRECTIONBITMAP = 0x00200000

WDA_NAMES = {0x00: "NONE", 0x01: "MONITOR", 0x11: "EXCLUDEFROMCAPTURE"}

print("Scanning all visible windows...\n")
print("%-8s %-8s %-6s %-22s %-30s %s" % (
    "HWND", "PID", "WDA", "WDA_NAME", "CLASS", "TITLE"))
print("-" * 120)

protected = []
all_windows = []

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def cb(hwnd, _lp):
    if not user32.IsWindowVisible(hwnd):
        return True
    title_buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, title_buf, 256)
    title = title_buf.value
    if not title:
        return True
    cls_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cls_buf, 256)
    cls = cls_buf.value
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    val = wintypes.DWORD()
    ok = user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(val))
    wda = val.value if ok else -1
    wda_name = WDA_NAMES.get(wda, "0x%x" % wda) if ok else "FAILED"
    exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    flags = []
    if exstyle & WS_EX_LAYERED: flags.append("LAYERED")
    if exstyle & WS_EX_TRANSPARENT: flags.append("TRANSPARENT")
    if exstyle & WS_EX_TOOLWINDOW: flags.append("TOOL")
    if exstyle & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
    extra = " [%s]" % ",".join(flags) if flags else ""
    line = "%-8d %-8d 0x%-4x %-22s %-30s %s%s" % (
        hwnd, pid.value, wda, wda_name, cls[:30], title[:60], extra)
    print(line)
    if wda != 0:
        protected.append((hwnd, pid.value, wda, wda_name, cls, title, extra))
    return True

user32.EnumWindows(cb, 0)

print("\n" + "=" * 80)
if protected:
    print("\nProtected windows (WDA != NONE):")
    for hwnd, pid, wda, name, cls, title, extra in protected:
        print("  hwnd=%-8d pid=%-8d WDA=%-22s class=%-30s %s%s" % (
            hwnd, pid, name, cls, title, extra))
else:
    print("\nNo protected windows found.")
    print("If Parakeet AI is running but not listed, it may use a different")
    print("technique (overlay, layered window, or no top-level window at all).")

print("\nLook for 'parakeet' or 'interview' in the window titles above.")
print("If you see it with WDA=NONE, the app hides differently (not via WDA).")
print("If you don't see it at all, it may use a borderless overlay or system tray only.")
