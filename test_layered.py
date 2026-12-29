"""Find ALL windows from interview-assistant apps and test capture methods."""
import ctypes
from ctypes import wintypes
import sys, time

u32 = ctypes.WinDLL("user32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

# --- set argtypes/restypes for everything ---
u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
u32.EnumChildWindows.argtypes = [wintypes.HWND, ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumChildWindows.restype = wintypes.BOOL
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.IsWindowVisible.restype = wintypes.BOOL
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
u32.GetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
                                            ctypes.POINTER(ctypes.c_byte), ctypes.POINTER(wintypes.DWORD)]
u32.GetLayeredWindowAttributes.restype = wintypes.BOOL
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
u32.PrintWindow.restype = wintypes.BOOL
u32.GetDC.argtypes = [wintypes.HWND]
u32.GetDC.restype = wintypes.HDC
u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
u32.ReleaseDC.restype = ctypes.c_int

gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi.CreateCompatibleDC.restype = wintypes.HDC
gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi.SelectObject.restype = wintypes.HGDIOBJ
gdi.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi.BitBlt.restype = wintypes.BOOL
gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, ctypes.c_uint, ctypes.c_uint,
                            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
gdi.GetDIBits.restype = ctypes.c_int
gdi.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi.DeleteObject.restype = wintypes.BOOL
gdi.DeleteDC.argtypes = [wintypes.HDC]
gdi.DeleteDC.restype = wintypes.BOOL

WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOREDIRECTIONBITMAP = 0x200000
GWL_EXSTYLE = -20
GWL_STYLE = -16
LWA_COLORKEY = 0x01
LWA_ALPHA = 0x02

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                 ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                 ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                 ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                 ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                 ("biClrImportant", wintypes.DWORD)]

def check_pixels(buf, w, h, label):
    total = w * h
    if total == 0:
        return False
    nz = 0
    for i in range(0, min(len(buf), total * 4), 4):
        if buf[i] or buf[i+1] or buf[i+2]:
            nz += 1
    pct = 100.0 * nz / total
    verdict = "HAS CONTENT" if pct > 2 else "BLACK/EMPTY"
    print("    [%s] %d/%d non-black (%.1f%%) -- %s" % (label, nz, total, pct, verdict))
    return pct > 2

# ---- Step 1: Find target PIDs (nicsial, parakeet, pmodule) ----
target_pids = set()
target_keywords = ["nicsial", "parakeet", "pmodule", "interview"]
all_windows = []

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def enum_all(hwnd, _lp):
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    vis = u32.IsWindowVisible(hwnd)
    cn = cls.value.lower()
    tn = title.value.lower()
    for kw in target_keywords:
        if kw in cn or kw in tn:
            target_pids.add(pid.value)
    all_windows.append((int(hwnd), pid.value, bool(vis), cls.value, title.value))
    return True

u32.EnumWindows(enum_all, 0)

if not target_pids:
    print("No windows matching %s found." % target_keywords)
    print("\nAll visible windows:")
    for hwnd, pid, vis, cls, title in all_windows:
        if vis and title:
            print("  hwnd=%-8d pid=%-6d class=%-40s %s" % (hwnd, pid, cls[:40], title[:60]))
    sys.exit(1)

print("Target PIDs: %s\n" % list(target_pids))

# ---- Step 2: List ALL windows from those PIDs (including invisible, untitled, children) ----
print("ALL windows from target processes:")
print("%-10s %-6s %-4s %-8s %-40s %s" % ("HWND", "VIS", "SIZE", "EXSTYLE", "CLASS", "TITLE"))
print("-" * 120)

pid_windows = []
for hwnd, pid, vis, cls, title in all_windows:
    if pid in target_pids:
        r = wintypes.RECT()
        u32.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        flags = []
        if ex & WS_EX_LAYERED: flags.append("LAY")
        if ex & WS_EX_TRANSPARENT: flags.append("TRN")
        if ex & WS_EX_TOOLWINDOW: flags.append("TOOL")
        if ex & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
        wda = wintypes.DWORD()
        u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(wda))
        if wda.value: flags.append("WDA=0x%X" % wda.value)
        sz = "%dx%d" % (w, h)
        print("%-10d %-6s %-8s %-40s %-40s %s" % (
            hwnd, "Y" if vis else "N", sz, ",".join(flags) if flags else "-", cls[:40], title[:40]))
        pid_windows.append((hwnd, pid, vis, cls, title, r.left, r.top, w, h, ex, wda.value))

# Also enumerate child windows of each found window
child_windows = []
@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def enum_children(hwnd, parent):
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    vis = u32.IsWindowVisible(hwnd)
    ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    flags = []
    if ex & WS_EX_LAYERED: flags.append("LAY")
    if ex & WS_EX_TRANSPARENT: flags.append("TRN")
    if ex & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
    sz = "%dx%d" % (w, h)
    print("  child %-8d %-6s %-8s %-40s %-40s %s" % (
        int(hwnd), "Y" if vis else "N", sz, ",".join(flags) if flags else "-", cls.value[:40], title.value[:40]))
    child_windows.append((int(hwnd), vis, cls.value, title.value, r.left, r.top, w, h, ex))
    return True

print("\nChild windows:")
for hwnd, pid, vis, cls, title, *_ in pid_windows:
    u32.EnumChildWindows(hwnd, enum_children, hwnd)

if not child_windows:
    print("  (none)")

# ---- Step 3: Capture tests on windows > 32x32 ----
print("\n" + "=" * 70)
print("CAPTURE TESTS (windows > 32x32 only)")
print("=" * 70)

test_wins = [(hw, x, y, w, h, cls, title, wda_val)
             for hw, pid, vis, cls, title, x, y, w, h, ex, wda_val in pid_windows
             if w > 32 and h > 32]
# add large child windows
for hw, vis, cls, title, x, y, w, h, ex in child_windows:
    if w > 32 and h > 32:
        test_wins.append((hw, x, y, w, h, cls, title, 0))

if not test_wins:
    print("\nNo windows larger than 32x32 found from target processes.")
    print("The app may render via DirectComposition overlay without a standard window.")
    sys.exit(0)

for hwnd, sx, sy, w, h, cls, title, wda_val in test_wins:
    cw, ch = min(w, 400), min(h, 400)
    print("\n--- hwnd=%d  class=%s  title=%s  %dx%d ---" % (hwnd, cls[:30], title[:30], w, h))

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(bmi)
    bmi.biWidth = cw
    bmi.biHeight = -ch
    bmi.biPlanes = 1
    bmi.biBitCount = 32

    # Test A: BitBlt from screen
    hdc = u32.GetDC(None)
    if hdc:
        hdc_mem = gdi.CreateCompatibleDC(hdc)
        bmp = gdi.CreateCompatibleBitmap(hdc, cw, ch)
        old = gdi.SelectObject(hdc_mem, bmp)
        gdi.BitBlt(hdc_mem, 0, 0, cw, ch, hdc, sx, sy, 0x40CC0020)
        buf = (ctypes.c_ubyte * (cw * ch * 4))()
        gdi.GetDIBits(hdc_mem, bmp, 0, ch, buf, ctypes.byref(bmi), 0)
        check_pixels(buf, cw, ch, "BitBlt screen")
        gdi.SelectObject(hdc_mem, old)
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(hdc_mem)
        u32.ReleaseDC(None, hdc)

    # Test B: PrintWindow (PW_RENDERFULLCONTENT)
    hdc2 = u32.GetDC(None)
    if hdc2:
        hdc_mem2 = gdi.CreateCompatibleDC(hdc2)
        bmp2 = gdi.CreateCompatibleBitmap(hdc2, cw, ch)
        old2 = gdi.SelectObject(hdc_mem2, bmp2)
        ok = u32.PrintWindow(hwnd, hdc_mem2, 0x2)
        buf2 = (ctypes.c_ubyte * (cw * ch * 4))()
        gdi.GetDIBits(hdc_mem2, bmp2, 0, ch, buf2, ctypes.byref(bmi), 0)
        check_pixels(buf2, cw, ch, "PrintWindow (full)")

        # Test B2: PrintWindow (basic)
        ok2 = u32.PrintWindow(hwnd, hdc_mem2, 0x0)
        buf2b = (ctypes.c_ubyte * (cw * ch * 4))()
        gdi.GetDIBits(hdc_mem2, bmp2, 0, ch, buf2b, ctypes.byref(bmi), 0)
        check_pixels(buf2b, cw, ch, "PrintWindow (basic)")

        gdi.SelectObject(hdc_mem2, old2)
        gdi.DeleteObject(bmp2)
        gdi.DeleteDC(hdc_mem2)
        u32.ReleaseDC(None, hdc2)

    # Test C: Window DC
    hdc3 = u32.GetDC(hwnd)
    if hdc3:
        hdc_mem3 = gdi.CreateCompatibleDC(hdc3)
        bmp3 = gdi.CreateCompatibleBitmap(hdc3, cw, ch)
        old3 = gdi.SelectObject(hdc_mem3, bmp3)
        gdi.BitBlt(hdc_mem3, 0, 0, cw, ch, hdc3, 0, 0, 0x00CC0020)
        buf3 = (ctypes.c_ubyte * (cw * ch * 4))()
        bmi3 = BITMAPINFOHEADER()
        bmi3.biSize = ctypes.sizeof(bmi3)
        bmi3.biWidth = cw
        bmi3.biHeight = -ch
        bmi3.biPlanes = 1
        bmi3.biBitCount = 32
        gdi.GetDIBits(hdc_mem3, bmp3, 0, ch, buf3, ctypes.byref(bmi3), 0)
        check_pixels(buf3, cw, ch, "Window DC")
        gdi.SelectObject(hdc_mem3, old3)
        gdi.DeleteObject(bmp3)
        gdi.DeleteDC(hdc_mem3)
        u32.ReleaseDC(hwnd, hdc3)

print("\n=== DONE ===")
