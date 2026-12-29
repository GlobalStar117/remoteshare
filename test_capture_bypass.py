"""Test Magnification API + DWM Thumbnail capture on protected windows.
Finds windows by keyword (nicsial, parakeet, pmodule) regardless of
visibility or WDA status, then tests if the Magnification API or DWM
thumbnails can see the content that standard capture cannot."""
import ctypes
from ctypes import wintypes
import time, sys

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
dwm = ctypes.WinDLL("dwmapi", use_last_error=True)

u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
u32.EnumChildWindows.argtypes = [wintypes.HWND, ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumChildWindows.restype = wintypes.BOOL
u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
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
u32.GetDC.argtypes = [wintypes.HWND]
u32.GetDC.restype = wintypes.HDC
u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
u32.ReleaseDC.restype = ctypes.c_int
u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
u32.PrintWindow.restype = wintypes.BOOL
u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPARAM]
u32.CreateWindowExW.restype = wintypes.HWND
u32.DestroyWindow.argtypes = [wintypes.HWND]
u32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_byte, wintypes.DWORD]
u32.SetLayeredWindowAttributes.restype = wintypes.BOOL
u32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
u32.UpdateWindow.argtypes = [wintypes.HWND]
u32.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
u32.PeekMessageW.restype = wintypes.BOOL
u32.TranslateMessage.argtypes = [ctypes.c_void_p]
u32.DispatchMessageW.argtypes = [ctypes.c_void_p]
u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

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
SRCCOPY = 0x00CC0020

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                 ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                 ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                 ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                 ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                 ("biClrImportant", wintypes.DWORD)]

class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", ctypes.c_uint),
                 ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                 ("time", wintypes.DWORD), ("pt", wintypes.POINT)]

class DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
    _fields_ = [("dwFlags", wintypes.DWORD), ("rcDestination", wintypes.RECT),
                 ("rcSource", wintypes.RECT), ("opacity", ctypes.c_byte),
                 ("fVisible", wintypes.BOOL), ("fSourceClientAreaOnly", wintypes.BOOL)]

def check_pixels(buf, w, h, label):
    total = w * h
    if total == 0: return False
    nz = 0
    for i in range(0, min(len(buf), total * 4), 4):
        if buf[i] or buf[i+1] or buf[i+2]:
            nz += 1
    pct = 100.0 * nz / total
    verdict = "** HAS CONTENT **" if pct > 2 else "BLACK/EMPTY"
    print("  [%s] %d/%d non-black (%.1f%%) -- %s" % (label, nz, total, pct, verdict))
    return pct > 2

def pump_messages(seconds=0.3):
    msg = MSG()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

# --- Step 1: find target processes ---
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
    # Also check for WDA windows (any visibility)
    for hw, pid, cls, title in all_wins:
        wda = wintypes.DWORD()
        u32.GetWindowDisplayAffinity(hw, ctypes.byref(wda))
        if wda.value in (0x01, 0x11):
            target_pids.add(pid)

if not target_pids:
    print("No target windows found. Run the app first.")
    print("Searched for: %s and any WDA-protected window" % KEYWORDS)
    sys.exit(1)

# Collect all windows from target PIDs (including children)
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
    targets.append((hw, cls, title, r.left, r.top, w, h, wda.value, ex, vis))

# Also get child windows
children = []
@ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
def enum_ch(hwnd, _lp):
    cls = ctypes.create_unicode_buffer(256)
    u32.GetClassNameW(hwnd, cls, 256)
    title = ctypes.create_unicode_buffer(256)
    u32.GetWindowTextW(hwnd, title, 256)
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    ex = u32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    children.append((int(hwnd), cls.value, title.value, r.left, r.top, w, h, 0, ex, False))
    return True

for hw, cls, title, *_ in targets:
    u32.EnumChildWindows(hw, enum_ch, 0)

all_targets = targets + children
print("Found %d target windows (PIDs: %s)\n" % (len(all_targets), list(target_pids)))

# Find the best window to test (largest content window)
best = None
for t in all_targets:
    hw, cls, title, sx, sy, w, h, wda, ex, vis = t
    if w > 100 and h > 100:
        if best is None or (w * h > best[5] * best[6]):
            best = t
    # Also consider WDA windows even if small
    if wda and best is None:
        best = t

if best is None:
    best = all_targets[0]

hw, cls, title, sx, sy, w, h, wda, ex, vis = best
# Use the content region (from the Chrome_WidgetWin_1 child or the main window)
# Find largest child with "Chrome_WidgetWin" or content
content_win = best
for t in all_targets:
    if "Chrome_WidgetWin_1" in t[1] and t[5] > 100 and t[6] > 100:
        content_win = t
        break
    if "WRY_WEBVIEW" in t[1] and t[5] > 100:
        content_win = t

hw, cls, title, sx, sy, w, h, wda, ex, vis = content_win
print("Testing on: hwnd=%d class=%s title='%s' %dx%d at (%d,%d)" % (hw, cls, title, w, h, sx, sy))
print("WDA=0x%X  Visible=%s  NOREDIR=%s\n" % (wda, vis, bool(ex & WS_EX_NOREDIRECTIONBITMAP)))

cw, ch = min(w, 500), min(h, 500)
bmi = BITMAPINFOHEADER()
bmi.biSize = ctypes.sizeof(bmi)
bmi.biWidth = cw
bmi.biHeight = -ch
bmi.biPlanes = 1
bmi.biBitCount = 32

# --- Test 1: BitBlt from screen (baseline, expected BLACK) ---
print("=== Test 1: BitBlt from screen (baseline) ===")
hdc = u32.GetDC(None)
if hdc:
    hdc_mem = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, cw, ch)
    old = gdi.SelectObject(hdc_mem, bmp)
    gdi.BitBlt(hdc_mem, 0, 0, cw, ch, hdc, sx, sy, SRCCOPY)
    buf = (ctypes.c_ubyte * (cw * ch * 4))()
    gdi.GetDIBits(hdc_mem, bmp, 0, ch, buf, ctypes.byref(bmi), 0)
    check_pixels(buf, cw, ch, "BitBlt screen")
    gdi.SelectObject(hdc_mem, old)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(hdc_mem)
    u32.ReleaseDC(None, hdc)

# --- Test 2: DWM Thumbnail ---
print("\n=== Test 2: DWM Thumbnail ===")
# Try thumbnail on each target window (some may be too small)
for t in all_targets:
    thw, tcls, ttitle, tsx, tsy, tw, th, twda, tex, tvis = t
    if tw < 100 or th < 100:
        continue
    print("  Thumbnail source: hwnd=%d %s '%s' %dx%d" % (thw, tcls[:30], ttitle[:30], tw, th))
    tcw, tch = min(tw, 500), min(th, 500)

    host = u32.CreateWindowExW(
        WS_EX_TOOLWINDOW | WS_EX_LAYERED,
        "Static", "ThumbHost",
        0x80000000 | 0x10000000,  # WS_POPUP | WS_VISIBLE
        -2000, -2000, tcw, tch,  # off-screen
        None, None, None, None)
    if not host:
        print("    CreateWindow failed")
        continue
    u32.SetLayeredWindowAttributes(host, 0, 255, 0x02)

    thumb = ctypes.c_void_p()
    hr = dwm.DwmRegisterThumbnail(host, thw, ctypes.byref(thumb))
    if hr != 0:
        print("    DwmRegisterThumbnail failed: 0x%08X" % (hr & 0xFFFFFFFF))
        u32.DestroyWindow(host)
        continue

    props = DWM_THUMBNAIL_PROPERTIES()
    props.dwFlags = 0x1F
    props.rcDestination = wintypes.RECT(0, 0, tcw, tch)
    props.rcSource = wintypes.RECT(0, 0, tw, th)
    props.opacity = 255
    props.fVisible = True
    props.fSourceClientAreaOnly = False
    dwm.DwmUpdateThumbnailProperties(thumb, ctypes.byref(props))

    time.sleep(0.2)
    pump_messages(0.2)

    # Try BitBlt from the host window's screen position
    hdc2 = u32.GetDC(None)
    if hdc2:
        hdc_mem2 = gdi.CreateCompatibleDC(hdc2)
        bmp2 = gdi.CreateCompatibleBitmap(hdc2, tcw, tch)
        old2 = gdi.SelectObject(hdc_mem2, bmp2)
        # Get actual position of host
        hr2 = wintypes.RECT()
        u32.GetWindowRect(host, ctypes.byref(hr2))
        gdi.BitBlt(hdc_mem2, 0, 0, tcw, tch, hdc2, hr2.left, hr2.top, SRCCOPY)
        bmi2 = BITMAPINFOHEADER()
        bmi2.biSize = ctypes.sizeof(bmi2)
        bmi2.biWidth = tcw
        bmi2.biHeight = -tch
        bmi2.biPlanes = 1
        bmi2.biBitCount = 32
        buf2 = (ctypes.c_ubyte * (tcw * tch * 4))()
        gdi.GetDIBits(hdc_mem2, bmp2, 0, tch, buf2, ctypes.byref(bmi2), 0)
        check_pixels(buf2, tcw, tch, "DWM Thumb → BitBlt at host pos")

        # Also try PrintWindow on the host (which shows the thumbnail)
        ok = u32.PrintWindow(host, hdc_mem2, 0x2)
        buf3 = (ctypes.c_ubyte * (tcw * tch * 4))()
        gdi.GetDIBits(hdc_mem2, bmp2, 0, tch, buf3, ctypes.byref(bmi2), 0)
        check_pixels(buf3, tcw, tch, "DWM Thumb → PrintWindow(host)")

        gdi.SelectObject(hdc_mem2, old2)
        gdi.DeleteObject(bmp2)
        gdi.DeleteDC(hdc_mem2)
        u32.ReleaseDC(None, hdc2)

    dwm.DwmUnregisterThumbnail(thumb)
    u32.DestroyWindow(host)

# --- Test 3: Magnification API ---
print("\n=== Test 3: Magnification API ===")
try:
    mag = ctypes.WinDLL("magnification")
except OSError:
    print("  magnification.dll not found — skipping")
    mag = None

if mag:
    mag.MagInitialize.restype = wintypes.BOOL
    if not mag.MagInitialize():
        print("  MagInitialize FAILED")
    else:
        print("  MagInitialize OK")

        has_cb = hasattr(mag, "MagSetImageScalingCallback")
        print("  MagSetImageScalingCallback available: %s" % has_cb)

        mag_host = u32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT,
            "Static", "MagHost",
            0x80000000 | 0x10000000,
            0, 0, cw, ch, None, None, None, None)
        u32.SetLayeredWindowAttributes(mag_host, 0, 255, 0x02)

        mag_child = u32.CreateWindowExW(
            0, "Magnifier", "MagChild",
            0x40000000 | 0x10000000,
            0, 0, cw, ch, mag_host, None, None, None)

        if not mag_child:
            print("  Failed to create Magnifier window (err %d)" % ctypes.get_last_error())
        else:
            print("  Magnifier hwnd=%d" % mag_child)

            # Test on the content region
            source = wintypes.RECT(sx, sy, sx + w, sy + h)
            mag.MagSetWindowSource.argtypes = [wintypes.HWND, wintypes.RECT]
            mag.MagSetWindowSource.restype = wintypes.BOOL
            ok = mag.MagSetWindowSource(mag_child, source)
            print("  MagSetWindowSource (content region %d,%d %dx%d): %s" % (sx, sy, w, h, ok))

            captured = [None]
            cap_size = [0, 0]

            if has_cb:
                class GUID(ctypes.Structure):
                    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                                 ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]
                class MAGIMAGEHEADER(ctypes.Structure):
                    _fields_ = [("width", ctypes.c_uint), ("height", ctypes.c_uint),
                                 ("format", GUID), ("stride", ctypes.c_uint),
                                 ("offset", ctypes.c_uint), ("cbSize", ctypes.c_size_t)]

                @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_void_p,
                                     MAGIMAGEHEADER, ctypes.c_void_p, MAGIMAGEHEADER,
                                     wintypes.RECT, wintypes.RECT, wintypes.HANDLE)
                def mag_cb(hwnd, srcdata, srcheader, destdata, destheader,
                            unclipped, clipped, dirty):
                    sw, sh = srcheader.width, srcheader.height
                    stride = srcheader.stride
                    if sw > 0 and sh > 0 and srcdata:
                        nbytes = stride * sh
                        buf = (ctypes.c_ubyte * nbytes)()
                        ctypes.memmove(buf, srcdata, nbytes)
                        captured[0] = buf
                        cap_size[0] = sw
                        cap_size[1] = sh
                        print("  ** Callback fired: %dx%d stride=%d **" % (sw, sh, stride))
                    return True

                mag.MagSetImageScalingCallback.argtypes = [wintypes.HWND, ctypes.c_void_p]
                mag.MagSetImageScalingCallback.restype = wintypes.BOOL
                ok = mag.MagSetImageScalingCallback(mag_child, mag_cb)
                print("  MagSetImageScalingCallback: %s" % ok)

            u32.InvalidateRect(mag_child, None, True)
            u32.UpdateWindow(mag_child)
            pump_messages(0.5)

            if captured[0]:
                check_pixels(captured[0], cap_size[0], cap_size[1], "Mag callback")
            else:
                print("  Callback did not fire")

            # Also try PrintWindow on the Magnifier child
            hdc4 = u32.GetDC(None)
            if hdc4:
                hdc_mem4 = gdi.CreateCompatibleDC(hdc4)
                bmp4 = gdi.CreateCompatibleBitmap(hdc4, cw, ch)
                old4 = gdi.SelectObject(hdc_mem4, bmp4)
                ok = u32.PrintWindow(mag_child, hdc_mem4, 0x2)
                buf4 = (ctypes.c_ubyte * (cw * ch * 4))()
                gdi.GetDIBits(hdc_mem4, bmp4, 0, ch, buf4, ctypes.byref(bmi), 0)
                check_pixels(buf4, cw, ch, "Mag → PrintWindow")

                # BitBlt from screen where mag_host sits
                rh = wintypes.RECT()
                u32.GetWindowRect(mag_host, ctypes.byref(rh))
                gdi.BitBlt(hdc_mem4, 0, 0, cw, ch, hdc4, rh.left, rh.top, SRCCOPY)
                buf5 = (ctypes.c_ubyte * (cw * ch * 4))()
                gdi.GetDIBits(hdc_mem4, bmp4, 0, ch, buf5, ctypes.byref(bmi), 0)
                check_pixels(buf5, cw, ch, "Mag → BitBlt screen")

                gdi.SelectObject(hdc_mem4, old4)
                gdi.DeleteObject(bmp4)
                gdi.DeleteDC(hdc_mem4)
                u32.ReleaseDC(None, hdc4)

            u32.DestroyWindow(mag_child)
        u32.DestroyWindow(mag_host)
        mag.MagUninitialize()

# --- Test 4: Also try on the full screen region where the app is ---
print("\n=== Test 4: Full screen capture at app position ===")
# Use the largest overlay window position
for t in all_targets:
    thw, tcls, ttitle, tsx, tsy, tw, th, twda, tex, tvis = t
    if tw < 400 and th < 400:
        continue
    print("  Window: hwnd=%d %s %dx%d at (%d,%d)" % (thw, tcls[:30], tw, th, tsx, tsy))
    tcw, tch = min(tw, 500), min(th, 500)
    hdc = u32.GetDC(None)
    if hdc:
        hdc_mem = gdi.CreateCompatibleDC(hdc)
        bmp = gdi.CreateCompatibleBitmap(hdc, tcw, tch)
        old = gdi.SelectObject(hdc_mem, bmp)
        gdi.BitBlt(hdc_mem, 0, 0, tcw, tch, hdc, tsx, tsy, 0x40CC0020)
        bmi_t = BITMAPINFOHEADER()
        bmi_t.biSize = ctypes.sizeof(bmi_t)
        bmi_t.biWidth = tcw
        bmi_t.biHeight = -tch
        bmi_t.biPlanes = 1
        bmi_t.biBitCount = 32
        buf_t = (ctypes.c_ubyte * (tcw * tch * 4))()
        gdi.GetDIBits(hdc_mem, bmp, 0, tch, buf_t, ctypes.byref(bmi_t), 0)
        check_pixels(buf_t, tcw, tch, "Screen BitBlt+CAPTUREBLT at (%d,%d)" % (tsx, tsy))
        gdi.SelectObject(hdc_mem, old)
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(hdc_mem)
        u32.ReleaseDC(None, hdc)

print("\n=== DONE ===")
print("If 'Mag callback' or 'DWM Thumb' shows CONTENT, we have a capture path.")
print("If everything is BLACK, the app uses hardware overlay — needs a driver-level solution.")
