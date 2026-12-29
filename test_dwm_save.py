"""Save DWM Thumbnail + PrintWindow captures to BMP files for visual verification.
Also tests Magnification API on overlay window screen positions."""
import ctypes
from ctypes import wintypes
import struct, time, sys, os

u32 = ctypes.WinDLL("user32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32", use_last_error=True)
dwm = ctypes.WinDLL("dwmapi", use_last_error=True)

u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
u32.EnumWindows.restype = wintypes.BOOL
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
u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
u32.PeekMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
u32.PeekMessageW.restype = wintypes.BOOL
u32.TranslateMessage.argtypes = [ctypes.c_void_p]
u32.DispatchMessageW.argtypes = [ctypes.c_void_p]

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

def pump(seconds=0.3):
    msg = MSG()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while u32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1):
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

def save_bmp(path, w, h, buf):
    row = w * 4
    pad = (4 - row % 4) % 4
    stride = row + pad
    img_size = stride * h
    file_size = 54 + img_size
    with open(path, "wb") as f:
        # BMP header
        f.write(b"BM")
        f.write(struct.pack("<I", file_size))
        f.write(struct.pack("<HH", 0, 0))
        f.write(struct.pack("<I", 54))
        # DIB header
        f.write(struct.pack("<I", 40))
        f.write(struct.pack("<i", w))
        f.write(struct.pack("<i", h))  # bottom-up
        f.write(struct.pack("<HH", 1, 32))
        f.write(struct.pack("<I", 0))
        f.write(struct.pack("<I", img_size))
        f.write(struct.pack("<iiii", 0, 0, 0, 0))
        # Pixel data (bottom-up: flip rows)
        for y in range(h - 1, -1, -1):
            off = y * w * 4
            f.write(bytes(buf[off:off + row]))
            if pad:
                f.write(b"\x00" * pad)
    print("  Saved: %s (%dx%d)" % (path, w, h))

def capture_printwindow(hwnd, w, h):
    hdc = u32.GetDC(0)
    mem = gdi.CreateCompatibleDC(hdc)
    bmp = gdi.CreateCompatibleBitmap(hdc, w, h)
    old = gdi.SelectObject(mem, bmp)
    ok = u32.PrintWindow(hwnd, mem, 0x2)  # PW_RENDERFULLCONTENT
    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(bmi)
    bmi.biWidth = w
    bmi.biHeight = -h  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    buf = (ctypes.c_ubyte * (w * h * 4))()
    gdi.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)
    gdi.SelectObject(mem, old)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(mem)
    u32.ReleaseDC(0, hdc)
    return buf, ok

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

# Collect top-level windows from target PIDs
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
    flags = []
    if ex & WS_EX_LAYERED: flags.append("LAYERED")
    if ex & WS_EX_TRANSPARENT: flags.append("TRANSPARENT")
    if ex & WS_EX_TOOLWINDOW: flags.append("TOOL")
    if ex & WS_EX_NOREDIRECTIONBITMAP: flags.append("NOREDIR")
    targets.append({
        "hwnd": hw, "cls": cls, "title": title, "x": r.left, "y": r.top,
        "w": w, "h": h, "wda": wda.value, "ex": ex, "vis": vis,
        "flags": ",".join(flags) or "none"
    })

print("Target PIDs: %s" % list(target_pids))
print("Top-level windows:")
for t in targets:
    print("  hwnd=%d  %s  '%s'  %dx%d at (%d,%d)  WDA=0x%X  Vis=%s  [%s]"
          % (t["hwnd"], t["cls"][:30], t["title"][:30], t["w"], t["h"],
             t["x"], t["y"], t["wda"], t["vis"], t["flags"]))

out = os.path.join(os.path.dirname(__file__), "captures")
os.makedirs(out, exist_ok=True)

n = 0
for t in targets:
    hw = t["hwnd"]
    w, h = t["w"], t["h"]
    if w < 50 or h < 50:
        continue

    label = "%s_%d" % (t["cls"][:20].replace(" ", "_"), hw)

    # --- Method A: Direct PrintWindow on the target ---
    print("\n--- [%s] Direct PrintWindow ---" % label)
    buf, ok = capture_printwindow(hw, w, h)
    nz = sum(1 for i in range(0, min(len(buf), w*h*4), 4) if buf[i] or buf[i+1] or buf[i+2])
    pct = 100.0 * nz / (w * h) if w*h else 0
    print("  PrintWindow ok=%s  non-black: %d/%d (%.1f%%)" % (ok, nz, w*h, pct))
    save_bmp(os.path.join(out, "pw_%s.bmp" % label), w, h, buf)

    # --- Method B: DWM Thumbnail + PrintWindow ---
    print("--- [%s] DWM Thumbnail + PrintWindow ---" % label)
    tw, th = min(w, 800), min(h, 800)
    host = u32.CreateWindowExW(
        WS_EX_TOOLWINDOW | WS_EX_LAYERED,
        "Static", "ThumbHost",
        0x80000000 | 0x10000000,
        -2000, -2000, tw, th, 0, 0, 0, 0)
    if not host:
        print("  CreateWindow failed")
        continue
    u32.SetLayeredWindowAttributes(host, 0, 255, 0x02)

    thumb = ctypes.c_void_p()
    hr = dwm.DwmRegisterThumbnail(host, hw, ctypes.byref(thumb))
    if hr != 0:
        print("  DwmRegisterThumbnail: 0x%08X (child window? only top-level works)" % (hr & 0xFFFFFFFF))
        u32.DestroyWindow(host)
        continue

    props = DWM_THUMBNAIL_PROPERTIES()
    props.dwFlags = 0x1F  # all flags
    props.rcDestination = wintypes.RECT(0, 0, tw, th)
    props.rcSource = wintypes.RECT(0, 0, w, h)
    props.opacity = 255
    props.fVisible = True
    props.fSourceClientAreaOnly = False
    dwm.DwmUpdateThumbnailProperties(thumb, ctypes.byref(props))

    time.sleep(0.3)
    pump(0.3)

    buf2, ok2 = capture_printwindow(host, tw, th)
    nz2 = sum(1 for i in range(0, min(len(buf2), tw*th*4), 4) if buf2[i] or buf2[i+1] or buf2[i+2])
    pct2 = 100.0 * nz2 / (tw * th) if tw*th else 0
    print("  DWM Thumb PrintWindow ok=%s  non-black: %d/%d (%.1f%%)" % (ok2, nz2, tw*th, pct2))
    save_bmp(os.path.join(out, "dwm_%s.bmp" % label), tw, th, buf2)

    dwm.DwmUnregisterThumbnail(thumb)
    u32.DestroyWindow(host)
    n += 1

# --- Method C: Magnification API on overlay window positions ---
print("\n=== Magnification API on overlay positions ===")
try:
    mag = ctypes.WinDLL("magnification")
    mag.MagInitialize.restype = wintypes.BOOL
    if not mag.MagInitialize():
        raise OSError("MagInitialize failed")

    for t in targets:
        if t["w"] < 400 or t["h"] < 400:
            continue
        if t["x"] < -1000:
            continue  # skip off-screen

        label = "%s_%d" % (t["cls"][:20].replace(" ", "_"), t["hwnd"])
        print("\n--- [%s] Mag API at (%d,%d) %dx%d ---" % (label, t["x"], t["y"], t["w"], t["h"]))
        mw, mh = min(t["w"], 800), min(t["h"], 800)

        mag_host = u32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_TRANSPARENT,
            "Static", "MagHost",
            0x80000000 | 0x10000000,
            0, 0, mw, mh, 0, 0, 0, 0)
        u32.SetLayeredWindowAttributes(mag_host, 0, 255, 0x02)

        mag_child = u32.CreateWindowExW(
            0, "Magnifier", "MagChild",
            0x40000000 | 0x10000000,
            0, 0, mw, mh, mag_host, 0, 0, 0)

        if not mag_child:
            print("  Magnifier create failed")
            u32.DestroyWindow(mag_host)
            continue

        source = wintypes.RECT(t["x"], t["y"], t["x"] + t["w"], t["y"] + t["h"])
        mag.MagSetWindowSource.argtypes = [wintypes.HWND, wintypes.RECT]
        mag.MagSetWindowSource.restype = wintypes.BOOL
        ok = mag.MagSetWindowSource(mag_child, source)
        print("  MagSetWindowSource: %s" % ok)

        captured = [None]
        cap_size = [0, 0]

        if hasattr(mag, "MagSetImageScalingCallback"):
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
                    print("    Callback: %dx%d stride=%d" % (sw, sh, stride))
                return True

            mag.MagSetImageScalingCallback.argtypes = [wintypes.HWND, ctypes.c_void_p]
            mag.MagSetImageScalingCallback.restype = wintypes.BOOL
            mag.MagSetImageScalingCallback(mag_child, mag_cb)

        u32.InvalidateRect(mag_child, None, True)
        u32.UpdateWindow(mag_child)
        pump(0.5)

        if captured[0]:
            cw, ch = cap_size
            nz = sum(1 for i in range(0, min(len(captured[0]), cw*ch*4), 4)
                      if captured[0][i] or captured[0][i+1] or captured[0][i+2])
            pct = 100.0 * nz / (cw * ch) if cw*ch else 0
            print("  Mag non-black: %d/%d (%.1f%%)" % (nz, cw*ch, pct))
            save_bmp(os.path.join(out, "mag_%s.bmp" % label), cw, ch, captured[0])
        else:
            print("  Callback did not fire")

        u32.DestroyWindow(mag_child)
        u32.DestroyWindow(mag_host)

    mag.MagUninitialize()
except Exception as e:
    print("  Mag error: %s" % e)

print("\n=== All captures saved to: %s ===" % out)
print("Open the BMP files to see what each method captured.")
