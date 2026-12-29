"""Test capture methods on LAYERED/TRANSPARENT windows (not WDA-based protection)."""
import ctypes
from ctypes import wintypes
import sys, time

u32 = ctypes.WinDLL("user32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)

u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
u32.GetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
                                            ctypes.POINTER(ctypes.c_byte), ctypes.POINTER(wintypes.DWORD)]
u32.GetLayeredWindowAttributes.restype = wintypes.BOOL
u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
u32.PrintWindow.restype = wintypes.BOOL
u32.GetDC.argtypes = [wintypes.HWND]
u32.GetDC.restype = wintypes.HDC
u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL

WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOREDIRECTIONBITMAP = 0x200000
GWL_EXSTYLE = -20
GWL_STYLE = -16
LWA_COLORKEY = 0x01
LWA_ALPHA = 0x02

# --- Find the target window ---
target = None
targets = []

@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def find_cb(hwnd, _lp):
    if not u32.IsWindowVisible(hwnd):
        return True
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    is_layered = bool(ex & WS_EX_LAYERED)
    is_transparent = bool(ex & WS_EX_TRANSPARENT)
    is_tool = bool(ex & WS_EX_TOOLWINDOW)
    # Look for suspicious windows: layered+transparent, or matching nicsial/parakeet
    cn = cls.value.lower()
    tn = title.value.lower()
    if ("nicsial" in cn or "nicsial" in tn or "parakeet" in cn or "parakeet" in tn or
        "pmodule" in tn or (is_layered and is_transparent)):
        targets.append((int(hwnd), cls.value, title.value, ex))
    return True

u32.EnumWindows(find_cb, 0)
if not targets:
    print("No LAYERED+TRANSPARENT or nicsial/parakeet windows found.")
    sys.exit(1)

print("Found %d candidate window(s):\n" % len(targets))

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                 ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                 ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                 ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                 ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                 ("biClrImportant", wintypes.DWORD)]

def check_pixels(buf, w, h, label):
    total = w * h
    nz = 0
    for i in range(0, len(buf), 4):
        if buf[i] or buf[i+1] or buf[i+2]:
            nz += 1
    pct = 100.0 * nz / total if total else 0
    verdict = "HAS CONTENT" if pct > 2 else "BLACK/EMPTY"
    print("    [%s] %d/%d non-black (%.1f%%) — %s" % (label, nz, total, pct, verdict))
    return pct > 2

for hwnd, cls, title, ex in targets:
    flags = []
    if ex & WS_EX_LAYERED: flags.append("LAYERED")
    if ex & WS_EX_TRANSPARENT: flags.append("TRANSPARENT")
    if ex & WS_EX_TOOLWINDOW: flags.append("TOOL")
    if ex & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")

    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    x, y, w, h = r.left, r.top, r.right - r.left, r.bottom - r.top

    wda = wintypes.DWORD()
    u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(wda))
    wda_names = {0: "NONE", 1: "MONITOR", 0x11: "EXCLUDEFROMCAPTURE"}

    print("=" * 70)
    print("HWND: %d  Class: %s" % (hwnd, cls))
    print("Title: %s" % title)
    print("Pos: (%d, %d)  Size: %dx%d" % (x, y, w, h))
    print("ExStyle: 0x%08X [%s]" % (ex, ", ".join(flags)))
    print("WDA: 0x%X (%s)" % (wda.value, wda_names.get(wda.value, "unknown")))

    # Check layered attributes
    crkey = wintypes.DWORD()
    alpha = ctypes.c_byte()
    lwa_flags = wintypes.DWORD()
    if u32.GetLayeredWindowAttributes(hwnd, ctypes.byref(crkey), ctypes.byref(alpha), ctypes.byref(lwa_flags)):
        parts = []
        if lwa_flags.value & LWA_COLORKEY:
            parts.append("ColorKey=0x%06X" % crkey.value)
        if lwa_flags.value & LWA_ALPHA:
            parts.append("Alpha=%d" % (alpha.value & 0xFF))
        print("LayeredAttrs: %s" % (", ".join(parts) if parts else "none set"))
    else:
        print("LayeredAttrs: uses UpdateLayeredWindow (per-pixel alpha)")

    # Check window style
    style = u32.GetWindowLongW(hwnd, GWL_STYLE)
    print("Style: 0x%08X" % style)

    if w <= 0 or h <= 0:
        print("  Window has zero size, skipping capture tests\n")
        continue

    # Cap capture size for speed
    cw, ch = min(w, 400), min(h, 400)

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(bmi)
    bmi.biWidth = cw
    bmi.biHeight = -ch
    bmi.biPlanes = 1
    bmi.biBitCount = 32

    print("\n  Capture tests (using %dx%d region):" % (cw, ch))

    # Test 1: BitBlt from screen DC
    hdc = u32.GetDC(None)
    hdc_mem = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, cw, ch)
    old = gdi.SelectObject(hdc_mem, bmp)
    gdi.BitBlt(hdc_mem, 0, 0, cw, ch, hdc, x, y, 0x40CC0020)  # SRCCOPY | CAPTUREBLT
    buf = (ctypes.c_ubyte * (cw * ch * 4))()
    gdi.GetDIBits(hdc_mem, bmp, 0, ch, buf, ctypes.byref(bmi), 0)
    check_pixels(buf, cw, ch, "BitBlt screen (CAPTUREBLT)")

    # Test 1b: BitBlt from screen DC (plain SRCCOPY)
    gdi.BitBlt(hdc_mem, 0, 0, cw, ch, hdc, x, y, 0x00CC0020)  # SRCCOPY only
    buf1b = (ctypes.c_ubyte * (cw * ch * 4))()
    gdi.GetDIBits(hdc_mem, bmp, 0, ch, buf1b, ctypes.byref(bmi), 0)
    check_pixels(buf1b, cw, ch, "BitBlt screen (SRCCOPY)")

    gdi.SelectObject(hdc_mem, old)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(hdc_mem)
    u32.ReleaseDC(None, hdc)

    # Test 2: PrintWindow
    hdc2 = u32.GetDC(None)
    hdc_mem2 = gdi.CreateCompatibleDC(hdc2)
    bmp2 = gdi.CreateCompatibleBitmap(hdc2, cw, ch)
    old2 = gdi.SelectObject(hdc_mem2, bmp2)
    ok = u32.PrintWindow(hwnd, hdc_mem2, 0x2)  # PW_RENDERFULLCONTENT
    buf2 = (ctypes.c_ubyte * (cw * ch * 4))()
    gdi.GetDIBits(hdc_mem2, bmp2, 0, ch, buf2, ctypes.byref(bmi), 0)
    print("    PrintWindow returned:", ok)
    check_pixels(buf2, cw, ch, "PrintWindow (PW_RENDERFULLCONTENT)")

    # Test 2b: PrintWindow (flag 0 — basic)
    ok2 = u32.PrintWindow(hwnd, hdc_mem2, 0x0)
    buf2b = (ctypes.c_ubyte * (cw * ch * 4))()
    gdi.GetDIBits(hdc_mem2, bmp2, 0, ch, buf2b, ctypes.byref(bmi), 0)
    check_pixels(buf2b, cw, ch, "PrintWindow (basic)")

    gdi.SelectObject(hdc_mem2, old2)
    gdi.DeleteObject(bmp2)
    gdi.DeleteDC(hdc_mem2)
    u32.ReleaseDC(None, hdc2)

    # Test 3: BitBlt from window DC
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
        check_pixels(buf3, cw, ch, "Window DC BitBlt")
        gdi.SelectObject(hdc_mem3, old3)
        gdi.DeleteObject(bmp3)
        gdi.DeleteDC(hdc_mem3)
        u32.ReleaseDC(hwnd, hdc3)
    else:
        print("    GetDC(hwnd) failed")

    print()

print("\n=== SUMMARY ===")
print("If 'BitBlt screen' shows BLACK but the window is visible on your")
print("monitor, the app uses a technique that bypasses screen capture.")
print("If 'PrintWindow' or 'Window DC' shows CONTENT, we can use those")
print("methods to capture the window even when screen capture can't see it.")
